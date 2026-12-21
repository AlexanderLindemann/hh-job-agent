"""
Tests for automatic queueing of employer questionnaire links (multichannel_queue,
channel 'ats') via hh_chats_processor.enqueue_interview_form_for_autofill().

Real chain: enqueue_interview_form_for_autofill -> db.add_to_multichannel_queue ->
real SQLite (temp DB). Mocked only the LLM inference boundary (analysis result / chat completion).
"""

import os
import sys
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import db
from core import llm
from agents import hh_chats_processor


def _queue_rows():
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT source, channel_type, target, title, company, vac_url, status "
            "FROM multichannel_queue ORDER BY id"
        ).fetchall()


class InterviewFormAutofillTest(unittest.TestCase):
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

    def test_form_url_from_llm_is_queued_for_autofill(self):
        """LLM вернула form_url — ссылка уходит в отложенные сообщения (канал 'ats')."""
        analysis = {
            "is_interview_or_meeting": True,
            "form_url": "https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform",
            "reason": "Рекрутер просит заполнить анкету",
        }
        queued = hh_chats_processor.enqueue_interview_form_for_autofill(
            analysis=analysis,
            company="Blue White",
            vac_title="AI Automation Specialist",
            vac_url="https://hh.ru/vacancy/140557152",
            incoming_text="Заполните анкету: https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform",
        )
        self.assertEqual(queued, 1)
        rows = _queue_rows()
        self.assertEqual(len(rows), 1)
        source, channel, target, title, company, vac_url, status = rows[0]
        self.assertEqual(source, "hh")
        self.assertEqual(channel, "ats")
        self.assertEqual(target, "https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform")
        self.assertEqual(title, "AI Automation Specialist")
        self.assertEqual(company, "Blue White")
        self.assertEqual(vac_url, "https://hh.ru/vacancy/140557152")
        self.assertEqual(status, "pending")

    def test_fallback_extracts_link_when_llm_form_url_is_null(self):
        """form_url=null, но сообщение помечено как интервью и содержит ссылку — ссылка извлекается."""
        analysis = {
            "is_interview_or_meeting": True,
            "form_url": None,
            "reason": "Приглашение заполнить анкету",
        }
        queued = hh_chats_processor.enqueue_interview_form_for_autofill(
            analysis=analysis,
            company="Пролеум",
            vac_title="Разработчик ИИ-агентов",
            vac_url="https://hh.ru/vacancy/123",
            incoming_text="Пожалуйста, заполните анкету по ссылке: https://forms.gle/9ZxAbCdEf123.",
        )
        self.assertEqual(queued, 1)
        rows = _queue_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], "https://forms.gle/9ZxAbCdEf123")

    def test_link_not_queued_without_llm_interview_flag(self):
        """form_url=null и сообщение НЕ помечено как интервью — ссылка в очередь не попадает."""
        analysis = {
            "is_interview_or_meeting": False,
            "form_url": None,
            "reason": "Обычное сообщение",
        }
        queued = hh_chats_processor.enqueue_interview_form_for_autofill(
            analysis=analysis,
            company="Какая-то компания",
            vac_title="Вакансия",
            vac_url="https://hh.ru/vacancy/999",
            incoming_text="Загляните к нам: https://example.com/careers",
        )
        self.assertEqual(queued, 0)
        self.assertEqual(_queue_rows(), [])

    def test_duplicate_form_upserts_single_pending_row(self):
        """Повторная постановка той же формы — одна строка в очереди (upsert, статус не terminal)."""
        analysis = {
            "is_interview_or_meeting": True,
            "form_url": "https://acme.typeform.com/to/xyz789",
            "reason": "Анкета",
        }
        kwargs = dict(
            analysis=analysis,
            company="Acme",
            vac_title="AI Engineer",
            vac_url="https://hh.ru/vacancy/555",
            incoming_text="Заполните: https://acme.typeform.com/to/xyz789",
        )
        self.assertEqual(hh_chats_processor.enqueue_interview_form_for_autofill(**kwargs), 1)
        self.assertEqual(hh_chats_processor.enqueue_interview_form_for_autofill(**kwargs), 1)
        rows = _queue_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][6], "pending")

    def test_analyze_prompt_instructs_llm_to_copy_form_url(self):
        """Промпт analyze_and_reply_hh_chat требует от модели скопировать ссылку анкеты в form_url."""
        captured = {}

        def fake_completion(client, **kwargs):
            captured["prompt"] = kwargs["messages"][1]["content"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                    "is_rejection": False,
                    "is_canned_ack": False,
                    "is_interview_or_meeting": True,
                    "is_unknown_question": False,
                    "has_question": False,
                    "question_summary": "",
                    "needs_reply": False,
                    "action_type": "none",
                    "selected_option": None,
                    "reply_text": "",
                    "form_url": "https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform",
                    "reason": "Просьба заполнить анкету",
                }, ensure_ascii=False)))]
            )

        with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
             patch("core.llm.log_question_to_queue"), \
             patch("core.llm.auto_learn_and_save_qa_answer"):
            res = llm.analyze_and_reply_hh_chat(
                client=object(),
                model_name="test-model",
                vacancy_title="AI Automation Specialist",
                company="Blue White",
                incoming_messages_text="Здравствуйте! Заполните, пожалуйста, анкету: https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform",
                full_chat_text="",
                resume_text="Senior Python Developer",
                qa_cfg={"answers": []},
            )

        assert "form_url" in captured["prompt"], "Промпт должен описывать поле form_url"
        assert "ОБЯЗАТЕЛЬНО скопируй" in captured["prompt"]
        assert res.get("form_url") == "https://docs.google.com/forms/d/e/1FAIpQLScXYZ/viewform"


if __name__ == "__main__":
    unittest.main(verbosity=2)