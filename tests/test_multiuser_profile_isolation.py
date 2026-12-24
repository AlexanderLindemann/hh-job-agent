#!/usr/bin/env python3
"""
Проверяет полную изоляцию профилей разных пользователей (без утечки захардкоженных
данных автора) и доменную валидацию в скоринге вакансий.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import db, llm
from agents import email_sender, getmatch_agent, gmail_inbox_agent


FORBIDDEN_AUTHOR_TOKENS = (
    "lindemann",
    "линдеманн",
    "a_lindemann",
    "alexanderlindemann",
    "aleksandrs.store",
    "idsmokedried",
    "833018523",
    "9505421842",
    "ленинск-кузнецк",
    "дананг",
    "da nang",
    "smartdeal",
    "дом.рф",
    "сбербанк",
)


def _assert_no_author_leak(test_case: unittest.TestCase, text: str, label: str = ""):
    low = (text or "").lower()
    for tok in FORBIDDEN_AUTHOR_TOKENS:
        test_case.assertNotIn(
            tok,
            low,
            f"Обнаружена утечка захардкоженных данных автора ({tok!r}) в {label or 'тексте'}",
        )


def _make_resp(content: str):
    msg = types.SimpleNamespace(content=content, reasoning_content="")
    choice = types.SimpleNamespace(message=msg, finish_reason="stop")
    usage = types.SimpleNamespace(prompt_tokens=100, completion_tokens=50)
    return types.SimpleNamespace(choices=[choice], usage=usage)


class TestMultiUserProfileIsolation(unittest.TestCase):
    def setUp(self):
        self._orig_data_dir = db.DATA_DIR
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        db.set_active_data_dir(self.tmp_path)
        llm.invalidate_runtime_caches()

        self.cv_en = str(self.tmp_path / "Gennadii_Tikhonov_CV_en.pdf")
        Path(self.cv_en).write_bytes(b"%PDF-1.4 mock")

        self.friend_cfg = {
            "target_query": "Unreal Engine",
            "search_queries": ["Unreal Engine", "Unreal Engine C++", "Gameplay Programmer"],
            "min_fit_score": 7,
            "only_remote": True,
            "model_name": "test-model",
            "cv_files": {"en": self.cv_en},
            "resume_titles": {"en": "Senior Unreal Engine Developer"},
            "cover_letters": {
                "en": "Hello! Applying with 6+ years in Unreal Engine C++ multiplayer gameplay."
            },
            "candidate": {
                "name": "Геннадий Тихонов",
                "name_en": "Gennadii Tikhonov",
                "title": "Senior Unreal Engine Developer · Gameplay & Multiplayer · C++",
                "email": "tihonovgena22@gmail.com",
                "phone": "+63 961 712 24 57",
                "telegram": "@tihonovgena",
                "linkedin": "https://www.linkedin.com/in/tihonovgena-gamedeveloper",
                "github": "https://github.com/tihonovgena",
                "portfolio": "",
                "english_level": "C1 (Advanced)",
                "location": "Philippines / Remote",
                "citizenship": "Russian Federation",
                "work_authorization": "Open to remote full-time or contract",
            },
            "resume_structured_en": (
                "Gennadii Tikhonov — Senior Unreal Engine Developer (6+ years UE4/UE5, C++, Blueprints, "
                "Gameplay & Multiplayer replication, PlayFab, VR Meta Quest 3, Unreal Insights)."
            ),
            "resume": (
                "Геннадий Тихонов — Senior Unreal Engine Developer (6+ лет UE4/UE5, C++, Blueprints, мультиплеер)."
            ),
            "linkedin": {
                "search_queries": ["Unreal Engine Developer", "Gameplay Programmer"],
            },
        }
        self.friend_qa = {
            "answers": [
                {
                    "keywords": ["unreal engine", "c++"],
                    "answer": "6+ years commercial experience with Unreal Engine 4/5 and C++.",
                    "auto_learned": False,
                },
                {
                    "keywords": ["embedded linux", "kernel", "yocto"],
                    "answer": "No commercial experience with Embedded Linux, kernel, or Yocto.",
                    "auto_learned": False,
                },
            ],
            "default_fallback": "",
        }
        (self.tmp_path / "config.json").write_text(
            json.dumps(self.friend_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (self.tmp_path / "qa_answers.json").write_text(
            json.dumps(self.friend_qa, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        llm.invalidate_runtime_caches()

    def tearDown(self):
        db.set_active_data_dir(self._orig_data_dir)
        llm.invalidate_runtime_caches()
        self._tmpdir.cleanup()

    def test_phone_info_resolves_philippines_and_never_vietnam(self):
        info_en = llm.get_candidate_phone_info(self.friend_cfg["candidate"], lang="en")
        self.assertEqual(info_en["dial_code"], "+63")
        self.assertEqual(info_en["country_name"], "Philippines")
        self.assertEqual(info_en["country_code_label"], "Philippines (+63)")
        self.assertEqual(info_en["local_digits"], "9617122457")
        self.assertEqual(info_en["e164"], "+639617122457")

        # Для кандидата с двумя телефонами (РФ + международный) конфиг работает без хардкода
        dual_cand = {
            "phone_ru_raw": "+79001112233",
            "phone_ru_digits": "9001112233",
            "phone_ru_country_code": "Russia (+7)",
            "phone_vn_raw": "+84900111222",
            "phone_vn_digits": "900111222",
            "phone_vn_country_code": "Vietnam (+84)",
        }
        ru_i = llm.get_candidate_phone_info(dual_cand, lang="ru")
        en_i = llm.get_candidate_phone_info(dual_cand, lang="en")
        self.assertEqual(ru_i["dial_code"], "+7")
        self.assertEqual(ru_i["local_digits"], "9001112233")
        self.assertEqual(en_i["dial_code"], "+84")
        self.assertEqual(en_i["local_digits"], "900111222")

    def test_identifiers_cv_path_and_cover_letter_have_no_author_leak(self):
        own = llm.get_candidate_own_identifiers()
        self.assertEqual(own["emails"], {"tihonovgena22@gmail.com"})
        self.assertEqual(own["telegrams"], {"tihonovgena"})
        self.assertEqual(llm.get_candidate_cv_path("en"), self.cv_en)
        self.assertEqual(llm.get_candidate_cv_path("ru"), self.cv_en)
        self.assertEqual(llm.detect_cv_language(self.cv_en, default_lang="ru"), "en")
        self.assertEqual(llm.get_candidate_resume_title("en"), "Senior Unreal Engine Developer")

        letter = llm.format_custom_cover_letter(
            "I have 6+ years building multiplayer games in Unreal Engine and C++.",
            lang="en",
            vacancy_title="Senior Unreal Engine Developer",
        )
        self.assertIn("https://t.me/tihonovgena", letter)
        self.assertIn("tihonovgena22@gmail.com", letter)
        self.assertNotIn("Resume:", letter)
        _assert_no_author_leak(self, letter, "format_custom_cover_letter")

    def test_scoring_prompts_enforce_domain_compatibility_and_no_author_leak(self):
        val_en = llm.build_default_vacancy_validation_prompt("en", self.friend_cfg)
        val_ru = llm.build_default_vacancy_validation_prompt("ru", self.friend_cfg)
        for label, prompt_txt in (("validation_en", val_en), ("validation_ru", val_ru)):
            _assert_no_author_leak(self, prompt_txt, label)
            self.assertIn("C++", prompt_txt)
            self.assertIn("Embedded Linux", prompt_txt)
            self.assertIn("Unreal Engine", prompt_txt)

        self.assertIn("C1 (Advanced)", val_en)
        self.assertIn("НЕ ПОВЫШАЕТ ОЦЕНКУ ВЫШЕ ОСИ 1", val_en)

        captured_messages = []

        def fake_completion(client, **kwargs):
            captured_messages.append(kwargs.get("messages") or [])
            return _make_resp(
                json.dumps(
                    {
                        "is_target_stack": False,
                        "is_primary_stack": False,
                        "has_ai_or_llm_component": False,
                        "stack_verdict": "Чужой инженерный домен Embedded Linux / Kernel / Yocto",
                        "language": "en",
                        "english_and_local_lang_ok": True,
                        "work_format": "global_remote",
                        "work_format_desc": "Global Remote",
                        "relocation_status": "not_needed_remote",
                        "relocation_desc": "Remote",
                        "has_visa_or_citizenship_barrier": False,
                        "is_russian_friendly": False,
                        "russian_bonus_desc": "Международная англоязычная среда",
                        "fit_score": 3,
                        "match_level": "НЕ ПОДХОДИТ (1-4/10)",
                        "verdict": "Вакансия требует Embedded Linux, kernel, Debian/Yocto, а кандидат специализируется на Unreal Engine GameDev.",
                        "cover_letter": "",
                    },
                    ensure_ascii=False,
                )
            )

        with patch.object(llm, "safe_chat_completion", side_effect=fake_completion):
            res = llm._score_international_vacancy(
                client=MagicMock(),
                model_name="test-model",
                vacancy_title="Embedded Linux Senior Software Engineer - Optimisation",
                company_name="Canonical",
                vacancy_text="Optimize Ubuntu from kernel through GUI. Debian/RPM/Yocto packaging, C and C++.",
                resume_text=self.friend_cfg["resume_structured_en"],
                candidate_cfg=self.friend_cfg["candidate"],
                vac_lang="en",
            )

        self.assertEqual(res["fit_score"], 3)
        self.assertTrue(captured_messages)
        sys_msg = captured_messages[0][0]["content"]
        self.assertIn("Gennadii Tikhonov", sys_msg)
        self.assertIn("C1 (Advanced)", sys_msg)
        self.assertIn("ИНЖЕНЕРНЫЙ ДОМЕН", sys_msg)
        self.assertIn("НИКОГДА не могут поднять fit_score", sys_msg)
        _assert_no_author_leak(self, sys_msg, "_score_international_vacancy system prompt")

    def test_chat_triage_and_contact_extraction_have_no_author_leak(self):
        captured = []

        def fake_completion(client, **kwargs):
            captured.append(kwargs.get("messages") or [])
            return _make_resp(json.dumps({"items": []}, ensure_ascii=False))

        with patch.object(llm, "safe_chat_completion", side_effect=fake_completion):
            llm.llm_triage_telegram_posts(
                client=MagicMock(),
                model_name="test-model",
                posts_batch=[{"index": 1, "text": "Senior Unreal Engine C++ dev remote", "sender": "HR", "links": []}],
                channel_label="@gamedev_jobs",
            )
        triage_sys = captured[0][0]["content"]
        self.assertIn("Unreal Engine", triage_sys)
        self.assertNotIn("без Java/Kotlin/AI", triage_sys)
        _assert_no_author_leak(self, triage_sys, "llm_triage_telegram_posts")

        lang, dossier, _qa, loc_instr = llm._build_chat_language_and_location_context(
            incoming_text="Здравствуйте! Подскажите ваш опыт с Unreal Engine?",
            meta_text="Unreal Engine Developer",
            cand=self.friend_cfg["candidate"],
            qa_cfg=self.friend_qa,
        )
        self.assertEqual(lang, "ru")
        _assert_no_author_leak(self, dossier + "\n" + loc_instr, "_build_chat_language_and_location_context")

        organized = llm.organize_extracted_contacts(
            {
                "page_status": "ready_to_apply",
                "contacts": [
                    {"network": "email", "account": "tihonovgena22@gmail.com", "is_service_support_or_bot": False},
                    {"network": "email", "account": "hr@studio.games", "is_service_support_or_bot": False},
                    {"network": "telegram", "account": "@tihonovgena", "is_service_support_or_bot": False},
                    {"network": "telegram", "account": "@recruiter_games", "is_service_support_or_bot": False},
                ],
            },
            candidate_cfg=self.friend_cfg["candidate"],
        )
        self.assertEqual(organized["emails"], ["hr@studio.games"])
        self.assertEqual(organized["telegrams"], ["@recruiter_games"])

    def test_email_gmail_and_getmatch_use_active_candidate_profile(self):
        with patch.object(email_sender, "CONFIG_PATH", str(self.tmp_path / "config.json")):
            html = email_sender.build_rich_cover_letter_html(
                "Hello!\nApplying for Unreal Engine role.\nTelegram: https://t.me/tihonovgena",
                is_en=True,
            )
            _assert_no_author_leak(self, html, "email_sender.build_rich_cover_letter_html")
            self.assertNotIn("cv-preview-card", html)

        followup_en = gmail_inbox_agent.build_followup_message("Epic Studio", "Senior Unreal Developer", is_en=True)
        self.assertIn("Gennadii Tikhonov", followup_en)
        self.assertIn("@tihonovgena", followup_en)
        self.assertIn("tihonovgena22@gmail.com", followup_en)
        _assert_no_author_leak(self, followup_en, "gmail_inbox_agent.build_followup_message")

        with patch.object(
            llm,
            "safe_chat_completion",
            return_value=_make_resp(json.dumps({"specs": ["gamedev", "c_plus_plus"]})),
        ):
            specs = getmatch_agent.resolve_getmatch_specs(
                self.friend_cfg,
                llm_client=MagicMock(),
                model_name="test-model",
            )
        self.assertEqual(specs, ["gamedev", "c_plus_plus"])

    def test_onboarding_queries_compaction_detects_long_and_duplicate_phrases(self):
        from core import onboarding

        bad_ru = [
            "Java Kotlin Backend",
            "Java Backend FinTech",
            "Java Spring Boot микросервисы",
            "Java разработчик highload",
            "Java Backend AI LLM",
        ]
        bad_en = [
            "Senior Java Backend Engineer",
            "Java Spring Boot Microservices",
            "Java Developer Kubernetes AWS",
        ]
        issues = onboarding._queries_need_compaction(bad_ru, bad_en, "Java Kotlin Backend")
        self.assertTrue(any("длиннее 2 слов" in x for x in issues))
        self.assertTrue(any("повтор базового слова" in x for x in issues))

        good_java_issues = onboarding._queries_need_compaction(
            ["Java", "Kotlin", "LLM", "AI Backend", "Spring AI"],
            ["Java Developer", "Kotlin Developer", "LLM Engineer", "AI Backend"],
            "Java",
        )
        self.assertEqual(good_java_issues, [])

        good_unreal_issues = onboarding._queries_need_compaction(
            ["Unreal Engine", "Gameplay Programmer", "UE5"],
            ["Unreal Engine", "Gameplay Programmer", "C++ Game"],
            "Unreal Engine",
        )
        self.assertEqual(good_unreal_issues, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
