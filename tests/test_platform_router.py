"""
Tests for unified platform_router.py (URL classification, Option A native profile switching,
mandatory LLM re-scoring, no-ReAct fallback on known platforms, and cycle protection).
Uses mocked Playwright pages/contexts and LLM responses.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import db
from ats import platform_router
from auth.auth_verifier import AuthCheckResult, AuthState


def test_detect_platform_and_profiles():
    assert platform_router.detect_platform("https://hh.ru/vacancy/123456") == "hh"
    assert platform_router.detect_platform("https://spb.hh.ru/vacancy/999?from=share") == "hh"
    assert platform_router.detect_platform("https://hh.kz/vacancy/555") == "hh"
    assert platform_router.detect_platform("https://career.habr.com/vacancies/100014") == "habr"
    assert platform_router.detect_platform("https://habr.com/ru/companies/acme/vacancies/123/") == "habr"
    assert platform_router.detect_platform("https://getmatch.ru/vacancies/42-java-dev") == "getmatch"
    assert platform_router.detect_platform("https://www.linkedin.com/jobs/view/123456789/") == "linkedin"
    assert platform_router.detect_platform("https://hirify.me/vacancies/abc") == "hirify"
    assert platform_router.detect_platform("https://api.hirify.me/go/xyz") == "hirify"
    assert platform_router.detect_platform("https://t.me/recruiter_hr") == "telegram"
    assert platform_router.detect_platform("tg://resolve?domain=recruiter_hr") == "telegram"
    assert platform_router.detect_platform("mailto:jobs@example.com") == "email"
    assert platform_router.detect_platform("https://max.ru/chat/123") == "max"
    assert platform_router.detect_platform("https://boards.greenhouse.io/acme/jobs/123") == "external"

    assert platform_router.get_profile_dir_for_platform("hh").endswith("/browser_data")
    assert platform_router.get_profile_dir_for_platform("habr").endswith("/habr_browser_data")
    assert platform_router.get_profile_dir_for_platform("getmatch").endswith("/getmatch_browser_data")
    assert platform_router.get_profile_dir_for_platform("linkedin").endswith("/linkedin_browser_data")
    assert platform_router.get_profile_dir_for_platform("external").endswith("/ats_browser_data")
    print("✓ test_detect_platform_and_profiles")


def test_detect_platform_classifies_external_forms():
    """Ссылки на анкеты (Google Forms, Яндекс.Формы, Typeform) — отдельный класс 'external_form'."""
    assert platform_router.detect_platform("https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform") == "external_form"
    assert platform_router.detect_platform("https://docs.google.com/forms/d/1abcYzQ/edit") == "external_form"
    assert platform_router.detect_platform("https://forms.gle/9ZxAbCdEf123") == "external_form"
    assert platform_router.detect_platform("https://forms.yandex.ru/u/665f1234abcd/") == "external_form"
    assert platform_router.detect_platform("https://forms.yandex.net/u/665f1234/") == "external_form"
    assert platform_router.detect_platform("https://acme.typeform.com/to/xyz789") == "external_form"
    # Другие документы Google — не анкеты, остаются 'external'
    assert platform_router.detect_platform("https://docs.google.com/spreadsheets/d/1abc/edit") == "external"
    assert platform_router.detect_platform("https://docs.google.com/document/d/1abc/edit") == "external"
    # Анкеты сортируются в той же группе, что и внешние ссылки (общий профиль Chromium)
    assert platform_router.get_platform_sort_priority("external_form") == platform_router.get_platform_sort_priority("external")
    assert platform_router.PLATFORM_STAGE_NAMES["external_form"] == "Внешняя анкета"
    print("✓ test_detect_platform_classifies_external_forms")


def test_external_form_dispatch_skips_scoring_and_disables_fit_enforcement():
    """Страница анкеты работодателя: без fit-скоринга, ReAct без enforce_discovered_vacancy_fit."""
    form_page = _make_fake_page(
        "https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform",
        title="Анкета кандидата",
        body_text="Заполните анкету: имя, телефон, ссылка на резюме",
    )

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._rescore_vacancy_on_page") as mock_rescore, \
         patch("core.llm.analyze_vacancy") as mock_score, \
         patch("agents.universal_agent.run_universal_react_agent", return_value=(True, "Анкета заполнена и отправлена")) as mock_react:
        out = platform_router.dispatch_on_open_page(
            page=form_page,
            cfg={"min_fit_score": 7, "cv_files": {"ru": "/tmp/cv_ru.pdf"}},
            vacancy_title="AI Automation Specialist",
            company="Blue White",
            cover_letter="Добрый день!",
            pdf_path="/tmp/cv_ru.pdf",
            score=0,
            lang="ru",
            rescore=True,
            enforce_min_score=True,
        )

    assert out.success and out.status == "applied"
    assert out.platform_key == "external_form"
    assert out.platform_label == "Внешняя анкета"
    mock_rescore.assert_not_called()
    mock_score.assert_not_called()
    assert mock_react.call_args.kwargs["enforce_discovered_vacancy_fit"] is False
    print("✓ test_external_form_dispatch_skips_scoring_and_disables_fit_enforcement")


def _make_fake_page(url: str, title: str = "Java Developer", body_text: str = "Senior Java Kotlin Developer remote"):
    page = MagicMock()
    page.url = url
    page.is_closed.return_value = False
    page.title.return_value = title
    page.content.return_value = f"<html><body><h1>{title}</h1><p>{body_text}</p></body></html>"
    page.inner_text.return_value = body_text

    body_el = MagicMock()
    body_el.inner_text.return_value = body_text
    h1_el = MagicMock()
    h1_el.inner_text.return_value = title

    def query_selector(sel):
        if sel == "h1":
            return h1_el
        if sel == "body":
            return body_el
        return None

    page.query_selector.side_effect = query_selector
    page.context = MagicMock()
    page.context.pages = [page]
    return page


def test_known_platform_auth_required_blocks_react_fallback():
    page = _make_fake_page("https://hh.ru/vacancy/12345")
    login_res = AuthCheckResult(AuthState.LOGIN_REQUIRED, "hh", "Требуется вход на hh.ru")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=login_res), \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react:
        outcome = platform_router.dispatch_on_open_page(
            page=page,
            cfg={"min_fit_score": 7},
            rescore=True,
        )

    assert not outcome.success
    assert outcome.status == "auth_required"
    assert outcome.platform_key == "hh"
    mock_react.assert_not_called()
    print("✓ test_known_platform_auth_required_blocks_react_fallback")


def test_mandatory_rescore_rejects_low_score_even_with_initial_high_score():
    page = _make_fake_page("https://getmatch.ru/vacancies/42-frontend")
    logged_in = AuthCheckResult(AuthState.LOGGED_IN, "getmatch", "OK")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=logged_in), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(MagicMock(), "easy_apply", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 3, "verdict": "Frontend React, не Java", "language": "ru"}), \
         patch("agents.getmatch_agent.submit_getmatch_application_on_page") as mock_gm:
        outcome = platform_router.dispatch_on_open_page(
            page=page,
            cfg={"min_fit_score": 7, "model_name": "qwen/qwen3.5-9b"},
            score=9,
            rescore=True,
            enforce_min_score=True,
        )

    assert not outcome.success
    assert outcome.status == "skipped_low_score"
    assert outcome.score == 3
    mock_gm.assert_not_called()
    print("✓ test_mandatory_rescore_rejects_low_score_even_with_initial_high_score")


def test_llm_error_keeps_pending_status():
    page = _make_fake_page("https://career.habr.com/vacancies/100014")
    logged_in = AuthCheckResult(AuthState.LOGGED_IN, "habr", "OK")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=logged_in), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(MagicMock(), "easy_apply", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"is_error": True, "fit_score": None, "verdict": "LM Studio offline"}), \
         patch("agents.habr_agent.submit_habr_application_on_page") as mock_habr:
        outcome = platform_router.dispatch_on_open_page(
            page=page,
            cfg={"min_fit_score": 7},
            score=8,
            rescore=True,
            enforce_min_score=True,
        )

    assert not outcome.success
    assert outcome.status == "llm_error"
    mock_habr.assert_not_called()
    print("✓ test_llm_error_keeps_pending_status")


def test_known_platform_adapters_called_instead_of_react():
    gm_page = _make_fake_page("https://getmatch.ru/vacancies/99-java")
    gm_auth = AuthCheckResult(AuthState.LOGGED_IN, "getmatch", "OK")
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=gm_auth), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(MagicMock(), "easy_apply", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Strong Java match", "language": "ru", "cover_letter": "Здравствуйте! Очень интересная позиция Java разработчика."}), \
         patch("agents.getmatch_agent.submit_getmatch_application_on_page", return_value=(True, "Подтверждено", "GetMatch")) as mock_gm, \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react:
        out_gm = platform_router.dispatch_on_open_page(page=gm_page, cfg={"min_fit_score": 7}, rescore=True)
    assert out_gm.success and out_gm.status == "applied" and out_gm.platform_key == "getmatch"
    mock_gm.assert_called_once()
    mock_react.assert_not_called()

    hb_page = _make_fake_page("https://career.habr.com/vacancies/777")
    hb_auth = AuthCheckResult(AuthState.LOGGED_IN, "habr", "OK")
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hb_auth), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(MagicMock(), "easy_apply", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 8, "verdict": "Match", "language": "ru", "cover_letter": "Привет! Хочу откликнуться на позицию Senior Java Engineer."}), \
         patch("agents.habr_agent.submit_habr_application_on_page", return_value=(True, "OK", "Хабр Карьера")) as mock_hb, \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react2:
        out_hb = platform_router.dispatch_on_open_page(page=hb_page, cfg={"min_fit_score": 7}, rescore=True)
    assert out_hb.success and out_hb.status == "applied" and out_hb.platform_key == "habr"
    mock_hb.assert_called_once()
    mock_react2.assert_not_called()

    hh_page = _make_fake_page("https://hh.ru/vacancy/888888")
    hh_auth = AuthCheckResult(AuthState.LOGGED_IN, "hh", "OK")
    fake_btn = MagicMock()
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hh_auth), \
         patch("agents.search_and_apply.inspect_hh_vacancy_status", return_value=(True, "Доступна", "OK", fake_btn)), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Great", "language": "en", "cover_letter": "Hello! Applying for Senior Java Engineer role with 8 years experience."}), \
         patch("agents.search_and_apply.apply_with_letter_in_modal", return_value=(True, "Подтверждено")) as mock_hh, \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react3:
        out_hh = platform_router.dispatch_on_open_page(page=hh_page, cfg={"min_fit_score": 7}, rescore=True)
    assert out_hh.success and out_hh.status == "applied" and out_hh.platform_key == "hh"
    mock_hh.assert_called_once()
    assert mock_hh.call_args.kwargs["lang"] == "en"
    assert "Engineer" in mock_hh.call_args.kwargs["target_resume_title"]
    mock_react3.assert_not_called()
    print("✓ test_known_platform_adapters_called_instead_of_react")


def test_redirect_switches_to_native_profile():
    ext_page = _make_fake_page("https://hh.ru/vacancy/555666")
    hh_page = _make_fake_page("https://hh.ru/vacancy/555666")
    ctx_mgr = MagicMock()
    ctx_mgr.streamer = None
    ctx_mgr.get_page_for.side_effect = [
        (MagicMock(), ext_page),
        (MagicMock(), hh_page),
    ]

    with patch("ats.platform_router._check_settled_history", return_value=None), \
         patch("ats.platform_router.browser_resilience.navigate_and_verify", side_effect=[
             (True, ext_page, "ok"),
             (True, hh_page, "ok"),
         ]), \
         patch("ats.platform_router.dispatch_on_open_page", return_value=platform_router.RouteOutcome(
             True, "applied", "hh", "HeadHunter", "OK", final_url="https://hh.ru/vacancy/555666"
         )) as mock_disp:
        out = platform_router.route_and_apply(
            url="https://tracker.example.com/go/123",
            context_manager=ctx_mgr,
            cfg={"min_fit_score": 7},
            rescore=True,
        )

    assert out.success and out.platform_key == "hh"
    assert [c.args[0] for c in ctx_mgr.get_page_for.call_args_list] == ["external", "hh"]
    mock_disp.assert_called_once()
    assert mock_disp.call_args.kwargs["page"] is hh_page
    print("✓ test_redirect_switches_to_native_profile")


def test_settled_history_skips_duplicate():
    with patch.object(db, "get_settled_and_failed_urls", return_value=({"https://hh.ru/vacancy/111222"}, set())), \
         patch.object(db, "get_vacancy_by_url", return_value={"status": "УСПЕШНО ОТПРАВЛЕНО"}):
        ctx_mgr = MagicMock()
        out = platform_router.route_and_apply(
            url="https://spb.hh.ru/vacancy/111222?from=tg",
            context_manager=ctx_mgr,
            skip_if_settled=True,
        )
    assert out.success and out.status == "already_applied"
    ctx_mgr.get_page_for.assert_not_called()
    print("✓ test_settled_history_skips_duplicate")


def test_hirify_clicks_contacts_button_and_routes_extracted_link():
    hirify_page = _make_fake_page("https://hirify.me/jobs/1472964-java-developer", title="Java Developer")
    contacts_btn = MagicMock()
    contacts_btn.is_visible.return_value = True
    contacts_btn.inner_text.return_value = "Контакты"

    def custom_qs(sel):
        if "Контакты" in sel or "Показать контакты" in sel:
            return contacts_btn
        if sel == "h1":
            h1 = MagicMock()
            h1.inner_text.return_value = "Java Developer"
            return h1
        if sel == "body":
            b = MagicMock()
            b.inner_text.return_value = "Java Kotlin Spring Boot backend developer"
            return b
        return None

    hirify_page.query_selector.side_effect = custom_qs
    hirify_page.expect_popup.side_effect = Exception("no popup")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=AuthCheckResult(AuthState.LOGGED_IN, "hirify", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 8, "verdict": "Match", "language": "ru", "cover_letter": "Добрый день! Откликаюсь на Java Developer."}), \
         patch("ats.ats_handler.extract_contacts_from_page", return_value={
             "page_status": "ready_to_apply",
             "telegrams": [],
             "emails": [],
             "external_urls": ["https://boards.greenhouse.io/acme/jobs/123"],
         }), \
         patch("agents.hirify_agent.route_and_dedupe_contacts", return_value=([], [], ["https://boards.greenhouse.io/acme/jobs/123"])), \
         patch("ats.platform_router.route_and_apply", return_value=platform_router.RouteOutcome(
             True, "applied", "external", "External ATS", "Отправлено"
         )) as mock_route:
        out = platform_router.dispatch_on_open_page(
            page=hirify_page,
            cfg={"min_fit_score": 7},
            rescore=True,
            playwright_instance=object(),
        )

    contacts_btn.click.assert_called_once()
    assert out.success and out.status == "applied"
    mock_route.assert_called_once()
    assert mock_route.call_args.kwargs["url"] == "https://boards.greenhouse.io/acme/jobs/123"
    print("✓ test_hirify_clicks_contacts_button_and_routes_extracted_link")


def test_hirify_deferred_mode_enqueues_instead_of_immediate_apply():
    hirify_page = _make_fake_page("https://hirify.me/jobs/1472964-java-developer", title="Java Developer")
    hirify_page.expect_popup.side_effect = Exception("no popup")
    contacts_btn = MagicMock()
    contacts_btn.is_visible.return_value = True
    contacts_btn.inner_text.return_value = "Контакты"

    def custom_qs(sel):
        if "Контакты" in sel or "Показать контакты" in sel:
            return contacts_btn
        if sel == "h1":
            h1 = MagicMock()
            h1.inner_text.return_value = "Java Developer"
            return h1
        if sel == "body":
            b = MagicMock()
            b.inner_text.return_value = "Java Kotlin Spring Boot backend developer"
            return b
        return None

    hirify_page.query_selector.side_effect = custom_qs

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=AuthCheckResult(AuthState.LOGGED_IN, "hirify", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 8, "verdict": "Match", "language": "ru", "cover_letter": "Добрый день! Откликаюсь на Java Developer."}), \
         patch("ats.ats_handler.extract_contacts_from_page", return_value={
             "page_status": "ready_to_apply",
             "telegrams": ["@hr_team"],
             "emails": [],
             "external_urls": ["https://www.rgs.ru/careers/1"],
         }), \
         patch("agents.hirify_agent.route_and_dedupe_contacts", return_value=(["@hr_team"], [], ["https://www.rgs.ru/careers/1"])), \
         patch("core.db.enqueue_multichannel_items", return_value=2) as mock_enq, \
         patch("ats.platform_router.route_and_apply") as mock_route:
        out = platform_router.dispatch_on_open_page(
            page=hirify_page,
            cfg={"min_fit_score": 7},
            rescore=True,
            defer_nested_external=True,
            queue_source="hirify",
            playwright_instance=object(),
        )

    assert out.success and out.status == "routed_to_contacts"
    mock_route.assert_not_called()
    mock_enq.assert_called_once()
    enq_payload = mock_enq.call_args.args[0][0]
    assert enq_payload["telegrams"] == ["@hr_team"]
    assert enq_payload["external_urls"] == ["https://www.rgs.ru/careers/1"]
    print("✓ test_hirify_deferred_mode_enqueues_instead_of_immediate_apply")


def test_habr_and_hh_deferred_external_queues_instead_of_running_react():
    hb_page = _make_fake_page("https://career.habr.com/vacancies/1000163623", title="Senior Java-разработчик")
    hb_auth = AuthCheckResult(AuthState.LOGGED_IN, "habr", "OK")
    ext_btn = MagicMock()
    ext_btn.get_attribute.return_value = "/vacancies/1000163623/external_response"
    hb_page.query_selector.side_effect = lambda sel: (
        ext_btn if "external_response" in sel else _make_fake_page("https://career.habr.com/vacancies/1000163623", "Senior Java-разработчик").query_selector(sel)
    )

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hb_auth), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(ext_btn, "external_apply", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Great", "language": "ru", "cover_letter": "Привет! Откликаюсь на вакансию."}), \
         patch("agents.habr_agent._resolve_habr_external_url", return_value="https://www.rgs.ru/about/career/vacancies/123"), \
         patch("core.db.add_to_multichannel_queue", return_value=1) as mock_add_q, \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react:
        out_hb = platform_router.dispatch_on_open_page(
            page=hb_page,
            cfg={"min_fit_score": 7},
            rescore=True,
            defer_nested_external=True,
            queue_source="telegram",
        )

    assert out_hb.success and out_hb.status == "routed_to_contacts"
    mock_react.assert_not_called()
    mock_add_q.assert_called_once()
    assert mock_add_q.call_args.kwargs["channel_type"] == "ats"
    assert mock_add_q.call_args.kwargs["target"] == "https://www.rgs.ru/about/career/vacancies/123"

    hh_page = _make_fake_page("https://hh.ru/vacancy/777888", title="Senior Java Developer")
    hh_auth = AuthCheckResult(AuthState.LOGGED_IN, "hh", "OK")
    hh_ext_btn = MagicMock()
    hh_ext_btn.get_attribute.return_value = "https://careers.company.io/java"

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hh_auth), \
         patch("agents.search_and_apply.inspect_hh_vacancy_status", return_value=(True, "Внешний ATS", "Отклик через внешний сайт", hh_ext_btn)), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Great", "language": "ru", "cover_letter": "Добрый день!"}), \
         patch("core.db.add_to_multichannel_queue", return_value=1) as mock_add_hh, \
         patch("agents.search_and_apply.apply_with_letter_in_modal") as mock_hh_modal, \
         patch("agents.universal_agent.run_universal_react_agent") as mock_react2:
        out_hh = platform_router.dispatch_on_open_page(
            page=hh_page,
            cfg={"min_fit_score": 7},
            rescore=True,
            defer_nested_external=True,
            queue_source="telegram",
        )

    assert out_hh.success and out_hh.status == "routed_to_contacts"
    mock_hh_modal.assert_not_called()
    mock_react2.assert_not_called()
    mock_add_hh.assert_called_once()
    assert mock_add_hh.call_args.kwargs["target"] == "https://careers.company.io/java"
    print("✓ test_habr_and_hh_deferred_external_queues_instead_of_running_react")


def test_redirect_to_hh_with_403_switches_to_native_profile():
    ext_page_403 = _make_fake_page("https://hh.ru/vacancy/999000")
    hh_page_ok = _make_fake_page("https://hh.ru/vacancy/999000")
    ctx_mgr = MagicMock()
    ctx_mgr.streamer = None
    ctx_mgr.get_page_for.side_effect = [
        (MagicMock(), ext_page_403),
        (MagicMock(), hh_page_ok),
    ]

    with patch("ats.platform_router._check_settled_history", return_value=None), \
         patch("ats.platform_router.browser_resilience.navigate_and_verify", side_effect=[
             (False, ext_page_403, "Страница недоступна (HTTP 403)"),
             (True, hh_page_ok, "ok"),
         ]), \
         patch("ats.platform_router.dispatch_on_open_page", return_value=platform_router.RouteOutcome(
             True, "applied", "hh", "HeadHunter", "Отправлено через HH", final_url="https://hh.ru/vacancy/999000"
         )) as mock_disp:
        out = platform_router.route_and_apply(
            url="https://nsprg.ru/r/240176/1",
            context_manager=ctx_mgr,
            cfg={"min_fit_score": 7},
            rescore=True,
        )

    assert out.success and out.platform_key == "hh"
    assert [c.args[0] for c in ctx_mgr.get_page_for.call_args_list] == ["external", "hh"]
    mock_disp.assert_called_once()
    assert mock_disp.call_args.kwargs["page"] is hh_page_ok
    print("✓ test_redirect_to_hh_with_403_switches_to_native_profile")


def test_mid_react_redirect_hands_off_to_known_platform():
    ext_page = _make_fake_page("https://company.example.com/careers/java")

    def fake_react(*args, **kwargs):
        cb = kwargs.get("on_known_platform_redirect")
        assert cb is not None
        return cb("https://hh.ru/vacancy/321321")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("agents.universal_agent.run_universal_react_agent", side_effect=fake_react), \
         patch("ats.platform_router.route_and_apply", return_value=platform_router.RouteOutcome(
             True, "applied", "hh", "HeadHunter", "Отправлено через HH", final_url="https://hh.ru/vacancy/321321"
         )) as mock_route:
        out = platform_router.dispatch_on_open_page(
            page=ext_page,
            cfg={"min_fit_score": 7},
            score=8,
            rescore=False,
            context_manager=MagicMock(),
        )

    assert out.success and out.platform_key == "hh"
    mock_route.assert_called_once()
    assert mock_route.call_args.kwargs["url"] == "https://hh.ru/vacancy/321321"
    print("✓ test_mid_react_redirect_hands_off_to_known_platform")


def test_archived_habr_vacancy_skips_rescore_and_dismisses_queue_item():
    from ats import ats_handler

    hb_page = _make_fake_page("https://career.habr.com/vacancies/1000167360", title="Senior Java")
    hb_auth = AuthCheckResult(AuthState.LOGGED_IN, "habr", "OK")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hb_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(None, "none", "Вакансия в архиве")), \
         patch("core.llm.analyze_vacancy") as mock_score:
        out = platform_router.dispatch_on_open_page(page=hb_page, cfg={"min_fit_score": 7}, rescore=True)

    assert not out.success and out.status == "skipped_closed"
    mock_score.assert_not_called()

    fake_item = {
        "id": 999,
        "source": "hirify",
        "channel_type": "ats",
        "target": "https://career.habr.com/vacancies/1000167360",
        "vac_url": "https://hirify.me/jobs/123",
        "title": "Senior Java",
        "company": "МТС",
        "score": 8,
        "lang": "ru",
    }
    with patch("core.db.get_pending_queue_items", return_value=[fake_item]), \
         patch("ats.platform_router.BrowserContextManager") as mock_cm, \
         patch("ats.platform_router.route_and_apply", return_value=out), \
         patch("core.db.mark_queue_item_status") as mock_mark, \
         patch("ats.ats_handler.log_application") as mock_log:
        sent = ats_handler._run_ats_queue_internal(
            streamer=MagicMock(),
            playwright_instance=MagicMock(),
            is_headless=True,
            candidate_cfg={},
            qa_cfg={},
            source=None,
        )

    assert sent == 0
    mock_mark.assert_called_once_with(999, "dismissed", out.reason)
    mock_log.assert_called_once()
    assert mock_log.call_args.kwargs["status"] == "В АРХИВЕ"
    mock_cm.return_value.close.assert_called_once()
    print("✓ test_archived_habr_vacancy_skips_rescore_and_dismisses_queue_item")


def test_prescored_external_form_trusts_existing_score():
    bare_form_page = _make_fake_page(
        "https://forms.example.com/apply/java",
        title="Application Form",
        body_text="Full Name Email Resume Upload Cover Letter Submit",
    )

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("core.llm.analyze_vacancy") as mock_score, \
         patch("agents.universal_agent.run_universal_react_agent", return_value=(True, "Форма заполнена и отправлена")) as mock_react:
        out = platform_router.dispatch_on_open_page(
            page=bare_form_page,
            cfg={"min_fit_score": 7, "cv_files": {"en": "/tmp/cv_en.pdf"}, "cover_letters": {"en": "Hello!"}},
            vacancy_title="Senior Java Developer",
            company="Acme",
            cover_letter="Добрый день!",
            pdf_path="/tmp/cv_ru.pdf",
            score=9,
            lang="ru",
            rescore=True,
            enforce_min_score=True,
        )

    assert out.success and out.status == "applied"
    mock_score.assert_not_called()
    mock_react.assert_called_once()
    assert mock_react.call_args.kwargs["lang"] == "en"
    assert mock_react.call_args.kwargs["pdf_path"] == "/tmp/cv_en.pdf"
    print("✓ test_prescored_external_form_trusts_existing_score")


def test_known_platform_layout_failure_rescued_by_react():
    hh_page = _make_fake_page("https://hh.ru/vacancy/654321")
    hh_auth = AuthCheckResult(AuthState.LOGGED_IN, "hh", "OK")
    fake_btn = MagicMock()

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hh_auth), \
         patch("agents.search_and_apply.inspect_hh_vacancy_status", return_value=(True, "Доступна", "OK", fake_btn)), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Great", "language": "ru", "cover_letter": "Добрый день! Откликаюсь на вакансию."}), \
         patch("agents.search_and_apply.apply_with_letter_in_modal", return_value=(False, "Кнопка в модалке изменилась")), \
         patch("core.error_reporter.report_failure_incident") as mock_rep, \
         patch("agents.universal_agent.run_universal_react_agent", return_value=(True, "Отправлено универсальным агентом")) as mock_react:
        out = platform_router.dispatch_on_open_page(
            page=hh_page,
            cfg={"min_fit_score": 7, "use_universal_agent": True},
            rescore=True,
        )

    assert out.success and out.status == "applied"
    assert "[ReAct Rescue]" in out.reason
    mock_react.assert_called_once()
    mock_rep.assert_called_once()
    assert mock_rep.call_args.kwargs["error_code"] == "fast_path_failed_react_rescue"
    print("✓ test_known_platform_layout_failure_rescued_by_react")


def test_navigation_failure_preserves_target_url_over_chrome_error():
    chrome_err_page = _make_fake_page("chrome-error://chromewebdata/")
    ctx_mgr = MagicMock()
    ctx_mgr.streamer = None
    ctx_mgr.get_page_for.return_value = (MagicMock(), chrome_err_page)
    target = "https://yandex.ru/jobs/vacancies/llm_razrabotchik-4887"

    with patch("ats.platform_router._check_settled_history", return_value=None), \
         patch("ats.platform_router.browser_resilience.navigate_and_verify", return_value=(
             False, chrome_err_page, f"Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at {target}"
         )), \
         patch("core.error_reporter.report_failure_incident") as mock_rep:
        out = platform_router.route_and_apply(
            url=target,
            context_manager=ctx_mgr,
            cfg={"min_fit_score": 7},
            rescore=True,
        )

    assert not out.success and out.status == "failed"
    assert out.final_url == target
    assert "chrome-error://" not in out.reason
    assert target in out.reason
    mock_rep.assert_called_once()
    assert mock_rep.call_args.kwargs["url"] == target
    assert mock_rep.call_args.kwargs["source_file"] == "platform_router.py"
    assert mock_rep.call_args.kwargs["function_name"] == "route_and_apply"
    print("✓ test_navigation_failure_preserves_target_url_over_chrome_error")


def test_external_registration_wall_returns_skipped_auth_and_marks_queue():
    from ats import ats_handler

    ext_page = _make_fake_page(
        "https://portal.company.com/apply/login",
        title="Sign in to apply",
        body_text="Please create an account or sign in to submit your application.",
    )

    def fake_react(*args, **kwargs):
        meta = kwargs.get("outcome_meta")
        assert isinstance(meta, dict)
        meta["status"] = "skipped_auth"
        meta["final_url"] = "https://portal.company.com/apply/login"
        return False, "Требуется авторизация/регистрация — пропущено для ручного отклика: Login wall"

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("agents.universal_agent.run_universal_react_agent", side_effect=fake_react), \
         patch("core.error_reporter.report_failure_incident") as mock_rep:
        out = platform_router.dispatch_on_open_page(
            page=ext_page,
            cfg={"min_fit_score": 7},
            vacancy_title="Senior Java Developer",
            company="Company",
            cover_letter="Hello!",
            score=9,
            lang="en",
            rescore=False,
        )

    assert out.success is False
    assert out.status == "skipped_auth"
    mock_rep.assert_not_called()

    fake_item = {
        "id": 777,
        "source": "hirify",
        "channel_type": "ats",
        "target": "https://portal.company.com/apply/login",
        "vac_url": "https://hirify.me/jobs/777",
        "title": "Senior Java Developer",
        "company": "Company",
        "score": 9,
        "lang": "en",
        "cover_letter": "Hello!",
    }
    with patch("core.db.get_pending_queue_items", return_value=[fake_item]), \
         patch("ats.platform_router.BrowserContextManager") as mock_cm, \
         patch("ats.platform_router.route_and_apply", return_value=out), \
         patch("core.db.mark_queue_item_status") as mock_mark, \
         patch("ats.ats_handler.log_application") as mock_log:
        sent = ats_handler._run_ats_queue_internal(
            streamer=MagicMock(),
            playwright_instance=MagicMock(),
            is_headless=True,
            candidate_cfg={},
            qa_cfg={},
            source=None,
        )

    assert sent == 0
    mock_mark.assert_called_once_with(777, "skipped_auth", out.reason)
    mock_log.assert_called_once()
    assert mock_log.call_args.kwargs["status"] == "ПРОПУЩЕНО (Регистрация)"
    mock_cm.return_value.close.assert_called_once()
    print("✓ test_external_registration_wall_returns_skipped_auth_and_marks_queue")


def test_habr_external_registration_wall_skips_react_rescue():
    hb_page = _make_fake_page("https://career.habr.com/vacancies/1000999", title="Java Developer")
    hb_auth = AuthCheckResult(AuthState.LOGGED_IN, "habr", "OK")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=hb_auth), \
         patch("ats.form_auditor.neural_select_job_apply_button", return_value=(MagicMock(), "internal", "OK")), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_vacancy", return_value={"fit_score": 9, "verdict": "Great", "language": "ru", "cover_letter": "Добрый день!"}), \
         patch("agents.habr_agent.submit_habr_application_on_page", return_value=(False, "Требуется регистрация", "skipped_auth")), \
         patch("ats.platform_router.rescue_with_universal_react") as mock_rescue, \
         patch("core.error_reporter.report_failure_incident") as mock_rep:
        out = platform_router.dispatch_on_open_page(page=hb_page, cfg={"min_fit_score": 7}, rescore=True)

    assert out.success is False
    assert out.status == "skipped_auth"
    mock_rescue.assert_not_called()
    mock_rep.assert_not_called()
    print("✓ test_habr_external_registration_wall_skips_react_rescue")


def test_linkedin_post_prescored_keeps_cover_letter_queues_links_and_comments():
    post_url = "https://www.linkedin.com/posts/jessica-z-519531154_were-hiring-7532009594659786752-Y5po/"
    li_page = _make_fake_page(post_url, title="Hiring Java Developer")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")

    editor_el = MagicMock()
    editor_el.is_visible.return_value = True
    editor_el.inner_text.return_value = ""
    submit_el = MagicMock()
    submit_el.is_visible.return_value = True
    submit_el.is_enabled.return_value = True

    def custom_qs(sel):
        if "ql-editor" in sel:
            return editor_el
        if "submit-button" in sel:
            return submit_el
        if sel == "body":
            b = MagicMock()
            b.inner_text.return_value = "We are hiring Java Engineer! Apply or write hr@acme.io / @hr_lead"
            return b
        return None

    li_page.query_selector.side_effect = custom_qs
    li_page.query_selector_all.return_value = []
    li_page.evaluate.side_effect = [
        {
            "text": "We are hiring! Apply: https://boards.greenhouse.io/acme/jobs/777 or hr@acme.io / @hr_lead",
            "links": [
                {
                    "href": "https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fboards.greenhouse.io%2Facme%2Fjobs%2F777",
                    "text": "Apply here",
                }
            ],
        },
        {"mySlug": "aleksandr-lindemann", "myName": "aleksandr lindemann", "comments": []},
    ]
    li_page.keyboard = MagicMock()

    orig_letter = "Здравствуйте! Откликаюсь на позицию Java Backend Engineer, опыт 8+ лет."
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_linkedin_vacancy") as mock_li_score, \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[
             {"network": "external_apply", "account": "https://boards.greenhouse.io/acme/jobs/777", "is_service_support_or_bot": False},
             {"network": "email", "account": "hr@acme.io", "is_service_support_or_bot": False},
             {"network": "telegram", "account": "@hr_lead", "is_service_support_or_bot": False},
         ]), \
         patch("core.db.enqueue_multichannel_items", return_value=3) as mock_enq:
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7, "dry_run": False},
            vacancy_title="Java Backend Engineer",
            company="Acme",
            cover_letter=orig_letter,
            pdf_path="/tmp/cv_ru.pdf",
            score=8,
            lang="ru",
            rescore=True,
            enforce_min_score=True,
            queue_source="hirify",
        )

    assert out.success and out.status == "applied"
    assert out.platform_label == "LinkedIn (Post)"
    mock_li_score.assert_not_called()
    mock_enq.assert_called_once()
    enq_item = mock_enq.call_args.args[0][0]
    assert enq_item["cover_letter"] == orig_letter
    assert enq_item["score"] == 8
    assert enq_item["external_urls"] == ["https://boards.greenhouse.io/acme/jobs/777"]
    assert enq_item["emails"] == ["hr@acme.io"]
    assert enq_item["telegrams"] == ["@hr_lead"]
    li_page.keyboard.insert_text.assert_called_once_with(orig_letter)
    submit_el.click.assert_called_once()
    print("✓ test_linkedin_post_prescored_keeps_cover_letter_queues_links_and_comments")


def test_linkedin_post_skips_duplicate_comment_on_page_and_in_db():
    post_url = "https://www.linkedin.com/posts/recruiter_java-7532009594659786752-Y5po/"
    alt_url = "https://www.linkedin.com/feed/update/urn:li:activity:7532009594659786752/"
    assert db.canonical_url(post_url) == db.canonical_url(alt_url)

    li_page = _make_fake_page(post_url, title="Hiring Java")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")
    submit_el = MagicMock()
    li_page.query_selector.return_value = None
    li_page.query_selector_all.return_value = []
    li_page.evaluate.side_effect = [
        {"text": "Hiring Java developer", "links": []},
        {
            "mySlug": "aleksandr-lindemann",
            "myName": "aleksandr lindemann",
            "comments": [{"slug": "aleksandr-lindemann", "authorName": "aleksandr lindemann", "text": "My cover letter"}],
        },
    ]

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[]):
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7},
            cover_letter="My cover letter",
            score=8,
            lang="en",
            rescore=True,
        )

    assert out.success and out.status == "already_applied"
    submit_el.click.assert_not_called()

    with patch.object(db, "get_settled_and_failed_urls", return_value=({db.canonical_url(post_url)}, set())), \
         patch.object(db, "get_vacancy_by_url", return_value={"status": "Успешно"}):
        ctx_mgr = MagicMock()
        out_db = platform_router.route_and_apply(
            url=alt_url,
            context_manager=ctx_mgr,
            skip_if_settled=True,
        )
    assert out_db.success and out_db.status == "already_applied"
    ctx_mgr.get_page_for.assert_not_called()
    print("✓ test_linkedin_post_skips_duplicate_comment_on_page_and_in_db")


def test_linkedin_job_prescored_low_rescore_extracts_nested_link_to_queue():
    job_url = "https://www.linkedin.com/jobs/view/99887766/"
    li_page = _make_fake_page(job_url, title="Java Engineer")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")
    li_page.evaluate.return_value = {
        "text": "Apply on our portal: https://careers.company.io/apply/java",
        "links": [{"href": "https://careers.company.io/apply/java", "text": "Apply"}],
    }

    orig_letter = "Hello! Applying for Java Engineer role."
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_linkedin_vacancy", return_value={"fit_score": 3, "verdict": "Short text only", "language": "en"}), \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[
             {"network": "external_apply", "account": "https://careers.company.io/apply/java", "is_service_support_or_bot": False}
         ]), \
         patch("core.db.enqueue_multichannel_items", return_value=1) as mock_enq, \
         patch("ats.ats_handler.handle_linkedin_page_apply") as mock_li_apply:
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7},
            vacancy_title="Java Engineer",
            company="Company",
            cover_letter=orig_letter,
            pdf_path="/tmp/cv_en.pdf",
            score=8,
            lang="en",
            rescore=True,
            enforce_min_score=True,
            queue_source="hirify",
        )

    assert out.success and out.status == "routed_to_contacts"
    mock_li_apply.assert_not_called()
    mock_enq.assert_called_once()
    enq_item = mock_enq.call_args.args[0][0]
    assert enq_item["external_urls"] == ["https://careers.company.io/apply/java"]
    assert enq_item["cover_letter"] == orig_letter
    assert enq_item["score"] == 8
    print("✓ test_linkedin_job_prescored_low_rescore_extracts_nested_link_to_queue")


def test_linkedin_post_comments_disabled_routes_links():
    post_url = "https://www.linkedin.com/posts/hr_java-7532009594659786753-ABCD/"
    li_page = _make_fake_page(post_url, title="Hiring")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")

    disabled_el = MagicMock()
    disabled_el.is_visible.return_value = True

    def custom_qs(sel):
        if "comments-disabled-message" in sel:
            return disabled_el
        return None

    li_page.query_selector.side_effect = custom_qs
    li_page.query_selector_all.return_value = []
    li_page.evaluate.side_effect = [
        {"text": "Apply here: https://jobs.lever.co/acme/123", "links": [{"href": "https://jobs.lever.co/acme/123", "text": "Apply"}]},
        {"mySlug": "", "myName": "", "comments": []},
    ]

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[
             {"network": "external_apply", "account": "https://jobs.lever.co/acme/123", "is_service_support_or_bot": False}
         ]), \
         patch("core.db.enqueue_multichannel_items", return_value=1) as mock_enq:
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7},
            cover_letter="Saved letter",
            score=8,
            lang="en",
            rescore=True,
        )

    assert out.success and out.status == "routed_to_contacts"
    mock_enq.assert_called_once()
    print("✓ test_linkedin_post_comments_disabled_routes_links")


def test_linkedin_post_sdui_tiptap_editor_and_submit_without_contacts():
    post_url = "https://www.linkedin.com/posts/sirazhmaria_estonia-vacancy-softwareengineer-share-7533833641882456064-Q7v0/"
    li_page = _make_fake_page(post_url, title="Post | LinkedIn")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")

    editor_el = MagicMock()
    editor_el.is_visible.return_value = True
    editor_el.inner_text.return_value = ""

    sdui_submit_el = MagicMock()
    sdui_submit_el.is_visible.return_value = True
    sdui_submit_el.is_enabled.return_value = True
    submit_handle = MagicMock()
    submit_handle.as_element.return_value = sdui_submit_el
    editor_el.evaluate_handle.return_value = submit_handle

    def custom_qs(sel):
        if 'componentkey^="commentBox-"' in sel or "tiptap" in sel:
            return editor_el
        return None

    li_page.query_selector.side_effect = custom_qs
    li_page.query_selector_all.return_value = []
    li_page.evaluate.side_effect = [
        {"text": "We're hiring a Full-Stack Software Engineer in Estonia!", "links": []},
        {"mySlug": "aleksandr-lindemann", "myName": "aleksandr lindemann", "comments": []},
    ]
    li_page.keyboard = MagicMock()

    orig_letter = "Hi Sirazh! Interested in the Full-Stack Software Engineer role."
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[]), \
         patch("core.db.enqueue_multichannel_items") as mock_enq:
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7, "dry_run": False},
            vacancy_title="Full-Stack Software Engineer",
            company="Awesome Graphs",
            cover_letter=orig_letter,
            pdf_path="/tmp/cv_en.pdf",
            score=7,
            lang="en",
            rescore=True,
            enforce_min_score=True,
            queue_source="hirify",
        )

    assert out.success and out.status == "applied"
    assert out.platform_label == "LinkedIn (Post)"
    mock_enq.assert_not_called()
    li_page.keyboard.insert_text.assert_called_once_with(orig_letter)
    sdui_submit_el.click.assert_called_once()
    print("✓ test_linkedin_post_sdui_tiptap_editor_and_submit_without_contacts")


def test_linkedin_post_unscored_rescores_post_text_and_comments():
    post_url = "https://www.linkedin.com/posts/hr_senior-java-7533999999999999999-XYZ/"
    li_page = _make_fake_page(post_url, title="Post | LinkedIn")
    li_auth = AuthCheckResult(AuthState.LOGGED_IN, "linkedin", "OK")

    editor_el = MagicMock()
    editor_el.is_visible.return_value = True
    editor_el.inner_text.return_value = ""

    sdui_submit_el = MagicMock()
    sdui_submit_el.is_visible.return_value = True
    sdui_submit_el.is_enabled.return_value = True
    submit_handle = MagicMock()
    submit_handle.as_element.return_value = sdui_submit_el
    editor_el.evaluate_handle.return_value = submit_handle

    def custom_qs(sel):
        if 'componentkey^="commentBox-"' in sel:
            return editor_el
        return None

    li_page.query_selector.side_effect = custom_qs
    li_page.query_selector_all.return_value = []
    li_page.evaluate.side_effect = [
        {"text": "Hiring Senior Java Engineer (Remote EU). Send CV to jobs@acme.dev", "links": []},
        {"text": "Hiring Senior Java Engineer (Remote EU). Send CV to jobs@acme.dev", "links": [{"href": "mailto:jobs@acme.dev", "text": "jobs@acme.dev"}]},
        {"mySlug": "aleksandr-lindemann", "myName": "aleksandr lindemann", "comments": []},
    ]
    li_page.keyboard = MagicMock()

    en_letter = "Hello! I have 8+ years of Java backend experience and would love to connect."
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("ats.platform_router._check_settled_auth_state", return_value=li_auth), \
         patch("core.llm.get_llm_client", return_value=object()), \
         patch("core.llm.analyze_linkedin_vacancy", return_value={
             "fit_score": 8,
             "verdict": "Strong Java match",
             "language": "en",
             "cover_letter": en_letter,
         }) as mock_li_score, \
         patch("core.llm.llm_extract_recruiter_contacts", return_value=[
             {"network": "email", "account": "jobs@acme.dev", "is_service_support_or_bot": False},
         ]), \
         patch("core.db.enqueue_multichannel_items", return_value=1) as mock_enq:
        out = platform_router.dispatch_on_open_page(
            page=li_page,
            cfg={"min_fit_score": 7, "dry_run": False, "cv_files": {"en": "/tmp/cv_en.pdf", "ru": "/tmp/cv_ru.pdf"}},
            cover_letter="Старое RU письмо",
            score=0,
            lang="ru",
            rescore=True,
            enforce_min_score=True,
            queue_source="custom_url",
        )

    assert out.success and out.status == "applied"
    assert out.lang == "en"
    assert out.score == 8
    mock_li_score.assert_called_once()
    assert "Hiring Senior Java Engineer" in mock_li_score.call_args.args[4]
    mock_enq.assert_called_once()
    enq_item = mock_enq.call_args.args[0][0]
    assert enq_item["emails"] == ["jobs@acme.dev"]
    assert enq_item["cover_letter"] == en_letter
    assert enq_item["lang"] == "en"
    li_page.keyboard.insert_text.assert_called_once_with(en_letter)
    sdui_submit_el.click.assert_called_once()
    print("✓ test_linkedin_post_unscored_rescores_post_text_and_comments")


def test_mid_react_mailto_and_telegram_deferred_in_ats_mode():
    ext_page = _make_fake_page("https://finerymarkets.com/java-developer.html", title="Senior Java Backend Engineer")

    def fake_react_mailto(*args, **kwargs):
        cb = kwargs.get("on_known_platform_redirect")
        assert cb is not None
        return cb("mailto:hr@finerymarkets.com?subject=Senior%20Java%20Backend%20Engineer")

    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("agents.universal_agent.run_universal_react_agent", side_effect=fake_react_mailto), \
         patch("core.db.add_to_multichannel_queue", return_value=1) as mock_add_q, \
         patch("ats.platform_router._route_mailto_url") as mock_send_mail:
        out = platform_router.dispatch_on_open_page(
            page=ext_page,
            cfg={"min_fit_score": 7},
            vacancy_title="Senior Java Backend Engineer",
            company="Finery Markets",
            cover_letter="Hello!",
            pdf_path="/tmp/cv_en.pdf",
            score=10,
            lang="en",
            rescore=False,
            defer_nested_external=True,
            queue_source="hirify",
        )

    assert out.success and out.status == "routed_to_contacts"
    assert out.platform_key == "email"
    mock_send_mail.assert_not_called()
    mock_add_q.assert_called_once()
    assert mock_add_q.call_args.kwargs["channel_type"] == "email"
    assert mock_add_q.call_args.kwargs["target"] == "hr@finerymarkets.com"
    assert "Hello!" in mock_add_q.call_args.kwargs["cover_letter"]
    assert "Senior Java Backend Engineer" in mock_add_q.call_args.kwargs["cover_letter"]
    print("✓ test_mid_react_mailto_and_telegram_deferred_in_ats_mode")


def test_restricted_telegram_skips_without_error_incident_and_dismisses_ats_queue():
    from ats import ats_handler

    tg_page = _make_fake_page("tg://resolve?domain=thepartnerkin", title="Telegram")
    cached_restricted = {
        "thepartnerkin": {
            "status": "restricted",
            "reason": "Поле ввода недоступно для редактирования (contenteditable=false или скрыто)",
        }
    }
    with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value=cached_restricted), \
         patch("agents.telegram_sender.send_telegram_message") as mock_send_tg, \
         patch("core.error_reporter.report_failure_incident") as mock_report:
        out_cached = platform_router.dispatch_on_open_page(
            page=tg_page,
            cfg={"min_fit_score": 7},
            vacancy_title="CTO / Java Backend Developer",
            company="JoySolutions",
            rescore=False,
        )
    assert not out_cached.success
    assert out_cached.status == "skipped_telegram", out_cached
    assert out_cached.platform_key == "telegram"
    mock_send_tg.assert_not_called()
    mock_report.assert_not_called()

    def fake_send_restricted(**kwargs):
        meta = kwargs.get("outcome_meta")
        assert isinstance(meta, dict)
        meta["skipped"] = True
        meta["skip_reason"] = "restricted"
        return False, "@thepartnerkin является restricted (Поле ввода недоступно для редактирования (contenteditable=false или скрыто))"

    with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
         patch("agents.telegram_sender.send_telegram_message", side_effect=fake_send_restricted), \
         patch("core.error_reporter.report_failure_incident") as mock_report_live:
        out_live = platform_router.dispatch_on_open_page(
            page=tg_page,
            cfg={"min_fit_score": 7},
            vacancy_title="CTO / Java Backend Developer",
            company="JoySolutions",
            rescore=False,
        )
    assert not out_live.success
    assert out_live.status == "skipped_telegram", out_live
    mock_report_live.assert_not_called()

    ext_page = _make_fake_page("https://partnerkin.com/vacancy/24455_cto-java-backend-developer", title="CTO / Java Backend Developer")

    def fake_react_tg(*_args, **kwargs):
        cb = kwargs.get("on_known_platform_redirect")
        assert cb is not None
        return cb("tg://resolve?domain=thepartnerkin")

    fake_ctx_mgr = MagicMock()
    fake_ctx_mgr.page = ext_page
    fake_ctx_mgr.streamer = None
    fake_ctx_mgr.get_page_for.return_value = (MagicMock(), ext_page)

    queue_item = {
        "id": 212,
        "source": "hirify",
        "channel_type": "ats",
        "target": "https://partnerkin.com/vacancy/24455_cto-java-backend-developer",
        "vac_url": "https://hirify.me/jobs/1517935-cto-java-backend-igaming",
        "title": "CTO / Java Backend Developer (iGaming)",
        "company": "JoySolutions",
        "cover_letter": "Добрый день!",
        "pdf_path": "",
        "score": 10,
        "lang": "ru",
    }
    with patch("ats.ats_handler.load_config", return_value={"min_fit_score": 7, "cv_files": {}, "cover_letters": {}}), \
         patch("core.db.get_pending_queue_items", return_value=[queue_item]), \
         patch("ats.platform_router.BrowserContextManager", return_value=fake_ctx_mgr), \
         patch("ats.platform_router._check_settled_history", return_value=None), \
         patch("ats.platform_router.browser_resilience.navigate_and_verify", return_value=(True, ext_page, "ok")), \
         patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("agents.universal_agent.run_universal_react_agent", side_effect=fake_react_tg), \
         patch("agents.telegram_sender.load_telegram_contacts_cache", return_value=cached_restricted), \
         patch("core.db.add_to_multichannel_queue") as mock_add_q, \
         patch("core.db.mark_queue_item_status") as mock_mark, \
         patch("ats.ats_handler.log_application") as mock_log_app, \
         patch("core.error_reporter.report_failure_incident") as mock_report_ats:
        sent_cnt = ats_handler._run_ats_queue_internal(
            streamer=MagicMock(),
            playwright_instance=MagicMock(),
            is_headless=True,
            candidate_cfg={},
            qa_cfg={},
            source="hirify",
            item_id=212,
        )

    assert sent_cnt == 0
    mock_add_q.assert_not_called()
    mock_mark.assert_called_once()
    assert mock_mark.call_args.args[0] == 212
    assert mock_mark.call_args.args[1] == "dismissed"
    mock_log_app.assert_called_once()
    assert mock_log_app.call_args.kwargs["status"] == "ПРОПУЩЕНО"
    mock_report_ats.assert_not_called()
    print("✓ test_restricted_telegram_skips_without_error_incident_and_dismisses_ats_queue")


def test_unified_cross_domain_apply_deferral_and_custom_url_and_hh():
    import tempfile
    from pathlib import Path
    from core import db
    from agents import custom_url_agent
    from agents import search_and_apply
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory() as tmp_dir:
        orig_db = db.DB_PATH
        db.close_thread_connection()
        db.DB_PATH = Path(tmp_dir) / "test_unified_defer.db"
        db.init_db()
        try:
            ext_page = _make_fake_page(
                "https://www.codingjobboard.com/job/ai-engineer-at-wrs-health-remote/37773",
                title="AI Engineer",
            )
            target_ats = "https://wrshealth.applytojob.com/apply/cADv8XJRH2/AI-Engineer"

            def fake_react_cross_domain(*_args, **kwargs):
                ext_cb = kwargs.get("on_external_site_handoff")
                assert ext_cb is not None, "on_external_site_handoff must be passed when defer_nested_external=True"
                return ext_cb(target_ats)

            with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
                 patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
                 patch("agents.universal_agent.run_universal_react_agent", side_effect=fake_react_cross_domain):
                out = platform_router.dispatch_on_open_page(
                    page=ext_page,
                    cfg={"min_fit_score": 7},
                    vacancy_title="AI Engineer",
                    company="WRS Health",
                    cover_letter="Hello!",
                    pdf_path="/tmp/cv_en.pdf",
                    score=8,
                    lang="en",
                    rescore=False,
                    defer_nested_external=True,
                    queue_source="custom_url",
                )

            assert out.success and out.status == "routed_to_contacts", out
            pending = db.get_pending_queue_items(channel_type="ats")
            assert len(pending) == 1, pending
            assert pending[0]["target"] == target_ats, pending[0]
            assert pending[0]["source"] == "custom_url", pending[0]

            captured_kwargs = {}

            def fake_route_and_apply(**kwargs):
                captured_kwargs.update(kwargs)
                return platform_router.RouteOutcome(
                    success=True,
                    status="routed_to_contacts",
                    platform_key="external",
                    platform_label="External ATS",
                    reason=f"Внешняя ссылка сохранена в отложенные сообщения: {target_ats}",
                    title="AI Engineer",
                    company="WRS Health",
                    final_url="https://www.codingjobboard.com/job/ai-engineer-at-wrs-health-remote/37773",
                    score=8,
                    lang="en",
                )

            with patch("agents.custom_url_agent.load_json", return_value={"candidate": {}, "cover_letters": {}, "cv_files": {}}), \
                 patch("agents.custom_url_agent.sync_playwright") as mock_sp, \
                 patch("agents.custom_url_agent.BrowserStreamer"), \
                 patch("agents.custom_url_agent.BrowserContextManager"), \
                 patch("agents.custom_url_agent.route_and_apply", side_effect=fake_route_and_apply), \
                 patch("agents.custom_url_agent.log_application") as mock_log_custom:
                mock_sp.return_value.__enter__.return_value = MagicMock()
                ok_custom = custom_url_agent.run_custom_url_apply(
                    "https://www.codingjobboard.com/job/ai-engineer-at-wrs-health-remote/37773"
                )

            assert ok_custom is True
            assert captured_kwargs.get("defer_nested_external") is True, captured_kwargs
            assert captured_kwargs.get("queue_source") == "custom_url", captured_kwargs
            mock_log_custom.assert_not_called()

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    ctx = browser.new_context()
                    hh_tab = ctx.new_page()
                    ext_tab = ctx.new_page()
                    ext_tab.route("https://external-company.example/apply", lambda route: route.fulfill(status=200, body="<html><body>Apply</body></html>"))
                    ext_tab.goto("https://external-company.example/apply", wait_until="domcontentloaded")
                    hh_meta = {}
                    ok_hh, rsn_hh = search_and_apply._handle_hh_external_tab(
                        ext_tab,
                        candidate_cfg={},
                        letter="Здравствуйте!",
                        pdf_path="/tmp/cv_ru.pdf",
                        qa_cfg={},
                        vacancy_title="Backend Engineer",
                        company="Acme",
                        outcome_meta=hh_meta,
                        defer_external_fn=lambda u: platform_router._enqueue_external_target_to_queue(
                            target_url=u,
                            vac_url="https://hh.ru/vacancy/999000",
                            source="hh",
                            title="Backend Engineer",
                            company="Acme",
                            cover_letter="Здравствуйте!",
                            pdf_path="/tmp/cv_ru.pdf",
                            score=9,
                            lang="ru",
                        ),
                    )
                    assert ok_hh is True, rsn_hh
                    assert hh_meta.get("status") == "routed_to_contacts", hh_meta
                    assert ext_tab.is_closed(), "External tab must close after deferral"
                    assert not hh_tab.is_closed()
                finally:
                    browser.close()

            hh_queued = db.get_queued_vac_urls(source="hh")
            assert "https://hh.ru/vacancy/999000" in hh_queued, hh_queued
        finally:
            db.close_thread_connection()
            db.DB_PATH = orig_db

    print("✓ test_unified_cross_domain_apply_deferral_and_custom_url_and_hh")


def test_portal_discovered_low_score_propagates_skipped_low_score():
    """Проверяет, что skipped_low_score из Universal ReAct Agent пробрасывается в RouteOutcome без записи ошибки."""
    fake_page = MagicMock()
    fake_page.url = "https://careers.example.com/"
    fake_page.is_closed.return_value = False
    fake_page.title.return_value = "Careers"
    fake_page.evaluate.return_value = False
    fake_page.inner_text.return_value = "Careers portal open positions"

    def _fake_react(**kwargs):
        meta = kwargs.get("outcome_meta")
        meta["status"] = "skipped_low_score"
        meta["score"] = 4
        meta["title"] = "Senior Backend (San Francisco)"
        meta["verdict"] = "Офис без визового спонсорства"
        meta["final_url"] = "https://careers.example.com/job/123"
        return False, "Вакансия не подходит (4/7)"

    with patch("agents.universal_agent.run_universal_react_agent", side_effect=_fake_react), \
         patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "ok")), \
         patch("ats.ats_handler.dismiss_cookie_banners"):
        outcome = platform_router.dispatch_on_open_page(
            page=fake_page,
            cfg={"min_fit_score": 7},
            candidate_cfg={"name_en": "Aleksandr Lindemann"},
            qa_cfg={},
            vacancy_title="Senior Backend",
            company="ExampleCo",
            cover_letter="Hi",
            pdf_path="/tmp/cv.pdf",
            score=9,
            lang="en",
            enforce_min_score=True,
        )

    assert outcome.success is False
    assert outcome.status == "skipped_low_score", outcome
    assert outcome.score == 4, outcome
    assert outcome.title == "Senior Backend (San Francisco)", outcome
    assert outcome.final_url == "https://careers.example.com/job/123", outcome
    print("✓ test_portal_discovered_low_score_propagates_skipped_low_score")


def test_route_and_apply_preresolves_hirify_go_redirect_before_opening_hirify_profile():
    li_url = "https://ro.linkedin.com/jobs/view/founding-software-engineer-4499886428"
    li_page = _make_fake_page(li_url, title="Founding Software Engineer")
    ctx_mgr = MagicMock()
    ctx_mgr.streamer = None
    ctx_mgr.get_page_for.return_value = (MagicMock(), li_page)

    with patch("agents.hirify_agent.resolve_hirify_redirect_url", return_value=li_url) as mock_resolve, \
         patch("ats.platform_router._check_settled_history", return_value=None), \
         patch("ats.platform_router.browser_resilience.navigate_and_verify", return_value=(True, li_page, "ok")), \
         patch("ats.platform_router.dispatch_on_open_page", return_value=platform_router.RouteOutcome(
             True, "applied", "linkedin", "LinkedIn", "OK", final_url=li_url
         )) as mock_disp:
        out = platform_router.route_and_apply(
            url="https://api.hirify.me/go/4oSU9",
            context_manager=ctx_mgr,
            cfg={"min_fit_score": 7},
            rescore=True,
        )

    assert out.success and out.platform_key == "linkedin"
    mock_resolve.assert_called_once_with(None, "https://api.hirify.me/go/4oSU9")
    assert [c.args[0] for c in ctx_mgr.get_page_for.call_args_list] == ["linkedin"]
    mock_disp.assert_called_once()
    print("✓ test_route_and_apply_preresolves_hirify_go_redirect_before_opening_hirify_profile")


def test_external_prescored_lang_mismatch_formats_cover_letter_no_unbound_local():
    """Регрессия BrainShells: prescored external (score=9, lang=ru -> EN page) не падает с UnboundLocalError."""
    page = _make_fake_page(
        "https://www.brainshells.io/vacancy/senior-java-developer",
        title="Senior Java Developer — BrainShells",
        body_text="Apply now Full Name Email Resume Upload Cover Letter Submit application",
    )
    with patch("ats.platform_router.check_and_solve_captcha", return_value=True), \
         patch("ats.platform_router.browser_resilience.is_page_loaded", return_value=(True, "")), \
         patch("core.llm.analyze_vacancy") as mock_score, \
         patch("agents.universal_agent.run_universal_react_agent", return_value=(True, "Отклик отправлен")) as mock_react:
        out = platform_router.dispatch_on_open_page(
            page=page,
            cfg={
                "min_fit_score": 7,
                "cv_files": {"en": "/tmp/cv_en.pdf", "ru": "/tmp/cv_ru.pdf"},
                "cover_letters": {"en": "Hello! I am excited to join your engineering team.", "ru": "Добрый день!"},
            },
            vacancy_title="Senior Java Developer",
            company="BrainShells",
            cover_letter="Добрый день! Откликаюсь на вакансию Senior Java Developer.",
            pdf_path="/tmp/cv_ru.pdf",
            score=9,
            lang="ru",
            rescore=True,
            enforce_min_score=True,
        )
    assert out.success and out.status == "applied", out
    mock_score.assert_not_called()
    assert mock_react.call_args.kwargs["lang"] == "en"
    assert "Senior Java Developer" in mock_react.call_args.kwargs["cover_letter"]
    print("✓ test_external_prescored_lang_mismatch_formats_cover_letter_no_unbound_local")


if __name__ == "__main__":
    test_detect_platform_and_profiles()
    test_detect_platform_classifies_external_forms()
    test_external_form_dispatch_skips_scoring_and_disables_fit_enforcement()
    test_known_platform_auth_required_blocks_react_fallback()
    test_mandatory_rescore_rejects_low_score_even_with_initial_high_score()
    test_llm_error_keeps_pending_status()
    test_known_platform_adapters_called_instead_of_react()
    test_redirect_switches_to_native_profile()
    test_settled_history_skips_duplicate()
    test_hirify_clicks_contacts_button_and_routes_extracted_link()
    test_hirify_deferred_mode_enqueues_instead_of_immediate_apply()
    test_habr_and_hh_deferred_external_queues_instead_of_running_react()
    test_redirect_to_hh_with_403_switches_to_native_profile()
    test_mid_react_redirect_hands_off_to_known_platform()
    test_archived_habr_vacancy_skips_rescore_and_dismisses_queue_item()
    test_prescored_external_form_trusts_existing_score()
    test_known_platform_layout_failure_rescued_by_react()
    test_navigation_failure_preserves_target_url_over_chrome_error()
    test_external_registration_wall_returns_skipped_auth_and_marks_queue()
    test_habr_external_registration_wall_skips_react_rescue()
    test_linkedin_post_prescored_keeps_cover_letter_queues_links_and_comments()
    test_linkedin_post_skips_duplicate_comment_on_page_and_in_db()
    test_linkedin_job_prescored_low_rescore_extracts_nested_link_to_queue()
    test_linkedin_post_comments_disabled_routes_links()
    test_linkedin_post_sdui_tiptap_editor_and_submit_without_contacts()
    test_linkedin_post_unscored_rescores_post_text_and_comments()
    test_mid_react_mailto_and_telegram_deferred_in_ats_mode()
    test_restricted_telegram_skips_without_error_incident_and_dismisses_ats_queue()
    test_unified_cross_domain_apply_deferral_and_custom_url_and_hh()
    test_portal_discovered_low_score_propagates_skipped_low_score()
    test_route_and_apply_preresolves_hirify_go_redirect_before_opening_hirify_profile()
    test_external_prescored_lang_mismatch_formats_cover_letter_no_unbound_local()
    print("\n ALL PLATFORM ROUTER TESTS PASSED!")
