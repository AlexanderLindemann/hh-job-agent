"""
Тесты единого инструмента LLM-вызовов с восстановлением валидного JSON
(llm.llm_json_call_with_recovery) и ремонта обрезанного JSON (_repair_truncated_json).

Мокается только внешняя граница — инференс LLM (llm.safe_chat_completion).
Вся остальная логика (ремонт JSON, ремонт-промпты, реестр инцидентов в SQLite) реальная.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import db
from core import llm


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
        roles = [m["role"] for m in calls[1]["messages"]]
        self.assertIn("assistant", roles)
        self.assertIn("валидный JSON", calls[1]["messages"][-1]["content"])
        self.assertGreater(calls[1]["max_tokens"], 700)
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
            if kwargs.get("task_name") == "qa_scoring_digest":
                return _make_llm_response(json.dumps({
                    "scoring_digest": "- Формат: Full Remote.\n- Стек: Senior Java/Kotlin + AI/LLM; без PHP/1C/чистого фронтенда.",
                }, ensure_ascii=False), finish_reason="stop", completion_tokens=40)
            calls.append(kwargs)
            if len(calls) == 1:
                return _make_llm_response(truncated, finish_reason="length", completion_tokens=700)
            return _make_llm_response(full, finish_reason="stop", completion_tokens=150)

        with tempfile.TemporaryDirectory() as tmpdir:
            llm.invalidate_runtime_caches()
            cache_path = os.path.join(tmpdir, "qa_scoring_digest_cache.json")
            with patch.object(llm, "_get_qa_scoring_digest_cache_path", return_value=cache_path), \
                 patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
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


class TestMuseReasoningAndPromptPrefixCache(unittest.TestCase):
    def test_safe_chat_completion_maps_none_to_low_for_muse_and_keeps_none_for_qwen(self):
        captured = []

        class _FakeCompletions:
            def create(self, **kwargs):
                captured.append(kwargs)
                return _make_llm_response('{"ok": true}', finish_reason="stop", completion_tokens=20)

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

        with patch.object(llm.llm_tracker, "start_inference"), \
             patch.object(llm.llm_tracker, "end_inference"):
            llm.safe_chat_completion(
                fake_client,
                model="meta/muse-glimmer-1.5",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=40,
            )
            llm.safe_chat_completion(
                fake_client,
                model="meta/muse-glimmer-1.5",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=900,
                reasoning_effort="medium",
            )
            llm.safe_chat_completion(
                fake_client,
                model="qwen4-35b-a3b",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=40,
            )

        self.assertEqual(captured[0]["extra_body"]["reasoning_effort"], "low")
        self.assertEqual(captured[0]["max_tokens"], 512)

        self.assertEqual(captured[1]["extra_body"]["reasoning_effort"], "medium")
        self.assertEqual(captured[1]["max_tokens"], 2048)

        self.assertEqual(captured[2]["extra_body"]["reasoning_effort"], "none")
        self.assertEqual(captured[2]["max_tokens"], 40)

    def test_rf_scoring_and_hh_chat_prompts_keep_static_prefix_before_dynamic_payload(self):
        rf_msgs = []
        digest_calls = 0

        def fake_rf_chat(client, **kwargs):
            nonlocal digest_calls
            if kwargs.get("task_name") == "qa_scoring_digest":
                digest_calls += 1
                return _make_llm_response(json.dumps({
                    "scoring_digest": "- Формат: Full Remote.\n- Зарплата: от 200 000 руб / 2400 USD.\n- Запреты: без тестовых, без ИИ-рекрутеров, без MAX.",
                }, ensure_ascii=False))
            rf_msgs.append((kwargs["messages"][0]["content"], kwargs["messages"][1]["content"]))
            return _make_llm_response(json.dumps({
                "is_target_stack": True,
                "is_primary_stack": True,
                "has_ai_or_llm_component": False,
                "role_type": "developer",
                "language": "ru",
                "schedule_in_text": "remote",
                "schedule_conflicts_with_profile": False,
                "fit_score": 8,
                "verdict": "Ок",
                "cover_letter": "Откликаюсь на вакансию.",
            }, ensure_ascii=False))

        with tempfile.TemporaryDirectory() as tmpdir:
            llm.invalidate_runtime_caches()
            cache_path = os.path.join(tmpdir, "qa_scoring_digest_cache.json")
            with patch.object(llm, "_get_qa_scoring_digest_cache_path", return_value=cache_path), \
                 patch.object(llm, "safe_chat_completion", side_effect=fake_rf_chat):
                llm._score_rf_domestic_vacancy(
                    None, "meta/muse-glimmer-1.5",
                    "Java Backend Alpha", "AlphaCorp",
                    "Описание вакансии Alpha про Spring Boot и Kafka.",
                    "Резюме Java", "ru", {"reason": "РФ", "llm_stats": None},
                )
                llm._score_rf_domestic_vacancy(
                    None, "meta/muse-glimmer-1.5",
                    "Kotlin Architect Beta", "BetaBank",
                    "Описание вакансии Beta про Kotlin и Kubernetes.",
                    "Резюме Java", "ru", {"reason": "РФ", "llm_stats": None},
                )

        self.assertEqual(digest_calls, 1)
        self.assertEqual(len(rf_msgs), 2)
        (s1, u1), (s2, u2) = rf_msgs
        self.assertGreater(len(s1), 1000)
        # Статический system-префикс (резюме + Q&A дайджест + правила + JSON-схема) байт-в-байт идентичен
        self.assertEqual(s1, s2)
        self.assertNotIn("AlphaCorp", s1)
        self.assertIn("«Java Backend Alpha»", u1)
        self.assertIn("«Kotlin Architect Beta»", u2)

        chat_msgs = []

        def fake_hh_chat(client, **kwargs):
            chat_msgs.append((kwargs["messages"][0]["content"], kwargs["messages"][1]["content"]))
            return _make_llm_response(json.dumps({
                "is_rejection": False,
                "is_canned_ack": True,
                "is_interview_or_meeting": False,
                "form_url": None,
                "is_unknown_question": False,
                "has_question": False,
                "question_summary": "",
                "question_dimension": "",
                "matched_qa_rules": [],
                "resume_facts_used": "",
                "draft_check": "",
                "needs_reply": False,
                "action_type": "send_text",
                "selected_option": None,
                "reply_text": "",
            }, ensure_ascii=False))

        with patch.object(llm, "safe_chat_completion", side_effect=fake_hh_chat):
            llm.analyze_and_reply_hh_chat(
                None, "meta/muse-glimmer-1.5",
                "Java Engineer 1", "Company One",
                "Здравствуйте, расскажите про опыт с Kafka?",
                full_chat_text="История 1",
                auto_learn=False,
            )
            llm.analyze_and_reply_hh_chat(
                None, "meta/muse-glimmer-1.5",
                "AI Lead 2", "Company Two",
                "Какой формат работы вам удобен и какая вилка?",
                full_chat_text="История 2",
                auto_learn=False,
            )

        self.assertEqual(len(chat_msgs), 2)
        (cs1, cu1), (cs2, cu2) = chat_msgs
        self.assertGreater(len(cs1), 1000)
        self.assertEqual(cs1, cs2)
        self.assertIn("ТЕКУЩИЙ ЧАТ HH.RU:", cu1)
        self.assertIn("ТЕКУЩИЙ ЧАТ HH.RU:", cu2)

        # Проверяем общий стабильный KV-префикс для всех видов скрининг-вопросов анкеты (options / number / text / checkbox)
        screen_sys = []

        def fake_screen(client, **kwargs):
            screen_sys.append((kwargs.get("task_name"), kwargs["messages"][0]["content"], kwargs.get("reasoning_effort")))
            tn = kwargs.get("task_name")
            if tn == "answer_screening_numeric":
                return _make_llm_response("6")
            if tn == "answer_screening_option":
                return _make_llm_response(json.dumps({"selected_index": 0, "selected_option": "Да"}))
            if tn == "pick_checkbox_options":
                return _make_llm_response(json.dumps({"selected_indices": [0], "selected_options": ["Java"]}))
            return _make_llm_response(json.dumps({"answer": "6 лет коммерческого опыта"}))

        with patch.object(llm, "safe_chat_completion", side_effect=fake_screen), \
             patch.object(llm, "auto_learn_and_save_qa_answer", return_value=False), \
             patch.object(llm, "log_question_to_queue"):
            llm.answer_screening_question(object(), "qwen4-35b-a3b", "Опыт работы с Java (лет)?", input_type="number", lang="ru")
            llm.answer_screening_question(object(), "qwen4-35b-a3b", "Готовы к удаленке?", options=["Да", "Нет"], lang="ru")
            llm.answer_screening_question(object(), "qwen4-35b-a3b", "Готовы к релокации?", options=["Да", "Нет"], lang="ru")
            llm.answer_screening_question(object(), "qwen4-35b-a3b", "Расскажите про опыт с Kafka", lang="ru")
            llm.pick_checkbox_options(object(), "qwen4-35b-a3b", "Выберите ваш стек", ["Java", "PHP"], lang="ru")

        # Оба options-вопроса имеют байт-в-байт одинаковый system-промпт
        self.assertEqual(screen_sys[1][1], screen_sys[2][1])
        # Все 5 вызовов делят длинный общий префикс dossier + qa_context (> 1000 симв.)
        common_prefix = os.path.commonprefix([s for _, s, _ in screen_sys])
        self.assertGreater(len(common_prefix), 1000)
        # Текстовый вопрос не сбрасывает кэш переключением в reasoning_effort='low'
        self.assertIsNone(screen_sys[3][2])


class OllamaNativeContextTests(unittest.TestCase):
    def test_safe_chat_completion_routes_ollama_to_native_api_chat_with_num_ctx(self):
        import io
        import json
        from types import SimpleNamespace
        from unittest.mock import patch

        captured = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "message": {"content": '{"ok": true}'},
                    "done_reason": "stop",
                    "prompt_eval_count": 5120,
                    "eval_count": 12,
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=240.0):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        fake_ollama_client = SimpleNamespace(base_url="http://127.0.0.1:11434/v1/")
        fake_lmstudio_client = SimpleNamespace(base_url="http://127.0.0.1:1235/v1/")
        self.assertTrue(llm._is_ollama_client(fake_ollama_client))
        self.assertFalse(llm._is_ollama_client(fake_lmstudio_client))

        import tempfile
        with tempfile.TemporaryDirectory() as lock_tmp, \
             patch("core.llm.tempfile.gettempdir", return_value=lock_tmp), \
             patch("core.llm.LAST_VISION_TS_FILE", os.path.join(lock_tmp, "last_vision.time")), \
             patch.object(llm, "_resolve_ollama_num_ctx", return_value=24576), \
             patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            resp = llm.safe_chat_completion(
                fake_ollama_client,
                model="gemma3:12b",
                messages=[
                    {"role": "system", "content": "Return JSON"},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Inspect page"},
                            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJDRA=="}},
                        ],
                    },
                ],
                temperature=0.1,
                max_tokens=1024,
                response_format={"type": "json_object"},
                task_name="ollama_ctx_test",
            )

        self.assertEqual(captured["url"], "http://127.0.0.1:11434/api/chat")
        self.assertEqual(captured["body"]["options"]["num_ctx"], 24576)
        self.assertEqual(captured["body"]["options"]["num_predict"], 1024)
        self.assertEqual(captured["body"]["format"], "json")
        self.assertFalse(captured["body"]["stream"])
        self.assertEqual(captured["body"]["messages"][1]["images"], ["QUJDRA=="])
        self.assertEqual(resp.choices[0].message.content, '{"ok": true}')
        self.assertEqual(resp.usage.prompt_tokens, 5120)
        self.assertEqual(resp.usage.completion_tokens, 12)


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)