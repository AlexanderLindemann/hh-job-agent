#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты гарантии наличия названия вакансии в каждом сопроводительном письме:
1. ensure_vacancy_in_cover_letter() и format_custom_cover_letter() (RU/EN, приветствия, подпись, дедупликация, идемпотентность).
2. Промпт _build_cover_letter_rules_block() и сквозной analyze_vacancy() с замоканным инференсом LLM.
3. Отправители (Telegram / Email) и эндпоинт /api/deferred_messages на реальной временной SQLite.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import db
from core import llm


class TestEnsureVacancyInCoverLetter(unittest.TestCase):
    def test_ru_template_with_english_vacancy_title(self):
        raw = "Добрый день!\nПрошу рассмотреть мое резюме:\nhttps://aleksandrs.store/cv"
        res = llm.ensure_vacancy_in_cover_letter(raw, "Senior Java Developer", lang="ru")
        lines = res.splitlines()
        self.assertEqual(lines[0], "Добрый день!")
        self.assertEqual(lines[1], "Откликаюсь на вакансию «Senior Java Developer».")
        self.assertIn("Прошу рассмотреть мое резюме:", res)

    def test_ru_inline_greeting_splits_cleanly(self):
        raw = "Здравствуйте, имею 7 лет опыта на Java и Spring Boot."
        res = llm.ensure_vacancy_in_cover_letter(raw, "Java Backend Developer", lang="ru")
        lines = res.splitlines()
        self.assertEqual(lines[0], "Здравствуйте,")
        self.assertEqual(lines[1], "Откликаюсь на вакансию «Java Backend Developer».")
        self.assertEqual(lines[2], "Имею 7 лет опыта на Java и Spring Boot.")

    def test_en_letter_inserts_english_position_line_ignoring_signature(self):
        raw = (
            "Hello!\n"
            "My resume is available for your review at:\n"
            "https://aleksandrs.store/cv\n\n"
            "Best regards,\n"
            "Aleksandr Lindemann\n"
            "Senior Java Backend Developer"
        )
        res = llm.ensure_vacancy_in_cover_letter(raw, "Senior Java Backend Developer", lang="en")
        lines = res.splitlines()
        self.assertEqual(lines[0], "Hello!")
        self.assertEqual(lines[1], "Applying for the Senior Java Backend Developer position.")

    def test_en_title_ending_with_position_or_role_not_doubled(self):
        res = llm.ensure_vacancy_in_cover_letter("Hello!\nI build highload systems.", "Backend Lead role", lang="en")
        self.assertIn("Applying for the Backend Lead role.", res)
        self.assertNotIn("role position", res)

    def test_no_duplication_when_vacancy_already_mentioned(self):
        existing_ru = "Добрый день!\nОткликаюсь на вакансию Senior Java-разработчика, имею опыт с Kafka."
        self.assertEqual(
            llm.ensure_vacancy_in_cover_letter(existing_ru, "Senior Java-разработчик", lang="ru"),
            existing_ru,
        )

        existing_paren = "Hello!\nApplying for Senior Java Engineer, 8 years with Spring Boot."
        self.assertEqual(
            llm.ensure_vacancy_in_cover_letter(existing_paren, "Senior Java Engineer (Remote, EU)", lang="en"),
            existing_paren,
        )

    def test_idempotency(self):
        raw = "Добрый день! У меня большой опыт с Java и Kafka."
        once = llm.ensure_vacancy_in_cover_letter(raw, "Lead Java Engineer", lang="ru")
        twice = llm.ensure_vacancy_in_cover_letter(once, "Lead Java Engineer", lang="ru")
        self.assertEqual(once, twice)

    def test_strips_redundant_prefix_and_ignores_generic_placeholders(self):
        res = llm.ensure_vacancy_in_cover_letter("Добрый день!\nГотов обсудить задачи.", "Вакансия: Go Developer", lang="ru")
        self.assertIn("Откликаюсь на вакансию «Go Developer».", res)
        self.assertNotIn("Вакансия:", res)

        raw = "Добрый день!\nГотов обсудить задачи."
        self.assertEqual(llm.ensure_vacancy_in_cover_letter(raw, "Вакансия", lang="ru"), raw)
        self.assertEqual(llm.ensure_vacancy_in_cover_letter(raw, "", lang="ru"), raw)
        self.assertEqual(llm.ensure_vacancy_in_cover_letter("", "Java Developer", lang="ru"), "")

    def test_format_custom_cover_letter_with_vacancy_title_and_minimal_body(self):
        raw_tpl = (
            "Добрый день!\n"
            "Прошу рассмотреть мое резюме:\n"
            "https://aleksandrs.store/cv\n\n"
            "telegram: https://t.me/A_lindemann\n"
            "email: contact.lindemann@gmail.com"
        )
        formatted = llm.format_custom_cover_letter(raw_tpl, lang="ru", vacancy_title="Kotlin Backend Developer")
        self.assertIn("Добрый день!", formatted)
        self.assertIn("Откликаюсь на вакансию «Kotlin Backend Developer».", formatted)
        self.assertIn("Прошу рассмотреть мое резюме", formatted)

        minimal = llm.format_custom_cover_letter("Добрый день!", lang="ru", vacancy_title="Tech Lead")
        self.assertTrue(minimal.startswith("Добрый день!\nОткликаюсь на вакансию «Tech Lead»."))

    def test_language_follows_letter_text_even_if_lang_param_mismatched(self):
        ru_body = "Добрый день!\nПрошу рассмотреть мое резюме, 7 лет опыта на Java."
        res = llm.ensure_vacancy_in_cover_letter(ru_body, "Senior Java Developer", lang="en")
        self.assertIn("Откликаюсь на вакансию «Senior Java Developer».", res)
        self.assertNotIn("Applying for", res)


class TestAnalyzeVacancyCoverLetterChain(unittest.TestCase):
    def test_rules_block_mentions_vacancy_title(self):
        block = llm._build_cover_letter_rules_block(is_international=False, vacancy_title="Staff Java Engineer")
        self.assertIn("Staff Java Engineer", block)
        self.assertIn("ОБЯЗАТЕЛЬНО", block)

    def test_analyze_vacancy_guarantees_title_even_when_llm_omits_it(self):
        market_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "market_scope": "rf_domestic",
                "language": "ru",
                "reason": "Российская компания",
            })))]
        )
        score_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "is_target_stack": True,
                "is_primary_stack": True,
                "has_ai_or_llm_component": False,
                "role_type": "developer",
                "language": "ru",
                "schedule_in_text": "remote",
                "schedule_conflicts_with_profile": False,
                "fit_score": 9,
                "verdict": "Отличное совпадение по стеку Java/Spring.",
                "cover_letter": "Добрый день! Имею 7 лет опыта разработки высоконагруженных микросервисов на Java и Spring Boot.",
            })))]
        )

        calls = []

        def fake_chat_completion(*args, **kwargs):
            calls.append((args, kwargs))
            return market_resp if len(calls) == 1 else score_resp

        with patch.object(llm, "safe_chat_completion", side_effect=fake_chat_completion), \
             patch.object(llm, "load_qa_answers", return_value={"answers": []}):
            res = llm.analyze_vacancy(
                client=object(),
                model_name="test-model",
                vacancy_title="Senior Java / Kotlin Developer",
                company_name="Acme Tech",
                vacancy_text="Ищем Senior Java / Kotlin Developer для разработки высоконагруженных сервисов на Spring Boot и Kafka.",
                resume_text="Senior Java/Kotlin Developer, 7 лет опыта.",
            )

        self.assertEqual(res["fit_score"], 9)
        self.assertIn("Senior Java / Kotlin Developer", res["cover_letter"])
        # Промпт скоринга тоже получил точное название вакансии в правилах cover_letter
        score_args, score_kwargs = calls[1]
        score_messages = score_kwargs.get("messages") if "messages" in score_kwargs else score_args[2]
        score_prompt = score_messages[1]["content"]
        self.assertIn("«Senior Java / Kotlin Developer»", score_prompt)


class TestDeferredApiAndSendersCoverLetter(unittest.TestCase):
    def setUp(self):
        db.close_thread_connection()
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name)
        db.init_db()

    def tearDown(self):
        db.close_thread_connection()
        db.DB_PATH = self.orig_db_path
        try:
            os.unlink(self.tmp.name)
        except Exception:
            pass

    def test_deferred_messages_api_enriches_legacy_cover_letter_with_title(self):
        db.enqueue_multichannel_items([{
            "vac_url": "https://t.me/java_jobs/42",
            "title": "Senior Java Developer",
            "company": "FinTech Corp",
            "cover_letter": "Добрый день!\nПрошу рассмотреть мое резюме.",
            "pdf_path": "",
            "score": 9,
            "lang": "ru",
            "telegrams": ["@recruiter_demo"],
        }], source="telegram")
        import app_server
        resp = app_server.get_deferred_messages(include_manual=True, period="all")
        self.assertEqual(len(resp["items"]), 1)
        letter = resp["items"][0]["cover_letter"]
        self.assertIn("Откликаюсь на вакансию «Senior Java Developer».", letter)

    def test_telegram_sender_inserts_vacancy_in_cover_letter_but_not_in_question_reply(self):
        from agents import telegram_sender

        sent_texts = []

        class FakeInput:
            def is_visible(self):
                return True

        class FakePage:
            url = "https://web.telegram.org/k/#@recruiter_demo"

            def query_selector(self, sel):
                return None

            def wait_for_timeout(self, ms):
                pass

        def fake_fill(page, input_field, text, target_label=""):
            sent_texts.append(text)
            return True, 0, ""

        with patch.object(telegram_sender, "load_telegram_contacts_cache", return_value={}), \
             patch.object(telegram_sender.db, "check_applied_by_telegram", return_value=(False, "")), \
             patch.object(telegram_sender, "detect_telegram_chat_peer_type", return_value=("user", "ok")), \
             patch.object(telegram_sender, "find_writable_chat_input", return_value=FakeInput()), \
             patch.object(telegram_sender, "_get_active_chat_header_meta", return_value={"bubbles": 0}), \
             patch.object(telegram_sender, "extract_chat_history", return_value=""), \
             patch.object(telegram_sender, "_fill_active_chat_input", side_effect=fake_fill), \
             patch.object(telegram_sender, "_dispatch_and_verify_active_chat_send", return_value=True), \
             patch.object(telegram_sender, "update_telegram_contacts_cache"), \
             patch.object(telegram_sender, "update_stream"):
            ok, _ = telegram_sender._execute_telegram_flow_on_page(
                page=FakePage(),
                username="recruiter_demo",
                message_text="Добрый день! Прошу рассмотреть мое резюме.",
                cv_file=None,
                vacancy_title="Backend Java Engineer",
                company="Demo",
                skip_navigation=True,
            )
        self.assertTrue(ok)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn("Откликаюсь на вакансию «Backend Java Engineer».", sent_texts[0])

        # Когда рекрутер уже задал вопрос в чате — отправляется reply_text без навязывания "Откликаюсь на вакансию"
        sent_texts.clear()
        with patch.object(telegram_sender, "load_telegram_contacts_cache", return_value={}), \
             patch.object(telegram_sender.db, "check_applied_by_telegram", return_value=(False, "")), \
             patch.object(telegram_sender, "detect_telegram_chat_peer_type", return_value=("user", "ok")), \
             patch.object(telegram_sender, "find_writable_chat_input", return_value=FakeInput()), \
             patch.object(telegram_sender, "_get_active_chat_header_meta", return_value={"bubbles": 1}), \
             patch.object(telegram_sender, "extract_chat_history", return_value="Recruiter: Какая у вас вилка?"), \
             patch.object(telegram_sender, "analyze_recruiter_chat_history", return_value={
                 "should_skip": False,
                 "has_question": True,
                 "reply_text": "Ориентируюсь на 400к net, готов обсуждать.",
                 "reason": "question",
             }), \
             patch.object(telegram_sender, "_fill_active_chat_input", side_effect=fake_fill), \
             patch.object(telegram_sender, "_dispatch_and_verify_active_chat_send", return_value=True), \
             patch.object(telegram_sender, "update_telegram_contacts_cache"), \
             patch.object(telegram_sender, "update_stream"):
            ok2, _ = telegram_sender._execute_telegram_flow_on_page(
                page=FakePage(),
                username="recruiter_demo",
                message_text="Добрый день! Прошу рассмотреть мое резюме.",
                cv_file=None,
                vacancy_title="Backend Java Engineer",
                company="Demo",
                llm_client=object(),
                skip_navigation=True,
            )
        self.assertTrue(ok2)
        self.assertEqual(sent_texts[0], "Ориентируюсь на 400к net, готов обсуждать.")


if __name__ == "__main__":
    unittest.main()
