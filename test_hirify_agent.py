import json
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import hirify_agent as ha
import vision_inspector as vi


class TestHirifyDateFiltering(unittest.TestCase):
    def test_extract_time_str_from_text(self):
        self.assertEqual(
            ha.extract_time_str_from_text("RU\nBSS\nобновлено\n20 часов назад\nобн.\n28 ноя"),
            "20 часов назад",
        )
        self.assertEqual(
            ha.extract_time_str_from_text("Ozon Tech\n2 дня назад\n27 ноя"),
            "2 дня назад",
        )
        self.assertEqual(
            ha.extract_time_str_from_text("Company hidden\nнеделю назад"),
            "неделю назад",
        )
        self.assertEqual(
            ha.extract_time_str_from_text("Company\n2 недели назад\n15 ноя"),
            "2 недели назад",
        )
        self.assertEqual(
            ha.extract_time_str_from_text("Company\nмесяц назад"),
            "месяц назад",
        )
        self.assertEqual(
            ha.extract_time_str_from_text("Company\n15 ноя"),
            "15 ноя",
        )

    def test_is_within_period_boundaries(self):
        now = datetime(2026, 11, 29, 13, 0, 0)

        self.assertTrue(ha.is_within_24_hours("20 часов назад", period="1", now_dt=now)[0])
        self.assertFalse(ha.is_within_24_hours("вчера", period="1", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("вчера", period="2", now_dt=now)[0])
        self.assertFalse(ha.is_within_24_hours("2 дня назад", period="1", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("2 дня назад", period="3", now_dt=now)[0])

        self.assertFalse(ha.is_within_24_hours("неделю назад", period="1", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("неделю назад", period="7", now_dt=now)[0])
        self.assertFalse(ha.is_within_24_hours("2 недели назад", period="7", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("2 недели назад", period="14", now_dt=now)[0])
        self.assertFalse(ha.is_within_24_hours("3 недели назад", period="14", now_dt=now)[0])

        self.assertFalse(ha.is_within_24_hours("месяц назад", period="14", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("месяц назад", period="30", now_dt=now)[0])
        self.assertFalse(ha.is_within_24_hours("2 месяца назад", period="30", now_dt=now)[0])

        self.assertFalse(ha.is_within_24_hours("27 ноя", period="1", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("27 ноя", period="3", now_dt=now)[0])
        self.assertTrue(ha.is_within_24_hours("2 месяца назад", period="all", now_dt=now)[0])


class _FakePageForAudit:
    url = "https://hirify.me/jobs/1501600-java"

    def title(self):
        return "Senior Java Developer — Hirify"

    def wait_for_load_state(self, state, timeout=3000):
        pass

    def inner_text(self, selector):
        return "Senior Java Developer\nОткрыть отклик\nПосмотреть отклик\nОписание вакансии"

    def locator(self, selector):
        return SimpleNamespace(count=lambda: 0)

    def query_selector(self, selector):
        return None


class TestVisionAuditOpenApplication(unittest.TestCase):
    def test_prompt_includes_open_application_and_confirms(self):
        captured_prompts = []

        def fake_completion(**kwargs):
            msgs = kwargs.get("messages", [])
            for m in msgs:
                c = m.get("content")
                if isinstance(c, list):
                    for part in c:
                        if part.get("type") == "text":
                            captured_prompts.append(part["text"])
            payload = {
                "is_genuinely_submitted": True,
                "is_submission_pending": False,
                "is_captcha_active": False,
                "captcha_type": "none",
                "confidence": 9,
                "proof_evidence": "Открыть отклик",
                "has_validation_errors": False,
                "error_details": "None",
                "reason": "На странице отображается кнопка 'Открыть отклик' без формы отправки",
            }
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
            )

        with patch("browser_streamer.capture_page_screenshot", return_value=b"fake_png"), \
             patch.object(vi, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
             patch.object(vi, "safe_chat_completion", side_effect=fake_completion):
            res = vi.audit_submission_visual_proof(
                page=_FakePageForAudit(),
                client=object(),
                vision_model="google/gemma-4-26b-a4b-qat",
                text_model="google/gemma-4-26b-a4b-qat",
                logger=lambda *a, **kw: None,
            )

        self.assertTrue(res.is_confirmed)
        self.assertEqual(res.proof_quote, "Открыть отклик")
        self.assertTrue(captured_prompts)
        self.assertIn("Открыть отклик", captured_prompts[0])
        self.assertIn("Посмотреть отклик", captured_prompts[0])


class TestHirifyOverlayInterceptionFallback(unittest.TestCase):
    def test_fill_and_click_succeed_when_radix_backdrop_intercepts(self):
        html = """
        <!doctype html>
        <html>
        <head>
          <style>
            .inset-0 { position: fixed; top: 0; right: 0; bottom: 0; left: 0; }
            .z-52 { z-index: 52; background: rgba(0,0,0,0.8); }
            .modal { position: fixed; top: 50px; left: 50px; width: 400px; height: 300px; z-index: 50; background: #fff; }
          </style>
        </head>
        <body>
          <div role="dialog" data-state="open" data-aria-hidden="true" class="hidden-old-dialog"></div>
          <div data-state="open" aria-hidden="true" data-aria-hidden="true" class="z-52 inset-0"></div>
          <div role="dialog" class="apply-modal modal">
            <textarea id="vacancy-application-cover-letter"></textarea>
            <button type="button" id="sub-btn" onclick="window.__submitted = document.getElementById('vacancy-application-cover-letter').value;">Отправить отклик</button>
          </div>
          <script>window.__submitted = null;</script>
        </body>
        </html>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            dlg = ha._find_visible_apply_dialog(page)
            self.assertIsNotNone(dlg)
            ta = dlg.query_selector("#vacancy-application-cover-letter")
            btn = dlg.query_selector("#sub-btn")

            ok_fill = ha._safe_fill_textarea(ta, "Сопроводительное письмо для LLMOps")
            self.assertTrue(ok_fill)
            self.assertEqual(ta.input_value(), "Сопроводительное письмо для LLMOps")

            ok_click = ha._safe_click_button(btn, timeout_ms=800)
            self.assertTrue(ok_click)
            self.assertEqual(page.evaluate("() => window.__submitted"), "Сопроводительное письмо для LLMOps")

            browser.close()


class TestHirifyScamModalAndLlmFallback(unittest.TestCase):
    def test_dismiss_scam_warning_and_modal_dom_prioritization(self):
        import ats_handler

        nav_links = "".join(f'<a href="/nav/{i}">Link {i}</a>' for i in range(42))
        html = f"""
        <!doctype html>
        <html>
        <body>
          <nav>{nav_links}</nav>
          <div data-state="open" aria-hidden="true" class="z-52 inset-0"></div>
          <div role="dialog" data-aria-hidden="true" class="hidden-old">
            <button type="button">Понятно</button>
          </div>
          <div role="dialog" class="modal" id="scam-dialog">
            <p>Осторожно: возможны мошенники. Проверьте компанию перед отправкой данных.</p>
            <button type="button" id="reveal-btn" onclick="
              document.getElementById('scam-dialog').innerHTML =
                '<div class=\\'application-channel-item\\'><a href=\\'mailto:hr@example.com\\'>Email: hr@example.com</a></div>';
            ">Показать контакты</button>
          </div>
        </body>
        </html>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            dlg = ats_handler.find_visible_dialog(page)
            self.assertIsNotNone(dlg)
            self.assertEqual(dlg.get_attribute("id"), "scam-dialog")

            dom_items = ats_handler.extract_interactive_dom_elements(page, dialog_el=dlg)
            self.assertTrue(dom_items)
            self.assertEqual(dom_items[0]["text"], "Показать контакты")
            self.assertTrue(dom_items[0]["selector"].startswith("[data-agent-id="))

            clicked = ats_handler.dismiss_hirify_scam_warning(page)
            self.assertTrue(clicked)
            self.assertIn("hr@example.com", dlg.inner_text())

            browser.close()

    def test_resolve_hirify_modal_recovers_from_false_paywall(self):
        import ats_handler
        import llm as llm_mod

        html = """
        <!doctype html>
        <html>
        <body>
          <div role="dialog" class="modal" id="scam-dialog">
            <p>Внимание: будьте осторожны при общении с неизвестными работодателями.</p>
            <button type="button" id="custom-confirm-btn" onclick="
              document.getElementById('scam-dialog').innerHTML =
                '<div class=\\'application-channel-item\\'><a href=\\'mailto:recruiter@acme.dev\\'>Email: recruiter@acme.dev</a></div>';
            ">Подтвердить и открыть</button>
          </div>
        </body>
        </html>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            def fake_modal_action(client, model_name, page_title, dialog_text, interactive_elements):
                target = next(it for it in interactive_elements if "Подтвердить" in it.get("text", ""))
                return {"action": "click", "click_target_id": target["id"], "reason": "Закрываем предупреждение"}

            def fake_extract_contacts(**kwargs):
                return {
                    "page_status": "ready_to_apply",
                    "paywall_reason": "",
                    "has_internal_form": False,
                    "emails": ["recruiter@acme.dev"],
                    "telegrams": [],
                    "external_urls": [],
                    "raw": [],
                }

            initial_contacts = {
                "page_status": "paywall_required",
                "paywall_reason": "Для просмотра контактов необходимо нажать кнопку...",
                "emails": [],
                "telegrams": [],
                "external_urls": [],
            }

            with patch.object(llm_mod, "llm_analyze_modal_action", side_effect=fake_modal_action), \
                 patch.object(ats_handler, "extract_contacts_from_page", side_effect=fake_extract_contacts):
                retry_data, paywall_reason = ats_handler.resolve_hirify_modal_with_llm(
                    page=page,
                    vacancy_title="Senior Java Developer",
                    llm_client=object(),
                    model_name="google/gemma-4-26b-a4b-qat",
                    contacts_data=initial_contacts,
                )

            self.assertIsNone(paywall_reason)
            self.assertIsNotNone(retry_data)
            self.assertEqual(retry_data["emails"], ["recruiter@acme.dev"])

            browser.close()

    def test_resolve_hirify_modal_confirms_real_paywall_without_clicking(self):
        import ats_handler
        import llm as llm_mod

        html = """
        <!doctype html>
        <html>
        <body>
          <div role="dialog" class="modal" id="plus-dialog">
            <p>Контакты доступны только по подписке Hirify Plus.</p>
            <button type="button" id="buy-btn" onclick="window.__bought = true;">Оформить Plus</button>
          </div>
          <script>window.__bought = false;</script>
        </body>
        </html>
        """
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            def fake_modal_paywall(client, model_name, page_title, dialog_text, interactive_elements):
                return {"action": "paywall", "click_target_id": None, "reason": "Требуется платная подписка Hirify Plus"}

            initial_contacts = {
                "page_status": "paywall_required",
                "paywall_reason": "Требуется подписка Hirify Plus",
                "emails": [],
                "telegrams": [],
                "external_urls": [],
            }

            with patch.object(llm_mod, "llm_analyze_modal_action", side_effect=fake_modal_paywall):
                retry_data, paywall_reason = ats_handler.resolve_hirify_modal_with_llm(
                    page=page,
                    vacancy_title="Senior Java Developer",
                    llm_client=object(),
                    model_name="google/gemma-4-26b-a4b-qat",
                    contacts_data=initial_contacts,
                )

            self.assertIsNone(retry_data)
            self.assertEqual(paywall_reason, "Требуется платная подписка Hirify Plus")
            self.assertFalse(page.evaluate("() => window.__bought"))

            browser.close()


class TestHirifyRedirectResolver(unittest.TestCase):
    def test_extract_redirect_target_from_hirify_html_variants(self):
        html_hirify = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta http-equiv="refresh" content="2;url=https://ro.linkedin.com/jobs/view/founding-software-engineer-4499886428?trk=public_jobs">
    <title>Redirecting...</title>
    <script>window.location.href = "https:\\/\\/ro.linkedin.com\\/jobs\\/view\\/founding-software-engineer-4499886428?trk=public_jobs";</script>
</head>
<body>
    <a href="https://ro.linkedin.com/jobs/view/founding-software-engineer-4499886428?trk=public_jobs" class="button">Continue</a>
</body>
</html>"""
        self.assertEqual(
            ha._extract_redirect_target_from_html(html_hirify, "https://api.hirify.me/go/4oSU9"),
            "https://ro.linkedin.com/jobs/view/founding-software-engineer-4499886428?trk=public_jobs",
        )

        html_tg = '<script>location.replace("https:\\/\\/t.me\\/hr_recruiter");</script>'
        self.assertEqual(
            ha._extract_redirect_target_from_html(html_tg, "https://api.hirify.me/go/tg123"),
            "https://t.me/hr_recruiter",
        )

        html_authwall = '<meta http-equiv="refresh" content="0;url=https://www.linkedin.com/authwall?trk=gf">'
        self.assertEqual(
            ha._extract_redirect_target_from_html(html_authwall, "https://www.linkedin.com/in/someone"),
            "",
        )

    def test_resolve_hirify_redirect_with_hanging_destination_and_delayed_js(self):
        import threading
        import time as _time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        port_holder = {}

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                port = port_holder["port"]
                if self.path == "/go/fast_to_hanging":
                    target = f"http://127.0.0.1:{port}/slow_linkedin"
                    body = (
                        '<!doctype html><html><head>'
                        f'<meta http-equiv="refresh" content="2;url={target}">'
                        f'<script>window.location.href = "{target}";</script>'
                        f'</head><body><a href="{target}">Continue</a></body></html>'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/slow_linkedin":
                    # Имитируем зависший domcontentloaded внешнего сайта (>15с)
                    _time.sleep(2.5)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")
                elif self.path == "/go/delayed_js":
                    body = (
                        '<!doctype html><html><body>Redirecting soon...'
                        '<script>setTimeout(function(){ window.location.href = "/hop_302"; }, 350);</script>'
                        '</body></html>'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/hop_302":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{port}/final_apply")
                    self.end_headers()
                elif self.path == "/final_apply":
                    body = b"<html><body><h1>Apply Form</h1></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        port_holder["port"] = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            port = port_holder["port"]
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context()

                # 1. Быстрое раскрытие прокладки, даже если целевой сайт медленный/зависает
                t0 = _time.time()
                res1 = ha.resolve_hirify_redirect_url(context, f"http://127.0.0.1:{port}/go/fast_to_hanging")
                elapsed = _time.time() - t0
                self.assertEqual(res1, f"http://127.0.0.1:{port}/slow_linkedin")
                self.assertLess(elapsed, 6.0)

                # 2. Фоновое ожидание отложенного JS-редиректа + 302 хоп до конечной ссылки
                res2 = ha.resolve_hirify_redirect_url(context, f"http://127.0.0.1:{port}/go/delayed_js")
                self.assertEqual(res2, f"http://127.0.0.1:{port}/final_apply")

                # 3. route_and_dedupe_contacts правильно раскладывает раскрытые /go/ ссылки
                with patch.object(ha, "resolve_hirify_redirect_url", side_effect=[
                    "https://t.me/recruiter_hr",
                    "mailto:hr@acme.dev",
                    "https://boards.greenhouse.io/acme/jobs/777",
                ]):
                    tgs, emails, urls = ha.route_and_dedupe_contacts(
                        context=context,
                        tg_list=["https://api.hirify.me/go/tg1"],
                        email_list=[],
                        url_list=["https://api.hirify.me/go/em1", "https://api.hirify.me/go/ats1"],
                    )
                self.assertEqual(tgs, ["@recruiter_hr"])
                self.assertEqual(emails, ["hr@acme.dev"])
                self.assertEqual(urls, ["https://boards.greenhouse.io/acme/jobs/777"])

                browser.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
