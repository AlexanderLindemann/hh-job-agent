#!/usr/bin/env python3
"""
Интеграционные тесты для модульных Action Skills, микро-пакетов (<= 5 действий),
Vision Checkpoint, переключения стратегий и телеметрии в SQLite.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import os
import re
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from ats import ats_action_skills
from core import db
from ats import form_auditor
from agents import universal_agent


def _make_llm_response(payload: dict):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )


def test_action_telemetry_sqlite_ranking():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        tmp_db = tf.name
    try:
        with patch.object(db, "DB_PATH", tmp_db):
            db.init_db()
            gh_url = "https://job-boards.greenhouse.io/wrike/jobs/4758568005"
            db.record_action_strategy_outcome(gh_url, "AUTOCOMPLETE_PICK", "S1_click_option", False, "did not stick")
            db.record_action_strategy_outcome(gh_url, "AUTOCOMPLETE_PICK", "S1_click_option", False, "did not stick")
            db.record_action_strategy_outcome(gh_url, "AUTOCOMPLETE_PICK", "S3_keyboard_enter", True)

            ranked_same = db.get_preferred_strategies_for_domain(
                gh_url,
                "AUTOCOMPLETE_PICK",
                ["S1_click_option", "S2_pointer_dispatch", "S3_keyboard_enter"],
            )
            assert ranked_same[0] == "S3_keyboard_enter", ranked_same
            assert ranked_same[-1] == "S1_click_option", ranked_same

            ranked_sibling = db.get_preferred_strategies_for_domain(
                "https://boards.greenhouse.io/acme/jobs/111",
                "AUTOCOMPLETE_PICK",
                ["S1_click_option", "S2_pointer_dispatch", "S3_keyboard_enter"],
            )
            assert ranked_sibling[0] == "S3_keyboard_enter", ranked_sibling
            assert ranked_sibling[-1] == "S1_click_option", ranked_sibling

            summary = db.format_action_telemetry_for_prompt(gh_url)
            assert "AUTOCOMPLETE_PICK" in summary and "S3_keyboard_enter" in summary, summary
    finally:
        if os.path.exists(tmp_db):
            os.remove(tmp_db)
    print("✓ test_action_telemetry_sqlite_ranking")


def test_greenhouse_react_select_chip_and_keyboard_strategy():
    """
    Проверяет реальный DOM-паттерн Greenhouse React-Select:
    - <input> в .select__input-container (матчит [class*="select"]),
      а выбранный chip .select__single-value лежит уровнем выше в .select__value-container;
    - обычный click по опции игнорируется, но ArrowDown + Enter (S3_keyboard_enter) фиксирует выбор.
    """
    html = """
    <html><body>
      <label for="country">Country*</label>
      <div class="select__control" id="ctrl">
        <div class="select__value-container">
          <div class="select__single-value" id="sv" style="display:none;"></div>
          <div class="select__input-container">
            <input id="country" role="combobox" aria-autocomplete="list" aria-expanded="false" placeholder="Select..." />
          </div>
        </div>
      </div>
      <div id="menu" role="listbox" style="display:none; position:absolute;">
        <div class="select__option" role="option" data-val="Vietnam +84">Vietnam +84</div>
        <div class="select__option" role="option" data-val="Germany +49">Germany +49</div>
      </div>
      <script>
        const inp = document.getElementById('country');
        const menu = document.getElementById('menu');
        const sv = document.getElementById('sv');
        const opts = Array.from(menu.querySelectorAll('.select__option'));
        let activeIdx = -1;
        function renderActive() {
          opts.forEach((o, i) => {
            o.setAttribute('aria-selected', i === activeIdx ? 'true' : 'false');
            o.classList.toggle('select__option--is-focused', i === activeIdx);
          });
        }
        inp.addEventListener('click', () => {
          menu.style.display = 'block';
          inp.setAttribute('aria-expanded', 'true');
        });
        inp.addEventListener('keydown', (e) => {
          if (e.key === 'ArrowDown') {
            activeIdx = Math.min(opts.length - 1, activeIdx + 1);
            renderActive();
          } else if (e.key === 'Enter' && activeIdx >= 0) {
            e.preventDefault();
            sv.textContent = opts[activeIdx].dataset.val;
            sv.style.display = 'block';
            inp.value = '';
            menu.style.display = 'none';
            inp.setAttribute('aria-expanded', 'false');
          }
        });
        // Click на опции намеренно НЕ коммитит значение (как в некоторых React-Select конфигах)
        opts.forEach(o => o.addEventListener('click', (e) => { e.stopPropagation(); }));
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1000, "height": 700})
            page.set_content(html)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            cb = next(e for e in elements if e.get("label", "").startswith("Country"))
            frame = frame_map[cb["id"]]
            loc = frame.locator(f'[data-agent-id="{cb["id"]}"]').first

            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_click_option", "S3_keyboard_enter"]):
                res = ats_action_skills.execute_dropdown_or_autocomplete(
                    page, frame, loc, cb["id"], cb, "Vietnam +84",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS,
                    url="https://job-boards.greenhouse.io/wrike/jobs/4758568005",
                    action_name="AUTOCOMPLETE_PICK",
                )
            assert res.status == "DONE", res
            assert res.strategy_id == "S3_keyboard_enter", res
            assert page.locator("#sv").inner_text().strip() == "Vietnam +84"
        finally:
            browser.close()
    print("✓ test_greenhouse_react_select_chip_and_keyboard_strategy")


def test_microbatch_limit_vision_checkpoint_and_form_disappearance_confirmation():
    """
    Проверяет сквозную цепочку:
    1) batch_fill с 6 полями ограничивается микро-пакетом (<= 5 действий);
    2) после чанка вызывается verify_microbatch_visually, а unconfirmed-поле помечает стратегию неудачной,
       чтобы на следующем шаге модуль попробовал другую стратегию (S2_click_type);
    3) когда после заполнения последнего поля форма скрывается и появляется экран 'Thank You' (как при /confirmation),
       агент автоматически подтверждает отклик вместо ABORT.
    """
    html = """
    <html><body>
      <form id="app-form">
        <label for="f1">First Name*</label><input id="f1" type="text" required />
        <label for="f2">Last Name*</label><input id="f2" type="text" required />
        <label for="f3">Email*</label><input id="f3" type="email" required />
        <label for="f4">Phone*</label><input id="f4" type="tel" required />
        <label for="f5">LinkedIn</label><input id="f5" type="url" />
        <label for="f6">GitHub</label><input id="f6" type="url" />
        <label for="f7">Portfolio</label><input id="f7" type="url" />
        <label for="f8">Country</label><input id="f8" type="text" />
        <label for="f9">City*</label><input id="f9" type="text" required />
      </form>
      <div id="thanks" style="display:none;">
        <h1>Thank You</h1>
        <p>We've received your application for Staff Software Engineer.</p>
      </div>
      <script>
        const f9 = document.getElementById('f9');
        f9.addEventListener('input', () => {
          if (f9.value.trim().length > 0 && document.getElementById('f5').value.includes('linkedin')) {
            document.getElementById('app-form').style.display = 'none';
            document.getElementById('thanks').style.display = 'block';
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
                page = browser.new_page(viewport={"width": 1200, "height": 800})
                page.set_content(html)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                by_id = {e.get("label"): e["id"] for e in elements}

                step_calls = []

                def fake_react_llm(client, model, messages, **kwargs):
                    step_calls.append("\n".join(m.get("content", "") for m in messages))
                    if len(step_calls) == 1:
                        return _make_llm_response({
                            "thought": "Fill 9 fields (micro-batch should cap at 8)",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": by_id["First Name*"], "value": "Aleksandr", "action": "fill"},
                                {"element_id": by_id["Last Name*"], "value": "Lindemann", "action": "fill"},
                                {"element_id": by_id["Email*"], "value": "a@b.c", "action": "fill"},
                                {"element_id": by_id["Phone*"], "value": "+84123456", "action": "fill"},
                                {"element_id": by_id["LinkedIn"], "value": "https://linkedin.com/in/test", "action": "fill"},
                                {"element_id": by_id["GitHub"], "value": "https://github.com/test", "action": "fill"},
                                {"element_id": by_id["Portfolio"], "value": "https://aleksandrs.store", "action": "fill"},
                                {"element_id": by_id["Country"], "value": "Vietnam", "action": "fill"},
                                {"element_id": by_id["City*"], "value": "Da Nang", "action": "fill"},
                            ],
                        })
                    elems_now, _, _, _ = universal_agent.extract_semantic_state(page)
                    f5_now = next(e for e in elems_now if (e.get("label") or "") == "LinkedIn")
                    f9_now = next(e for e in elems_now if (e.get("label") or "").startswith("City"))
                    return _make_llm_response({
                        "thought": "Retry LinkedIn with another strategy and fill remaining City* field",
                        "action": "batch_fill",
                        "fields": [
                            {"element_id": f5_now["id"], "value": "https://linkedin.com/in/updated", "action": "fill"},
                            {"element_id": f9_now["id"], "value": "Da Nang", "action": "fill"},
                        ],
                    })

                vision_calls = []

                def fake_vision_llm(client, **kwargs):
                    vision_calls.append(kwargs.get("task_name"))
                    if len(vision_calls) == 1:
                        return _make_llm_response({
                            "page_state": "form",
                            "items": [
                                {"element_id": by_id["First Name*"], "action": "TEXT_FILL", "field": "First Name*", "status": "confirmed", "note": "заполнено"},
                                {"element_id": by_id["LinkedIn"], "action": "TEXT_FILL", "field": "LinkedIn", "status": "unconfirmed", "note": "визуально пусто"},
                            ],
                        })
                    return _make_llm_response({
                        "page_state": "submitted_confirmation",
                        "items": [
                            {"element_id": by_id["City*"], "action": "TEXT_FILL", "field": "City*", "status": "confirmed", "note": "отправлено"},
                        ],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react_llm), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision_llm), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "We've received your application", "Thank You visible")) as mock_proof, \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff Software Engineer",
                        company="Wrike",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "We've received your application" in reason, reason
                assert len(vision_calls) >= 1 and vision_calls[0] == "microbatch_vision_check", vision_calls
                assert "Planned 9, executed micro-batch 8." in step_calls[1], step_calls[1]
                assert "[VISION CHECK]" in step_calls[1], step_calls[1]
                assert mock_proof.call_count == 1, mock_proof.call_count
                assert page.locator("#f5").input_value() == "https://linkedin.com/in/updated"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_microbatch_limit_vision_checkpoint_and_form_disappearance_confirmation")


def test_safe_blur_phone_formatting_and_greenhouse_phone_prefix_extraction():
    """
    Проверяет:
    1) execute_text_fill безопасно снимает фокус (blur), сбрасывая onBlur-подсветку ошибки,
       и распознаёт автоформатированный номер телефона ('833 018 523' == '833018523');
    2) EXTRACT_DOM_JS читает .select__single-value через .select__input-container, игнорирует 'Toggle flyout'
       внутри того же select__control и помечает Country* рядом с Phone* как isPhonePrefix=True;
    3) dropdown_handler._is_verified НЕ подтверждает '+212', если выбирали 'Vietnam +84'.
    """
    html = """
    <html><body>
      <div class="phone-input__wrapper">
        <label for="country">Country*</label>
        <div class="select__control">
          <div class="select__value-container">
            <div class="select__single-value">Vietnam +84</div>
            <div class="select__input-container">
              <input id="country" role="combobox" aria-autocomplete="list" value="" />
            </div>
          </div>
          <button type="button" aria-label="Toggle flyout">v</button>
        </div>
        <label for="phone">Phone*</label>
        <input id="phone" type="tel" required aria-invalid="true" />
      </div>
      <div id="menu-mismatch" style="margin-top: 20px;">
        <label for="bad-dd">Region*</label>
        <div class="select__control">
          <div class="select__value-container">
            <div class="select__single-value" id="bad-sv" style="display:none;"></div>
            <div class="select__input-container">
              <input id="bad-dd" role="combobox" value="" placeholder="Select..." />
            </div>
          </div>
        </div>
        <div id="bad-menu" role="listbox" style="display:none; position:absolute;">
          <div role="option" id="opt-wrong">+212</div>
          <div role="option" id="opt-right">Vietnam +84</div>
        </div>
      </div>
      <script>
        const phone = document.getElementById('phone');
        phone.addEventListener('input', () => {
          const d = phone.value.replace(/\\D/g, '');
          if (d === '833018523') phone.value = '833 018 523';
        });
        phone.addEventListener('blur', () => {
          if (phone.value.replace(/\\D/g, '').length >= 7) {
            phone.setAttribute('aria-invalid', 'false');
            phone.dataset.blurred = '1';
          }
        });
        const badDd = document.getElementById('bad-dd');
        const badMenu = document.getElementById('bad-menu');
        const badSv = document.getElementById('bad-sv');
        badDd.addEventListener('click', () => { badMenu.style.display = 'block'; });
        document.getElementById('opt-right').addEventListener('click', () => {
          // Подмена выбора на +212 вместо Vietnam +84 (как было в логе при баге)
          badSv.textContent = '+212';
          badSv.style.display = 'block';
          badMenu.style.display = 'none';
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1000, "height": 800})
            page.set_content(html)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)

            assert not any("toggle flyout" in (e.get("label") or "").lower() for e in elements), elements

            c_el = next(e for e in elements if (e.get("label") or "").startswith("Country"))
            assert c_el.get("value") == "Vietnam +84", c_el
            assert c_el.get("isPhonePrefix") is True, c_el

            formatted_dom = universal_agent.format_elements_for_llm(elements)
            assert "[PHONE_COUNTRY_PREFIX" in formatted_dom, formatted_dom
            assert "[FILLED: 'Vietnam +84']" in formatted_dom, formatted_dom

            p_el = next(e for e in elements if (e.get("label") or "").startswith("Phone"))
            p_frame = frame_map[p_el["id"]]
            p_loc = p_frame.locator(f'[data-agent-id="{p_el["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                res_p = ats_action_skills.execute_text_fill(
                    page, p_frame, p_loc, p_el["id"], p_el, "833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS,
                    url="https://job-boards.greenhouse.io/wrike/jobs/4758568005",
                )
            assert res_p.status == "DONE", res_p
            assert page.locator("#phone").get_attribute("aria-invalid") == "false"
            assert page.locator("#phone").get_attribute("data-blurred") == "1"

            b_el = next(e for e in elements if (e.get("label") or "").startswith("Region"))
            b_frame = frame_map[b_el["id"]]
            b_loc = b_frame.locator(f'[data-agent-id="{b_el["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_click_option"]):
                res_b = ats_action_skills.execute_dropdown_or_autocomplete(
                    page, b_frame, b_loc, b_el["id"], b_el, "Vietnam +84",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS,
                    url="https://job-boards.greenhouse.io/wrike/jobs/4758568005",
                    keep_open_on_in_progress=False,
                )
            assert res_b.status != "DONE", f"Should reject '+212' when 'Vietnam +84' requested: {res_b}"
        finally:
            browser.close()
    print("✓ test_safe_blur_phone_formatting_and_greenhouse_phone_prefix_extraction")


def test_vision_confirmed_lock_prevents_phone_country_loop():
    """
    Проверяет:
    1) После подтверждения поля Country (isPhonePrefix=True) в Vision Checkpoint на шаге 1,
       на шаге 2 элемент помечается [VISION_CONFIRMED] и повторный batch_fill его пропускает (не дёргая лишний раз);
    2) Поле со статусом Vision 'not_visible_in_frame' НЕ считается проваленным.
    """
    html = """
    <html><body>
      <form id="f">
        <div class="phone-wrap">
          <label for="c-inp">Country*</label>
          <div class="select__control">
            <div class="select__value-container">
              <div class="select__single-value" id="c-sv" style="display:none;"></div>
              <div class="select__input-container">
                <input id="c-inp" role="combobox" value="" placeholder="Select..." required />
              </div>
            </div>
          </div>
          <label for="tel-inp">Phone*</label>
          <input id="tel-inp" type="tel" required />
        </div>
        <div style="margin-top: 1200px;">
          <input type="checkbox" id="consent" required />
          <label for="consent">Consent</label>
          <button type="submit" id="sub">Submit</button>
        </div>
      </form>
      <div id="done" style="display:none;">Thank you!</div>
      <script>
        const cInp = document.getElementById('c-inp');
        const cSv = document.getElementById('c-sv');
        const menu = document.createElement('div');
        menu.setAttribute('role', 'listbox');
        menu.style.display = 'none';
        menu.style.position = 'absolute';
        menu.innerHTML = '<div role="option" id="opt-vn">Vietnam +84</div>';
        document.body.appendChild(menu);
        cInp.addEventListener('click', () => { menu.style.display = 'block'; });
        document.getElementById('opt-vn').addEventListener('click', () => {
          cSv.textContent = 'Vietnam +84';
          cSv.style.display = 'block';
          menu.style.display = 'none';
        });
        document.getElementById('f').addEventListener('submit', (e) => {
          e.preventDefault();
          document.getElementById('f').style.display = 'none';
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
                page = browser.new_page(viewport={"width": 1000, "height": 700})
                page.set_content(html)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                c_el = next(e for e in elements if (e.get("label") or "").startswith("Country"))
                p_el = next(e for e in elements if (e.get("label") or "").startswith("Phone"))
                cb_el = next(e for e in elements if (e.get("label") or "") == "Consent")
                sub_el = next(e for e in elements if (e.get("text") or "") == "Submit")

                prompts = []
                def fake_react(client, model, messages, **kwargs):
                    prompts.append("\n".join(m.get("content", "") for m in messages))
                    n = len(prompts)
                    if n == 1:
                        return _make_llm_response({
                            "thought": "Fill country, phone, consent",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": c_el["id"], "value": "Vietnam +84", "action": "select"},
                                {"element_id": p_el["id"], "value": "833018523", "action": "fill"},
                                {"element_id": cb_el["id"], "value": "true", "action": "check"},
                            ],
                        })
                    if n == 2:
                        elems2, _, _, _ = universal_agent.extract_semantic_state(page)
                        c2 = next(e for e in elems2 if (e.get("label") or "").startswith("Country"))
                        return _make_llm_response({
                            "thought": "Redundant touch of Country",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": c2["id"], "value": "Vietnam +84", "action": "select"},
                            ],
                        })
                    elems3, _, _, _ = universal_agent.extract_semantic_state(page)
                    s3 = next(e for e in elems3 if (e.get("text") or "") == "Submit")
                    return _make_llm_response({
                        "thought": "Submit",
                        "action": "click",
                        "element_id": s3["id"],
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_vision(client, **kwargs):
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [
                            {"element_id": c_el["id"], "action": "AUTOCOMPLETE_PICK", "field": "Country*", "status": "confirmed", "note": "Выбран Вьетнам +84"},
                            {"element_id": p_el["id"], "action": "TEXT_FILL", "field": "Phone*", "status": "confirmed", "note": "Заполнено"},
                            {"element_id": cb_el["id"], "action": "TOGGLE_CHECK", "field": "Consent", "status": "not_visible_in_frame", "note": "Вне экрана"},
                        ],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Thank you!", "Submitted")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff",
                        company="Wrike",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "[VISION_CONFIRMED:" in prompts[1], prompts[1]
                assert "already confirmed by Vision" in prompts[2], prompts[2]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_vision_confirmed_lock_prevents_phone_country_loop")


def test_checkbox_group_clears_html5_valuemissing_when_one_checked():
    html = """
    <html><body>
      <form>
        <input type="checkbox" id="s1" name="skills[]" required checked />
        <label for="s1">Java</label>
        <input type="checkbox" id="s2" name="skills[]" required />
        <label for="s2">Airflow</label>
      </form>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            airflow = next(e for e in elems if (e.get("label") or "") == "Airflow")
            assert airflow["groupKey"] == "skills[]", airflow
            assert airflow["groupHasSelection"] is True, airflow
            assert airflow["error"] == "", f"Unexpected error on unchecked sibling: {airflow}"
        finally:
            b.close()
    print("✓ test_checkbox_group_clears_html5_valuemissing_when_one_checked")


def test_page_scroll_targets_largest_inner_container_scroller():
    """S0_target_container_scroll (scope=auto без eid) скроллит крупнейший overflow-y контейнер, а не страницу."""
    from ats.ats_action_skills import execute_page_scroll

    html = """
    <html><body style="margin:0; overflow:hidden; height:100vh;">
      <div id="scroll-pane" style="height:300px; overflow-y:auto; border:1px solid #333;">
        <div style="height:1800px; padding-top:1200px;">
          <input id="bottom-field" type="text" />
        </div>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page(viewport={"width": 800, "height": 600})
            page.set_content(html)
            before_top = page.evaluate("document.getElementById('scroll-pane').scrollTop")
            assert before_top == 0, before_top

            res = execute_page_scroll(page, direction="down", cur_y=0)
            after_top = page.evaluate("document.getElementById('scroll-pane').scrollTop")
            assert res.status == "DONE", f"Expected DONE scroll, got {res}"
            assert res.strategy_id == "S0_target_container_scroll", res
            assert "container" in res.detail, res
            assert after_top > 100, f"Expected inner container to scroll, got {after_top}"
            assert page.evaluate("window.scrollY") == 0
        finally:
            b.close()
    print("✓ test_page_scroll_targets_largest_inner_container_scroller")


def _build_open_dropdown_page(html_body: str, viewport=(800, 600)):
    """Обёртка: короткая тестовая страница + playwright browser/page."""
    html = f"<html><body style='margin:0;padding:0;'>{html_body}</body></html>"
    p = sync_playwright().start()
    b = p.chromium.launch(headless=True)
    page = b.new_page(viewport={"width": viewport[0], "height": viewport[1]})
    page.set_content(html)
    return p, b, page


def test_scroll_targets_open_dropdown_container_and_keeps_page_fixed():
    """Открытый скроллящийся [role=listbox] + длинная страница:
    scroll down (scope=auto) двигает именно список опций, window.scrollY остаётся 0."""
    from ats.ats_action_skills import execute_page_scroll

    options_html = "".join(
        f'<div role="option" style="height:40px;line-height:40px;">Country {i}</div>' for i in range(40)
    )
    body = f"""
      <label for="cb">Preferred work countries*</label>
      <input id="cb" role="combobox" aria-expanded="true" />
      <div id="dd" role="listbox" style="height:200px;overflow-y:auto;border:1px solid #333;width:300px;">
        {options_html}
      </div>
      <div style="height:3000px;">Длинная страница, которую нельзя скроллить при открытом дропдауне</div>
    """
    p, b, page = _build_open_dropdown_page(body)
    try:
        dd_top_before = page.evaluate("document.getElementById('dd').scrollTop")
        assert dd_top_before == 0, dd_top_before

        res = execute_page_scroll(page, direction="down", cur_y=0)
        dd_top_after = page.evaluate("document.getElementById('dd').scrollTop")
        assert res.status == "DONE", f"Expected DONE scroll, got {res}"
        assert res.strategy_id == "S0_target_container_scroll", res
        assert "dropdown" in res.detail, f"Expected dropdown scope in detail, got: {res.detail}"
        assert dd_top_after > 100, f"Expected dropdown list to scroll, got {dd_top_after}"
        assert page.evaluate("window.scrollY") == 0, "Page must NOT scroll while dropdown is open"
    finally:
        b.close()
        p.stop()
    print("✓ test_scroll_targets_open_dropdown_container_and_keeps_page_fixed")


def test_scroll_scope_page_ignores_open_dropdown():
    """scope='page' явно скроллит страницу даже при открытом скроллящемся дропдауне."""
    from ats.ats_action_skills import execute_page_scroll

    options_html = "".join(
        f'<div role="option" style="height:40px;line-height:40px;">Country {i}</div>' for i in range(40)
    )
    body = f"""
      <input id="cb" role="combobox" aria-expanded="true" />
      <div id="dd" role="listbox" style="height:200px;overflow-y:auto;border:1px solid #333;width:300px;">
        {options_html}
      </div>
      <div style="height:3000px;">Page content to scroll</div>
    """
    p, b, page = _build_open_dropdown_page(body)
    try:
        res = execute_page_scroll(page, direction="down", cur_y=0, scroll_scope="page")
        assert res.status == "DONE", f"Expected DONE page scroll, got {res}"
        assert res.strategy_id == "S2_window_scroll", res
        assert page.evaluate("window.scrollY") > 100, f"Page should scroll, got {page.evaluate('window.scrollY')}"
        assert page.evaluate("document.getElementById('dd').scrollTop") == 0, "Dropdown must not scroll in page scope"
    finally:
        b.close()
        p.stop()
    print("✓ test_scroll_scope_page_ignores_open_dropdown")


def test_dropdown_profile_detects_scrollable_long_list_and_searchable_combobox():
    """select_dropdown_option фиксирует тип дропдауна по реальному DOM в meta_out:
    scrollable_long_list (опции не влазят в контейнер) и searchable_combobox (короткий список + поиск)."""
    from ats.dropdown_handler import select_dropdown_option

    long_opts = "".join(
        f'<div role="option" data-agent-id="{200 + i}" style="height:40px;line-height:40px;">{c}</div>'
        for i, c in enumerate(["Albania", "Argentina", "Serbia"] + [f"C{i}" for i in range(27)] + ["Zambia"])
    )
    html_long = f"""
      <label for="cb">Preferred work countries*</label>
      <input id="cb" role="combobox" aria-expanded="true" data-agent-id="101" />
      <div id="dd" role="listbox" style="height:200px;overflow-y:auto;border:1px solid #333;width:300px;">
        {long_opts}
      </div>
    """
    html_search = """
      <label for="cb2">Primary skill*</label>
      <input id="cb2" role="combobox" aria-expanded="true" data-agent-id="102" />
      <div id="dd2" role="listbox" style="border:1px solid #333;width:300px;">
        <input id="dd-search" type="text" placeholder="Search..." style="width:100%;" />
        <div role="option" data-agent-id="300" style="height:40px;line-height:40px;">Java</div>
        <div role="option" data-agent-id="301" style="height:40px;line-height:40px;">Kotlin</div>
        <div role="option" data-agent-id="302" style="height:40px;line-height:40px;">Python</div>
      </div>
    """

    p, b, page = _build_open_dropdown_page(html_long)
    try:
        target_el = {"id": 101, "label": "Preferred work countries*", "type": "combobox"}
        loc = page.locator('[data-agent-id="101"]').first
        meta_out = {}
        ok, msg = select_dropdown_option(
            page, page, loc, 101, target_el, "Serbia",
            find_el_js=universal_agent._FIND_AGENT_EL_JS,
            meta_out=meta_out,
        )
        assert meta_out.get("dropdown_type") == "scrollable_long_list", meta_out
        assert meta_out.get("dropdown_scrollable") is True, meta_out
        assert meta_out.get("dropdown_options_total", 0) > 20, meta_out
    finally:
        b.close()
        p.stop()

    p, b, page = _build_open_dropdown_page(html_search)
    try:
        target_el = {"id": 102, "label": "Primary skill*", "type": "combobox"}
        loc = page.locator('[data-agent-id="102"]').first
        meta_out = {}
        ok, msg = select_dropdown_option(
            page, page, loc, 102, target_el, "Kotlin",
            find_el_js=universal_agent._FIND_AGENT_EL_JS,
            meta_out=meta_out,
        )
        assert meta_out.get("dropdown_type") == "searchable_combobox", meta_out
        assert meta_out.get("dropdown_scrollable") is False, meta_out
    finally:
        b.close()
        p.stop()
    print("✓ test_dropdown_profile_detects_scrollable_long_list_and_searchable_combobox")


def test_modal_dropdown_dismiss_never_presses_bare_escape():
    """Регрессия бага EPAM ApplyWizardModal (модал закрывался на этапе выбора):
    после выбора опции в дропдауне ВНУТРИ модала bare Escape жаться не должен
    (он закрывает ВЕСЬ модал — форма теряется). Вместо него синтетические
    pointer/mouse/click диспатчатся строго внутри панели модала (хендлер
    «закрытия по клику на фон» срабатывает только на самом бэкдропе).
    Вне модала прежнее поведение сохранено: keyboard.press("Escape")."""
    from ats.dropdown_handler import select_dropdown_option

    def _make_html(wrapper_open: str, wrapper_close: str) -> str:
        return f"""
        <html><body style="margin:0;padding:0;">
          {wrapper_open}
            <div id="panel" style="position:absolute;top:20px;left:20px;width:500px;height:500px;background:#fff;padding:10px;">
              <h3>Application</h3>
              <div class="select__container">
                <label for="cb">Preferred work countries*</label>
                <div class="select__control">
                  <div class="select__value-container">
                    <div class="select__single-value" id="chip" style="display:none;"></div>
                    <input id="cb" role="combobox" class="select__input" type="text" value="" data-agent-id="101" />
                  </div>
                </div>
                <div class="select__menu" id="menu" role="listbox" style="display:none;height:160px;width:300px;border:1px solid #333;">
                  <div role="option" style="height:40px;line-height:40px;">Albania</div>
                  <div role="option" style="height:40px;line-height:40px;">Armenia</div>
                  <div role="option" style="height:40px;line-height:40px;">Serbia</div>
                </div>
              </div>
            </div>
          {wrapper_close}
          <script>
            window.__escPressed = false;
            window.__modalClosed = false;
            window.__listClosedByClick = false;
            document.addEventListener('keydown', (e) => {{ if (e.key === 'Escape') window.__escPressed = true; }});
            document.addEventListener('mousedown', (e) => {{
              const menu = document.getElementById('menu');
              if (menu && menu.style.display !== 'none' && !menu.contains(e.target)) {{
                menu.style.display = 'none';
                window.__listClosedByClick = true;
              }}
            }});
            const overlay = document.getElementById('overlay');
            if (overlay) {{
              overlay.addEventListener('click', (e) => {{
                if (e.target === overlay) {{ window.__modalClosed = true; overlay.style.display = 'none'; }}
              }});
            }}
            document.getElementById('cb').addEventListener('click', () => {{
              document.getElementById('menu').style.display = 'block';
            }});
            document.querySelectorAll('#menu [role="option"]').forEach(opt => {{
              opt.addEventListener('click', () => {{
                const chip = document.getElementById('chip');
                chip.textContent = opt.textContent;
                chip.style.display = 'block';
                // gotcha EPAM: список остаётся открытым после выбора опции
              }});
            }});
          </script>
        </body></html>
        """

    modal_html = _make_html(
        '<div id="overlay" role="dialog" aria-modal="true" style="position:fixed;inset:0;background:rgba(0,0,0,.45);">',
        '</div>',
    )
    plain_html = _make_html('', '')

    def _run(page, val):
        target_el = {"id": 101, "label": "Preferred work countries*", "type": "combobox"}
        loc = page.locator('[data-agent-id="101"]').first
        meta_out = {}
        ok, msg = select_dropdown_option(
            page, page, loc, 101, target_el, val,
            find_el_js=universal_agent._FIND_AGENT_EL_JS,
            meta_out=meta_out,
        )
        state = page.evaluate(
            "({esc: window.__escPressed, modalClosed: window.__modalClosed, "
            "listClosed: window.__listClosedByClick, "
            "overlayVisible: !!document.getElementById('overlay') && "
            "getComputedStyle(document.getElementById('overlay')).display !== 'none', "
            "menuVisible: getComputedStyle(document.getElementById('menu')).display !== 'none', "
            "chip: document.getElementById('chip').textContent})"
        )
        return ok, msg, meta_out, state

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # Сценарий 1: дропдаун внутри модала — bare Escape НЕ жмётся, модал выживает,
            # список закрывается синтетическим кликом внутри панели
            page = browser.new_page(viewport={"width": 800, "height": 600})
            page.set_content(modal_html)
            ok, msg, meta_out, state = _run(page, "Armenia")
            assert ok, msg
            assert "Armenia" in msg, msg
            assert meta_out.get("dismiss_path") == "modal-click", meta_out
            assert not state["esc"], "bare Escape нажат внутри модала — весь модал закрылся бы"
            assert not state["modalClosed"] and state["overlayVisible"], "модал закрылся кликом по бэкдропу"
            assert state["listClosed"] and not state["menuVisible"], "список не закрыт синтетическим кликом внутри модала"
            assert state["chip"] == "Armenia", state
            page.close()

            # Сценарий 2: дропдаун вне модала — прежнее поведение сохранено (Escape)
            page = browser.new_page(viewport={"width": 800, "height": 600})
            page.set_content(plain_html)
            ok, msg, meta_out, state = _run(page, "Serbia")
            assert ok, msg
            assert "Serbia" in msg, msg
            assert meta_out.get("dismiss_path") == "escape", meta_out
            assert state["esc"], "вне модала bare Escape должен нажиматься как прежде"
            assert state["chip"] == "Serbia", state
            page.close()
        finally:
            browser.close()
    print("✓ test_modal_dropdown_dismiss_never_presses_bare_escape")


def test_react_select_clear_selections_button_is_filtered():
    html = """
    <html><body>
      <div class="select__control">
        <div class="select__value-container">
          <div class="select__single-value">Vietnam +84</div>
          <input id="country" role="combobox" class="select__input" type="text" value="" />
        </div>
        <div class="select__indicators">
          <button type="button" aria-label="Clear selections">x</button>
          <button type="button" aria-label="Toggle flyout">v</button>
        </div>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            labels = [((e.get("label") or "") + " " + (e.get("text") or "")).strip() for e in elems]
            assert len(elems) == 1 and elems[0].get("isCombobox") is True and elems[0].get("value") == "Vietnam +84", elems
            assert not any("Clear selections" in lbl or "Toggle flyout" in lbl for lbl in labels), labels
        finally:
            b.close()
    print("✓ test_react_select_clear_selections_button_is_filtered")


def test_vision_unconfirmed_forces_alternative_strategy_and_rechecks_vision():
    from ats.ats_action_skills import execute_toggle_check

    html = """
    <html><body>
      <form id="app">
        <input id="py" type="checkbox" checked />
        <label for="py">Python</label>
        <button type="submit">Submit</button>
      </form>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            py_el = next(e for e in elems if (e.get("label") or "") == "Python")
            eid = py_el["id"]
            loc = page.locator(f'[data-agent-id="{eid}"]').first
            find_el_js = universal_agent._FIND_AGENT_EL_JS

            res_skip = execute_toggle_check(
                page,
                page,
                loc,
                eid,
                py_el,
                want_checked=True,
                find_el_js=find_el_js,
                force_retry=False,
            )
            assert res_skip.status == "SKIPPED" and res_skip.strategy_id == "S0_already_checked", res_skip

            res_retry = execute_toggle_check(
                page,
                page,
                loc,
                eid,
                py_el,
                want_checked=True,
                find_el_js=find_el_js,
                force_retry=True,
            )
            assert res_retry.status == "DONE", f"Expected active retry when force_retry=True, got {res_retry}"
            assert res_retry.strategy_id != "S0_already_checked", res_retry
            assert page.locator("#py").is_checked() is True
        finally:
            b.close()
    print("✓ test_vision_unconfirmed_forces_alternative_strategy_and_rechecks_vision")


def test_single_unconfirmed_toggle_retriggers_vision_in_react_loop():
    html = """
    <html><body>
      <form id="app">
        <input id="py" type="checkbox" />
        <label for="py">Python</label>
        <button type="button" onclick="document.body.innerHTML='<h1>Thank you!</h1>'">Submit</button>
      </form>
    </body></html>
    """
    fd, pdf_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    with open(pdf_path, "wb") as f:
        f.write(b"%PDF-1.4\n%%EOF")

    react_calls = []
    vision_calls = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 800})
                page.set_content(html)

                def fake_react(client, **kwargs):
                    react_calls.append(kwargs)
                    step = len(react_calls)
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step in (1, 2):
                        py_el = next(e for e in elems if e.get("label") == "Python")
                        return _make_llm_response({
                            "thought": f"Check Python step {step}",
                            "action": "check",
                            "element_id": py_el["id"],
                        })
                    sub_el = next(e for e in elems if (e.get("text") or "") == "Submit")
                    return _make_llm_response({
                        "thought": "Submit",
                        "action": "click",
                        "element_id": sub_el["id"],
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_vision(client, **kwargs):
                    vision_calls.append(kwargs)
                    step = len(vision_calls)
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    py_el = next((e for e in elems if e.get("label") == "Python"), {"id": 0})
                    status = "unconfirmed" if step == 1 else "confirmed"
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [
                            {"element_id": py_el["id"], "action": "TOGGLE_CHECK", "field": "Python", "status": status, "note": "check visual state"},
                        ],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Thank you!", "Submitted")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff",
                        company="Wrike",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert len(vision_calls) == 2, f"Expected 2 Vision checks (step 1 unconfirmed + step 2 forced retry), got {len(vision_calls)}"
                assert "НЕ ПОДТВЕРЖДЕНО" in str(react_calls[1]), "Expected 'НЕ ПОДТВЕРЖДЕНО' in step 2 prompt"
                assert "[VISION_CONFIRMED:" in str(react_calls[2]), "Expected [VISION_CONFIRMED] lock in step 3 prompt"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_single_unconfirmed_toggle_retriggers_vision_in_react_loop")


def test_zoomed_vision_comparison_before_after_and_unchecked_baseline():
    import base64
    import io
    from PIL import Image
    from ats import form_auditor

    html = """
    <html><body style="font-family:sans-serif; padding:40px;">
      <form id="f">
        <div><input type="checkbox" id="c1" name="tech[]" required /><label for="c1">Java</label></div>
        <div><input type="checkbox" id="c2" name="tech[]" required /><label for="c2">Kafka</label></div>
        <div><input type="checkbox" id="c3" name="tech[]" required /><label for="c3">Airflow</label></div>
      </form>
    </body></html>
    """
    captured_payloads = []

    def fake_vision_capture(client, **kwargs):
        captured_payloads.append(kwargs["messages"])
        return _make_llm_response({
            "page_state": "form",
            "items": [
                {"element_id": 1, "action": "TOGGLE_CHECK", "field": "Java", "status": "confirmed", "note": "отмечено"},
            ],
        })

    dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page(viewport={"width": 1280, "height": 800})
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            java_el = next(e for e in elems if e.get("label") == "Java")
            assert java_el["required"] is True and java_el["groupRequired"] is True, java_el
            assert java_el["error"] == "", f"Unexpected valueMissing error on untouched required checkbox: {java_el}"

            sy, clip = form_auditor.compute_focus_clip_for_eids(page, [java_el["id"]])
            assert clip is not None and clip["width"] >= 240 and clip["height"] >= 140, clip
            before_bytes = page.screenshot(type="png", clip=clip)
            unchecked_ref = form_auditor.capture_unchecked_checkbox_sample(page, exclude_eids=(java_el["id"],))
            assert unchecked_ref is not None and len(unchecked_ref) > 100

            page.locator("#c1").check(force=True)
            exec_items = [{
                "element_id": java_el["id"], "action_name": "TOGGLE_CHECK",
                "field_label": "Java", "intended_value": "True", "dom_status": "DONE", "y": java_el["y"],
            }]

            with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision_capture):
                rep1 = form_auditor.verify_microbatch_visually(
                    page, exec_items, dummy_client, vision_model="test-vlm",
                    before_crop_bytes=before_bytes, focus_clip=clip, focus_scroll_top=sy,
                    unchecked_ref_bytes=unchecked_ref,
                )
                assert rep1 and len(captured_payloads) == 1
                parts1 = captured_payloads[0][1]["content"]
                assert len(parts1) == 3, f"Expected text + full VP + zoomed strip, got {len(parts1)}"
                assert parts1[2]["image_url"]["url"].startswith("data:image/png;base64,")
                png1_bytes = base64.b64decode(parts1[2]["image_url"]["url"].split(",", 1)[1])
                img1 = Image.open(io.BytesIO(png1_bytes))
                assert img1.width > clip["width"] * 2, f"Expected side-by-side zoomed strip, got {img1.size}"

                same_before = page.screenshot(type="png", clip=clip)
                rep2 = form_auditor.verify_microbatch_visually(
                    page, exec_items, dummy_client, vision_model="test-vlm",
                    before_crop_bytes=same_before, focus_clip=clip, focus_scroll_top=sy,
                    unchecked_ref_bytes=unchecked_ref,
                )
                assert rep2 and len(captured_payloads) == 2
                parts2 = captured_payloads[1][1]["content"]
                assert len(parts2) == 3
                png2_bytes = base64.b64decode(parts2[2]["image_url"]["url"].split(",", 1)[1])
                img2 = Image.open(io.BytesIO(png2_bytes))
                assert img2.width > clip["width"] * 1.5, f"Expected UNCHECKED REF + AFTER strip, got {img2.size}"
        finally:
            b.close()
    print("✓ test_zoomed_vision_comparison_before_after_and_unchecked_baseline")


def test_noop_wrapper_strategy_skipped_on_force_retry_checkbox():
    from ats.ats_action_skills import execute_toggle_check

    html = """
    <html><body>
      <div class="checkbox__wrapper">
        <span class="check-icon" style="display:inline-block;width:16px;height:16px;"></span>
        <input id="py" type="checkbox" checked />
        <label for="py">Python</label>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            py_el = next(e for e in elems if (e.get("label") or "") == "Python")
            eid = py_el["id"]
            loc = page.locator(f'[data-agent-id="{eid}"]').first
            sig = universal_agent.build_element_signature(py_el)
            failed = {(sig, "TOGGLE_CHECK"): {"S1_peer_radix", "S2_playwright_check", "S3_js_click", "S4_label_corner", "S5_focus_space", "S6_bbox_click"}}
            res = execute_toggle_check(
                page, page, loc, eid, py_el, want_checked=True,
                find_el_js=universal_agent._FIND_AGENT_EL_JS,
                force_retry=True,
                session_failed_strategies=failed,
            )
            assert res.strategy_id != "S7_wrapper_visual_click", f"No-op S7 must not report DONE: {res}"
            assert res.status == "DONE" and page.locator("#py").is_checked() is True
        finally:
            b.close()
    print("✓ test_noop_wrapper_strategy_skipped_on_force_retry_checkbox")


def test_react_select_keeps_visibility_and_stable_ids_after_selection():
    html = """
    <html><body>
      <form>
        <div class="select__container">
          <label for="loc-cb">What is your current location ?</label>
          <div class="select__control">
            <div class="select__value-container">
              <div class="select__single-value" id="chip" style="display:none;">Rest of the World</div>
              <input id="loc-cb" role="combobox" class="select__input" type="text" value="" />
            </div>
            <div class="select__indicators" id="inds">
              <button type="button" aria-label="Toggle flyout">v</button>
            </div>
          </div>
        </div>
        <button id="sub-btn" type="submit">Submit</button>
      </form>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems1, _, _, _ = universal_agent.extract_semantic_state(page)
            loc1 = next(e for e in elems1 if "location" in (e.get("label") or "").lower())
            sub1 = next(e for e in elems1 if (e.get("text") or "") == "Submit")

            page.evaluate("""() => {
                document.getElementById('chip').style.display = 'block';
                document.getElementById('loc-cb').style.opacity = '0';
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.setAttribute('aria-label', 'Clear selections');
                btn.textContent = 'x';
                document.getElementById('inds').prepend(btn);
            }""")
            elems2, _, _, _ = universal_agent.extract_semantic_state(page)
            loc2 = next((e for e in elems2 if "location" in (e.get("label") or "").lower()), None)
            sub2 = next(e for e in elems2 if (e.get("text") or "") == "Submit")
            assert loc2 is not None, f"Selected combobox with opacity:0 dropped from DOM: {elems2}"
            assert loc2["value"] == "Rest of the World", loc2
            assert loc2["id"] == loc1["id"], f"Expected stable combobox ID {loc1['id']}, got {loc2['id']}"
            assert sub2["id"] == sub1["id"], f"Expected stable submit ID {sub1['id']}, got {sub2['id']}"
        finally:
            b.close()
    print("✓ test_react_select_keeps_visibility_and_stable_ids_after_selection")


def test_checkbox_group_microbatch_10_and_vision_completion_tracking():
    skills = ["Java", "Kafka", "PostgreSQL", "Redis", "Kubernetes", "Docker", "Spring", "Python", "SQL", "PHP", "Ruby"]
    cbs_html = "\n".join(
        f'<div><input type="checkbox" id="s{i}" name="skills[]" required /><label for="s{i}">{s}</label></div>'
        for i, s in enumerate(skills)
    )
    html = f"""
    <html><body>
      <form id="app">
        <fieldset>
          <legend>Which technologies are you proficient in? *</legend>
          {cbs_html}
        </fieldset>
        <button type="button" onclick="document.body.innerHTML='<h1>Thank you!</h1>'">Submit</button>
      </form>
    </body></html>
    """
    fd, pdf_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    with open(pdf_path, "wb") as f:
        f.write(b"%PDF-1.4\n%%EOF")

    react_prompts = []
    vision_prompts = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 900})
                page.set_content(html)

                def fake_react(*args, **kwargs):
                    msgs = kwargs.get("messages") or (args[2] if len(args) > 2 else [])
                    react_prompts.append("\n".join(str(m.get("content") or "") for m in msgs) if isinstance(msgs, list) else str(args) + str(kwargs))
                    step = len(react_prompts)
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step == 1:
                        batch7 = [
                            {"element_id": next(e["id"] for e in elems if e.get("label") == sk), "action": "check", "value": "true"}
                            for sk in skills[:7]
                        ]
                        return _make_llm_response({"thought": "Check first 7 skills", "action": "batch_fill", "fields": batch7})
                    if step == 2:
                        batch2 = [
                            {"element_id": next(e["id"] for e in elems if e.get("label") == sk), "action": "check", "value": "true"}
                            for sk in ("Python", "SQL")
                        ]
                        return _make_llm_response({"thought": "Check remaining Python & SQL", "action": "batch_fill", "fields": batch2})
                    sub = next(e for e in elems if (e.get("text") or "") == "Submit")
                    for sk in skills[:9]:
                        idx_s = skills.index(sk)
                        assert page.locator(f"#s{idx_s}").is_checked() is True, f"{sk} should be checked before Submit"
                    return _make_llm_response({
                        "thought": "Checkbox group is COMPLETE, submit",
                        "action": "click",
                        "element_id": sub["id"],
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_vision(*args, **kwargs):
                    msgs = kwargs.get("messages") or (args[2] if len(args) > 2 else [])
                    vision_prompts.append("\n".join(str(m.get("content") or "") for m in msgs) if isinstance(msgs, list) else str(args) + str(kwargs))
                    step = len(vision_prompts)
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    if step == 1:
                        return _make_llm_response({
                            "page_state": "form",
                            "items": [
                                {"element_id": next(e["id"] for e in elems if e.get("label") == sk), "action": "TOGGLE_CHECK", "field": sk, "status": "confirmed", "note": "отмечено"}
                                for sk in skills[:7]
                            ],
                            "checkbox_groups": [{
                                "group_key": "skills[]",
                                "question": "Which technologies are you proficient in? *",
                                "status": "in_progress",
                                "missing_matching_options": ["Python", "SQL"],
                                "note": "Остались Python и SQL",
                            }],
                        })
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [
                            {"element_id": next(e["id"] for e in elems if e.get("label") == sk), "action": "TOGGLE_CHECK", "field": sk, "status": "confirmed", "note": "отмечено"}
                            for sk in ("Python", "SQL")
                        ],
                        "checkbox_groups": [{
                            "group_key": "skills[]",
                            "question": "Which technologies are you proficient in? *",
                            "status": "complete",
                            "missing_matching_options": [],
                            "note": "Все подходящие отмечены",
                        }],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Thank you!", "Submitted")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff",
                        company="Wrike",
                        max_steps=5,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "CHECKBOX GROUP 'Which technologies are you proficient in? *'" in react_prompts[0]
                assert "STATUS: IN_PROGRESS" in react_prompts[1] and "Python, SQL" in react_prompts[1]
                assert "STATUS: COMPLETE" in react_prompts[2]
                assert "MULTI-CHECKBOX GROUP COMPLETION CHECK" in vision_prompts[0]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_checkbox_group_microbatch_10_and_vision_completion_tracking")


def test_dropdown_selected_value_and_options_cache_prevents_loop():
    long_lbl = (
        "If you require visa sponsorship or employer-supported authorization, "
        "please specify your current visa or permit type (e.g., H-1B, L-1, TN, Blue Card, etc.)"
    )
    html = f"""
    <html><body>
      <form id="app">
        <div class="select__container">
          <label for="visa-cb">{long_lbl}</label>
          <div class="select__control">
            <div class="select__value-container">
              <div class="select__single-value" id="chip" style="display:none;"></div>
              <input id="visa-cb" role="combobox" class="select__input" type="text" value="" />
            </div>
          </div>
          <div class="select__menu" id="visa-menu" style="display:none;">
            <div role="option" class="select__option" data-v="Employee Card">Employee Card</div>
            <div role="option" class="select__option" data-v="BlueCard">BlueCard</div>
            <div role="option" class="select__option" data-v="H-1B">H-1B</div>
            <div role="option" class="select__option" data-v="Other">Other</div>
          </div>
        </div>
        <button type="button" onclick="document.body.innerHTML='<h1>Thank you!</h1>'">Submit</button>
      </form>
      <script>
        document.getElementById('visa-cb').addEventListener('click', () => {{
          document.getElementById('visa-menu').style.display = 'block';
        }});
        document.querySelectorAll('#visa-menu [role="option"]').forEach(opt => {{
          opt.addEventListener('click', () => {{
            const chip = document.getElementById('chip');
            chip.textContent = opt.getAttribute('data-v');
            chip.style.display = 'block';
            document.getElementById('visa-cb').style.opacity = '0';
            document.getElementById('visa-menu').style.display = 'none';
          }});
        }});
      </script>
    </body></html>
    """
    fd, pdf_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    with open(pdf_path, "wb") as f:
        f.write(b"%PDF-1.4\n%%EOF")

    react_prompts = []
    vision_prompts = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 800})
                page.set_content(html)

                def fake_react(*args, **kwargs):
                    msgs = kwargs.get("messages") or (args[2] if len(args) > 2 else [])
                    react_prompts.append("\n".join(str(m.get("content") or "") for m in msgs) if isinstance(msgs, list) else str(args))
                    step = len(react_prompts)
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    visa_el = next(e for e in elems if "visa sponsorship" in (e.get("label") or "").lower())
                    if step == 1:
                        return _make_llm_response({
                            "thought": "Select visa sponsorship",
                            "action": "select",
                            "element_id": visa_el["id"],
                            "value": "Yes, I require visa sponsorship",
                        })
                    sub = next(e for e in elems if (e.get("text") or "") == "Submit")
                    return _make_llm_response({
                        "thought": "Visa field confirmed as Other, submit",
                        "action": "click",
                        "element_id": sub["id"],
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                def fake_vision(*args, **kwargs):
                    msgs = kwargs.get("messages") or (args[2] if len(args) > 2 else [])
                    vision_prompts.append("\n".join(str(m.get("content") or "") for m in msgs) if isinstance(msgs, list) else str(args))
                    elems, _, _, _ = universal_agent.extract_semantic_state(page)
                    visa_el = next(e for e in elems if "visa sponsorship" in (e.get("label") or "").lower())
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [{
                            "element_id": visa_el["id"],
                            "action": "DROPDOWN_PICK",
                            "field": "If you require visa sponsorship...",
                            "status": "confirmed",
                            "note": "Выбрано Other из списка",
                        }],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("ats.dropdown_handler.safe_chat_completion", return_value=_make_llm_response({"matched_index": 3, "matched_option": "Other"})), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Thank you!", "Submitted")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Staff",
                        company="Wrike",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                    )
                assert ok is True, reason
                assert "please specify your current visa or permit type" in react_prompts[0]
                assert '"selected_value": "Other"' in vision_prompts[0], vision_prompts[0]
                assert '"available_options": ["Employee Card", "BlueCard", "H-1B", "Other"]' in vision_prompts[0], vision_prompts[0]
                assert "[VISION_CONFIRMED: 'Other'" in react_prompts[1], react_prompts[1]
                assert "Employee Card" in react_prompts[1] and "BlueCard" in react_prompts[1]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_dropdown_selected_value_and_options_cache_prevents_loop")


def test_compute_focus_clip_clamped_fixed_modal_and_stream_isolation():
    from core import browser_streamer

    html = """
    <html><body style="height:2600px;margin:0;padding:0;">
      <div style="height:2400px;">Spacer</div>
      <div id="bottom_wrap" style="padding-left:1120px;">
        <input id="edge_cb" type="checkbox" data-agent-id="11" />
        <label for="edge_cb">Edge check</label>
      </div>
      <div id="fixed_modal" style="position:fixed;left:40px;top:520px;width:500px;height:200px;background:#fff;">
        <input id="modal_cb" type="checkbox" data-agent-id="22" />
        <label for="modal_cb">Modal consent</label>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page(viewport={"width": 1280, "height": 800})
            page.set_content(html)
            page.evaluate("() => window.scrollTo(0, 1200)")

            _, edge_clip = form_auditor.compute_focus_clip_for_eids(page, [11])
            assert edge_clip is not None
            assert edge_clip["x"] >= 0 and edge_clip["y"] >= 0
            assert edge_clip["x"] + edge_clip["width"] <= 1280, edge_clip
            assert edge_clip["y"] + edge_clip["height"] <= 800, edge_clip
            edge_png = page.screenshot(type="png", clip=edge_clip)
            assert edge_png and len(edge_png) > 100

            sy_fixed, fixed_clip = form_auditor.compute_focus_clip_for_eids(page, [22])
            assert fixed_clip is not None
            assert fixed_clip["y"] <= 520 <= fixed_clip["y"] + fixed_clip["height"], fixed_clip
            fixed_png = page.screenshot(type="png", clip=fixed_clip)
            assert fixed_png and len(fixed_png) > 100

            fake_streamer = SimpleNamespace(
                cdp_session=None,
                active_page=page,
                is_screencast_paused=False,
                _internal_stream_capture=False,
                latest_frame="INITIAL_FULL_FRAME",
                update_frame_from_bytes=lambda _b: setattr(fake_streamer, "latest_frame", "OVERWRITTEN"),
                needs_idle_refresh=lambda: False,
            )
            with patch("core.browser_streamer.get_active_streamer", return_value=fake_streamer):
                cropped = browser_streamer.capture_page_screenshot(page, type="png", clip=fixed_clip)
                assert cropped and len(cropped) > 100
                assert fake_streamer.latest_frame == "INITIAL_FULL_FRAME"
        finally:
            b.close()
    print("✓ test_compute_focus_clip_clamped_fixed_modal_and_stream_isolation")


def test_audit_submission_captures_top_of_page_when_scrolled_down():
    from ats import vision_inspector

    html = """
    <html><body style="margin:0;padding:0;">
      <div style="height:120px;background:#efe;padding:20px;">
        <div data-qa="vacancy-response-already-applied">Вы откликнулись</div>
      </div>
      <div style="height:2000px;padding-top:900px;">Нижняя часть описания вакансии</div>
    </body></html>
    """
    captured_calls = []

    def fake_vlm(**kwargs):
        captured_calls.append(kwargs["messages"][-1]["content"])
        return _make_llm_response({
            "is_genuinely_submitted": True,
            "is_submission_pending": False,
            "is_captcha_active": False,
            "captcha_type": "none",
            "confidence": 9,
            "proof_evidence": "Вы откликнулись",
            "has_validation_errors": False,
            "error_details": "None",
            "reason": "На верхнем скриншоте виден бейдж Вы откликнулись",
        })

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page(viewport={"width": 1280, "height": 800})
            page.set_content(html)
            page.evaluate("() => window.scrollTo(0, 900)")
            with patch("ats.vision_inspector.safe_chat_completion", side_effect=fake_vlm):
                res = vision_inspector.audit_submission_visual_proof(
                    page=page,
                    client=object(),
                    vision_model="test-vlm",
                    text_model="test-llm",
                    logger=lambda *_a, **_k: None,
                )
            assert res.is_confirmed is True, res
            assert len(captured_calls) == 1
            img_parts = [c for c in captured_calls[0] if c.get("type") == "image_url"]
            assert len(img_parts) == 2, f"Expected viewport + top-of-page screenshot, got {len(img_parts)}"
        finally:
            b.close()
    print("✓ test_audit_submission_captures_top_of_page_when_scrolled_down")


def test_toggle_check_not_reverted_by_synthetic_change_blur():
    """Регрессия Holyweb/Huntflow: синтетический 'change' после TOGGLE_CHECK не должен
    диспатчиться на toggle-контролах — Vue-форма откатывала реально отмеченный чекбокс
    обратно в unchecked (сабмит отклонялся с 'заполните все обязательные поля').
    Проверяется через execute_toggle_check (реальная цепочка) + прямой вызов _safe_blur_element.
    """
    html = """
    <html><body>
      <form id="app">
        <input id="consent" type="checkbox" value="false" data-agent-id="1" />
        <label for="consent">Я даю согласие на обработку перс. данных</label>
        <input id="txt" type="text" data-agent-id="2" />
      </form>
      <script>
        window.__changeLog = [];
        window.__blurCount = {consent: 0, txt: 0};
        const cb = document.getElementById('consent');
        // Эмуляция Huntflow (Vue): не-доверенный change расценивается как пользовательское
        // действие и откатывает реально достигнутое состояние чекбокса
        cb.addEventListener('change', (e) => {
          window.__changeLog.push({field: 'consent', trusted: e.isTrusted, checked: cb.checked});
          if (!e.isTrusted) cb.checked = false;
        });
        cb.addEventListener('blur', () => { window.__blurCount.consent++; });
        document.getElementById('txt').addEventListener('change', (e) => {
          window.__changeLog.push({field: 'txt', trusted: e.isTrusted});
        });
        document.getElementById('txt').addEventListener('blur', () => { window.__blurCount.txt++; });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            elems, _, _, _ = universal_agent.extract_semantic_state(page)
            cb_el = next(e for e in elems if e.get("type") == "checkbox")
            txt_el = next(e for e in elems if e.get("type") == "text")
            cb_eid, txt_eid = cb_el["id"], txt_el["id"]
            from ats.ats_action_skills import execute_toggle_check, _safe_blur_element
            find_el_js = universal_agent._FIND_AGENT_EL_JS

            res = execute_toggle_check(
                page,
                page,
                page.locator("#consent"),
                cb_eid,
                cb_el,
                want_checked=True,
                find_el_js=find_el_js,
                force_retry=False,
            )
            assert res.status == "DONE", f"toggle failed: {res.status} {res.detail}"

            page.wait_for_timeout(1500)
            assert page.locator("#consent").is_checked() is True, "checkbox state reverted (regression!)"
            change_log = page.evaluate("() => window.__changeLog")
            assert all(c["trusted"] for c in change_log), f"untrusted change dispatched: {change_log}"

            page.evaluate("() => { window.__changeLog = []; window.__blurCount = {consent: 0, txt: 0}; }")
            _safe_blur_element(page.main_frame, cb_eid, find_el_js)
            assert page.evaluate("() => window.__changeLog") == [], "change dispatched on checkbox!"
            assert page.evaluate("() => window.__blurCount.consent") >= 1, "blur not fired on checkbox"
            assert page.locator("#consent").is_checked() is True, "checkbox reverted after blur"

            _safe_blur_element(page.main_frame, txt_eid, find_el_js)
            txt_changes = page.evaluate("() => window.__changeLog")
            assert len(txt_changes) == 1 and txt_changes[0]["field"] == "txt" and not txt_changes[0]["trusted"], txt_changes
        finally:
            b.close()
    print("✓ test_toggle_check_not_reverted_by_synthetic_change_blur")


def _build_upload_confirmation_browser(p):
    """Страница с двумя виджетами загрузки: resume (сверху) и cover letter (top:600px, Δy>300 от resume)."""
    b = p.chromium.launch(headless=True)
    page = b.new_page()
    page.set_content("""
    <html><body style="margin:0">
      <div id="resume-widget" style="position:absolute; top:0px; height:80px;">
        <div>Resume</div>
        <input id="resume-input" type="file">
      </div>
      <div id="cover-widget" style="position:absolute; top:600px; height:80px;">
        <div>Cover letter</div>
        <input id="cover-input" type="file">
      </div>
    </body></html>
    """)
    return b, page


def _make_pdf_tmpfile():
    tf = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
    tf.write(b"%PDF-1.4 test resume")
    tf.close()
    return tf.name


def test_upload_confirmation_rejects_far_chip_from_neighbor_widget():
    """
    Регрессия ложного подтверждения: файл прикреплён в виджете cover letter (LLM chose wrong widget),
    resume-input пуст/заменён, но чип с тем же именем файла виден в соседнем виджете.
    Позиционная проверка (anchor resume) должна вернуть False (chip far), а не True как старый обход родителей.
    """
    pdf_path = _make_pdf_tmpfile()
    with sync_playwright() as p:
        b, page = _build_upload_confirmation_browser(p)
        try:
            resume_loc = page.locator("#resume-input")
            cover_loc = page.locator("#cover-input")
            anchor = ats_action_skills._capture_file_input_rect(resume_loc)
            assert anchor and anchor["y"] < 300, anchor

            # Реальный attach в виджет cover letter + чип с именем файла внутри него (позиция Δy>300).
            cover_loc.set_input_files(pdf_path)
            page.evaluate(
                """(name) => {
                    const chip = document.createElement('div');
                    chip.id = 'cover-chip';
                    chip.textContent = name;
                    document.getElementById('cover-widget').appendChild(chip);
                }""",
                os.path.basename(pdf_path),
            )

            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=600, poll_ms=100, anchor_rect=anchor
            )
            assert not confirmed, f"Чип соседнего виджета ложно подтвердил resume-upload: {detail}"
            assert "far" in detail or "другой виджет" in detail, detail
            assert not soft, f"Дальний чип соседнего виджета не должен быть soft-подтверждением: {detail}"
        finally:
            b.close()
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    print("✓ test_upload_confirmation_rejects_far_chip_from_neighbor_widget")


def test_upload_confirmation_chip_at_anchor_confirms_after_react_detach_bounded_time():
    """
    React заменяет file-input на чип с именем файла (input.files не переживает re-render):
    верификация подтверждает по чипу на месте оригинального поля (anchor), а poll-цикл
    с evaluate-timeout не висит — весь вызов завершается за ~timeout+4s по реальному времени.
    """
    pdf_path = _make_pdf_tmpfile()
    with sync_playwright() as p:
        b, page = _build_upload_confirmation_browser(p)
        try:
            resume_loc = page.locator("#resume-input")
            anchor = ats_action_skills._capture_file_input_rect(resume_loc)
            assert anchor is not None

            # React detach: input заменяется узлом-чипом с именем файла ровно на месте поля.
            page.evaluate(
                """(name) => {
                    const input = document.getElementById('resume-input');
                    const chip = document.createElement('div');
                    chip.textContent = name;
                    input.replaceWith(chip);
                }""",
                os.path.basename(pdf_path),
            )

            t0 = time.monotonic()
            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=800, poll_ms=100, anchor_rect=anchor
            )
            elapsed = time.monotonic() - t0
            assert confirmed, detail
            assert "React" in detail, detail
            assert not soft, detail
            assert elapsed < 4.0, f"Poll-цикл не ограничен реальным временем: {elapsed:.1f}s"
        finally:
            b.close()
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    print("✓ test_upload_confirmation_chip_at_anchor_confirms_after_react_detach_bounded_time")


def test_upload_confirmation_soft_when_files_set_without_chip():
    """
    Протокол soft-confirm: файл установлен в input (input.files заполнен), но чип не отрендерился —
    виджет мог проигнорировать синтетическое событие (React/Greenhouse). Вердикт: confirmed=False,
    soft=True (стратегия не засчитывает успех), после grace-окна чипа.
    """
    pdf_path = _make_pdf_tmpfile()
    with sync_playwright() as p:
        b, page = _build_upload_confirmation_browser(p)
        try:
            resume_loc = page.locator("#resume-input")
            anchor = ats_action_skills._capture_file_input_rect(resume_loc)
            resume_loc.set_input_files(pdf_path)

            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=800, poll_ms=100, anchor_rect=anchor,
                chip_grace_ms=300,
            )
            assert not confirmed, f"Без чипа прикрепление не должно быть hard-подтверждено: {detail}"
            assert soft, f"input.files заполнен без чипа — ожидаем soft: {detail}"

            # React дорисовал чип рядом с полем — вердикт уточняется до hard-подтверждения.
            page.evaluate(
                """(name) => {
                    const chip = document.createElement('div');
                    chip.textContent = name;
                    document.getElementById('resume-widget').appendChild(chip);
                }""",
                os.path.basename(pdf_path),
            )
            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=1500, poll_ms=100, anchor_rect=anchor
            )
            assert confirmed and "на месте поля" in detail and not soft, detail
        finally:
            b.close()
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    print("✓ test_upload_confirmation_soft_when_files_set_without_chip")


def test_upload_confirmation_negative_when_no_attach_and_no_chip():
    """Ничего не прикреплено и чипа нет → False, вызов ограничен дедлайнами реального времени."""
    pdf_path = _make_pdf_tmpfile()
    with sync_playwright() as p:
        b, page = _build_upload_confirmation_browser(p)
        try:
            resume_loc = page.locator("#resume-input")
            anchor = ats_action_skills._capture_file_input_rect(resume_loc)
            t0 = time.monotonic()
            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=600, poll_ms=100, anchor_rect=anchor
            )
            elapsed = time.monotonic() - t0
            assert not confirmed, detail
            assert not soft, f"Ничего не прикреплено — soft недопустим: {detail}"
            assert elapsed < 6.0, f"Вызов не ограничен по времени: {elapsed:.1f}s"
        finally:
            b.close()
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    print("✓ test_upload_confirmation_negative_when_no_attach_and_no_chip")


def _patched_temp_db():
    """Временная SQLite для телеметрии стратегий новых upload-тестов (не засорять боевую БД)."""
    tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tf.close()
    return tf.name


def test_execute_upload_cv_greenhouse_like_chip_after_input_clear():
    """
    Регрессия Greenhouse: сайт очищает input.files сразу после выгрузки и через ~1с дорисовывает чип
    с именем файла. execute_upload_cv подтверждает прикрепление сигналом чипа при пустом input.files —
    старая files-only верификация здесь всегда давала ложный FAIL (спиннер + «не подтверждено»)."""
    pdf_path = _make_pdf_tmpfile()
    tmp_db = _patched_temp_db()
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content("""
        <html><body>
          <div id="widget"><div>Resume</div><input id="resume-input" type="file"></div>
          <div id="bar" role="progressbar">Uploading…</div>
          <script>
            document.getElementById('resume-input').addEventListener('change', (e) => {
              const name = e.target.files[0] ? e.target.files[0].name : '';
              e.target.value = '';
              setTimeout(() => {
                const chip = document.createElement('div');
                chip.textContent = name;
                document.getElementById('widget').appendChild(chip);
              }, 1000);
            });
          </script>
        </body></html>
        """)
        try:
            with patch.object(db, "DB_PATH", tmp_db):
                db.init_db()
                res = ats_action_skills.execute_upload_cv(
                    page, page.main_frame, page.locator("#resume-input"), 1,
                    {"tag": "input", "type": "file", "label": "Resume"},
                    pdf_path, url="about:blank",
                )
            assert res.ok, res.format_log_line()
            assert res.strategy_id == "S1_set_input_files", res.strategy_id
        finally:
            b.close()
    for f in (pdf_path, tmp_db):
        if os.path.exists(f):
            os.remove(f)
    print("✓ test_execute_upload_cv_greenhouse_like_chip_after_input_clear")


def test_execute_upload_cv_s3_file_chooser_widget():
    """
    Виджет «кнопка Attach» со скрытым file input (классический ATS-паттерн): файл подаётся через
    нативный file chooser (S3), чип по change подтверждает прикрепление (input_locator=None —
    input может быть очищен сайтом после выгрузки).
    """
    pdf_path = _make_pdf_tmpfile()
    tmp_db = _patched_temp_db()
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content("""
        <html><body style="margin:4px">
          <button id="attach-btn" type="button">Attach</button>
          <input id="hidden-file" type="file" style="display:none">
          <div id="chip-area"></div>
          <script>
            document.getElementById('attach-btn').addEventListener('click', () => {
              document.getElementById('hidden-file').click();
            });
            document.getElementById('hidden-file').addEventListener('change', (e) => {
              const chip = document.createElement('div');
              chip.textContent = e.target.files[0].name;
              document.getElementById('chip-area').appendChild(chip);
            });
          </script>
        </body></html>
        """)
        try:
            target_el = {"tag": "button", "label": "Attach"}
            sig = ats_action_skills.build_element_signature(target_el)
            failed = {(sig, "UPLOAD_CV"): {"S1_set_input_files", "S2_ancestor_input"}}
            with patch.object(db, "DB_PATH", tmp_db):
                db.init_db()
                res = ats_action_skills.execute_upload_cv(
                    page, page.main_frame, page.locator("#attach-btn"), 1, target_el,
                    pdf_path, url="about:blank", session_failed_strategies=failed,
                )
            assert res.ok, res.format_log_line()
            assert res.strategy_id == "S3_file_chooser", res.strategy_id
        finally:
            b.close()
    for f in (pdf_path, tmp_db):
        if os.path.exists(f):
            os.remove(f)
    print("✓ test_execute_upload_cv_s3_file_chooser_widget")


def test_execute_upload_cv_s4_nearest_input_for_label_target():
    """
    Целевой элемент — подпись/контейнер рядом с нужным из двух file inputs (resume сверху, cover снизу):
    S1/S2 не применимы, S3 (chooser) не срабатывает — S4 выбирает ближайший input по позиции якоря
    и прикрепляет файл в правильном виджете.
    """
    pdf_path = _make_pdf_tmpfile()
    tmp_db = _patched_temp_db()
    with sync_playwright() as p:
        b, page = _build_upload_confirmation_browser(p)
        try:
            page.evaluate("""() => {
                const hint = document.createElement('div');
                hint.id = 'resume-hint';
                hint.textContent = 'Resume will be attached here';
                hint.style.cssText = 'position:absolute; top:100px';
                document.body.appendChild(hint);
            }""")
            target_el = {"tag": "div", "label": "Resume will be attached here"}
            with patch.object(db, "DB_PATH", tmp_db):
                db.init_db()
                res = ats_action_skills.execute_upload_cv(
                    page, page.main_frame, page.locator("#resume-hint"), 7, target_el,
                    pdf_path, url="about:blank",
                )
            assert res.ok, res.format_log_line()
            assert res.strategy_id == "S4_input_by_anchor", res.strategy_id
            # Файл должен быть прикреплён именно в resume-виджете, а не в cover.
            n_resume = page.evaluate("() => document.getElementById('resume-input').files.length")
            assert n_resume == 1, n_resume
        finally:
            b.close()
    for f in (pdf_path, tmp_db):
        if os.path.exists(f):
            os.remove(f)
    print("✓ test_execute_upload_cv_s4_nearest_input_for_label_target")


def test_upload_confirmation_progress_indicator_extends_deadline_until_chip():
    """
    Адаптивный дедлайн верификации: медленная выгрузка с видимым индикатором прогресса — чип
    появляется позже базового таймаута, но продление дедлайна её дожидается.
    """
    pdf_path = _make_pdf_tmpfile()
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        page.set_content("""
        <html><body>
          <div id="widget" style="position:absolute; top:0"><div>Resume</div>
          <input id="resume-input" type="file"></div>
          <div id="bar" role="progressbar" style="position:absolute; top:40px">Uploading…</div>
          <script>
            document.getElementById('resume-input').addEventListener('change', (e) => {
              const name = e.target.files[0] ? e.target.files[0].name : '';
              e.target.value = '';
              setTimeout(() => {
                const chip = document.createElement('div');
                chip.textContent = name;
                document.getElementById('widget').appendChild(chip);
              }, 1500);
            });
          </script>
        </body></html>
        """)
        try:
            resume_loc = page.locator("#resume-input")
            anchor = ats_action_skills._capture_file_input_rect(resume_loc)
            resume_loc.set_input_files(pdf_path)
            t0 = time.monotonic()
            confirmed, detail, soft = ats_action_skills._await_upload_dom_confirmation(
                page, resume_loc, pdf_path, timeout_ms=400, poll_ms=100,
                anchor_rect=anchor, extend_while_progress_ms=3000,
            )
            elapsed = time.monotonic() - t0
            assert confirmed, detail
            assert not soft, detail
            assert elapsed >= 1.0, f"Продление не дождало чип: {elapsed:.1f}s"
        finally:
            b.close()
    if os.path.exists(pdf_path):
        os.remove(pdf_path)
    print("✓ test_upload_confirmation_progress_indicator_extends_deadline_until_chip")


def test_offscreen_honeypot_filtered_and_contenteditable_rich_text_filled():
    """
    Проверяет:
    1) off-screen honeypot <input name="website" style="left:-10000px"> отсеивается EXTRACT_DOM_JS;
    2) sr-only чекбокс на left:-9999px с видимым <label> СОХРАНЯЕТСЯ;
    3) безымянные кнопки тулбара рядом с contenteditable отсеиваются;
    4) <div role="textbox" contenteditable="true"> экспортируется с contenteditable=True,
       помечается [RICH_TEXT] и заполняется длинным текстом через execute_text_fill() со статусом DONE.
    """
    html = """
    <html><body>
      <form id="f">
        <label for="fn">Full name *</label>
        <input id="fn" type="text" required />
        <div class="editor-wrap">
          <label for="cl">Cover letter</label>
          <div class="toolbar">
            <button type="button"><svg width="12" height="12"></svg></button>
            <button type="button"><svg width="12" height="12"></svg></button>
          </div>
          <div id="cl" role="textbox" contenteditable="true" style="width:400px;height:120px;border:1px solid #ccc;"></div>
        </div>
        <div style="position:absolute; left:-10000px; top:325px;">
          <label for="hp">Website</label>
          <input id="hp" type="text" name="website" />
        </div>
        <div>
          <input id="agree" type="checkbox" style="position:absolute;left:-9999px;width:1px;height:1px;" required />
          <label for="agree">I accept the privacy policy</label>
        </div>
        <button type="submit">Apply</button>
      </form>
    </body></html>
    """
    long_letter = (
        "Hello! I am applying for the Senior Software Engineer position.\n\n"
        "I have 6+ years of experience with Java, Kotlin, Spring Boot, distributed systems, "
        "PostgreSQL, Kafka, and production AI/LLM agents."
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 1200})
            page.set_content(html)
            elements, frame_map, _, _ = universal_agent.extract_semantic_state(page)

            # 1. Honeypot Website не попал в DOM
            assert not any("website" in (e.get("label") or "").lower() or (e.get("domKey") or "") == "website" for e in elements), elements
            # 2. sr-only checkbox с видимым label сохранился
            assert any(e.get("type") == "checkbox" and e.get("domKey") == "agree" for e in elements), elements
            # 3. Пустые кнопки тулбара отсеяны
            assert not any(e.get("tag") == "button" and e.get("type") == "button" for e in elements), elements
            # 4. contenteditable экспортирован и заполняется через execute_text_fill
            cl_el = next(e for e in elements if e.get("domKey") == "cl")
            assert cl_el.get("contenteditable") is True, cl_el
            formatted = universal_agent.format_elements_for_llm(elements)
            assert "[RICH_TEXT]" in formatted, formatted

            cl_loc = frame_map[cl_el["id"]].locator(f'[data-agent-id="{cl_el["id"]}"]').first
            res = ats_action_skills.execute_text_fill(
                page, frame_map[cl_el["id"]], cl_loc, cl_el["id"], cl_el, long_letter,
                find_el_js=universal_agent._FIND_AGENT_EL_JS,
                url="https://example.test/apply",
            )
            assert res.ok and res.status == "DONE", res
            # Проверяем, что повторный DOM-скан видит заполненное значение contenteditable
            elements2, _, _, _ = universal_agent.extract_semantic_state(page)
            cl_el2 = next(e for e in elements2 if e.get("domKey") == "cl")
            assert "Senior Software Engineer" in (cl_el2.get("value") or ""), cl_el2
        finally:
            browser.close()
    print("✓ test_offscreen_honeypot_filtered_and_contenteditable_rich_text_filled")


def test_kv_cache_split_nav_vs_form_and_viewport_span_guard():
    """
    Проверяет:
    1) На странице навигации (без полей формы) отправляется компактный system-промпт без Q&A и reasoning_effort='none';
    2) На форме system-промпт байт-в-байт идентичен между шагами (для KV Prefix Cache);
    3) Viewport Span Guard режет батч по высоте, когда поля разнесены дальше 80% viewport.
    """
    nav_html = """
    <html><body>
      <h1>Senior Software Engineer</h1>
      <p>""" + ("Great distributed systems role. " * 20) + """</p>
      <a id="go" href="#form" onclick="document.getElementById('nav').style.display='none'; document.getElementById('frm').style.display='block';">Apply now</a>
      <div id="nav"></div>
      <form id="frm" style="display:none;">
        <div><label for="a">Full name *</label><input id="a" type="text" required /></div>
        <div><label for="b">Email *</label><input id="b" type="email" required /></div>
        <div style="margin-top:950px;"><label for="c">Salary *</label><input id="c" type="number" required /></div>
        <button type="submit" onclick="event.preventDefault(); document.getElementById('frm').style.display='none'; document.getElementById('ok').style.display='block';">Submit</button>
      </form>
      <div id="ok" style="display:none;">Thank you!</div>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    calls_meta = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1000, "height": 700})
                page.set_content(nav_html)

                def fake_llm(client, model, messages, **kwargs):
                    assert len(messages) == 2 and messages[0]["role"] == "system" and messages[1]["role"] == "user", messages
                    calls_meta.append({
                        "sys": messages[0]["content"],
                        "user": messages[1]["content"],
                        "effort": kwargs.get("reasoning_effort"),
                    })
                    n = len(calls_meta)
                    els, _, _, _ = universal_agent.extract_semantic_state(page)
                    if n == 1:
                        go_el = next(e for e in els if "apply now" in (e.get("label") or "").lower())
                        return _make_llm_response({"thought": "Open form", "action": "click", "element_id": go_el["id"], "is_advancing": True, "is_final_submit": False})
                    if n == 2:
                        a = next(e for e in els if "full name" in (e.get("label") or "").lower())
                        b = next(e for e in els if "email" in (e.get("label") or "").lower())
                        c = next(e for e in els if "salary" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill all 3 fields across tall form",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": a["id"], "value": "Aleksandr", "action": "fill"},
                                {"element_id": b["id"], "value": "a@b.c", "action": "fill"},
                                {"element_id": c["id"], "value": "2200", "action": "fill"},
                            ],
                        })
                    if n == 3:
                        c = next(e for e in els if "salary" in (e.get("label") or "").lower())
                        return _make_llm_response({
                            "thought": "Fill remaining lower field",
                            "action": "batch_fill",
                            "fields": [{"element_id": c["id"], "value": "2200", "action": "fill"}],
                        })
                    sub = next(e for e in els if e.get("type") == "submit")
                    return _make_llm_response({"thought": "Submit", "action": "click", "element_id": sub["id"], "is_advancing": True, "is_final_submit": True})

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Thank you!", "OK")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, _ = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        vacancy_title="Senior Software Engineer",
                        company="Acme",
                        max_steps=6,
                        lang="en",
                    )
                assert ok is True
                assert len(calls_meta) >= 4, len(calls_meta)
                # Фаза 1 (навигация): компактный system без полного Q&A и effort='none'
                assert "NAVIGATION DECISION RULES" in calls_meta[0]["sys"]
                assert len(calls_meta[0]["sys"]) < len(calls_meta[1]["sys"])
                assert calls_meta[0]["effort"] == "none"
                # Фаза 2 (форма): system-префикс БАЙТ-В-БАЙТ идентичен между шагами 2, 3, 4!
                assert calls_meta[1]["sys"] == calls_meta[2]["sys"] == calls_meta[3]["sys"]
                # Viewport Span Guard отсек 3-е поле (y +950px > 80% от 700px) на шаге 2
                assert "Planned 3, executed micro-batch 2." in calls_meta[2]["user"], calls_meta[2]["user"]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_kv_cache_split_nav_vs_form_and_viewport_span_guard")


def test_vision_checkpoint_crops_empty_bottom_and_skips_zoom_for_plain_text():
    """
    Проверяет:
    1) На короткой форме (y<=500) при высоком viewport (1080x1920) verify_microbatch_visually обрезает пустой нижний фон;
    2) Для чисто успешного TEXT_FILL передаётся 1 изображение (без лишней 2.5x PNG-склейки);
    3) Для TOGGLE_CHECK по-прежнему передаётся 2 изображения (обзорный + 2.5x PNG-склейка).
    """
    import base64
    import io
    from PIL import Image

    html = """
    <html><body style="margin:24px;">
      <form>
        <div><label for="n">Full name</label><input id="n" type="text" value="Aleksandr" /></div>
        <div style="margin-top:20px;"><input id="cb" type="checkbox" checked /><label for="cb">Agree</label></div>
        <div style="margin-top:20px;"><button type="submit">Apply</button></div>
      </form>
    </body></html>
    """
    captured_calls = []

    def fake_vis_llm(client, **kwargs):
        msgs = kwargs.get("messages") or []
        u_content = msgs[-1]["content"] if msgs else []
        img_sizes = []
        for part in u_content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                raw = base64.b64decode(url.split(",", 1)[1])
                im = Image.open(io.BytesIO(raw))
                img_sizes.append(im.size)
        captured_calls.append(img_sizes)
        return _make_llm_response({"page_state": "form", "items": []})

    dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 1920})
            page.set_content(html)
            els, _, _, _ = universal_agent.extract_semantic_state(page)
            n_el = next(e for e in els if e.get("domKey") == "n")
            cb_el = next(e for e in els if e.get("domKey") == "cb")
            _, clip_n = form_auditor.compute_focus_clip_for_eids(page, [n_el["id"]])
            _, clip_cb = form_auditor.compute_focus_clip_for_eids(page, [cb_el["id"]])

            with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vis_llm):
                # 1. Чистый успешный TEXT_FILL -> 1 кадр, обрезан по высоте (< 1000px вместо 1920px)
                form_auditor.verify_microbatch_visually(
                    page,
                    [{"element_id": n_el["id"], "action_name": "TEXT_FILL", "field_label": "Full name", "intended_value": "Aleksandr", "dom_status": "DONE"}],
                    dummy_client,
                    vision_model="mock-vlm",
                    focus_clip=clip_n,
                )
                # 2. TOGGLE_CHECK -> 2 кадра (обзорный + 2.5x PNG-склейка)
                form_auditor.verify_microbatch_visually(
                    page,
                    [{"element_id": cb_el["id"], "action_name": "TOGGLE_CHECK", "field_label": "Agree", "intended_value": "true", "dom_status": "DONE"}],
                    dummy_client,
                    vision_model="mock-vlm",
                    focus_clip=clip_cb,
                )
        finally:
            browser.close()

    assert len(captured_calls) == 2
    assert len(captured_calls[0]) == 1, f"Expected 1 image for plain TEXT_FILL, got {captured_calls[0]}"
    assert captured_calls[0][0][1] < 1000, f"Expected cropped empty bottom (<1000px), got {captured_calls[0][0]}"
    assert len(captured_calls[1]) == 2, f"Expected 2 images (overview + zoom) for TOGGLE_CHECK, got {captured_calls[1]}"
    print("✓ test_vision_checkpoint_crops_empty_bottom_and_skips_zoom_for_plain_text")


def test_phone_refill_not_blocked_by_s0_already_filled_and_native_phone_prefix_detected():
    """
    Регрессия бага с workunio:
    1) Нативный <select> с диал-кодами (+387, +381, +1) рядом с <input type="tel"> в обычном <div>
       получает isPhonePrefix=True ([PHONE_COUNTRY_PREFIX]), оставаясь <select> (isCombobox=False);
    2) execute_text_fill() НЕ пропускает перезапись телефона '+84833018523' -> '833018523' через
       S0_already_filled (нечёткое endswith допускается только для пост-верификации, не до ввода);
    3) В ReAct-цикле после отклонения Submit по ошибке телефона агент перезаписывает поле,
       остаётся в reasoning_effort='none' на первой ошибке (не сбрасывая KV-кэш) и успешно отправляет форму.
    """
    html = """
    <html><body>
      <form id="app-form" novalidate>
        <div>
          <label>Phone numbers *</label>
          <div class="flex gap-2">
            <select id="cc" aria-label="Country code">
              <option value="+387">BA +387</option>
              <option value="+381">RS +381</option>
              <option value="+1">US +1</option>
            </select>
            <input id="tel" type="tel" required />
          </div>
          <div id="tel-err" role="alert" style="display:none;color:red;">Enter a valid phone number.</div>
        </div>
        <button id="sub" type="submit">Apply</button>
      </form>
      <div id="thanks" style="display:none;"><h1>Thank you!</h1><p>Application received.</p></div>
      <script>
        document.getElementById('app-form').addEventListener('submit', (e) => {
          e.preventDefault();
          const v = document.getElementById('tel').value.trim();
          if (v.includes('+') || v.length > 10) {
            document.getElementById('tel-err').style.display = 'block';
            return;
          }
          document.getElementById('tel-err').style.display = 'none';
          document.getElementById('app-form').style.display = 'none';
          document.getElementById('thanks').style.display = 'block';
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
                page = browser.new_page(viewport={"width": 1080, "height": 900})
                page.set_content(html)
                els, frame_map, _, _ = universal_agent.extract_semantic_state(page)
                cc_el = next(e for e in els if e["tag"] == "select")
                tel_el = next(e for e in els if e.get("type") == "tel")
                assert cc_el.get("isPhonePrefix") is True, cc_el
                assert cc_el.get("isCombobox") is False, cc_el
                formatted = universal_agent.format_elements_for_llm(els)
                assert "[PHONE_COUNTRY_PREFIX" in formatted, formatted

                # Прямой тест S0_already_filled: '+84833018523' -> '833018523' НЕ должно пропускаться!
                tel_loc = frame_map[tel_el["id"]].locator(f'[data-agent-id="{tel_el["id"]}"]').first
                r1 = ats_action_skills.execute_text_fill(
                    page, frame_map[tel_el["id"]], tel_loc, tel_el["id"], tel_el, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
                assert r1.ok and r1.status == "DONE", r1
                r2 = ats_action_skills.execute_text_fill(
                    page, frame_map[tel_el["id"]], tel_loc, tel_el["id"], tel_el, "833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
                assert r2.ok and r2.status == "DONE", f"Expected DONE overwrite, got: {r2}"
                assert page.locator("#tel").input_value() == "833018523"

                # Сквозной ReAct тест: +84833018523 -> Submit rejected -> исправление на 833018523 -> Submit OK
                page.set_content(html)
                efforts_seen = []

                def fake_react(client, model, messages, **kwargs):
                    efforts_seen.append(kwargs.get("reasoning_effort"))
                    n = len(efforts_seen)
                    cur, _, _, _ = universal_agent.extract_semantic_state(page)
                    cur_cc = next(e for e in cur if e["tag"] == "select")
                    cur_tel = next(e for e in cur if e.get("type") == "tel")
                    cur_sub = next(e for e in cur if e.get("type") == "submit")
                    if n == 1:
                        return _make_llm_response({
                            "thought": "Fill phone with +84 prefix",
                            "action": "batch_fill",
                            "fields": [
                                {"element_id": cur_cc["id"], "value": "US +1", "action": "select"},
                                {"element_id": cur_tel["id"], "value": "+84833018523", "action": "fill"},
                            ],
                        })
                    if n == 2:
                        return _make_llm_response({"thought": "Submit", "action": "click", "element_id": cur_sub["id"], "is_advancing": True, "is_final_submit": True})
                    if n == 3:
                        return _make_llm_response({
                            "thought": "Fix phone to local digits",
                            "action": "fill",
                            "element_id": cur_tel["id"],
                            "value": "833018523",
                        })
                    return _make_llm_response({"thought": "Resubmit", "action": "click", "element_id": cur_sub["id"], "is_advancing": True, "is_final_submit": True})

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('thanks').style.display === 'block'")
                    if done:
                        return SimpleNamespace(is_confirmed=True, proof_quote="Application received.", audit_reason="OK", is_captcha=False, has_validation_errors=False, is_pending=False)
                    return SimpleNamespace(is_confirmed=False, proof_quote="none", audit_reason="Enter a valid phone number.", is_captcha=False, has_validation_errors=True, is_pending=False)

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("agents.universal_agent.verify_microbatch_visually", return_value=None), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, _ = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        vacancy_title="Senior Software Engineer",
                        company="SHG",
                        max_steps=6,
                        lang="en",
                    )
                assert ok is True
                assert page.locator("#tel").input_value() == "833018523"
                assert efforts_seen == ["none", "none", "none", "none"], f"Unexpected reasoning escalation: {efforts_seen}"
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_phone_refill_not_blocked_by_s0_already_filled_and_native_phone_prefix_detected")


def test_date_placeholder_hint_hidden_file_and_datepicker_dismiss():
    """
    Регрессия кейса Emirates/Avature:
    1) <input type="text" placeholder="dd/mm/yy"> всегда выводит placeholder='dd/mm/yy' (и до, и после ввода),
       а также pattern и aria-describedby hint;
    2) Условно скрытый input[type="file"] внутри контейнера с display:none НЕ попадает в элементы формы,
       в то время как стилизованный скрытый input[type="file"] внутри видимого виджета сохраняется;
    3) execute_text_fill закрывает всплывший #ui-datepicker-div через Escape с сохранением значения.
    """
    html = """
    <html><body>
      <form id="f">
        <div class="field-visible">
          <label for="dob">Date of Birth *</label>
          <input id="dob" type="text" placeholder="dd/mm/yy" aria-describedby="dob-hint" required />
          <div id="dob-hint">Format: DD/MM/YY</div>
        </div>
        <div id="ui-datepicker-div" style="display:none; position:absolute; top:120px; left:20px; width:240px; height:220px; background:#fff; border:1px solid #ccc;">
          <a href="#">1</a><a href="#">2</a>
        </div>
        <div class="visible-upload">
          <label for="cv-visible">Upload Resume *</label>
          <input id="cv-visible" type="file" style="display:none;" required />
        </div>
        <div class="hidden-conditional" style="display:none;">
          <label for="family-book">Please upload the document specified. *</label>
          <input id="family-book" type="file" required />
        </div>
      </form>
      <script>
        const dob = document.getElementById('dob');
        const dp = document.getElementById('ui-datepicker-div');
        dob.addEventListener('focus', () => { dp.style.display = 'block'; });
        document.addEventListener('keydown', (e) => {
          if (e.key === 'Escape') dp.style.display = 'none';
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 900})
            page.set_content(html)
            els, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            formatted = universal_agent.format_elements_for_llm(els)

            dob_el = next(e for e in els if e.get("domKey") == "dob")
            assert dob_el.get("placeholder") == "dd/mm/yy", dob_el
            assert "Format: DD/MM/YY" in (dob_el.get("hint") or ""), dob_el
            assert "placeholder='dd/mm/yy'" in formatted, formatted
            assert "hint='Format: DD/MM/YY'" in formatted, formatted

            file_keys = [e.get("domKey") for e in els if e.get("type") == "file"]
            assert "cv-visible" in file_keys, f"Visible styled file input missing: {file_keys}"
            assert "family-book" not in file_keys, f"Hidden conditional file input leaked: {file_keys}"

            dob_loc = frame_map[dob_el["id"]].locator(f'[data-agent-id="{dob_el["id"]}"]').first
            res = ats_action_skills.execute_text_fill(
                page, frame_map[dob_el["id"]], dob_loc, dob_el["id"], dob_el, "24/05/90",
                find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/register",
            )
            assert res.ok and res.status == "DONE", res
            assert page.locator("#dob").input_value() == "24/05/90"
            dp_disp = page.evaluate("() => window.getComputedStyle(document.getElementById('ui-datepicker-div')).display")
            assert dp_disp == "none", f"Datepicker popup remained open: {dp_disp}"

            # Даже после заполнения placeholder='dd/mm/yy' должен оставаться видимым в промпте LLM
            els2, _, _, _ = universal_agent.extract_semantic_state(page)
            formatted2 = universal_agent.format_elements_for_llm(els2)
            assert "placeholder='dd/mm/yy'" in formatted2 and "[FILLED: '24/05/90']" in formatted2, formatted2
        finally:
            browser.close()
    print("✓ test_date_placeholder_hint_hidden_file_and_datepicker_dismiss")


def test_select2_async_searching_wait_and_multi_chip_verification():
    """
    Регрессия Select2 (Emirates Nationality):
    1) _is_placeholder_or_empty_marker распознаёт 'Searching…' (с юникодным многоточием) и ждёт AJAX-опции;
    2) select_dropdown_option выбирает 'Russian', верифицирует чип .select2-selection__choice ('× Russian' -> 'Russian')
       и закрывает открытый список;
    3) EXTRACT_DOM_JS читает чип и показывает [FILLED: 'Russian'] на Select2-комбобоксе и внутреннем search-инпуте.
    """
    from ats import dropdown_handler
    html = """
    <html><body>
      <form>
        <label id="nat-label">Nationality *</label>
        <span class="select2 select2-container">
          <span class="selection">
            <span id="nat-combo" class="select2-selection select2-selection--multiple" role="combobox" aria-labelledby="nat-label" aria-expanded="false" aria-required="true">
              <ul class="select2-selection__rendered" id="nat-rendered">
                <li class="select2-search select2-search--inline">
                  <input id="nat-search" class="select2-search__field" type="search" role="searchbox" autocomplete="off" placeholder="Select an option" aria-labelledby="nat-label" />
                </li>
              </ul>
            </span>
          </span>
        </span>
        <span id="s2-dd" class="select2-dropdown" style="display:none; position:absolute; top:80px; left:20px; width:300px; background:#fff; border:1px solid #ccc;">
          <ul id="s2-results" role="listbox"></ul>
        </span>
      </form>
      <script>
        const combo = document.getElementById('nat-combo');
        const search = document.getElementById('nat-search');
        const dd = document.getElementById('s2-dd');
        const ul = document.getElementById('s2-results');
        const rendered = document.getElementById('nat-rendered');
        const openDd = () => { dd.style.display = 'block'; combo.setAttribute('aria-expanded', 'true'); };
        const closeDd = () => { dd.style.display = 'none'; combo.setAttribute('aria-expanded', 'false'); };
        combo.addEventListener('click', openDd);
        search.addEventListener('focus', openDd);
        search.addEventListener('input', () => {
          openDd();
          ul.innerHTML = '<li role="option" class="select2-results__option loading-results">Searching…</li>';
          const q = search.value.trim().toLowerCase();
          setTimeout(() => {
            const opts = ['Belorussian', 'Russian', 'Vietnamese'].filter(o => !q || o.toLowerCase().includes(q));
            ul.innerHTML = opts.map(o => `<li role="option" class="select2-results__option">${o}</li>`).join('');
            ul.querySelectorAll('li').forEach(li => {
              li.addEventListener('click', () => {
                const chip = document.createElement('li');
                chip.className = 'select2-selection__choice';
                chip.innerHTML = '<span class="select2-selection__choice__remove">×</span> ' + li.textContent;
                rendered.insertBefore(chip, rendered.firstChild);
                search.value = '';
              });
            });
          }, 400);
        });
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeDd(); });
      </script>
    </body></html>
    """
    assert dropdown_handler._is_placeholder_or_empty_marker("Searching…") is True
    assert dropdown_handler._is_placeholder_or_empty_marker("Loading...") is True
    assert dropdown_handler._is_placeholder_or_empty_marker("Russian") is False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1080, "height": 900})
            page.set_content(html)
            els, frame_map, _, _ = universal_agent.extract_semantic_state(page)
            nat_el = next(e for e in els if e.get("domKey") == "nat-combo")
            nat_loc = frame_map[nat_el["id"]].locator(f'[data-agent-id="{nat_el["id"]}"]').first

            meta = {}
            ok, msg = dropdown_handler.select_dropdown_option(
                active_page=page,
                target_frame=frame_map[nat_el["id"]],
                loc=nat_loc,
                eid=nat_el["id"],
                target_el=nat_el,
                val_str="Russian",
                find_el_js=universal_agent._FIND_AGENT_EL_JS,
                llm_client=None,
                meta_out=meta,
            )
            assert ok is True, f"Expected Select2 async pick OK, got ok={ok}, msg={msg}, meta={meta}"
            assert "Russian" in msg, msg
            dd_disp = page.evaluate("() => window.getComputedStyle(document.getElementById('s2-dd')).display")
            assert dd_disp == "none", f"Select2 dropdown remained open after pick: {dd_disp}"

            els_after, _, _, _ = universal_agent.extract_semantic_state(page)
            nat_after = next(e for e in els_after if e.get("domKey") == "nat-combo")
            search_after = next(e for e in els_after if e.get("domKey") == "nat-search")
            assert nat_after.get("value") == "Russian", nat_after
            assert search_after.get("value") == "Russian", search_after
        finally:
            browser.close()
    print("✓ test_select2_async_searching_wait_and_multi_chip_verification")


def test_vision_checkpoint_passes_placeholder_and_surfaces_unconfirmed_note():
    """
    Проверяет сквозную цепочку Vision Checkpoint -> VISION CHECKPOINT FEEDBACK:
    1) verify_microbatch_visually передаёт placeholder='dd/mm/yy' и правило сверки формата в промпт Vision;
    2) при статусе unconfirmed с note ('Неверный формат даты: нужен dd/mm/yy') ReAct-агент передаёт
       точную причину Vision в VISION CHECKPOINT FEEDBACK на следующем шаге, исправляет дату и отправляет форму.
    """
    html = """
    <html><body>
      <form id="f" novalidate>
        <label for="dob">Date of Birth *</label>
        <input id="dob" type="text" placeholder="dd/mm/yy" required />
        <div id="dob-err" role="alert" style="display:none;color:red;">The date must have this format: DD/MM/YY</div>
        <button id="sub" type="submit">Next</button>
      </form>
      <div id="ok" style="display:none;"><h1>Application submitted</h1></div>
      <script>
        document.getElementById('f').addEventListener('submit', (e) => {
          e.preventDefault();
          const v = document.getElementById('dob').value.trim();
          if (!/^\\d{2}\\/\\d{2}\\/\\d{2}$/.test(v)) {
            document.getElementById('dob-err').style.display = 'block';
            return;
          }
          document.getElementById('dob-err').style.display = 'none';
          document.getElementById('f').style.display = 'none';
          document.getElementById('ok').style.display = 'block';
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    seen_vision_prompts = []
    seen_react_user_prompts = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1080, "height": 900})
                page.set_content(html)

                # 1) Проверяем, что verify_microbatch_visually включает placeholder в промпт Vision
                def fake_vision_call(client, model, messages, **kwargs):
                    user_parts = messages[1]["content"]
                    seen_vision_prompts.append(user_parts[0]["text"])
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [{
                            "element_id": 1,
                            "action": "TEXT_FILL",
                            "field": "Date of Birth *",
                            "status": "unconfirmed",
                            "note": "Неверный формат даты: нужен dd/mm/yy",
                        }],
                        "form_scan": {"unfilled_fields": [], "visible_buttons": ["Next"], "observations": []},
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision_call):
                    rep = form_auditor.verify_microbatch_visually(
                        page,
                        [{
                            "element_id": 1,
                            "action_name": "TEXT_FILL",
                            "field_label": "Date of Birth *",
                            "intended_value": "24/05/1990",
                            "placeholder": "dd/mm/yy",
                            "dom_status": "DONE",
                        }],
                        dummy_client,
                        vision_model="mock-vl",
                    )
                assert rep and rep["items"][0]["status"] == "unconfirmed"
                assert "dd/mm/yy" in seen_vision_prompts[0], seen_vision_prompts[0]
                assert "VALUE/FORMAT MISMATCH" in seen_vision_prompts[0], seen_vision_prompts[0]

                # 2) Проверяем, что ReAct-цикл пробрасывает Vision note на следующий шаг и исправляет дату
                page.set_content(html)
                step_counter = [0]

                def fake_react(client, model, messages, **kwargs):
                    step_counter[0] += 1
                    seen_react_user_prompts.append(messages[1]["content"])
                    cur, _, _, _ = universal_agent.extract_semantic_state(page)
                    dob = next(e for e in cur if e.get("domKey") == "dob")
                    sub = next(e for e in cur if e.get("type") == "submit")
                    if step_counter[0] == 1:
                        return _make_llm_response({"thought": "Fill DOB", "action": "fill", "element_id": dob["id"], "value": "24/05/1990"})
                    if step_counter[0] == 2:
                        return _make_llm_response({"thought": "Fix DOB to dd/mm/yy", "action": "fill", "element_id": dob["id"], "value": "24/05/90"})
                    return _make_llm_response({"thought": "Submit", "action": "click", "element_id": sub["id"], "is_advancing": True, "is_final_submit": True})

                def fake_vis_checkpoint(pg, exec_items, *args, **kwargs):
                    it = exec_items[0]
                    if it.get("intended_value") == "24/05/1990":
                        return {
                            "page_state": "form",
                            "items": [{
                                "element_id": it["element_id"],
                                "action": "TEXT_FILL",
                                "field": "Date of Birth *",
                                "status": "unconfirmed",
                                "note": "Неверный формат даты: нужен dd/mm/yy",
                            }],
                            "form_scan": {"unfilled_fields": [], "visible_buttons": ["Next"], "observations": []},
                        }
                    return {
                        "page_state": "form",
                        "items": [{
                            "element_id": it["element_id"],
                            "action": "TEXT_FILL",
                            "field": "Date of Birth *",
                            "status": "confirmed",
                            "note": "Дата 24/05/90 введена",
                        }],
                        "form_scan": {"unfilled_fields": [], "visible_buttons": ["Next"], "observations": []},
                    }

                def fake_proof(client, model_name, pg, vision_model="mock"):
                    done = pg.evaluate("() => document.getElementById('ok').style.display === 'block'")
                    return SimpleNamespace(
                        is_confirmed=bool(done),
                        proof_quote="Application submitted" if done else "none",
                        audit_reason="OK" if done else "still on form",
                        is_captcha=False,
                        has_validation_errors=not done,
                        is_pending=False,
                    )

                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react), \
                     patch("agents.universal_agent.verify_microbatch_visually", side_effect=fake_vis_checkpoint), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", side_effect=fake_proof), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, _ = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        vacancy_title="Senior Software Engineer",
                        company="Emirates",
                        max_steps=6,
                        lang="en",
                    )
                assert ok is True
                assert "Неверный формат даты: нужен dd/mm/yy" in seen_react_user_prompts[1], seen_react_user_prompts[1]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_vision_checkpoint_passes_placeholder_and_surfaces_unconfirmed_note")


def test_phone_separate_prefix_detection_and_duplicate_dial_code_stripping():
    """
    Проверяет распознавание и дедупликацию кода страны телефона:
    1) Greenhouse-подобная глубокая структура (<fieldset class="phone-input"> -> .phone-input__country ->
       React-Select #country + .phone-input__phone -> .iti -> #phone):
       - ещё ДО заполнения #country получает isPhonePrefix=True ([PHONE_COUNTRY_PREFIX]),
         а #phone получает hasSeparatePhonePrefix=True ([PHONE_LOCAL_ONLY]);
       - при вводе '+84833018523', когда виджет авто-ставит '+84' в #country и оставляет '+84 833 018 523'
         в #phone, execute_text_fill автоматически снимает дубль '+84' (оставляя '833 018 523' и '+84' в Country)
         и возвращает intended_value='833018523'.
    2) Отдельный <select> с выбранным '+84':
       - '+84833018523' -> автоматически обрезается до '833018523' ДО ввода;
       - локальный номер без '+' ('843018523') НЕ обрезается;
       - при несовпадающем коде ('US +1') '+84833018523' НЕ обрезается.
    3) Статический видимый префикс <span>+84</span> рядом с <input type="tel">:
       - распознаётся как hasSeparatePhonePrefix=True, phonePrefixDialCode='+84', снимает '+84 '.
    4) Обычное одиночное поле <input type="tel"> без префикса:
       - '+84833018523' сохраняется целиком.
    5) Rollback-guard: если виджет сбрасывает отдельный код страны при удалении '+84' из инпута,
       execute_text_fill возвращает исходный '+84833018523'.
    """
    html = """
    <html><body>
      <!-- 1. Greenhouse-like deep phone fieldset -->
      <fieldset class="phone-input">
        <legend>Phone</legend>
        <div class="phone-input__country">
          <div class="select">
            <div class="select__container">
              <label for="gh-country">Country*</label>
              <div class="select-shell">
                <div>
                  <div class="select__control">
                    <div class="select__value-container">
                      <div class="select__single-value" id="gh-cc-chip" style="display:none;"></div>
                      <div class="select__input-container">
                        <input id="gh-country" role="combobox" type="text" aria-autocomplete="list" value="" />
                      </div>
                    </div>
                  </div>
                </div>
                <input required tabindex="-1" aria-hidden="true" class="remix-requiredInput" value="" />
              </div>
            </div>
          </div>
        </div>
        <div class="phone-input__phone">
          <div class="text-input-wrapper">
            <div class="input-wrapper">
              <label for="gh-phone">Phone*</label>
              <div class="iti">
                <input id="gh-phone" type="tel" required value="" />
              </div>
            </div>
          </div>
        </div>
      </fieldset>

      <!-- 2. Native <select> + <input type="tel"> -->
      <div class="flex gap-2" id="sel-wrap" style="margin-top:16px;">
        <select id="sel-cc" aria-label="Phone country code">
          <option value="+84" selected>VN +84</option>
          <option value="+1">US +1</option>
        </select>
        <input id="sel-phone" type="tel" aria-label="Mobile phone" />
      </div>

      <!-- 3. Static addon prefix <span>+84</span> -->
      <div class="input-group" id="static-wrap" style="margin-top:16px;">
        <span class="addon">+84</span>
        <input id="static-phone" type="tel" aria-label="Static prefix phone" />
      </div>

      <!-- 4. Standalone phone without any prefix -->
      <div id="solo-wrap" style="margin-top:16px;">
        <label for="solo-phone">Direct phone</label>
        <input id="solo-phone" type="tel" />
      </div>

      <!-- 5. Widget that clears prefix if '+' is absent -->
      <div class="phone-input" id="rollback-wrap" style="margin-top:16px;">
        <span class="dial-code-chip" id="rb-chip">+84</span>
        <input id="rb-phone" type="tel" aria-label="Strict prefix phone" />
      </div>

      <script>
        const ghPhone = document.getElementById('gh-phone');
        const ghChip = document.getElementById('gh-cc-chip');
        ghPhone.addEventListener('input', () => {
          const v = ghPhone.value.trim();
          if (v.startsWith('+84')) {
            ghChip.textContent = '+84';
            ghChip.style.display = 'block';
            const rest = v.slice(3).replace(/\\D/g, '');
            if (rest.length === 9) {
              ghPhone.value = '+84 ' + rest.slice(0,3) + ' ' + rest.slice(3,6) + ' ' + rest.slice(6);
            }
          } else {
            const d = v.replace(/\\D/g, '');
            if (d.length === 9) {
              ghPhone.value = d.slice(0,3) + ' ' + d.slice(3,6) + ' ' + d.slice(6);
            }
          }
        });

        const rbPhone = document.getElementById('rb-phone');
        const rbChip = document.getElementById('rb-chip');
        rbPhone.addEventListener('input', () => {
          if (rbPhone.value.trim().startsWith('+84')) {
            rbChip.textContent = '+84';
            rbChip.style.display = 'inline';
          } else {
            rbChip.textContent = '';
            rbChip.style.display = 'none';
          }
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1100, "height": 900})
            page.set_content(html)
            els, fmap, _, _ = universal_agent.extract_semantic_state(page)
            formatted = universal_agent.format_elements_for_llm(els)

            # 1) Greenhouse: before filling
            gh_c = next(e for e in els if e.get("domKey") == "gh-country")
            gh_p = next(e for e in els if e.get("domKey") == "gh-phone")
            assert gh_c.get("isPhonePrefix") is True, gh_c
            assert gh_p.get("hasSeparatePhonePrefix") is True, gh_p
            assert gh_p.get("phonePrefixDialCode") == "", gh_p
            assert "[PHONE_COUNTRY_PREFIX" in formatted
            assert "[PHONE_LOCAL_ONLY:" in formatted

            # Greenhouse post-fill dedup: Country empty -> fill '+84833018523' -> Country='+84', Phone='833 018 523'
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                gh_loc = fmap[gh_p["id"]].locator(f'[data-agent-id="{gh_p["id"]}"]').first
                res_gh = ats_action_skills.execute_text_fill(
                    page, fmap[gh_p["id"]], gh_loc, gh_p["id"], gh_p, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS,
                    url="https://job-boards.greenhouse.io/incode/jobs/6222591004",
                )
            assert res_gh.ok and res_gh.intended_value == "833018523", res_gh
            assert page.locator("#gh-cc-chip").inner_text().strip() == "+84"
            assert page.locator("#gh-phone").input_value() == "833 018 523"

            # Re-extract after fill: phonePrefixDialCode == '+84'
            els_after, _, _, _ = universal_agent.extract_semantic_state(page)
            gh_p2 = next(e for e in els_after if e.get("domKey") == "gh-phone")
            assert gh_p2.get("phonePrefixDialCode") == "+84", gh_p2
            assert "country code '+84' is already" in universal_agent.format_elements_for_llm([gh_p2])

            # 2) Native <select> (+84 selected): pre-fill strips '+84', keeps local '843018523', skips mismatch '+1'
            els, fmap, _, _ = universal_agent.extract_semantic_state(page)
            sel_p = next(e for e in els if e.get("domKey") == "sel-phone")
            assert sel_p.get("hasSeparatePhonePrefix") is True and sel_p.get("phonePrefixDialCode") == "+84", sel_p
            sel_loc = fmap[sel_p["id"]].locator(f'[data-agent-id="{sel_p["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                r_sel = ats_action_skills.execute_text_fill(
                    page, fmap[sel_p["id"]], sel_loc, sel_p["id"], sel_p, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
                assert r_sel.ok and r_sel.intended_value == "833018523", r_sel
                assert page.locator("#sel-phone").input_value() == "833018523"

                # Local number starting with '84' WITHOUT '+' must NOT be stripped
                r_local84 = ats_action_skills.execute_text_fill(
                    page, fmap[sel_p["id"]], sel_loc, sel_p["id"], sel_p, "843018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
                assert r_local84.ok and r_local84.intended_value == "843018523", r_local84
                assert page.locator("#sel-phone").input_value() == "843018523"

                # Mismatched country code (+1 selected, +84 passed) must NOT be stripped
                page.locator("#sel-cc").select_option("+1")
                r_mismatch = ats_action_skills.execute_text_fill(
                    page, fmap[sel_p["id"]], sel_loc, sel_p["id"], sel_p, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
                assert r_mismatch.ok and r_mismatch.intended_value == "+84833018523", r_mismatch
                assert page.locator("#sel-phone").input_value() == "+84833018523"

            # 3) Static addon <span>+84</span>
            st_p = next(e for e in els if e.get("domKey") == "static-phone")
            assert st_p.get("hasSeparatePhonePrefix") is True and st_p.get("phonePrefixDialCode") == "+84", st_p
            st_loc = fmap[st_p["id"]].locator(f'[data-agent-id="{st_p["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                r_st = ats_action_skills.execute_text_fill(
                    page, fmap[st_p["id"]], st_loc, st_p["id"], st_p, "+84 833 018 523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
            assert r_st.ok and r_st.intended_value == "833 018 523", r_st
            assert page.locator("#static-phone").input_value() == "833 018 523"

            # 4) Standalone phone without prefix -> keeps '+84833018523' untouched
            solo_p = next(e for e in els if e.get("domKey") == "solo-phone")
            assert solo_p.get("hasSeparatePhonePrefix") is False and solo_p.get("phonePrefixDialCode") == "", solo_p
            solo_loc = fmap[solo_p["id"]].locator(f'[data-agent-id="{solo_p["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                r_solo = ats_action_skills.execute_text_fill(
                    page, fmap[solo_p["id"]], solo_loc, solo_p["id"], solo_p, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
            assert r_solo.ok and r_solo.intended_value == "+84833018523", r_solo
            assert page.locator("#solo-phone").input_value() == "+84833018523"

            # 5) Rollback guard when stripping '+84' clears the paired dial-code chip
            rb_p = next(e for e in els if e.get("domKey") == "rb-phone")
            rb_loc = fmap[rb_p["id"]].locator(f'[data-agent-id="{rb_p["id"]}"]').first
            with patch.object(db, "record_action_strategy_outcome"), \
                 patch.object(db, "get_preferred_strategies_for_domain", return_value=["S1_playwright_fill"]):
                r_rb = ats_action_skills.execute_text_fill(
                    page, fmap[rb_p["id"]], rb_loc, rb_p["id"], rb_p, "+84833018523",
                    find_el_js=universal_agent._FIND_AGENT_EL_JS, url="https://example.test/apply",
                )
            assert r_rb.ok and r_rb.intended_value == "+84833018523", r_rb
            assert page.locator("#rb-phone").input_value() == "+84833018523"
            assert page.locator("#rb-chip").inner_text().strip() == "+84"
        finally:
            browser.close()
    print("✓ test_phone_separate_prefix_detection_and_duplicate_dial_code_stripping")


def test_hidden_file_input_display_none_chip_confirmed_near_widget():
    """
    Паттерн Phenom/Clarivate: <input type="file"> скрыт через display:none (getBoundingClientRect = 0x0),
    кнопка 'Upload Resume' справа (x≈713, y≈431), а чип загруженного файла появляется слева ниже (x≈84, y≈534).
    Проверяем:
    1) _capture_file_input_rect поднимается до видимого виджета-родителя (не возвращает {0,0});
    2) execute_upload_cv подтверждает прикрепление с S1_set_input_files (DOM_CHANGED), не падая в ложный 'far';
    3) в SQLite телеметрии записывается success_count=1, fail_count=0.
    """
    pdf_path = _make_pdf_tmpfile()
    tmp_db = _patched_temp_db()
    html = """
    <html><body style="margin:0; padding:0;">
      <div style="height:400px;"></div>
      <div id="upload-card" style="position:relative; width:900px; height:180px;">
        <div style="position:absolute; left:713px; top:31px; width:135px; height:39px;">
          <button type="button" id="upload-btn" style="width:135px; height:39px;">Upload Resume</button>
          <input type="file" id="cv-file" data-agent-id="18" style="display:none;" />
        </div>
        <div id="chip-slot" style="position:absolute; left:84px; top:134px;"></div>
      </div>
      <script>
        document.getElementById('cv-file').addEventListener('change', (e) => {
          const f = e.target.files && e.target.files[0];
          if (f) {
            const chip = document.createElement('span');
            chip.textContent = f.name;
            document.getElementById('chip-slot').innerHTML = '';
            document.getElementById('chip-slot').appendChild(chip);
          }
        });
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            with patch.object(db, "DB_PATH", tmp_db):
                db.init_db()
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_content(html)
                loc = page.locator("#cv-file")
                anchor = ats_action_skills._capture_file_input_rect(loc)
                assert anchor is not None and anchor["y"] >= 400, f"Ожидали видимые координаты родителя, получили {anchor}"
                assert anchor["x"] >= 700, anchor

                res = ats_action_skills.execute_upload_cv(
                    page,
                    page.main_frame,
                    loc,
                    18,
                    {"id": 18, "tag": "input", "type": "file", "label": "Upload Resume", "y": anchor["y"]},
                    pdf_path,
                    url="https://careers.test-phenom.example/apply",
                )
                assert res.ok and res.status == "DOM_CHANGED", res
                assert res.strategy_id == "S1_set_input_files", res

                with db.get_connection() as conn:
                    rows = conn.execute(
                        "SELECT strategy_id, success_count, fail_count FROM ats_action_telemetry WHERE domain = 'careers.test-phenom.example'"
                    ).fetchall()
                assert len(rows) == 1 and rows[0]["strategy_id"] == "S1_set_input_files", [dict(r) for r in rows]
                assert rows[0]["success_count"] == 1 and rows[0]["fail_count"] == 0, [dict(r) for r in rows]
        finally:
            browser.close()
    for path in (pdf_path, tmp_db):
        if os.path.exists(path):
            os.remove(path)
    print("✓ test_hidden_file_input_display_none_chip_confirmed_near_widget")


def test_single_upload_triggers_vision_checkpoint_on_dom_fail_and_rehabilitates_telemetry():
    """
    Сквозной тест: одиночный action='upload' получает от execute_upload_cv FAILED_RETRYABLE,
    но Vision Checkpoint всё равно вызывается (симметрия с BATCH_FILL), подтверждает загрузку
    файла, переводит шаг в успех и реабилитирует стратегию в ats_action_telemetry.
    """
    pdf_path = _make_pdf_tmpfile()
    tmp_db = _patched_temp_db()
    html = """
    <html><body>
      <form id="f">
        <label for="cv">Upload Resume*</label>
        <input id="cv" type="file" />
        <button id="sub" type="submit">Submit</button>
      </form>
      <script>
        document.getElementById('f').addEventListener('submit', (e) => {
          e.preventDefault();
          document.body.innerHTML = '<h1>Thank you for applying!</h1>';
        });
      </script>
    </body></html>
    """
    dec_idx = {"i": 0}

    def _fake_chat(**kwargs):
        prompt_txt = kwargs["messages"][1]["content"]
        ids = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt_txt, flags=re.M)]
        file_id = ids[0]
        sub_id = ids[-1]
        i = dec_idx["i"]
        dec_idx["i"] += 1
        if i == 0:
            dec = {"thought": "Upload CV", "action": "upload", "element_id": file_id, "value": pdf_path, "is_advancing": False, "is_final_submit": False}
        else:
            dec = {"thought": "Submit", "action": "click", "element_id": sub_id, "value": "", "is_advancing": True, "is_final_submit": True}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(dec)))]
        )

    vision_calls = []

    def _fake_vision(page, executed_items, *args, **kwargs):
        vision_calls.append(list(executed_items))
        return {
            "page_state": "form",
            "items": [{"element_id": executed_items[0]["element_id"], "status": "confirmed", "note": "CV_en.pdf visible"}],
            "checkbox_groups": [],
            "form_scan": {"unfilled_fields": [], "visible_buttons": ["Submit"], "observations": ["CV uploaded"]},
        }

    def _fake_upload_fail(active_page, target_frame, loc, eid, target_el, upload_path, url="", session_failed_strategies=None):
        db.record_action_strategy_outcome(url or "https://test-single-vis.example/apply", "UPLOAD_CV", "S1_set_input_files", success=False, error_text="dom chip miss")
        return ats_action_skills.ActionResult(
            status="FAILED_RETRYABLE",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label="Upload Resume*",
            intended_value=upload_path,
            strategy_id="S1_set_input_files",
            detail="DOM НЕ подтвердил прикрепление",
            dom_changed=False,
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            with patch.object(db, "DB_PATH", tmp_db):
                db.init_db()
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route("https://test-single-vis.example/apply", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
                page.goto("https://test-single-vis.example/apply")
                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch.object(universal_agent, "safe_chat_completion", side_effect=_fake_chat), \
                     patch.object(universal_agent, "verify_microbatch_visually", side_effect=_fake_vision), \
                     patch.object(universal_agent, "execute_upload_cv", side_effect=_fake_upload_fail), \
                     patch.object(universal_agent, "verify_submission_with_neural_proof", return_value=(True, "Thank you for applying!", "ok")), \
                     patch.object(universal_agent, "_finalize_playbook_learning", return_value=None):
                    ok, msg = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"name_en": "Aleksandr Lindemann", "email": "a@b.c"},
                        cover_letter="Hello",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Engineer",
                        company="TestCo",
                        max_steps=4,
                        dry_run=False,
                        lang="en",
                    )
                assert ok, msg
                assert len(vision_calls) == 1, f"Vision Checkpoint не вызвался для одиночного UPLOAD при DOM fail: {vision_calls}"
                assert vision_calls[0][0]["action_name"] == "UPLOAD_CV", vision_calls
                with db.get_connection() as conn:
                    row = conn.execute(
                        "SELECT success_count, fail_count FROM ats_action_telemetry WHERE domain = 'test-single-vis.example' AND action_name = 'UPLOAD_CV' AND strategy_id = 'S1_set_input_files'"
                    ).fetchone()
                assert row is not None and row["success_count"] == 1, dict(row) if row else None
        finally:
            browser.close()
    for path in (pdf_path, tmp_db):
        if os.path.exists(path):
            os.remove(path)
    print("✓ test_single_upload_triggers_vision_checkpoint_on_dom_fail_and_rehabilitates_telemetry")


def test_stagnation_after_advancing_click_calls_visual_advisor_not_blind_submit():
    """
    Сквозной тест: кнопка Next Step ENABLED и DOM-ошибок нет, но 2 клика подряд по Next Step
    (is_advancing=True, is_final_submit=False) не продвинули форму. На шаге 3 должен вызваться
    advise_stuck_agent_visually(), а не слепая подсказка 'Click IMMEDIATELY!'.
    """
    html = """
    <html><body>
      <form id="f">
        <label for="name">Name</label>
        <input id="name" type="text" value="Aleksandr" />
        <button id="next-btn" type="button">Next Step</button>
      </form>
    </body></html>
    """
    prompts_seen = []
    dec_idx = {"i": 0}

    def _fake_chat(**kwargs):
        prompt_txt = kwargs["messages"][1]["content"]
        prompts_seen.append(prompt_txt)
        ids = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt_txt, flags=re.M)]
        next_id = ids[-1]
        i = dec_idx["i"]
        dec_idx["i"] += 1
        if i < 2:
            dec = {"thought": f"Advance {i + 1}", "action": "click", "element_id": next_id, "value": "", "is_advancing": True, "is_final_submit": False}
        else:
            dec = {"thought": "Abort after advisor", "action": "abort", "element_id": None, "value": "", "is_advancing": False, "is_final_submit": False}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(dec)))]
        )

    advisor_calls = []

    def _fake_advisor(*args, **kwargs):
        advisor_calls.append(kwargs.get("dom_state_summary", ""))
        return "Upload Resume section is empty and blocks Next Step"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html)
            dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
            with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                 patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                 patch("agents.universal_agent.wait_for_page_hydration"), \
                 patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                 patch.object(universal_agent, "safe_chat_completion", side_effect=_fake_chat), \
                 patch.object(universal_agent, "advise_stuck_agent_visually", side_effect=_fake_advisor), \
                 patch.object(universal_agent, "_finalize_playbook_learning", return_value=None):
                universal_agent.run_universal_react_agent(
                    page=page,
                    candidate_cfg={"name_en": "Aleksandr Lindemann", "email": "a@b.c"},
                    cover_letter="Hello",
                    pdf_path="",
                    qa_cfg={},
                    vacancy_title="Engineer",
                    company="TestCo",
                    max_steps=4,
                    dry_run=False,
                    lang="en",
                )
            assert len(advisor_calls) == 1, f"Ожидали 1 вызов Visual Advisor на шаге 3, получили {len(advisor_calls)}"
            assert len(prompts_seen) >= 3
            assert "ALL REQUIRED FIELDS FILLED & SUBMIT BUTTON ENABLED" not in prompts_seen[2]
            assert "Upload Resume section is empty" in prompts_seen[2]
        finally:
            browser.close()
    print("✓ test_stagnation_after_advancing_click_calls_visual_advisor_not_blind_submit")


def test_microbatch_stops_on_dynamic_country_dom_rebuild():
    """
    Паттерн динамического перестроения формы (Clarivate Country: Serbia -> Vietnam):
    агент планирует BATCH_FILL [Country=Vietnam, Serbian-Given-Name, Serbian-Postal],
    но выбор Vietnam удаляет сербские поля и создаёт вьетнамские. Микро-батч обязан
    остановиться барьером после Country, не пытаясь заполнять удалённые поля.
    """
    html = """
    <html><body>
      <form id="f">
        <label for="country">Country*</label>
        <select id="country" required>
          <option value="RS" selected>Serbia</option>
          <option value="VN">Vietnam</option>
        </select>
        <div id="dyn">
          <label for="rs-first">Given Name - Latin Script*</label>
          <input id="rs-first" type="text" required />
          <label for="rs-zip">Postal Code*</label>
          <input id="rs-zip" type="text" required />
        </div>
        <button id="sub" type="submit">Submit</button>
      </form>
      <script>
        document.getElementById('country').addEventListener('change', (e) => {
          if (e.target.value === 'VN') {
            document.getElementById('dyn').innerHTML = `
              <label for="vn-last">Last Name*</label>
              <input id="vn-last" type="text" required />
            `;
          }
        });
        document.getElementById('f').addEventListener('submit', (e) => {
          e.preventDefault();
          document.body.innerHTML = '<h1>Application submitted</h1>';
        });
      </script>
    </body></html>
    """
    dec_idx = {"i": 0}
    vision_batches = []

    def _fake_chat(**kwargs):
        prompt_txt = kwargs["messages"][1]["content"]
        ids = [int(m) for m in re.findall(r"^\[(\d+)\]", prompt_txt, flags=re.M)]
        i = dec_idx["i"]
        dec_idx["i"] += 1
        if i == 0:
            dec = {
                "thought": "Select Vietnam and fill fields",
                "action": "batch_fill",
                "fields": [
                    {"element_id": ids[0], "action": "select", "value": "Vietnam"},
                    {"element_id": ids[1], "action": "fill", "value": "Aleksandr"},
                    {"element_id": ids[2], "action": "fill", "value": "550000"},
                ],
            }
        elif i == 1:
            dec = {
                "thought": "Fill rebuilt Vietnam Last Name",
                "action": "batch_fill",
                "fields": [{"element_id": ids[1], "action": "fill", "value": "Lindemann"}],
            }
        else:
            dec = {"thought": "Submit", "action": "click", "element_id": ids[-1], "value": "", "is_advancing": True, "is_final_submit": True}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(dec)))]
        )

    def _fake_vision(page, executed_items, *args, **kwargs):
        vision_batches.append([x["action_name"] for x in executed_items])
        return {
            "page_state": "form",
            "items": [{"element_id": x["element_id"], "status": "confirmed", "note": "ok"} for x in executed_items],
            "checkbox_groups": [],
            "form_scan": {"unfilled_fields": [], "visible_buttons": ["Submit"], "observations": []},
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_content(html)
            dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
            with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                 patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                 patch("agents.universal_agent.wait_for_page_hydration"), \
                 patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                 patch.object(universal_agent, "safe_chat_completion", side_effect=_fake_chat), \
                 patch.object(universal_agent, "verify_microbatch_visually", side_effect=_fake_vision), \
                 patch.object(universal_agent, "verify_submission_with_neural_proof", return_value=(True, "Application submitted", "ok")), \
                 patch.object(universal_agent, "_finalize_playbook_learning", return_value=None):
                ok, msg = universal_agent.run_universal_react_agent(
                    page=page,
                    candidate_cfg={"name_en": "Aleksandr Lindemann", "email": "a@b.c"},
                    cover_letter="Hello",
                    pdf_path="",
                    qa_cfg={},
                    vacancy_title="Engineer",
                    company="TestCo",
                    max_steps=5,
                    dry_run=False,
                    lang="en",
                )
            assert ok, msg
            assert vision_batches[0] == ["DROPDOWN_PICK"], f"Батч должен был остановиться после Country rebuild, но выполнил: {vision_batches[0]}"
            assert vision_batches[1] == ["TEXT_FILL"], vision_batches
        finally:
            browser.close()
    print("✓ test_microbatch_stops_on_dynamic_country_dom_rebuild")


if __name__ == "__main__":
    test_action_telemetry_sqlite_ranking()
    test_greenhouse_react_select_chip_and_keyboard_strategy()
    test_microbatch_limit_vision_checkpoint_and_form_disappearance_confirmation()
    test_safe_blur_phone_formatting_and_greenhouse_phone_prefix_extraction()
    test_vision_confirmed_lock_prevents_phone_country_loop()
    test_checkbox_group_clears_html5_valuemissing_when_one_checked()
    test_page_scroll_targets_largest_inner_container_scroller()
    test_scroll_targets_open_dropdown_container_and_keeps_page_fixed()
    test_scroll_scope_page_ignores_open_dropdown()
    test_dropdown_profile_detects_scrollable_long_list_and_searchable_combobox()
    test_modal_dropdown_dismiss_never_presses_bare_escape()
    test_react_select_clear_selections_button_is_filtered()
    test_vision_unconfirmed_forces_alternative_strategy_and_rechecks_vision()
    test_single_unconfirmed_toggle_retriggers_vision_in_react_loop()
    test_zoomed_vision_comparison_before_after_and_unchecked_baseline()
    test_noop_wrapper_strategy_skipped_on_force_retry_checkbox()
    test_react_select_keeps_visibility_and_stable_ids_after_selection()
    test_checkbox_group_microbatch_10_and_vision_completion_tracking()
    test_dropdown_selected_value_and_options_cache_prevents_loop()
    test_compute_focus_clip_clamped_fixed_modal_and_stream_isolation()
    test_audit_submission_captures_top_of_page_when_scrolled_down()
    test_toggle_check_not_reverted_by_synthetic_change_blur()
    test_upload_confirmation_rejects_far_chip_from_neighbor_widget()
    test_upload_confirmation_chip_at_anchor_confirms_after_react_detach_bounded_time()
    test_upload_confirmation_soft_when_files_set_without_chip()
    test_upload_confirmation_negative_when_no_attach_and_no_chip()
    test_execute_upload_cv_greenhouse_like_chip_after_input_clear()
    test_execute_upload_cv_s3_file_chooser_widget()
    test_execute_upload_cv_s4_nearest_input_for_label_target()
    test_upload_confirmation_progress_indicator_extends_deadline_until_chip()
    test_offscreen_honeypot_filtered_and_contenteditable_rich_text_filled()
    test_kv_cache_split_nav_vs_form_and_viewport_span_guard()
    test_vision_checkpoint_crops_empty_bottom_and_skips_zoom_for_plain_text()
    test_phone_refill_not_blocked_by_s0_already_filled_and_native_phone_prefix_detected()
    test_date_placeholder_hint_hidden_file_and_datepicker_dismiss()
    test_select2_async_searching_wait_and_multi_chip_verification()
    test_vision_checkpoint_passes_placeholder_and_surfaces_unconfirmed_note()
    test_phone_separate_prefix_detection_and_duplicate_dial_code_stripping()
    test_hidden_file_input_display_none_chip_confirmed_near_widget()
    test_single_upload_triggers_vision_checkpoint_on_dom_fail_and_rehabilitates_telemetry()
    test_stagnation_after_advancing_click_calls_visual_advisor_not_blind_submit()
    test_microbatch_stops_on_dynamic_country_dom_rebuild()
    print("\n ALL ACTION SKILLS & MICROBATCH TESTS PASSED!")
