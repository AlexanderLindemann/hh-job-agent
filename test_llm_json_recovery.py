"""
Тесты единого инструмента LLM-вызовов с восстановлением валидного JSON
(llm.llm_json_call_with_recovery) и ремонта обрезанного JSON (_repair_truncated_json).

Мокается только внешняя граница — инференс LLM (llm.safe_chat_completion).
Вся остальная логика (ремонт JSON, ремонт-промпты, реестр инцидентов в SQLite) реальная.
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import db
import llm


def _make_llm_response(content, finish_reason="stop", reasoning="", prompt_tokens=100, completion_tokens=50):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=content, reasoning_content=reasoning),
            finish_reason=finish_reason,
        )],
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
    )


class TestRepairTruncatedJson(unittest.TestCase):
    def test_repairs_truncated_nested_json(self):
        raw = '{"fit_score": 7, "verdict": "хорош", "cover_letter": "Добрый день! Рад знакомству...'
        data = llm._repair_truncated_json(raw)
        self.assertEqual(data["fit_score"], 7)
        self.assertEqual(data["verdict"], "хорош")
        self.assertNotIn("cover_letter", data)

    def test_returns_none_for_complete_json(self):
        raw = '{"fit_score": 7, "verdict": "ок"}'
        self.assertIsNone(llm._repair_truncated_json(raw))

    def test_discards_unfinished_pair_and_closes_braces(self):
        raw = '{"a": {"b": 1}, "c": 2, "d": "unclosed'
        data = llm._repair_truncated_json(raw)
        self.assertEqual(data, {"a": {"b": 1}, "c": 2})

    def test_strips_think_block_before_repair(self):
        raw = 'Размышляю...\n{"fit_score": 5, "verdict": "да"'
        data = llm._repair_truncated_json(raw)
        self.assertEqual(data["fit_score"], 5)

    def test_returns_empty_dict_for_bare_brace(self):
        self.assertEqual(llm._repair_truncated_json("{"), {})


class TestExtractJsonSafelyRepair(unittest.TestCase):
    def test_recovers_fit_score_from_truncated_response(self):
        raw = '{"is_target_stack": true, "fit_score": 8, "verdict": "отличное совпадение по стеку'
        data = llm.extract_json_safely(raw)
        self.assertIsNotNone(data)
        self.assertEqual(data["fit_score"], 8)
        self.assertTrue(data["is_target_stack"])
        # Незавершённая пара "verdict": "..." корректно отбрасывается ремонтом
        self.assertNotIn("verdict", data)


class TestLlmJsonCallWithRecovery(unittest.TestCase):
    def _messages(self):
        return [{"role": "user", "content": "верни JSON"}]

    def test_retries_on_truncated_response_and_returns_full_json(self):
        truncated = '{"fit_score": 7, "verdict": "длинный вердикт, который оборвался на середине..."'
        full = '{"fit_score": 7, "verdict": "краткий вердикт", "cover_letter": "Здравствуйте!"}'
        calls = []

        def fake_chat(client, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _make_llm_response(truncated, finish_reason="length", completion_tokens=700)
            return _make_llm_response(full, finish_reason="stop", completion_tokens=120)

        with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
            data, stats = llm.llm_json_call_with_recovery(
                None, "test-model", self._messages(), llm.extract_json_safely,
                max_tokens=700, context_label="тест", required_fields=("fit_score", "verdict"),
            )
        self.assertEqual(data["verdict"], "краткий вердикт")
        self.assertEqual(len(calls), 2)
        # Вторая попытка: модель видит свой предыдущий ответ + ремонт-промпт, лимит токенов увеличен
        roles = [m["role"] for m in calls[1]["messages"]]
        self.assertIn("assistant", roles)
        self.assertIn("валидный JSON", calls[1]["messages"][-1]["content"])
        self.assertGreater(calls[1]["max_tokens"], 700)
        # Статсы суммарные за обе попытки и совместимы с _merge_llm_stats
        self.assertEqual(stats["completion_tokens"], 820)
        self.assertEqual(stats["model"], "test-model")

    def test_returns_salvaged_score_when_all_attempts_truncated(self):
        truncated = '{"fit_score": 6, "verdict": "оборвался'

        def fake_chat(client, **kwargs):
            return _make_llm_response(truncated, finish_reason="length")

        with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
            data, stats = llm.llm_json_call_with_recovery(
                None, "test-model", self._messages(), llm.extract_json_safely,
                max_tokens=700, context_label="тест", required_fields=("fit_score", "verdict"),
            )
        self.assertIsNotNone(data)
        self.assertEqual(data["fit_score"], 6)

    def test_registers_incident_in_error_registry_when_json_unrecoverable(self):
        garbage = "Извини, я не могу вернуть JSON по этой вакансии."

        def fake_chat(client, **kwargs):
            return _make_llm_response(garbage, finish_reason="stop")

        orig_db_path = db.DB_PATH
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db.DB_PATH = tmp_path / "test_errors.db"
            db.close_thread_connection()
            db.init_db()
            try:
                with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
                    data, stats = llm.llm_json_call_with_recovery(
                        None, "test-model", self._messages(), llm.extract_json_safely,
                        context_label="тест",
                    )
                self.assertIsNone(data)
                with db.get_connection() as conn:
                    rows = conn.execute(
                        "SELECT last_error_message, platform, source_file FROM error_incidents"
                    ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertIn("валидный JSON", rows[0]["last_error_message"])
                self.assertEqual(rows[0]["platform"], "llm")
                self.assertEqual(rows[0]["source_file"], "llm.py")
            finally:
                db.DB_PATH = orig_db_path
                db.close_thread_connection()
                db.init_db()


class TestScoreRfDomesticVacancyRecovery(unittest.TestCase):
    def test_truncated_first_answer_triggers_recovery_and_returns_valid_result(self):
        truncated = '{"is_target_stack": true, "fit_score": 8, "verdict": "отличное совпадение по стеку и грейду'
        full = json.dumps({
            "is_target_stack": True,
            "is_primary_stack": True,
            "has_ai_or_llm_component": True,
            "role_type": "llm_engineer",
            "language": "ru",
            "fit_score": 8,
            "verdict": "Соответствует целевому профилю.",
            "cover_letter": "Здравствуйте! Рад знакомству.",
        }, ensure_ascii=False)
        calls = []

        def fake_chat(client, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return _make_llm_response(truncated, finish_reason="length", completion_tokens=700)
            return _make_llm_response(full, finish_reason="stop", completion_tokens=150)

        with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
            result = llm._score_rf_domestic_vacancy(
                None, "test-model",
                "Senior AI Engineer", "Компания",
                "Требуется опыт разработки LLM-сервисов на Python.",
                "Senior backend-разработчик, опыт LLM-интеграций.",
                "ru",
                {"reason": "тестовый контекст", "llm_stats": None},
            )
        self.assertFalse(result.get("is_error"))
        self.assertEqual(result["fit_score"], 8)
        self.assertEqual(result["verdict"], "Соответствует целевому профилю.")
        self.assertEqual(result["market_scope"], "rf_domestic")
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["llm_stats"]["completion_tokens"], 850)


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)