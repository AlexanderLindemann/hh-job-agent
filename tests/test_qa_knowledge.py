

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import llm


def _make_resp(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, reasoning_content=""))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
    )


class TestQaKnowledgeAndPureLlm(unittest.TestCase):
    def test_build_qa_knowledge_context_includes_all_entries_without_12_cap(self):
        items = [
            {"keywords": [f"topic_{i}"], "answer": f"answer_{i}"}
            for i in range(35)
        ]
        qa_cfg = {"answers": items, "default_fallback": "fallback"}

        ctx_no_query = llm.build_qa_knowledge_context(qa_cfg, lang="ru")
        for i in range(35):
            self.assertIn(f"answer_{i}", ctx_no_query)

        ctx_with_query = llm.build_qa_knowledge_context(qa_cfg, lang="ru", target_query="topic_33")
        for i in range(35):
            self.assertIn(f"answer_{i}", ctx_with_query)
        self.assertLess(ctx_with_query.index("answer_33"), ctx_with_query.index("answer_0"))

    def test_get_structured_resume_context_uses_config_digest(self):
        ru_digest = llm.get_structured_resume_context(lang="ru", resume_text="short")
        en_digest = llm.get_structured_resume_context(lang="en", resume_text="short")
        self.assertGreater(len(ru_digest), 1200)
        self.assertGreater(len(en_digest), 1200)
        self.assertIn("SmartDeal", ru_digest)
        self.assertIn("SmartDeal", en_digest)

    def test_answer_screening_question_uses_llm_for_yes_no_and_personal_fields(self):
        captured = []

        def fake_completion(client, **kwargs):
            full_prompt = "\n".join(m.get("content", "") for m in kwargs["messages"])
            captured.append(full_prompt)
            prompt = kwargs["messages"][1]["content"]
            if "Готовы ли вы пройти собеседование с ГигаРекрутером" in prompt:
                return _make_resp("Нет")
            return _make_resp("Александр Линдеманн")

        with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
             patch("core.llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("core.llm.log_question_to_queue"):
            ans_opt = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Готовы ли вы пройти собеседование с ГигаРекрутером?",
                options=["Да", "Нет"],
                lang="ru",
            )
            ans_fio = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Укажите ваше ФИО",
                lang="ru",
            )

        self.assertEqual(ans_opt, "Нет")
        self.assertEqual(ans_fio, "Александр Линдеманн")
        self.assertEqual(len(captured), 2)
        self.assertIn("ГигаРекрутер", captured[0])
        self.assertIn("SmartDeal", captured[0])

    def test_answer_screening_question_no_heuristic_fallback_on_llm_error(self):
        with patch("core.llm.safe_chat_completion", side_effect=RuntimeError("LLM offline")), \
             patch("core.llm.log_question_to_queue"):
            ans_opt = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Готовы к переезду?",
                options=["Да", "Нет"],
                lang="ru",
            )
            ans_txt = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Расскажите о ваших ожиданиях по зарплате",
                lang="ru",
            )

        self.assertEqual(ans_opt, "")
        self.assertEqual(ans_txt, "")

    def test_pick_checkbox_options_no_fallback_on_llm_error(self):
        with patch("core.llm.safe_chat_completion", side_effect=RuntimeError("LLM offline")), \
             patch("core.llm.log_question_to_queue"):
            picks = llm.pick_checkbox_options(
                client=MagicMock(),
                model_name="test-model",
                question_text="Вы согласны выполнить тестовое задание?",
                options=["Да", "Нет"],
                lang="ru",
            )
        self.assertEqual(picks, [])

    def test_auto_learn_merges_and_creates_entries_with_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            initial = {
                "answers": [
                    {
                        "keywords": ["зарплата", "salary"],
                        "answer": "От 200 000 руб",
                        "auto_learned": False,
                        "source_questions": [],
                    }
                ],
                "default_fallback": "Senior Java",
            }
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(initial, f, ensure_ascii=False, indent=2)

            merge_resp = _make_resp(json.dumps({
                "should_save": True,
                "action": "merge",
                "merge_index": 0,
                "keywords": ["ожидаемый доход"],
                "concise_answer": "От 200 000 руб",
            }, ensure_ascii=False))
            with patch("core.llm.safe_chat_completion", return_value=merge_resp):
                ok_merge = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="Какой доход вы ожидаете на руки?",
                    answer_text="От 200 000 руб",
                    file_path=qa_path,
                )
            self.assertTrue(ok_merge)

            create_resp = _make_resp(json.dumps({
                "should_save": True,
                "action": "create",
                "merge_index": None,
                "keywords": ["командировки", "business trips"],
                "concise_answer": "К редким командировкам готов при полной компенсации расходов",
            }, ensure_ascii=False))
            with patch("core.llm.safe_chat_completion", return_value=create_resp):
                ok_create = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="Готовы ли к командировкам раз в квартал?",
                    answer_text="Да",
                    file_path=qa_path,
                    chosen_option="Да",
                )
            self.assertTrue(ok_create)

            skip_resp = _make_resp(json.dumps({
                "should_save": False,
                "action": "create",
                "merge_index": None,
                "keywords": [],
                "concise_answer": "",
            }))
            with patch("core.llm.safe_chat_completion", return_value=skip_resp):
                ok_skip = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="Согласие на обработку персональных данных",
                    answer_text="Да",
                    file_path=qa_path,
                )
            self.assertFalse(ok_skip)

            with open(qa_path, "r", encoding="utf-8") as f:
                saved = json.load(f)

            self.assertEqual(len(saved["answers"]), 2)
            self.assertEqual(saved["answers"][0]["answer"], "От 200 000 руб")
            self.assertFalse(saved["answers"][0]["auto_learned"])
            self.assertIn("Какой доход вы ожидаете на руки?", saved["answers"][0]["source_questions"])
            self.assertTrue(saved["answers"][1]["auto_learned"])
            self.assertEqual(saved["answers"][1]["source_questions"], ["Готовы ли к командировкам раз в квартал?"])

    def test_analyze_and_reply_hh_chat_allows_send_text_refusal_despite_buttons(self):
        captured = {}

        def fake_completion(client, **kwargs):
            if "prompt" not in captured:
                captured["prompt"] = "\n".join(m.get("content", "") for m in kwargs["messages"])
            return _make_resp(json.dumps({
                "is_rejection": False,
                "is_canned_ack": False,
                "is_interview_or_meeting": False,
                "is_unknown_question": False,
                "has_question": True,
                "question_summary": "Приглашение на интервью с ГигаРекрутером",
                "needs_reply": True,
                "action_type": "send_text",
                "selected_option": None,
                "reply_text": "Не готов тратить время на собеседование с ИИ-рекрутером, готов пообщаться с живым рекрутером",
            }, ensure_ascii=False))

        with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
             patch("core.llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("core.llm.log_question_to_queue"):
            res = llm.analyze_and_reply_hh_chat(
                client=MagicMock(),
                model_name="test-model",
                vacancy_title="Java Team Lead",
                company="SberTech",
                incoming_messages_text="Пройдите короткое первичное интервью с ГигаРекрутером в Telegram",
                available_options=["Готово. Напишете тут по итогам?"],
            )

        self.assertEqual(res["action_type"], "send_text")
        self.assertIsNone(res["selected_option"])
        self.assertIn("ИИ-рекрутером", res["reply_text"])
        self.assertIn("ГигаРекрутер", captured["prompt"])
        self.assertIn("SmartDeal", captured["prompt"])

    def test_build_candidate_knowledge_context_includes_visa_and_citizenship(self):
        cand = {
            "name_en": "Aleksandr Lindemann",
            "citizenship": "Russian Federation",
            "work_authorization": "Requires visa sponsorship / Remote B2B contract",
            "visa_sponsorship_required": True,
        }
        ctx_en = llm.build_candidate_knowledge_context(cand=cand, lang="en")
        self.assertIn("Russian Federation", ctx_en)
        self.assertIn("Requires visa sponsorship", ctx_en)
        self.assertIn("Visa Sponsorship Required: YES", ctx_en)

    def test_answer_screening_question_option_json_and_qa_verbatim_remap(self):
        options = [
            "Да, полностью готов(а) к такому формату",
            "Готов(а) обсудить детали на собеседовании",
            "Нет, рассматриваю только полностью удаленную работу",
        ]
        with patch("core.llm.safe_chat_completion", return_value=_make_resp(json.dumps({
            "selected_index": 2,
            "selected_option": "Нет, рассматриваю только полностью удаленную работу",
        }, ensure_ascii=False))), \
             patch("core.llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("core.llm.log_question_to_queue"):
            ans_json = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Рассматриваете ли вы очный формат работы на время испытательного срока?",
                options=options,
                lang="ru",
            )
        self.assertEqual(ans_json, options[2])

        call_prompts = []

        def fake_remap_flow(client, **kwargs):
            prompt = kwargs["messages"][1]["content"]
            call_prompts.append(prompt)
            if len(call_prompts) == 1:
                return _make_resp(
                    "Рассматриваю только удаленный формат работы (Full Remote). "
                    "Если не российская компания то удаленный формат и релокация рассматриваются"
                )
            return _make_resp(json.dumps({"selected_index": 2, "selected_option": options[2]}, ensure_ascii=False))

        with patch("core.llm.safe_chat_completion", side_effect=fake_remap_flow), \
             patch("core.llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("core.llm.log_question_to_queue"):
            ans_remapped = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Рассматриваете ли вы очный формат работы на время испытательного срока?",
                options=options,
                lang="ru",
            )
        self.assertEqual(ans_remapped, options[2])
        self.assertEqual(len(call_prompts), 2)
        self.assertIn("Позиция соискателя:", call_prompts[1])

        with patch("core.llm.safe_chat_completion", return_value=_make_resp(json.dumps({
            "selected_index": None,
            "selected_option": None,
        }))) as mock_llm, \
             patch("core.llm.log_question_to_queue"):
            ans_null = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Укажите редкий допуск",
                options=["Да", "Нет"],
                lang="ru",
            )
        self.assertEqual(ans_null, "")
        self.assertEqual(mock_llm.call_count, 1)

    def test_pick_checkbox_options_parses_json_object_and_json_array(self):
        options = ["Java", "Go", "Kotlin"]
        with patch("core.llm.safe_chat_completion", return_value=_make_resp(json.dumps({
            "selected_indices": [0, 2],
            "selected_options": ["Java", "Kotlin"],
        }))), \
             patch("core.llm.log_question_to_queue"):
            picks_obj = llm.pick_checkbox_options(
                client=MagicMock(),
                model_name="test-model",
                question_text="Какими языками вы владеете?",
                options=options,
                lang="ru",
            )
        self.assertEqual(picks_obj, ["Java", "Kotlin"])

        with patch("core.llm.safe_chat_completion", return_value=_make_resp('["Kotlin"]')), \
             patch("core.llm.log_question_to_queue"):
            picks_arr = llm.pick_checkbox_options(
                client=MagicMock(),
                model_name="test-model",
                question_text="Каким языком вы владеете?",
                options=options,
                lang="ru",
            )
        self.assertEqual(picks_arr, ["Kotlin"])

    def test_match_option_text_avoids_substring_false_positive_inside_words(self):
        self.assertIsNone(
            llm._match_option_text(
                "Рассматриваю только удаленный формат работы",
                ["Да", "Нет"],
            )
        )
        self.assertEqual(
            llm._match_option_text("Option: Нет", ["Да", "Нет"]),
            "Нет",
        )

    def test_build_qa_knowledge_context_separates_manual_priority_and_matches_short_tokens(self):
        qa_cfg = {
            "answers": [
                {
                    "keywords": ["длинный автоответ", "мессенджер"],
                    "answer": "автосохранённый факт",
                    "auto_learned": True,
                },
                {
                    "keywords": ["написать в мессенджер max"],
                    "answer": "не могу связаться с вами этим способом, предложи известные контакты соискателя из базы знаний",
                    "auto_learned": False,
                },
                {
                    "keywords": ["зарплата"],
                    "answer": "От 200 000 руб",
                    "auto_learned": False,
                },
            ],
            "default_fallback": "fallback",
        }
        ctx = llm.build_qa_knowledge_context(
            qa_cfg,
            lang="ru",
            target_query="Напишите, пожалуйста, в мессенджер MAX по номеру +79625474739",
        )
        self.assertIn("[QA#1]", ctx)
        self.assertIn("ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА И ПРОВЕРЕННЫЕ ОТВЕТЫ СОИСКАТЕЛЯ", ctx)
        self.assertIn("ДОПОЛНИТЕЛЬНЫЕ АВТОСОХРАНЁННЫЕ ФАКТЫ", ctx)
        self.assertLess(
            ctx.index("не могу связаться с вами этим способом"),
            ctx.index("От 200 000 руб"),
        )
        self.assertLess(
            ctx.index("От 200 000 руб"),
            ctx.index("автосохранённый факт"),
        )

    def test_build_candidate_knowledge_context_includes_current_date(self):
        ctx_ru = llm.build_candidate_knowledge_context(cand={"name": "Иван"}, lang="ru")
        ctx_en = llm.build_candidate_knowledge_context(cand={"name_en": "Ivan"}, lang="en")
        self.assertIn("СЕГОДНЯШНЯЯ ДАТА:", ctx_ru)
        self.assertIn("CURRENT DATE:", ctx_en)

    def test_analyze_and_reply_hh_chat_defers_auto_learn_when_disabled_and_includes_grounding(self):
        captured = {}

        def fake_completion(client, **kwargs):
            if "prompt" not in captured:
                captured["prompt"] = "\n".join(m.get("content", "") for m in kwargs["messages"])
            return _make_resp(json.dumps({
                "is_rejection": False,
                "is_canned_ack": False,
                "is_interview_or_meeting": False,
                "is_unknown_question": False,
                "has_question": True,
                "question_summary": "Предложение связаться в мессенджере MAX",
                "question_dimension": "предложение перейти в мессенджер MAX",
                "matched_qa_rules": ["QA#1: отказ от MAX, предложить контакты"],
                "resume_facts_used": "",
                "draft_check": "Выполняю директиву QA#1 и предлагаю Telegram.",
                "needs_reply": True,
                "action_type": "send_text",
                "selected_option": None,
                "reply_text": "Здравствуйте! К сожалению, не пользуюсь MAX — давайте продолжим в Telegram @A_lindemann.",
            }, ensure_ascii=False))

        with patch("core.llm.safe_chat_completion", side_effect=fake_completion), \
             patch("core.llm.auto_learn_and_save_qa_answer") as mock_learn, \
             patch("core.llm.log_question_to_queue") as mock_log:
            res = llm.analyze_and_reply_hh_chat(
                client=MagicMock(),
                model_name="test-model",
                vacancy_title="AI Developer",
                company="Алабуга",
                incoming_messages_text="Напишите в мессенджер MAX по номеру +79625474739",
                auto_learn=False,
            )

        self.assertTrue(res["needs_reply"])
        self.assertIn("@A_lindemann", res["reply_text"])
        self.assertIn("matched_qa_rules", captured["prompt"])
        self.assertIn("question_dimension", captured["prompt"])
        self.assertIn("СЕГОДНЯШНЯЯ ДАТА:", captured["prompt"])
        mock_learn.assert_not_called()
        mock_log.assert_not_called()

    def test_answer_screening_question_parses_grounded_json_answer(self):
        resp_json = json.dumps({
            "question_dimension": "срок опыта интеграции LLM",
            "matched_qa_rules": ["QA#1: AI/LLM инженерия"],
            "resume_facts_used": "SmartDeal с 03/2023 по текущую дату -> более 3 лет",
            "draft_check": "Указан конкретный срок в годах.",
            "answer": "Более 3 лет, с весны 2023 года интегрирую LLM в коммерческий продукт SmartDeal.",
        }, ensure_ascii=False)
        with patch("core.llm.safe_chat_completion", return_value=_make_resp(resp_json)), \
             patch("core.llm.auto_learn_and_save_qa_answer", return_value=False), \
             patch("core.llm.log_question_to_queue"):
            ans = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Сколько времени вы занимаетесь интеграцией LLM в продукты?",
                lang="ru",
            )
        self.assertIn("Более 3 лет", ans)
        self.assertFalse(ans.endswith("."))

    def test_auto_learn_create_does_not_hijack_existing_entry_on_generic_keyword(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            initial = {
                "answers": [
                    {
                        "keywords": ["фио", "связь"],
                        "answer": "Александр Линдеманн",
                        "auto_learned": False,
                        "source_questions": [],
                    }
                ],
                "default_fallback": "Senior Java",
            }
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(initial, f, ensure_ascii=False, indent=2)

            create_resp = _make_resp(json.dumps({
                "should_save": True,
                "action": "create",
                "merge_index": None,
                "keywords": ["связь", "мессенджер max"],
                "concise_answer": "Не использую мессенджер MAX, готов общаться в Telegram @A_lindemann",
            }, ensure_ascii=False))
            with patch("core.llm.safe_chat_completion", return_value=create_resp):
                ok = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="Напишите в мессенджер MAX",
                    answer_text="Не использую MAX, пишите в Telegram @A_lindemann",
                    file_path=qa_path,
                )
            self.assertTrue(ok)
            with open(qa_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["answers"]), 2)
            self.assertEqual(saved["answers"][0]["source_questions"], [])
            self.assertIn("мессенджер max", saved["answers"][1]["keywords"])

    def _make_large_qa_cfg(self, extra_rule: str = ""):
        items = [
            {
                "keywords": ["формат работы", "remote"],
                "answer": "Рассматриваю только удаленный формат работы (Full Remote).",
                "auto_learned": False,
            },
            {
                "keywords": ["зарплата", "salary"],
                "answer": "От 200 000 руб на руки или от 2400 USD net в месяц.",
                "auto_learned": False,
            },
            {
                "keywords": ["мессенджер max"],
                "answer": "Не использую мессенджер MAX, готов общаться в Telegram.",
                "auto_learned": False,
            },
        ]
        for i in range(25):
            items.append({
                "keywords": [f"анкетный_вопрос_{i}", f"extra_kw_{i}"],
                "answer": f"Подробный ситуативный ответ номер {i} для заполнения длинной анкеты работодателя по проекту #{i}.",
                "auto_learned": True,
            })
        if extra_rule:
            items.append({
                "keywords": ["новое правило"],
                "answer": extra_rule,
                "auto_learned": False,
            })
        return {"answers": items, "default_fallback": "Senior Java / Kotlin"}

    def test_qa_scoring_digest_generates_caches_and_reuses_in_scoring_prompts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            cache_path = os.path.join(tmpdir, "qa_scoring_digest_cache.json")
            qa_cfg = self._make_large_qa_cfg()
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(qa_cfg, f, ensure_ascii=False, indent=2)

            digest_text = (
                "- Формат: только Full Remote (для РФ) или релокация с визой.\n"
                "- Зарплата: от 200 000 руб / 2400 USD net.\n"
                "- Запреты: без мессенджера MAX, без неоплачиваемых тестовых."
            )
            digest_calls = []
            scoring_prompts = []

            def fake_chat(client, **kwargs):
                if kwargs.get("task_name") == "qa_scoring_digest":
                    digest_calls.append(kwargs["messages"][1]["content"])
                    return _make_resp(json.dumps({"scoring_digest": digest_text}, ensure_ascii=False))
                scoring_prompts.append("\n".join(m.get("content", "") for m in kwargs["messages"]))
                return _make_resp(json.dumps({
                    "is_target_stack": True,
                    "is_primary_stack": True,
                    "has_ai_or_llm_component": True,
                    "role_type": "developer",
                    "language": "ru",
                    "schedule_in_text": "remote",
                    "schedule_conflicts_with_profile": False,
                    "fit_score": 8,
                    "verdict": "Отличное совпадение по стеку и формату.",
                    "cover_letter": "Добрый день! Откликаюсь на Senior Java Developer.",
                }, ensure_ascii=False))

            llm.invalidate_runtime_caches()
            with patch.object(llm, "_get_data_file", side_effect=lambda name: os.path.join(tmpdir, name)), \
                 patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
                # 1) Первая РФ-вакансия: генерирует и кэширует дайджест
                res_rf = llm._score_rf_domestic_vacancy(
                    MagicMock(), "test-model",
                    "Senior Java Developer", "Acme",
                    "Ищем Senior Java разработчика (remote).",
                    "Senior Java/Kotlin", "ru", {"reason": "РФ", "llm_stats": None},
                )
                # 2) Международная вакансия: переиспользует кэш в памяти
                res_intl = llm._score_international_vacancy(
                    MagicMock(), "test-model",
                    "Senior Java Engineer", "GlobalCorp",
                    "Remote Java backend role with Kafka.",
                    "Senior Java/Kotlin", vac_lang="en",
                )
                # 3) После сброса RAM-кэша переиспользует дисковый кэш без вызова LLM
                llm.invalidate_runtime_caches()
                digest_from_disk = llm.get_qa_scoring_digest(
                    MagicMock(), "test-model", lang="ru",
                )

            self.assertFalse(res_rf.get("is_error"))
            self.assertFalse(res_intl.get("is_error"))
            self.assertEqual(len(digest_calls), 1)
            self.assertTrue(os.path.exists(cache_path))
            self.assertEqual(len(scoring_prompts), 2)
            for sp in scoring_prompts:
                self.assertIn("СВОДКА ПРАВИЛ, ОГРАНИЧЕНИЙ И ФАКТОВ КАНДИДАТА ИЗ БАЗЫ Q&A", sp)
                self.assertIn("без мессенджера MAX", sp)
                self.assertNotIn("Подробный ситуативный ответ номер 15", sp)
            self.assertIn("без мессенджера MAX", digest_from_disk)

    def test_qa_scoring_digest_invalidates_on_qa_hash_change(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(self._make_large_qa_cfg(), f, ensure_ascii=False, indent=2)

            call_count = 0

            def fake_chat(client, **kwargs):
                nonlocal call_count
                call_count += 1
                return _make_resp(json.dumps({
                    "scoring_digest": f"- Версия выжимки #{call_count}: Full Remote, от 200 000 руб, без MAX.",
                }, ensure_ascii=False))

            llm.invalidate_runtime_caches()
            with patch.object(llm, "safe_chat_completion", side_effect=fake_chat):
                d1 = llm.get_qa_scoring_digest(MagicMock(), "test-model", lang="ru", qa_file_path=qa_path)
                d2 = llm.get_qa_scoring_digest(MagicMock(), "test-model", lang="ru", qa_file_path=qa_path)
                self.assertEqual(call_count, 1)
                self.assertEqual(d1, d2)

                # Меняем qa_answers.json -> MD5-хэш меняется -> пересборка выжимки
                with open(qa_path, "w", encoding="utf-8") as f:
                    json.dump(self._make_large_qa_cfg(extra_rule="Не рассматриваю криптопроекты."), f, ensure_ascii=False, indent=2)
                d3 = llm.get_qa_scoring_digest(MagicMock(), "test-model", lang="ru", qa_file_path=qa_path)

            self.assertEqual(call_count, 2)
            self.assertIn("Версия выжимки #2", d3)

    def test_qa_scoring_digest_falls_back_safely_on_error_and_skips_compact_qa(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1) Компактная база (<= 1800 симв.) вообще не вызывает LLM
            small_path = os.path.join(tmpdir, "small_qa.json")
            small_cfg = {
                "answers": [{"keywords": ["формат"], "answer": "Только удаленка.", "auto_learned": False}],
                "default_fallback": "Senior Java",
            }
            with open(small_path, "w", encoding="utf-8") as f:
                json.dump(small_cfg, f, ensure_ascii=False)

            with patch.object(llm, "safe_chat_completion", side_effect=AssertionError("LLM must not be called for compact Q&A")):
                res_small = llm.get_qa_scoring_digest(MagicMock(), "test-model", lang="ru", qa_file_path=small_path)
            self.assertIn("Только удаленка.", res_small)

            # 2) Ошибка LLM -> безопасный откат к полному build_qa_knowledge_context без записи битого кэша
            large_path = os.path.join(tmpdir, "qa_answers.json")
            cache_path = os.path.join(tmpdir, "qa_scoring_digest_cache.json")
            with open(large_path, "w", encoding="utf-8") as f:
                json.dump(self._make_large_qa_cfg(), f, ensure_ascii=False)

            llm.invalidate_runtime_caches()
            with patch.object(llm, "safe_chat_completion", side_effect=RuntimeError("LM Studio offline")):
                res_fallback = llm.get_qa_scoring_digest(MagicMock(), "test-model", lang="ru", qa_file_path=large_path)
            self.assertIn("Подробный ситуативный ответ номер 15", res_fallback)
            self.assertFalse(os.path.exists(cache_path))

    def test_build_qa_knowledge_context_compacts_rendered_keywords_but_ranks_by_all(self):
        qa_cfg = {
            "answers": [
                {
                    "keywords": ["тема_первая", "вторая", "третья", "четвертая_метка"],
                    "answer": "Ответ А",
                    "auto_learned": False,
                },
                {
                    "keywords": ["другая_тема", "вторая_б", "третья_б", "уникальный_ключ_поиска"],
                    "answer": "Ответ Б",
                    "auto_learned": False,
                },
            ],
            "default_fallback": "Senior Java",
        }
        ctx = llm.build_qa_knowledge_context(qa_cfg, lang="ru", target_query="уникальный_ключ_поиска")
        self.assertIn("[другая_тема, вторая_б] -> \"Ответ Б\"", ctx)
        self.assertNotIn("уникальный_ключ_поиска", ctx)
        self.assertNotIn("четвертая_метка", ctx)
        self.assertLess(ctx.index("Ответ Б"), ctx.index("Ответ А"))

    def test_auto_learn_prompt_forbids_one_off_situational_and_quiz_answers(self):
        captured_prompt = []

        def fake_chat(client, **kwargs):
            captured_prompt.append(kwargs["messages"][1]["content"])
            return _make_resp(json.dumps({
                "should_save": False,
                "action": "create",
                "merge_index": None,
                "keywords": [],
                "concise_answer": "",
            }))

        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump({"answers": [], "default_fallback": "Senior Java"}, f, ensure_ascii=False)

            with patch("core.llm.safe_chat_completion", side_effect=fake_chat):
                saved = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="Приглашение заполнить форму для звонка от Регины",
                    answer_text="Принял, заполню форму и буду ждать звонка от Регины",
                    file_path=qa_path,
                )
        self.assertFalse(saved)
        self.assertEqual(len(captured_prompt), 1)
        self.assertIn("разовый контекстный ответ", captured_prompt[0])
        self.assertIn("теоретический экзаменационный", captured_prompt[0])
        self.assertIn("противоречащих дублей", captured_prompt[0])

    def test_build_candidate_knowledge_context_isolates_ru_and_foreign_location(self):
        cand = {
            "name": "Александр Линдеманн",
            "name_en": "Aleksandr Lindemann",
            "city_ru": "Ленинск-Кузнецкий",
            "location_ru": "Ленинск-Кузнецкий (Россия) / Удаленно",
            "location": "Da Nang, Vietnam",
            "location_foreign": "Дананг, Вьетнам / Remote",
        }
        ctx_ru = llm.build_candidate_knowledge_context(cand=cand, lang="ru")
        self.assertIn("Ленинск-Кузнецкий (Россия) / Удаленно", ctx_ru)
        self.assertNotIn("Da Nang, Vietnam", ctx_ru)
        self.assertIn("с территории РФ", ctx_ru)

        ctx_en = llm.build_candidate_knowledge_context(cand=cand, lang="en")
        self.assertIn("Da Nang, Vietnam", ctx_en)

    def test_chat_language_and_location_context_confirms_rf_territory_work(self):
        cand = {
            "name": "Александр Линдеманн",
            "city_ru": "Ленинск-Кузнецкий",
            "location_ru": "Ленинск-Кузнецкий (Россия) / Удаленно",
            "location": "Da Nang, Vietnam",
        }
        lang, dossier, _qa_ctx, loc_instructions = llm._build_chat_language_and_location_context(
            incoming_text="Здравствуйте! Готовы ли вы работать только с территории РФ?",
            meta_text="Java developer senior EGAR",
            cand=cand,
            qa_cfg={"answers": []},
        )
        self.assertEqual(lang, "ru")
        self.assertNotIn("Da Nang, Vietnam", dossier)
        self.assertIn("с территории РФ", loc_instructions)
        self.assertIn("выбирай 'Да'", loc_instructions)

    def test_answer_screening_question_skips_auto_learn_when_covered_by_existing_qa(self):
        opt_resp = _make_resp(json.dumps({
            "matched_qa_rules": ["QA#1: только удаленный формат"],
            "covered_by_existing_qa": True,
            "resume_facts_used": "",
            "selected_index": 1,
            "selected_option": "Нет",
        }, ensure_ascii=False))
        txt_resp = _make_resp(json.dumps({
            "question_dimension": "зарплатные ожидания",
            "matched_qa_rules": ["QA#16: от 150 000 руб"],
            "covered_by_existing_qa": True,
            "resume_facts_used": "",
            "draft_check": "Ответ полностью покрыт QA#16.",
            "answer": "От 150 000 руб на руки",
        }, ensure_ascii=False))

        with patch("core.llm.safe_chat_completion", side_effect=[opt_resp, txt_resp]), \
             patch("core.llm.auto_learn_and_save_qa_answer") as mock_learn, \
             patch("core.llm.log_question_to_queue"):
            ans_opt = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Готовы ли вы к работе в офисе?",
                options=["Да", "Нет"],
                lang="ru",
            )
            ans_txt = llm.answer_screening_question(
                client=MagicMock(),
                model_name="test-model",
                question_text="Укажите ожидаемый доход",
                lang="ru",
            )

        self.assertEqual(ans_opt, "Нет")
        self.assertEqual(ans_txt, "От 150 000 руб на руки")
        mock_learn.assert_not_called()

    def test_analyze_and_reply_hh_chat_skips_auto_learn_when_covered_by_existing_qa(self):
        resp = _make_resp(json.dumps({
            "is_rejection": False,
            "is_canned_ack": False,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": True,
            "question_summary": "Уточнение зарплатных ожиданий",
            "question_dimension": "зарплатные ожидания",
            "matched_qa_rules": ["QA#16: от 150 000 руб"],
            "covered_by_existing_qa": True,
            "resume_facts_used": "",
            "draft_check": "Покрыто QA#16",
            "needs_reply": True,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "Рассматриваю от 150 000 руб на руки.",
        }, ensure_ascii=False))
        with patch("core.llm.safe_chat_completion", return_value=resp), \
             patch("core.llm.auto_learn_and_save_qa_answer") as mock_learn, \
             patch("core.llm.log_question_to_queue"):
            res = llm.analyze_and_reply_hh_chat(
                client=MagicMock(),
                model_name="test-model",
                vacancy_title="Senior Java",
                company="Acme",
                incoming_messages_text="Подскажите ваши ожидания по зарплате?",
                auto_learn=True,
            )
        self.assertTrue(res["needs_reply"])
        self.assertTrue(res["covered_by_existing_qa"])
        mock_learn.assert_not_called()

    def test_auto_learn_skip_action_and_shows_6_keywords_in_prompt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            initial = {
                "answers": [
                    {
                        "keywords": [
                            "years of experience with java",
                            "years of spring boot",
                            "years of microservices",
                            "years of sql",
                            "years of postgresql",
                            "years of backend experience",
                        ],
                        "answer": "6 лет коммерческого опыта",
                        "auto_learned": False,
                        "source_questions": [],
                    }
                ],
                "default_fallback": "Senior Java",
            }
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(initial, f, ensure_ascii=False)

            captured = []

            def fake_chat(client, **kwargs):
                captured.append(kwargs["messages"][1]["content"])
                return _make_resp(json.dumps({
                    "should_save": True,
                    "action": "skip",
                    "merge_index": 0,
                    "keywords": [],
                    "concise_answer": "",
                }))

            with patch("core.llm.safe_chat_completion", side_effect=fake_chat):
                saved = llm.auto_learn_and_save_qa_answer(
                    client=MagicMock(),
                    model_name="test-model",
                    question_text="How many years of backend experience do you have?",
                    answer_text="6 years",
                    file_path=qa_path,
                )

            self.assertFalse(saved)
            self.assertEqual(len(captured), 1)
            self.assertIn("years of backend experience", captured[0])
            with open(qa_path, "r", encoding="utf-8") as f:
                after = json.load(f)
            self.assertEqual(len(after["answers"]), 1)

    def test_semantic_merge_new_qa_items_dedups_different_keywords_without_overwriting_manual(self):
        existing = [
            {
                "keywords": ["зарплатные ожидания", "желаемый доход"],
                "answer": "От 150 000 руб на руки",
                "auto_learned": False,
                "needs_review": False,
                "source_questions": ["Какие ваши зарплатные ожидания?"],
            }
        ]
        new_items = [
            {
                "keywords": ["salary expectations rub", "net salary rub"],
                "answer": "200000",
                "needs_review": False,
                "source_questions": ["What is your expected salary in RUB?"],
            },
            {
                "keywords": ["готовность к командировкам", "business trips"],
                "answer": "Да, готов к редким командировкам",
                "needs_review": False,
                "source_questions": ["Готовы ли вы к командировкам?"],
            },
        ]

        llm_resp = _make_resp(json.dumps({
            "decisions": [
                {"candidate_index": 0, "action": "merge", "target_index": 0},
                {"candidate_index": 1, "action": "create", "target_index": None},
            ]
        }))
        with patch("core.llm.safe_chat_completion", return_value=llm_resp):
            merged, added, needs_rev = llm.semantic_merge_new_qa_items(
                MagicMock(), "test-model", existing, new_items
            )

        self.assertEqual(added, 1)
        self.assertEqual(needs_rev, 0)
        self.assertEqual(len(merged), 2)
        # Проверенный ручной ответ не перезаписан, но source_question добавлен
        self.assertEqual(merged[0]["answer"], "От 150 000 руб на руки")
        self.assertIn("What is your expected salary in RUB?", merged[0]["source_questions"])
        self.assertEqual(merged[1]["answer"], "Да, готов к редким командировкам")

    def test_deduplicate_qa_database_merges_groups_preserves_manual_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            qa_path = os.path.join(tmpdir, "qa_answers.json")
            initial = {
                "answers": [
                    {
                        "keywords": ["зарплатные ожидания", "salary"],
                        "answer": "От 150 000 руб на руки / 2200 USD",
                        "auto_learned": False,
                        "needs_review": False,
                        "source_questions": ["Какие ожидания по зп?"],
                        "candidate_field": "salary_expectation_rub",
                    },
                    {
                        "keywords": ["salary expectations rub", "зарплата рубли"],
                        "answer": "150000",
                        "auto_learned": True,
                        "needs_review": False,
                        "source_questions": ["Expected salary in RUB?"],
                    },
                    {
                        "keywords": ["английский язык", "english level"],
                        "answer": "B2",
                        "auto_learned": False,
                        "needs_review": False,
                        "source_questions": [],
                    },
                ],
                "default_fallback": "Senior Java",
            }
            with open(qa_path, "w", encoding="utf-8") as f:
                json.dump(initial, f, ensure_ascii=False, indent=2)

            dedup_resp = _make_resp(json.dumps({
                "groups": [
                    {
                        "keep_index": 0,
                        "remove_indices": [1, 99],
                        "merged_answer": "От 150 000 руб на руки / 2200 USD",
                        "merged_keywords": ["зарплатные ожидания", "salary expectations", "зарплата рубли"],
                        "reason": "Дубли зарплатных ожиданий",
                    }
                ]
            }, ensure_ascii=False))

            with patch("core.llm.safe_chat_completion", return_value=dedup_resp):
                res = llm.deduplicate_qa_database(MagicMock(), "test-model", file_path=qa_path)

            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["before_count"], 3)
            self.assertEqual(res["after_count"], 2)
            self.assertEqual(res["removed_count"], 1)
            self.assertTrue(res["backup_path"] and os.path.exists(res["backup_path"]))

            with open(qa_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["answers"]), 2)
            self.assertFalse(saved["answers"][0]["auto_learned"])
            self.assertEqual(saved["answers"][0]["candidate_field"], "salary_expectation_rub")
            self.assertIn("Expected salary in RUB?", saved["answers"][0]["source_questions"])
            self.assertEqual(saved["answers"][1]["answer"], "B2")

    def test_date_of_birth_qa_priority_sync_and_context(self):
        """Дата рождения берётся приоритетно из Q&A, синхронизируется с config.json и попадает в контекст кандидата."""
        from pathlib import Path
        from core import onboarding

        qa_cfg = {
            "answers": [
                {
                    "keywords": ["дата рождения", "date of birth", "dob"],
                    "answer": "11.04.1990 (11 апреля 1990 года / April 11, 1990)",
                    "auto_learned": False,
                    "candidate_field": "date_of_birth",
                }
            ]
        }
        cand_stale = {"name": "Иван Иванов", "date_of_birth": "01.01.1985"}
        self.assertEqual(
            llm.get_candidate_date_of_birth(cand=cand_stale, qa_cfg=qa_cfg),
            "11.04.1990 (11 апреля 1990 года / April 11, 1990)",
        )
        # Фолбэк на candidate['date_of_birth'], если в Q&A нет записи
        self.assertEqual(
            llm.get_candidate_date_of_birth(cand=cand_stale, qa_cfg={"answers": []}),
            "01.01.1985",
        )
        ctx_en = llm.build_candidate_knowledge_context(cand={"name_en": "Ivan Ivanov", "date_of_birth": "11.04.1990"}, lang="en")
        self.assertIn("Date of Birth: 11.04.1990", ctx_en)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / "config.json").write_text(json.dumps({"candidate": {"name": "Иван"}}), encoding="utf-8")
            onboarding.sync_qa_item_to_candidate(tmp_path, qa_cfg["answers"][0])
            synced = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                synced["candidate"]["date_of_birth"],
                "11.04.1990 (11 апреля 1990 года / April 11, 1990)",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
