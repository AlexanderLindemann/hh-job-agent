

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import docx
from fastapi.testclient import TestClient

import app_server
from core import db
from core import onboarding


def _make_fake_llm_response(payload: dict):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))
            )
        ]
    )


class TestOnboardingFlow(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_dir = Path(self.tmpdir.name)
        self.orig_project_dir = db.PROJECT_DIR
        self.orig_data_dir = db.DATA_DIR
        self.orig_db_path = db.DB_PATH
        self.orig_app_project_dir = app_server.PROJECT_DIR
        self.orig_env_data_dir = os.environ.get("JOB_AGENT_DATA_DIR")
        db.close_thread_connection()
        db.PROJECT_DIR = self.project_dir
        db.DATA_DIR = self.project_dir
        db.DB_PATH = self.project_dir / "job_agent.db"
        app_server.PROJECT_DIR = self.project_dir
        app_server._sync_profile_paths()

    def tearDown(self):
        db.close_thread_connection()
        db.PROJECT_DIR = self.orig_project_dir
        db.DATA_DIR = self.orig_data_dir
        db.DB_PATH = self.orig_db_path
        app_server.PROJECT_DIR = self.orig_app_project_dir
        app_server._sync_profile_paths()
        if self.orig_env_data_dir is None:
            os.environ.pop("JOB_AGENT_DATA_DIR", None)
        else:
            os.environ["JOB_AGENT_DATA_DIR"] = self.orig_env_data_dir
        self.tmpdir.cleanup()

    def test_workspace_init_and_status_on_fresh_directory(self):
        with patch(
            "core.onboarding.check_llm_status.get_llm_detailed_status",
            return_value={"server_online": False, "bionic_online": False, "models": {"text": {"loaded": False}}},
        ):
            status = onboarding.get_onboarding_status(self.project_dir)
        self.assertTrue(status["needs_onboarding"])
        self.assertTrue(status["workspace"]["db_ready"])
        self.assertTrue(status["workspace"]["config_ready"])
        self.assertTrue(status["workspace"]["qa_ready"])
        self.assertFalse(status["step2_llm_ready"])
        self.assertFalse(status["step3_resumes"]["has_ru"])
        self.assertFalse(status["step3_resumes"]["has_en"])

    def test_scan_llm_prioritizes_multimodal_models(self):
        def fake_http_get(url: str, timeout: float = 1.5):
            if url == "http://127.0.0.1:11434/api/tags":
                return {
                    "models": [
                        {"name": "llama3.2:latest"},
                        {"name": "qwen2.5vl:7b"},
                    ]
                }
            return None

        with patch("core.onboarding._http_get_json", side_effect=fake_http_get), \
             patch("core.onboarding._find_ollama_binary", return_value="/usr/local/bin/ollama"), \
             patch("core.onboarding.check_llm_status.list_available_models", return_value=[]), \
             patch("core.check_llm_status.LMS_BIN", str(self.project_dir / "no-lms")), \
             patch("core.onboarding.shutil.which", return_value=None), \
             patch("core.onboarding.check_llm_status.find_lmstudio_app", return_value=None):
            res = onboarding.scan_local_llm_providers(self.project_dir)

        self.assertGreaterEqual(len(res["models"]), 2)
        self.assertEqual(res["recommended_model"]["model_id"], "qwen2.5vl:7b")
        self.assertTrue(res["recommended_model"]["is_multimodal"])
        self.assertIsNone(res["auto_started_provider"])
        self.assertIsNone(res["auto_loaded_previous_model"])

    def test_scan_llm_autostarts_provider_and_autoloads_previous_model(self):
        cfg_path = self.project_dir / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        cfg["lm_studio_url"] = "http://127.0.0.1:1235/v1"
        cfg["model_name"] = "qwen2.5vl:7b"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        fake_lms = self.project_dir / "fake-lms"
        fake_lms.write_text("", encoding="utf-8")

        lm_probe_calls = {"n": 0}

        def fake_http_get(url: str, timeout: float = 1.5):
            if url == "http://127.0.0.1:1235/v1/models":
                lm_probe_calls["n"] += 1
                if lm_probe_calls["n"] == 1:
                    return None
                return {"data": [{"id": "qwen2.5vl:7b"}]}
            return None

        catalog_calls = {"n": 0}

        def fake_list_models():
            catalog_calls["n"] += 1
            if catalog_calls["n"] == 1:
                return [{"key": "qwen2.5vl:7b", "loaded": False}]
            return [{"key": "qwen2.5vl:7b", "loaded": True}]

        with patch("core.onboarding._http_get_json", side_effect=fake_http_get), \
             patch("core.onboarding._find_ollama_binary", return_value=None), \
             patch("core.check_llm_status.LMS_BIN", str(fake_lms)), \
             patch("core.onboarding.shutil.which", return_value=None), \
             patch("core.onboarding.check_llm_status.find_lmstudio_app", return_value=None), \
             patch("core.onboarding.check_llm_status.try_autostart_server", return_value=True) as mock_autostart, \
             patch("core.onboarding.check_llm_status.list_available_models", side_effect=fake_list_models), \
             patch("core.onboarding.check_llm_status.try_autoload_model_with_reason", return_value=(True, "")) as mock_load, \
             patch("core.onboarding.time.sleep"):
            res = onboarding.scan_local_llm_providers(self.project_dir)

        mock_autostart.assert_called_once_with(port=1235)
        mock_load.assert_called_once_with("qwen2.5vl:7b", unload_others=True)
        self.assertEqual(res["auto_started_provider"], "lmstudio")
        self.assertEqual(res["auto_loaded_previous_model"], "qwen2.5vl:7b")
        lm_models = [m for m in res["models"] if m["provider_id"] == "lmstudio"]
        self.assertTrue(any(m["model_id"] == "qwen2.5vl:7b" and m["loaded"] for m in lm_models))

    def test_docx_upload_ru_then_en_enriches_without_duplicates_and_clears_needs_review(self):
        onboarding.ensure_local_workspace_initialized(self.project_dir)
        cfg_path = self.project_dir / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["lm_studio_url"] = "http://127.0.0.1:11434/v1"
        cfg["model_name"] = "qwen2.5vl:7b"
        cfg["vision_model"] = "qwen2.5vl:7b"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        doc_ru = docx.Document()
        doc_ru.add_paragraph("Иван Петров — Senior Java / Kotlin Backend Developer, 6 лет опыта, Москва.")
        doc_ru.add_paragraph("Стек: Java 21, Spring Boot, Kafka, PostgreSQL, Docker. Email: ivan@example.com")
        buf_ru = io.BytesIO()
        doc_ru.save(buf_ru)
        ru_b64 = base64.b64encode(buf_ru.getvalue()).decode("ascii")

        doc_en = docx.Document()
        doc_en.add_paragraph("Ivan Petrov — Senior Java/Kotlin Engineer, 6+ years experience, Remote B2B.")
        doc_en.add_paragraph("Stack: Java, Kotlin, Spring Boot, Kafka, AWS, LLM Agents.")
        buf_en = io.BytesIO()
        doc_en.save(buf_en)
        en_b64 = base64.b64encode(buf_en.getvalue()).decode("ascii")

        def fake_safe_chat(client, **kwargs):
            task = kwargs.get("task_name", "")
            user_text = kwargs["messages"][1]["content"] if len(kwargs.get("messages", [])) > 1 else ""
            if task == "qa_semantic_batch_merge":
                # Если в кандидатах есть дубль Java — мержим в существующую запись, иначе создаём
                if "C0. [java experience, java]" in user_text:
                    return _make_fake_llm_response({
                        "decisions": [{"candidate_index": 0, "action": "merge", "target_index": 1}]
                    })
                return _make_fake_llm_response({
                    "decisions": [{"candidate_index": 0, "action": "create", "target_index": None}]
                })
            if '"missing_indices"' in user_text:
                # При загрузке EN-резюме не хватает только визового пункта (индекс 9)
                return _make_fake_llm_response({"missing_indices": [9]})
            if "Язык резюме: RU" in user_text and "vacancy_validation_prompt" in user_text:
                return _make_fake_llm_response({
                    "resume_title": "Senior Java / Kotlin Backend Developer",
                    "resume_structured": "Java 21, Kotlin, Spring Boot, Kafka, PostgreSQL — 6 лет опыта.",
                    "vacancy_validation_prompt": "RU-критерии: Java/Kotlin Highload (7-10), без проверки удалёнки и загран-виз.",
                    "resume_short": "Senior Java/Kotlin разработчик с 6 годами опыта в highload.",
                    "cover_letter_template": "Здравствуйте! Направляю резюме на позицию Java/Kotlin.",
                    "cover_letter_tone": "Уверенный инженерный стиль",
                    "candidate": {"name": "Иван Петров", "email": "ivan@example.com", "city_ru": "Москва"},
                })
            if "Язык резюме: RU. Пакет HR 1/" in user_text:
                return _make_fake_llm_response({
                    "items": [
                        {
                            "keywords": ["зарплата в рублях", "желаемый доход", "зарплатная вилка"],
                            "answer": "",
                            "needs_review": True,
                            "source_questions": ["Какие ваши зарплатные ожидания?"],
                        },
                    ]
                })
            if "Язык резюме: RU. Пакет HR 2/" in user_text:
                return _make_fake_llm_response({"items": []})
            if "Язык резюме: RU." in user_text and "про стаж в годах" in user_text:
                return _make_fake_llm_response({
                    "items": [
                        {
                            "keywords": ["опыт java", "java experience", "spring boot"],
                            "answer": "6 лет коммерческой разработки на Java и Spring Boot.",
                            "needs_review": False,
                            "source_questions": ["Сколько лет опыта с Java и Spring Boot?"],
                        },
                    ]
                })
            if "Язык резюме: RU." in user_text and "технических и проектных" in user_text:
                return _make_fake_llm_response({"items": []})
            if "Язык резюме: RU." in user_text and "поисковых запросов" in user_text:
                return _make_fake_llm_response({
                    "target_query": "Java",
                    "search_queries": ["Java", "Kotlin", "Spring AI"],
                    "linkedin_queries": ["Java Developer"],
                    "city": "Москва",
                    "only_remote": False,
                })
            if "Язык резюме: EN" in user_text and "vacancy_validation_prompt" in user_text:
                return _make_fake_llm_response({
                    "resume_title": "Senior Java/Kotlin Engineer",
                    "resume_structured": "6+ years in Java, Kotlin, Spring Boot, Kafka, AWS, LLM Agents.",
                    "vacancy_validation_prompt": "EN-критерии: Java/Kotlin + виза/Global Remote B2B + English B2 (без Native/C2).",
                    "resume_short": "Senior Java/Kotlin Engineer.",
                    "cover_letter_template": "Hello! Please find my CV attached.",
                    "cover_letter_tone": "Concise senior backend style",
                    "candidate": {"name_en": "Ivan Petrov"},
                })
            if "Язык резюме: EN. Пакет HR 1/" in user_text:
                return _make_fake_llm_response({
                    "items": [
                        {
                            "keywords": ["visa sponsorship", "виза", "work authorization"],
                            "answer": "",
                            "needs_review": True,
                            "source_questions": ["Do you require visa sponsorship?"],
                        },
                    ]
                })
            if "Язык резюме: EN." in user_text and "про стаж в годах" in user_text:
                return _make_fake_llm_response({
                    "items": [
                        {
                            "keywords": ["java experience", "java"],
                            "answer": "6+ years of Java",
                            "needs_review": False,
                            "source_questions": ["Years of Java experience?"],
                        },
                    ]
                })
            if "Язык резюме: EN." in user_text and "технических и проектных" in user_text:
                return _make_fake_llm_response({"items": []})
            return _make_fake_llm_response({
                "target_query": "Java",
                "search_queries": ["Java", "Kotlin"],
                "linkedin_queries": ["Senior Java Engineer", "Kotlin Backend"],
                "city": "Remote",
                "only_remote": True,
            })

        with patch.object(app_server, "PROJECT_DIR", self.project_dir), \
             patch("core.llm.safe_chat_completion", side_effect=fake_safe_chat), \
             patch("core.llm.hardware_inference_lock") as mock_lock:
            mock_lock.return_value.__enter__.return_value = None
            mock_lock.return_value.__exit__.return_value = False

            client = TestClient(app_server.app)

            res_ru = client.post(
                "/api/onboarding/upload_resume",
                json={"lang": "ru", "filename": "cv_ru.docx", "content_base64": ru_b64},
            )
            self.assertEqual(res_ru.status_code, 200)
            events_ru = [json.loads(line) for line in res_ru.text.strip().splitlines() if line.strip()]
            self.assertEqual(events_ru[-1]["type"], "result")
            self.assertTrue((self.project_dir / "cv" / "CV_ru.docx").exists())

            res_en = client.post(
                "/api/onboarding/upload_resume",
                json={"lang": "en", "filename": "cv_en.docx", "content_base64": en_b64},
            )
            self.assertEqual(res_en.status_code, 200)
            events_en = [json.loads(line) for line in res_en.text.strip().splitlines() if line.strip()]
            self.assertEqual(events_en[-1]["type"], "result")
            self.assertTrue((self.project_dir / "cv" / "CV_en.docx").exists())

            qa_saved = json.loads((self.project_dir / "qa_answers.json").read_text(encoding="utf-8"))
            self.assertEqual(len(qa_saved["answers"]), 3)
            self.assertTrue(qa_saved["answers"][0]["needs_review"])

            upd = client.post(
                "/api/qa/update",
                json={
                    "index": 0,
                    "keywords": qa_saved["answers"][0]["keywords"],
                    "answer": "От 400 000 руб на руки",
                    "auto_learned": False,
                    "needs_review": False,
                    "source_questions": qa_saved["answers"][0]["source_questions"],
                },
            )
            self.assertEqual(upd.status_code, 200)
            qa_after = json.loads((self.project_dir / "qa_answers.json").read_text(encoding="utf-8"))
            self.assertFalse(qa_after["answers"][0]["needs_review"])
            self.assertEqual(qa_after["answers"][0]["answer"], "От 400 000 руб на руки")

            q_save = client.post(
                "/api/onboarding/search_settings",
                json={"search_queries": ["Java", "Kotlin", "AI Backend"], "city": "Москва", "only_remote": True},
            )
            self.assertEqual(q_save.status_code, 200)
            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["search_queries"], ["Java", "Kotlin", "AI Backend"])
            self.assertTrue(cfg_after["only_remote"])
            self.assertEqual(
                cfg_after["vacancy_validation_prompt_ru"],
                "RU-критерии: Java/Kotlin Highload (7-10), без проверки удалёнки и загран-виз.",
            )
            self.assertEqual(
                cfg_after["vacancy_validation_prompt_en"],
                "EN-критерии: Java/Kotlin + виза/Global Remote B2B + English B2 (без Native/C2).",
            )

    def test_profile_switching_preserves_profile1_and_isolates_profile2_cold_start(self):
        p1_cfg = {
            "target_query": "Rust",
            "search_queries": ["Rust", "Systems"],
            "model_name": "gemma-4",
            "vision_model": "gemma-4",
            "resume_structured_ru": "Опыт Rust 5 лет",
            "candidate": {"name": "Тест Основной", "email": "p1@example.com"},
        }
        (self.project_dir / "config.json").write_text(json.dumps(p1_cfg, ensure_ascii=False), encoding="utf-8")
        (self.project_dir / "qa_answers.json").write_text(
            json.dumps({"answers": [{"keywords": ["rust"], "answer": "5 лет"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        db.set_active_data_dir(self.project_dir)
        db.upsert_vacancy({"url": "https://hh.ru/vacancy/999001", "title": "Rust Dev", "company": "P1Co", "status": "Успешно"})

        with patch.object(app_server, "PROJECT_DIR", self.project_dir), \
             patch("core.onboarding.check_llm_status.get_llm_detailed_status", return_value={"server_online": False, "bionic_online": False, "models": {"text": {"loaded": False}}}), \
             patch.object(db, "PROJECT_DIR", self.project_dir):
            app_server._sync_profile_paths()
            client = TestClient(app_server.app)

            sum1 = client.get("/api/resume_summary")
            self.assertEqual(sum1.status_code, 200)
            self.assertTrue(sum1.json()["has_ru"])
            self.assertEqual(sum1.json()["search_queries"], ["Rust", "Systems"])

            sw2 = client.post("/api/profiles/switch", json={"profile_id": "profile_2"})
            self.assertEqual(sw2.status_code, 200)
            d2 = sw2.json()
            self.assertEqual(d2["active_profile"], "profile_2")
            self.assertTrue(d2["onboarding"]["needs_onboarding"])
            self.assertEqual(db.get_vacancies_count(), 0)

            sum2 = client.get("/api/resume_summary").json()
            self.assertFalse(sum2["has_ru"])
            self.assertEqual(sum2["qa_total"], 0)
            self.assertEqual(sum2["cover_letter_tone"], "")
            self.assertEqual(sum2["candidate"], {})
            self.assertEqual(sum2["cover_letters"], {})
            self.assertEqual(sum2["resume_titles"], {"ru": "", "en": ""})
            self.assertEqual(sum2["vacancy_validation_prompt_ru"], "")
            self.assertEqual(sum2["vacancy_validation_prompt_en"], "")

            rst = client.post("/api/profiles/reset_sandbox")
            self.assertEqual(rst.status_code, 200)
            sum2_after = client.get("/api/resume_summary").json()
            self.assertEqual(sum2_after["cover_letter_tone"], "")
            self.assertEqual(sum2_after["candidate"], {})

            sw1 = client.post("/api/profiles/switch", json={"profile_id": "profile_1"})
            self.assertEqual(sw1.status_code, 200)
            self.assertEqual(sw1.json()["active_profile"], "profile_1")
            self.assertEqual(db.get_vacancies_count(), 1)
            p1_qa = client.get("/api/qa").json()
            self.assertEqual(len(p1_qa["answers"]), 1)
            self.assertEqual(p1_qa["answers"][0]["answer"], "5 лет")

    def test_onboarding_llm_call_uses_real_safe_chat_completion_without_deadlock(self):
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kw: _make_fake_llm_response({"ok": True, "title": "Java Dev"})
                )
            )
        )
        cfg = {"lm_studio_url": "http://127.0.0.1:1235/v1", "model_name": "google/gemma-4-26b-a4b-qat"}
        with patch("core.llm.tempfile.gettempdir", return_value=str(self.project_dir)), \
             patch("core.llm.LAST_VISION_TS_FILE", str(self.project_dir / "last_vision.time")), \
             patch("core.llm.get_llm_client", return_value=fake_client):
            parsed = onboarding._call_onboarding_llm_json(cfg, "sys", "usr", max_tokens=200)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["title"], "Java Dev")

    def test_bridge_launcher_builds_token_url_without_terminal(self):
        import bridge_launcher

        (self.project_dir / ".bridge_token").write_text("tok_abc_123", encoding="utf-8")
        opened = []
        with patch.object(bridge_launcher, "PROJECT_DIR", self.project_dir), \
             patch.object(bridge_launcher, "ensure_bridge_running", return_value=True), \
             patch.object(bridge_launcher.webbrowser, "open", side_effect=lambda u: opened.append(u)):
            url = bridge_launcher.open_web_ui(web_url="https://hh-job-agent.vercel.app")
        self.assertEqual(url, "https://hh-job-agent.vercel.app/#token=tok_abc_123")
        self.assertEqual(opened, ["https://hh-job-agent.vercel.app/#token=tok_abc_123"])

    def test_hr_checklist_has_comprehensive_non_overlapping_topics(self):
        self.assertGreaterEqual(len(onboarding.HR_CHECKLIST_ITEMS), 16)
        seen_keywords = set()
        for item in onboarding.HR_CHECKLIST_ITEMS:
            kws = {k.strip().lower() for k in item.get("keywords", []) if k.strip()}
            self.assertGreaterEqual(len(kws), 3)
            overlap = seen_keywords & kws
            self.assertEqual(overlap, set(), f"Duplicate HR checklist keywords: {overlap}")
            seen_keywords |= kws

    def test_resume_summary_edits_sync_qa_and_inject_tone_into_prompt(self):
        from core import llm
        cfg = {
            "target_query": "Java",
            "search_queries": ["Java", "Kotlin"],
            "model_name": "gemma-4",
            "vision_model": "gemma-4",
            "resume_titles": {"ru": "Senior Java Developer"},
            "resume_structured_ru": "Опыт Java 6 лет, Kafka, Spring Boot.",
            "cover_letter_tone": "Старый тон",
            "cover_letters": {"ru": "Старый шаблон"},
            "candidate": {"name": "Иван Петров", "email": "old@example.com"},
        }
        (self.project_dir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        (self.project_dir / "qa_answers.json").write_text(
            json.dumps(
                {
                    "answers": [
                        {"keywords": ["номер телефона", "phone number"], "answer": "+70000000000", "needs_review": False}
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        db.set_active_data_dir(self.project_dir)

        captured_prompts = []
        market_mode = {"scope": "rf_domestic", "lang": "ru", "reason": "Российская компания"}
        scoring_payload = {"current": {
            "is_target_stack": True,
            "is_primary_stack": True,
            "fit_score": 9,
            "language": "ru",
            "verdict": "Подходит",
            "cover_letter": "Имею 6 лет опыта в highload Java и Kafka",
        }}

        def fake_create(**kwargs):
            user_prompt = kwargs["messages"][1]["content"]
            captured_prompts.append(user_prompt)
            if '"market_scope": "<rf_domestic | international_or_relocation>"' in user_prompt:
                return _make_fake_llm_response({
                    "market_scope": market_mode["scope"],
                    "language": market_mode["lang"],
                    "reason": market_mode["reason"],
                })
            return _make_fake_llm_response(scoring_payload["current"])

        fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

        with patch.object(app_server, "PROJECT_DIR", self.project_dir), \
             patch.object(db, "PROJECT_DIR", self.project_dir), \
             patch("core.llm.tempfile.gettempdir", return_value=str(self.project_dir)), \
             patch("core.llm.LAST_VISION_TS_FILE", str(self.project_dir / "last_vision.time")), \
             patch("core.llm.get_llm_client", return_value=fake_client):
            app_server._sync_profile_paths()
            llm.invalidate_runtime_caches()
            client = TestClient(app_server.app)

            upd = client.post(
                "/api/resume_summary/update",
                json={
                    "resume_title": "Senior Java/Kotlin Backend Engineer",
                    "search_queries": ["Java", "Kotlin", "Spring AI"],
                    "linkedin_queries": ["Java Engineer", "AI Backend"],
                    "cover_letter_tone": "Сдержанный инженерный тон с акцентом на Highload и Kafka",
                    "cover_letters": {"ru": "Добрый день! Мое резюме: https://example.com"},
                    "vacancy_validation_prompt_ru": "МОЙ_РУ_ПРОМПТ: оценивай Java/Kotlin в РФ без штрафа за офис.",
                    "vacancy_validation_prompt_en": "МОЙ_ЕН_ПРОМПТ: проверяй визу, релокацию и B2 English.",
                    "candidate": {"phone": "+79991112233", "email": "new@example.com", "telegram": "@new_tg"},
                },
            )
            self.assertEqual(upd.status_code, 200)
            body = upd.json()
            self.assertEqual(body["resume_titles"]["ru"], "Senior Java/Kotlin Backend Engineer")
            self.assertEqual(body["search_queries"], ["Java", "Kotlin", "Spring AI"])
            self.assertEqual(body["linkedin_queries"], ["Java Engineer", "AI Backend"])
            self.assertEqual(body["cover_letters"]["ru"], "Добрый день! Мое резюме: https://example.com")
            self.assertEqual(body["vacancy_validation_prompt_ru"], "МОЙ_РУ_ПРОМПТ: оценивай Java/Kotlin в РФ без штрафа за офис.")
            self.assertEqual(body["vacancy_validation_prompt_en"], "МОЙ_ЕН_ПРОМПТ: проверяй визу, релокацию и B2 English.")
            self.assertEqual(body["candidate"]["phone"], "+79991112233")

            qa_after = json.loads((self.project_dir / "qa_answers.json").read_text(encoding="utf-8"))
            answers = qa_after["answers"]
            phone_entry = next(a for a in answers if "номер телефона" in a["keywords"])
            self.assertEqual(phone_entry["answer"], "+79991112233")
            email_entry = next(a for a in answers if a.get("candidate_field") == "email")
            self.assertEqual(email_entry["answer"], "new@example.com")

            email_idx = answers.index(email_entry)
            qa_upd = client.post(
                "/api/qa/update",
                json={"index": email_idx, "keywords": email_entry["keywords"], "answer": "synced@example.com"},
            )
            self.assertEqual(qa_upd.status_code, 200)
            cfg_after = json.loads((self.project_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["candidate"]["email"], "synced@example.com")

            res = llm.analyze_vacancy(
                fake_client,
                "gemma-4",
                "Senior Java Engineer",
                "Т-Банк",
                "Ищем Senior Java разработчика с опытом Kafka, Spring Boot и распределенных систем в офис в Москве.",
                "",
            )
            self.assertEqual(res["fit_score"], 9)
            self.assertEqual(res["market_scope"], "rf_domestic")
            self.assertEqual(len(captured_prompts), 2)
            self.assertNotIn("Опыт Java 6 лет", captured_prompts[0])
            self.assertIn("МОЙ_РУ_ПРОМПТ: оценивай Java/Kotlin в РФ без штрафа за офис.", captured_prompts[1])
            self.assertIn("Сдержанный инженерный тон с акцентом на Highload и Kafka", captured_prompts[1])
            self.assertIn("Добрый день! Мое резюме: https://example.com", captured_prompts[1])
            self.assertIn("https://t.me/new_tg", res["cover_letter"])
            self.assertIn("synced@example.com", res["cover_letter"])

            captured_prompts.clear()
            market_mode.update({"scope": "international_or_relocation", "lang": "ru", "reason": "Команда на Кипре, нужна релокация"})
            scoring_payload["current"] = {
                "is_target_stack": True,
                "is_primary_stack": True,
                "language": "ru",
                "english_and_local_lang_ok": True,
                "work_format": "office_no_sponsor",
                "has_visa_or_citizenship_barrier": True,
                "is_russian_friendly": True,
                "fit_score": 8,
                "verdict": "Русскоязычная команда на Кипре, но без визового спонсорства",
                "cover_letter": "Привет!",
            }
            res_intl = llm.analyze_vacancy(
                fake_client,
                "gemma-4",
                "Senior Java Developer",
                "CyprusRuTech",
                "Ищем Senior Java разработчика в русскоязычную команду в Лимассол, офис, только с действующим ВНЖ Кипра.",
                "",
            )
            self.assertEqual(res_intl["market_scope"], "international_or_relocation")
            self.assertEqual(res_intl["fit_score"], 4)
            self.assertEqual(res_intl["language"], "ru")
            self.assertEqual(len(captured_prompts), 2)
            self.assertIn("МОЙ_ЕН_ПРОМПТ: проверяй визу, релокацию и B2 English.", captured_prompts[1])

    def test_extract_resume_text_includes_docx_hyperlinks(self):
        import docx
        from docx.opc.constants import RELATIONSHIP_TYPE

        doc = docx.Document()
        p = doc.add_paragraph("Иван Петров — Senior Java Developer")
        doc.part.relate_to("https://github.com/ivan-dev", RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
        buf = io.BytesIO()
        doc.save(buf)

        extracted = onboarding.extract_resume_text(filename="cv.docx", file_bytes=buf.getvalue())
        self.assertIn("Иван Петров", extracted)
        self.assertIn("https://github.com/ivan-dev", extracted)

    def test_onboarding_llm_json_retries_on_invalid_json_and_validates_schema(self):
        attempts = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not a json at all", reasoning_content=""))]),
            _make_fake_llm_response({"wrong_key": 123}),
            _make_fake_llm_response({"items": [{"keywords": ["kafka"], "answer": "4 года"}]}),
        ]
        it = iter(attempts)
        cfg = {"lm_studio_url": "http://127.0.0.1:1235/v1", "model_name": "gemma-4"}
        with patch("core.llm.safe_chat_completion", side_effect=lambda *a, **kw: next(it)), \
             patch("core.llm.get_llm_client", return_value=object()):
            res = onboarding._call_onboarding_llm_json(
                cfg,
                "sys",
                "usr",
                required_keys=["items"],
                max_attempts=3,
            )
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["answer"], "4 года")

    def test_onboarding_extracts_partial_items_from_truncated_json(self):
        truncated = (
            '{"items": ['
            '{"keywords": ["java"], "answer": "6 лет", "needs_review": false}, '
            '{"keywords": ["kafka"], "answer": "4 года", "needs_review": false}, '
            '{"keywords": ["redis"], "answer": "обрыв на полуслове'
        )
        it = iter([
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=truncated, reasoning_content=""))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=truncated, reasoning_content=""))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=truncated, reasoning_content=""))]),
        ])
        cfg = {"lm_studio_url": "http://127.0.0.1:1235/v1", "model_name": "gemma-4"}
        with patch("core.llm.safe_chat_completion", side_effect=lambda *a, **kw: next(it)), \
             patch("core.llm.get_llm_client", return_value=object()):
            res = onboarding._call_onboarding_llm_json(
                cfg,
                "sys",
                "usr",
                required_keys=["items"],
                max_attempts=3,
                allow_partial_items=True,
            )
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(res["items"][1]["keywords"], ["kafka"])

    def test_vacancy_market_classifier_error_and_linkedin_rf_domestic(self):
        from core import llm

        with patch("core.llm.tempfile.gettempdir", return_value=str(self.project_dir)), \
             patch("core.llm.LAST_VISION_TS_FILE", str(self.project_dir / "last_vision.time")):
            bad_client = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=lambda **kw: SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content="invalid", reasoning_content=""))]
                        )
                    )
                )
            )
            err_res = llm.analyze_vacancy(
                bad_client,
                "gemma-4",
                "Senior Java Engineer",
                "Acme",
                "Looking for Senior Java developer with Kafka and Spring Boot.",
                "",
            )
            self.assertTrue(err_res["is_error"])
            self.assertIsNone(err_res["fit_score"])

            def li_rf_create(**kwargs):
                user_prompt = kwargs["messages"][1]["content"]
                if '"market_scope": "<rf_domestic | international_or_relocation>"' in user_prompt:
                    return _make_fake_llm_response({
                        "market_scope": "rf_domestic",
                        "language": "ru",
                        "reason": "Российская компания с наймом в РФ",
                    })
                return _make_fake_llm_response({
                    "is_target_stack": True,
                    "is_primary_stack": True,
                    "language": "ru",
                    "fit_score": 9,
                    "verdict": "Отличный матч по Java/Kotlin",
                    "cover_letter": "Привет! Интересна позиция.",
                })

            li_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=li_rf_create)))
            li_res = llm.analyze_linkedin_vacancy(
                li_client,
                "gemma-4",
                "Senior Java Developer",
                "Яндекс",
                "Разработка высоконагруженных сервисов на Java и Spring Boot в Москве.",
                "",
            )
            self.assertFalse(li_res.get("is_error", False))
            self.assertEqual(li_res["fit_score"], 9)
            self.assertEqual(li_res["market_scope"], "rf_domestic")
            self.assertEqual(li_res["work_format"], "rf_domestic")
            self.assertFalse(li_res["has_visa_or_citizenship_barrier"])

    def test_onboarding_skips_hr_chunks_when_all_topics_covered_and_sync_avoids_composite_dups(self):
        onboarding.ensure_local_workspace_initialized(self.project_dir)
        cfg = {
            "lm_studio_url": "http://127.0.0.1:11434/v1",
            "model_name": "qwen4-35b-a3b",
            "vision_model": "qwen4-35b-a3b",
        }
        (self.project_dir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        initial_qa = {
            "answers": [
                {
                    "keywords": ["город проживания", "локация", "current location"],
                    "answer": "Для РФ: Россия; для зарубежных компаний: Вьетнам.",
                    "auto_learned": False,
                    "needs_review": False,
                    "source_questions": [],
                },
                {
                    "keywords": ["зарплатные ожидания", "salary expectations"],
                    "answer": "От 150 000 руб на руки (или от 2 200 USD net).",
                    "auto_learned": False,
                    "needs_review": False,
                    "source_questions": [],
                },
            ]
        }
        (self.project_dir / "qa_answers.json").write_text(json.dumps(initial_qa, ensure_ascii=False), encoding="utf-8")

        # 1) _select_missing_hr_checklist_items_with_llm возвращает [] -> ни один HR-чанк не генерируется
        with patch(
            "core.llm.safe_chat_completion",
            return_value=_make_fake_llm_response({"missing_indices": []}),
        ):
            missing = onboarding._select_missing_hr_checklist_items_with_llm(cfg, initial_qa["answers"], "en")
        self.assertEqual(missing, [])

        # 2) Синхронизация суб-полей city_en / salary_expectation_usd не плодит дубли и не затирает комбинированные ответы
        qa_copy = json.loads(json.dumps(initial_qa))
        changed_city = onboarding._sync_candidate_field_to_qa(qa_copy, "city_en", "Moscow")
        changed_sal = onboarding._sync_candidate_field_to_qa(qa_copy, "salary_expectation_usd", "from 2200 USD")
        self.assertFalse(changed_city)
        self.assertFalse(changed_sal)
        self.assertEqual(len(qa_copy["answers"]), 2)
        self.assertIn("Вьетнам", qa_copy["answers"][0]["answer"])

    def test_api_qa_deduplicate_endpoint_end_to_end(self):
        onboarding.ensure_local_workspace_initialized(self.project_dir)
        cfg = {
            "lm_studio_url": "http://127.0.0.1:1235/v1",
            "model_name": "qwen4-35b-a3b",
            "vision_model": "qwen4-35b-a3b",
        }
        (self.project_dir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        qa_init = {
            "answers": [
                {
                    "keywords": ["фио", "full name"],
                    "answer": "Александр Линдеманн / Aleksandr Lindemann",
                    "auto_learned": False,
                    "needs_review": False,
                    "source_questions": ["Ваше ФИО?"],
                },
                {
                    "keywords": ["обращение", "preferred name"],
                    "answer": "Александр Линдеманн",
                    "auto_learned": True,
                    "needs_review": False,
                    "source_questions": ["Как к вам обращаться?"],
                },
            ]
        }
        (self.project_dir / "qa_answers.json").write_text(json.dumps(qa_init, ensure_ascii=False), encoding="utf-8")

        dedup_llm_resp = _make_fake_llm_response({
            "groups": [
                {
                    "keep_index": 0,
                    "remove_indices": [1],
                    "merged_answer": "Александр Линдеманн / Aleksandr Lindemann",
                    "merged_keywords": ["фио", "full name", "обращение", "preferred name"],
                    "reason": "Дубли ФИО и обращения",
                }
            ]
        })

        with patch.object(app_server, "PROJECT_DIR", self.project_dir), \
             patch("core.llm.safe_chat_completion", return_value=dedup_llm_resp):
            app_server._sync_profile_paths()
            client = TestClient(app_server.app)
            resp = client.post("/api/qa/deduplicate")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["before_count"], 2)
        self.assertEqual(body["after_count"], 1)
        self.assertEqual(body["removed_count"], 1)
        self.assertEqual(len(body["answers"]), 1)
        self.assertIn("Как к вам обращаться?", body["answers"][0]["source_questions"])


if __name__ == "__main__":
    unittest.main()
