"""
Tests for llm.analyze_and_reply_hh_chat() semantic option matching against quick-reply chat buttons.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
from types import SimpleNamespace
from unittest.mock import patch

from core import llm


def _resp(payload: dict):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )


def test_chat_option_tiebreaker_maps_remote_answer_to_no_button():
    replies = [
        _resp({
            "is_rejection": False,
            "is_canned_ack": False,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": True,
            "question_summary": "Рассматриваете ли вы формат работы из офиса?",
            "needs_reply": True,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "Рассматриваю только удаленный формат работы (Full Remote).",
        }),
        _resp({"selected_option": "Нет"}),
    ]

    with patch("core.llm.safe_chat_completion", side_effect=replies), \
         patch("core.llm.log_question_to_queue"), \
         patch("core.llm.auto_learn_and_save_qa_answer"):
        res = llm.analyze_and_reply_hh_chat(
            client=object(),
            model_name="test-model",
            vacancy_title="BackEnd Developer (Java/Kotlin)",
            company="Софтнетикс",
            incoming_messages_text="Подскажите, пожалуйста, рассматриваете ли формат работы из офиса?",
            resume_text="Senior Java Developer",
            qa_cfg={"answers": []},
            available_options=["Да", "Нет"],
        )

    assert res["needs_reply"] is True
    assert res["action_type"] == "click_option"
    assert res["selected_option"] == "Нет"
    assert res["reply_text"] == "Нет"


def test_chat_option_tiebreaker_preserves_send_text_when_no_option_matches():
    replies = [
        _resp({
            "is_rejection": False,
            "is_canned_ack": False,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": True,
            "question_summary": "Пройдите интервью с ИИ-рекрутером",
            "needs_reply": True,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "Предпочитаю живое общение с техническим специалистом или HR без ИИ-бота.",
        }),
        _resp({"selected_option": None}),
    ]

    with patch("core.llm.safe_chat_completion", side_effect=replies), \
         patch("core.llm.log_question_to_queue"), \
         patch("core.llm.auto_learn_and_save_qa_answer"):
        res = llm.analyze_and_reply_hh_chat(
            client=object(),
            model_name="test-model",
            vacancy_title="Java Developer",
            company="Acme",
            incoming_messages_text="Пройдите интервью с ИИ-ботом по ссылке",
            resume_text="Senior Java Developer",
            qa_cfg={"answers": []},
            available_options=["Готово"],
        )

    assert res["needs_reply"] is True
    assert res["action_type"] == "send_text"
    assert res["selected_option"] is None
    assert "без ИИ-бота" in res["reply_text"]


def test_generic_starter_chip_rejected_for_technical_question():
    replies = [
        _resp({
            "is_rejection": False,
            "is_canned_ack": False,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": True,
            "question_summary": "Опыт работы с брокерами сообщений и задачи, которые решались лично.",
            "needs_reply": True,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "Имею 5+ лет опыта с Apache Kafka и RabbitMQ в highload финтех-системах: проектировал событийную шину, реализовывал Transactional Outbox, идемпотентных консьюмеров и DLQ-механизмы.",
        }),
        _resp({"selected_option": None}),
    ]

    with patch("core.llm.safe_chat_completion", side_effect=replies), \
         patch("core.llm.log_question_to_queue"), \
         patch("core.llm.auto_learn_and_save_qa_answer"):
        res = llm.analyze_and_reply_hh_chat(
            client=object(),
            model_name="test-model",
            vacancy_title="Middle+/Senior Java-разработчик",
            company="Эра Технологий",
            incoming_messages_text="Расскажите про опыт работы с брокерами сообщений и задачи, которые решали лично.",
            resume_text="Senior Java Developer",
            qa_cfg={"answers": []},
            available_options=["Здравствуйте!", "У меня есть профильный опыт", "Какой график работы?"],
        )

    assert res["needs_reply"] is True
    assert res["action_type"] == "send_text"
    assert res["selected_option"] is None
    assert "Kafka" in res["reply_text"]


def test_analyze_and_reply_hh_chat_includes_full_chat_history_in_prompt():
    captured = {}

    def fake_completion(client, **kwargs):
        captured["prompt"] = kwargs["messages"][1]["content"]
        return _resp({
            "is_rejection": False,
            "is_canned_ack": False,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": True,
            "question_summary": "Относится ли опыт к ГИС или коммерческим системам?",
            "needs_reply": True,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "К коммерческим финтех- и корпоративным решениям, с ГИС не работал.",
        })

    prior_history = (
        "[Вы (Кандидат)]: Здравствуйте! Имею опыт проектирования высоконагруженных микросервисов в Сбербанке, Дом.РФ и SmartDeal.\n"
        "[Работодатель]: Спасибо за отклик, изучаем резюме."
    )

    with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
         patch("core.llm.log_question_to_queue"), \
         patch("core.llm.auto_learn_and_save_qa_answer"):
        res = llm.analyze_and_reply_hh_chat(
            client=object(),
            model_name="test-model",
            vacancy_title="Архитектор ПО",
            company="Наш Спорт",
            incoming_messages_text="Вы упомянули работу с крупными банками, но важно понять: относится ли ваш опыт к ГИС или к коммерческим решениям?",
            full_chat_text=prior_history,
            resume_text="Senior Java/Kotlin Architect",
            qa_cfg={"answers": []},
        )

    assert "ИСТОРИЯ ПРЕДЫДУЩЕЙ ПЕРЕПИСКИ В ЭТОМ ЧАТЕ" in captured["prompt"]
    assert "Сбербанке, Дом.РФ и SmartDeal" in captured["prompt"]
    assert "ЗАПРЕЩЕНО повторять уже упомянутые" in captured["prompt"]
    assert res["needs_reply"] is True


def test_build_chat_context_splits_prior_history_and_incoming_block():
    from agents import hh_chats_processor

    msgs = [
        {"isOutgoing": True, "text": "Здравствуйте! Вот моё сопроводительное письмо про финтех и Java.", "dateStr": "01.12", "timeStr": "10:00"},
        {"isOutgoing": False, "text": "Добрый день! Расскажите, вы работали с ГИС?", "dateStr": "02.12", "timeStr": "11:00"},
        {"isOutgoing": False, "text": "И какой формат работы рассматриваете?", "dateStr": "02.12", "timeStr": "11:01"},
    ]
    incoming_text, prior_text = hh_chats_processor.build_chat_context(msgs)

    assert "работали с ГИС?" in incoming_text
    assert "какой формат работы" in incoming_text
    assert "сопроводительное письмо" not in incoming_text
    assert "[Вы (Кандидат) | 01.12 10:00]: Здравствуйте! Вот моё сопроводительное письмо" in prior_text


if __name__ == "__main__":
    test_chat_option_tiebreaker_maps_remote_answer_to_no_button()
    test_chat_option_tiebreaker_preserves_send_text_when_no_option_matches()
    test_generic_starter_chip_rejected_for_technical_question()
    test_analyze_and_reply_hh_chat_includes_full_chat_history_in_prompt()
    test_build_chat_context_splits_prior_history_and_incoming_block()
    print("All HH chat option selection tests passed!")
