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


def test_delayed_vacancy_response_popup_and_hidden_dialog():
    """
    Регрессионный тест инцидента hh:apply_with_letter_in_modal:hh_apply_button_click_fails_to_open_modal:
    - В DOM присутствует скрытый [role="dialog"] до реального попапа;
    - Модалка [data-qa="vacancy-response-popup"] открывается асинхронно (>1.5с после клика);
    - Форма содержит кнопки response-popup-close, add-cover-letter и vacancy-response-submit-popup.
    """
    events = {"reported_errors": [], "submitted": False}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        def handle_route(route):
            if "vacancy/140129656" in route.request.url:
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body="""
                    <html><body>
                      <div role="dialog" style="display:none">Скрытый диалог-портал</div>
                      <main>
                        <h1>Бэкенд-разработчик</h1>
                        <button data-qa="vacancy-response-link-top" onclick="
                          setTimeout(function() {
                            document.getElementById('resp_popup').style.display = 'block';
                          }, 1800);
                        ">Откликнуться</button>
                        <button type="button">Хочу тут работать</button>
                      </main>
                      <div id="resp_popup" data-qa="vacancy-response-popup" style="display:none">
                        <h2>Отклик на вакансию</h2>
                        <form id="RESPONSE_MODAL_FORM_ID" onsubmit="
                          window.__popupSubmitted = true;
                          document.getElementById('resp_popup').style.display = 'none';
                          document.getElementById('applied_badge').style.display = 'block';
                          return false;
                        ">
                          <button type="button" data-qa="response-popup-close">Отмена</button>
                          <button type="button" data-qa="add-cover-letter" onclick="
                            document.getElementById('letter_box').style.display = 'block';
                          ">Добавить сопроводительное</button>
                          <div id="letter_box" style="display:none">
                            <textarea data-qa="vacancy-response-popup-form-letter-input"></textarea>
                          </div>
                          <button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>
                        </form>
                      </div>
                      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
                    </body></html>
                    """,
                )
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.goto("https://hh.ru/vacancy/140129656", wait_until="domcontentloaded")

        def fake_audit(**kwargs):
            submitted = page.evaluate("() => Boolean(window.__popupSubmitted)")
            events["submitted"] = submitted
            if submitted:
                return SimpleNamespace(
                    is_captcha=False,
                    captcha_type="",
                    is_confirmed=True,
                    proof_quote="Вы откликнулись",
                    audit_reason="Отклик подтверждён",
                )
            return SimpleNamespace(
                is_captcha=False,
                captcha_type="",
                is_confirmed=False,
                proof_quote="",
                audit_reason="На скриншоте открыта страница вакансии",
            )

        def fake_report(**kwargs):
            events["reported_errors"].append(kwargs)
            return {"occurrence_count": 1}

        def fake_llm(**kwargs):
            return _make_llm_response(json.dumps({
                "button_id": "__modal_act_btn_3",
                "button_text": "Откликнуться",
                "action_type": "submit",
            }))

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.safe_chat_completion", side_effect=fake_llm), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=fake_report):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Сопроводительное письмо для проверки отложенного открытия попапа HH",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )

        letter_val = page.query_selector('[data-qa="vacancy-response-popup-form-letter-input"]').input_value()
        browser.close()

    assert ok is True, f"Expected delayed popup apply to succeed, got: {ok}, {reason}"
    assert events["submitted"] is True
    assert len(letter_val) >= 20
    assert events["reported_errors"] == []


def test_late_modal_appearing_during_neural_check_recovers():
    """
    Если модалка появилась уже во время fallback-проверки check_submission_with_neural_proof,
    агент не падает с modal_not_opened, а переходит к обработке открытой модалки на следующем шаге.
    """
    events = {"reported_errors": [], "audit_calls": 0}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        def handle_route(route):
            if "vacancy/140124057" in route.request.url:
                route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body="""
                    <html><body>
                      <button data-qa="vacancy-response-link-top">Откликнуться</button>
                      <div id="late_popup" data-qa="vacancy-response-popup" style="display:none">
                        <textarea data-qa="vacancy-response-popup-form-letter-input"></textarea>
                        <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
                          window.__lateSubmitted = true;
                          document.getElementById('late_popup').style.display = 'none';
                        ">Откликнуться</button>
                      </div>
                    </body></html>
                    """,
                )
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.goto("https://hh.ru/vacancy/140124057", wait_until="domcontentloaded")

        def fake_audit(**kwargs):
            events["audit_calls"] += 1
            if events["audit_calls"] == 1:
                # Имитируем позднее открытие модального окна во время Vision-аудита
                page.evaluate("() => { document.getElementById('late_popup').style.display = 'block'; }")
                return SimpleNamespace(
                    is_captcha=False,
                    captcha_type="",
                    is_confirmed=False,
                    proof_quote="",
                    audit_reason="Открыта страница вакансии",
                )
            return SimpleNamespace(
                is_captcha=False,
                captcha_type="",
                is_confirmed=True,
                proof_quote="Вы откликнулись",
                audit_reason="Отклик подтверждён",
            )

        def fake_report(**kwargs):
            events["reported_errors"].append(kwargs)
            return {"occurrence_count": 1}

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply._wait_for_hh_apply_outcome"), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=fake_report):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Сопроводительное письмо для проверки позднего открытия модалки",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )

        submitted = page.evaluate("() => Boolean(window.__lateSubmitted)")
        browser.close()

    assert ok is True, f"Expected late modal recovery to succeed, got: {ok}, {reason}"
    assert submitted is True
    assert events["reported_errors"] == []


def test_resolve_modal_action_button_excludes_resume_card():
    """
    Регрессионный тест инцидента hh:apply_with_letter_in_modal:hh_modal_llm_confirmation_failure:
    1) В Magritte-модалке HH с карточкой резюме, 'Сгенерировать' и 'Отмена' остаётся ровно одна целевая кнопка
       'Откликнуться' — резолвер выбирает её напрямую без лишнего вызова LLM.
    2) При нескольких кнопках отправки ('Откликнуться' + 'Откликнуться без теста') карточка резюме и
       'Сгенерировать' не попадают в кандидаты LLM, а при невалидном button_id фолбэк выбирает type=submit.
    """
    html_single = """
    <html><body>
      <div data-qa="vacancy-response-popup">
        <h2>Отклик на вакансию</h2>
        <div role="button" tabindex="0">
          <div data-qa="resume-title">Senior AI-Native &amp; LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик</div>
          <div>200 000 ₽</div>
        </div>
        <textarea data-qa="vacancy-response-popup-form-letter-input">Сопроводительное письмо кандидата на вакансию</textarea>
        <button type="button" data-qa="generate-cover-letter">Сгенерировать · 1 раз бесплатно</button>
        <button type="button" data-qa="response-popup-close">Отмена</button>
        <button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>
      </div>
    </body></html>
    """
    html_multi = html_single.replace(
        '<button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>',
        '<button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>\n'
        '<button type="button" data-qa="vacancy-response-without-test">Откликнуться без теста</button>',
    )
    captured_prompts = []

    def fake_chat(**kwargs):
        captured_prompts.append(kwargs["messages"][-1]["content"])
        return _make_llm_response(json.dumps({
            "button_id": "__modal_act_btn_99",
            "button_text": "Senior AI-Native",
            "action_type": "submit",
        }))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        page.set_content(html_single)
        modal_single = page.query_selector('[data-qa="vacancy-response-popup"]')
        with patch("search_and_apply.safe_chat_completion", side_effect=fake_chat):
            btn1, act1, txt1 = search_and_apply.resolve_modal_action_button_neural(
                page=page, modal_el=modal_single, client=object(), model_name="test-model",
            )
        assert btn1 is not None and txt1 == "Откликнуться" and act1 == "submit"
        assert len(captured_prompts) == 0, "Expected direct selection when only 1 non-utility submit button remains"

        page.set_content(html_multi)
        modal_multi = page.query_selector('[data-qa="vacancy-response-popup"]')
        with patch("search_and_apply.safe_chat_completion", side_effect=fake_chat):
            btn2, act2, txt2 = search_and_apply.resolve_modal_action_button_neural(
                page=page, modal_el=modal_multi, client=object(), model_name="test-model",
            )
        browser.close()

    assert btn2 is not None
    assert txt2 == "Откликнуться", f"Expected 'Откликнуться', got {txt2!r}"
    assert act2 == "submit"
    assert len(captured_prompts) == 1
    assert "200 000 ₽" not in captured_prompts[0], "Resume card leaked into modal action button candidates!"
    assert "Сгенерировать" not in captured_prompts[0], "generate-cover-letter leaked into candidates!"
    assert "vacancy-response-submit-popup" in captured_prompts[0]


def test_apply_with_letter_in_modal_excludes_non_advancing_button_and_submits():
    """
    Проверяет сквозную цепочку apply_with_letter_in_modal:
    если в шаге 1 нажата не-submit кнопка, модалка остаётся открытой — делается 1 Vision-проверка (не 3),
    кнопка исключается в шаге 2, затем нажимается <button type="submit">Откликнуться</button> и отклик подтверждается.
    """
    events = {"audit_calls": 0, "llm_calls": 0, "reported_errors": []}
    html = """
    <html><body>
      <h1>AI-разработчик</h1>
      <button data-qa="vacancy-response-link-top" onclick="
        document.getElementById('popup').style.display='block';
      ">Откликнуться</button>
      <div id="popup" data-qa="vacancy-response-popup" style="display:none">
        <div role="button" tabindex="0">
          <div data-qa="resume-title">Senior AI-Native &amp; LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик</div>
          <div>200 000 ₽</div>
        </div>
        <textarea data-qa="vacancy-response-popup-form-letter-input">Подробное сопроводительное письмо кандидата</textarea>
        <button type="button" data-qa="helper-btn" onclick="window.__helperClicks = (window.__helperClicks || 0) + 1;">Вспомогательная кнопка</button>
        <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
          window.__submitted = true;
          document.getElementById('popup').style.display='none';
          document.getElementById('applied_badge').style.display='block';
        ">Откликнуться</button>
      </div>
      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)

        def fake_chat(**kwargs):
            events["llm_calls"] += 1
            prompt_txt = kwargs["messages"][-1]["content"]
            if "helper-btn" in prompt_txt:
                return _make_llm_response(json.dumps({
                    "button_id": "__modal_act_btn_2",
                    "button_text": "Вспомогательная кнопка",
                    "action_type": "next_step",
                }))
            return _make_llm_response(json.dumps({
                "button_id": "__modal_act_btn_2",
                "button_text": "Откликнуться",
                "action_type": "submit",
            }))

        def fake_audit(**kwargs):
            events["audit_calls"] += 1
            submitted = page.evaluate("() => Boolean(window.__submitted)")
            if not submitted:
                return SimpleNamespace(
                    is_captcha=False, captcha_type="", is_confirmed=False,
                    proof_quote="None", audit_reason="Модальное окно открыто",
                )
            return SimpleNamespace(
                is_captcha=False, captcha_type="", is_confirmed=True,
                proof_quote="Вы откликнулись", audit_reason="Появился бейдж Вы откликнулись",
            )

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.safe_chat_completion", side_effect=fake_chat), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=lambda **kw: events["reported_errors"].append(kw)):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Подробное сопроводительное письмо кандидата",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )
        helper_clicks = page.evaluate("() => window.__helperClicks || 0")
        submitted = page.evaluate("() => Boolean(window.__submitted)")
        browser.close()

    assert ok is True, f"Expected submit to succeed on step 2, got: {ok}, {reason}"
    assert submitted is True
    assert helper_clicks == 1, f"Non-advancing button should be excluded after step 1, clicks={helper_clicks}"
    assert events["audit_calls"] == 2, f"Expected 1 audit on open modal + 1 after submit, got {events['audit_calls']}"
    assert events["reported_errors"] == []


def test_magritte_split_footer_excludes_generate_cover_letter_and_submits():
    """
    Регрессионный тест: если [data-qa="vacancy-response-popup"] (внутри [role="dialog"]) содержит только
    карточку резюме, textarea письма и кнопку [data-qa="generate-cover-letter"] ('Сгенерировать'),
    а кнопки 'Отмена' и 'Откликнуться' (type=submit) вынесены в футер внешнего диалога,
    _find_visible_hh_modal + resolve_modal_action_button_neural обязаны подняться до внешнего диалога,
    исключить 'Сгенерировать' и нажать 'Откликнуться'.
    """
    events = {"gen_clicks": 0, "submitted": False, "reported_errors": []}
    html = """
    <html><body>
      <h1>AI Agent Engineer</h1>
      <button data-qa="vacancy-response-link-top" onclick="
        document.getElementById('outer_dialog').style.display='block';
      ">Откликнуться</button>
      <div id="outer_dialog" role="dialog" class="magritte-modal-container" style="display:none">
        <div data-qa="vacancy-response-popup">
          <div role="button" tabindex="0">
            <div data-qa="resume-title">Senior AI-Native &amp; LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик</div>
            <div>200 000 ₽</div>
          </div>
          <textarea data-qa="vacancy-response-popup-form-letter-input">Подробное сопроводительное письмо кандидата</textarea>
          <button type="button" data-qa="generate-cover-letter" onclick="window.__genClicks = (window.__genClicks || 0) + 1;">Сгенерировать</button>
        </div>
        <div class="magritte-modal-footer">
          <button type="button" data-qa="response-popup-close">Отмена</button>
          <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
            window.__splitSubmitted = true;
            document.getElementById('outer_dialog').style.display='none';
            document.getElementById('applied_badge').style.display='block';
          ">Откликнуться</button>
        </div>
      </div>
      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)

        def fake_audit(**kwargs):
            submitted = page.evaluate("() => Boolean(window.__splitSubmitted)")
            if submitted:
                return SimpleNamespace(
                    is_captcha=False, captcha_type="", is_confirmed=True,
                    proof_quote="Вы откликнулись", audit_reason="Статус Вы откликнулись виден",
                )
            return SimpleNamespace(
                is_captcha=False, captcha_type="", is_confirmed=False,
                proof_quote="None", audit_reason="Модалка не отправлена",
            )

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=lambda **kw: events["reported_errors"].append(kw)):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Подробное сопроводительное письмо кандидата",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )
        events["gen_clicks"] = page.evaluate("() => window.__genClicks || 0")
        events["submitted"] = page.evaluate("() => Boolean(window.__splitSubmitted)")
        browser.close()

    assert ok is True, f"Expected split-footer HH modal apply to succeed, got: {ok}, {reason}"
    assert events["gen_clicks"] == 0, f"generate-cover-letter must never be clicked, clicks={events['gen_clicks']}"
    assert events["submitted"] is True
    assert events["reported_errors"] == []


def test_post_submit_promo_modal_dismissed_before_visual_audit():
    """
    Регрессионный тест: если после клика 'Откликнуться' HH отправляет заявку и сразу открывает поверх
    промо-окно hh PRO / опрос площадки, dismiss_hh_promo_or_survey_modal (через LLM) закрывает его
    по крестику до audit_submission_visual_proof, и Vision видит бейдж 'Вы откликнулись'.
    """
    events = {"promo_closed": False, "audit_saw_promo": False, "reported_errors": []}
    html = """
    <html><body>
      <h1>AI Agent Engineer</h1>
      <button data-qa="vacancy-response-link-top" onclick="
        document.getElementById('resp_dialog').style.display='block';
      ">Откликнуться</button>
      <div id="resp_dialog" role="dialog" style="display:none;z-index:100;">
        <div data-qa="vacancy-response-popup">
          <textarea data-qa="vacancy-response-popup-form-letter-input">Сопроводительное письмо кандидата для отклика</textarea>
          <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
            document.getElementById('resp_dialog').style.display='none';
            document.getElementById('applied_badge').style.display='block';
            document.getElementById('promo_overlay').style.display='block';
          ">Откликнуться</button>
        </div>
      </div>
      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
      <div id="promo_overlay" data-qa="modal-overlay" style="display:none;position:fixed;inset:0;z-index:999;">
        <div role="dialog" class="magritte-modal-container" style="z-index:1000;width:400px;height:300px;background:#fff;">
          <button type="button" data-qa="modal-close" onclick="
            window.__promoClosed = true;
            document.getElementById('promo_overlay').style.display='none';
          ">×</button>
          <h3>Подключите hh PRO</h3>
          <p>Поднимите резюме в поиске и получите приоритетный отклик</p>
          <button type="button">Попробовать</button>
        </div>
      </div>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)

        def fake_chat(**kwargs):
            txt = kwargs["messages"][-1]["content"]
            if "Классификация модалки" in str(kwargs.get("task_name", "")) or "should_close_promo_or_survey" in txt:
                return _make_llm_response(json.dumps({
                    "should_close_promo_or_survey": True,
                    "reason": "Рекламный баннер подписки hh PRO",
                }))
            return _make_llm_response(json.dumps({
                "button_id": "__modal_act_btn_1",
                "button_text": "Откликнуться",
                "action_type": "submit",
            }))

        def fake_audit(**kwargs):
            promo_visible = page.locator("#promo_overlay").is_visible()
            if promo_visible:
                events["audit_saw_promo"] = True
                return SimpleNamespace(
                    is_captcha=False, captcha_type="", is_confirmed=False,
                    proof_quote="None", audit_reason="Виден рекламный баннер hh PRO",
                )
            return SimpleNamespace(
                is_captcha=False, captcha_type="", is_confirmed=True,
                proof_quote="Вы откликнулись", audit_reason="Бейдж Вы откликнулись открыт",
            )

        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.safe_chat_completion", side_effect=fake_chat), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=lambda **kw: events["reported_errors"].append(kw)):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Сопроводительное письмо кандидата для отклика",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )
        events["promo_closed"] = page.evaluate("() => Boolean(window.__promoClosed)")
        browser.close()

    assert ok is True, f"Expected apply to succeed after closing hh PRO promo, got: {ok}, {reason}"
    assert events["promo_closed"] is True
    assert events["audit_saw_promo"] is False
    assert events["reported_errors"] == []


def test_post_submit_applied_state_tagged_already_applied_succeeds_without_rescue():
    """
    Регрессионный тест инцидента hh:apply_with_letter_in_modal:hh_application_already_submitted_status_mismatch:
    1) После отправки формы в модалке HH закрывает модалку, скрывает 'Откликнуться' и показывает
       'Вы откликнулись' + 'Отклик другим резюме'.
    2) Даже если Vision-модель вернула is_already_applied=True, is_genuinely_submitted=False,
       apply_with_letter_in_modal распознаёт это как подтверждённую отправку с 1-й попытки (без повторов,
       без отчёта об ошибке и без выставления outcome_meta['status']='already_applied').
    3) Если даже Vision не подтвердила отклик после переоткрытия страницы, inspect_hh_vacancy_status
       фиксирует статус 'Уже откликнулись' ('Отклик другим резюме') и возвращает True.
    """
    import vision_inspector

    html = """
    <html><body>
      <h1>Product Builder (AI)</h1>
      <button id="apply_top" data-qa="vacancy-response-link-top" onclick="
        document.getElementById('resp_dialog').style.display='block';
      ">Откликнуться</button>
      <div id="resp_dialog" role="dialog" style="display:none;">
        <div data-qa="vacancy-response-popup">
          <textarea data-qa="vacancy-response-popup-form-letter-input"></textarea>
          <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
            document.getElementById('resp_dialog').style.display='none';
            document.getElementById('apply_top').style.display='none';
            document.getElementById('applied_badge').style.display='block';
            document.getElementById('other_resume_btn').style.display='inline-block';
          ">Откликнуться</button>
        </div>
      </div>
      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
      <button id="other_resume_btn" data-qa="vacancy-response-link-top-again" style="display:none">Отклик другим резюме</button>
    </body></html>
    """
    events = {"vlm_calls": 0, "reported_errors": []}

    def fake_vlm(**kwargs):
        events["vlm_calls"] += 1
        return _make_llm_response(json.dumps({
            "is_genuinely_submitted": False,
            "is_already_applied": True,
            "is_submission_pending": False,
            "is_captcha_active": False,
            "captcha_type": "none",
            "confidence": 10,
            "proof_evidence": "Вы откликнулись",
            "has_validation_errors": False,
            "error_details": "None",
            "reason": "На странице вакансии указан статус 'Вы откликнулись'",
        }))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)

        hh_meta = {}
        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.dismiss_hh_promo_or_survey_modal", return_value=False), \
             patch.object(vision_inspector, "safe_chat_completion", side_effect=fake_vlm), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=lambda **kw: events["reported_errors"].append(kw)):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Сопроводительное письмо кандидата для отклика",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
                outcome_meta=hh_meta,
            )

        # Сценарий 2: модалка закрыта, Vision-аудит ошибочно вернул False/False, но DOM HH в откликнутом состоянии
        events_fallback = {"reported_errors": []}
        page2 = browser.new_page()
        page2.set_content(html)
        no_proof = vision_inspector.SubmissionAuditResult(
            is_confirmed=False, proof_quote="None", audit_reason="Не найдено", is_already_applied=False
        )
        hh_meta_2 = {}
        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.dismiss_hh_promo_or_survey_modal", return_value=False), \
             patch("search_and_apply.audit_submission_visual_proof", return_value=no_proof), \
             patch("search_and_apply.error_reporter.report_failure_incident", side_effect=lambda **kw: events_fallback["reported_errors"].append(kw)):
            ok2, reason2 = search_and_apply.apply_with_letter_in_modal(
                page=page2,
                letter="Сопроводительное письмо кандидата для отклика",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
                outcome_meta=hh_meta_2,
            )
        browser.close()

    assert ok is True, f"Expected post-submit applied state to succeed, got: {ok}, {reason}"
    assert events["vlm_calls"] == 1, f"Expected single audit call without retries, got {events['vlm_calls']}"
    assert hh_meta.get("status") != "already_applied", f"Fresh submit must not be downgraded to already_applied: {hh_meta}"
    assert events["reported_errors"] == []

    assert ok2 is True, f"Expected inspect_hh_vacancy_status fallback to confirm applied state, got: {ok2}, {reason2}"
    assert events_fallback["reported_errors"] == []


def test_magritte_task_radio_group_extracted_and_handled_end_to_end():
    """
    Регрессионный тест опросника HH Magritte:
    1) extract_modal_choice_groups находит [data-qa="task-body"] без .bloko-form-item даже при наличии fieldset.
    2) handle_modal_choices_neural корректно парсит JSON с индексом/списком и кликает radio-вариант.
    3) apply_with_letter_in_modal проходит опросник с radio, где на 1-м вызове LLM скопировала текст Q&A,
       за счёт LLM-ремапа на 1-м шаге без цикла и дубля Self-Healing.
    """
    html = """
    <html><body>
      <h1>Senior Java Developer</h1>
      <button data-qa="vacancy-response-link-top" onclick="
        document.getElementById('resp_dialog').style.display='block';
      ">Откликнуться</button>
      <div id="resp_dialog" role="dialog" style="display:none;">
        <div data-qa="vacancy-response-popup">
          <fieldset>
            <legend>Выберите резюме</legend>
          </fieldset>
          <div data-qa="task-body">
            <div data-qa="task-question">Рассматриваете ли вы очный формат работы на время испытательного срока?</div>
            <label><input type="radio" name="task_format" value="yes"> Да, полностью готов(а) к такому формату</label>
            <label><input type="radio" name="task_format" value="discuss"> Готов(а) обсудить детали на собеседовании</label>
            <label><input type="radio" name="task_format" value="remote"> Нет, рассматриваю только полностью удаленную работу</label>
          </div>
          <textarea data-qa="vacancy-response-popup-form-letter-input"></textarea>
          <button type="submit" data-qa="vacancy-response-submit-popup" onclick="
            const checked = document.querySelector('input[name=task_format]:checked');
            if (!checked) return;
            window.__submittedFormat = checked.value;
            document.getElementById('resp_dialog').style.display='none';
            document.getElementById('applied_badge').style.display='block';
          ">Откликнуться</button>
        </div>
      </div>
      <div id="applied_badge" data-qa="vacancy-response-already-applied" style="display:none">Вы откликнулись</div>
    </body></html>
    """
    llm_calls = {"option_calls": 0, "button_calls": 0}

    def fake_llm_chat(*args, **kwargs):
        prompt = kwargs["messages"][-1]["content"]
        task_name = str(kwargs.get("task_name", ""))
        if task_name in ("answer_screening_option", "Нейровыбор опций модалки") or "Доступные варианты" in prompt or "Варианты ответов" in prompt or "Позиция соискателя" in prompt:
            llm_calls["option_calls"] += 1
            if llm_calls["option_calls"] == 1:
                # Имитируем баг Gemma: копирует длинный ответ из Q&A вместо пункта списка
                return _make_llm_response(
                    "Рассматриваю только удаленный формат работы (Full Remote). "
                    "Если не российская компания то удаленный формат и релокация рассматриваются"
                )
            return _make_llm_response(json.dumps({
                "selected_index": 2,
                "selected_option": "Нет, рассматриваю только полностью удаленную работу",
            }, ensure_ascii=False))
        llm_calls["button_calls"] += 1
        return _make_llm_response(json.dumps({
            "button_id": "__modal_act_btn_1",
            "button_text": "Откликнуться",
            "action_type": "submit",
        }))

    def fake_audit(**kwargs):
        return SimpleNamespace(
            is_captcha=False,
            captcha_type="",
            is_confirmed=True,
            proof_quote="Вы откликнулись",
            audit_reason="Вы откликнулись",
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)

        # Проверяем extract_modal_choice_groups напрямую до отклика
        modal = page.query_selector('[data-qa="vacancy-response-popup"]')
        page.evaluate("document.getElementById('resp_dialog').style.display='block'")
        groups = search_and_apply.extract_modal_choice_groups(modal)
        assert len(groups) == 1, f"Expected 1 Magritte task group, got {groups}"
        assert len(groups[0]["options"]) == 3

        page.evaluate("document.getElementById('resp_dialog').style.display='none'")
        with patch("search_and_apply.check_and_solve_captcha", return_value=True), \
             patch("search_and_apply.update_stream"), \
             patch("search_and_apply.dismiss_hh_promo_or_survey_modal", return_value=False), \
             patch("llm.safe_chat_completion", side_effect=fake_llm_chat), \
             patch("llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("llm.log_question_to_queue"), \
             patch("search_and_apply.safe_chat_completion", side_effect=fake_llm_chat), \
             patch("search_and_apply.audit_submission_visual_proof", side_effect=fake_audit):
            ok, reason = search_and_apply.apply_with_letter_in_modal(
                page=page,
                letter="Сопроводительное письмо кандидата для отклика на вакансию",
                llm_client=object(),
                model_name="test-model",
                resume_text="Senior Java Developer",
                qa_cfg={},
                lang="ru",
                vision_model="test-vision",
            )
        chosen_val = page.evaluate("() => window.__submittedFormat || ''")
        browser.close()

    assert ok is True, f"Expected modal submit to succeed, got: {ok}, {reason}"
    assert chosen_val == "remote", f"Expected remote radio option to be selected and submitted, got: {chosen_val!r}"
    assert llm_calls["option_calls"] == 2, f"Expected 1 initial + 1 remap call, got {llm_calls}"


def test_handle_modal_choices_neural_parses_json_and_remaps_qa_text():
    html = """
    <html><body>
      <div data-qa="modal-container">
        <div data-qa="task-body">
          <div data-qa="task-question">Рассматриваете ли вы очный формат работы на время испытательного срока?</div>
          <div role="radiogroup">
            <div role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true'); window.__picked='yes';">Да, полностью готов</div>
            <div role="radio" aria-checked="false" onclick="this.setAttribute('aria-checked','true'); window.__picked='remote';">Нет, только удаленно</div>
          </div>
        </div>
      </div>
    </body></html>
    """
    calls = {"n": 0}

    def fake_modal_llm(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _make_llm_response(json.dumps({
                "selected_indices": [],
                "selected_options": ["Рассматриваю только удаленный формат работы (Full Remote)"],
            }, ensure_ascii=False))
        return _make_llm_response(json.dumps({
            "selected_index": 1,
            "selected_option": "Нет, только удаленно",
        }, ensure_ascii=False))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        modal = page.query_selector('[data-qa="modal-container"]')
        with patch("search_and_apply.safe_chat_completion", side_effect=fake_modal_llm), \
             patch("llm.safe_chat_completion", side_effect=fake_modal_llm), \
             patch("search_and_apply.auto_learn_and_save_qa_answer", return_value=False):
            ok = search_and_apply.handle_modal_choices_neural(
                page=page,
                modal_el=modal,
                client=object(),
                model_name="test-model",
                lang="ru",
            )
        picked = page.evaluate("() => window.__picked || ''")
        browser.close()

    assert ok is True
    assert picked == "remote"
    assert calls["n"] == 2


if __name__ == "__main__":
    test_extract_modal_choice_groups_ignores_textarea_labels()
    test_resolve_modal_action_button_includes_form_context()
    test_broken_xml_detection_and_recovery()
    test_select_resume_handles_truncated_magritte_titles()
    test_closed_modal_never_clicks_header_search_button()
    test_delayed_vacancy_response_popup_and_hidden_dialog()
    test_late_modal_appearing_during_neural_check_recovers()
    test_resolve_modal_action_button_excludes_resume_card()
    test_apply_with_letter_in_modal_excludes_non_advancing_button_and_submits()
    test_magritte_split_footer_excludes_generate_cover_letter_and_submits()
    test_post_submit_promo_modal_dismissed_before_visual_audit()
    test_post_submit_applied_state_tagged_already_applied_succeeds_without_rescue()
    test_magritte_task_radio_group_extracted_and_handled_end_to_end()
    test_handle_modal_choices_neural_parses_json_and_remaps_qa_text()
    print("✅ All HH modal fix tests passed!")
