"""
Tests for error_reporter.py, LLM semantic incident clustering,
post-fix verification lifecycle (verifying -> verified -> regression), and FastAPI endpoints.
"""

import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import sync_playwright

import db
import error_reporter


def _make_llm_response(payload: dict):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )


def test_llm_clustering_verification_and_regression_lifecycle():
    orig_db_path = db.DB_PATH
    orig_report_path = error_reporter.DEFAULT_REPORT_PATH
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        db.DB_PATH = tmp_path / "test_errors.db"
        db.close_thread_connection()
        db.init_db()

        report_file = tmp_path / "recurring_errors_report.md"
        error_reporter.DEFAULT_REPORT_PATH = report_file

        llm_replies = [
            _make_llm_response({
                "matched_signature": None,
                "canonical_key": "modal_overlay_blocks_submit",
                "human_summary": "Модальное окно перекрыто баннером и мешает клику отправки.",
            }),
            _make_llm_response({
                "matched_signature": "hh:apply_with_letter_in_modal:modal_overlay_blocks_submit",
                "canonical_key": "modal_overlay_blocks_submit",
                "human_summary": "Модальное окно перекрыто баннером и мешает клику отправки.",
            }),
            _make_llm_response({
                "matched_signature": "hh:apply_with_letter_in_modal:modal_overlay_blocks_submit",
                "canonical_key": "modal_overlay_blocks_submit",
                "human_summary": "Модальное окно перекрыто баннером даже после закрытия куки.",
            }),
        ]

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.set_content("""
                <html><body>
                  <div data-qa="modal-container">
                    <h2>Ответьте на вопросы</h2>
                    <textarea name="q1">Ответ</textarea>
                    <button type="submit" data-qa="vacancy-response-submit-popup">Откликнуться</button>
                  </div>
                </body></html>
                """)

                with patch("llm.get_llm_client", return_value=object()), \
                     patch("llm.safe_chat_completion", side_effect=llm_replies):
                    # 1-й сбой: новая корневая причина
                    rec1 = error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_message="Клик перехвачен оверлеем на https://hh.ru/vacancy/111111111",
                        url="https://hh.ru/vacancy/111111111",
                        page=page,
                        min_occurrences_for_report=2,
                        report_path=report_file,
                        use_llm=True,
                    )
                    assert rec1["error_signature"] == "hh:apply_with_letter_in_modal:modal_overlay_blocks_submit"
                    assert rec1["occurrence_count"] == 1
                    assert not report_file.exists()

                    # 2-й сбой с другой формулировкой — LLM объединяет в ту же корневую причину!
                    rec2 = error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_message="Элемент закрыт баннером согласия на https://hh.ru/vacancy/222222222",
                        url="https://hh.ru/vacancy/222222222",
                        page=page,
                        min_occurrences_for_report=2,
                        report_path=report_file,
                        use_llm=True,
                    )
                    assert rec2["error_signature"] == rec1["error_signature"]
                    assert rec2["occurrence_count"] == 2
                    assert report_file.exists()

                    # Проверяем API: перевод в 'verifying', затем подтверждение в 'verified'
                    from fastapi.testclient import TestClient
                    import app_server
                    client = TestClient(app_server.app)

                    r_get = client.get("/api/recurring_errors?min_count=2")
                    assert r_get.status_code == 200
                    assert r_get.json()["total"] == 1
                    item0 = r_get.json()["items"][0]
                    prompt_text = item0["prompt"]
                    assert "prompt_full" not in item0 and "prompt_compact" not in item0
                    assert "AGENTS.md" in prompt_text
                    assert "docs/ARCHITECTURE.md" in prompt_text
                    assert "FIX_SUMMARY:" in prompt_text
                    assert "Жёсткие архитектурные правила проекта" not in prompt_text
                    assert "search_and_apply.py:apply_with_letter_in_modal" in prompt_text
                    assert "DOM-снимок на момент сбоя" in prompt_text
                    assert '"disabled": false' not in prompt_text
                    assert "```python" not in prompt_text

                    # Без текста от нейросети о внесённой правке закрыть инцидент нельзя
                    r_bad = client.post("/api/recurring_errors/resolve", json={
                        "error_signature": rec2["error_signature"],
                        "resolution_note": "ok",
                    })
                    assert r_bad.status_code == 400

                    r_res = client.post("/api/recurring_errors/resolve", json={
                        "error_signature": rec2["error_signature"],
                        "resolution_note": "FIX_SUMMARY: Закрываем баннер куки до клика в apply_with_letter_in_modal",
                    })
                    assert r_res.status_code == 200
                    data_res = r_res.json()
                    assert data_res["total"] == 0
                    assert data_res["verifying_count"] == 1
                    assert data_res["verifying_items"][0]["status"] == "verifying"
                    assert data_res["verifying_items"][0]["resolution_note"] == "Закрываем баннер куки до клика в apply_with_letter_in_modal"

                    # Имитируем прошедшие 26 часов и 5 обработанных HH-вакансий без сбоев
                    past_resolved = (datetime.now() - timedelta(hours=26)).isoformat()
                    after_resolved = (datetime.now() - timedelta(hours=1)).isoformat()
                    with db.get_connection() as conn:
                        conn.execute(
                            "UPDATE error_incidents SET resolved_at = ? WHERE error_signature = ?",
                            (past_resolved, rec2["error_signature"]),
                        )
                        for idx in range(5):
                            conn.execute(
                                """
                                INSERT INTO vacancies (url, canonical_url, platform, title, status, applied_at)
                                VALUES (?, ?, 'HeadHunter', 'Java Dev', 'УСПЕШНО ОТПРАВЛЕНО', ?)
                                """,
                                (f"https://hh.ru/vacancy/90000{idx}", f"https://hh.ru/vacancy/90000{idx}", after_resolved),
                            )

                    r_ver = client.get("/api/recurring_errors?min_count=2")
                    assert r_ver.status_code == 200
                    data_ver = r_ver.json()
                    assert data_ver["verified_count"] == 1
                    assert data_ver["verifying_items"][0]["status"] == "verified"
                    assert data_ver["verifying_items"][0]["runs_since_resolved"] == 5

                    # Проверяем регрессию: если ошибка случилась снова ПОСЛЕ подтверждения правки,
                    # она сразу появляется в активном списке и в промпте появляется блок регрессии!
                    rec3 = error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_message="Снова перекрыт submit на https://hh.ru/vacancy/333333333",
                        url="https://hh.ru/vacancy/333333333",
                        page=page,
                        min_occurrences_for_report=2,
                        report_path=report_file,
                        use_llm=True,
                    )
                    assert rec3["regression_count"] == 1
                    assert rec3["status"] == "open"

                    r_reg = client.get("/api/recurring_errors?min_count=2")
                    assert r_reg.status_code == 200
                    reg_data = r_reg.json()
                    assert reg_data["total"] == 1
                    reg_item = reg_data["items"][0]
                    assert reg_item["regression_count"] == 1
                    assert "РЕГРЕССИЯ ПОСЛЕ ПРЕДЫДУЩЕЙ ПОЧИНКИ" in reg_item["prompt"]
                    assert "Попытка #1" in reg_item["prompt"]
                    assert "Закрываем баннер куки до клика в apply_with_letter_in_modal" in reg_item["prompt"]

                    # Проверяем dismiss после повторного resolve
                    client.post("/api/recurring_errors/resolve", json={
                        "error_signature": rec2["error_signature"],
                        "resolution_note": "Удалили устаревший клик и добавили wait_for_selector",
                    })
                    r_dis = client.post("/api/recurring_errors/dismiss", json={"error_signature": rec2["error_signature"]})
                    assert r_dis.status_code == 200
                    assert r_dis.json()["verifying_items"] == []

                browser.close()

            # Проверяем универсальный захват из logger.py для любых сайтов + дедупликацию по URL
            import logger
            with error_reporter._DEDUP_LOCK:
                error_reporter._RECENT_REPORTED_KEYS.clear()

            ext_llm_replies = [
                _make_llm_response({
                    "matched_signature": None,
                    "canonical_key": "submit_button_not_found",
                    "human_summary": "На внешней форме Greenhouse не найдена кнопка отправки.",
                }),
                _make_llm_response({
                    "matched_signature": "external:boards.greenhouse.io:test_llm_clustering_verification_and_regression_lifecycle:submit_button_not_found",
                    "canonical_key": "submit_button_not_found",
                    "human_summary": "На внешней форме Greenhouse не найдена кнопка отправки.",
                }),
            ]
            with patch("llm.get_llm_client", return_value=object()), \
                 patch("llm.safe_chat_completion", side_effect=ext_llm_replies):
                logger.log_application(
                    platform="External ATS",
                    title="Java Dev",
                    company="Acme",
                    url="https://boards.greenhouse.io/acme/jobs/111",
                    score=9,
                    lang="en",
                    status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                    reason="Submit button not found",
                )
                # Повторный вызов для ТОГО ЖЕ URL в течение 60 сек дедуплицируется (count остаётся 1)
                logger.log_application(
                    platform="External ATS",
                    title="Java Dev",
                    company="Acme",
                    url="https://boards.greenhouse.io/acme/jobs/111",
                    score=9,
                    lang="en",
                    status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                    reason="Submit button not found",
                )
                # Второй сбой на ДРУГОЙ вакансии того же внешнего домена -> count = 2, platform = external:boards.greenhouse.io
                logger.log_application(
                    platform="External ATS",
                    title="Kotlin Dev",
                    company="Acme",
                    url="https://boards.greenhouse.io/acme/jobs/222",
                    score=9,
                    lang="en",
                    status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                    reason="Submit button not found",
                )
            ext_incidents = db.get_recurring_error_incidents(min_occurrences=2, status="open")
            assert any(
                i["platform"] == "external:boards.greenhouse.io" and i["occurrence_count"] == 2
                for i in ext_incidents
            ), f"Expected external:boards.greenhouse.io recurring incident, got: {ext_incidents}"

            # Проверяем, что недоступный внешний сайт (is_actionable_incident=false от LLM) НЕ записывается в инциденты
            # и что chrome-error://chromewebdata/ никогда не становится external:chromewebdata
            assert error_reporter._canonical_platform_label("external", "chrome-error://chromewebdata/") == "external"
            with error_reporter._DEDUP_LOCK:
                error_reporter._RECENT_REPORTED_KEYS.clear()

            non_incident_reply = _make_llm_response({
                "is_actionable_incident": False,
                "matched_signature": None,
                "canonical_key": "http_404_not_found_on_target_url",
                "human_summary": "Целевой внешний сайт недоступен (ERR_HTTP_RESPONSE_CODE_FAILURE / 404).",
            })
            with patch("llm.get_llm_client", return_value=object()), \
                 patch("llm.safe_chat_completion", return_value=non_incident_reply):
                res_skip = error_reporter.report_failure_incident(
                    platform="external",
                    source_file="platform_router.py",
                    function_name="route_and_apply",
                    error_message="Не удалось загрузить сайт (https://yandex.ru/jobs/vacancies/missing-4887): net::ERR_HTTP_RESPONSE_CODE_FAILURE",
                    url="https://yandex.ru/jobs/vacancies/missing-4887",
                    use_llm=True,
                )
            assert res_skip.get("skipped") is True
            assert res_skip.get("is_actionable_incident") is False
            all_open = db.get_recurring_error_incidents(min_occurrences=1, status="open")
            assert not any("yandex.ru" in str(i.get("platform", "")) or "missing-4887" in str(i.get("sample_urls", "")) for i in all_open)

            # Проверяем _compact_dom_snapshot: сохраняет alerts/headings/buttons, убирает дубль url и пустые поля
            comp = error_reporter._compact_dom_snapshot(
                {
                    "url": "https://hh.ru/vacancy/111",
                    "title": "Вакансия",
                    "content_type": "text/html",
                    "root_tag": "HTML",
                    "has_modal": True,
                    "headings": ["Вопросы"],
                    "alerts": ["Обязательное поле"],
                    "buttons": [{"text": "Откликнуться", "type": "submit", "qa": "", "disabled": False}],
                    "fields": [{"tag": "textarea", "type": "", "name": "q1", "qa": "", "placeholder": "", "has_value": False, "checked": False}],
                    "body_snippet": "Текст страницы",
                },
                sample_urls=["https://hh.ru/vacancy/111"],
            )
            assert "url" not in comp
            assert "content_type" not in comp
            assert "root_tag" not in comp
            assert comp["alerts"] == ["Обязательное поле"]
            assert comp["buttons"] == [{"text": "Откликнуться", "type": "submit"}]
            assert comp["fields"] == [{"tag": "textarea", "name": "q1"}]
        finally:
            error_reporter.DEFAULT_REPORT_PATH = orig_report_path
            db.close_thread_connection()
            db.DB_PATH = orig_db_path


if __name__ == "__main__":
    test_llm_clustering_verification_and_regression_lifecycle()
    print("✅ All error reporter LLM clustering & verification lifecycle tests passed!")
