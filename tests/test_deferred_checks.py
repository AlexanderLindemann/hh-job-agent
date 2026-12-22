#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit-тесты для проверки отложенных отправок:
1. Удаление упоминаний сайта-источника из сопроводительных писем.
2. SQLite-проверки переписки/откликов за последний год (Email + Telegram, включая кириллический статус).
3. Проверка цепочек писем в Gmail Web (открытие треда, parse_general_json, безопасный фолбэк при сбое LLM).
4. Проверка истории диалогов Telegram Web (даты, вложения, пропуск при переписке за последний год).
5. Правило очереди «Отложенные сообщения»: первый сбой открытия страницы оставляет элемент
   в очереди (pending), статус failed ставится только при повторном сбое.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from core import db
from core import llm
from agents import email_sender
from agents import telegram_sender


class TestCoverLetterSanitization(unittest.TestCase):
    def test_removes_source_site_phrases_without_breaking_tech_stack(self):
        raw = (
            "Добрый день!\n"
            "Откликаюсь с сайта Hirify.me на вакансию: Java Developer.\n"
            "Имею опыт интеграции через Telegram API и Spring Boot."
        )
        formatted = llm.format_custom_cover_letter(raw, lang="ru")
        self.assertNotIn("Hirify.me", formatted)
        self.assertNotIn("с сайта", formatted.lower())
        self.assertIn("Откликаюсь", formatted)
        self.assertIn("Telegram API", formatted)

    def test_removes_en_via_site_phrase(self):
        raw = "Hello! Applying via Hirify.me for Senior Java Developer with Kafka experience."
        formatted = llm.format_custom_cover_letter(raw, lang="en")
        self.assertNotIn("Hirify.me", formatted)
        self.assertNotIn("via Hirify", formatted)
        self.assertIn("Applying", formatted)


class TestDbOneYearHistoryChecks(unittest.TestCase):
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

    def test_production_db_recognizes_iteco_email(self):
        saved_tmp = db.DB_PATH
        db.close_thread_connection()
        db.DB_PATH = self.orig_db_path
        try:
            if db.DB_PATH.exists():
                self.assertTrue(db.check_applied_by_email("ic-hr@iteco-inno.ru", days=365))
        finally:
            db.close_thread_connection()
            db.DB_PATH = saved_tmp

    def test_email_cyrillic_status_and_one_year_window(self):
        recent_iso = (datetime.now() - timedelta(days=20)).isoformat()
        old_iso = (datetime.now() - timedelta(days=400)).isoformat()

        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO vacancies (url, platform, title, company, status, reason, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("tg://ch/1", "Telegram", "Java", "A", "Успешно", "Email отправлен на recent@iteco-inno.ru", recent_iso)
            )
            conn.execute(
                "INSERT INTO vacancies (url, platform, title, company, status, reason, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("tg://ch/2", "Telegram", "Java", "B", "Успешно", "Email отправлен на old@iteco-inno.ru", old_iso)
            )
            conn.execute(
                "INSERT INTO vacancies (url, platform, title, company, status, reason, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("tg://ch/3", "Telegram", "Java", "C", "Ошибка", "Не ушло на failed@iteco-inno.ru", recent_iso)
            )
            conn.execute(
                "INSERT INTO multichannel_queue (source, channel_type, target, vac_url, status, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("hirify", "email", "queued_sent@corp.ru", "https://hirify.me/1", "sent", recent_iso)
            )

        self.assertTrue(db.check_applied_by_email("recent@iteco-inno.ru", days=365))
        self.assertTrue(db.check_applied_by_email("queued_sent@corp.ru", days=365))
        self.assertFalse(db.check_applied_by_email("old@iteco-inno.ru", days=365))
        self.assertFalse(db.check_applied_by_email("failed@iteco-inno.ru", days=365))

    def test_telegram_one_year_window_and_username_boundary(self):
        recent_iso = (datetime.now() - timedelta(days=15)).isoformat()
        old_iso = (datetime.now() - timedelta(days=410)).isoformat()

        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO telegram_contacts (username, status, reason, updated_at) VALUES (?, ?, ?, ?)",
                ("ivan_recent", "applied", "Отклик отправлен", recent_iso)
            )
            conn.execute(
                "INSERT INTO telegram_contacts (username, status, reason, updated_at) VALUES (?, ?, ?, ?)",
                ("ivan_old", "dialogue_exists", "Старая переписка", old_iso)
            )
            conn.execute(
                "INSERT INTO vacancies (url, platform, title, company, status, reason, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("https://t.me/ivanov", "Telegram", "Java", "Co", "Успешно", "Отправлено @ivanov", recent_iso)
            )

        ok1, _ = db.check_applied_by_telegram("@ivan_recent", days=365)
        ok2, _ = db.check_applied_by_telegram("@ivan_old", days=365)
        ok_boundary, _ = db.check_applied_by_telegram("@ivan", days=365)
        ok_exact, _ = db.check_applied_by_telegram("@ivanov", days=365)

        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertFalse(ok_boundary)
        self.assertTrue(ok_exact)


class _FakeEl:
    def __init__(self, text="", visible=True):
        self._text = text
        self._visible = visible
        self.clicked = False

    def is_visible(self):
        return self._visible

    def inner_text(self):
        return self._text

    def query_selector(self, _sel):
        return None

    def click(self, **_kwargs):
        self.clicked = True


class TestGmailThreadHistoryCheck(unittest.TestCase):
    def test_gmail_opens_thread_and_parses_non_fit_score_json(self):
        fake_row = _FakeEl("Кому: ИЦ АЙ-ТЕКО  Отклик на вакансию: Java  24 нояб.")
        fake_thread_marker = _FakeEl("Отклик на вакансию: Java")

        class FakePage:
            def __init__(self):
                self.opened = False

            def is_closed(self):
                return False

            def goto(self, _url, **_kw):
                self.opened = False

            def wait_for_timeout(self, _ms):
                pass

            def query_selector_all(self, sel):
                if "tr.zA" in sel and not self.opened:
                    return [fake_row]
                if "h2.hP" in sel and fake_row.clicked:
                    self.opened = True
                    return [fake_thread_marker]
                return []

            def evaluate(self, _js):
                return {
                    "subject": "Отклик на вакансию: Java-разработчик в ИЦ АЙ-ТЕКО",
                    "emails": ["contact.lindemann@gmail.com", "ic-hr@iteco-inno.ru"],
                    "messages": [
                        {
                            "senderName": "Я",
                            "senderEmail": "contact.lindemann@gmail.com",
                            "participants": ["contact.lindemann@gmail.com", "ic-hr@iteco-inno.ru"],
                            "date": "24 нояб. 2026 г., 19:40",
                            "body": "Добрый день! Прошу рассмотреть резюме."
                        }
                    ],
                    "fullText": "Отклик на вакансию ic-hr@iteco-inno.ru"
                }

        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='```json\n{"should_skip": true, "reason": "Отправлено письмо 24.11.2026"}\n```',
                reasoning_content=""
            ))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=fake_resp):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                page=FakePage(),
                to_email="ic-hr@iteco-inno.ru",
                company="ИЦ АЙ-ТЕКО",
                llm_client=MagicMock(),
                model_name="test-model"
            )

        self.assertTrue(fake_row.clicked)
        self.assertTrue(has_hist)
        self.assertIn("24.11.2026", reason)

    def test_gmail_llm_parse_failure_on_existing_threads_blocks_send(self):
        fake_row = _FakeEl("Кому: ic-hr@iteco-inno.ru  Java")
        fake_thread_marker = _FakeEl("Java")

        class FakePage:
            def is_closed(self):
                return False

            def goto(self, _url, **_kw):
                pass

            def wait_for_timeout(self, _ms):
                pass

            def query_selector_all(self, sel):
                if "tr.zA" in sel and not fake_row.clicked:
                    return [fake_row]
                if "h2.hP" in sel and fake_row.clicked:
                    return [fake_thread_marker]
                return []

            def evaluate(self, _js):
                return {
                    "subject": "Java",
                    "emails": ["ic-hr@iteco-inno.ru"],
                    "messages": [{"senderEmail": "contact.lindemann@gmail.com", "participants": ["ic-hr@iteco-inno.ru"], "date": "24 нояб. 2026", "body": "CV"}],
                    "fullText": "ic-hr@iteco-inno.ru"
                }

        bad_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="not json", reasoning_content=""))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=bad_resp):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                page=FakePage(),
                to_email="ic-hr@iteco-inno.ru",
                company="ИЦ АЙ-ТЕКО",
                llm_client=MagicMock(),
                model_name="test-model"
            )

        self.assertFalse(has_hist)
        self.assertTrue(reason.startswith("Ошибка"))

    def test_gmail_allows_send_when_llm_marks_history_older_than_one_year(self):
        fake_row = _FakeEl("Кому: hr@oldcompany.ru  Java")
        fake_thread_marker = _FakeEl("Java")

        class FakePage:
            def is_closed(self):
                return False

            def goto(self, _url, **_kw):
                pass

            def wait_for_timeout(self, _ms):
                pass

            def query_selector_all(self, sel):
                if "tr.zA" in sel and not fake_row.clicked:
                    return [fake_row]
                if "h2.hP" in sel and fake_row.clicked:
                    return [fake_thread_marker]
                return []

            def evaluate(self, _js):
                return {
                    "subject": "Java",
                    "emails": ["hr@oldcompany.ru"],
                    "messages": [{"senderEmail": "contact.lindemann@gmail.com", "participants": ["hr@oldcompany.ru"], "date": "18 июл. 2025", "body": "CV"}],
                    "fullText": "hr@oldcompany.ru"
                }

        resp_old = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='{"last_message_date": "2025-07-18", "is_within_last_year": false, "is_hiring_related": true, "reason": "Письмо от 2025-07-18 старше 365 дней", "should_skip": true}',
                reasoning_content=""
            ))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=resp_old):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                page=FakePage(),
                to_email="hr@oldcompany.ru",
                company="OldCompany",
                llm_client=MagicMock(),
                model_name="test-model"
            )

        self.assertFalse(has_hist)
        self.assertIn("не препятствует", reason)

    def test_email_skip_marks_outcome_meta_and_does_not_fail_queue(self):
        from agents import deferred_agent

        outcome_meta = {}
        fake_page_alive = MagicMock()
        fake_page_alive.is_closed.return_value = False
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=True):
            ok, reason = email_sender._execute_gmail_flow_on_page(
                page=fake_page_alive,
                to_email="hr@oldcompany.ru",
                vacancy_title="Senior Java Developer",
                company="OldCompany",
                cover_letter="Добрый день!",
                outcome_meta=outcome_meta,
            )
        self.assertFalse(ok)
        self.assertTrue(outcome_meta.get("skipped"))
        self.assertIn("Пропущено:", reason)

        fake_page = MagicMock()
        fake_page.is_closed.return_value = False
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]
        fake_p = MagicMock()
        fake_p.chromium.launch_persistent_context.return_value = fake_ctx

        tasks = [{
            "queue_id": 301,
            "to_email": "hr@oldcompany.ru",
            "vacancy_title": "Senior Java Developer",
            "company": "OldCompany",
            "cover_letter": "Добрый день!",
            "cv_pdf_path": "",
            "vac_url": "https://example.com/job/1",
            "score": 8,
            "lang": "ru",
            "platform": "Example (Email)",
        }]

        with patch("agents.email_sender.auth_cleanup_lock"), \
             patch("agents.email_sender.launch_auth_browser", return_value=fake_ctx), \
             patch("agents.email_sender.inject_platform_cookies"), \
             patch("agents.email_sender.Stealth", return_value=MagicMock()), \
             patch("agents.email_sender.is_context_alive", return_value=True), \
             patch("agents.email_sender.ensure_gmail_page", return_value=fake_page), \
             patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=True), \
             patch("core.logger.log_application") as mock_log, \
             patch("core.error_reporter.report_failure_incident") as mock_report:
            res_tasks = email_sender.batch_send_gmail_applications(
                tasks=tasks,
                streamer=MagicMock(),
                playwright_instance=fake_p,
            )

        self.assertEqual(len(res_tasks), 1)
        self.assertFalse(res_tasks[0]["success"])
        self.assertTrue(res_tasks[0]["skipped"])
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args.kwargs["status"], "ПРОПУЩЕНО")
        mock_report.assert_not_called()

        fake_queue_items = [{
            "id": 301,
            "source": "example",
            "target": "hr@oldcompany.ru",
            "title": "Senior Java Developer",
            "company": "OldCompany",
            "cover_letter": "Добрый день!",
            "pdf_path": "",
            "vac_url": "https://example.com/job/1",
            "score": 8,
            "lang": "ru",
        }]
        with patch("core.db.get_pending_queue_items", return_value=fake_queue_items), \
             patch("agents.email_sender.batch_send_gmail_applications", return_value=res_tasks), \
             patch("core.db.mark_queue_item_status") as mock_mark, \
             patch("core.error_reporter.report_failure_incident") as mock_report_deferred:
            sent_cnt = deferred_agent.run_deferred_email(source="example")

        self.assertEqual(sent_cnt, 0)
        mock_mark.assert_called_once_with(
            301,
            "dismissed",
            "Пропущено: В истории откликов за последний год уже зафиксирована успешная отправка на hr@oldcompany.ru",
        )
        mock_report_deferred.assert_not_called()


class TestTelegramHistoryCheck(unittest.TestCase):
    def test_extract_chat_history_includes_dates_and_attachments(self):
        ts_sample = str(int(datetime(2026, 11, 10, 14, 23).timestamp()))

        class FakeTgPage:
            def evaluate(self, _js):
                return [
                    {
                        "isOut": True,
                        "text": "Добрый день! [Файл: Aleksandr_Lindemann_CV_ru.pdf]",
                        "time_text": "14:23",
                        "time_title": "10 November 2026, 14:23:00",
                        "group_date": "10 ноября",
                        "timestamp": ts_sample,
                    }
                ]

        history = telegram_sender.extract_chat_history(FakeTgPage())
        self.assertIn("2026-11-10 14:23", history)
        self.assertIn("Aleksandr_Lindemann_CV_ru.pdf", history)
        self.assertIn("Александр (Соискатель)", history)

    def test_telegram_skips_when_db_has_recent_outreach(self):
        with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
             patch("core.db.check_applied_by_telegram", return_value=(True, "В очереди уже отправлено")):
            ok, reason = telegram_sender._execute_telegram_flow_on_page(
                page=MagicMock(),
                username="@hr_recruiter",
                message_text="Привет",
                skip_navigation=True,
            )
        self.assertFalse(ok)
        self.assertIn("Пропущено:", reason)

    def test_analyze_recruiter_chat_history_allows_send_for_old_dialogue_even_if_should_skip_inconsistent(self):
        captured = {}

        def fake_completion(_client, **kwargs):
            captured["prompt"] = kwargs["messages"][1]["content"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(
                    content=json.dumps({
                        "last_message_date": "2025-07-18",
                        "is_within_last_year": False,
                        "is_work_related": True,
                        "reason": "Последнее сообщение 2025-07-18 старше порога 365 дней",
                        "summary": "Обсуждали вакансию в 2025",
                        "has_question": True,
                        "reply_text": "Ответ на старый вопрос",
                        "should_skip": True,
                    }, ensure_ascii=False),
                    reasoning_content="",
                ))]
            )

        with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
             patch("core.llm.load_qa_answers", return_value={"answers": {}}), \
             patch("core.llm.get_candidate_profile", return_value={}):
            res = llm.analyze_recruiter_chat_history(
                client=MagicMock(),
                model_name="test-model",
                chat_history_text="[Рекрутер | 2025-07-18 12:00]: Привет, актуальна ли позиция?",
                vacancy_title="Senior Java Developer",
                company="Venga",
            )

        self.assertFalse(res["should_skip"])
        self.assertFalse(res["has_question"])
        self.assertEqual(res["reply_text"], "")
        expected_cutoff = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
        self.assertIn(expected_cutoff, captured["prompt"])
        self.assertLess(captured["prompt"].index('"is_within_last_year"'), captured["prompt"].index('"should_skip"'))

    def test_analyze_recruiter_chat_history_skips_when_within_one_year(self):
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({
                    "last_message_date": "2026-10-15",
                    "is_within_last_year": True,
                    "is_work_related": True,
                    "reason": "Общение 2026-10-15 было менее 365 дней назад",
                    "summary": "Резюме уже отправлено",
                    "has_question": False,
                    "reply_text": "",
                    "should_skip": True,
                }, ensure_ascii=False),
                reasoning_content="",
            ))]
        )

        with patch("core.llm.safe_chat_completion", return_value=fake_resp), \
             patch("core.llm.load_qa_answers", return_value={"answers": {}}), \
             patch("core.llm.get_candidate_profile", return_value={}):
            res = llm.analyze_recruiter_chat_history(
                client=MagicMock(),
                model_name="test-model",
                chat_history_text="[Александр (Соискатель) | 2026-10-15 10:00]: Добрый день, вот резюме",
                vacancy_title="Senior Java Developer",
                company="Acme",
            )

        self.assertTrue(res["should_skip"])

    def test_telegram_skip_marks_outcome_meta_and_does_not_fail_queue(self):
        from agents import deferred_agent

        outcome_meta = {}
        with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
             patch("core.db.check_applied_by_telegram", return_value=(True, "Сообщение успешно отправлено в ЛС Telegram Web")):
            ok, reason = telegram_sender._execute_telegram_flow_on_page(
                page=MagicMock(),
                username="@ksynveres",
                message_text="Привет",
                skip_navigation=True,
                outcome_meta=outcome_meta,
            )
        self.assertFalse(ok)
        self.assertTrue(outcome_meta.get("skipped"))
        self.assertIn("Сообщение успешно отправлено в ЛС Telegram Web", reason)

        fake_page = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]
        fake_p = MagicMock()
        fake_p.chromium.launch_persistent_context.return_value = fake_ctx

        tasks = [{
            "queue_id": 203,
            "target": "@ksynveres",
            "vacancy_title": "Senior Fullstack Software Engineer (Kafka Streams)",
            "company": "Elinext",
            "message_text": "Добрый день!",
            "vac_url": "https://hirify.me/jobs/1516251-senior-fullstack-software-engineer-kafka-streams",
            "score": 8,
            "lang": "ru",
            "platform": "Hirify (Telegram)",
        }]

        with patch("agents.telegram_sender.cleanup_stale_singleton_lock"), \
             patch("agents.telegram_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.telegram_sender.get_llm_client", return_value=MagicMock()), \
             patch("agents.telegram_sender.Stealth", return_value=MagicMock()), \
             patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
             patch("core.db.check_applied_by_telegram", return_value=(True, "Сообщение успешно отправлено в ЛС Telegram Web")), \
             patch("core.logger.log_application") as mock_log, \
             patch("core.error_reporter.report_failure_incident") as mock_report:
            res_tasks = telegram_sender.batch_send_telegram_applications(
                tasks=tasks,
                streamer=MagicMock(),
                playwright_instance=fake_p,
            )

        self.assertEqual(len(res_tasks), 1)
        self.assertFalse(res_tasks[0]["success"])
        self.assertTrue(res_tasks[0]["skipped"])
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args.kwargs["status"], "ПРОПУЩЕНО")
        mock_report.assert_not_called()

        fake_queue_items = [{
            "id": 203,
            "source": "hirify",
            "target": "@ksynveres",
            "title": "Senior Fullstack Software Engineer (Kafka Streams)",
            "company": "Elinext",
            "cover_letter": "Добрый день!",
            "pdf_path": "",
            "vac_url": "https://hirify.me/jobs/1516251-senior-fullstack-software-engineer-kafka-streams",
            "score": 8,
            "lang": "ru",
        }]
        with patch("core.db.get_pending_queue_items", return_value=fake_queue_items), \
             patch("agents.telegram_sender.batch_send_telegram_applications", return_value=res_tasks), \
             patch("core.db.mark_queue_item_status") as mock_mark, \
             patch("core.error_reporter.report_failure_incident") as mock_report_deferred:
            sent_cnt = deferred_agent.run_deferred_telegram(source="hirify")

        self.assertEqual(sent_cnt, 0)
        mock_mark.assert_called_once_with(203, "dismissed", "Пропущено: Сообщение успешно отправлено в ЛС Telegram Web")
        mock_report_deferred.assert_not_called()

    def test_telegram_llm_error_is_not_treated_as_skip(self):
        outcome_meta = {}
        fake_page = MagicMock()
        with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
             patch("core.db.check_applied_by_telegram", return_value=(False, "")), \
             patch("agents.telegram_sender.detect_telegram_chat_peer_type", return_value=("user", "")), \
             patch("agents.telegram_sender.find_writable_chat_input", return_value=MagicMock()), \
             patch("agents.telegram_sender._get_active_chat_header_meta", return_value={"bubbles": 1}), \
             patch("agents.telegram_sender.extract_chat_history", return_value="[Рекрутер | 2026-11-01]: Привет"), \
             patch("agents.telegram_sender.analyze_recruiter_chat_history", return_value={"should_skip": True, "is_error": True, "reason": "Сбой LLM"}):
            ok, _reason = telegram_sender._execute_telegram_flow_on_page(
                page=fake_page,
                username="@ksynveres",
                message_text="Привет",
                llm_client=MagicMock(),
                skip_navigation=True,
                outcome_meta=outcome_meta,
            )
        self.assertFalse(ok)
        self.assertFalse(outcome_meta.get("skipped", False))

    def test_telegram_hydration_ambiguous_restricted_waits_before_failing(self):
        fake_page = MagicMock()
        fake_input = MagicMock()
        peer_states = [
            ("restricted", "Поле ввода недоступно для редактирования (contenteditable=false или скрыто)"),
            ("restricted", "Поле ввода недоступно для редактирования (contenteditable=false или скрыто)"),
            ("user", "Личный контакт рекрутера"),
            ("user", "Личный контакт рекрутера"),
        ]
        with patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={}), \
             patch("core.db.check_applied_by_telegram", return_value=(False, "")), \
             patch("agents.telegram_sender.detect_telegram_chat_peer_type", side_effect=peer_states) as mock_detect, \
             patch("agents.telegram_sender.find_writable_chat_input", side_effect=[None, None, fake_input, fake_input]), \
             patch("agents.telegram_sender._get_active_chat_header_meta", return_value={"bubbles": 1, "outCount": 0}), \
             patch("agents.telegram_sender.extract_chat_history", return_value=""), \
             patch("agents.telegram_sender._get_active_chat_send_state", side_effect=[{"outCount": 0, "inputText": "Привет"}, {"outCount": 1, "inputText": ""}]), \
             patch("agents.telegram_sender.update_telegram_contacts_cache"):
            ok, reason = telegram_sender._execute_telegram_flow_on_page(
                page=fake_page,
                username="@real_recruiter",
                message_text="Привет",
                skip_navigation=True,
                outcome_meta={},
            )
        self.assertTrue(ok, reason)
        self.assertGreaterEqual(mock_detect.call_count, 3)

    def test_send_telegram_message_propagates_outcome_meta_on_restricted(self):
        fake_page = MagicMock()
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]
        fake_p = MagicMock()
        fake_p.chromium.launch_persistent_context.return_value = fake_ctx
        meta = {}
        with patch("agents.telegram_sender.cleanup_stale_singleton_lock"), \
             patch("agents.telegram_sender.Stealth", return_value=MagicMock()), \
             patch("agents.telegram_sender.load_telegram_contacts_cache", return_value={
                 "thepartnerkin": {"status": "restricted", "reason": "Поле ввода недоступно для редактирования"}
             }):
            ok, reason = telegram_sender.send_telegram_message(
                contact_str="tg://resolve?domain=thepartnerkin",
                message_text="Добрый день!",
                playwright_instance=fake_p,
                outcome_meta=meta,
            )
        self.assertFalse(ok)
        self.assertTrue(meta.get("skipped"))
        self.assertEqual(meta.get("skip_reason"), "restricted")
        self.assertIn("restricted", reason)


class TestGmailComposeLifecycle(unittest.TestCase):
    def _make_compose_page(
        self,
        *,
        initial_overlay=False,
        fields_delay_ticks=0,
        missing_body=False,
        intercept_first_click=False,
    ):
        state = {
            "compose_open": initial_overlay,
            "ticks_since_open": 10 if initial_overlay else 0,
            "sent": False,
            "to_value": "",
            "subj_value": "",
            "body_html": "",
            "discard_clicks": 0,
            "compose_clicks": 0,
            "send_clicks": 0,
            "adv_search_clicks": 0,
        }

        class FakeEl:
            def __init__(self, kind):
                self.kind = kind

            def is_visible(self):
                if self.kind in ("compose_dlg", "discard_btn", "send_btn", "to_field", "subj_field", "body_field"):
                    if not state["compose_open"]:
                        return False
                    if self.kind in ("to_field", "subj_field", "body_field", "send_btn"):
                        if self.kind == "body_field" and missing_body:
                            return False
                        return state["ticks_since_open"] >= fields_delay_ticks
                    return True
                return True

            def click(self, **_kw):
                if self.kind == "compose_btn":
                    state["compose_clicks"] += 1
                    if (intercept_first_click and state["compose_clicks"] == 1) or state["compose_open"]:
                        state["compose_open"] = True
                        raise Exception(
                            'ElementHandle.click: Timeout 30000ms exceeded.\n'
                            '- <div id=":py" class="aoI" role="region" aria-label="Новое сообщение">…</div> '
                            'from <div class="aSs">…</div> subtree intercepts pointer events'
                        )
                    state["compose_open"] = True
                    state["ticks_since_open"] = 0
                elif self.kind == "discard_btn":
                    state["discard_clicks"] += 1
                    state["compose_open"] = False
                    state["ticks_since_open"] = 0
                elif self.kind == "send_btn":
                    state["send_clicks"] += 1
                    state["sent"] = True
                    state["compose_open"] = False
                elif self.kind == "adv_search":
                    state["adv_search_clicks"] += 1

            def fill(self, val):
                if self.kind == "to_field":
                    state["to_value"] = val
                elif self.kind == "subj_field":
                    state["subj_value"] = val

            def press(self, _key):
                pass

            def query_selector_all(self, sel):
                return self_page.query_selector_all(sel)

            def query_selector(self, sel):
                return self_page.query_selector(sel)

        class FakeComposePage:
            def __init__(self):
                self.url = "https://mail.google.com/mail/u/0/#inbox"
                self.keyboard = MagicMock()

            def is_closed(self):
                return False

            def wait_for_timeout(self, _ms):
                if state["compose_open"]:
                    state["ticks_since_open"] += 1

            def evaluate(self, js, arg=None):
                if isinstance(arg, list) and len(arg) == 2:
                    state["body_html"] = arg[1]
                return None

            def query_selector_all(self, sel):
                if 'div.aoI[role="region"]' in sel or 'div[data-compose-id]' in sel:
                    return [FakeEl("compose_dlg")] if state["compose_open"] else []
                if 'Удалить черновик' in sel or 'Discard draft' in sel:
                    return [FakeEl("discard_btn")] if state["compose_open"] else []
                if 'div[role="button"]:has-text("Написать")' in sel:
                    return [FakeEl("compose_btn")]
                if 'Кому' in sel or 'peoplekit-id' in sel:
                    return [FakeEl("to_field")] if state["compose_open"] and state["ticks_since_open"] >= fields_delay_ticks else []
                if 'subjectbox' in sel:
                    return [FakeEl("subj_field")] if state["compose_open"] and state["ticks_since_open"] >= fields_delay_ticks else []
                if 'Текст письма' in sel or 'contenteditable="true"' in sel:
                    if missing_body:
                        return []
                    return [FakeEl("body_field")] if state["compose_open"] and state["ticks_since_open"] >= fields_delay_ticks else []
                if 'Отправить' in sel:
                    return [FakeEl("send_btn")] if state["compose_open"] and state["ticks_since_open"] >= fields_delay_ticks else []
                return []

            def query_selector(self, sel):
                if '[gh="sda"]' in sel:
                    return FakeEl("adv_search")
                if 'Письмо отправлено' in sel:
                    return FakeEl("toast") if state["sent"] else None
                els = self.query_selector_all(sel)
                return els[0] if els else None

        self_page = FakeComposePage()
        return self_page, state

    def test_dismisses_stale_compose_overlay_before_clicking_compose(self):
        page, state = self._make_compose_page(initial_overlay=True, fields_delay_ticks=2)
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("agents.email_sender.check_gmail_history_for_contact", return_value=(False, "Предыдущих писем не найдено")):
            ok, reason = email_sender._execute_gmail_flow_on_page(
                page=page,
                to_email="rabota@otpbank.ru",
                vacancy_title="Senior Java developer",
                company="ОТП Банк",
                cover_letter="Добрый день!",
                cv_pdf_path="/nonexistent/cv.pdf",
            )
        self.assertTrue(ok, reason)
        self.assertEqual(state["discard_clicks"], 1)
        self.assertEqual(state["to_value"], "rabota@otpbank.ru")
        self.assertIn("ОТП Банк", state["subj_value"])
        self.assertIn("Добрый день!", state["body_html"])
        self.assertEqual(state["send_clicks"], 1)
        self.assertEqual(state["adv_search_clicks"], 0)

    def test_waits_for_delayed_compose_fields_beyond_2s(self):
        page, state = self._make_compose_page(initial_overlay=False, fields_delay_ticks=8)
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("agents.email_sender.check_gmail_history_for_contact", return_value=(False, "Предыдущих писем не найдено")):
            ok, reason = email_sender._execute_gmail_flow_on_page(
                page=page,
                to_email="yulia.hodenko@yandex.ru",
                vacancy_title="Senior Developer / Architect (Java / Go)",
                company="Х5",
                cover_letter="Здравствуйте!",
                cv_pdf_path="/nonexistent/cv.pdf",
            )
        self.assertTrue(ok, reason)
        self.assertEqual(state["to_value"], "yulia.hodenko@yandex.ru")
        self.assertEqual(state["send_clicks"], 1)

    def test_failed_compose_cleans_up_overlay_for_next_email_in_batch(self):
        page_bad, state_bad = self._make_compose_page(initial_overlay=False, fields_delay_ticks=0, missing_body=True)
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("agents.email_sender.check_gmail_history_for_contact", return_value=(False, "Предыдущих писем не найдено")):
            ok1, reason1 = email_sender._execute_gmail_flow_on_page(
                page=page_bad,
                to_email="yulia.hodenko@yandex.ru",
                vacancy_title="Java",
                company="Х5",
                cover_letter="Привет",
                cv_pdf_path="/nonexistent/cv.pdf",
            )
        self.assertFalse(ok1)
        self.assertIn("Поле ввода текста письма Gmail не найдено", reason1)
        self.assertFalse(state_bad["compose_open"])
        self.assertGreaterEqual(state_bad["discard_clicks"], 1)

    def test_recovers_if_unexpected_overlay_intercepts_compose_click(self):
        page, state = self._make_compose_page(initial_overlay=False, fields_delay_ticks=1, intercept_first_click=True)
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("agents.email_sender.check_gmail_history_for_contact", return_value=(False, "Предыдущих писем не найдено")):
            ok, reason = email_sender._execute_gmail_flow_on_page(
                page=page,
                to_email="hr@company.ru",
                vacancy_title="Java",
                company="Company",
                cover_letter="Добрый день!",
                cv_pdf_path="/nonexistent/cv.pdf",
            )
        self.assertTrue(ok, reason)
        self.assertEqual(state["compose_clicks"], 2)
        self.assertGreaterEqual(state["discard_clicks"], 1)
        self.assertEqual(state["send_clicks"], 1)


class TestAtsQueueFirstFailureStaysPending(unittest.TestCase):
    """Сбой загрузки страницы (например, ERR_CONNECTION_CLOSED на LinkedIn) не должен убирать
    элемент из очереди при первом обращении — только при повторном сбое."""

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

    def _insert_pending_item(self):
        now_iso = datetime.now().isoformat()
        with db.get_connection() as conn:
            conn.execute("""
                INSERT INTO multichannel_queue
                    (source, channel_type, target, vac_url, title, company, cover_letter, pdf_path, score, lang, status, created_at, updated_at)
                VALUES ('hirify', 'ats', 'https://www.linkedin.com/jobs/view/4493897510/', 'https://hirify.me/jobs/123',
                        'Full-Stack Software Engineer', 'Syberry CIS', '', '', 9, 'en', 'pending', ?, ?)
            """, (now_iso, now_iso))
            return conn.execute("SELECT id FROM multichannel_queue").fetchone()["id"]

    def test_first_load_failure_keeps_pending_and_second_failure_marks_failed(self):
        from ats import ats_handler
        from ats.platform_router import RouteOutcome

        q_id = self._insert_pending_item()
        failed_outcome = RouteOutcome(
            success=False, status="failed", platform_key="linkedin", platform_label="LinkedIn",
            reason="Не удалось загрузить сайт (https://www.linkedin.com/jobs/view/4493897510/): Page.goto: net::ERR_CONNECTION_CLOSED",
            title="Full-Stack Software Engineer", company="Syberry CIS",
            final_url="https://www.linkedin.com/jobs/view/4493897510/", score=9, lang="en",
        )
        cfg_stub = {"min_fit_score": 7, "cv_files": {"en": "/tmp/cv_en.pdf"}, "cover_letters": {"en": "Hello!"}}

        def run_queue_once():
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

        sent, mock_rep = run_queue_once()
        self.assertEqual(sent, 0)
        item = db.get_queue_item_by_id(q_id)
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["fail_count"], 1)
        self.assertIn("ERR_CONNECTION_CLOSED", item["error_msg"] or "")
        mock_rep.assert_not_called()

        sent, mock_rep = run_queue_once()
        self.assertEqual(sent, 0)
        item = db.get_queue_item_by_id(q_id)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["fail_count"], 2)
        mock_rep.assert_called_once()


class TestFailedApplicationsInDeferredQueue(unittest.TestCase):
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

    def test_failed_application_enqueues_and_resolves_on_success(self):
        from core import logger as app_logger

        vac_url = "https://hh.ru/vacancy/999888777"
        with patch("core.logger._maybe_report_failure_incident"), \
             patch("core.logger._get_min_fit_score", return_value=7):
            app_logger.log_application(
                platform="HeadHunter",
                title="Senior Java Developer",
                company="Acme",
                url=vac_url,
                score=8,
                lang="ru",
                status="НЕ УДАЛОСЬ",
                reason="Кнопка отправки не сработала",
                cover_letter="Добрый день!",
            )

        counts = db.get_queue_counts(status="pending")
        self.assertEqual(counts.get("failed"), 1)
        items = db.get_deferred_queue_items(channel_type="failed")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["vac_url"], vac_url)
        self.assertIn("Кнопка отправки", items[0]["error_msg"])

        with patch("core.logger._maybe_report_failure_incident"), \
             patch("core.logger._get_min_fit_score", return_value=7):
            app_logger.log_application(
                platform="HeadHunter",
                title="Senior Java Developer",
                company="Acme",
                url=vac_url,
                score=8,
                lang="ru",
                status="Успешно",
                reason="Отклик отправлен",
            )

        counts_after = db.get_queue_counts(status="pending")
        self.assertEqual(counts_after.get("failed"), 0)

    def test_stages_api_excludes_retry_failed_and_exposes_deferred_failed(self):
        import app_server

        self.assertNotIn("retry_failed", app_server.DEFAULT_STAGE_ORDER)
        self.assertNotIn("retry_failed", app_server.STAGES_CONFIG)
        self.assertIn("deferred_failed", app_server.STAGES_CONFIG)

        payload = app_server.get_stages()
        stage_ids = [s["id"] for s in payload["stages"]]
        self.assertNotIn("retry_failed", stage_ids)
        deferred_sub_ids = [sub["id"] for sub in payload["deferred"]["substages"]]
        self.assertIn("deferred_failed", deferred_sub_ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
