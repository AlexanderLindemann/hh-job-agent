"""
Tests for universal_agent.py:
- Semantic DOM extraction across Tilda/floating-placeholder forms, flat <form> labels, and visual-overlay cards
- Safety guards in _perform_file_upload (no clicking navigation links / non-file inputs / submit buttons)
- Pre-verification skip for navigation <a href> links even when a fallback form has empty required fields
- Direct mailto:/tg:// handoff via on_known_platform_redirect
- Post-submit neural proof runs even when on_known_platform_redirect is supplied and does not redirect
- Failed actions are properly recorded when on_known_platform_redirect is supplied
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

from agents import universal_agent


def _join_messages(messages) -> str:
    return "\n".join(
        m.get("content", "") if isinstance(m.get("content"), str) else str(m.get("content", ""))
        for m in (messages or [])
    )


def _make_llm_response(payload: dict):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )


def test_dom_extraction_floating_placeholders_and_overlay_cards():
    html = """
    <html>
    <head><style>
      .card-wrap { position: relative; width: 320px; height: 220px; }
      .card-title { position: absolute; left: 20px; top: 20px; font-size: 20px; }
      .card-sub { position: absolute; left: 20px; top: 60px; font-size: 14px; }
      .card-overlay { position: absolute; inset: 0; display: block; width: 320px; height: 220px; }
    </style></head>
    <body>
      <nav>
        <a href="/careers">Карьера</a>
      </nav>
      <section class="card-wrap">
        <div class="card-title">Java Developer</div>
        <div class="card-sub">Открыто вакансий: 5</div>
        <a class="card-overlay" href="/ru/vacancy/java-developer"> </a>
      </section>
      <form id="tilda-like">
        <div class="t-input-group">
          <div class="t-input-block">
            <input aria-label="name" type="text" name="Name" data-tilda-req="1">
            <div class="t-input__vis-ph">Имя Фамилия</div>
            <div class="t-input-error"></div>
          </div>
        </div>
        <div class="t-input-group">
          <div class="t-input-block">
            <input aria-label="email" type="email" name="Email" data-tilda-req="1">
            <div class="t-input__vis-ph">Рабочая почта</div>
            <div class="t-input-error"></div>
          </div>
        </div>
        <div class="t-input-group">
          <div class="t-input-block">
            <input aria-label="phone" type="tel" name="Phone" data-tilda-req="1">
            <div class="t-input__vis-ph">Телефон</div>
          </div>
        </div>
        <div class="t-input-group">
          <div class="t-input-block">
            <input aria-label="oneline" type="text" name="Links" data-tilda-req="1">
            <div class="t-input__vis-ph">Linkedin, github, резюме</div>
          </div>
        </div>
        <div class="t-input-group">
          <div class="t-input-block">
            <textarea aria-label="textarea" name="Msg"></textarea>
            <div class="t-input__vis-ph">Ваше сообщение</div>
          </div>
        </div>
        <div class="t-input-group">
          <label><input type="checkbox" name="Checkbox" value="yes" checked><span>Я согласен на обработку ПДн</span></label>
        </div>
        <button type="submit">Отправить</button>
      </form>
      <form id="flat-form">
        <label>Flat Name</label><input type="text" name="flat_name" required>
        <label>Flat Email</label><input type="email" name="flat_email" required>
      </form>
    </body>
    </html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html)
            elements, _, _, _ = universal_agent.extract_semantic_state(page)
        finally:
            browser.close()

    by_href = {e["href"]: e for e in elements if e.get("href")}
    assert "Java Developer" in by_href["/ru/vacancy/java-developer"]["label"], by_href["/ru/vacancy/java-developer"]
    assert "Открыто вакансий: 5" in by_href["/ru/vacancy/java-developer"]["label"]

    inputs = [e for e in elements if e["tag"] in ("input", "textarea")]
    labels = [e["label"] for e in inputs]
    assert labels[:6] == [
        "Имя Фамилия",
        "Рабочая почта",
        "Телефон",
        "Linkedin, github, резюме",
        "Ваше сообщение",
        "Я согласен на обработку ПДн",
    ], f"Shifted/wrong labels: {labels}"
    assert inputs[0]["required"] is True
    assert inputs[1]["expects"] == "EMAIL"
    assert inputs[2]["expects"] == "PHONE"
    assert labels[6:8] == ["Flat Name", "Flat Email"], f"Flat sibling labels failed: {labels[6:8]}"
    print("✓ test_dom_extraction_floating_placeholders_and_overlay_cards")


def test_perform_file_upload_guards_and_success():
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content("""
                <html><body>
                  <a id="nav-link" href="/ru/vacancy">Карьера</a>
                  <input id="txt" type="text" placeholder="Name">
                  <button id="sub" type="submit">Отправить</button>
                  <input id="cv" type="file">
                </body></html>
                """)
                elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
                by_tag_href = {(e["tag"], e["type"], e["href"]): e for e in elements}

                nav_el = by_tag_href[("a", "", "/ru/vacancy")]
                txt_el = by_tag_href[("input", "text", "")]
                sub_el = by_tag_href[("button", "submit", "")]
                cv_el = by_tag_href[("input", "file", "")]

                ok_nav, msg_nav = universal_agent._perform_file_upload(
                    page, frame_map[nav_el["id"]], frame_map[nav_el["id"]].locator(f'[data-agent-id="{nav_el["id"]}"]').first, nav_el, pdf_path
                )
                assert not ok_nav and "navigation link" in msg_nav
                assert page.url == "about:blank"

                ok_txt, msg_txt = universal_agent._perform_file_upload(
                    page, frame_map[txt_el["id"]], frame_map[txt_el["id"]].locator(f'[data-agent-id="{txt_el["id"]}"]').first, txt_el, pdf_path
                )
                assert not ok_txt and "not a file input" in msg_txt

                ok_sub, msg_sub = universal_agent._perform_file_upload(
                    page, frame_map[sub_el["id"]], frame_map[sub_el["id"]].locator(f'[data-agent-id="{sub_el["id"]}"]').first, sub_el, pdf_path
                )
                assert not ok_sub and "submit button" in msg_sub

                ok_cv, msg_cv = universal_agent._perform_file_upload(
                    page, frame_map[cv_el["id"]], frame_map[cv_el["id"]].locator(f'[data-agent-id="{cv_el["id"]}"]').first, cv_el, pdf_path
                )
                assert ok_cv and msg_cv.startswith("CV attached:") and pdf_path.split("/")[-1] in msg_cv
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_perform_file_upload_guards_and_success")


def test_file_input_section_context_distinguishes_resume_vs_cover_letter():
    """
    Два одинаковых file-виджета 'Attach' (resume и cover letter) должны получать
    разные [FILE_UPLOAD_SECTION] по заголовку секции выше виджета — LLM сможет
    определить, куда класть резюме (правило AGENTS.md: семантика через LLM, контекст структурный).
    """
    html = """
    <html><body><form>
      <div id="resume-section">
        <div class="question">Resume/CV is required</div>
        <label for="cv">Attach</label>
        <input id="cv" type="file">
      </div>
      <div id="cover-section" style="margin-top:120px;">
        <div class="question">Cover letter</div>
        <label for="cl">Attach</label>
        <input id="cl" type="file">
      </div>
    </form></body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            file_els = [e for e in elements if e["tag"] == "input" and e.get("type") == "file"]
            assert len(file_els) == 2, file_els
            by_agent_id = {e["id"]: e for e in file_els}
            contexts = {e.get("fileContext", "") for e in file_els}
            assert len(contexts) == 2, f"Одинаковый контекст у виджетов: {contexts}"
            joined = " | ".join(contexts)
            assert "Resume/CV is required" in joined and "Cover letter" in joined, joined

            rendered = universal_agent.format_elements_for_llm(elements)
            assert "[FILE_UPLOAD_SECTION" in rendered, rendered[:500]
            for ctx in contexts:
                assert ctx in rendered, (ctx, rendered[:500])
        finally:
            browser.close()
    print("✓ test_file_input_section_context_distinguishes_resume_vs_cover_letter")


def test_navigation_link_not_blocked_and_direct_mailto_handoff():
    html_portal = """
    <html><body>
      <h1>Вакансии</h1>
      <a id="java-vac" href="#java-section">Java Developer</a>
      <a id="tg-contact" href="mailto:hr@dcloud.tech">hr@dcloud.tech</a>
      <form>
        <input type="text" name="Name" placeholder="Имя" required>
        <button type="submit">Отправить</button>
      </form>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    redirected_urls = []

    def fake_redirect_cb(url: str):
        redirected_urls.append(url)
        return True, f"Routed to {url}"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_portal)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                java_el = next(e for e in elements if e.get("href") == "#java-section")
                mail_el = next(e for e in elements if e.get("href") == "mailto:hr@dcloud.tech")

                llm_decisions = [
                    _make_llm_response({
                        "thought": "Click matching Java vacancy link despite fallback form below.",
                        "action": "click",
                        "element_id": java_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": False,
                    }),
                    _make_llm_response({
                        "thought": "Click direct recruiter mailto link.",
                        "action": "click",
                        "element_id": mail_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": False,
                    }),
                ]

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=llm_decisions), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "test@example.com", "name": "Александр Линдеманн", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Здравствуйте!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Java Developer",
                        company="Dcloud",
                        max_steps=4,
                        dry_run=False,
                        lang="ru",
                        on_known_platform_redirect=fake_redirect_cb,
                    )
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    assert ok is True
    assert redirected_urls == ["mailto:hr@dcloud.tech"], redirected_urls
    assert "mailto:hr@dcloud.tech" in reason
    print("✓ test_navigation_link_not_blocked_and_direct_mailto_handoff")


def test_post_submit_audit_runs_with_redirect_callback_and_ajax_form():
    html_ajax = """
    <html><body>
      <form onsubmit="event.preventDefault(); document.getElementById('ok').style.display='block';">
        <input type="text" name="Name" placeholder="Имя Фамилия" required>
        <input type="email" name="Email" placeholder="Рабочая почта" required>
        <button type="submit">Отправить</button>
      </form>
      <div id="ok" style="display:none;">Спасибо! Заявка отправлена</div>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_ajax)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                name_el = next(e for e in elements if e["label"] == "Имя Фамилия")
                email_el = next(e for e in elements if e["label"] == "Рабочая почта")
                sub_el = next(e for e in elements if e["tag"] == "button")

                llm_decisions = [
                    _make_llm_response({
                        "thought": "Fill Name and Email in one batch.",
                        "action": "batch_fill",
                        "fields": [
                            {"element_id": name_el["id"], "value": "Александр Линдеманн", "action": "fill"},
                            {"element_id": email_el["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                        ],
                    }),
                    _make_llm_response({
                        "thought": "Click Submit.",
                        "action": "click",
                        "element_id": sub_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    }),
                ]

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=llm_decisions), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Спасибо! Заявка отправлена", "OK")) as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Александр Линдеманн", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Добрый день!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Team Lead Java Backend",
                        company="Dcloud",
                        max_steps=4,
                        dry_run=False,
                        lang="ru",
                        on_known_platform_redirect=lambda u: (False, "should not redirect"),
                    )
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    assert ok is True, reason
    assert "Спасибо! Заявка отправлена" in reason
    mock_proof.assert_called_once()
    print("✓ test_post_submit_audit_runs_with_redirect_callback_and_ajax_form")


def test_sr_only_checkbox_portal_listbox_and_stagnation_vision():
    html_uzum_like = """
    <html>
    <head><style>
      .sr-cb { position: absolute; width: 1px; height: 1px; opacity: 0; left: -9999px; }
      .hidden-menu { display: none; }
      .portal-listbox { position: fixed; top: 100px; left: 100px; width: 220px; height: 150px; overflow-y: auto; background: #fff; }
    </style></head>
    <body>
      <header>
        <div class="dropdown_menu hidden-menu">
          <button>Команды</button>
        </div>
        <div>
          <input type="checkbox" tabindex="-1" name="dropdown-controller" style="opacity:0">
          <button type="button" aria-haspopup="listbox" aria-expanded="false">Команды</button>
        </div>
      </header>
      <main>
        <div>
          <input type="checkbox" tabindex="-1" name="dropdown-controller" style="opacity:0">
          <button id="country-btn" type="button" aria-haspopup="listbox" aria-expanded="false"
                  onclick="document.getElementById('portal').style.display='block'; this.setAttribute('aria-expanded','true');">+998</button>
        </div>
        <div class="cb-wrap">
          <input id="consent" class="sr-cb" type="checkbox" name="consent" required>
          <label for="consent">Я соглашаюсь <a href="#terms">Пользовательского соглашения</a></label>
        </div>
        <button id="sub-btn" type="submit" onclick="document.getElementById('done').style.display='block'">Отправить</button>
        <div id="done" style="display:none;">Отклик отправлен</div>
      </main>
      <ul id="portal" class="portal-listbox" role="listbox" style="display:none;">
        <li role="option" onclick="document.getElementById('country-btn').innerText='Kazakhstan +7'; document.getElementById('portal').style.display='none';">Kazakhstan +7</li>
        <li role="option" onclick="document.getElementById('country-btn').innerText='Russia +7'; document.getElementById('portal').style.display='none';">Russia +7</li>
        <li role="option" onclick="document.getElementById('country-btn').innerText='Uzbekistan +998'; document.getElementById('portal').style.display='none';">Uzbekistan +998</li>
      </ul>
    </body>
    </html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html_uzum_like)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)

            checkboxes = [e for e in elements if e["type"] == "checkbox"]
            assert len(checkboxes) == 1, f"Expected only #consent checkbox, got: {checkboxes}"
            consent_el = checkboxes[0]

            c_loc = frame_map[consent_el["id"]].locator(f'[data-agent-id="{consent_el["id"]}"]').first
            ok_chk, msg_chk = universal_agent._perform_check(frame_map[consent_el["id"]], c_loc, consent_el["id"], consent_el, True)
            assert ok_chk and msg_chk == "checked", (ok_chk, msg_chk)
            assert page.locator("#consent").is_checked() is True
            assert "#terms" not in page.url

            country_el = next(e for e in elements if e["isCombobox"] and "+998" in (e.get("label") or ""))
            s_loc = frame_map[country_el["id"]].locator(f'[data-agent-id="{country_el["id"]}"]').first
            ok_sel, msg_sel = universal_agent._perform_select(page, frame_map[country_el["id"]], s_loc, country_el["id"], country_el, "Russia (+7)")
            assert ok_sel, msg_sel
            assert page.locator("#country-btn").inner_text().strip() == "Russia +7"

            page.set_content("""
            <html><body>
              <input id="cb" class="sr-cb" type="checkbox" style="position:absolute;left:-9999px;width:1px;height:1px;" required>
              <label for="cb">Согласие</label>
              <button type="submit">Отправить</button>
            </body></html>
            """)
            captured_prompts = []

            def fake_llm(client, model, messages, **kwargs):
                captured_prompts.append(_join_messages(messages))
                idx = len(captured_prompts)
                if idx in (1, 2):
                    return _make_llm_response({"thought": "bad batch", "action": "batch_fill", "fields": []})
                if idx == 3:
                    elems_now, _, _, _ = universal_agent.extract_semantic_state(page)
                    cb_now = next(e for e in elems_now if e["type"] == "checkbox")
                    return _make_llm_response({"thought": "check consent", "action": "batch_fill", "element_id": cb_now["id"], "fields": []})
                return _make_llm_response({"thought": "abort test", "action": "abort"})

            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                tf.write(b"%PDF-1.4 test")
                tmp_pdf = tf.name
            try:
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.advise_stuck_agent_visually", return_value="Check the consent checkbox at the bottom.") as mock_vis, \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name": "Тест Тест", "name_en": "Test Test"},
                        cover_letter="Hi",
                        pdf_path=tmp_pdf,
                        qa_cfg={},
                        vacancy_title="Java",
                        company="Uzum",
                        max_steps=4,
                        dry_run=True,
                        lang="ru",
                    )
            finally:
                if os.path.exists(tmp_pdf):
                    os.remove(tmp_pdf)

            mock_vis.assert_called_once()
            assert "STAGNATION ALERT" in captured_prompts[2]
            assert "Check the consent checkbox at the bottom." in captured_prompts[2]
            assert page.locator("#cb").is_checked() is True
        finally:
            browser.close()
    print("✓ test_sr_only_checkbox_portal_listbox_and_stagnation_vision")


def test_pending_submit_waits_and_records_batch_failures():
    from ats.vision_inspector import SubmissionAuditResult

    html_pending = """
    <html><body>
      <form onsubmit="event.preventDefault();">
        <input type="text" name="Name" placeholder="Имя" required>
        <button id="bad-sel" type="button" aria-haspopup="listbox" aria-expanded="false">Роль</button>
        <button type="submit">Откликнуться</button>
      </form>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    captured_finalize = {}

    def _capture_finalize(**kwargs):
        captured_finalize.update(kwargs)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_pending)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                name_el = next(e for e in elements if e["label"] == "Имя")
                sel_el = next(e for e in elements if e["isCombobox"])
                sub_el = next(e for e in elements if e["tag"] == "button" and e.get("type") == "submit")

                llm_decisions = [
                    _make_llm_response({
                        "thought": "Fill name and attempt role dropdown.",
                        "action": "batch_fill",
                        "fields": [
                            {"element_id": name_el["id"], "value": "Александр", "action": "fill"},
                            {"element_id": sel_el["id"], "value": "NonExistentRole", "action": "select"},
                        ],
                    }),
                    _make_llm_response({
                        "thought": "Submit application.",
                        "action": "click",
                        "element_id": sub_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    }),
                ]
                audit_sequence = [
                    SubmissionAuditResult(False, "None", "Отправляем, пожалуйста, не закрывайте окно", is_pending=True),
                    SubmissionAuditResult(True, "Отклик отправлен", "Спасибо за отклик!"),
                ]

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=llm_decisions), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=audit_sequence) as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning", side_effect=_capture_finalize), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name": "Александр Линдеманн", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Java",
                        company="Uzum",
                        max_steps=4,
                        dry_run=False,
                        lang="ru",
                    )
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    assert ok is True, reason
    assert "Отклик отправлен" in reason
    assert mock_proof.call_count == 2
    assert captured_finalize.get("steps_taken") == 2
    batch_ev = captured_finalize["trajectory_history"][0]
    failed_entries = [m for m in batch_ev["element_meta"] if m.get("status") == "fail"]
    assert len(failed_entries) == 1 and failed_entries[0].get("value_hint") == "NonExistentRole", batch_ev
    print("✓ test_pending_submit_waits_and_records_batch_failures")


def test_audit_does_not_false_positive_on_negated_reason_and_nav_links():
    from unittest.mock import MagicMock
    from ats import vision_inspector

    mock_page = MagicMock()
    mock_page.url = "https://dcloud.tech/ru/about"
    mock_page.title.return_value = "About Us"
    mock_page.inner_text.return_value = "О компании Dcloud"
    mock_page.locator.return_value.count.return_value = 0
    mock_page.query_selector.return_value = None

    negated_vision_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
            "is_genuinely_submitted": False,
            "is_submission_pending": False,
            "is_captcha_active": False,
            "captcha_type": "none",
            "confidence": 10,
            "proof_evidence": "None",
            "has_validation_errors": False,
            "error_details": "None",
            "reason": "The provided image is a screenshot of the 'About Us' page. Therefore, no application was submitted.",
        })))]
    )

    with patch("core.browser_streamer.capture_page_screenshot", return_value=b"fake-png"), \
         patch.object(vision_inspector, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
         patch.object(vision_inspector, "safe_chat_completion", return_value=negated_vision_resp):
        res = vision_inspector.audit_submission_visual_proof(
            page=mock_page,
            client=object(),
            vision_model="mock-vision",
            text_model="mock-text",
        )
    assert res.is_confirmed is False, res
    assert res.proof_quote == "None", res

    html_nav = """
    <html><body>
      <h1>Карьера</h1>
      <a id="vac-link" href="#java">Java Developer</a>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_nav)
                elems, _, _, _ = universal_agent.extract_semantic_state(page)
                vac_el = next(e for e in elems if e.get("href") == "#java")

                decisions = [
                    _make_llm_response({
                        "thought": "Open Java vacancy page",
                        "action": "click",
                        "element_id": vac_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": False,
                    }),
                    _make_llm_response({"thought": "No form found, abort", "action": "abort"}),
                ]
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=decisions), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof") as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, _ = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name": "Тест", "name_en": "Test"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Java",
                        company="Dcloud",
                        max_steps=4,
                        dry_run=False,
                        lang="ru",
                    )
                assert ok is False
                mock_proof.assert_not_called()
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    print("✓ test_audit_does_not_false_positive_on_negated_reason_and_nav_links")


def test_skips_auth_or_registration_wall_without_password_in_prompt():
    html_auth = """
    <html><body>
      <h1>Sign in or Create Account to Apply</h1>
      <p>To apply for Senior Java Engineer, please register an account or log in first.</p>
      <form>
        <input type="email" name="email" placeholder="Email" required>
        <input type="password" name="password" placeholder="Password" required>
        <button type="submit">Create Account &amp; Continue</button>
      </form>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    captured_prompts = []

    def fake_llm(*args, **kwargs):
        captured_prompts.append(_join_messages(kwargs.get("messages")))
        return _make_llm_response({
            "thought": "Page requires creating an account / logging in with password before applying.",
            "action": "skip_auth",
            "requires_auth_or_registration": True,
            "element_id": None,
            "value": "",
            "is_advancing": False,
            "is_final_submit": False,
        })

    outcome_meta = {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_auth)

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof") as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning") as mock_pb, \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={
                            "email": "test@example.com",
                            "name": "Александр Линдеманн",
                            "name_en": "Aleksandr Lindemann",
                            "account_password": "SecretPassword123!",
                        },
                        cover_letter="Здравствуйте!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Senior Java Engineer",
                        company="Acme",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                        outcome_meta=outcome_meta,
                    )
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    assert ok is False
    assert outcome_meta.get("status") == "skipped_auth", outcome_meta
    assert "регистрац" in reason.lower() or "авторизац" in reason.lower(), reason
    assert len(captured_prompts) == 1
    assert "SecretPassword123!" not in captured_prompts[0]
    assert "Password (for registration or login)" not in captured_prompts[0]
    assert "NO REGISTRATION OR LOGIN" in captured_prompts[0]
    assert "Visible Page Text Excerpt:" in captured_prompts[0]
    assert "register an account or log in first" in captured_prompts[0]
    mock_proof.assert_not_called()
    mock_pb.assert_not_called()
    print("✓ test_skips_auth_or_registration_wall_without_password_in_prompt")


def test_scrollable_searchable_combobox_and_missing_option_reporting():
    countries = [f"Country_{i:02d}" for i in range(1, 51)] + ["Vietnam", "Zambia"]
    options_html = "".join(
        f'<div role="option" class="opt-item" style="height:32px;cursor:pointer;" data-val="{c}">{c}</div>'
        for c in countries
    )
    html_scrollable = f"""
    <html><body>
      <label for="country-btn">Current country</label>
      <button id="country-btn" type="button" role="combobox" aria-expanded="false" aria-controls="country-lb" data-placeholder="">Select country</button>
      <div id="country-lb" role="listbox" style="display:none; border:1px solid #ccc; width:240px;">
        <div id="nested-viewport" style="max-height:140px; overflow-y:auto;">
          {options_html}
        </div>
      </div>
      <script>
        const btn = document.getElementById('country-btn');
        const lb = document.getElementById('country-lb');
        btn.addEventListener('click', () => {{
          const open = btn.getAttribute('aria-expanded') === 'true';
          btn.setAttribute('aria-expanded', open ? 'false' : 'true');
          lb.style.display = open ? 'none' : 'block';
        }});
        lb.querySelectorAll('[role="option"]').forEach(opt => {{
          opt.addEventListener('click', () => {{
            btn.textContent = opt.getAttribute('data-val');
            btn.removeAttribute('data-placeholder');
            btn.setAttribute('aria-expanded', 'false');
            lb.style.display = 'none';
          }});
        }});
      </script>
    </body></html>
    """

    html_searchable = """
    <html><body>
      <label>Country</label>
      <button id="s-btn" type="button" role="combobox" aria-expanded="false" aria-controls="s-pop" data-placeholder="">Select country</button>
      <div id="s-pop" style="display:none; border:1px solid #ccc; width:240px;">
        <input id="s-input" type="text" placeholder="Search country..." />
        <div role="listbox" id="s-list">
          <div role="option" data-val="Germany">Germany</div>
          <div role="option" data-val="Poland">Poland</div>
          <div role="option" data-val="France">France</div>
        </div>
      </div>
      <script>
        const sBtn = document.getElementById('s-btn');
        const sPop = document.getElementById('s-pop');
        const sInp = document.getElementById('s-input');
        const opts = Array.from(document.querySelectorAll('#s-list [role="option"]'));
        sBtn.addEventListener('click', () => {
          const open = sBtn.getAttribute('aria-expanded') === 'true';
          sBtn.setAttribute('aria-expanded', open ? 'false' : 'true');
          sPop.style.display = open ? 'none' : 'block';
        });
        sInp.addEventListener('input', () => {
          const q = sInp.value.toLowerCase();
          opts.forEach(o => {
            o.style.display = o.textContent.toLowerCase().includes(q) ? 'block' : 'none';
          });
        });
        opts.forEach(o => {
          o.addEventListener('click', () => {
            sBtn.textContent = o.getAttribute('data-val');
            sBtn.removeAttribute('data-placeholder');
            sBtn.setAttribute('aria-expanded', 'false');
            sPop.style.display = 'none';
          });
        });
      </script>
    </body></html>
    """

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html_scrollable)
            elems, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            cb = next(e for e in elems if e.get("isCombobox"))
            assert cb["value"] == "" and cb["placeholder"] == "Select country", cb
            loc = frame_map[cb["id"]].locator(f'[data-agent-id="{cb["id"]}"]').first
            ok, msg = universal_agent._perform_select(page, frame_map[cb["id"]], loc, cb["id"], cb, "Vietnam")
            assert ok, msg
            elems_after, _, _, _ = universal_agent.extract_semantic_state(page)
            cb_after = next(e for e in elems_after if e.get("isCombobox"))
            assert cb_after["value"] == "Vietnam", cb_after

            page2 = browser.new_page()
            page2.set_content(html_searchable)
            elems2, fm2, _, _ = universal_agent.extract_semantic_state(page2)
            cb2 = next(e for e in elems2 if e.get("isCombobox"))
            loc2 = fm2[cb2["id"]].locator(f'[data-agent-id="{cb2["id"]}"]').first
            ok_miss, msg_miss = universal_agent._perform_select(page2, fm2[cb2["id"]], loc2, cb2["id"], cb2, "Vietnam")
            assert not ok_miss
            assert "Germany" in msg_miss and "Poland" in msg_miss, msg_miss

            elems2b, fm2b, _, _ = universal_agent.extract_semantic_state(page2)
            cb2b = next(e for e in elems2b if e.get("isCombobox"))
            loc2b = fm2b[cb2b["id"]].locator(f'[data-agent-id="{cb2b["id"]}"]').first
            ok_eu, msg_eu = universal_agent._perform_select(page2, fm2b[cb2b["id"]], loc2b, cb2b["id"], cb2b, "Poland")
            assert ok_eu, msg_eu
            elems2c, _, _, _ = universal_agent.extract_semantic_state(page2)
            cb2c = next(e for e in elems2c if e.get("isCombobox"))
            assert cb2c["value"] == "Poland", cb2c
        finally:
            browser.close()
    print("✓ test_scrollable_searchable_combobox_and_missing_option_reporting")


def test_vision_filter_preserves_unselected_combobox_error():
    from ats import form_auditor

    html_form = """
    <html><body>
      <form>
        <input type="text" value="Aleksandr Lindemann" required />
        <button id="country" type="button" role="combobox" data-placeholder="">Select country</button>
        <button type="submit">Submit application</button>
      </form>
    </body></html>
    """
    vis_resp = _make_llm_response({
        "is_visually_ready": False,
        "has_visual_errors": True,
        "error_descriptions": ["The 'Select country' field is unselected/empty."],
        "summary": "Не выбрана страна",
    })

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html_form)
            with patch("core.browser_streamer.capture_page_screenshot", return_value=b"fake-png"), \
                 patch.object(form_auditor, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
                 patch.object(form_auditor, "safe_chat_completion", return_value=vis_resp) as mock_llm:
                is_clean, errs, _ = form_auditor.audit_step_visually(page, llm_client=object(), vision_model="mock-vision")
            assert is_clean is False, f"Expected unselected combobox error to be preserved, got is_clean={is_clean}"
            assert len(errs) == 1 and "Select country" in errs[0], errs
            assert mock_llm.call_args.kwargs.get("task_name") == "form_visual_audit"
        finally:
            browser.close()
    print("✓ test_vision_filter_preserves_unselected_combobox_error")


def test_shadow_dom_form_extraction_and_interaction():
    html_shadow = """
    <html><body>
      <header><a href="/jobs">Back to jobs</a></header>
      <div id="application-root"></div>
      <script>
        const host = document.getElementById('application-root');
        const shadow = host.attachShadow({ mode: 'open' });
        shadow.innerHTML = `
          <form>
            <h1>Application Form</h1>
            <div>
              <label for="s-name">Full name</label>
              <input id="s-name" type="text" required />
            </div>
            <div>
              <label for="s-email">Email</label>
              <input id="s-email" type="email" required />
            </div>
            <div>
              <label for="s-consent">I agree to terms</label>
              <input id="s-consent" type="checkbox" />
            </div>
            <button type="submit">Apply</button>
          </form>
        `;
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html_shadow)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            labels = [e.get("label") for e in elements]
            assert any("Full name" in lbl for lbl in labels), labels
            assert any("Email" in lbl for lbl in labels), labels
            assert any("I agree to terms" in lbl for lbl in labels), labels
            assert any((e.get("text") or "") == "Apply" for e in elements), elements

            h1_str, body_snippet = universal_agent._extract_visible_text_and_h1_deep(page)
            assert "Application Form" in h1_str, h1_str
            assert "Full name" in body_snippet, body_snippet

            consent_el = next(e for e in elements if "I agree to terms" in (e.get("label") or ""))
            cid = consent_el["id"]
            c_frame = frame_map[cid]
            c_loc = c_frame.locator(f'[data-agent-id="{cid}"]').first
            ok_chk, msg_chk = universal_agent._perform_check(c_frame, c_loc, cid, consent_el, want_checked=True)
            assert ok_chk is True, msg_chk
            assert universal_agent._is_toggle_checked_in_dom(c_frame, cid) is True
        finally:
            browser.close()
    print("✓ test_shadow_dom_form_extraction_and_interaction")


def test_url_ping_pong_does_not_reset_progress():
    visited = {"https://example.com/job/1", "https://example.com/job/1/apply"}
    ev_ping_pong = {
        "step_success": True,
        "action_type": "click",
        "url_before": "https://example.com/job/1/apply",
        "url_after": "https://example.com/job/1",
        "has_form_before": False,
        "has_form_after": False,
    }
    assert universal_agent._compute_step_progress(ev_ping_pong, visited_urls=visited) is False
    ev_new_url = dict(ev_ping_pong, url_after="https://example.com/job/1/step2")
    assert universal_agent._compute_step_progress(ev_new_url, visited_urls=visited) is True
    print("✓ test_url_ping_pong_does_not_reset_progress")


def test_consent_checkboxes_and_static_data_placeholder_combobox():
    from ats import form_auditor

    html_form = """
    <html><body>
      <form id="app-form">
        <div>
          <label for="name">Full name*</label>
          <input id="name" type="text" value="Aleksandr Lindemann" required />
        </div>
        <div>
          <label for="loc-btn">What is your current location?*</label>
          <button id="loc-btn" type="button" role="combobox" data-placeholder="Select location">Remote, Oregon, United States</button>
        </div>
        <div>
          <input id="req-consent" type="checkbox" required />
          <label for="req-consent">I agree to the Privacy Policy*</label>
        </div>
        <div>
          <input id="hidden-consent" type="checkbox" style="display:none;" />
          <label for="hidden-consent">Accept terms and conditions</label>
        </div>
        <div id="role-consent" role="checkbox" aria-checked="false" aria-required="true" tabindex="0">Confirm data processing</div>
        <button id="submit-btn" type="submit">Apply now</button>
      </form>
      <script>
        const rc = document.getElementById('role-consent');
        rc.addEventListener('click', () => {
          const cur = rc.getAttribute('aria-checked') === 'true';
          rc.setAttribute('aria-checked', cur ? 'false' : 'true');
        });
      </script>
    </body></html>
    """
    vis_resp = _make_llm_response({
        "is_visually_ready": False,
        "has_visual_errors": True,
        "error_descriptions": ["The consent checkbox is unchecked."],
        "summary": "Чекбокс согласия не отмечен",
    })

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html_form)

            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            loc_el = next(e for e in elements if e.get("isCombobox") and "location" in (e.get("label") or "").lower())
            assert loc_el["value"] == "Remote, Oregon, United States", loc_el

            req_cb = next(e for e in elements if "Privacy Policy" in (e.get("label") or ""))
            assert req_cb["value"] == "" and req_cb["checked"] is False and req_cb["required"] is True, req_cb

            hid_cb = next(e for e in elements if "Accept terms" in (e.get("label") or ""))
            assert hid_cb["checked"] is False, hid_cb

            role_cb = next(e for e in elements if e.get("role") == "checkbox")
            assert role_cb["checked"] is False and role_cb["required"] is True, role_cb

            formatted = universal_agent.format_elements_for_llm(elements)
            assert "[UNCHECKED] *REQUIRED_EMPTY*" in formatted, formatted

            ok_hid, msg_hid = universal_agent._perform_check(
                frame_map[hid_cb["id"]],
                frame_map[hid_cb["id"]].locator(f'[data-agent-id="{hid_cb["id"]}"]').first,
                hid_cb["id"], hid_cb, want_checked=True,
            )
            assert ok_hid is True, msg_hid
            assert universal_agent._is_toggle_checked_in_dom(frame_map[hid_cb["id"]], hid_cb["id"]) is True

            ok_role, msg_role = universal_agent._perform_check(
                frame_map[role_cb["id"]],
                frame_map[role_cb["id"]].locator(f'[data-agent-id="{role_cb["id"]}"]').first,
                role_cb["id"], role_cb, want_checked=True,
            )
            assert ok_role is True, msg_role
            assert universal_agent._is_toggle_checked_in_dom(frame_map[role_cb["id"]], role_cb["id"]) is True

            with patch("core.browser_streamer.capture_page_screenshot", return_value=b"fake-png"), \
                 patch.object(form_auditor, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
                 patch.object(form_auditor, "safe_chat_completion", return_value=vis_resp):
                is_clean, errs, _ = form_auditor.audit_step_visually(page, llm_client=object(), vision_model="mock-vision")
            assert is_clean is False and len(errs) == 1, (is_clean, errs)
        finally:
            browser.close()
    print("✓ test_consent_checkboxes_and_static_data_placeholder_combobox")


def test_radix_companion_checkbox_wrapper_div_and_submit_stagnation():
    html_radix = """
    <html><body>
      <form id="app">
        <div data-testid="">
          <label for="loc-inp">What is your current location?*</label>
          <input id="loc-inp" type="text" value="Remote" required />
        </div>
        <div class="consent-row">
          <button type="button" role="checkbox" aria-checked="false" data-state="unchecked" value="on" id="radix-btn"></button>
          <input aria-hidden="true" tabindex="-1" type="checkbox" value="on" style="position:absolute;pointer-events:none;opacity:0;" />
          <span>I agree to the terms and conditions &amp; privacy policy</span>
        </div>
        <button id="submit-btn" type="submit">Apply now</button>
      </form>
      <script>
        const rb = document.getElementById('radix-btn');
        rb.addEventListener('click', () => {
          const nxt = rb.getAttribute('aria-checked') !== 'true';
          rb.setAttribute('aria-checked', nxt ? 'true' : 'false');
          rb.setAttribute('data-state', nxt ? 'checked' : 'unchecked');
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html_radix)
            elems, fmap, _, _ = universal_agent.extract_semantic_state(page)
            cbs = [e for e in elems if e.get("type") == "checkbox" or e.get("role") == "checkbox"]
            assert len(cbs) == 1, cbs
            assert cbs[0]["role"] == "checkbox", cbs[0]
            assert "terms and conditions" in cbs[0]["label"].lower(), cbs[0]
            assert not any(e["tag"] == "div" and e.get("required") for e in elems), elems

            ok_chk, msg_chk = universal_agent._perform_check(
                fmap[cbs[0]["id"]],
                fmap[cbs[0]["id"]].locator(f'[data-agent-id="{cbs[0]["id"]}"]').first,
                cbs[0]["id"], cbs[0], want_checked=True,
            )
            assert ok_chk and msg_chk == "checked", (ok_chk, msg_chk)
            assert universal_agent._is_toggle_checked_in_dom(fmap[cbs[0]["id"]], cbs[0]["id"]) is True
        finally:
            browser.close()
    print("✓ test_radix_companion_checkbox_wrapper_div_and_submit_stagnation")


def test_dropdown_handler_llm_semantic_match_react_chip_and_phone_code():
    html_syberry_like = """
    <html><body>
      <form>
        <div class="field-row">
          <label for="country-inp">Country of residence</label>
          <div class="rs-control" id="country-ctrl">
            <div class="rs-value-container">
              <div class="rs-single-value" id="country-chip" style="display:none;"></div>
              <div class="rs-input-wrap">
                <input id="country-inp" role="combobox" aria-expanded="false" aria-controls="country-menu" type="text" value="" />
              </div>
            </div>
          </div>
          <div id="country-menu" role="listbox" style="display:none; border:1px solid #ccc; width:240px;">
            <div role="option" data-v="Germany">Germany</div>
            <div role="option" data-v="Poland">Poland</div>
            <div role="option" data-v="Vietnam">Vietnam</div>
          </div>
        </div>

        <div class="field-row">
          <label for="eng-inp">English level</label>
          <div class="rs-control" id="eng-ctrl">
            <div class="rs-value-container">
              <div class="rs-single-value" id="eng-chip" style="display:none;"></div>
              <div class="rs-input-wrap">
                <input id="eng-inp" role="combobox" aria-expanded="false" aria-controls="eng-menu" type="text" value="" />
              </div>
            </div>
          </div>
          <div id="eng-menu" role="listbox" style="display:none; border:1px solid #ccc; width:240px;">
            <div role="option" data-v="Beginner">Beginner</div>
            <div role="option" data-v="Intermediate">Intermediate</div>
            <div role="option" data-v="Upper-Intermediate">Upper-Intermediate</div>
            <div role="option" data-v="Advanced">Advanced</div>
          </div>
        </div>

        <!-- Нерелевантный блок загрузки файла с классом menu/item, который НЕ должен попасть в опции -->
        <div class="cv-preview-menu" style="border:1px solid #aaa; padding:8px;">
          <div class="cv-item">PDF Aleksandr_Lindemann_CV_en.pdf 100.7 KB</div>
        </div>

        <div class="field-row">
          <label for="phone-inp">Phone</label>
          <div class="iti">
            <div id="phone-flag" class="iti__selected-flag" role="combobox" tabindex="0" aria-expanded="false" title="United States: +1">+1</div>
            <ul id="iti-list" class="iti__country-list" role="listbox" style="display:none; border:1px solid #ccc;">
              <li class="iti__country" role="option" data-code="+1">United States (+1)</li>
              <li class="iti__country" role="option" data-code="+84">Viet Nam (+84)</li>
            </ul>
            <input id="phone-inp" type="tel" value="" />
          </div>
        </div>
      </form>
      <script>
        // Country React-Select: input.value очищается после выбора, а текст пишется в .rs-single-value
        const cInp = document.getElementById('country-inp');
        const cMenu = document.getElementById('country-menu');
        const cChip = document.getElementById('country-chip');
        cInp.addEventListener('click', () => {
          cInp.setAttribute('aria-expanded', 'true');
          cMenu.style.display = 'block';
        });
        cMenu.querySelectorAll('[role="option"]').forEach(o => {
          o.addEventListener('click', () => {
            cChip.textContent = o.getAttribute('data-v');
            cChip.style.display = 'block';
            cInp.value = '';
            cInp.setAttribute('aria-expanded', 'false');
            cMenu.style.display = 'none';
          });
        });

        // English level: при вводе несуществующей строки показывает No options; реальные опции Upper-Intermediate и т.д.
        const eInp = document.getElementById('eng-inp');
        const eMenu = document.getElementById('eng-menu');
        const eChip = document.getElementById('eng-chip');
        const eOpts = Array.from(eMenu.querySelectorAll('[role="option"]'));
        eInp.addEventListener('click', () => {
          eInp.setAttribute('aria-expanded', 'true');
          eMenu.style.display = 'block';
        });
        eInp.addEventListener('input', () => {
          const q = eInp.value.toLowerCase();
          let shown = 0;
          eOpts.forEach(o => {
            const ok = o.textContent.toLowerCase().includes(q);
            o.style.display = ok ? 'block' : 'none';
            if (ok) shown++;
          });
        });
        eOpts.forEach(o => {
          o.addEventListener('click', () => {
            eChip.textContent = o.getAttribute('data-v');
            eChip.style.display = 'block';
            eInp.value = '';
            eInp.setAttribute('aria-expanded', 'false');
            eMenu.style.display = 'none';
          });
        });

        // Phone country code picker
        const pFlag = document.getElementById('phone-flag');
        const pList = document.getElementById('iti-list');
        pFlag.addEventListener('click', () => {
          const open = pFlag.getAttribute('aria-expanded') === 'true';
          pFlag.setAttribute('aria-expanded', open ? 'false' : 'true');
          pList.style.display = open ? 'none' : 'block';
        });
        pList.querySelectorAll('[role="option"]').forEach(o => {
          o.addEventListener('click', () => {
            pFlag.textContent = o.getAttribute('data-code');
            pFlag.setAttribute('title', o.textContent);
            pFlag.setAttribute('aria-expanded', 'false');
            pList.style.display = 'none';
          });
        });
      </script>
    </body></html>
    """

    llm_calls = []

    def fake_dropdown_llm(client, model, messages, **kwargs):
        prompt = _join_messages(messages)
        llm_calls.append(prompt)
        assert "PDF Aleksandr_Lindemann_CV_en.pdf" not in prompt, f"Leak from unrelated widget: {prompt}"
        if 'Requested Value: "B2"' in prompt:
            return _make_llm_response({
                "matched_index": 2,
                "matched_option": "Upper-Intermediate",
                "search_hint": None,
                "reasoning": "B2 corresponds to Upper-Intermediate",
            })
        if 'Phone country code' in prompt:
            return _make_llm_response({
                "matched_index": 1,
                "matched_option": "Viet Nam (+84)",
                "search_hint": None,
                "reasoning": "Candidate is in Vietnam (+84)",
            })
        return _make_llm_response({"matched_index": None, "search_hint": None, "reasoning": "No match"})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html_syberry_like)
            elems, fmap, _, _ = universal_agent.extract_semantic_state(page)

            c_el = next(e for e in elems if "Country of residence" in (e.get("label") or ""))
            c_loc = fmap[c_el["id"]].locator(f'[data-agent-id="{c_el["id"]}"]').first
            with patch("ats.dropdown_handler.safe_chat_completion", side_effect=fake_dropdown_llm):
                ok_c, msg_c = universal_agent._perform_select(
                    page, fmap[c_el["id"]], c_loc, c_el["id"], c_el, "Vietnam",
                    llm_client=object(), model_name="test-model",
                )
            assert ok_c, msg_c

            e_el = next(e for e in elems if "English level" in (e.get("label") or ""))
            e_loc = fmap[e_el["id"]].locator(f'[data-agent-id="{e_el["id"]}"]').first
            with patch("ats.dropdown_handler.safe_chat_completion", side_effect=fake_dropdown_llm):
                ok_e, msg_e = universal_agent._perform_select(
                    page, fmap[e_el["id"]], e_loc, e_el["id"], e_el, "B2",
                    llm_client=object(), model_name="test-model",
                    candidate_context="English level: B2 (Upper-Intermediate)",
                )
            assert ok_e and "Upper-Intermediate" in msg_e, (ok_e, msg_e)

            p_el = next(e for e in elems if e.get("isCombobox") and "Phone country code" in (e.get("label") or ""))
            p_loc = fmap[p_el["id"]].locator(f'[data-agent-id="{p_el["id"]}"]').first
            with patch("ats.dropdown_handler.safe_chat_completion", side_effect=fake_dropdown_llm):
                ok_p, msg_p = universal_agent._perform_select(
                    page, fmap[p_el["id"]], p_loc, p_el["id"], p_el, "Vietnam",
                    llm_client=object(), model_name="test-model",
                    candidate_context="Country: Vietnam | Phone: +84833018523",
                )
            assert ok_p and "Viet Nam (+84)" in msg_p, (ok_p, msg_p)

            elems_after, _, _, _ = universal_agent.extract_semantic_state(page)
            c_after = next(e for e in elems_after if "Country of residence" in (e.get("label") or ""))
            e_after = next(e for e in elems_after if "English level" in (e.get("label") or ""))
            p_after = next(e for e in elems_after if e.get("isCombobox") and "Phone country code" in (e.get("label") or ""))
            assert c_after["value"] == "Vietnam", c_after
            assert e_after["value"] == "Upper-Intermediate", e_after
            assert "+84" in p_after["value"], p_after
            assert len(llm_calls) == 2
        finally:
            browser.close()
    print("✓ test_dropdown_handler_llm_semantic_match_react_chip_and_phone_code")


def test_format_elements_prioritizes_main_apply_links_over_giant_nav():
    nav_links = [
        {"id": i, "tag": "a", "type": "", "role": "", "href": f"/nav/{i}", "label": f"Menu {i}", "text": f"Menu {i}", "inNavOrFooter": True}
        for i in range(1, 161)
    ]
    main_apply = {
        "id": 161,
        "tag": "a",
        "type": "",
        "role": "",
        "href": "/apply-now",
        "label": "Apply for this job",
        "text": "Apply for this job",
        "inNavOrFooter": False,
    }
    formatted = universal_agent.format_elements_for_llm(nav_links + [main_apply], max_elements=140)
    assert "[161]" in formatted and "Apply for this job" in formatted, formatted[:500]
    print("✓ test_format_elements_prioritizes_main_apply_links_over_giant_nav")


def test_format_elements_marks_empty_select_unfilled_disabled_and_filled():
    city_empty = {
        "id": 1, "tag": "select", "type": "", "role": "", "label": "city",
        "value": "", "options": ["France", "Malta", "Slovenia"],
    }
    country_filled = {
        "id": 2, "tag": "select", "type": "", "role": "", "label": "country",
        "value": "Europe", "options": ["Europe", "Asia"],
    }
    city_disabled = {
        "id": 3, "tag": "select", "type": "", "role": "", "label": "city placeholder",
        "value": "", "disabled": True, "options": ["Select city"],
    }
    formatted = universal_agent.format_elements_for_llm(
        [city_empty, country_filled, city_disabled], max_elements=140
    )
    assert formatted.count("[SELECT_UNFILLED") == 1, formatted[:800]
    assert "[DISABLED]" in formatted, formatted[:800]
    assert "[FILLED: 'Europe']" in formatted, formatted[:800]
    print("✓ test_format_elements_marks_empty_select_unfilled_disabled_and_filled")


def test_shadow_dom_disabled_submit_guard_and_async_autocomplete_dropdown():
    html_manatal_like = """
    <html><body>
      <div class="job-meta">
        <ul class="text-quarterary list-unstyled">
          <li>Lisbon, Portugal</li>
          <li>Full-Time</li>
          <li>Remote</li>
        </ul>
      </div>
      <div id="application-root"></div>
      <script>
        const host = document.getElementById('application-root');
        const shadow = host.attachShadow({ mode: 'open' });
        shadow.innerHTML = `
          <style>
            .rel { position: relative; }
            .loc-list { position: absolute; left: 0; top: 38px; width: 260px; background: #fff; border: 1px solid #ccc; list-style: none; margin: 0; padding: 0; }
            .loc-item { padding: 6px 10px; cursor: pointer; }
            .btn-span { cursor: pointer; }
          </style>
          <form id="app-form">
            <div>
              <label for="m-name">What is your full name?*</label>
              <input id="m-name" type="text" placeholder="Your full name*" />
            </div>
            <div>
              <label for="m-email">What is your email address?*</label>
              <input id="m-email" type="text" placeholder="olivia@manatal.com" />
            </div>
            <div class="rel" id="loc-wrap">
              <label for="m-loc">What is your current location?</label>
              <input id="m-loc" autocomplete="off" placeholder="Select location" value="" />
            </div>
            <div>
              <button type="button" role="checkbox" aria-checked="false" id="m-consent"></button>
              <span>I agree to the terms and conditions &amp; privacy policy</span>
            </div>
            <button id="m-submit" type="submit" disabled><span class="btn-span">Apply now</span></button>
          </form>
          <div id="m-done" style="display:none;">Thank you for your application!</div>
        `;
        const nameInp = shadow.getElementById('m-name');
        const emailInp = shadow.getElementById('m-email');
        const locInp = shadow.getElementById('m-loc');
        const locWrap = shadow.getElementById('loc-wrap');
        const consentBtn = shadow.getElementById('m-consent');
        const submitBtn = shadow.getElementById('m-submit');
        const form = shadow.getElementById('app-form');
        const doneEl = shadow.getElementById('m-done');
        let selectedLocation = '';

        function updateSubmitDisabled() {
          const ready = Boolean(
            nameInp.value.trim() &&
            emailInp.value.trim() &&
            selectedLocation &&
            consentBtn.getAttribute('aria-checked') === 'true'
          );
          submitBtn.disabled = !ready;
        }

        nameInp.addEventListener('input', updateSubmitDisabled);
        emailInp.addEventListener('input', updateSubmitDisabled);
        consentBtn.addEventListener('click', () => {
          const nxt = consentBtn.getAttribute('aria-checked') !== 'true';
          consentBtn.setAttribute('aria-checked', nxt ? 'true' : 'false');
          updateSubmitDisabled();
        });

        let timer = null;
        locInp.addEventListener('input', () => {
          selectedLocation = '';
          updateSubmitDisabled();
          const oldUl = locWrap.querySelector('ul.loc-list');
          if (oldUl) oldUl.remove();
          clearTimeout(timer);
          const q = locInp.value.trim().toLowerCase();
          if (!q) return;
          timer = setTimeout(() => {
            if (q.includes('da nang')) {
              const ul = document.createElement('ul');
              ul.className = 'loc-list';
              ['Da Nang, Vietnam', 'Da Nang City'].forEach(opt => {
                const li = document.createElement('li');
                li.className = 'loc-item';
                li.textContent = opt;
                li.addEventListener('click', () => {
                  selectedLocation = opt;
                  locInp.value = opt;
                  ul.remove();
                  updateSubmitDisabled();
                });
                ul.appendChild(li);
              });
              locWrap.appendChild(ul);
            }
          }, 120);
        });

        form.addEventListener('submit', (e) => {
          e.preventDefault();
          if (submitBtn.disabled) return;
          form.style.display = 'none';
          doneEl.style.display = 'block';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    captured_prompts = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html_manatal_like)

                elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
                formatted = universal_agent.format_elements_for_llm(elements)
                assert "[DISABLED]" in formatted, formatted
                assert not any(e["tag"] == "span" and e.get("text") == "Apply now" for e in elements), elements

                name_el = next(e for e in elements if "full name" in (e.get("label") or "").lower())
                email_el = next(e for e in elements if "email" in (e.get("label") or "").lower())
                loc_el = next(e for e in elements if "location" in (e.get("label") or "").lower())
                cb_el = next(e for e in elements if e.get("role") == "checkbox")
                sub_el = next(e for e in elements if e.get("tag") == "button" and "apply now" in (e.get("label") or "").lower())

                assert loc_el["isCombobox"] is True, loc_el
                assert sub_el["disabled"] is True, sub_el

                loc_loc = frame_map[loc_el["id"]].locator(f'[data-agent-id="{loc_el["id"]}"]').first
                loc_loc.type("Da Nang", delay=10)
                page.wait_for_timeout(300)
                elems_open, _, _, scroll_open = universal_agent.extract_semantic_state(page)
                assert scroll_open.get("openDropdown") is not None, scroll_open
                li_opts = [e for e in elems_open if e["tag"] == "li" and "Da Nang" in (e.get("text") or "")]
                assert len(li_opts) == 2, elems_open
                assert li_opts[0]["label"] == li_opts[0]["text"], li_opts[0]

                loc_loc.fill("")
                page.wait_for_timeout(150)

                step_counter = {"n": 0}

                def fake_agent_llm(client, model, messages, **kwargs):
                    prompt = _join_messages(messages)
                    task_name = kwargs.get("task_name", "")
                    if task_name == "dropdown_option_match":
                        if "returned 0 dropdown options" in prompt:
                            return _make_llm_response({"search_hint": "Da Nang", "reasoning": "Use city name"})
                        return _make_llm_response({"matched_index": 0, "matched_option": "Da Nang, Vietnam", "reasoning": "Best match"})

                    captured_prompts.append(prompt)
                    step_counter["n"] += 1
                    cur_elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    cur_name = next(e for e in cur_elems if "full name" in (e.get("label") or "").lower())
                    cur_email = next(e for e in cur_elems if "email" in (e.get("label") or "").lower())
                    cur_loc = next(e for e in cur_elems if "location" in (e.get("label") or "").lower())
                    cur_cb = next(e for e in cur_elems if e.get("role") == "checkbox")
                    cur_sub = next(e for e in cur_elems if e.get("tag") == "button" and "apply now" in (e.get("label") or "").lower())

                    if step_counter["n"] == 1:
                        return _make_llm_response({
                            "thought": "Fill name, email and check consent",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": cur_name["id"], "value": "Aleksandr Lindemann", "action": "fill"},
                                {"element_id": cur_email["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                                {"element_id": cur_cb["id"], "value": "true", "action": "check"},
                            ],
                        })
                    if step_counter["n"] == 2:
                        return _make_llm_response({
                            "thought": "Try clicking Apply now while disabled",
                            "action": "click",
                            "element_id": cur_sub["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_counter["n"] == 3:
                        assert "DISABLED (disabled=true)" in prompt, prompt
                        return _make_llm_response({
                            "thought": "Pick location via autocomplete",
                            "action": "select",
                            "element_id": cur_loc["id"],
                            "value": "Vietnam",
                        })
                    assert "[DISABLED]" not in [ln for ln in prompt.splitlines() if "Apply now" in ln][0], prompt
                    return _make_llm_response({
                        "thought": "Button is now enabled, submit application",
                        "action": "click",
                        "element_id": cur_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done_visible = pg.evaluate("() => document.getElementById('application-root').shadowRoot.getElementById('m-done').style.display === 'block'")
                    if done_visible:
                        return SimpleNamespace(
                            is_confirmed=True,
                            proof_quote="Thank you for your application!",
                            audit_reason="Confirmation visible",
                            is_captcha=False,
                            has_validation_errors=False,
                            is_pending=False,
                        )
                    return SimpleNamespace(
                        is_confirmed=False,
                        proof_quote="none",
                        audit_reason="Still on form",
                        is_captcha=False,
                        has_validation_errors=False,
                        is_pending=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_agent_llm), \
                     patch("ats.dropdown_handler.safe_chat_completion", side_effect=fake_agent_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof) as mock_proof, \
                     patch("ats.form_auditor.audit_step_visually", return_value=(False, ["Should not run"], "Should not run")) as mock_pre_vis, \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hello!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Java + WCS",
                        company="Wire IT",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "Thank you for your application!" in reason, reason
                assert mock_proof.call_count == 1, mock_proof.call_count
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_shadow_dom_disabled_submit_guard_and_async_autocomplete_dropdown")


def test_ashby_yes_no_button_groups_cover_letter_and_na_skip():
    """
    Проверяет:
    1) Извлечение вопроса для кнопочных Yes/No переключателей (как в AshbyHQ) и защиту от ложного is_final_submit на option-кнопке;
    2) Отправку без pre-submit блокировок (клик по Submit опирается на обратную связь сайта, без вызова audit_step_visually), при этом option-кнопка с ложным is_final_submit не вызывает post-submit proof;
    3) Раскрытие как {COVER_LETTER}, так и {{COVER_LETTER}}, и пропуск 'N/A' для необязательных полей.
    """
    from ats import form_auditor

    html_ashby = """
    <html><body>
      <form id="ashby-form">
        <div class="field">
          <label for="opt-note">Have you built anything in Lovable you'd like to share?</label>
          <textarea id="opt-note"></textarea>
        </div>
        <div class="field">
          <label class="_required_abc" for="req-cover">Is there anything else you'd like us to know about you?</label>
          <textarea id="req-cover" required></textarea>
        </div>
        <div class="field" id="q1-wrap">
          <label class="_required_abc">Do you currently have the legal right to work in the country where you are applying for this role?</label>
          <div class="btn-pair">
            <button type="button" class="opt-btn" id="q1-yes">Yes</button>
            <button type="button" class="opt-btn" id="q1-no">No</button>
            <input type="checkbox" tabindex="-1" style="opacity:0;pointer-events:none;position:absolute;" />
          </div>
        </div>
        <div class="field" id="q2-wrap">
          <label class="_required_abc">Will you now or in the future require the company to sponsor a visa or work permit in order to work in this location?</label>
          <div class="btn-pair">
            <button type="button" class="opt-btn" id="q2-yes">Yes</button>
            <button type="button" class="opt-btn" id="q2-no">No</button>
            <input type="checkbox" tabindex="-1" style="opacity:0;pointer-events:none;position:absolute;" />
          </div>
        </div>
        <fieldset id="hear-wrap">
          <label class="_required_abc">How did you hear about us?</label>
          <div>
            <span><span style="cursor:pointer;display:inline-block;width:14px;height:14px;"></span><input type="radio" id="hear-li" name="hear" /></span>
            <label for="hear-li">LinkedIn</label>
          </div>
        </fieldset>
        <button id="submit-btn" type="submit">Submit Application</button>
      </form>
      <div id="done" style="display:none;">Application submitted</div>
      <script>
        function bindGroup(yesId, noId) {
          const y = document.getElementById(yesId);
          const n = document.getElementById(noId);
          [y, n].forEach(btn => {
            btn.addEventListener('click', () => {
              y.classList.remove('selected');
              n.classList.remove('selected');
              y.setAttribute('aria-pressed', 'false');
              n.setAttribute('aria-pressed', 'false');
              btn.classList.add('selected');
              btn.setAttribute('aria-pressed', 'true');
            });
          });
        }
        bindGroup('q1-yes', 'q1-no');
        bindGroup('q2-yes', 'q2-no');
        document.getElementById('ashby-form').addEventListener('submit', (e) => {
          e.preventDefault();
          const q1 = document.querySelector('#q1-wrap .selected');
          const q2 = document.querySelector('#q2-wrap .selected');
          const hear = document.getElementById('hear-li').checked;
          const cov = document.getElementById('req-cover').value.trim();
          if (q1 && q2 && hear && cov) {
            document.getElementById('ashby-form').style.display = 'none';
            document.getElementById('done').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html_ashby)

                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                assert not any(e["tag"] == "span" for e in elements), elements
                q1_no = next(e for e in elements if e.get("text") == "No" and "legal right to work" in (e.get("label") or "").lower())
                q2_yes = next(e for e in elements if e.get("text") == "Yes" and "sponsor a visa" in (e.get("label") or "").lower())
                hear_li = next(e for e in elements if e.get("type") == "radio" and "how did you hear about us" in (e.get("label") or "").lower())
                assert hear_li["groupRequired"] is True and hear_li["groupHasSelection"] is False, hear_li
                assert q1_no["isOptionButton"] is True and q1_no["groupRequired"] is True, q1_no
                assert q1_no["groupHasSelection"] is False, q1_no
                assert q2_yes["isOptionButton"] is True and q2_yes["groupRequired"] is True, q2_yes

                formatted = universal_agent.format_elements_for_llm(elements)
                assert "*REQUIRED_CHOICE_UNSELECTED*" in formatted, formatted

                vis_err_resp = _make_llm_response({
                    "is_visually_ready": False,
                    "has_visual_errors": True,
                    "error_descriptions": ["The required Yes/No fields are unselected/empty."],
                    "summary": "Не выбраны ответы Yes/No",
                })
                with patch("core.browser_streamer.capture_page_screenshot", return_value=b"fake-png") as mock_ss, \
                     patch.object(form_auditor, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
                     patch.object(form_auditor, "safe_chat_completion", return_value=vis_err_resp):
                    is_clean, errs, _ = form_auditor.audit_step_visually(page, llm_client=object(), vision_model="mock-vision")
                assert is_clean is False and len(errs) == 1, (is_clean, errs)
                assert mock_ss.call_args.kwargs.get("full_page") is True, mock_ss.call_args

                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    el_opt = next(e for e in cur_els if "built anything" in (e.get("label") or "").lower())
                    el_cov = next(e for e in cur_els if "anything else" in (e.get("label") or "").lower())
                    el_q1_no = next(e for e in cur_els if e.get("text") == "No" and "legal right to work" in (e.get("label") or "").lower())
                    el_q2_yes = next(e for e in cur_els if e.get("text") == "Yes" and "sponsor a visa" in (e.get("label") or "").lower())
                    el_hear = next(e for e in cur_els if e.get("type") == "radio" and "linkedin" in (e.get("label") or "").lower())
                    el_sub = next(e for e in cur_els if e.get("tag") == "button" and e.get("text") == "Submit Application")

                    if step_n["n"] == 1:
                        return _make_llm_response({
                            "thought": "Fill form with {COVER_LETTER} and N/A",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_opt["id"], "value": "N/A", "action": "fill"},
                                {"element_id": el_cov["id"], "value": "{COVER_LETTER}", "action": "fill"},
                                {"element_id": el_hear["id"], "value": "true", "action": "check"},
                            ],
                        })
                    if step_n["n"] == 2:
                        return _make_llm_response({
                            "thought": "Try submitting early",
                            "action": "click",
                            "element_id": el_sub["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_n["n"] == 3:
                        return _make_llm_response({
                            "thought": "Click No for legal right to work, then submit",
                            "action": "click",
                            "element_id": el_q1_no["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_n["n"] == 4:
                        return _make_llm_response({
                            "thought": "Click Yes for visa sponsorship via batch_fill",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_q2_yes["id"], "value": "Yes"},
                            ],
                        })
                    return _make_llm_response({
                        "thought": "Submit application now",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    is_done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    return SimpleNamespace(
                        is_confirmed=bool(is_done),
                        proof_quote="Application submitted" if is_done else "none",
                        audit_reason="Submitted" if is_done else "Not submitted",
                        is_captcha=False,
                        has_validation_errors=False,
                        is_pending=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof) as mock_proof, \
                     patch("ats.form_auditor.audit_step_visually", return_value=(False, ["Should not run"], "Should not run")) as mock_pre_vis, \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Experienced Senior Java Engineer.",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff Software Engineer",
                        company="Lovable",
                        max_steps=6,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert "{{COVER_LETTER}}" in prompts_seen[0], prompts_seen[0]
                assert page.locator("#opt-note").input_value() == "", "Optional field must not receive N/A"
                assert page.locator("#req-cover").input_value() == (
                    "Applying for the Staff Software Engineer position.\nExperienced Senior Java Engineer."
                )
                assert page.locator("#q1-no").get_attribute("aria-pressed") == "true"
                assert page.locator("#q2-yes").get_attribute("aria-pressed") == "true"
                assert mock_pre_vis.call_count == 0, mock_pre_vis.call_count
                assert mock_proof.call_count == 2, mock_proof.call_count
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_ashby_yes_no_button_groups_cover_letter_and_na_skip")


def test_submit_bypasses_preflight_vision_and_resets_cache_on_site_validation_error():
    """
    Проверяет сквозную цепочку без pre-submit блокировок:
    1) Pre-flight audit_step_visually не вызывается перед нажатием Submit даже при заполнении кастомного combobox;
    2) Если сайт отклоняет отправку с ошибкой валидации (has_validation_errors=True), кэш vision_confirmed_fields сбрасывается,
       и агент может перезаполнить поле без пропуска по S0_vision_confirmed и успешно отправить форму.
    """
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body>
      <form id="app-form">
        <div id="site-banner" style="display:none;color:red;"></div>
        <div class="field">
          <label for="email">Email*</label>
          <input id="email" type="text" required />
        </div>
        <div class="field">
          <label for="hear">How did you hear about this job?*</label>
          <button id="hear" type="button" role="combobox" aria-expanded="false">Select...</button>
          <ul id="hear-menu" role="listbox" style="display:none;">
            <li role="option" onclick="document.getElementById('hear').innerText='External job board'; document.getElementById('hear-menu').style.display='none';">External job board</li>
          </ul>
        </div>
        <button id="submit-btn" type="submit">Submit application</button>
      </form>
      <div id="done" style="display:none;">Thank you for applying!</div>
      <script>
        document.getElementById('hear').addEventListener('click', () => {
          document.getElementById('hear-menu').style.display = 'block';
        });
        document.getElementById('app-form').addEventListener('submit', (e) => {
          e.preventDefault();
          const em = document.getElementById('email').value.trim();
          const hr = document.getElementById('hear').innerText.trim();
          if (em !== 'valid@example.com' || hr !== 'External job board') {
            const b = document.getElementById('site-banner');
            b.innerText = 'Validation error: please provide corporate email valid@example.com';
            b.style.display = 'block';
            return;
          }
          document.getElementById('app-form').style.display = 'none';
          document.getElementById('done').style.display = 'block';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html_form)
                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    el_email = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                    el_hear = next(e for e in cur_els if e.get("isCombobox"))
                    el_sub = next(e for e in cur_els if e.get("tag") == "button" and e.get("type") == "submit")

                    if step_n["n"] == 1:
                        return _make_llm_response({
                            "thought": "Fill email and select source",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_email["id"], "value": "bad@example.com", "action": "fill"},
                                {"element_id": el_hear["id"], "value": "External job board", "action": "select"},
                            ],
                        })
                    if step_n["n"] == 2:
                        return _make_llm_response({
                            "thought": "Submit application",
                            "action": "click",
                            "element_id": el_sub["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_n["n"] == 3:
                        return _make_llm_response({
                            "thought": "Fix email per site error banner",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_email["id"], "value": "valid@example.com", "action": "fill"},
                            ],
                        })
                    return _make_llm_response({
                        "thought": "Resubmit application",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {
                                "element_id": it.get("element_id"),
                                "action": it.get("action_name"),
                                "field": it.get("field_label"),
                                "status": "confirmed",
                                "note": "Подтверждено",
                            }
                            for it in exec_items
                        ],
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    is_done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    if is_done:
                        return SubmissionAuditResult(True, "Thank you for applying!", "Submitted")
                    banner = pg.evaluate("() => document.getElementById('site-banner').innerText")
                    return SubmissionAuditResult(
                        False,
                        "Validation Error",
                        f"Ошибки валидации: {banner}",
                        has_validation_errors=True,
                        error_details=banner,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof) as mock_proof, \
                     patch("ats.form_auditor.audit_step_visually", return_value=(False, ["Hallucinated: field is not answered"], "Should never run")) as mock_pre_vis, \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "valid@example.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Backend Engineer",
                        company="Agoda",
                        max_steps=6,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert "Thank you for applying!" in reason, reason
                assert mock_pre_vis.call_count == 0, f"Pre-flight Vision must not be called, got {mock_pre_vis.call_count}"
                assert mock_proof.call_count == 2, mock_proof.call_count
                assert page.locator("#email").input_value() == "valid@example.com"
                assert "please provide corporate email" in prompts_seen[2]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_submit_bypasses_preflight_vision_and_resets_cache_on_site_validation_error")


def test_google_forms_aria_radiogroup_scale_checkbox_and_alerts():
    """
    Проверяет Google Forms-подобную разметку:
    1) [role="radio"] внутри [role="radiogroup"] с aria-labelledby и aria-required="true"
       получают groupKey/groupLabel/groupRequired и заголовок вопроса в label;
    2) Linear Scale (1..5) с одинаковыми подписями ('1'..'5') в разных вопросах различаются
       по вопросу (Nest.js vs Kafka), имеют уникальные build_element_signature и подсказку шкалы;
    3) [role="alert"] ('Это обязательный вопрос') в [role="listitem"] привязывается к полю;
    4) одиночный [role="checkbox"] без aria-label берёт текст из заголовка вопроса вместо '';
    5) format_elements_for_llm() выводит [RADIO GROUP ...] и не выкидывает role="radio" при >140 элементов.
    """
    from ats.vision_inspector import SubmissionAuditResult

    nav_links = "\n".join(f'<a href="#nav{i}">Menu {i}</a>' for i in range(150))
    html_gforms = f"""
    <html><body>
      <nav>{nav_links}</nav>
      <form id="gf">
        <div role="listitem" class="Qr7Oae">
          <div id="q-study" role="heading" aria-level="3"><span>Учишься ли ты сейчас</span><span> *</span></div>
          <div role="radiogroup" aria-labelledby="q-study" aria-required="true">
            <label><div role="radio" id="r-study-1" aria-label="Учусь" aria-checked="false" tabindex="0"></div><span>Учусь</span></label>
            <label><div role="radio" id="r-study-2" aria-label="Уже закончил(а)" aria-checked="false" tabindex="0"></div><span>Уже закончил(а)</span></label>
          </div>
        </div>

        <div role="listitem" class="Qr7Oae">
          <div id="q-nest" role="heading" aria-level="3"><span>Опыт работы с Nest.js</span><span> *</span></div>
          <div role="radiogroup" aria-labelledby="q-nest" aria-required="true">
            <span>Нет опыта</span>
            <label><div class="T5pZmf">1</div><div role="radio" id="r-nest-1" aria-label="1" data-value="1" aria-checked="false" tabindex="0"></div></label>
            <label><div class="T5pZmf">2</div><div role="radio" id="r-nest-2" aria-label="2" data-value="2" aria-checked="false" tabindex="0"></div></label>
            <label><div class="T5pZmf">3</div><div role="radio" id="r-nest-3" aria-label="3" data-value="3" aria-checked="false" tabindex="0"></div></label>
            <span>Эксперт</span>
          </div>
          <div role="alert" style="color:red;">Это обязательный вопрос</div>
        </div>

        <div role="listitem" class="Qr7Oae">
          <div id="q-kafka" role="heading" aria-level="3"><span>Опыт работы с Kafka</span><span> *</span></div>
          <div role="radiogroup" aria-labelledby="q-kafka" aria-required="true">
            <label><div role="radio" id="r-kafka-1" aria-label="1" data-value="1" aria-checked="false" tabindex="0"></div><span>1</span></label>
            <label><div role="radio" id="r-kafka-2" aria-label="2" data-value="2" aria-checked="false" tabindex="0"></div><span>2</span></label>
            <label><div role="radio" id="r-kafka-3" aria-label="3" data-value="3" aria-checked="false" tabindex="0"></div><span>3</span></label>
          </div>
        </div>

        <div role="listitem" class="Qr7Oae">
          <div id="q-consent" role="heading" aria-level="3"><span>Согласие на обработку данных</span><span> *</span></div>
          <div role="list" aria-labelledby="q-consent" aria-required="true">
            <div><div role="checkbox" id="cb-consent" aria-checked="false" tabindex="0" style="width:20px;height:20px;border:1px solid #333;"></div></div>
          </div>
        </div>

        <div role="button" id="gf-submit" tabindex="0" onclick="
          const ok = ['r-study-2', 'r-nest-3', 'r-kafka-2', 'cb-consent'].every(id => document.getElementById(id).getAttribute('aria-checked') === 'true');
          if (ok) {{ document.getElementById('gf').style.display='none'; document.getElementById('gf-done').style.display='block'; }}
        ">Отправить</div>
      </form>
      <div id="gf-done" style="display:none;">Ответ записан</div>
      <script>
        document.querySelectorAll('[role="radio"]').forEach(el => {{
          el.addEventListener('click', () => {{
            const rg = el.closest('[role="radiogroup"]');
            rg.querySelectorAll('[role="radio"]').forEach(r => r.setAttribute('aria-checked', 'false'));
            el.setAttribute('aria-checked', 'true');
          }});
        }});
        document.getElementById('cb-consent').addEventListener('click', (e) => {{
          const cur = e.currentTarget.getAttribute('aria-checked') === 'true';
          e.currentTarget.setAttribute('aria-checked', cur ? 'false' : 'true');
        }});
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html_gforms)
                elems, _, _, _ = universal_agent.extract_semantic_state(page)
                assert len(elems) > 140, len(elems)

                radios = [e for e in elems if e.get("role") == "radio"]
                assert len(radios) == 8, len(radios)
                nest_opts = [e for e in radios if "nest.js" in (e.get("label") or "").lower()]
                kafka_opts = [e for e in radios if "kafka" in (e.get("label") or "").lower()]
                assert len(nest_opts) == 3, radios
                assert len(kafka_opts) == 3, radios
                assert all(e.get("groupRequired") is True and e.get("groupHasSelection") is False for e in nest_opts), nest_opts
                assert any("Это обязательный вопрос" in (e.get("error") or "") for e in nest_opts), nest_opts
                assert any("Нет опыта .. Эксперт" in (e.get("groupLabel") or "") for e in nest_opts), nest_opts

                sig_nest_1 = universal_agent.build_element_signature(nest_opts[0])
                sig_kafka_1 = universal_agent.build_element_signature(kafka_opts[0])
                assert sig_nest_1 != sig_kafka_1, (sig_nest_1, sig_kafka_1)

                cbs = [e for e in elems if e.get("role") == "checkbox"]
                assert len(cbs) == 1, cbs
                assert "согласие на обработку данных" in (cbs[0].get("label") or "").lower(), cbs[0]
                assert cbs[0].get("required") is True, cbs[0]

                formatted = universal_agent.format_elements_for_llm(elems, max_elements=140)
                assert "[RADIO GROUP 'Опыт работы с Nest.js" in formatted, formatted
                assert "[RADIO GROUP 'Опыт работы с Kafka" in formatted, formatted
                assert "*REQUIRED_CHOICE_UNSELECTED*" in formatted, formatted

                step_n = {"n": 0}
                def fake_llm(client, model, messages, **kwargs):
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step_n["n"] == 1:
                        r_study = next(e for e in cur_els if "уже закончил" in (e.get("label") or "").lower())
                        r_nest = next(e for e in cur_els if "nest.js" in (e.get("label") or "").lower() and e.get("label", "").endswith(": 3"))
                        r_kafka = next(e for e in cur_els if "kafka" in (e.get("label") or "").lower() and e.get("label", "").endswith(": 2"))
                        cb = next(e for e in cur_els if e.get("role") == "checkbox")
                        return _make_llm_response({
                            "thought": "Fill all radio questions and consent checkbox",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": r_study["id"], "action": "check", "value": "true"},
                                {"element_id": r_nest["id"], "action": "check", "value": "true"},
                                {"element_id": r_kafka["id"], "action": "check", "value": "true"},
                                {"element_id": cb["id"], "action": "check", "value": "true"},
                            ],
                        })
                    sub = next(e for e in cur_els if "отправить" in (e.get("text") or "").lower())
                    return _make_llm_response({
                        "thought": "Submit form",
                        "action": "click",
                        "element_id": sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('gf-done').style.display === 'block'")
                    if done:
                        return SubmissionAuditResult(True, "Ответ записан", "Submitted")
                    return SubmissionAuditResult(False, "None", "Not submitted")

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name": "Александр Линдеманн"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Backend Developer",
                        company="TestCo",
                        max_steps=5,
                        dry_run=False,
                        lang="ru",
                    )
                assert ok is True, reason
                assert "Ответ записан" in reason, reason
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_google_forms_aria_radiogroup_scale_checkbox_and_alerts")


def test_rejected_submit_blocks_redundant_resubmit_and_surfaces_vision_feedback():
    """
    Проверяет, что после отклонения Submit:
    1) повторный холостой клик Submit без исправления полей блокируется локально (BLOCKED_REDUNDANT_SUBMIT)
       без лишнего post-submit аудита;
    2) при достижении stagnation >= 2 Vision Advisor скроллит к незаполненной required radio-группе,
       и его подсказка выводится в блоке VISION FEEDBACK (ACT ON THIS NOW) перед INTERACTIVE ELEMENTS;
    3) после выбора ответа в radio-группе блокировка снимается и повторный Submit успешно отправляет форму.
    """
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body style="height:2400px;">
      <form id="app">
        <div role="listitem" style="margin-top:40px;">
          <div id="q-nest" role="heading">Опыт работы с Nest.js *</div>
          <div role="radiogroup" aria-labelledby="q-nest" aria-required="true">
            <label><div role="radio" id="nest-no" aria-label="Нет опыта" aria-checked="false" tabindex="0"></div><span>Нет опыта</span></label>
            <label><div role="radio" id="nest-yes" aria-label="3+ лет" aria-checked="false" tabindex="0"></div><span>3+ лет</span></label>
          </div>
        </div>
        <button id="sub-btn" type="submit" style="margin-top:1600px;">Отправить</button>
      </form>
      <div id="ok-banner" style="display:none;">Заявка принята</div>
      <script>
        document.querySelectorAll('[role="radio"]').forEach(el => {
          el.addEventListener('click', () => {
            el.closest('[role="radiogroup"]').querySelectorAll('[role="radio"]').forEach(r => r.setAttribute('aria-checked', 'false'));
            el.setAttribute('aria-checked', 'true');
          });
        });
        document.getElementById('app').addEventListener('submit', (e) => {
          e.preventDefault();
          if (document.getElementById('nest-yes').getAttribute('aria-checked') === 'true') {
            document.getElementById('app').style.display = 'none';
            document.getElementById('ok-banner').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(html_form)
                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    sub = next(e for e in cur_els if e.get("tag") == "button")
                    if step_n["n"] in (1, 2):
                        return _make_llm_response({
                            "thought": "Try submit",
                            "action": "click",
                            "element_id": sub["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_n["n"] == 3:
                        opt = next(e for e in cur_els if "3+ лет" in (e.get("label") or ""))
                        return _make_llm_response({
                            "thought": "Pick Nest.js experience per Vision Feedback",
                            "action": "check",
                            "element_id": opt["id"],
                            "value": "true",
                        })
                    return _make_llm_response({
                        "thought": "Submit after fixing required radio",
                        "action": "click",
                        "element_id": sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('ok-banner').style.display === 'block'")
                    if done:
                        return SubmissionAuditResult(True, "Заявка принята", "Submitted")
                    return SubmissionAuditResult(
                        False, "None", "Ошибки валидации: Опыт работы с Nest.js не выбран",
                        has_validation_errors=True, error_details="Опыт работы с Nest.js не выбран",
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof) as mock_proof, \
                     patch("agents.universal_agent.advise_stuck_agent_visually", return_value="Required field 'Опыт работы с Nest.js' is empty") as mock_advise, \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name": "Александр Линдеманн"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Backend Developer",
                        company="TestCo",
                        max_steps=6,
                        dry_run=False,
                        lang="ru",
                    )
                assert ok is True, reason
                assert "Заявка принята" in reason, reason
                assert mock_proof.call_count == 2, mock_proof.call_count
                assert mock_advise.call_count == 1, mock_advise.call_count
                assert "PREVIOUS SUBMIT WAS REJECTED" in prompts_seen[2]
                assert "VISION FEEDBACK (ACT ON THIS NOW):" in prompts_seen[2]
                assert "Visual Advisor: Required field 'Опыт работы с Nest.js' is empty" in prompts_seen[2]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_rejected_submit_blocks_redundant_resubmit_and_surfaces_vision_feedback")


def test_vision_confirmed_allows_updating_text_and_captcha_enables_submit():
    """
    Проверяет сквозную цепочку бага careers.my.games:
    1) Если текстовое поле подтверждено Vision на шаге 1 (с текстом 320 символов > 255),
       попытка в batch_fill записать ДРУГОЙ, укороченный текст (110 символов) НЕ блокируется S0_vision_confirmed;
    2) Если смена текста временно меняла label поля, а Vision вернул unconfirmed, старая запись также сбрасывается;
    3) Если кнопка 'Отправить' [DISABLED] только потому, что не решена/истекла капча,
       попытка клика по ней решает капчу, кнопка активируется и сразу нажимается, а в промпте виден статус Submit/Captcha.
    """
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body>
      <form id="mygames-form">
        <div class="field">
          <label for="fname">Имя *</label>
          <input id="fname" type="text" required />
        </div>
        <div class="field">
          <label for="femail">Email *</label>
          <input id="femail" type="email" required />
        </div>
        <div class="field">
          <label id="mot-lbl" for="fmot">Расскажите немного о себе (Текст не должен превышать 255 символов) *</label>
          <textarea id="fmot" required></textarea>
        </div>
        <div class="field">
          <input id="fconsent" type="checkbox" required />
          <label for="fconsent">Согласие на обработку данных</label>
        </div>
        <button id="sub-btn" type="submit" disabled>Отправить</button>
      </form>
      <div id="done" style="display:none;">Отклик отправлен</div>
      <script>
        window.__captchaSolved = false;
        function recomputeBtn() {
          const n = document.getElementById('fname').value.trim();
          const em = document.getElementById('femail').value.trim();
          const mot = document.getElementById('fmot').value.trim();
          const cb = document.getElementById('fconsent').checked;
          const okLen = mot.length > 0 && mot.length <= 255;
          document.getElementById('sub-btn').disabled = !(n && em && cb && okLen && window.__captchaSolved);
        }
        ['fname', 'femail', 'fmot', 'fconsent'].forEach(id => {
          const el = document.getElementById(id);
          el.addEventListener('input', recomputeBtn);
          el.addEventListener('change', recomputeBtn);
        });
        document.getElementById('mygames-form').addEventListener('submit', (e) => {
          e.preventDefault();
          if (!document.getElementById('sub-btn').disabled) {
            document.getElementById('mygames-form').style.display = 'none';
            document.getElementById('done').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html_form)

                long_cover = "Добрый день! " + ("A" * 310)
                short_cover = "Experienced Senior Java/LLM Engineer ready to contribute."
                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    el_n = next(e for e in cur_els if "имя" in (e.get("label") or "").lower())
                    el_em = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                    el_mot = next(e for e in cur_els if e.get("tag") == "textarea")
                    el_cb = next(e for e in cur_els if e.get("type") == "checkbox")
                    el_sub = next(e for e in cur_els if e.get("tag") == "button")

                    if step_n["n"] == 1:
                        return _make_llm_response({
                            "thought": "Fill all fields",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_n["id"], "value": "Александр", "action": "fill"},
                                {"element_id": el_em["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                                {"element_id": el_mot["id"], "value": "{{COVER_LETTER}}", "action": "fill"},
                                {"element_id": el_cb["id"], "value": "true", "action": "check"},
                            ],
                        })
                    if step_n["n"] == 2:
                        return _make_llm_response({
                            "thought": "Shorten motivation text to <= 255 chars",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_mot["id"], "value": short_cover, "action": "fill"},
                            ],
                        })
                    return _make_llm_response({
                        "thought": "Click Submit (captcha will enable it)",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {
                                "element_id": it.get("element_id"),
                                "action": it.get("action_name"),
                                "field": it.get("field_label"),
                                "status": "confirmed",
                                "note": "Подтверждено",
                            }
                            for it in exec_items
                        ],
                    }

                def fake_has_captcha(pg):
                    solved = pg.evaluate("() => Boolean(window.__captchaSolved)")
                    return (not solved, "" if solved else "Активный фрейм капчи (fake)")

                def fake_solve_captcha(pg, ctx=""):
                    pg.evaluate("() => { window.__captchaSolved = true; recomputeBtn(); }")
                    return True

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Отклик отправлен" if done else "None",
                        audit_reason="Submitted" if done else "Not submitted",
                    )

                call_idx = {"i": 0}
                def fake_has_captcha_gated(pg):
                    call_idx["i"] += 1
                    if step_n["n"] < 3:
                        return (False, "")
                    return fake_has_captcha(pg)

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", side_effect=fake_has_captcha_gated), \
                     patch("agents.universal_agent.check_and_solve_captcha", side_effect=fake_solve_captcha), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Александр Линдеманн"},
                        cover_letter=long_cover,
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="AI Engineer",
                        company="MY.GAMES",
                        max_steps=5,
                        dry_run=False,
                        lang="ru",
                    )
                assert ok is True, reason
                assert "Отклик отправлен" in reason, reason
                assert page.locator("#fmot").input_value() == short_cover
                assert "Submit / Primary Action Button Status:" in prompts_seen[2]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_vision_confirmed_allows_updating_text_and_captcha_enables_submit")


def test_submit_click_rotates_strategies_when_first_click_does_not_advance():
    """
    Проверяет ротацию стратегий SUBMIT_CLICK:
    Если все поля заполнены (ошибок валидации нет) и S1_playwright_click по кнопке Submit
    выполнился без исключения, но не перевёл форму (post-submit аудит вернул False без validation errors),
    повторная попытка Submit НЕ блокируется BLOCKED_REDUNDANT_SUBMIT, а переключается на S2_js_click и отправляет форму.
    """
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body>
      <form id="app">
        <label for="nm">Name *</label>
        <input id="nm" type="text" value="Aleksandr" required />
        <button id="sub-btn" type="submit">Submit</button>
      </form>
      <div id="done" style="display:none;">Application submitted</div>
      <script>
        window.__subClicks = [];
        document.getElementById('sub-btn').addEventListener('click', (e) => {
          e.preventDefault();
          window.__subClicks.push(Boolean(e.isTrusted));
          // First click (trusted Playwright click S1) does not advance; second click (JS click S2, isTrusted=false) submits!
          if (!e.isTrusted) {
            document.getElementById('app').style.display = 'none';
            document.getElementById('done').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(html_form)
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    sub = next(e for e in cur_els if e.get("tag") == "button")
                    return _make_llm_response({
                        "thought": "Click Submit",
                        "action": "click",
                        "element_id": sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted" if done else "None",
                        audit_reason="Submitted" if done else "Form still open",
                        has_validation_errors=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof) as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_preferred_strategies_for_domain", return_value=["S1_playwright_click", "S2_js_click", "S3_pointer_mouse_click", "S4_form_request_submit", "S5_force_click"]), \
                     patch("core.db.record_action_strategy_outcome"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Backend",
                        company="TestCo",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "Application submitted" in reason, reason
                assert mock_proof.call_count == 2, mock_proof.call_count
                assert "alternative submit strategy" in prompts_seen[1]
                clicks_seq = page.evaluate("() => window.__subClicks")
                assert clicks_seq == [True, False], clicks_seq
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_submit_click_rotates_strategies_when_first_click_does_not_advance")


def test_advise_stuck_agent_visually_uses_viewport_for_tall_pages_and_dom_truth():
    """
    Проверяет, что на длинных формах (>1800px) Vision Advisor не делает full_page скриншот (где поля нечитаемы),
    и получает DOM GROUND TRUTH в промпте.
    """
    from ats import vision_inspector

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 1920})
            page.set_content("<html><body style='height:4500px;'><button type='submit'>Отправить</button></body></html>")

            captured_msgs = []
            def fake_vision_llm(client, model, messages, **kwargs):
                captured_msgs.append(messages)
                return _make_llm_response("Click Submit now")

            with patch("core.browser_streamer.capture_page_screenshot", return_value=b"fake-png") as mock_ss, \
                 patch.object(vision_inspector, "prepare_high_quality_screenshot_b64", return_value="ZmFrZQ=="), \
                 patch.object(vision_inspector, "safe_chat_completion", side_effect=fake_vision_llm):
                adv = vision_inspector.advise_stuck_agent_visually(
                    page,
                    client=object(),
                    vision_model="mock-vision",
                    failed_context="Step 1 failed",
                    dom_state_summary="Filled/checked elements in DOM: 7/10 | Submit buttons: [22] 'Отправить' -> ENABLED",
                )
            assert adv, adv
            assert mock_ss.call_args.kwargs.get("full_page") is not True, mock_ss.call_args
            prompt_text = captured_msgs[0][1]["content"][0]["text"]
            assert "DOM GROUND TRUTH" in prompt_text
            assert "Filled/checked elements in DOM: 7/10" in prompt_text
        finally:
            browser.close()
    print("✓ test_advise_stuck_agent_visually_uses_viewport_for_tall_pages_and_dom_truth")


def test_post_submit_dom_diff_and_before_after_crop_detects_already_applied():
    """
    Проверяет сквозную цепочку кейса dsml.kz:
    1) После клика 'Send application' без смены URL и без закрытия формы над кнопкой
       появляется небольшое текстовое уведомление 'You have already applied to this job' (без role='alert');
    2) _prepare_submit_visual_diff_before + _collect_submit_visual_diff_after вычисляют DOM-diff текста
       и строят 2.5x BEFORE/AFTER PNG-кроп вокруг кнопки отправки;
    3) audit_submission_visual_proof получает NEWLY APPEARED TEXT + PNG-сравнение и возвращает is_already_applied=True;
    4) run_universal_react_agent выставляет outcome_meta['status'] = 'already_applied' и завершается с True.
    """
    from ats import vision_inspector

    html_dsml_like = """
    <html><body style="font-family:sans-serif;">
      <div style="height:1100px;">
        <h1>Strong Middle / Senior NLP Engineer</h1>
        <button id="signin-btn" type="button">Sign in to apply</button>
      </div>
      <form id="apply-form">
        <label for="em">Email *</label>
        <input id="em" type="email" value="contact.lindemann@gmail.com" required />
        <div id="status-slot"></div>
        <button id="send-btn" type="submit">Send application</button>
      </form>
      <script>
        document.getElementById('apply-form').addEventListener('submit', (e) => {
          e.preventDefault();
          document.getElementById('status-slot').innerHTML =
            '<p style="color:#666;font-size:13px;margin:6px 0;">You have already applied to this job</p>';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html_dsml_like)

                def fake_react_llm(client, model, messages, **kwargs):
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    send_el = next(e for e in cur_els if "send application" in (e.get("text") or "").lower())
                    return _make_llm_response({
                        "thought": "Email is already filled, click Send application",
                        "action": "click",
                        "element_id": send_el["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                vlm_calls = []

                def fake_proof_vlm(client, model, messages, **kwargs):
                    vlm_calls.append(messages)
                    return _make_llm_response({
                        "is_genuinely_submitted": False,
                        "is_already_applied": True,
                        "is_submission_pending": False,
                        "is_captcha_active": False,
                        "captcha_type": "none",
                        "confidence": 10,
                        "proof_evidence": "You have already applied to this job",
                        "has_validation_errors": False,
                        "error_details": "None",
                        "reason": "Над кнопкой отправки появилось уведомление You have already applied to this job",
                    })

                out_meta = {}
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react_llm), \
                     patch.object(vision_inspector, "safe_chat_completion", side_effect=fake_proof_vlm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="NLP Engineer",
                        company="Haas",
                        max_steps=3,
                        dry_run=False,
                        lang="en",
                        outcome_meta=out_meta,
                    )
                assert ok is True, reason
                assert out_meta.get("status") == "already_applied", out_meta
                assert "You have already applied to this job" in reason, reason
                assert len(vlm_calls) == 1
                user_parts = vlm_calls[0][1]["content"]
                prompt_txt = user_parts[0]["text"]
                assert "NEWLY APPEARED TEXT AFTER CLICKING SUBMIT" in prompt_txt, prompt_txt
                assert "You have already applied to this job" in prompt_txt, prompt_txt
                png_parts = [
                    c for c in user_parts
                    if c.get("type") == "image_url" and "data:image/png;base64," in (c.get("image_url", {}).get("url") or "")
                ]
                assert len(png_parts) == 1, f"Expected 1 zoomed BEFORE/AFTER PNG crop, got {len(png_parts)}"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_post_submit_dom_diff_and_before_after_crop_detects_already_applied")


def test_post_submit_diff_surfaces_newly_appeared_error_to_next_react_step():
    """
    Проверяет, что если после нажатия Submit появилось новое неразмеченное (без role='alert')
    уведомление об ошибке, его текст автоматически попадает в NEWLY APPEARED PAGE MESSAGE AFTER LAST SUBMIT
    следующего шага ReAct-агента, позволяя сразу исправить поле и отправить форму.
    """
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body>
      <form id="app">
        <label for="tg">Telegram *</label>
        <input id="tg" type="text" value="https://t.me/A_lindemann" required />
        <div id="msg-slot"></div>
        <button id="sub-btn" type="submit">Send application</button>
      </form>
      <div id="done" style="display:none;">Thank you for applying!</div>
      <script>
        document.getElementById('app').addEventListener('submit', (e) => {
          e.preventDefault();
          const v = document.getElementById('tg').value.trim();
          if (!v.startsWith('@')) {
            document.getElementById('msg-slot').innerHTML =
              '<p>Please enter Telegram handle starting with @username</p>';
            return;
          }
          document.getElementById('app').style.display = 'none';
          document.getElementById('done').style.display = 'block';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(html_form)
                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    el_tg = next(e for e in cur_els if "telegram" in (e.get("label") or "").lower())
                    el_sub = next(e for e in cur_els if e.get("tag") == "button")
                    if step_n["n"] == 1:
                        return _make_llm_response({
                            "thought": "Submit application",
                            "action": "click",
                            "element_id": el_sub["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": True,
                        })
                    if step_n["n"] == 2:
                        return _make_llm_response({
                            "thought": "Fix Telegram handle per newly appeared message",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_tg["id"], "value": "@A_lindemann", "action": "fill"},
                            ],
                        })
                    return _make_llm_response({
                        "thought": "Resubmit",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Thank you for applying!" if done else "None",
                        audit_reason="Submitted" if done else "Form still visible",
                        has_validation_errors=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="NLP",
                        company="Haas",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "NEWLY APPEARED PAGE MESSAGE AFTER LAST SUBMIT" in prompts_seen[1], prompts_seen[1]
                assert "Please enter Telegram handle starting with @username" in prompts_seen[1], prompts_seen[1]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_post_submit_diff_surfaces_newly_appeared_error_to_next_react_step")


def test_codingjobboard_delayed_new_tab_and_non_form_apply_button_not_closed():
    """
    Проверяет сквозную цепочку бага codingjobboard.com:
    1) Кнопка 'APPLY' рядом с 'MORE' в карточке вакансии (вне <form>) НЕ помечается isOptionButton=True;
    2) Клик по 'APPLY' открывает внешнюю вкладку формы с задержкой (~1.6с после клика и через about:blank);
    3) Агент дожидается/подхватывает новую вкладку (и НЕ закрывает её на следующем шаге как popup),
       переключается на форму и успешно отправляет отклик.
    """
    import http.server
    import threading
    from ats.vision_inspector import SubmissionAuditResult

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path.startswith("/apply"):
                import time as _t
                _t.sleep(0.35)
                body = b"""
                <html><body>
                  <form id="ext-form">
                    <label for="em">Email *</label>
                    <input id="em" type="email" required />
                    <button id="sub-btn" type="submit">Submit Application</button>
                  </form>
                  <div id="done" style="display:none;">Application received!</div>
                  <script>
                    document.getElementById('ext-form').addEventListener('submit', (e) => {
                      e.preventDefault();
                      document.getElementById('ext-form').style.display = 'none';
                      document.getElementById('done').style.display = 'block';
                    });
                  </script>
                </body></html>
                """
            else:
                body = b"""
                <html><body>
                  <header><a href="#signin">Sign in</a> <a href="#signup">Sign up</a></header>
                  <div class="job-card">
                    <h3>AI Engineer in Remote</h3>
                    <button id="apply-btn" type="button">APPLY</button>
                    <button id="more-btn" type="button">MORE</button>
                  </div>
                  <script>
                    document.getElementById('apply-btn').addEventListener('click', () => {
                      setTimeout(() => {
                        window.open('/apply', '_blank');
                      }, 1500);
                    });
                  </script>
                </body></html>
                """
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1080, "height": 1920})
            try:
                page = context.new_page()
                page.goto(f"http://127.0.0.1:{port}/job", wait_until="domcontentloaded")

                els_init, _, _, _ = universal_agent.extract_semantic_state(page)
                apply_init = next(e for e in els_init if (e.get("text") or "").upper() == "APPLY")
                assert apply_init.get("isOptionButton") is False, apply_init

                step_n = {"n": 0}
                urls_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompt_txt = _join_messages(messages)
                    for line in prompt_txt.splitlines():
                        if line.startswith("- URL: "):
                            urls_seen.append(line)
                            break
                    step_n["n"] += 1
                    active_p = context.pages[-1]
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(active_p)
                    if step_n["n"] == 1:
                        el_apply = next(e for e in cur_els if (e.get("text") or "").upper() == "APPLY")
                        return _make_llm_response({
                            "thought": "Click APPLY to open external form",
                            "action": "click",
                            "element_id": el_apply["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": False,
                        })
                    if step_n["n"] == 2:
                        el_em = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill email on opened form tab",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_em["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                            ],
                        })
                    el_sub = next(e for e in cur_els if e.get("tag") == "button")
                    return _make_llm_response({
                        "thought": "Submit application",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => Boolean(document.getElementById('done') && document.getElementById('done').style.display === 'block')")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application received!" if done else "None",
                        audit_reason="Submitted" if done else "Form open",
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="AI Engineer",
                        company="WRS Health",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "Application received!" in reason, reason
                assert len(urls_seen) >= 2 and "/apply" in urls_seen[1], urls_seen
            finally:
                browser.close()
    finally:
        srv.shutdown()
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_codingjobboard_delayed_new_tab_and_non_form_apply_button_not_closed")


def test_cross_domain_apply_button_triggers_external_site_handoff():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    assert universal_agent._extract_site_root_domain("https://www.codingjobboard.com/job/123") == "codingjobboard.com"
    assert universal_agent._extract_site_root_domain("https://wrshealth.applytojob.com/apply/abc") == "applytojob.com"
    assert universal_agent._extract_site_root_domain("https://auth.my.games/login") == "my.games"
    assert universal_agent._extract_site_root_domain("https://careers.company.co.uk/job") == "company.co.uk"
    assert universal_agent._is_different_website("https://www.codingjobboard.com/job/1", "https://wrshealth.applytojob.com/apply/2") is True
    assert universal_agent._is_different_website("https://careers.my.games/ru/1", "https://auth.my.games/login") is False
    assert universal_agent._is_different_website("about:blank", "about:blank") is False

    ats_holder = {"url": ""}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/job"):
                target_ats = ats_holder["url"]
                html = f"""
                <html><body>
                  <h1>AI Engineer</h1>
                  <button id="apply-btn" type="button"
                    onclick="setTimeout(function() {{ window.open('{target_ats}', '_blank'); }}, 150);">
                    APPLY
                  </button>
                </body></html>
                """.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)
                return
            html = b"<html><body><h1>External ATS Form</h1><input type='email' placeholder='Email'></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format, *args):
            pass

    srv_board = HTTPServer(("127.0.0.1", 0), _Handler)
    srv_ats = HTTPServer(("127.0.0.1", 0), _Handler)
    board_port = srv_board.server_address[1]
    ats_port = srv_ats.server_address[1]
    ats_holder["url"] = f"http://127.0.0.1:{ats_port}/apply/job-123"
    threading.Thread(target=srv_board.serve_forever, daemon=True).start()
    threading.Thread(target=srv_ats.serve_forever, daemon=True).start()

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    handed_off_urls = []
    llm_calls = {"n": 0}
    open_pages_after = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context()
                page = context.new_page()
                page.goto(f"http://127.0.0.1:{board_port}/job/123", wait_until="domcontentloaded")

                def fake_llm(client, model, messages, **kwargs):
                    llm_calls["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(context.pages[-1])
                    el_apply = next(e for e in cur_els if (e.get("text") or "").upper() == "APPLY")
                    return _make_llm_response({
                        "thought": "Click APPLY button on job board",
                        "action": "click",
                        "element_id": el_apply["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": False,
                    })

                def fake_external_handoff(url: str):
                    handed_off_urls.append(url)
                    return True, f"Сохранено в Отложенные: {url}"

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="AI Engineer",
                        company="WRS Health",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                        on_external_site_handoff=fake_external_handoff,
                    )
                open_pages_after = [pg.url for pg in context.pages if not pg.is_closed()]
                assert ok is True, reason
                assert len(handed_off_urls) == 1, handed_off_urls
                assert handed_off_urls[0] == ats_holder["url"], handed_off_urls
                assert llm_calls["n"] == 1, f"Expected immediate handoff without Step 2 LLM, got {llm_calls['n']}"
                assert len(open_pages_after) == 1 and f":{board_port}" in open_pages_after[0], open_pages_after
            finally:
                browser.close()
    finally:
        srv_board.shutdown()
        srv_ats.shutdown()
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_cross_domain_apply_button_triggers_external_site_handoff")


def test_confirm_submitted_accepts_already_applied_state_and_prompt_warns_against_second_resume():
    """
    Проверяет, что ReAct-агент на странице в уже откликнутом состоянии ('Вы откликнулись' +
    'Отклик другим резюме'):
    1) получает в промпте правило не нажимать повторный отклик другим резюме, а вызывать confirm_submitted;
    2) при вызове action='confirm_submitted' принимает is_already_applied=True, выставляет
       outcome_meta['status'] = 'already_applied' и завершается с True без клика по кнопке.
    """
    from ats import vision_inspector

    html = """
    <html><body>
      <h1>Product Builder (AI)</h1>
      <div data-qa="vacancy-response-already-applied">Вы откликнулись</div>
      <button id="second-resume" onclick="window.__clickedSecond = true;">Отклик другим резюме</button>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    captured_prompts = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html)

                def fake_react_llm(client, model, messages, **kwargs):
                    captured_prompts.append(_join_messages(messages))
                    return _make_llm_response({
                        "thought": "Page is already in applied state, confirm instead of clicking second resume.",
                        "action": "confirm_submitted",
                        "element_id": None,
                        "value": "",
                    })

                def fake_proof_vlm(client, model, messages, **kwargs):
                    return _make_llm_response({
                        "is_genuinely_submitted": False,
                        "is_already_applied": True,
                        "is_submission_pending": False,
                        "is_captcha_active": False,
                        "captcha_type": "none",
                        "confidence": 10,
                        "proof_evidence": "Вы откликнулись",
                        "has_validation_errors": False,
                        "error_details": "None",
                        "reason": "На странице указано Вы откликнулись",
                    })

                out_meta = {}
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react_llm), \
                     patch.object(vision_inspector, "safe_chat_completion", side_effect=fake_proof_vlm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Александр Линдеманн"},
                        cover_letter="Здравствуйте!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Product Builder",
                        company="ЗАО ТГТ",
                        max_steps=3,
                        dry_run=False,
                        lang="ru",
                        outcome_meta=out_meta,
                    )
                clicked_second = page.evaluate("() => Boolean(window.__clickedSecond)")
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    assert ok is True, reason
    assert out_meta.get("status") == "already_applied", out_meta
    assert clicked_second is False, "Agent must not click 'Отклик другим резюме' on already-applied page"
    assert len(captured_prompts) == 1
    assert "already in an applied state" in captured_prompts[0]
    print("✓ test_confirm_submitted_accepts_already_applied_state_and_prompt_warns_against_second_resume")


def test_ashby_radio_questions_unique_signatures_and_portal_vacancy_relevance():
    """
    Проверяет:
    1) Вложенную вёрстку .ashby-job__question > label + .ashby-job__field > input[type=radio]:
       извлечение текста вопросов (включая длинный AI Policy > 500 символов), уникальные groupKey и build_element_signature,
       _resolve_want_checked(..., "No") == True и отсутствие ложного пропуска S0_vision_confirmed на соседних Yes/No группах;
    2) При переходе с карьерного портала (/) на найденную вакансию (/job/sf-backend) с описанием >= 400 символов
       срабатывает проверка соответствия check_discovered_vacancy_fit -> skipped_low_score.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from core import llm
    from ats.form_auditor import verify_microbatch_visually
    from ats.vision_inspector import SubmissionAuditResult

    ai_policy_text = (
        "We encourage you to use AI tools to help research, prepare, or refine your application materials. "
        "However, we ask that you do not use AI tools during live, real-time interviews unless you've been explicitly told otherwise. "
        "Our goal during live conversations is to get a true sense of how you think on your feet, solve problems, and express yourself authentically in the moment. "
        "Please indicate your understanding and agreement to refrain from using AI during live interviews by selecting 'Yes' below. "
        "Please indicate \"Yes\" if you have read and agree to this policy."
    )
    job_html = f"""
    <html><head><title>Senior Software Engineer - Airwallex</title></head><body>
      <h1>Senior Software Engineer, Spend</h1>
      <div id="desc">
        <p>Airwallex is building global financial infrastructure across North America, Europe, and APAC.
        You will design and build scalable backend services for corporate cards, expenses, bills, and procurement.
        Requirements: 5+ years backend engineering experience with Java, Kotlin, Spring Boot, AWS, and Kubernetes.
        Location requirement: You will work from our San Francisco office three days a week on Monday, Wednesday, and Thursday.
        Candidates must be legally authorized to work in the United States without employer visa sponsorship.</p>
      </div>
      <form id="ashby-form">
        <div class="ashby-job__question">
          <label><p class="asterisk">Do you have any relatives currently working for Airwallex?</p><small>Relatives include spouse or siblings.</small></label>
          <div class="ashby-job__field"><p class="ashby-job__field-checkbox">
            <input type="radio" id="rel_yes" name="q_rel" value="true">
            <label for="rel_yes">Yes</label>
            <input type="radio" id="rel_no" name="q_rel" value="false" required>
            <label for="rel_no">No</label>
          </p></div>
        </div>
        <div class="ashby-job__question">
          <label><p class="asterisk">Will you now or in the future require sponsorship for employment visa status?</p></label>
          <div class="ashby-job__field"><p class="ashby-job__field-checkbox">
            <input type="radio" id="spon_yes" name="q_spon" value="true">
            <label for="spon_yes">Yes</label>
            <input type="radio" id="spon_no" name="q_spon" value="false" required>
            <label for="spon_no">No</label>
          </p></div>
        </div>
        <div class="ashby-job__question">
          <label><p class="asterisk">{ai_policy_text}</p></label>
          <div class="ashby-job__field"><p class="ashby-job__field-checkbox">
            <input type="radio" id="ai_yes" name="q_ai" value="true">
            <label for="ai_yes">Yes</label>
            <input type="radio" id="ai_no" name="q_ai" value="false" required>
            <label for="ai_no">No</label>
          </p></div>
        </div>
        <button type="submit" id="sub-btn">Submit application</button>
      </form>
      <div id="done" style="display:none;">Application submitted</div>
      <script>
        document.getElementById('ashby-form').addEventListener('submit', function(e) {{
          e.preventDefault();
          const ok = document.getElementById('rel_no').checked
            && document.getElementById('spon_yes').checked
            && document.getElementById('ai_yes').checked;
          if (ok) {{
            document.getElementById('ashby-form').style.display = 'none';
            document.getElementById('done').style.display = 'block';
          }}
        }});
      </script>
    </body></html>
    """
    portal_html = """
    <html><head><title>Careers Portal</title></head><body>
      <h1>Open Roles</h1>
      <a href="/job/sf-backend">Senior Software Engineer, Spend (San Francisco)</a>
    </body></html>
    """

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = job_html if self.path.startswith("/job/sf-backend") else portal_html
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.goto(f"http://127.0.0.1:{port}/job/sf-backend", wait_until="domcontentloaded")
                elems, _, _, _ = universal_agent.extract_semantic_state(page)
                radios = [e for e in elems if e.get("type") == "radio"]
                assert len(radios) == 6, radios
                sigs = [universal_agent.build_element_signature(r) for r in radios]
                assert len(set(sigs)) == 6, sigs
                assert all(r.get("groupRequired") is True for r in radios), radios
                formatted = universal_agent.format_elements_for_llm(elems)
                assert "[RADIO GROUP 'Do you have any relatives currently working for Airwallex?" in formatted, formatted
                assert "[RADIO GROUP 'Will you now or in the future require sponsorship" in formatted, formatted
                assert "Please indicate \"Yes\" if you have read and agree to this policy" in formatted, formatted

                no_rel = next(r for r in radios if "relatives" in r["label"].lower() and r["label"].endswith(": No"))
                assert universal_agent._resolve_want_checked(no_rel, "No") is True

                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                out_portal = {}
                portal_llm_calls = {"n": 0}

                def fake_portal_react(client, model, messages, **kwargs):
                    portal_llm_calls["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    link = next(e for e in cur_els if e.get("tag") == "a")
                    return _make_llm_response({
                        "thought": "Open the matching job link on portal",
                        "action": "click",
                        "element_id": link["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": False,
                    })

                def fake_fit_llm(client, model, messages, **kwargs):
                    prompt_txt = _join_messages(messages)
                    if "page_kind" in prompt_txt:
                        return _make_llm_response({
                            "page_kind": "vacancy_with_description",
                            "vacancy_title": "Senior Software Engineer, Spend",
                            "company": "Airwallex",
                        })
                    if "market_scope" in prompt_txt and "fit_score" not in prompt_txt:
                        return _make_llm_response({
                            "market_scope": "international_or_relocation",
                            "language": "en",
                            "reason": "San Francisco office",
                        })
                    return _make_llm_response({
                        "is_target_stack": True,
                        "is_primary_stack": True,
                        "work_format": "office_no_sponsor",
                        "has_visa_or_citizenship_barrier": True,
                        "english_and_local_lang_ok": True,
                        "fit_score": 4,
                        "language": "en",
                        "verdict": "Офис в Сан-Франциско без визового спонсорства",
                        "cover_letter": "",
                    })

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1", "min_fit_score": 7}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_portal_react), \
                     patch("core.llm.safe_chat_completion", side_effect=fake_fit_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok_p, rsn_p = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hello!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Senior Software Engineer, Spend",
                        company="Airwallex",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                        outcome_meta=out_portal,
                    )
                assert ok_p is False, rsn_p
                assert out_portal.get("status") == "skipped_low_score", out_portal
                assert out_portal.get("score") == 4, out_portal
                assert portal_llm_calls["n"] == 1, "Form ReAct LLM must not run after low-score check"

                page.goto(f"http://127.0.0.1:{port}/job/sf-backend", wait_until="domcontentloaded")
                step_c = {"n": 0}

                def fake_form_react(client, model, messages, **kwargs):
                    step_c["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step_c["n"] == 1:
                        r_rel_no = next(e for e in cur_els if "relatives" in (e.get("label") or "").lower() and e["label"].endswith(": No"))
                        return _make_llm_response({
                            "thought": "Answer No to relatives",
                            "action": "batch_fill",
                            "fields": [{"element_id": r_rel_no["id"], "action": "check", "value": "No"}],
                        })
                    if step_c["n"] == 2:
                        r_spon_yes = next(e for e in cur_els if "sponsorship" in (e.get("label") or "").lower() and e["label"].endswith(": Yes"))
                        r_ai_yes = next(e for e in cur_els if "ai tools" in (e.get("label") or "").lower() and e["label"].endswith(": Yes"))
                        return _make_llm_response({
                            "thought": "Answer Yes to sponsorship and Yes to AI policy",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": r_spon_yes["id"], "action": "check", "value": "Yes"},
                                {"element_id": r_ai_yes["id"], "action": "check", "value": "Yes"},
                            ],
                        })
                    sub = next(e for e in cur_els if e.get("tag") == "button")
                    return _make_llm_response({
                        "thought": "Submit application",
                        "action": "click",
                        "element_id": sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_vis(page, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {"element_id": it["element_id"], "action": it["action_name"], "status": "confirmed", "note": "checked"}
                            for it in exec_items
                        ],
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted" if done else "None",
                        audit_reason="Submitted" if done else "Open",
                        has_validation_errors=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_form_react), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_vis), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok_f, rsn_f = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hello!",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Senior Software Engineer, Spend",
                        company="Airwallex",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok_f is True, rsn_f
            finally:
                browser.close()
    finally:
        srv.shutdown()
        if os.path.exists(pdf_path):
            os.remove(pdf_path)

    print("✓ test_ashby_radio_questions_unique_signatures_and_portal_vacancy_relevance")


def test_active_modal_isolates_background_apply_buttons_and_prioritizes_form():
    from ats.vision_inspector import SubmissionAuditResult

    bg_links = "\n".join(f'<a href="/nav/{i}">Nav item {i}</a>' for i in range(20))
    html = f"""
    <html><body>
      <nav>{bg_links}</nav>
      <h1>Solution Architect</h1>
      <button id="apply_top" onclick="document.getElementById('apply_modal').style.display='block';">Откликнуться</button>
      <p>Vacancy description text...</p>
      <button id="apply_bottom" onclick="document.getElementById('apply_modal').style.display='block';">Откликнуться (низ)</button>

      <div id="apply_modal" role="dialog" aria-modal="true" style="display:none;position:fixed;inset:100px;width:520px;height:360px;background:#fff;z-index:999;">
        <h2>Отклик на вакансию</h2>
        <label for="modal_letter">Сопроводительное письмо</label>
        <textarea id="modal_letter" required></textarea>
        <button id="modal_submit" type="submit" onclick="
          if (document.getElementById('modal_letter').value.trim()) {{
            document.getElementById('apply_modal').style.display='none';
            document.getElementById('done_msg').style.display='block';
          }}
        ">Отправить отклик</button>
      </div>
      <div id="done_msg" style="display:none">Вы откликнулись</div>
    </body></html>
    """
    captured_prompts = []

    def fake_react(client, model, messages, **kwargs):
        prompt = _join_messages(messages)
        captured_prompts.append(prompt)
        step_num = len(captured_prompts)
        if step_num == 1:
            cur_els_1, _, _, _ = universal_agent.extract_semantic_state(page)
            apply_top = next(e for e in cur_els_1 if (e.get("text") or e.get("label")) == "Откликнуться")
            return _make_llm_response({
                "thought": "Open apply modal",
                "action": "click",
                "element_id": apply_top["id"],
                "value": "",
                "is_advancing": True,
                "is_final_submit": False,
            })
        if step_num == 2:
            assert "Active Modal Dialog: OPEN" in prompt, prompt[:600]
            inter_sec = prompt.split("INTERACTIVE ELEMENTS:")[1].split("DECISION RULES:")[0] if "DECISION RULES:" in prompt.split("INTERACTIVE ELEMENTS:")[1] else prompt.split("INTERACTIVE ELEMENTS:")[1]
            assert "Откликнуться (низ)" not in inter_sec, f"Background apply button must be hidden: {inter_sec}"
            assert "Nav item 0" not in inter_sec, f"Background nav links must be hidden: {inter_sec}"
            assert "Отправить отклик" in inter_sec and "Сопроводительное письмо" in inter_sec, inter_sec
            cur_els, _, _, scroll_inf = universal_agent.extract_semantic_state(page)
            assert scroll_inf.get("activeModalHasForm") is True
            modal_els = [e for e in cur_els if e.get("inActiveModal")]
            ta = next(e for e in modal_els if e["tag"] == "textarea")
            return _make_llm_response({
                "thought": "Fill modal cover letter",
                "action": "batch_fill",
                "fields": [{"element_id": ta["id"], "action": "fill", "value": "Готов обсудить архитектуру"}],
            })
        cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
        sub = next(e for e in cur_els if e.get("inActiveModal") and e["tag"] == "button")
        return _make_llm_response({
            "thought": "Submit modal application",
            "action": "click",
            "element_id": sub["id"],
            "value": "",
            "is_advancing": True,
            "is_final_submit": True,
        })

    def fake_vis(page, exec_items, *args, **kwargs):
        return {
            "page_state": "form",
            "items": [
                {"element_id": it["element_id"], "action": it["action_name"], "status": "confirmed", "note": "filled"}
                for it in exec_items
            ],
        }

    def fake_proof(client, model_name, pg, vision_model="mock"):
        done = pg.evaluate("() => document.getElementById('done_msg').style.display === 'block'")
        return SubmissionAuditResult(
            is_confirmed=bool(done),
            proof_quote="Вы откликнулись" if done else "None",
            audit_reason="Confirmed" if done else "Still open",
            has_validation_errors=False,
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html)
            with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                 patch("agents.universal_agent.get_llm_client", return_value=object()), \
                 patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                 patch("agents.universal_agent.diagnose_and_unblock_overlay", return_value=(False, "")), \
                 patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_vis), \
                 patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                 patch("agents.universal_agent.wait_for_page_hydration"), \
                 patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                 patch("agents.universal_agent._finalize_playbook_learning"), \
                 patch("core.db.get_ats_playbook", return_value=None):
                ok_m, rsn_m = universal_agent.run_universal_react_agent(
                    page=page,
                    candidate_cfg={"email": "a@b.c", "name": "Александр Линдеманн"},
                    cover_letter="Готов обсудить архитектуру",
                    pdf_path="",
                    qa_cfg={},
                    vacancy_title="Solution Architect",
                    company="РСХБ-Интех",
                    max_steps=5,
                    dry_run=False,
                    lang="ru",
                )
            assert ok_m is True, f"Expected modal isolation flow to succeed, got: {ok_m}, {rsn_m}"
            assert len(captured_prompts) == 3
        finally:
            browser.close()

    print("✓ test_active_modal_isolates_background_apply_buttons_and_prioritizes_form")


def test_corner_chat_widget_not_treated_as_blocking_modal_and_modal_iframe_preserved():
    chat_html = """
    <html><body>
      <form id="app_form">
        <label for="email">Email</label><input id="email" type="email" required />
        <button type="submit">Apply</button>
      </form>
      <div role="dialog" style="position:fixed;right:12px;bottom:12px;width:280px;height:200px;background:#fff;">
        <textarea placeholder="Ask support..."></textarea>
        <button type="button">Send</button>
      </div>
    </body></html>
    """
    iframe_modal_html = """
    <html><body>
      <button id="bg_btn">Apply Background</button>
      <div role="dialog" aria-modal="true" style="position:fixed;left:100px;top:80px;width:640px;height:480px;background:#fff;">
        <button id="close_btn">Close</button>
        <iframe style="width:600px;height:400px;" srcdoc='
          <html><body>
            <form><input id="f_name" type="text" placeholder="Full Name" required /><button type="submit">Submit</button></form>
          </body></html>
        '></iframe>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page1 = browser.new_page(viewport={"width": 1280, "height": 900})
            page1.set_content(chat_html)
            els1, _, _, si1 = universal_agent.extract_semantic_state(page1)
            assert not si1.get("activeModalIsStrict"), f"Non-modal corner chat widget must not set activeModalIsStrict: {si1}"
            fmt1 = universal_agent.format_elements_for_llm(els1)
            assert "Email" in fmt1 and "Apply" in fmt1, fmt1

            page2 = browser.new_page(viewport={"width": 1280, "height": 900})
            page2.set_content(iframe_modal_html)
            page2.wait_for_timeout(300)
            els2, _, _, si2 = universal_agent.extract_semantic_state(page2)
            assert si2.get("activeModalHasForm") is True, si2
            assert si2.get("activeModalHasIframe") is True, si2
            modal_scoped = [
                e for e in els2
                if e.get("inActiveModal") or e.get("inFloatingPortal") or (si2.get("activeModalHasIframe") and e.get("inChildFrame"))
            ]
            assert any(e.get("placeholder") == "Full Name" for e in modal_scoped), modal_scoped
            assert not any(e.get("text") == "Apply Background" for e in modal_scoped), modal_scoped
        finally:
            browser.close()

    print("✓ test_corner_chat_widget_not_treated_as_blocking_modal_and_modal_iframe_preserved")


def test_captcha_deferred_until_form_filled_then_solved_before_submit():
    """
    Сквозная цепочка бага RecruitGarden (агент сразу кликал чекбокс 'Я не робот' на старте шага и вставал):
    1) Клик APPLY открывает модалку с формой (required name/email) и чекбоксом 'I am not a robot' в конце;
    2) Шаг 2 (модалка открыта, поля пустые): капча НЕ решается сразу — откладывается до Submit,
       промпт содержит 'Captcha Status: PRESENT' и запрет кликать чекбокс самому;
    3) LLM заполняет поля по очереди (batch_fill name+email);
    4) Шаг 3 (поля заполнены, чекбокс не отмечен): снова дефerral (чекбокс required);
       LLM кликает Submit с is_final_submit — капча решается автоматически непосредственно перед кликом
       (реальная цепочка: реальный is_any_captcha_on_page + реальный check_and_solve_captcha кликает чекбокс);
    5) Submit проходит — 'Application submitted successfully' показан.
    """
    from ats.vision_inspector import SubmissionAuditResult
    from ats import captcha_solver

    html = """
    <html><body>
      <h1>Senior Java Engineer (Java/Spring Boot)</h1>
      <p>We are looking for an experienced Senior Java Engineer to join our platform team.</p>
      <button id="apply_btn" onclick="document.getElementById('apply_modal').style.display='block';">APPLY</button>

      <div id="apply_modal" role="dialog" aria-modal="true" style="display:none;position:fixed;top:100px;left:100px;width:520px;height:420px;background:#fff;z-index:999;padding:20px;">
        <h2>Application — Senior Java Engineer</h2>
        <form id="apply_form">
          <div class="field">
            <label for="fname">Full name *</label>
            <input id="fname" type="text" required />
          </div>
          <div class="field">
            <label for="femail">Email *</label>
            <input id="femail" type="email" required />
          </div>
          <label class="robot-row"><input id="robot_cb" type="checkbox" required /> I am not a robot</label>
          <button id="sub_btn" type="submit">Submit application</button>
        </form>
      </div>
      <div id="done_msg" style="display:none">Application submitted successfully</div>
      <script>
        document.getElementById('apply_form').addEventListener('submit', function(e) {
          e.preventDefault();
          var n = document.getElementById('fname').value.trim();
          var em = document.getElementById('femail').value.trim();
          var cb = document.getElementById('robot_cb').checked;
          if (n && em && cb) {
            document.getElementById('apply_modal').style.display = 'none';
            document.getElementById('done_msg').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html)

                prompts_seen = []
                solve_contexts = []
                real_solve = captcha_solver.check_and_solve_captcha
                step_n = {"n": 0}

                def spy_solve(pg, ctx="", **kwargs):
                    solve_contexts.append(ctx)
                    return real_solve(pg, ctx, **kwargs)

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step_n["n"] == 1:
                        apply_btn = next(e for e in cur_els if (e.get("text") or e.get("label") or "").strip() == "APPLY")
                        return _make_llm_response({
                            "thought": "Open the application form",
                            "action": "click",
                            "element_id": apply_btn["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": False,
                        })
                    if step_n["n"] == 2:
                        el_n = next(e for e in cur_els if "full name" in (e.get("label") or "").lower())
                        el_em = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill required fields top-to-bottom",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_n["id"], "value": "Aleksandr Lindemann", "action": "fill"},
                                {"element_id": el_em["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                            ],
                        })
                    sub_btn = next(e for e in cur_els if e.get("tag") == "button" and "submit" in (e.get("text") or "").lower())
                    return _make_llm_response({
                        "thought": "All fields filled — click Submit (agent solves captcha automatically)",
                        "action": "click",
                        "element_id": sub_btn["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {"element_id": it.get("element_id"), "action": it.get("action_name"),
                             "field": it.get("field_label"), "status": "confirmed", "note": "filled"}
                            for it in exec_items
                        ],
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done_msg').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted successfully" if done else "None",
                        audit_reason="Submitted" if done else "Not submitted",
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.diagnose_and_unblock_overlay", return_value=(False, "")), \
                     patch("agents.universal_agent.check_and_solve_captcha", side_effect=spy_solve), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Aleksandr Lindemann"},
                        cover_letter="Experienced Senior Java engineer ready to contribute.",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Senior Java Engineer (Java/Spring Boot)",
                        company="RecruitGarden",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert "Application submitted successfully" in reason, reason
                assert not any("Step 2" in c or "Step 3" in c for c in solve_contexts), f"Captcha must be deferred at steps 2/3: {solve_contexts}"
                assert len(solve_contexts) == 1, f"Expected exactly one captcha solve before Submit: {solve_contexts}"
                assert solve_contexts[0].startswith("Перед нажатием кнопки отправки"), solve_contexts[0]
                assert "Captcha Status: PRESENT" in prompts_seen[1], prompts_seen[1][:800]
                assert "DO NOT click the captcha" in prompts_seen[1]
                assert "Captcha Status: PRESENT" in prompts_seen[2], prompts_seen[2][:800]
                assert page.evaluate("() => document.getElementById('robot_cb').checked") is True
                assert page.evaluate("() => document.getElementById('done_msg').style.display") == "block"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_captcha_deferred_until_form_filled_then_solved_before_submit")


def test_captcha_deferred_on_site_without_required_attrs():
    """
    Сквозная цепочка для сайтов БЕЗ required-атрибутов (структурный сигнал дефerral:
    пустое текстовое поле + активная кнопка Submit — без подстрочных эвристик):
    1) Клик APPLY открывает модалку с формой (без required-атрибутов) и чекбоксом 'I am not a robot';
    2) Шаг 2 (модалка открыта, поля пустые): капча НЕ решается сразу — откладывается до заполнения формы,
       промпт содержит 'Captcha Status: PRESENT' и запрет кликать чекбокс самому;
    3) LLM заполняет поля (batch_fill name+email);
    4) Шаг 3 (поля заполнены): форма готова — капча решается сразу на старте шага
       (реальная цепочка: реальный is_any_captcha_on_page + реальный check_and_solve_captcha кликает чекбокс);
    5) LLM кликает Submit — отправка проходит.
    """
    from ats.vision_inspector import SubmissionAuditResult
    from ats import captcha_solver

    html = """
    <html><body>
      <h1>Data Engineer (Remote)</h1>
      <p>Join our data platform team.</p>
      <button id="apply_btn" onclick="document.getElementById('apply_modal').style.display='block';">APPLY</button>

      <div id="apply_modal" role="dialog" aria-modal="true" style="display:none;position:fixed;top:100px;left:100px;width:520px;height:420px;background:#fff;z-index:999;padding:20px;">
        <h2>Application — Data Engineer</h2>
        <form id="apply_form">
          <div class="field">
            <label for="fname">Full name</label>
            <input id="fname" type="text" />
          </div>
          <div class="field">
            <label for="femail">Email</label>
            <input id="femail" type="email" />
          </div>
          <label class="robot-row"><input id="robot_cb" type="checkbox" /> I am not a robot</label>
          <button id="sub_btn" type="submit">Submit application</button>
        </form>
      </div>
      <div id="done_msg" style="display:none">Application submitted successfully</div>
      <script>
        document.getElementById('apply_form').addEventListener('submit', function(e) {
          e.preventDefault();
          var n = document.getElementById('fname').value.trim();
          var em = document.getElementById('femail').value.trim();
          var cb = document.getElementById('robot_cb').checked;
          if (n && em && cb) {
            document.getElementById('apply_modal').style.display = 'none';
            document.getElementById('done_msg').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html)

                prompts_seen = []
                solve_contexts = []
                real_solve = captcha_solver.check_and_solve_captcha
                step_n = {"n": 0}

                def spy_solve(pg, ctx="", **kwargs):
                    solve_contexts.append(ctx)
                    return real_solve(pg, ctx, **kwargs)

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step_n["n"] == 1:
                        apply_btn = next(e for e in cur_els if (e.get("text") or e.get("label") or "").strip() == "APPLY")
                        return _make_llm_response({
                            "thought": "Open the application form",
                            "action": "click",
                            "element_id": apply_btn["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": False,
                        })
                    if step_n["n"] == 2:
                        el_n = next(e for e in cur_els if "full name" in (e.get("label") or "").lower())
                        el_em = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill the form fields",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_n["id"], "value": "Aleksandr Lindemann", "action": "fill"},
                                {"element_id": el_em["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                            ],
                        })
                    sub_btn = next(e for e in cur_els if e.get("tag") == "button" and "submit" in (e.get("text") or "").lower())
                    return _make_llm_response({
                        "thought": "Form filled — click Submit",
                        "action": "click",
                        "element_id": sub_btn["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {"element_id": it.get("element_id"), "action": it.get("action_name"),
                             "field": it.get("field_label"), "status": "confirmed", "note": "filled"}
                            for it in exec_items
                        ],
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done_msg').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted successfully" if done else "None",
                        audit_reason="Submitted" if done else "Not submitted",
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.diagnose_and_unblock_overlay", return_value=(False, "")), \
                     patch("agents.universal_agent.check_and_solve_captcha", side_effect=spy_solve), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Aleksandr Lindemann"},
                        cover_letter="Experienced Data engineer ready to contribute.",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Data Engineer (Remote)",
                        company="NoRequiredJobs",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert "Application submitted successfully" in reason, reason
                assert not any("Step 2" in c for c in solve_contexts), f"Captcha must be deferred at step 2: {solve_contexts}"
                assert len(solve_contexts) >= 1, f"Expected captcha solve via real chain: {solve_contexts}"
                assert "Captcha Status: PRESENT" in prompts_seen[1], prompts_seen[1][:800]
                assert "DO NOT click the captcha" in prompts_seen[1]
                assert page.evaluate("() => document.getElementById('robot_cb').checked") is True
                assert page.evaluate("() => document.getElementById('done_msg').style.display") == "block"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_captcha_deferred_on_site_without_required_attrs")


def test_captcha_deferred_when_submit_disabled_until_form_filled():
    """
    Сквозная цепочка gotcha recruitgarden.com (Fix A): форма БЕЗ required-атрибутов,
    кнопка Submit disabled до заполнения полей, чекбокс согласия с меткой 'I am not a robot':
    1) Клик APPLY открывает модалку с пустой формой и disabled Submit;
    2) Шаг 2 (поля пустые, Submit disabled): капча НЕ решается сразу — дефerral до заполнения полей
       (структурный сигнал: пустое текстовое поле + кнопка Submit ПРИСУТСТВУЕТ независимо от disabled),
       промпт содержит 'Captcha Status: PRESENT' и запрет кликать чекбокс самому;
    3) LLM заполняет поля (batch_fill name+email) — Submit разблокируется через JS;
    4) Шаг 3 (поля заполнены): капча решается сразу на старте шага
       (реальная цепочка: реальный is_any_captcha_on_page + реальный check_and_solve_captcha кликает чекбокс);
    5) LLM кликает разблокированный Submit — отправка проходит.
    """
    from ats.vision_inspector import SubmissionAuditResult
    from ats import captcha_solver

    html = """
    <html><body>
      <h1>Senior Java Engineer (Java/Spring Boot)</h1>
      <p>We are looking for an experienced Senior Java Engineer.</p>
      <button id="apply_btn" onclick="document.getElementById('apply_modal').style.display='block';">APPLY</button>

      <div id="apply_modal" role="dialog" aria-modal="true" style="display:none;position:fixed;top:100px;left:100px;width:520px;height:420px;background:#fff;z-index:999;padding:20px;">
        <h2>Application — Senior Java Engineer</h2>
        <form id="apply_form">
          <div class="field">
            <label for="fname">Full name</label>
            <input id="fname" type="text" />
          </div>
          <div class="field">
            <label for="femail">Email</label>
            <input id="femail" type="email" />
          </div>
          <label class="robot-row"><input id="robot_cb" type="checkbox" /> I am not a robot</label>
          <button id="sub_btn" type="submit" disabled>Submit application</button>
        </form>
      </div>
      <div id="done_msg" style="display:none">Application submitted successfully</div>
      <script>
        document.getElementById('apply_form').addEventListener('input', function() {
          var n = document.getElementById('fname').value.trim();
          var em = document.getElementById('femail').value.trim();
          document.getElementById('sub_btn').disabled = !(n && em);
        });
        document.getElementById('apply_form').addEventListener('submit', function(e) {
          e.preventDefault();
          var n = document.getElementById('fname').value.trim();
          var em = document.getElementById('femail').value.trim();
          var cb = document.getElementById('robot_cb').checked;
          if (n && em && cb) {
            document.getElementById('apply_modal').style.display = 'none';
            document.getElementById('done_msg').style.display = 'block';
          }
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 1920})
                page.set_content(html)

                prompts_seen = []
                solve_contexts = []
                state_seen = {}
                real_solve = captcha_solver.check_and_solve_captcha
                step_n = {"n": 0}

                def spy_solve(pg, ctx="", **kwargs):
                    solve_contexts.append(ctx)
                    return real_solve(pg, ctx, **kwargs)

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step_n["n"] == 1:
                        apply_btn = next(e for e in cur_els if (e.get("text") or e.get("label") or "").strip() == "APPLY")
                        return _make_llm_response({
                            "thought": "Open the application form",
                            "action": "click",
                            "element_id": apply_btn["id"],
                            "value": "",
                            "is_advancing": True,
                            "is_final_submit": False,
                        })
                    if step_n["n"] == 2:
                        state_seen["submit_disabled_at_step2"] = page.evaluate(
                            "() => document.getElementById('sub_btn').disabled")
                        el_n = next(e for e in cur_els if "full name" in (e.get("label") or "").lower())
                        el_em = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill the form fields — Submit will unlock",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_n["id"], "value": "Aleksandr Lindemann", "action": "fill"},
                                {"element_id": el_em["id"], "value": "contact.lindemann@gmail.com", "action": "fill"},
                            ],
                        })
                    sub_btn = next(e for e in cur_els if e.get("tag") == "button" and "submit" in (e.get("text") or "").lower())
                    return _make_llm_response({
                        "thought": "Form filled and Submit enabled — click it",
                        "action": "click",
                        "element_id": sub_btn["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    return {
                        "page_state": "form",
                        "items": [
                            {"element_id": it.get("element_id"), "action": it.get("action_name"),
                             "field": it.get("field_label"), "status": "confirmed", "note": "filled"}
                            for it in exec_items
                        ],
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('done_msg').style.display === 'block'")
                    return SubmissionAuditResult(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted successfully" if done else "None",
                        audit_reason="Submitted" if done else "Not submitted",
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.diagnose_and_unblock_overlay", return_value=(False, "")), \
                     patch("agents.universal_agent.check_and_solve_captcha", side_effect=spy_solve), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact.lindemann@gmail.com", "name": "Aleksandr Lindemann"},
                        cover_letter="Experienced Senior Java engineer ready to contribute.",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Senior Java Engineer (Java/Spring Boot)",
                        company="RecruitGarden",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert "Application submitted successfully" in reason, reason
                assert state_seen.get("submit_disabled_at_step2") is True, state_seen
                assert not any("Step 2" in c for c in solve_contexts), f"Captcha must be deferred at step 2: {solve_contexts}"
                assert len(solve_contexts) >= 1, f"Expected captcha solve via real chain: {solve_contexts}"
                assert "Captcha Status: PRESENT" in prompts_seen[1], prompts_seen[1][:800]
                assert "DO NOT click the captcha" in prompts_seen[1]
                assert page.evaluate("() => document.getElementById('robot_cb').checked") is True
                assert page.evaluate("() => document.getElementById('done_msg').style.display") == "block"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_captcha_deferred_when_submit_disabled_until_form_filled")


def test_captcha_solver_defers_click_until_form_fields_filled():
    """
    Юнит-тест Fix B.3 (стратегия «поля сначала» в модуле капчи):
    - в форме рядом с капчей есть незаполненные поля — check_and_solve_captcha возвращает False,
      НЕ кликая чекбокс и НЕ вызывая пользователя (агент сначала заполнит поля);
    - has_unfilled_form_fields_near_captcha: True до заполнения / False после заполнения;
    - после заполнения полей чекбокс кликается реальной цепочкой и возвращается True.
    """
    from ats import captcha_solver

    html = """
    <html><body>
      <div id="apply_modal" role="dialog" aria-modal="true" style="position:fixed;top:100px;left:100px;width:520px;height:420px;background:#fff;z-index:999;padding:20px;">
        <h2>Application</h2>
        <form id="apply_form">
          <div class="field">
            <label for="fname">Full name</label>
            <input id="fname" type="text" />
          </div>
          <div class="field">
            <label for="femail">Email</label>
            <input id="femail" type="email" />
          </div>
          <label class="robot-row"><input id="robot_cb" type="checkbox" /> I am not a robot</label>
          <button id="sub_btn" type="submit">Submit</button>
        </form>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 900})
            page.set_content(html)

            user_calls = []

            def spy_wait(pg, reason_desc=""):
                user_calls.append(reason_desc)
                return False

            with patch("ats.captcha_solver.wait_for_user_captcha", side_effect=spy_wait):
                assert captcha_solver.has_unfilled_form_fields_near_captcha(page) is True
                ok_before = captcha_solver.check_and_solve_captcha(page, "Unit test before fill")
                assert ok_before is False, "Captcha must be deferred until form is filled"
                assert not user_calls, f"User must not be called prematurely: {user_calls}"
                assert page.evaluate("() => document.getElementById('robot_cb').checked") is False

                page.fill("#fname", "Aleksandr Lindemann")
                page.fill("#femail", "contact.lindemann@gmail.com")
                assert captcha_solver.has_unfilled_form_fields_near_captcha(page) is False

                ok_after = captcha_solver.check_and_solve_captcha(page, "Unit test after fill")
                assert ok_after is True, "Checkbox must be clicked after form is filled"
                assert page.evaluate("() => document.getElementById('robot_cb').checked") is True
                assert not user_calls, f"User must not be called: {user_calls}"
        finally:
            browser.close()
    print("✓ test_captcha_solver_defers_click_until_form_fields_filled")


def test_vision_checkpoint_feedback_structured_in_next_step_prompt():
    """После batch_fill + Vision Checkpoint промпт следующего шага должен содержать структурированный
    VISION CHECKPOINT FEEDBACK: CONFIRMED-поля (не перезаполнять) и NOT CONFIRMED-поля (исправить)."""
    from ats.vision_inspector import SubmissionAuditResult

    html_form = """
    <html><body>
      <form id="app-form">
        <div class="field">
          <label for="name">Full Name*</label>
          <input id="name" type="text" required />
        </div>
        <div class="field">
          <label for="email">Email*</label>
          <input id="email" type="email" required />
        </div>
        <div class="field">
          <label for="msg">Message</label>
          <textarea id="msg"></textarea>
        </div>
        <button id="submit-btn" type="submit">Submit application</button>
      </form>
      <div id="done" style="display:none;">Thank you for applying!</div>
      <script>
        document.getElementById('app-form').addEventListener('submit', (e) => {
          e.preventDefault();
          document.getElementById('app-form').style.display = 'none';
          document.getElementById('done').style.display = 'block';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html_form)
                step_n = {"n": 0}
                prompts_seen = []

                def fake_llm(client, model, messages, **kwargs):
                    prompts_seen.append(_join_messages(messages))
                    step_n["n"] += 1
                    cur_els, _, _, _ = universal_agent.extract_semantic_state(page)
                    el_name = next(e for e in cur_els if "name" in (e.get("label") or "").lower())
                    el_email = next(e for e in cur_els if "email" in (e.get("label") or "").lower())
                    el_sub = next(e for e in cur_els if e.get("tag") == "button" and e.get("type") == "submit")

                    if step_n["n"] == 1:
                        return _make_llm_response({
                            "thought": "Fill both fields",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_name["id"], "value": "Aleksandr Lindemann", "action": "fill"},
                                {"element_id": el_email["id"], "value": "contact@example.com", "action": "fill"},
                            ],
                        })
                    if step_n["n"] == 2:
                        return _make_llm_response({
                            "thought": "Re-fill email per Vision feedback",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": el_email["id"], "value": "contact@example.com", "action": "fill"},
                            ],
                        })
                    return _make_llm_response({
                        "thought": "Submit application",
                        "action": "click",
                        "element_id": el_sub["id"],
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_microbatch_vis(pg, exec_items, *args, **kwargs):
                    items = []
                    for it in exec_items:
                        lbl = (it.get("field_label") or "").lower()
                        status = "unconfirmed" if "email" in lbl else "confirmed"
                        items.append({
                            "element_id": it.get("element_id"),
                            "action": it.get("action_name"),
                            "field": it.get("field_label"),
                            "status": status,
                            "note": "OK" if status == "confirmed" else "Value not visible on screen",
                        })
                    return {
                        "page_state": "form",
                        "items": items,
                        "form_scan": {
                            "unfilled_fields": ["Message — empty textarea"],
                            "visible_buttons": ["Submit application"],
                            "observations": ["поле Message пустовало на скриншоте"],
                        },
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    is_done = pg.evaluate("() => document.getElementById('done').style.display === 'block'")
                    if is_done:
                        return SubmissionAuditResult(True, "Thank you for applying!", "Submitted")
                    return SubmissionAuditResult(False, "Not submitted", "", has_validation_errors=False)

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=object()), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_microbatch_vis), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent.distill_ats_playbook", return_value=None), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "contact@example.com", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Backend Engineer",
                        company="Agoda",
                        max_steps=6,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert len(prompts_seen) >= 2, f"Expected at least 2 prompts, got {len(prompts_seen)}"
                fb_prompt = prompts_seen[1]
                assert "VISION CHECKPOINT FEEDBACK" in fb_prompt, "Feedback section missing in next-step prompt"
                assert "CONFIRMED" in fb_prompt and "Full Name" in fb_prompt, "Confirmed field line missing"
                assert "do NOT re-fill" in fb_prompt, "Do-not-refill instruction missing"
                assert "NOT CONFIRMED" in fb_prompt and "Email" in fb_prompt, "Unconfirmed field line missing"
                assert "VISION FORM SCAN" in fb_prompt, "Vision form-scan hints section missing"
                assert "Message" in fb_prompt and "fill BEFORE Submit" in fb_prompt, "Unfilled-on-screen hint missing"
                assert "Submit application" in fb_prompt, "Visible buttons hint missing"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.unlink(pdf_path)


if __name__ == "__main__":
    test_dom_extraction_floating_placeholders_and_overlay_cards()
    test_perform_file_upload_guards_and_success()
    test_file_input_section_context_distinguishes_resume_vs_cover_letter()
    test_navigation_link_not_blocked_and_direct_mailto_handoff()
    test_post_submit_audit_runs_with_redirect_callback_and_ajax_form()
    test_sr_only_checkbox_portal_listbox_and_stagnation_vision()
    test_pending_submit_waits_and_records_batch_failures()
    test_audit_does_not_false_positive_on_negated_reason_and_nav_links()
    test_skips_auth_or_registration_wall_without_password_in_prompt()
    test_scrollable_searchable_combobox_and_missing_option_reporting()
    test_vision_filter_preserves_unselected_combobox_error()
    test_shadow_dom_form_extraction_and_interaction()
    test_url_ping_pong_does_not_reset_progress()
    test_consent_checkboxes_and_static_data_placeholder_combobox()
    test_radix_companion_checkbox_wrapper_div_and_submit_stagnation()
    test_dropdown_handler_llm_semantic_match_react_chip_and_phone_code()
    test_format_elements_prioritizes_main_apply_links_over_giant_nav()
    test_format_elements_marks_empty_select_unfilled_disabled_and_filled()
    test_shadow_dom_disabled_submit_guard_and_async_autocomplete_dropdown()
    test_ashby_yes_no_button_groups_cover_letter_and_na_skip()
    test_submit_bypasses_preflight_vision_and_resets_cache_on_site_validation_error()
    test_google_forms_aria_radiogroup_scale_checkbox_and_alerts()
    test_rejected_submit_blocks_redundant_resubmit_and_surfaces_vision_feedback()
    test_vision_confirmed_allows_updating_text_and_captcha_enables_submit()
    test_submit_click_rotates_strategies_when_first_click_does_not_advance()
    test_advise_stuck_agent_visually_uses_viewport_for_tall_pages_and_dom_truth()
    test_post_submit_dom_diff_and_before_after_crop_detects_already_applied()
    test_post_submit_diff_surfaces_newly_appeared_error_to_next_react_step()
    test_codingjobboard_delayed_new_tab_and_non_form_apply_button_not_closed()
    test_cross_domain_apply_button_triggers_external_site_handoff()
    test_confirm_submitted_accepts_already_applied_state_and_prompt_warns_against_second_resume()
    test_ashby_radio_questions_unique_signatures_and_portal_vacancy_relevance()
    test_active_modal_isolates_background_apply_buttons_and_prioritizes_form()
    test_corner_chat_widget_not_treated_as_blocking_modal_and_modal_iframe_preserved()
    test_captcha_deferred_until_form_filled_then_solved_before_submit()
    test_captcha_deferred_on_site_without_required_attrs()
    test_captcha_deferred_when_submit_disabled_until_form_filled()
    test_captcha_solver_defers_click_until_form_fields_filled()
    test_vision_checkpoint_feedback_structured_in_next_step_prompt()
    print("\n ALL UNIVERSAL AGENT TESTS PASSED!")
