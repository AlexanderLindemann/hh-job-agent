#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit-тесты для проверки отложенных отправок:
1. Удаление упоминаний сайта-источника из сопроводительных писем.
2. SQLite-проверки переписки/откликов за последний год (Email + Telegram, включая кириллический статус).
3. Проверка цепочек писем через Gmail API (list_thread_ids/get_thread_parsed, parse_general_json, безопасный фолбэк при сбое LLM).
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


def _make_api_thread(thread_id="t_1", subject="Отклик на вакансию: Java",
                     sender_email="ic-hr@iteco-inno.ru", sender_name="HR",
                     date=None, body="Добрый день! Прошу рассмотреть резюме.",
                     to="contact.lindemann@gmail.com"):
    """Фейк разобранного треда Gmail API (формат core/gmail_api.get_thread_parsed)."""
    date = date or datetime(2026, 11, 24, 19, 40)
    return {
        "thread_id": thread_id,
        "subject": subject,
        "body": body,
        "snippet": body,
        "date": date,
        "date_ms": int(date.timestamp() * 1000),
        "msg_count": 1,
        "last_msg_id": "m_1",
        "labels": [],
        "headers": {"to": to, "message_id": "<m_1@example.com>", "in_reply_to": "", "references": ""},
        "messages": [{
            "msg_id": "m_1",
            "sender_name": sender_name,
            "sender_email": sender_email.lower(),
            "to": to,
            "subject": subject,
            "body": body,
            "snippet": body,
            "date": date,
            "internal_ms": int(date.timestamp() * 1000),
            "is_unread": False,
        }],
    }


class FakeGmailApiService:
    """Мок внешней границы Gmail API: треды для проверки истории и журнал отправки."""

    def __init__(self, threads=None, send_error=None):
        self.threads = threads or []
        self.send_error = send_error
        self.list_queries = []
        self.sent_messages = []

    def list_thread_ids(self, query, max_total=3):
        self.list_queries.append(query)
        return [t["thread_id"] for t in self.threads][:max_total]

    def get_thread_parsed(self, thread_id):
        for t in self.threads:
            if t["thread_id"] == thread_id:
                return t
        raise RuntimeError(f"Thread {thread_id} not found")

    def send_message(self, to, subject, text, html=None, attach_cv_path=None):
        if self.send_error:
            raise self.send_error
        self.sent_messages.append({
            "to": to, "subject": subject, "text": text,
            "html": html, "attach_cv_path": attach_cv_path,
        })
        return {"id": "sent_1"}


class TestGmailThreadHistoryCheck(unittest.TestCase):
    def test_gmail_api_threads_parsed_and_llm_skip_decision(self):
        service = FakeGmailApiService(threads=[
            _make_api_thread(
                subject="Отклик на вакансию: Java-разработчик в ИЦ АЙ-ТЕКО",
                date=datetime(2026, 11, 24, 19, 40),
                body="Добрый день! Прошу рассмотреть резюме.",
            )
        ])
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='```json\n{"last_message_date": "2026-11-24", "is_within_last_year": true, "is_hiring_related": true, "reason": "Отправлено письмо 24.11.2026", "should_skip": true}\n```',
                reasoning_content=""
            ))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=fake_resp):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                to_email="ic-hr@iteco-inno.ru",
                company="ИЦ АЙ-ТЕКО",
                service=service,
                llm_client=MagicMock(),
                model_name="test-model",
            )

        self.assertTrue(has_hist)
        self.assertIn("24.11.2026", reason)
        self.assertEqual(len(service.list_queries), 1)
        self.assertIn("ic-hr@iteco-inno.ru", service.list_queries[0])
        self.assertIn("newer_than:365d", service.list_queries[0])

    def test_gmail_llm_parse_failure_on_existing_threads_blocks_send(self):
        service = FakeGmailApiService(threads=[
            _make_api_thread(subject="Java", sender_email="ic-hr@iteco-inno.ru", body="CV")
        ])
        bad_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="not json", reasoning_content=""))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=bad_resp):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                to_email="ic-hr@iteco-inno.ru",
                company="ИЦ АЙ-ТЕКО",
                service=service,
                llm_client=MagicMock(),
                model_name="test-model",
            )

        self.assertFalse(has_hist)
        self.assertTrue(reason.startswith("Ошибка"))

    def test_gmail_allows_send_when_llm_marks_history_older_than_one_year(self):
        service = FakeGmailApiService(threads=[
            _make_api_thread(subject="Java", sender_email="hr@oldcompany.ru", date=datetime(2025, 7, 18), body="CV")
        ])
        resp_old = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                content='{"last_message_date": "2025-07-18", "is_within_last_year": false, "is_hiring_related": true, "reason": "Письмо от 2025-07-18 старше 365 дней", "should_skip": true}',
                reasoning_content=""
            ))]
        )

        with patch("core.db.check_applied_by_email", return_value=False), \
             patch("agents.email_sender.safe_chat_completion", return_value=resp_old):
            has_hist, reason = email_sender.check_gmail_history_for_contact(
                to_email="hr@oldcompany.ru",
                company="OldCompany",
                service=service,
                llm_client=MagicMock(),
                model_name="test-model",
            )

        self.assertFalse(has_hist)
        self.assertIn("не препятствует", reason)

    def test_email_skip_marks_outcome_meta_and_does_not_fail_queue(self):
        from agents import deferred_agent

        outcome_meta = {}
        service = FakeGmailApiService()
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=True):
            ok, reason = email_sender.send_application_email(
                to_email="hr@oldcompany.ru",
                vacancy_title="Senior Java Developer",
                company="OldCompany",
                cover_letter="Добрый день!",
                service=service,
                outcome_meta=outcome_meta,
            )
        self.assertFalse(ok)
        self.assertTrue(outcome_meta.get("skipped"))
        self.assertIn("Пропущено:", reason)
        self.assertEqual(service.sent_messages, [])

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

        with patch("core.gmail_api.build_service", return_value=service), \
             patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=True), \
             patch("core.logger.log_application") as mock_log, \
             patch("core.error_reporter.report_failure_incident") as mock_report:
            res_tasks = email_sender.batch_send_gmail_applications(
                tasks=tasks,
                streamer=MagicMock(),
                playwright_instance=MagicMock(),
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


class TestGmailApiSendLifecycle(unittest.TestCase):
    """Отправка откликов через Gmail API: реальная цепочка email_sender,
    мок только REST-границы (FakeGmailApiService)."""

    def setUp(self):
        self.tmp_cv = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        self.tmp_cv.write(b"%PDF-1.4 fake cv")
        self.tmp_cv.close()

    def tearDown(self):
        try:
            os.unlink(self.tmp_cv.name)
        except Exception:
            pass

    def _run_send(self, service, to_email, title, company, letter):
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=False):
            return email_sender.send_application_email(
                to_email=to_email,
                vacancy_title=title,
                company=company,
                cover_letter=letter,
                service=service,
                cv_pdf_path=self.tmp_cv.name,
            )

    def test_api_send_composes_subject_text_html_and_attachment(self):
        service = FakeGmailApiService()
        # Письмо со ссылкой на резюме — тогда build_rich_cover_letter_html добавляет карточку CV в HTML.
        letter = "Добрый день!\nПрошу рассмотреть мое резюме: https://aleksandrs.store/cv"
        ok, reason = self._run_send(service, "rabota@otpbank.ru", "Senior Java developer", "ОТП Банк", letter)
        self.assertTrue(ok, reason)
        self.assertEqual(len(service.sent_messages), 1)
        sent = service.sent_messages[0]
        self.assertEqual(sent["to"], "rabota@otpbank.ru")
        self.assertIn("Отклик на вакансию", sent["subject"])
        self.assertIn("Senior Java developer", sent["subject"])
        self.assertIn("ОТП Банк", sent["subject"])
        self.assertIn("Добрый день!", sent["text"])
        self.assertIn("Откликаюсь на вакансию", sent["text"])
        self.assertIn("aleksandrs.store/cv", sent["html"])
        self.assertEqual(sent["attach_cv_path"], self.tmp_cv.name)

    def test_api_send_failure_returns_error_reason(self):
        service = FakeGmailApiService(send_error=RuntimeError("HTTP 403: Not Authorized"))
        ok, reason = self._run_send(service, "yulia.hodenko@yandex.ru", "Senior Developer / Architect (Java / Go)", "Х5", "Здравствуйте!")
        self.assertFalse(ok)
        self.assertIn("Ошибка отправки письма", reason)
        self.assertIn("HTTP 403", reason)
        self.assertEqual(service.sent_messages, [])

    def test_batch_without_auth_marks_all_tasks_auth_required(self):
        tasks = [
            {"to_email": "a@corp.ru", "vacancy_title": "Java", "company": "A", "cover_letter": "Привет"},
            {"to_email": "b@corp.ru", "vacancy_title": "Java", "company": "B", "cover_letter": "Привет"},
        ]
        with patch("core.gmail_api.build_service", return_value=None):
            res_tasks = email_sender.batch_send_gmail_applications(tasks=tasks, streamer=MagicMock())
        self.assertEqual(len(res_tasks), 2)
        for task in res_tasks:
            self.assertFalse(task["success"])
            self.assertFalse(task["skipped"])
            self.assertTrue(task["reason"].startswith("[AUTH_REQUIRED]"))

    def test_batch_deduplicates_duplicate_email_within_batch(self):
        service = FakeGmailApiService()
        tasks = [
            {"to_email": "hr@company.ru", "vacancy_title": "Java", "company": "Company", "cover_letter": "Добрый день!", "cv_pdf_path": self.tmp_cv.name},
            {"to_email": "HR@company.ru", "vacancy_title": "Java", "company": "Company", "cover_letter": "Добрый день!", "cv_pdf_path": self.tmp_cv.name},
        ]
        with patch("agents.email_sender.load_config", return_value={"lm_studio_url": "http://localhost:1234/v1", "model_name": "test"}), \
             patch("agents.email_sender.get_llm_client", return_value=MagicMock()), \
             patch("core.db.check_applied_by_email", return_value=False), \
             patch("core.logger.log_application"):
            res_tasks = email_sender.batch_send_gmail_applications(tasks=tasks, streamer=MagicMock(), service=service)
        self.assertTrue(res_tasks[0]["success"], res_tasks[0]["reason"])
        self.assertFalse(res_tasks[1]["success"])
        self.assertTrue(res_tasks[1]["skipped"])
        self.assertIn("дубликат", res_tasks[1]["reason"])
        self.assertEqual(len(service.sent_messages), 1)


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
