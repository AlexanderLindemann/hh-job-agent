#!/usr/bin/env python3
"""
Onboarding & First-Run Setup Engine for HH Job Agent Studio.
Handles workspace initialization, local LLM discovery/auto-installation,
PDF/DOCX resume storage & extraction, and LLM batch generation of
candidate profile, non-duplicate Q&A knowledge base, and search queries.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Tuple
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import check_llm_status
import db
import llm


HR_CHECKLIST_ITEMS: List[Dict[str, str]] = [
    {
        "topic": "Ожидаемая зарплата (RUB / на руки)",
        "keywords": ["зарплата", "доход", "оплата", "salary", "compensation", "ожидания по зарплате"],
        "hint": "Например: от 350 000 руб на руки",
    },
    {
        "topic": "Ожидаемая зарплата (USD / EUR / Gross)",
        "keywords": ["salary usd", "salary eur", "expected salary", "rate", "compensation usd"],
        "hint": "Например: from 4500 USD / month net or B2B",
    },
    {
        "topic": "Город, часовой пояс и формат работы (удалёнка / офис / гибрид)",
        "keywords": ["город", "локация", "удаленно", "офис", "гибрид", "часовой пояс", "location", "remote", "timezone"],
        "hint": "Если формат не указан в резюме, уточните готовность к офису/гибриду/удалёнке",
    },
    {
        "topic": "Готовность к релокации",
        "keywords": ["релокация", "переезд", "relocation", "willing to relocate"],
        "hint": "Например: рассматриваю только удалёнку / готов к релокации в ...",
    },
    {
        "topic": "Срок выхода на работу (Notice Period)",
        "keywords": ["срок выхода", "когда готовы выйти", "notice period", "availability", "start date"],
        "hint": "Например: готов выйти сразу / 2 недели на отработку",
    },
    {
        "topic": "Гражданство и разрешение на работу / виза",
        "keywords": ["гражданство", "виза", "разрешение на работу", "work authorization", "visa sponsorship", "citizenship"],
        "hint": "Например: РФ / требуется или не требуется визовое спонсорство",
    },
    {
        "topic": "Уровень английского языка",
        "keywords": ["английский", "english", "уровень английского", "english level"],
        "hint": "Например: B2 Upper-Intermediate (свободно читаю документацию, прохожу интервью)",
    },
    {
        "topic": "Отношение к тестовым заданиям",
        "keywords": ["тестовое задание", "тестовое", "live coding", "test task", "coding challenge"],
        "hint": "Например: готов к небольшому практическому заданию или лайвкодингу",
    },
    {
        "topic": "Отношение к звонкам с ИИ-рекрутером / автоинтервью",
        "keywords": ["ии-рекрутер", "бот", "автоинтервью", "ai interviewer", "голосовой бот"],
        "hint": "Например: предпочитаю живое общение с HR/техническим специалистом",
    },
    {
        "topic": "Контакты для быстрой связи (Telegram, телефон, email)",
        "keywords": ["контакты", "телефон", "telegram", "почта", "email", "phone", "связь"],
        "hint": "Укажите удобный способ связи",
    },
]


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _is_placeholder(val: Any) -> bool:
    if not isinstance(val, str):
        return not bool(val)
    s = val.strip()
    if not s:
        return True
    return s.startswith("<") and s.endswith(">") or "CHANGE_ME" in s


def ensure_local_workspace_initialized(project_dir: Path, template_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Инициализирует SQLite-БД, каталог cv/, config.json и qa_answers.json из шаблонов при первом старте."""
    db.init_db()
    cv_dir = project_dir / "cv"
    cv_dir.mkdir(parents=True, exist_ok=True)
    tpl_root = template_dir or Path(db.PROJECT_DIR)

    config_path = project_dir / "config.json"
    example_cfg_path = tpl_root / "config.example.json"
    if not config_path.exists():
        if example_cfg_path.exists():
            shutil.copyfile(example_cfg_path, config_path)
        else:
            _save_json(config_path, {
                "target_query": "",
                "search_queries": [],
                "min_fit_score": 7,
                "lm_studio_url": "http://127.0.0.1:1235/v1",
                "model_name": "",
                "vision_model": "",
                "cv_files": {},
                "candidate": {},
            })

    qa_path = project_dir / "qa_answers.json"
    example_qa_path = tpl_root / "qa_answers.example.json"
    if not qa_path.exists():
        if example_qa_path.exists():
            shutil.copyfile(example_qa_path, qa_path)
        else:
            _save_json(qa_path, {"answers": []})

    return {
        "db_ready": (project_dir / "job_agent.db").exists(),
        "config_ready": config_path.exists(),
        "qa_ready": qa_path.exists(),
        "cv_dir": str(cv_dir),
    }


def _profile_dir_for(project_root: Path, profile_id: str) -> Path:
    if profile_id == "profile_2":
        return project_root / "profiles" / "profile_2"
    return project_root


def _initialize_sandbox_files(sandbox_dir: Path, project_root: Path) -> None:
    """Создаёт чистый профиль-песочницу для тестирования холодного старта (без потери Профиля 1)."""
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    (sandbox_dir / "cv").mkdir(parents=True, exist_ok=True)

    example_cfg_path = project_root / "config.example.json"
    cfg = _load_json(example_cfg_path, {}) if example_cfg_path.exists() else {}
    if not isinstance(cfg, dict):
        cfg = {}
    # Для чистого холодного старта сбрасываем привязку модели и поисковые запросы
    cfg["model_name"] = ""
    cfg["vision_model"] = ""
    cfg["target_query"] = ""
    cfg["search_queries"] = []
    cfg["cv_files"] = {}
    if isinstance(cfg.get("linkedin"), dict):
        cfg["linkedin"]["search_queries"] = []
    _save_json(sandbox_dir / "config.json", cfg)
    _save_json(sandbox_dir / "qa_answers.json", {"answers": []})


def _describe_profile(profile_id: str, name: str, description: str, data_dir: Path, active_id: str) -> Dict[str, Any]:
    cfg = _load_json(data_dir / "config.json", {})
    qa_data = _load_json(data_dir / "qa_answers.json", {"answers": []})
    answers = qa_data.get("answers", []) if isinstance(qa_data, dict) else []
    cv_files = cfg.get("cv_files") if isinstance(cfg.get("cv_files"), dict) else {}
    ru_file = str(cv_files.get("ru") or "").strip()
    en_file = str(cv_files.get("en") or "").strip()
    has_ru = (bool(ru_file) and os.path.exists(ru_file)) or not _is_placeholder(cfg.get("resume_structured_ru")) or not _is_placeholder(cfg.get("resume"))
    has_en = (bool(en_file) and os.path.exists(en_file)) or not _is_placeholder(cfg.get("resume_structured_en"))
    return {
        "id": profile_id,
        "name": name,
        "description": description,
        "is_active": profile_id == active_id,
        "has_ru_resume": has_ru,
        "has_en_resume": has_en,
        "has_llm": bool(cfg.get("model_name")) and not _is_placeholder(cfg.get("model_name")),
        "qa_count": len(answers),
    }


def get_profiles_state(project_root: Path) -> Dict[str, Any]:
    """Возвращает список доступных профилей (Профиль 1 — основной, Профиль 2 — холодный старт)."""
    active_id = db.get_active_profile_id()
    p1_dir = _profile_dir_for(project_root, "profile_1")
    p2_dir = _profile_dir_for(project_root, "profile_2")
    return {
        "active_profile": active_id,
        "profiles": [
            _describe_profile("profile_1", "Профиль 1", "Основной рабочий профиль (сохранён)", p1_dir, active_id),
            _describe_profile("profile_2", "Профиль 2", "Тестовый профиль (холодный старт)", p2_dir, active_id),
        ],
    }


def switch_active_profile(project_root: Path, profile_id: str) -> Dict[str, Any]:
    """Безопасно переключает активный профиль без изменения файлов другого профиля."""
    if profile_id not in ("profile_1", "profile_2"):
        raise ValueError(f"Неизвестный профиль: {profile_id}")

    target_dir = _profile_dir_for(project_root, profile_id)
    if profile_id == "profile_2" and not (target_dir / "config.json").exists():
        _initialize_sandbox_files(target_dir, project_root)

    (project_root / ".active_profile").write_text(profile_id, encoding="utf-8")
    db.set_active_data_dir(target_dir)
    ensure_local_workspace_initialized(target_dir, template_dir=project_root)

    try:
        check_llm_status.CONFIG_PATH = str(target_dir / "config.json")
    except Exception:
        pass
    try:
        llm.invalidate_runtime_caches()
    except Exception:
        pass

    return {
        "status": "ok",
        "active_profile": profile_id,
        "profiles_state": get_profiles_state(project_root),
        "onboarding": get_onboarding_status(target_dir),
    }


def reset_sandbox_profile(project_root: Path) -> Dict[str, Any]:
    """Полностью очищает только Профиль 2 (profiles/profile_2) для повторного теста холодного старта."""
    sandbox_dir = _profile_dir_for(project_root, "profile_2")
    if sandbox_dir.resolve() == project_root.resolve():
        raise RuntimeError("Отказ: попытка сбросить основной профиль")

    db.close_thread_connection()
    if sandbox_dir.exists():
        shutil.rmtree(sandbox_dir)
    _initialize_sandbox_files(sandbox_dir, project_root)

    if db.get_active_profile_id() == "profile_2":
        db.set_active_data_dir(sandbox_dir)
        try:
            check_llm_status.CONFIG_PATH = str(sandbox_dir / "config.json")
        except Exception:
            pass
        try:
            llm.invalidate_runtime_caches()
        except Exception:
            pass

    return {
        "status": "ok",
        "active_profile": db.get_active_profile_id(),
        "profiles_state": get_profiles_state(project_root),
        "onboarding": get_onboarding_status(Path(db.DATA_DIR)),
    }


def get_resume_summary(data_dir: Path) -> Dict[str, Any]:
    """Возвращает лаконичную сводку извлечённых из резюме данных для модального окна проверки."""
    cfg = _load_json(data_dir / "config.json", {})
    qa_data = _load_json(data_dir / "qa_answers.json", {"answers": []})
    answers = qa_data.get("answers", []) if isinstance(qa_data, dict) else []

    cv_files = cfg.get("cv_files") if isinstance(cfg.get("cv_files"), dict) else {}
    ru_file = str(cv_files.get("ru") or "").strip()
    en_file = str(cv_files.get("en") or "").strip()
    ru_file_exists = bool(ru_file) and os.path.exists(ru_file)
    en_file_exists = bool(en_file) and os.path.exists(en_file)

    ru_structured = "" if _is_placeholder(cfg.get("resume_structured_ru")) else str(cfg.get("resume_structured_ru") or "").strip()
    en_structured = "" if _is_placeholder(cfg.get("resume_structured_en")) else str(cfg.get("resume_structured_en") or "").strip()
    resume_short = "" if _is_placeholder(cfg.get("resume")) else str(cfg.get("resume") or "").strip()

    has_ru = ru_file_exists or bool(ru_structured) or bool(resume_short)
    has_en = en_file_exists or bool(en_structured)

    raw_cand = cfg.get("candidate") if isinstance(cfg.get("candidate"), dict) else {}
    clean_candidate: Dict[str, Any] = {}
    for k, v in raw_cand.items():
        if v is None or v == "" or v == 0:
            continue
        if isinstance(v, str) and _is_placeholder(v):
            continue
        clean_candidate[k] = v

    titles = cfg.get("resume_titles") if isinstance(cfg.get("resume_titles"), dict) else {}
    cover_letters = cfg.get("cover_letters") if isinstance(cfg.get("cover_letters"), dict) else {}
    clean_covers = {
        lang_k: ("" if _is_placeholder(val) else str(val).strip())
        for lang_k, val in cover_letters.items()
        if isinstance(val, str) and not _is_placeholder(val)
    }

    linkedin_cfg = cfg.get("linkedin") if isinstance(cfg.get("linkedin"), dict) else {}

    return {
        "has_ru": has_ru,
        "has_en": has_en,
        "ru_file": Path(ru_file).name if ru_file_exists else "",
        "en_file": Path(en_file).name if en_file_exists else "",
        "resume_titles": {
            "ru": "" if _is_placeholder(titles.get("ru")) else str(titles.get("ru") or "").strip(),
            "en": "" if _is_placeholder(titles.get("en")) else str(titles.get("en") or "").strip(),
        },
        "target_query": "" if _is_placeholder(cfg.get("target_query")) else str(cfg.get("target_query") or "").strip(),
        "search_queries": [str(q).strip() for q in (cfg.get("search_queries") or []) if str(q).strip()],
        "linkedin_queries": [str(q).strip() for q in (linkedin_cfg.get("search_queries") or []) if str(q).strip()],
        "city": "" if _is_placeholder(cfg.get("city")) else str(cfg.get("city") or "").strip(),
        "only_remote": bool(cfg.get("only_remote", False)),
        "min_salary": cfg.get("min_salary"),
        "min_fit_score": cfg.get("min_fit_score", 7),
        "cover_letter_tone": "" if _is_placeholder(cfg.get("cover_letter_tone")) else str(cfg.get("cover_letter_tone") or "").strip(),
        "candidate": clean_candidate,
        "resume_structured_ru": ru_structured,
        "resume_structured_en": en_structured,
        "resume_short": resume_short,
        "cover_letters": clean_covers,
        "qa_total": len(answers),
        "qa_needs_review": sum(1 for a in answers if isinstance(a, dict) and a.get("needs_review")),
    }


def get_system_ram_gb() -> float:
    """Возвращает объём оперативной памяти системы в ГБ (macOS / Linux / Windows)."""
    try:
        if sys.platform == "darwin":
            res = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
            if res.returncode == 0 and res.stdout.strip().isdigit():
                return round(int(res.stdout.strip()) / (1024 ** 3), 1)
        elif sys.platform.startswith("linux"):
            meminfo = Path("/proc/meminfo")
            if meminfo.exists():
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemTotal:"):
                        kb = int(line.split()[1])
                        return round(kb / (1024 ** 2), 1)
        elif sys.platform == "win32":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / (1024 ** 3), 1)
    except Exception:
        pass
    return 16.0


def _recommend_ollama_multimodal_model(ram_gb: float) -> str:
    if ram_gb >= 20.0:
        return "gemma3:12b"
    if ram_gb >= 10.0:
        return "qwen2.5vl:7b"
    return "qwen2.5vl:3b"


def _find_ollama_binary() -> Optional[str]:
    found = shutil.which("ollama")
    if found:
        return found
    candidates = [
        "/opt/homebrew/bin/ollama",
        "/usr/local/bin/ollama",
        "/Applications/Ollama.app/Contents/Resources/ollama",
    ]
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(str(Path(local_app) / "Programs" / "Ollama" / "ollama.exe"))
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _http_get_json(url: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    try:
        req = Request(url, headers={"User-Agent": "JobAgent/1.0"})
        with urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def scan_local_llm_providers(project_dir: Path) -> Dict[str, Any]:
    """
    Сканирует установленные программы и локальные порты нейросетей (Bionic / LM Studio, Ollama, llama.cpp),
    определяет доступную RAM и приоритизирует мультимодальные модели (Vision + Text).
    """
    ensure_local_workspace_initialized(project_dir)
    cfg = _load_json(project_dir / "config.json", {})
    ram_gb = get_system_ram_gb()
    recommended_ollama = _recommend_ollama_multimodal_model(ram_gb)

    providers: List[Dict[str, Any]] = []
    discovered_models: List[Dict[str, Any]] = []
    seen_model_keys = set()

    def _add_model(provider_id: str, provider_name: str, base_url: str, model_id: str, loaded: bool = False):
        if not model_id:
            return
        dedupe_key = (provider_id, base_url, model_id)
        if dedupe_key in seen_model_keys:
            return
        seen_model_keys.add(dedupe_key)
        is_vl = llm.is_vision_model(model_id)
        discovered_models.append({
            "provider_id": provider_id,
            "provider_name": provider_name,
            "base_url": base_url,
            "model_id": model_id,
            "short_name": check_llm_status.get_model_short_name(model_id),
            "is_multimodal": is_vl,
            "loaded": loaded,
        })

    # 1. Bionic / LM Studio (ports 1235, 1234, configured url + lms CLI)
    lm_urls = []
    cfg_url = str(cfg.get("lm_studio_url") or "").strip().rstrip("/")
    if cfg_url and "11434" not in cfg_url:
        lm_urls.append(cfg_url)
    for default_u in ("http://127.0.0.1:1235/v1", "http://127.0.0.1:1234/v1"):
        if default_u not in lm_urls:
            lm_urls.append(default_u)

    lms_installed = os.path.exists(check_llm_status.LMS_BIN) or bool(shutil.which("lms"))
    lm_online_url = None
    lm_loaded_ids: List[str] = []
    for u in lm_urls:
        data = _http_get_json(f"{u}/models", timeout=1.2)
        if data and isinstance(data.get("data"), list):
            lm_online_url = u
            for item in data["data"]:
                mid = item.get("id")
                if mid:
                    lm_loaded_ids.append(mid)
            break

    lms_catalog = []
    if lms_installed:
        try:
            lms_catalog = check_llm_status.list_available_models()
        except Exception:
            lms_catalog = []

    if lm_online_url or lms_installed:
        target_lm_url = lm_online_url or lm_urls[0]
        providers.append({
            "id": "lmstudio",
            "name": "Bionic / LM Studio",
            "installed": True,
            "online": bool(lm_online_url),
            "base_url": target_lm_url,
        })
        for entry in lms_catalog:
            _add_model(
                "lmstudio",
                "Bionic / LM Studio",
                target_lm_url,
                entry.get("key", ""),
                loaded=bool(entry.get("loaded")),
            )
        for mid in lm_loaded_ids:
            _add_model("lmstudio", "Bionic / LM Studio", target_lm_url, mid, loaded=True)

    # 2. Ollama (port 11434 + CLI)
    ollama_bin = _find_ollama_binary()
    ollama_base = "http://127.0.0.1:11434/v1"
    ollama_tags = _http_get_json("http://127.0.0.1:11434/api/tags", timeout=1.2)
    ollama_online = ollama_tags is not None
    if ollama_bin or ollama_online:
        providers.append({
            "id": "ollama",
            "name": "Ollama",
            "installed": bool(ollama_bin or ollama_online),
            "online": ollama_online,
            "base_url": ollama_base,
        })
        if ollama_tags and isinstance(ollama_tags.get("models"), list):
            for m in ollama_tags["models"]:
                m_name = m.get("name") or m.get("model")
                if m_name:
                    _add_model("ollama", "Ollama", ollama_base, m_name, loaded=True)

    # 3. Other OpenAI-compatible local servers (llama.cpp / vLLM / LocalAI)
    for port, label in ((8080, "llama.cpp Server"), (8001, "Local OpenAI Server"), (5000, "Local LLM Server")):
        u = f"http://127.0.0.1:{port}/v1"
        data = _http_get_json(f"{u}/models", timeout=0.9)
        if data and isinstance(data.get("data"), list):
            providers.append({
                "id": f"openai_{port}",
                "name": label,
                "installed": True,
                "online": True,
                "base_url": u,
            })
            for item in data["data"]:
                if item.get("id"):
                    _add_model(f"openai_{port}", label, u, item["id"], loaded=True)

    # Сортируем: сначала мультимодальные (Vision + Text), затем уже загруженные в память
    discovered_models.sort(key=lambda m: (not m["is_multimodal"], not m["loaded"], m["model_id"]))

    return {
        "os": sys.platform,
        "system_ram_gb": ram_gb,
        "providers": providers,
        "models": discovered_models,
        "recommended_model": discovered_models[0] if discovered_models else None,
        "recommended_ollama_model": recommended_ollama,
        "ollama_installed": bool(ollama_bin or ollama_online),
    }


def get_onboarding_status(project_dir: Path) -> Dict[str, Any]:
    """Возвращает текущую готовность всех 3 шагов настройки для локального компьютера."""
    ws = ensure_local_workspace_initialized(project_dir)
    cfg = _load_json(project_dir / "config.json", {})
    qa_data = _load_json(project_dir / "qa_answers.json", {"answers": []})
    answers = qa_data.get("answers", []) if isinstance(qa_data, dict) else []

    lm_url = str(cfg.get("lm_studio_url") or "").strip()
    model_name = str(cfg.get("model_name") or "").strip()
    llm_ready = False
    llm_detail: Dict[str, Any] = {}
    if lm_url and model_name and not _is_placeholder(model_name):
        try:
            llm_detail = check_llm_status.get_llm_detailed_status(auto_fix=False, run_inference=False)
            llm_ready = bool(
                llm_detail.get("server_online")
                and (llm_detail.get("models", {}).get("text", {}).get("loaded") or llm_detail.get("bionic_online"))
            )
        except Exception:
            llm_ready = False

    cv_files = cfg.get("cv_files") if isinstance(cfg.get("cv_files"), dict) else {}
    ru_file = str(cv_files.get("ru") or "").strip()
    en_file = str(cv_files.get("en") or "").strip()
    has_ru_resume = (
        (bool(ru_file) and os.path.exists(ru_file))
        or not _is_placeholder(cfg.get("resume_structured_ru"))
        or not _is_placeholder(cfg.get("resume"))
    )
    has_en_resume = (
        (bool(en_file) and os.path.exists(en_file))
        or not _is_placeholder(cfg.get("resume_structured_en"))
    )

    needs_review_count = sum(1 for a in answers if isinstance(a, dict) and a.get("needs_review"))
    search_queries = cfg.get("search_queries") if isinstance(cfg.get("search_queries"), list) else []

    needs_onboarding = (not llm_ready) or (not has_ru_resume and not has_en_resume)

    return {
        "needs_onboarding": needs_onboarding,
        "workspace": ws,
        "step1_bridge_ready": True,
        "step2_llm_ready": llm_ready,
        "step2_config": {
            "lm_studio_url": lm_url,
            "model_name": model_name,
            "vision_model": cfg.get("vision_model") or "",
            "is_multimodal": llm.is_vision_model(model_name),
        },
        "step3_resumes": {
            "has_ru": has_ru_resume,
            "has_en": has_en_resume,
            "ru_file": ru_file if ru_file and os.path.exists(ru_file) else "",
            "en_file": en_file if en_file and os.path.exists(en_file) else "",
            "qa_count": len(answers),
            "needs_review_count": needs_review_count,
            "search_queries": search_queries,
            "target_query": cfg.get("target_query") or "",
            "city": cfg.get("city") or "",
            "only_remote": bool(cfg.get("only_remote", False)),
            "min_salary": cfg.get("min_salary"),
        },
    }


def _test_openai_inference(base_url: str, model_name: str) -> Tuple[bool, str]:
    try:
        client = llm.get_llm_client(base_url=base_url)
        resp = client.chat.completions.create(
            model=model_name,
            messages=[{"role": "user", "content": "Ответь одним словом: OK"}],
            max_tokens=16,
            temperature=0.0,
        )
        content = (resp.choices[0].message.content or "").strip()
        return True, content or "OK"
    except Exception as e:
        return False, str(e)


def _save_llm_to_config(project_dir: Path, base_url: str, model_name: str) -> None:
    cfg_path = project_dir / "config.json"
    cfg = _load_json(cfg_path, {})
    cfg["lm_studio_url"] = base_url.rstrip("/")
    cfg["model_name"] = model_name
    if llm.is_vision_model(model_name) or not cfg.get("vision_model") or _is_placeholder(cfg.get("vision_model")):
        cfg["vision_model"] = model_name
    _save_json(cfg_path, cfg)


def _ensure_ollama_running(ollama_bin: str) -> bool:
    if _http_get_json("http://127.0.0.1:11434/api/tags", timeout=1.0) is not None:
        return True
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        subprocess.Popen(
            [ollama_bin, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        for _ in range(20):
            time.sleep(0.5)
            if _http_get_json("http://127.0.0.1:11434/api/tags", timeout=1.0) is not None:
                return True
    except Exception:
        pass
    return False


def setup_llm_provider_stream(
    project_dir: Path,
    mode: str,
    base_url: str = "",
    model_name: str = "",
) -> Generator[Dict[str, Any], None, None]:
    """Подключает выбранную LLM или автоматически устанавливает Ollama + мультимодальную модель."""
    ensure_local_workspace_initialized(project_dir)

    if mode == "connect":
        target_url = (base_url or "http://127.0.0.1:1235/v1").strip().rstrip("/")
        target_model = model_name.strip()
        if not target_model:
            yield {"type": "error", "message": "Не выбрана модель нейросети."}
            return

        yield {"type": "stage", "stage": "server", "label": f"Проверка сервера {target_url}..."}
        if "11434" in target_url:
            ollama_bin = _find_ollama_binary()
            if ollama_bin and not _ensure_ollama_running(ollama_bin):
                yield {"type": "error", "message": "Не удалось запустить локальный сервер Ollama."}
                return
        elif not _http_get_json(f"{target_url}/models", timeout=1.5):
            port = urlparse(target_url).port or 1235
            check_llm_status.try_autostart_server(port=port)

        if "11434" not in target_url and os.path.exists(check_llm_status.LMS_BIN):
            yield {"type": "stage", "stage": "loading", "label": f"Загрузка модели {target_model}..."}
            _save_llm_to_config(project_dir, target_url, target_model)
            ok_load, load_err = check_llm_status.try_autoload_model_with_reason(target_model, unload_others=True)
            if not ok_load:
                yield {"type": "error", "message": f"Не удалось загрузить модель: {load_err}"}
                return
        else:
            _save_llm_to_config(project_dir, target_url, target_model)

        yield {"type": "stage", "stage": "prompt", "label": "Тестовый запрос к нейросети..."}
        ok_inf, inf_msg = _test_openai_inference(target_url, target_model)
        if not ok_inf:
            yield {"type": "error", "message": f"Модель не отвечает на запрос: {inf_msg}"}
            return

        yield {
            "type": "result",
            "data": {
                "ready": True,
                "base_url": target_url,
                "model_name": target_model,
                "is_multimodal": llm.is_vision_model(target_model),
            },
        }
        return

    if mode == "install_ollama":
        ram_gb = get_system_ram_gb()
        target_model = model_name.strip() or _recommend_ollama_multimodal_model(ram_gb)
        ollama_bin = _find_ollama_binary()

        if not ollama_bin:
            yield {"type": "stage", "stage": "install", "label": "Установка Ollama на компьютер..."}
            try:
                if sys.platform == "darwin":
                    if shutil.which("brew"):
                        proc = subprocess.run(["brew", "install", "ollama"], capture_output=True, text=True, timeout=300)
                    else:
                        proc = subprocess.run(
                            ["bash", "-c", "curl -fsSL https://ollama.com/install.sh | sh"],
                            capture_output=True,
                            text=True,
                            timeout=300,
                        )
                elif sys.platform.startswith("linux"):
                    proc = subprocess.run(
                        ["bash", "-c", "curl -fsSL https://ollama.com/install.sh | sh"],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                elif sys.platform == "win32":
                    proc = subprocess.run(
                        ["winget", "install", "-e", "--id", "Ollama.Ollama", "--accept-package-agreements", "--accept-source-agreements"],
                        capture_output=True,
                        text=True,
                        timeout=300,
                    )
                else:
                    yield {"type": "error", "message": f"Автоустановка не поддерживается на платформе {sys.platform}."}
                    return

                if proc.returncode != 0:
                    err_txt = (proc.stderr or proc.stdout or "Ошибка установки Ollama").strip()[:400]
                    yield {"type": "error", "message": f"Не удалось установить Ollama: {err_txt}"}
                    return
            except Exception as e:
                yield {"type": "error", "message": f"Ошибка установки Ollama: {e}"}
                return

            ollama_bin = _find_ollama_binary()
            if not ollama_bin:
                yield {"type": "error", "message": "Ollama установлена, но бинарник не найден в PATH. Перезапустите агент."}
                return

        yield {"type": "stage", "stage": "server", "label": "Запуск локального сервера Ollama..."}
        if not _ensure_ollama_running(ollama_bin):
            yield {"type": "error", "message": "Не удалось запустить сервер Ollama на порту 11434."}
            return

        yield {"type": "stage", "stage": "pull", "label": f"Скачивание мультимодальной модели {target_model}..."}
        try:
            proc = subprocess.Popen(
                [ollama_bin, "pull", target_model],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            last_emit = 0.0
            if proc.stdout:
                for raw_line in proc.stdout:
                    clean_line = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw_line).strip()
                    now = time.time()
                    if clean_line and (now - last_emit >= 0.4 or "success" in clean_line.lower()):
                        yield {"type": "stage", "stage": "pull", "label": clean_line[:110]}
                        last_emit = now
            rc = proc.wait(timeout=1800)
            if rc != 0:
                yield {"type": "error", "message": f"Ошибка загрузки модели {target_model} (код {rc})."}
                return
        except Exception as e:
            yield {"type": "error", "message": f"Сбой скачивания модели {target_model}: {e}"}
            return

        ollama_url = "http://127.0.0.1:11434/v1"
        _save_llm_to_config(project_dir, ollama_url, target_model)

        yield {"type": "stage", "stage": "prompt", "label": "Проверка ответа нейросети..."}
        ok_inf, inf_msg = _test_openai_inference(ollama_url, target_model)
        if not ok_inf:
            yield {"type": "error", "message": f"Модель скачалась, но тест не прошёл: {inf_msg}"}
            return

        yield {
            "type": "result",
            "data": {
                "ready": True,
                "base_url": ollama_url,
                "model_name": target_model,
                "is_multimodal": llm.is_vision_model(target_model),
            },
        }
        return

    yield {"type": "error", "message": f"Неизвестный режим настройки LLM: {mode}"}


def extract_resume_text(filename: str = "", file_bytes: Optional[bytes] = None, raw_text: str = "") -> str:
    """Извлекает текст резюме из PDF, DOCX, TXT или вставленного вручную текста."""
    if not file_bytes:
        return (raw_text or "").strip()

    ext = Path(filename or "").suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(file_bytes))
            pages = [(p.extract_text() or "").strip() for p in reader.pages]
            text = "\n\n".join(p for p in pages if p).strip()
            if text:
                return text
        except Exception:
            pass
        if shutil.which("pdftotext"):
            try:
                res = subprocess.run(
                    ["pdftotext", "-", "-"],
                    input=file_bytes,
                    capture_output=True,
                    timeout=15,
                )
                if res.returncode == 0:
                    text = res.stdout.decode("utf-8", errors="replace").strip()
                    if text:
                        return text
            except Exception:
                pass
        raise ValueError("Не удалось извлечь текст из PDF. Проверьте, что PDF содержит текстовый слой, или вставьте текст вручную.")

    if ext == ".doc":
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".doc", delete=False) as tf:
            tf.write(file_bytes)
            tmp_doc = Path(tf.name)
        try:
            if sys.platform == "darwin" and shutil.which("textutil"):
                res = subprocess.run(
                    ["textutil", "-convert", "txt", "-stdout", str(tmp_doc)],
                    capture_output=True,
                    timeout=15,
                )
                if res.returncode == 0:
                    text = res.stdout.decode("utf-8", errors="replace").strip()
                    if text:
                        return text
            if shutil.which("antiword"):
                res = subprocess.run(["antiword", str(tmp_doc)], capture_output=True, timeout=15)
                if res.returncode == 0:
                    text = res.stdout.decode("utf-8", errors="replace").strip()
                    if text:
                        return text
            if shutil.which("soffice"):
                with tempfile.TemporaryDirectory() as out_dir:
                    subprocess.run(
                        ["soffice", "--headless", "--convert-to", "txt", "--outdir", out_dir, str(tmp_doc)],
                        capture_output=True,
                        timeout=25,
                    )
                    txt_file = Path(out_dir) / (tmp_doc.stem + ".txt")
                    if txt_file.exists():
                        text = txt_file.read_text(encoding="utf-8", errors="replace").strip()
                        if text:
                            return text
        finally:
            try:
                tmp_doc.unlink()
            except Exception:
                pass
        raise ValueError("Не удалось прочитать старый бинарный .doc — пересохраните файл в .docx или .pdf.")

    if ext == ".docx":
        try:
            import docx
            doc = docx.Document(io.BytesIO(file_bytes))
            parts: List[str] = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            text = "\n".join(parts).strip()
            if text:
                return text
        except Exception:
            pass
        # Stdlib fallback для .docx
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                xml_bytes = zf.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
            paragraphs = []
            for p in root.iter():
                if p.tag.endswith("}p"):
                    texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                    if texts:
                        paragraphs.append("".join(texts).strip())
            text = "\n".join(p for p in paragraphs if p).strip()
            if text:
                return text
        except Exception:
            pass
        raise ValueError("Не удалось прочитать DOCX-файл.")

    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            text = file_bytes.decode(enc).strip()
            if text:
                return text
        except Exception:
            continue
    raise ValueError("Неподдерживаемый формат файла резюме. Используйте PDF, DOCX или TXT.")


def _call_onboarding_llm_json(cfg: Dict[str, Any], system_prompt: str, user_prompt: str, max_tokens: int = 2400) -> Dict[str, Any]:
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    model_name = cfg.get("model_name", "")
    client = llm.get_llm_client(base_url=lm_url)
    print(f"🧠 [Onboarding LLM] Запрос к {model_name} ({lm_url})...")
    # safe_chat_completion сам захватывает hardware_inference_lock (повторный захват вызвал бы deadlock)
    resp = llm.safe_chat_completion(
        client,
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=max_tokens,
        task_name="onboarding_setup",
    )
    raw = resp.choices[0].message.content or ""
    parsed = llm.parse_general_json(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Нейросеть вернула некорректный JSON-ответ.")
    return parsed


def _merge_candidate_fields(cfg: Dict[str, Any], extracted: Dict[str, Any], lang: str) -> None:
    cand = cfg.setdefault("candidate", {})
    if not isinstance(cand, dict):
        cand = {}
        cfg["candidate"] = cand

    for key, val in extracted.items():
        if not val or _is_placeholder(val):
            continue
        if key not in cand or _is_placeholder(cand.get(key)):
            cand[key] = val

    # Синхронизация базовых полей, если пришли языковые варианты
    if lang == "ru" and extracted.get("city_ru") and _is_placeholder(cfg.get("city")):
        cfg["city"] = extracted["city_ru"]
    if lang == "en" and extracted.get("name_en") and _is_placeholder(cand.get("name_en")):
        cand["name_en"] = extracted["name_en"]


def _merge_qa_items(existing_answers: List[Dict[str, Any]], new_items: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int, int]:
    """Объединяет новые вопросы с существующими без дублирования по нормализованным ключевым словам."""
    merged = [dict(x) for x in existing_answers if isinstance(x, dict)]
    existing_kw_sets = [
        set(str(k).strip().lower() for k in item.get("keywords", []) if str(k).strip())
        for item in merged
    ]

    added_count = 0
    needs_review_count = sum(1 for item in merged if item.get("needs_review"))

    for raw_item in new_items:
        if not isinstance(raw_item, dict):
            continue
        kws = [str(k).strip().lower() for k in (raw_item.get("keywords") or []) if str(k).strip()]
        if not kws:
            continue
        kw_set = set(kws)
        # Пропускаем очевидное пересечение по основному ключевому слову
        duplicate = False
        for idx, ex_set in enumerate(existing_kw_sets):
            if kw_set & ex_set:
                duplicate = True
                # Если существующий элемент пустой/needs_review, а новый принёс ответ — обогащаем
                if merged[idx].get("needs_review") and raw_item.get("answer") and not raw_item.get("needs_review"):
                    merged[idx]["answer"] = str(raw_item["answer"]).strip()
                    merged[idx]["needs_review"] = False
                break
        if duplicate:
            continue

        ans = str(raw_item.get("answer") or "").strip()
        needs_rev = bool(raw_item.get("needs_review")) or not ans
        entry = {
            "keywords": kws[:8],
            "answer": ans,
            "auto_learned": True,
            "needs_review": needs_rev,
            "source_questions": [str(q).strip() for q in (raw_item.get("source_questions") or []) if str(q).strip()][:5],
        }
        merged.append(entry)
        existing_kw_sets.append(kw_set)
        added_count += 1
        if needs_rev:
            needs_review_count += 1

    return merged, added_count, needs_review_count


def process_uploaded_resume_stream(
    project_dir: Path,
    lang: str,
    filename: str = "",
    file_bytes: Optional[bytes] = None,
    raw_text: str = "",
) -> Generator[Dict[str, Any], None, None]:
    """
    Сохраняет файл резюме на диск и запускает батч-обработку через локальную LLM:
    1) Извлечение профиля кандидата и шаблонов писем (config.json)
    2) Генерация/обогащение базы Q&A без дублей (qa_answers.json)
    3) Генерация поисковых запросов под площадки (search_queries)
    """
    lang_norm = "en" if str(lang).lower().startswith("en") else "ru"
    ensure_local_workspace_initialized(project_dir)
    cfg_path = project_dir / "config.json"
    qa_path = project_dir / "qa_answers.json"
    cfg = _load_json(cfg_path, {})

    if not cfg.get("model_name") or _is_placeholder(cfg.get("model_name")):
        yield {"type": "error", "message": "Сначала подключите локальную нейросеть на Шаге 2."}
        return

    # Сохраняем исходный файл резюме в cv/
    saved_cv_path = ""
    if file_bytes:
        ext = Path(filename or "resume.pdf").suffix.lower() or ".pdf"
        if ext not in (".pdf", ".doc", ".docx", ".txt", ".md"):
            ext = ".pdf"
        cv_target = project_dir / "cv" / f"CV_{lang_norm}{ext}"
        cv_target.write_bytes(file_bytes)
        saved_cv_path = str(cv_target)
        cv_files = cfg.setdefault("cv_files", {})
        if isinstance(cv_files, dict):
            cv_files[lang_norm] = saved_cv_path
        _save_json(cfg_path, cfg)
        yield {"type": "log", "text": f"[Файл] Сохранено {lang_norm.upper()}-резюме: {Path(saved_cv_path).name} ({len(file_bytes)} байт)"}

    yield {"type": "stage", "stage": "extract", "label": f"Чтение {lang_norm.upper()}-резюме..."}
    try:
        resume_text = extract_resume_text(filename=filename, file_bytes=file_bytes, raw_text=raw_text)
    except Exception as e:
        yield {"type": "log", "text": f"[Ошибка чтения файла] {e}"}
        yield {"type": "error", "message": str(e)}
        return

    if len(resume_text.strip()) < 40:
        yield {"type": "error", "message": "Текст резюме слишком короткий. Загрузите файл с текстовым слоем."}
        return

    yield {"type": "log", "text": f"[Текст] Извлечено символов: {len(resume_text)} (модель: {cfg.get('model_name')})"}
    resume_excerpt = resume_text[:12000]

    # 1. Профиль кандидата и структурированное резюме
    yield {"type": "stage", "stage": "profile", "label": "Формирование профиля кандидата и шаблона писем..."}
    yield {"type": "log", "text": "[LLM 1/3] Отправляем запрос на извлечение профиля, контактов и шаблона писем..."}
    profile_sys = (
        "Ты — карьерный ассистент. Извлеки структурированный профиль кандидата из текста резюме. "
        "Отвечай СТРОГО валидным JSON без пояснений и markdown."
    )
    profile_user = f"""Язык резюме: {lang_norm.upper()}
ТЕКСТ РЕЗЮМЕ:
{resume_excerpt}

Верни JSON строго следующей структуры (оставляй "" для полей, которых нет в резюме):
{{
  "resume_title": "короткий заголовок позиции (например, Senior Java/Kotlin Backend Developer)",
  "resume_structured": "подробная структурированная выжимка опыта, стека, доменов и достижений кандидата для LLM-скоринга вакансий (на языке {lang_norm.upper()})",
  "resume_short": "краткое 3-5 предложений резюме кандидата",
  "cover_letter_template": "универсальный лаконичный шаблон сопроводительного письма на языке {lang_norm.upper()}",
  "cover_letter_tone": "описание сильных сторон и тона писем для этого кандидата",
  "candidate": {{
    "name": "",
    "name_en": "",
    "title": "",
    "email": "",
    "phone": "",
    "telegram": "",
    "linkedin": "",
    "github": "",
    "portfolio": "",
    "city_ru": "",
    "city_en": "",
    "english_level": "",
    "current_employer": "",
    "current_title": ""
  }}
}}"""
    try:
        profile_json = _call_onboarding_llm_json(cfg, profile_sys, profile_user, max_tokens=2200)
    except Exception as e:
        yield {"type": "error", "message": f"Ошибка анализа профиля нейросетью: {e}"}
        return

    if profile_json.get("resume_structured"):
        cfg[f"resume_structured_{lang_norm}"] = str(profile_json["resume_structured"]).strip()
    if lang_norm == "ru" and profile_json.get("resume_short"):
        cfg["resume"] = str(profile_json["resume_short"]).strip()
    elif _is_placeholder(cfg.get("resume")) and profile_json.get("resume_short"):
        cfg["resume"] = str(profile_json["resume_short"]).strip()
    if profile_json.get("resume_title"):
        cfg.setdefault("resume_titles", {})[lang_norm] = str(profile_json["resume_title"]).strip()
    if profile_json.get("cover_letter_template"):
        cfg.setdefault("cover_letters", {})[lang_norm] = str(profile_json["cover_letter_template"]).strip()
    if profile_json.get("cover_letter_tone") and _is_placeholder(cfg.get("cover_letter_tone")):
        cfg["cover_letter_tone"] = str(profile_json["cover_letter_tone"]).strip()
    if isinstance(profile_json.get("candidate"), dict):
        _merge_candidate_fields(cfg, profile_json["candidate"], lang_norm)
    _save_json(cfg_path, cfg)
    yield {"type": "log", "text": f"[LLM 1/3] Профиль сохранён: {profile_json.get('resume_title') or 'OK'}"}

    # 2. База вопросов и ответов (HR чеклист + вопросы по стеку без дублей)
    yield {"type": "stage", "stage": "qa", "label": "Генерация вопросов и ответов (без дублирования)..."}
    yield {"type": "log", "text": "[LLM 2/3] Генерация базы Q&A и HR-чеклиста..."}
    qa_data = _load_json(qa_path, {"answers": []})
    existing_answers = qa_data.get("answers", []) if isinstance(qa_data, dict) else []
    existing_topics = [
        ", ".join(str(k) for k in item.get("keywords", [])[:4])
        for item in existing_answers
        if isinstance(item, dict) and item.get("keywords")
    ]

    checklist_text = "\n".join(
        f"- {item['topic']} (ключи: {', '.join(item['keywords'][:5])}; подсказка: {item['hint']})"
        for item in HR_CHECKLIST_ITEMS
    )
    existing_text = "\n".join(f"- {t}" for t in existing_topics) if existing_topics else "(пока пусто)"

    qa_sys = (
        "Ты — опытный HR-специалист и карьерный агент. Формируй базу ответов для автооткликов. "
        "НИКОГДА не выдумывай зарплату, визовый статус или срок выхода, если их нет в резюме — для отсутствующих личных фактов ставь answer=\"\" и needs_review=true. "
        "Отвечай СТРОГО валидным JSON."
    )
    qa_user = f"""Язык загруженного резюме: {lang_norm.upper()}.
УЖЕ СУЩЕСТВУЮЩИЕ ТЕМЫ В БАЗЕ (НЕ ДУБЛИРУЙ ИХ, если ответ уже есть — добавляй только новые/международные или дополняй недостающие):
{existing_text}

ОБЯЗАТЕЛЬНЫЙ HR-ЧЕКЛИСТ:
{checklist_text}

РЕЗЮМЕ КАНДИДАТА:
{resume_excerpt}

Задача:
1) Для каждого релевантного пункта HR-чеклиста (которого ещё нет в базе): если факт есть в резюме — заполни answer и поставь needs_review=false; если факта нет (например, зарплата, виза, срок выхода) — поставь answer="" и needs_review=true.
2) Дополнительно сгенерируй 6–8 технических и проектных вопросов, которые работодатели задают именно по стеку и опыту из этого резюме (например, опыт в годах по ключевым технологиям, архитектура, highload, управление командой), с готовым точным answer по фактам из резюме и needs_review=false.
3) Для каждого элемента укажи keywords (3–6 фраз на RU и EN для сопоставления) и source_questions (1–2 примера формулировки вопроса рекрутера).

Верни JSON:
{{
  "items": [
    {{
      "keywords": ["..."],
      "answer": "...",
      "needs_review": false,
      "source_questions": ["..."]
    }}
  ]
}}"""
    try:
        qa_json = _call_onboarding_llm_json(cfg, qa_sys, qa_user, max_tokens=3000)
        raw_items = qa_json.get("items") if isinstance(qa_json.get("items"), list) else []
    except Exception as e:
        yield {"type": "error", "message": f"Ошибка генерации Q&A: {e}"}
        return

    merged_answers, added_count, needs_review_count = _merge_qa_items(existing_answers, raw_items)
    qa_data["answers"] = merged_answers
    _save_json(qa_path, qa_data)
    try:
        llm.invalidate_runtime_caches()
    except Exception:
        pass
    yield {"type": "log", "text": f"[LLM 2/3] База Q&A обновлена: добавлено {added_count}, всего {len(merged_answers)}, требуют ответа {needs_review_count}"}

    # 3. Батч генерации поисковых запросов
    yield {"type": "stage", "stage": "queries", "label": "Подбор ключевых поисковых запросов по вакансиям..."}
    yield {"type": "log", "text": "[LLM 3/3] Подбор ключевых запросов для поиска вакансий..."}
    queries_sys = (
        "Ты формируешь поисковые запросы для агрегаторов вакансий (HeadHunter, Хабр Карьера, GetMatch, LinkedIn). "
        "Отвечай СТРОГО валидным JSON."
    )
    queries_user = f"""Язык резюме: {lang_norm.upper()}.
Должность кандидата: {profile_json.get("resume_title", "")}
Резюме:
{resume_excerpt[:5000]}

Сгенерируй оптимальный список коротких поисковых запросов (2-4 слова каждый) для поиска релевантных вакансий.
Верни JSON:
{{
  "target_query": "главный 1-2 словный запрос для HH (например, Java или Python Backend)",
  "search_queries": ["запрос 1", "запрос 2", "запрос 3", "запрос 4", "запрос 5"],
  "linkedin_queries": ["English Query 1", "English Query 2", "English Query 3", "English Query 4"],
  "city": "город из резюме или Москва",
  "only_remote": false
}}"""
    try:
        q_json = _call_onboarding_llm_json(cfg, queries_sys, queries_user, max_tokens=800)
    except Exception:
        q_json = {}

    ru_queries = [str(x).strip() for x in (q_json.get("search_queries") or []) if str(x).strip()][:10]
    en_queries = [str(x).strip() for x in (q_json.get("linkedin_queries") or []) if str(x).strip()][:10]

    if lang_norm == "ru" or not cfg.get("search_queries"):
        if ru_queries:
            cfg["search_queries"] = ru_queries
        if q_json.get("target_query"):
            cfg["target_query"] = str(q_json["target_query"]).strip()
    if en_queries:
        li_cfg = cfg.setdefault("linkedin", {})
        if isinstance(li_cfg, dict):
            li_cfg["search_queries"] = en_queries
    if q_json.get("city") and _is_placeholder(cfg.get("city")):
        cfg["city"] = str(q_json["city"]).strip()
    if isinstance(q_json.get("only_remote"), bool):
        cfg["only_remote"] = q_json["only_remote"]

    _save_json(cfg_path, cfg)
    yield {"type": "log", "text": f"[LLM 3/3] Готово! Поисковые запросы: {', '.join(cfg.get('search_queries', [])[:6])}"}

    yield {
        "type": "result",
        "data": {
            "lang": lang_norm,
            "saved_cv_path": saved_cv_path,
            "resume_title": profile_json.get("resume_title", ""),
            "search_queries": cfg.get("search_queries", []),
            "linkedin_queries": (cfg.get("linkedin") or {}).get("search_queries", []),
            "target_query": cfg.get("target_query", ""),
            "city": cfg.get("city", ""),
            "only_remote": bool(cfg.get("only_remote", False)),
            "qa_added": added_count,
            "qa_total": len(merged_answers),
            "needs_review_count": needs_review_count,
        },
    }


def save_onboarding_search_settings(
    project_dir: Path,
    search_queries: List[str],
    target_query: str = "",
    city: str = "",
    only_remote: bool = False,
    min_salary: Optional[int] = None,
) -> Dict[str, Any]:
    """Сохраняет подтверждённые пользователем поисковые запросы и базовые фильтры в config.json."""
    cfg_path = project_dir / "config.json"
    cfg = _load_json(cfg_path, {})
    cleaned_queries = [str(q).strip() for q in search_queries if str(q).strip()]
    cfg["search_queries"] = cleaned_queries
    if target_query.strip():
        cfg["target_query"] = target_query.strip()
    elif cleaned_queries:
        cfg["target_query"] = cleaned_queries[0]
    if city.strip():
        cfg["city"] = city.strip()
    cfg["only_remote"] = bool(only_remote)
    cfg["min_salary"] = min_salary
    _save_json(cfg_path, cfg)
    return {"status": "ok", "search_queries": cleaned_queries, "target_query": cfg.get("target_query", "")}
