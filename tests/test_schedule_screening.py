"""
Tests for task8: отбраковка графика работы по тексту вакансии на hh.ru.

1. build_search_url() больше не добавляет фильтр schedule=remote на сайте hh.ru
   (даже при only_remote=true) — анализируются все вакансии.
2. _score_rf_domestic_vacancy(): решение об отбраковке по явно указанному в тексте
   вакансии графику принимает LLM (schedule_conflicts_with_profile); код жёстко
   капит fit_score <= 4 при конфликте и не снижает оценку, если график не указан.
3. build_default_vacancy_validation_prompt("ru") содержит новые правила по графику.

Мокается только внешняя граница — инференс LLM (safe_chat_completion);
вся бизнес-логика, конфиг и маршрутизация остаются реальными.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import llm
from agents import search_and_apply


def _make_llm_response(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class TestSearchUrlNoRemoteFilter(unittest.TestCase):
    def test_build_search_url_never_adds_schedule_filter(self):
        cfg = {"only_remote": True, "min_salary": None}
        url = search_and_apply.build_search_url("Java Backend", cfg, page_num=0, period="3")
        self.assertNotIn("schedule", url)
        self.assertNotIn("remote", url)
        self.assertIn("text=Java", url)
        self.assertIn("order_by=publication_time", url)

    def test_build_search_url_without_only_remote_unchanged(self):
        cfg = {"only_remote": False}
        url = search_and_apply.build_search_url("Python", cfg)
        self.assertNotIn("schedule", url)


class TestScheduleConflictCapping(unittest.TestCase):
    def _run_scoring(self, llm_payload: dict):
        body = json.dumps(llm_payload, ensure_ascii=False)

        def fake_chat(client, **kwargs):
            return _make_llm_response(body)

        with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
            return llm._score_rf_domestic_vacancy(
                None, "test-model",
                "Senior Backend Developer", "Компания",
                "Требуется опыт Java/Kotlin highload-разработки.",
                "Senior backend-разработчик, опыт LLM-интеграций.",
                "ru",
                {"reason": "тестовый контекст", "llm_stats": None},
            )

    def test_explicit_office_schedule_conflict_caps_fit_score(self):
        result = self._run_scoring({
            "is_target_stack": True,
            "is_primary_stack": True,
            "has_ai_or_llm_component": False,
            "role_type": "developer",
            "language": "ru",
            "schedule_in_text": "office",
            "schedule_conflicts_with_profile": True,
            "fit_score": 8,
            "verdict": "Стек полностью соответствует.",
            "cover_letter": "Здравствуйте!",
        })
        self.assertFalse(result.get("is_error"))
        self.assertLessEqual(result["fit_score"], 4)
        self.assertIn("Отклонено по формату", result["verdict"])
        self.assertIn("office", result["verdict"])

    def test_schedule_not_specified_does_not_cap(self):
        result = self._run_scoring({
            "is_target_stack": True,
            "is_primary_stack": True,
            "has_ai_or_llm_component": False,
            "role_type": "developer",
            "language": "ru",
            "schedule_in_text": "not_specified",
            "schedule_conflicts_with_profile": False,
            "fit_score": 8,
            "verdict": "Стек полностью соответствует.",
            "cover_letter": "Здравствуйте!",
        })
        self.assertFalse(result.get("is_error"))
        self.assertEqual(result["fit_score"], 8)
        self.assertNotIn("Отклонено по формату", result["verdict"])

    def test_legacy_payload_without_schedule_fields_is_not_capped(self):
        result = self._run_scoring({
            "is_target_stack": True,
            "is_primary_stack": True,
            "has_ai_or_llm_component": False,
            "role_type": "developer",
            "language": "ru",
            "fit_score": 7,
            "verdict": "Соответствует профилю.",
            "cover_letter": "Здравствуйте!",
        })
        self.assertFalse(result.get("is_error"))
        self.assertEqual(result["fit_score"], 7)


class TestDefaultValidationPromptScheduleRules(unittest.TestCase):
    def test_ru_prompt_contains_explicit_schedule_rules(self):
        prompt = llm.build_default_vacancy_validation_prompt("ru", {})
        self.assertIn("ГРАФИК И ФОРМАТ РАБОТЫ", prompt)
        self.assertIn("schedule_conflicts_with_profile = true", prompt)
        self.assertIn("НЕ снижай оценку за формат", prompt)
        self.assertNotIn("НЕ снижай оценку за формат работы (офис / гибрид / удалёнка внутри РФ)", prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)