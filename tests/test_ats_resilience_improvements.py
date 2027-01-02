#!/usr/bin/env python3
"""
Регрессионные тесты для улучшений ATS-очереди и универсального агента:
1. Перенос исчерпанных ATS-сбоев (2-я попытка) и антибот-блокировок (HTTP 403) в «Неуспешные отклики».
2. Дедупликация multichannel_queue по каноническому target с сохранением значимых ID в query.
3. Нативный <select>: нормализация диакритики (Đà Nẵng <-> Da Nang) и чанкинг длинных списков (>80 опций).
4. Изоляция BLOCKED_REDUNDANT_SUBMIT по <form> (formIndex), диагностика XHR/Console после Submit и ранний выход при «мёртвой» кнопке.
5. Допуск readyState='loading' при уже отрендеренном DOM в is_page_loaded().
6. Правило LONG TEXT / TEXTAREA RULE в Vision Checkpoint.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import db
from core import browser_resilience


class _DummyResp:
    def __init__(self, content: str):
        self.choices = [SimpleNamespace(message=SimpleNamespace(content=content))]


class TestAtsFailedQueueAndDedup(unittest.TestCase):
    def setUp(self):
        db.close_thread_connection()
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = db.Path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        db.close_thread_connection()
        db.DB_PATH = self.orig_db_path
        try:
            os.unlink(self.tmp.name)
        except Exception:
            pass

    def _insert_ats_item(self, target: str, vac_url: str = "https://linkedin.com/jobs/view/1", source: str = "linkedin") -> int:
        now_iso = datetime.now().isoformat()
        with db.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO multichannel_queue
                    (source, channel_type, target, vac_url, title, company, cover_letter, pdf_path, score, lang, status, created_at, updated_at)
                VALUES (?, 'ats', ?, ?, 'Senior Java Engineer', 'TestCorp', 'Cover letter text', '', 8, 'en', 'pending', ?, ?)
                """,
                (source, target, vac_url, now_iso, now_iso),
            )
            return int(cur.lastrowid)

    def test_ats_second_failure_enqueues_to_failed_channel_and_resolves_on_success(self):
        from ats import ats_handler
        from ats.platform_router import RouteOutcome

        url = "https://careers.example.com/jobs/java-123"
        q_id = self._insert_ats_item(url)
        failed_outcome = RouteOutcome(
            success=False,
            status="failed",
            platform_key="external",
            platform_label="External ATS",
            reason="Форма не приняла отправку после перебора всех стратегий Submit",
            title="Senior Java Engineer",
            company="TestCorp",
            final_url=url,
            score=8,
            lang="en",
        )
        cfg_stub = {"min_fit_score": 7, "cv_files": {"en": "/tmp/cv_en.pdf"}, "cover_letters": {"en": "Hello!"}}

        def run_once():
            with patch("ats.ats_handler.load_config", return_value=cfg_stub), \
                 patch("ats.platform_router.BrowserContextManager"), \
                 patch("ats.platform_router.route_and_apply", return_value=failed_outcome), \
                 patch("ats.ats_handler.update_stream"), \
                 patch("core.error_reporter.report_failure_incident") as mock_rep:
                sent = ats_handler._run_ats_queue_internal(
                    streamer=MagicMock(),
                    playwright_instance=MagicMock(),
                    is_headless=True,
                    candidate_cfg={},
                    qa_cfg={"answers": {}},
                    source=None,
                )
            return sent, mock_rep

        # 1st failure: stays pending in ats, NOT in failed channel yet
        sent, mock_rep = run_once()
        self.assertEqual(sent, 0)
        self.assertEqual(db.get_queue_item_by_id(q_id)["status"], "pending")
        self.assertEqual(db.get_queue_item_by_id(q_id)["fail_count"], 1)
        self.assertEqual(db.get_deferred_queue_items(channel_type="failed"), [])
        mock_rep.assert_not_called()

        # 2nd failure: marked failed in ats AND transferred into failed channel (pending)
        sent, mock_rep = run_once()
        self.assertEqual(sent, 0)
        self.assertEqual(db.get_queue_item_by_id(q_id)["status"], "failed")
        self.assertEqual(db.get_queue_item_by_id(q_id)["fail_count"], 2)
        mock_rep.assert_called_once()

        failed_items = db.get_deferred_queue_items(channel_type="failed")
        self.assertEqual(len(failed_items), 1)
        self.assertEqual(failed_items[0]["target"], url)
        self.assertIn("перебора всех стратегий", failed_items[0]["error_msg"])
        self.assertIn("Cover letter", failed_items[0]["cover_letter"])

        # Resolving by URL clears failed item
        resolved = db.resolve_failed_queue_items_by_url(url + "?utm_source=linkedin")
        self.assertEqual(resolved, 1)
        self.assertEqual(db.get_deferred_queue_items(channel_type="failed"), [])

    def test_antibot_http_403_immediately_routes_to_failed_channel_without_error_incident(self):
        from ats import ats_handler, platform_router

        url = "https://www.revolut.com/careers/position/530d3bfd-bdca-4390-8f8a-bc88ddc1eb51"
        q_id = self._insert_ats_item(url)
        fake_page = MagicMock()
        fake_page.url = url
        fake_ctx_mgr = MagicMock()
        fake_ctx_mgr.get_page_for.return_value = (MagicMock(), fake_page)
        fake_ctx_mgr.streamer = None

        with patch("ats.platform_router.browser_resilience.navigate_and_verify", return_value=(False, fake_page, "Страница недоступна (HTTP 403)")), \
             patch("core.error_reporter.report_failure_incident") as mock_rep:
            outcome = platform_router.route_and_apply(
                url=url,
                context_manager=fake_ctx_mgr,
                cfg={"min_fit_score": 7},
                candidate_cfg={},
                qa_cfg={},
                vacancy_title="Software Engineer (Java)",
                company="Revolut",
                score=8,
                lang="en",
                skip_if_settled=False,
            )

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.status, "blocked_antibot")
        self.assertIn("HTTP 403", outcome.reason)
        mock_rep.assert_not_called()

        cfg_stub = {"min_fit_score": 7, "cv_files": {"en": "/tmp/cv_en.pdf"}, "cover_letters": {"en": "Hello!"}}
        with patch("ats.ats_handler.load_config", return_value=cfg_stub), \
             patch("ats.platform_router.BrowserContextManager"), \
             patch("ats.platform_router.route_and_apply", return_value=outcome), \
             patch("ats.ats_handler.update_stream"), \
             patch("core.error_reporter.report_failure_incident") as mock_rep_q:
            sent = ats_handler._run_ats_queue_internal(
                streamer=MagicMock(),
                playwright_instance=MagicMock(),
                is_headless=True,
                candidate_cfg={},
                qa_cfg={"answers": {}},
                source=None,
            )

        self.assertEqual(sent, 0)
        mock_rep_q.assert_not_called()
        self.assertEqual(db.get_queue_item_by_id(q_id)["status"], "failed")
        failed_items = db.get_deferred_queue_items(channel_type="failed")
        self.assertEqual(len(failed_items), 1)
        self.assertEqual(failed_items[0]["target"], url)
        self.assertIn("HTTP 403", failed_items[0]["error_msg"])

    def test_enqueue_deduplicates_canonical_targets_but_keeps_distinct_query_ids(self):
        # 1. Duplicate external target from two different LinkedIn vac_urls -> 1 row
        db.enqueue_multichannel_items([
            {
                "title": "Java Dev",
                "company": "Revolut",
                "vac_url": "https://www.linkedin.com/jobs/view/111111/",
                "external_urls": ["https://www.revolut.com/careers/position/530d3bfd"],
            },
            {
                "title": "Java Dev",
                "company": "Revolut",
                "vac_url": "https://www.linkedin.com/jobs/view/222222/",
                "external_urls": ["https://revolut.com/careers/position/530d3bfd/?__cf_chl_rt_tk=abc&utm_source=li"],
            },
        ], source="linkedin")
        ats_items = db.get_pending_queue_items(channel_type="ats")
        self.assertEqual(len(ats_items), 1)

        # 2. Same external URL across different sources with ysclid tracking param -> 1 row
        db.enqueue_multichannel_items([
            {"title": "Java", "company": "Usetech", "vac_url": "https://hirify.me/jobs/1", "external_urls": ["https://usetech.ru/career/"]}
        ], source="hirify")
        db.enqueue_multichannel_items([
            {"title": "Java", "company": "Usetech", "vac_url": "https://t.me/chan/99", "external_urls": ["https://usetech.ru/career/?ysclid=myb4zcfts4270968437"]}
        ], source="telegram")
        usetech_rows = [r for r in db.get_pending_queue_items(channel_type="ats") if "usetech.ru" in r["target"]]
        self.assertEqual(len(usetech_rows), 1)

        # 3. Distinct jobSeqNo query IDs on same path -> BOTH preserved
        db.enqueue_multichannel_items([
            {"title": "Job A", "company": "Fiserv", "vac_url": "https://li/1", "external_urls": ["https://careers.fiserv.com/us/en/apply?jobSeqNo=AAA&utm_source=linkedin"]},
            {"title": "Job B", "company": "Fiserv", "vac_url": "https://li/2", "external_urls": ["https://careers.fiserv.com/us/en/apply?jobSeqNo=BBB&utm_source=linkedin"]},
        ], source="linkedin")
        fiserv_rows = [r for r in db.get_pending_queue_items(channel_type="ats") if "fiserv.com" in r["target"]]
        self.assertEqual(len(fiserv_rows), 2)

        # 4. Pending item in channel_type='failed' prevents re-adding duplicate to 'ats'
        db.enqueue_failed_application(
            source="linkedin",
            url="https://webbingsolutions.com/careers/ABC/?coref=1.10",
            title="Workflow Dev",
            company="Webbing",
            reason="HTTP 403",
        )
        db.enqueue_multichannel_items([
            {"title": "Workflow Dev", "company": "Webbing", "vac_url": "https://li/3", "external_urls": ["https://webbingsolutions.com/careers/ABC/"]}
        ], source="linkedin")
        webbing_ats = [r for r in db.get_pending_queue_items(channel_type="ats") if "webbingsolutions.com" in r["target"]]
        self.assertEqual(len(webbing_ats), 0)


class TestBrowserResilienceReadyStateAndVisionLongText(unittest.TestCase):
    def test_is_page_loaded_allows_loading_readystate_when_dom_already_usable(self):
        page_usable = MagicMock()
        page_usable.is_closed.return_value = False
        page_usable.url = "https://usetech.ru/career/"
        page_usable.evaluate.return_value = {
            "readyState": "loading",
            "title": "Карьера в Юзтех",
            "bodyText": "Вакансии и форма отправки резюме " * 20,
            "bodyLen": 600,
            "interactiveCount": 12,
            "hasBusy": False,
        }
        ok, reason = browser_resilience.is_page_loaded(page_usable, min_text_len=50, check_spinners=True, require_ready_state=True)
        self.assertTrue(ok, f"Expected usable SSR DOM to pass, got: {reason}")

        page_empty_loading = MagicMock()
        page_empty_loading.is_closed.return_value = False
        page_empty_loading.url = "https://slow.example.com/"
        page_empty_loading.evaluate.return_value = {
            "readyState": "loading",
            "title": "",
            "bodyText": "",
            "bodyLen": 0,
            "interactiveCount": 0,
            "hasBusy": False,
        }
        ok2, reason2 = browser_resilience.is_page_loaded(page_empty_loading, min_text_len=50, check_spinners=True, require_ready_state=True)
        self.assertFalse(ok2)
        self.assertIn("readyState=loading", reason2)

    def test_vision_microbatch_includes_long_text_textarea_rule(self):
        from ats import form_auditor

        captured_prompts = []

        def fake_chat(**kwargs):
            msgs = kwargs.get("messages") or []
            for m in msgs:
                c = m.get("content")
                if isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            captured_prompts.append(part["text"])
                elif isinstance(c, str):
                    captured_prompts.append(c)
            return _DummyResp(json.dumps({
                "page_state": "form",
                "items": [{"element_id": 10, "action": "TEXT_FILL", "field": "Role Description", "status": "confirmed", "note": "ok"}],
                "form_scan": {"unfilled_fields": [], "visible_buttons": [], "observations": []},
            }))

        fake_page = MagicMock()
        fake_page.evaluate.return_value = {"maxBottom": 500, "vh": 900, "dpr": 1.0}

        with patch("core.browser_streamer.capture_page_screenshot", return_value=b"\x89PNG\r\n\x1a\n" + b"\x00" * 64), \
             patch("ats.form_auditor.prepare_high_quality_screenshot_b64", return_value="AAAA"), \
             patch("ats.form_auditor.safe_chat_completion", side_effect=fake_chat):
            res = form_auditor.verify_microbatch_visually(
                page=fake_page,
                executed_actions=[{
                    "element_id": 10,
                    "action_name": "TEXT_FILL",
                    "field_label": "Role Description",
                    "intended_value": "Senior Java/Kotlin backend developer designing distributed microservices with Spring Boot, Kafka, PostgreSQL, and AI/LLM pipelines.",
                    "dom_status": "DONE",
                }],
                llm_client=MagicMock(),
                vision_model="qwen4-35b-a3b",
            )

        self.assertIsNotNone(res)
        self.assertTrue(captured_prompts)
        self.assertTrue(any("LONG TEXT / TEXTAREA RULE" in pr for pr in captured_prompts))


class TestDropdownAndUniversalFormScopingPlaywright(unittest.TestCase):
    def test_native_select_diacritics_and_chunked_options_beyond_80(self):
        from playwright.sync_api import sync_playwright
        from ats.dropdown_handler import select_dropdown_option

        long_opts = [f"A-Field {i:03d}" for i in range(185)] + ["Computer Science"] + [f"Z-Field {i:03d}" for i in range(34)]
        opts_html = "".join(f'<option value="v{i}">{txt}</option>' for i, txt in enumerate(long_opts))
        html = f"""<!doctype html><html><body>
            <label for="city">Province or City</label>
            <select id="city" data-agent-id="1">
                <option value="">Please Select</option>
                <option value="hn">Hà Nội</option>
                <option value="dn">Đà Nẵng</option>
                <option value="hcm">Hồ Chí Minh</option>
            </select>
            <label for="study">Field of study</label>
            <select id="study" data-agent-id="2">
                <option value="">Please Select</option>
                {opts_html}
            </select>
        </body></html>"""

        find_js = "const _findAgentEl = (id) => document.querySelector(`[data-agent-id='${id}']`);"

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)

                # 1) Diacritics exact match: "Da Nang" -> "Đà Nẵng" (without LLM)
                ok_city, msg_city = select_dropdown_option(
                    page, page.main_frame, page.locator("[data-agent-id='1']"), 1,
                    {"tag": "select", "label": "Province or City"}, "Da Nang",
                    find_el_js=find_js, llm_client=None,
                )
                self.assertTrue(ok_city, msg_city)
                self.assertEqual(page.locator("#city").input_value(), "dn")

                # 2) Chunked LLM match beyond index 80 (Computer Science is at index 186 including Please Select)
                llm_calls = []

                def fake_llm(**kwargs):
                    prompt = kwargs["messages"][0]["content"]
                    llm_calls.append(prompt)
                    if "Computer Science" in prompt:
                        # Find its chunk-local [idx]
                        for line in prompt.splitlines():
                            if "Computer Science" in line and line.startswith("["):
                                local_idx = int(line.split("]")[0].lstrip("["))
                                return _DummyResp(json.dumps({
                                    "matched_index": local_idx,
                                    "matched_option": "Computer Science",
                                    "search_hint": None,
                                    "reasoning": "Best match for IT",
                                }))
                    return _DummyResp(json.dumps({
                        "matched_index": None,
                        "matched_option": None,
                        "search_hint": None,
                        "reasoning": "Not in this slice",
                    }))

                with patch("ats.dropdown_handler.safe_chat_completion", side_effect=fake_llm):
                    ok_study, msg_study = select_dropdown_option(
                        page, page.main_frame, page.locator("[data-agent-id='2']"), 2,
                        {"tag": "select", "label": "Field of study"}, "Information Technology",
                        find_el_js=find_js, llm_client=MagicMock(), model_name="qwen4-35b-a3b",
                    )

                self.assertTrue(ok_study, msg_study)
                self.assertIn("Computer Science", msg_study)
                self.assertEqual(len(llm_calls), 2, "Should scan chunk 1 then find Computer Science in chunk 2")
                self.assertEqual(page.locator("#study").input_value(), "v185")
            finally:
                browser.close()

    def test_form_scoped_submit_ignores_unrelated_newsletter_and_aborts_early_with_net_error(self):
        from playwright.sync_api import sync_playwright
        from agents import universal_agent

        html = """<!doctype html><html><body>
            <form id="resume-form">
                <label for="fio">ФИО *</label>
                <input id="fio" type="text" required value="Александр Линдеманн" />
                <label for="em">E-mail *</label>
                <input id="em" type="email" required value="a@test.ru" />
                <button id="send-resume" type="submit">Отправить резюме</button>
            </form>
            <form id="newsletter-form">
                <label for="news-email">Почта *</label>
                <input id="news-email" type="email" required value="" />
                <button id="sub-btn" type="submit" disabled>Подписаться</button>
            </form>
            <script>
                document.getElementById('resume-form').addEventListener('submit', function(e) {
                    e.preventDefault();
                    fetch('/api/submit-resume', { method: 'POST', body: '{}' }).catch(() => {});
                });
            </script>
        </body></html>"""

        prompts_seen = []

        def fake_step_llm(**kwargs):
            msgs = kwargs.get("messages") or []
            user_txt = "\n".join(str(m.get("content", "")) for m in msgs if m.get("role") == "user")
            prompts_seen.append(user_txt)
            # Always click 'Отправить резюме' (element id 3) as final submit
            return _DummyResp(json.dumps({
                "thought": "Resume form is complete, clicking submit.",
                "action": "click",
                "element_id": 3,
                "value": "",
                "is_advancing": True,
                "is_final_submit": True,
            }))

        fake_proof = SimpleNamespace(
            is_confirmed=False,
            proof_quote="None",
            audit_reason="Кнопка отправки осталась на экране",
            is_pending=False,
            is_captcha=False,
            has_validation_errors=False,
            is_already_applied=False,
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route("**/api/submit-resume", lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"error":"Internal ATS failure"}',
                ))
                page.route("https://usetech.local/career/", lambda route: route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=html,
                ))
                page.goto("https://usetech.local/career/")

                # Verify formIndex scoping in EXTRACT_DOM_JS first
                elems, _, _, _ = universal_agent.extract_semantic_state(page)
                resume_btn = next(e for e in elems if "Отправить резюме" in (e.get("text") or e.get("label") or ""))
                news_email = next(e for e in elems if "Почта" in (e.get("label") or ""))
                self.assertEqual(resume_btn.get("formIndex"), 0)
                self.assertEqual(news_email.get("formIndex"), 1)
                submit_eid = resume_btn["id"]

                def fake_step_llm_dyn(**kwargs):
                    msgs = kwargs.get("messages") or []
                    user_txt = "\n".join(str(m.get("content", "")) for m in msgs if m.get("role") == "user")
                    prompts_seen.append(user_txt)
                    return _DummyResp(json.dumps({
                        "thought": "Resume form is complete, clicking submit.",
                        "action": "click",
                        "element_id": submit_eid,
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    }))

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1", "model_name": "test", "vision_model": "test"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=MagicMock()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_step_llm_dyn), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=fake_proof), \
                     patch("agents.universal_agent.diagnose_and_unblock_overlay", return_value=(False, "")), \
                     patch("agents.universal_agent.advise_stuck_agent_visually", return_value=""), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("agents.universal_agent.db.get_ats_playbook", return_value=None), \
                     patch("agents.universal_agent.db.record_action_strategy_outcome"), \
                     patch("agents.universal_agent.db.get_preferred_strategies_for_domain", return_value=[]), \
                     patch("agents.universal_agent.update_stream"):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"full_name": "Александр Линдеманн", "email": "a@test.ru"},
                        cover_letter="Добрый день!",
                        pdf_path="",
                        vacancy_title="Java Developer",
                        company="Usetech",
                        max_steps=20,
                        lang="ru",
                        enforce_discovered_vacancy_fit=False,
                    )

                self.assertFalse(ok)
                # Must abort right after exhausting the 5 SUBMIT_CLICK strategies (NOT loop to step 20!)
                self.assertEqual(len(prompts_seen), 5, f"Expected early abort after 5 submit strategies, ran {len(prompts_seen)} steps")
                self.assertIn("перебора всех стратегий Submit", reason)
                self.assertIn("HTTP 500", reason)
                # Step 2+ prompt must show captured post-submit XHR error and NEVER be blocked by newsletter form
                self.assertTrue(any("POST-SUBMIT NETWORK / CONSOLE ERRORS" in pr and "HTTP 500" in pr for pr in prompts_seen[1:]))
                self.assertFalse(any("BLOCKED_REDUNDANT_SUBMIT" in pr for pr in prompts_seen))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
