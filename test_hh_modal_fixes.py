"""
Tests for HH modal application bug fixes in search_and_apply.py:
1. extract_modal_choice_groups ignores <label> wrappers/labels for <textarea> and text inputs ('Писать тут')
2. resolve_modal_action_button_neural passes filled_questions / cover_letter context to LLM
3. _is_broken_xml_or_empty_page detects <doc/> XML responses and empty /vacancy_response pages
4. apply_with_letter_in_modal recovers cleanly when HH returns <doc/> after form submit
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import search_and_apply


def _make_llm_response(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


def test_extract_modal_choice_groups_ignores_textarea_labels():
    html = """
    <html><body>
      <div data-qa="modal-container">
        <h2>Ответьте на вопросы</h2>
        <div class="bloko-form-item" data-qa="task-body">
          <div data-qa="task-question">Укажите, пожалуйста, ваши зарплатные ожидания</div>
          <label>
            Писать тут
            <textarea name="task_299902779_text" rows="4">От 200 000 руб</textarea>
          </label>
        </div>
        <div class="bloko-form-item" data-qa="task-body">
          <div data-qa="task-question">Предпочитаемый формат работы?</div>
          <label><input type="radio" name="fmt" value="remote"> Удалённо</label>
          <label><input type="radio" name="fmt" value="office"> В офисе</label>
        </div>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        modal = page.query_selector('[data-qa="modal-container"]')
        groups = search_and_apply.extract_modal_choice_groups(modal)
        browser.close()

    assert len(groups) == 1, f"Expected 1 real choice group, got: {groups}"
    assert groups[0]["question"] == "Предпочитаемый формат работы?"
    assert [o["text"] for o in groups[0]["options"]] == ["Удалённо", "В офисе"]


def test_resolve_modal_action_button_includes_form_context():
    html = """
    <html><body>
      <div data-qa="modal-container">
        <textarea name="task_299902779_text">200 000 руб</textarea>
        <textarea data-qa="vacancy-response-popup-form-letter-input">Сопроводительное письмо от кандидата на вакансию</textarea>
        <button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>
        <button type="submit" data-qa="vacancy-response-without-test">Откликнуться без теста</button>
      </div>
    </body></html>
    """
    captured_prompts = []

    def fake_chat(**kwargs):
        msgs = kwargs.get("messages", [])
        captured_prompts.append(msgs[-1]["content"])
        return _make_llm_response(json.dumps({
            "button_id": "__modal_act_btn_1",
            "button_text": "Откликнуться",
            "action_type": "submit",
        }))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        modal = page.query_selector('[data-qa="modal-container"]')
        with patch("search_and_apply.safe_chat_completion", side_effect=fake_chat):
            btn, act, txt = search_and_apply.resolve_modal_action_button_neural(
                page=page,
                modal_el=modal,
                client=object(),
                model_name="test-model",
            )
        browser.close()

    assert btn is not None
    assert txt == "Откликнуться"
    assert act == "submit"
    assert len(captured_prompts) == 1
    assert "Answered questionnaire/form fields: 1" in captured_prompts[0]
    assert "Cover letter filled: True" in captured_prompts[0]


def test_broken_xml_detection_and_recovery():
    calls = {"audit": 0, "apply_visits": 0}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        def handle_route(route):
            url = route.request.url
            if "vacancy/139996234" in url:
                calls["apply_visits"] += 1
                if calls["apply_visits"] == 1:
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="""
                        <html><body>
                          <h1>Технический лидер стрима</h1>
                          <button data-qa="vacancy-response-link-top" onclick="
                            document.getElementById('m').style.display='block';
                          ">Откликнуться</button>
                          <div id="m" data-qa="modal-container" style="display:none">
                            <form action="https://hh.ru/applicant/vacancy_response" method="get">
                              <textarea name="task_299902779_text"></textarea>
                              <button type="submit">Откликнуться</button>
                            </form>
                          </div>
                        </body></html>
                        """,
                    )
                else:
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body="""
                        <html><body>
                          <h1>Технический лидер стрима</h1>
                          <div data-qa="vacancy-response-already-applied">Вы откликнулись</div>
                        </body></html>
                        """,
                    )
            elif "applicant/vacancy_response" in url:
                route.fulfill(
                    status=200,
                    content_type="application/xml; charset=utf-8",
                    body="<doc/>",
                )
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.goto("https://hh.ru/vacancy/139996234", wait_until="domcontentloaded")

        def fake_audit(**kwargs):
            calls["audit"] += 1
            return SimpleNamespace(
                is_captcha=False,
                captcha_type="",
                is_confirmed=True,
                proof_quote="Вы откликнулись",
                audit_reason="На странице отображается статус 'Вы откликнулись'",
            )

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.answer_screening_question", return_value="От 200 000 руб"), \
             patch("search_and_apply.safe_chat_completion", return_value=_make_llm_response(json.dumps({
                 "button_id": "__modal_act_btn_1",
                 "button_text": "Откликнуться",
                 "action_type": "submit",
             }))), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Тестовое сопроводительное письмо для проверки",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )
        browser.close()

    assert ok is True, f"Expected recovery success, got: {ok}, {reason}"
    assert calls["apply_visits"] == 2
    assert calls["audit"] == 1


def test_select_resume_handles_truncated_magritte_titles():
    ru_target = "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик"
    en_target = "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Engineer"

    def make_modal_html(initial_title: str) -> str:
        return f"""
        <html><body>
          <div data-qa="modal-container">
            <button type="button" data-qa="cell" onclick="
              document.getElementById('dd').style.display='block';
            ">
              <div id="cur" data-qa="resume-title">{initial_title}</div>
            </button>
            <div id="dd" style="display:none">
              <div role="option" data-qa="magritte-select-option-1" onclick="
                document.getElementById('cur').innerText = 'Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Engineer';
              ">Senior AI-Native &amp; LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Engineer</div>
              <div role="option" data-qa="magritte-select-option-2" onclick="
                document.getElementById('cur').innerText = 'Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin...\\n200 000 ₽';
              ">Senior AI-Native &amp; LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin...
200 000 ₽</div>
            </div>
          </div>
        </body></html>
        """

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # 1. EN выбран -> нужна RU вакансия -> должен переключить на усечённый RU вариант
        page.set_content(make_modal_html(en_target))
        assert search_and_apply.select_resume_in_modal(page, ru_target) is True
        assert "200 000" in page.query_selector('[data-qa="resume-title"]').inner_text()

        # 2. Усечённый RU выбран -> нужна EN вакансия -> НЕ должен ошибочно считать что EN уже выбран
        page.set_content(make_modal_html("Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin...\n200 000 ₽"))
        assert search_and_apply.select_resume_in_modal(page, en_target) is True
        assert "Engineer" in page.query_selector('[data-qa="resume-title"]').inner_text()

        # 3. Усечённый RU выбран -> нужна RU вакансия -> должен подтвердить RU вариант
        page.set_content(make_modal_html("Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin...\n200 000 ₽"))
        assert search_and_apply.select_resume_in_modal(page, ru_target) is True
        assert "Engineer" not in page.query_selector('[data-qa="resume-title"]').inner_text()

        browser.close()


def test_closed_modal_never_clicks_header_search_button():
    events = {"search_clicked": 0, "reported_errors": []}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        def handle_route(route):
            url = route.request.url
            if "vacancy/140017409" in url:
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body="""
                    <html><body>
                      <header>
                        <form action="/search/vacancy" method="get" onsubmit="window.__searchSubmitted = true; return false;">
                          <input type="checkbox" name="only_remote" />
                          <button type="submit">Поиск</button>
                        </form>
                      </header>
                      <main>
                        <h1>Разработчик клиентской и серверной части</h1>
                        <button data-qa="vacancy-response-link-top" onclick="
                          document.getElementById('m').style.display='block';
                        ">Откликнуться</button>
                        <div id="m" data-qa="modal-container" style="display:none">
                          <textarea data-qa="vacancy-response-popup-form-letter-input"></textarea>
                          <button type="button" onclick="
                            document.getElementById('m').style.display='none';
                          ">Откликнуться</button>
                        </div>
                      </main>
                    </body></html>
                    """,
                )
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.goto("https://hh.ru/vacancy/140017409", wait_until="domcontentloaded")

        def fake_audit(**kwargs):
            return SimpleNamespace(
                is_captcha=False,
                captcha_type="",
                is_confirmed=False,
                proof_quote="",
                audit_reason="На странице отображается активная кнопка «Откликнуться»",
            )

        def fake_report(**kwargs):
            events["reported_errors"].append(kwargs)
            return {"occurrence_count": 1}

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.safe_chat_completion", return_value=_make_llm_response(json.dumps({
                 "button_id": "__modal_act_btn_1",
                 "button_text": "Откликнуться",
                 "action_type": "submit",
             }))), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=fake_report):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Тестовое сопроводительное письмо достаточной длины для формы",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )

        assert ok is False
        assert page.evaluate("() => Boolean(window.__searchSubmitted)") is False
        assert "search/vacancy" not in page.url
        assert len(events["reported_errors"]) == 1
        assert events["reported_errors"][0]["error_code"] == "modal_closed_without_confirmation"
        # Также проверяем напрямую, что при закрытой модалке ни heal, ни neural button не трогают форму поиска
        assert search_and_apply.detect_and_heal_form_errors(page, object(), "m", "", {}) is False
        btn, act, _ = search_and_apply.resolve_modal_action_button_neural(page, modal_el=None, client=object())
        assert btn is None and act == "none"

        browser.close()


if __name__ == "__main__":
    test_extract_modal_choice_groups_ignores_textarea_labels()
    test_resolve_modal_action_button_includes_form_context()
    test_broken_xml_detection_and_recovery()
    test_select_resume_handles_truncated_magritte_titles()
    test_closed_modal_never_clicks_header_search_button()
    print("✅ All HH modal fix tests passed!")
