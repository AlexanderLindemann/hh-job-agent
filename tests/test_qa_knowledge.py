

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
            captured.append(kwargs["messages"][1]["content"])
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
            captured["prompt"] = kwargs["messages"][1]["content"]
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
            captured["prompt"] = kwargs["messages"][1]["content"]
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
