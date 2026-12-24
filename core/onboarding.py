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

from core import check_llm_status
from core import db
from core import llm


HR_CHECKLIST_ITEMS: List[Dict[str, Any]] = [
    {
        "topic": "ФИО и обращение (RU и EN)",
        "keywords": ["фио", "ваше имя", "full name", "first last name"],
        "hint": "Например: Иван Иванов / Ivan Ivanov",
    },
    {
        "topic": "Контакты для связи (Telegram, email, телефон и код страны)",
        "keywords": ["телеграм", "telegram", "номер телефона", "email", "contact phone"],
        "hint": "Укажите Telegram, телефон и email из резюме или добавьте вручную",
    },
    {
        "topic": "Ссылки на профиль (GitHub, портфолио, персональный сайт, LinkedIn)",
        "keywords": ["github", "портфолио", "linkedin", "personal website", "portfolio link"],
        "hint": "Ссылки на репозитории, сайт и LinkedIn",
    },
    {
        "topic": "Образование, вуз и учёная степень (Bachelor / Master)",
        "keywords": ["образование", "диплом", "университет", "bachelor degree", "education level"],
        "hint": "Например: бакалавр / специалист, название вуза и год окончания",
    },
    {
        "topic": "Ожидаемая зарплата в рублях (RUB / на руки)",
        "keywords": ["зарплата в рублях", "желаемый доход", "зарплатная вилка", "ожидания по зарплате"],
        "hint": "Например: от 250 000 руб на руки",
    },
    {
        "topic": "Ожидаемая зарплата в валюте (USD / EUR / B2B Rate)",
        "keywords": ["salary usd", "salary eur", "expected salary", "compensation rate"],
        "hint": "Например: from 3500 USD net or B2B monthly/hourly rate",
    },
    {
        "topic": "Город проживания, часовой пояс и формат работы (удалёнка / гибрид / офис)",
        "keywords": ["город проживания", "локация", "часовой пояс", "формат работы", "remote hybrid"],
        "hint": "Город, часовой пояс (например MSK) и предпочтительный формат (Full Remote / гибрид / офис)",
    },
    {
        "topic": "Готовность к релокации и командировкам",
        "keywords": ["релокация", "переезд", "командировки", "willing to relocate", "business trips"],
        "hint": "Например: только удалёнка / готов к релокации при поддержке компании",
    },
    {
        "topic": "Срок выхода на работу (Notice Period)",
        "keywords": ["срок выхода", "когда готовы выйти", "notice period", "start date"],
        "hint": "Например: готов выйти в течение 1–2 недель / сразу",
    },
    {
        "topic": "Гражданство, разрешение на работу и визовое спонсорство (РФ / EU / US)",
        "keywords": ["гражданство", "виза", "разрешение на работу", "visa sponsorship", "authorized to work"],
        "hint": "Например: гражданство РФ; требуется ли визовое спонсорство для EU/US",
    },
    {
        "topic": "Предпочитаемый формат оформления (ТК РФ / ИП / ГПХ / самозанятый / B2B)",
        "keywords": ["оформление по тк", "тк рф", "гпх", "b2b contract", "employment type"],
        "hint": "Например: ТК РФ, ИП, ГПХ, самозанятый или международный B2B-контракт",
    },
    {
        "topic": "Подтверждение опыта, СТД-Р, рекомендации руководителей и Background Check",
        "keywords": ["подтверждение опыта", "трудовая книжка", "рекомендации", "background check", "references"],
        "hint": "Готовность предоставить СТД-Р, контакты руководителей и пройти проверку СБ",
    },
    {
        "topic": "Воинский учёт и военный билет (для российских анкет)",
        "keywords": ["воинский учет", "военный билет", "служба в армии", "military id"],
        "hint": "Актуально для большинства анкет в РФ (наличие военного билета / статус учёта)",
    },
    {
        "topic": "Согласие на NDA, защиту ИС и обработку персональных данных",
        "keywords": ["согласие на nda", "неразглашение", "обработка персональных данных", "nda agreement"],
        "hint": "Например: готов подписать NDA и согласен на обработку ПДн",
    },
    {
        "topic": "Уровень английского языка (чтение, переписка, интервью)",
        "keywords": ["уровень английского", "английский язык", "english proficiency", "english level"],
        "hint": "Например: B2 Upper-Intermediate — чтение документации и рабочие созвоны",
    },
    {
        "topic": "Отношение к тестовым заданиям и лайвкодингу",
        "keywords": ["тестовое задание", "выполнить тестовое", "take-home assignment", "live coding"],
        "hint": "Например: готов к практическому заданию / предпочитаю техническое интервью и лайвкодинг",
    },
    {
        "topic": "Отношение к собеседованиям с ИИ-рекрутером или ботом",
        "keywords": ["ии-рекрутер", "нейросетью", "автоинтервью", "ai interviewer", "собеседование с ботом"],
        "hint": "Например: готов / предпочитаю живое общение с HR и техническим специалистом",
    },
    {
        "topic": "Причины смены работы, совмещение и мотивация отклика",
        "keywords": ["причины увольнения", "почему наша компания", "мотивация", "reason for leaving", "why this company"],
        "hint": "Причины завершения прошлых проектов и ожидания от новой команды (заполняется лично)",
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


_EXAMPLE_PLACEHOLDER_VALUES = {
    "имя фамилия",
    "first last",
    "+0 (000) 000-00-00",
    "+00 000 000 000",
    "+0000000000",
    "+00000000000",
    "0000000000",
    "000000000",
    "000000",
    "00000",
    "@your_telegram",
    "you@example.com",
    "https://linkedin.com/in/your-profile",
    "https://github.com/your-username",
    "https://your-portfolio.example.com",
    "from x usd / month",
    "from x eur / month gross",
    "x pln gross / month",
    "от x руб на руки",
    "от x, готов обсуждать условия",
}


def _is_placeholder(val: Any) -> bool:
    if not isinstance(val, str):
        return not bool(val)
    s = val.strip()
    if not s:
        return True
    if (s.startswith("<") and s.endswith(">")) or "CHANGE_ME" in s:
        return True
    low = s.lower()
    if low in _EXAMPLE_PLACEHOLDER_VALUES or low.startswith("/path/to/your/"):
        return True
    return False


def _sanitize_cold_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Очищает шаблонные заглушки и привязки модели для чистого холодного старта."""
    cfg["model_name"] = ""
    cfg["vision_model"] = ""
    cfg["target_query"] = ""
    cfg["search_queries"] = []
    cfg["city"] = ""
    cfg["cv_files"] = {}
    cfg["cover_letter_tone"] = ""
    cfg["cover_letters"] = {}
    cfg["resume_titles"] = {}
    cfg["resume"] = ""
    cfg["resume_structured_ru"] = ""
    cfg["resume_structured_en"] = ""
    cfg["vacancy_validation_prompt_ru"] = ""
    cfg["vacancy_validation_prompt_en"] = ""
    cfg["candidate"] = {}
    if isinstance(cfg.get("linkedin"), dict):
        cfg["linkedin"]["search_queries"] = []
    return cfg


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
            cfg = _load_json(example_cfg_path, {})
            if not isinstance(cfg, dict):
                cfg = {}
            _save_json(config_path, _sanitize_cold_config(cfg))
        else:
            _save_json(config_path, _sanitize_cold_config({
                "min_fit_score": 7,
                "lm_studio_url": "http://127.0.0.1:1235/v1",
            }))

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
    _save_json(sandbox_dir / "config.json", _sanitize_cold_config(cfg))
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


CANDIDATE_QA_SPECS: Dict[str, Dict[str, Any]] = {
    "name": {
        "keywords": ["фио", "ваше имя", "как вас зовут", "имя и фамилия", "full name"],
        "source_questions": ["Укажите ваше ФИО"],
    },
    "name_en": {
        "keywords": ["full name", "first and last name", "name in english"],
        "source_questions": ["What is your full name?"],
    },
    "title": {
        "keywords": ["должность", "желаемая должность", "специализация", "desired position"],
        "source_questions": ["На какую должность претендуете?"],
    },
    "email": {
        "keywords": ["электронная почта", "email", "e-mail", "ваша почта"],
        "source_questions": ["Ваш email для связи?"],
    },
    "phone": {
        "keywords": ["номер телефона", "phone number", "mobile phone number", "contact phone", "телефон"],
        "source_questions": ["Укажите ваш номер телефона"],
    },
    "date_of_birth": {
        "keywords": ["дата рождения", "день рождения", "год рождения", "date of birth", "birth date", "birthday", "dob"],
        "source_questions": ["Укажите дату вашего рождения", "Date of Birth"],
    },
    "telegram": {
        "keywords": ["телеграм", "telegram", "тг для связи", "логин в тг"],
        "source_questions": ["Ваш Telegram для связи?"],
    },
    "city_ru": {
        "keywords": ["город проживания", "город", "city_ru"],
        "source_questions": ["В каком городе вы находитесь?"],
    },
    "city_en": {
        "keywords": ["city", "current city", "city_en"],
        "source_questions": ["What city are you based in?"],
    },
    "location": {
        "keywords": ["локация", "где вы проживаете", "страна проживания", "location"],
        "source_questions": ["Укажите вашу локацию"],
    },
    "english_level": {
        "keywords": ["уровень английского", "английский язык", "english proficiency", "english level"],
        "source_questions": ["Какой у вас уровень английского?"],
    },
    "github": {
        "keywords": ["ссылка на github", "github профиль", "репозиторий github", "github"],
        "source_questions": ["Ссылка на ваш GitHub?"],
    },
    "linkedin": {
        "keywords": ["linkedin профиль", "linkedin url", "ссылка на linkedin", "linkedin"],
        "source_questions": ["Ссылка на ваш LinkedIn?"],
    },
    "portfolio": {
        "keywords": ["персональный сайт", "ссылка на портфолио", "портфолио", "personal website", "portfolio"],
        "source_questions": ["Ссылка на портфолио или сайт?"],
    },
    "current_employer": {
        "keywords": ["текущая компания", "текущее место работы", "current employer", "current company"],
        "source_questions": ["Где вы сейчас работаете?"],
    },
    "current_title": {
        "keywords": ["текущая роль", "текущая должность", "current title", "current role"],
        "source_questions": ["Какая у вас текущая должность?"],
    },
    "salary_expectation_rub": {
        "keywords": ["зарплата в рублях", "желаемый доход", "зарплатная вилка", "ожидания по зарплате"],
        "source_questions": ["Какие у вас зарплатные ожидания (RUB)?"],
    },
    "salary_expectation_usd": {
        "keywords": ["salary usd", "expected salary", "compensation rate", "зарплата в валюте"],
        "source_questions": ["What are your salary expectations (USD)?"],
    },
}


_COMPOSITE_QA_GROUP_ALIASES: Dict[str, List[str]] = {
    "name_en": ["фио", "ваше имя", "full name", "first name", "last name"],
    "city_ru": ["город проживания", "локация", "current location", "city of residence", "место проживания"],
    "city_en": ["город проживания", "локация", "current location", "city of residence", "location"],
    "location": ["город проживания", "локация", "current location", "city of residence"],
    "current_title": ["desired job title", "professional headline", "текущая должность", "текущая роль", "current title"],
    "salary_expectation_rub": ["зарплатные ожидания", "ожидания по зарплате", "желаемый доход", "зарплатная вилка", "salary expectations"],
    "salary_expectation_usd": ["зарплатные ожидания", "salary expectation", "salary expectations", "salary usd", "expected salary"],
}


def _find_qa_index_for_candidate_field(answers: List[Dict[str, Any]], field_key: str) -> Optional[int]:
    spec = CANDIDATE_QA_SPECS.get(field_key)
    if not spec:
        return None
    for idx, item in enumerate(answers):
        if isinstance(item, dict) and item.get("candidate_field") == field_key:
            return idx
    spec_kws = {k.strip().lower() for k in spec["keywords"] if k.strip()}
    for idx, item in enumerate(answers):
        if not isinstance(item, dict):
            continue
        item_kws = {str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()}
        if item_kws & spec_kws:
            return idx
    return None


def _has_composite_qa_entry_for_field(answers: List[Dict[str, Any]], field_key: str) -> bool:
    """Проверяет, покрыто ли суб-поле кандидата (например city_en / salary_expectation_usd) общей записью Q&A."""
    aliases = _COMPOSITE_QA_GROUP_ALIASES.get(field_key)
    if not aliases:
        return False
    alias_set = {a.strip().lower() for a in aliases}
    for item in answers:
        if not isinstance(item, dict):
            continue
        if item.get("candidate_field") == field_key:
            return False
        item_kws = {str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()}
        if (item_kws & alias_set) and str(item.get("answer") or "").strip():
            return True
    return False


def _sync_candidate_field_to_qa(qa_data: Dict[str, Any], field_key: str, value: str) -> bool:
    spec = CANDIDATE_QA_SPECS.get(field_key)
    if not spec:
        return False
    answers = qa_data.setdefault("answers", [])
    if not isinstance(answers, list):
        answers = []
        qa_data["answers"] = answers

    idx = _find_qa_index_for_candidate_field(answers, field_key)
    cleaned_val = value.strip()

    if idx is not None:
        item = answers[idx]
        # Если карточка содержит комбинированный многоязычный/многовалютный ответ и не привязана к этому суб-полю,
        # не затираем её одним суб-полем и не плодим дубль.
        if (
            field_key in _COMPOSITE_QA_GROUP_ALIASES
            and item.get("candidate_field") != field_key
            and len(str(item.get("answer") or "")) > len(cleaned_val) + 30
        ):
            return False
        item["answer"] = cleaned_val
        item["needs_review"] = not bool(cleaned_val)
        item["auto_learned"] = False
        item["candidate_field"] = field_key
        return True

    if not cleaned_val:
        return False

    if _has_composite_qa_entry_for_field(answers, field_key):
        return False

    answers.append({
        "keywords": list(spec["keywords"]),
        "answer": cleaned_val,
        "auto_learned": False,
        "needs_review": False,
        "source_questions": list(spec["source_questions"]),
        "candidate_field": field_key,
    })
    return True


def sync_qa_item_to_candidate(data_dir: Path, item: Dict[str, Any]) -> None:
    """Если редактируемый ответ Q&A привязан к general-полю кандидата, синхронизирует его в config.json['candidate']."""
    field_key = str(item.get("candidate_field") or "").strip()
    if not field_key or field_key not in CANDIDATE_QA_SPECS:
        return
    cfg_path = data_dir / "config.json"
    cfg = _load_json(cfg_path, {})
    cand = cfg.setdefault("candidate", {})
    if not isinstance(cand, dict):
        cand = {}
        cfg["candidate"] = cand
    ans = str(item.get("answer") or "").strip()
    if ans:
        cand[field_key] = ans
    else:
        cand.pop(field_key, None)
    _save_json(cfg_path, cfg)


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

    for item in answers:
        if not isinstance(item, dict):
            continue
        f_key = str(item.get("candidate_field") or "").strip()
        ans_val = str(item.get("answer") or "").strip()
        if f_key in CANDIDATE_QA_SPECS and ans_val and not clean_candidate.get(f_key):
            clean_candidate[f_key] = ans_val

    for field_key in CANDIDATE_QA_SPECS:
        if clean_candidate.get(field_key):
            continue
        q_idx = _find_qa_index_for_candidate_field(answers, field_key)
        if q_idx is not None:
            ans_val = str(answers[q_idx].get("answer") or "").strip()
            if ans_val and len(ans_val) <= 140:
                clean_candidate[field_key] = ans_val

    titles = cfg.get("resume_titles") if isinstance(cfg.get("resume_titles"), dict) else {}
    cover_letters = cfg.get("cover_letters") if isinstance(cfg.get("cover_letters"), dict) else {}
    clean_covers = {
        lang_k: ("" if _is_placeholder(val) else str(val).strip())
        for lang_k, val in cover_letters.items()
        if isinstance(val, str) and not _is_placeholder(val)
    }

    linkedin_cfg = cfg.get("linkedin") if isinstance(cfg.get("linkedin"), dict) else {}

    raw_val_ru = "" if _is_placeholder(cfg.get("vacancy_validation_prompt_ru")) else str(cfg.get("vacancy_validation_prompt_ru") or "").strip()
    raw_val_en = "" if _is_placeholder(cfg.get("vacancy_validation_prompt_en")) else str(cfg.get("vacancy_validation_prompt_en") or "").strip()
    if not raw_val_ru and has_ru:
        raw_val_ru = llm.build_default_vacancy_validation_prompt("ru", cfg)
    if not raw_val_en and has_en:
        raw_val_en = llm.build_default_vacancy_validation_prompt("en", cfg)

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
        "vacancy_validation_prompt_ru": raw_val_ru,
        "vacancy_validation_prompt_en": raw_val_en,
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


def scan_local_llm_providers_stream(project_dir: Path) -> Generator[Dict[str, Any], None, None]:
    """
    Сканирует установленные программы и локальные порты нейросетей (Bionic / LM Studio, Ollama, llama.cpp),
    определяет доступную RAM и приоритизирует мультимодальные модели (Vision + Text).
    Стримит реальные стадии поиска NDJSON-событиями (для прогресс-бара Шага 2 мастера):
    stage-события привязаны к фактическим фазам сканирования, финал — result с данными скана.
    """
    ensure_local_workspace_initialized(project_dir)
    cfg = _load_json(project_dir / "config.json", {})
    ram_gb = get_system_ram_gb()
    recommended_ollama = _recommend_ollama_multimodal_model(ram_gb)

    yield {
        "type": "stage",
        "stage": "lmstudio",
        "progress": 10,
        "label": "Проверка локального сервера Bionic / LM Studio...",
    }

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

    lm_urls = []
    cfg_url = str(cfg.get("lm_studio_url") or "").strip().rstrip("/")
    if cfg_url and "11434" not in cfg_url:
        lm_urls.append(cfg_url)
    for default_u in ("http://127.0.0.1:1235/v1", "http://127.0.0.1:1234/v1"):
        if default_u not in lm_urls:
            lm_urls.append(default_u)

    lms_installed = os.path.exists(check_llm_status.LMS_BIN) or bool(shutil.which("lms"))
    lm_app_path = check_llm_status.find_lmstudio_app()

    def _probe_lm_urls() -> Tuple[Optional[str], List[str]]:
        for u in lm_urls:
            data = _http_get_json(f"{u}/models", timeout=1.2)
            if data and isinstance(data.get("data"), list):
                return u, [item.get("id") for item in data["data"] if item.get("id")]
        return None, []

    lm_online_url, lm_loaded_ids = _probe_lm_urls()

    auto_started_provider = None
    if not lm_online_url and (lms_installed or lm_app_path):
        yield {
            "type": "stage",
            "stage": "lmstudio_start",
            "progress": 18,
            "label": "Запуск фонового сервиса Bionic / LM Studio...",
        }
        started_via_cli = False
        if lms_installed:
            try:
                started_via_cli = bool(check_llm_status.try_autostart_server(port=1235))
            except Exception:
                started_via_cli = False
        if not started_via_cli and lm_app_path:
            try:
                check_llm_status.launch_lmstudio_app()
            except Exception:
                pass
        for poll_idx in range(20):
            time.sleep(1.0)
            lm_online_url, lm_loaded_ids = _probe_lm_urls()
            if lm_online_url:
                auto_started_provider = "lmstudio"
                check_llm_status._hide_macos_llm_app()
                break
            if poll_idx % 2 == 1:
                pct = min(20 + (poll_idx + 1), 44)
                yield {
                    "type": "stage",
                    "stage": "lmstudio_wait",
                    "progress": pct,
                    "label": "Ожидание готовности локального сервера нейросетей...",
                }

    yield {
        "type": "stage",
        "stage": "catalog",
        "progress": 50,
        "label": "Чтение каталога установленных моделей...",
    }

    lms_catalog = []
    if lms_installed:
        try:
            lms_catalog = check_llm_status.list_available_models()
        except Exception:
            lms_catalog = []

    auto_loaded_previous_model = None
    prev_model = str(cfg.get("model_name") or "").strip()
    prev_url = str(cfg.get("lm_studio_url") or "").strip().rstrip("/")
    if (
        lm_online_url
        and lms_installed
        and prev_model
        and not _is_placeholder(prev_model)
        and (not prev_url or prev_url == lm_online_url)
    ):
        catalog_keys = {str(e.get("key") or "") for e in lms_catalog}
        if not catalog_keys or prev_model in catalog_keys:
            short_prev = check_llm_status.get_model_short_name(prev_model)
            yield {
                "type": "stage",
                "stage": "autoload",
                "progress": 64,
                "label": f"Проверка и загрузка активной модели ({short_prev})...",
            }
            try:
                ok_load, _load_err = check_llm_status.try_autoload_model_with_reason(prev_model, unload_others=True)
            except Exception:
                ok_load = False
            if ok_load:
                auto_loaded_previous_model = prev_model
                try:
                    lms_catalog = check_llm_status.list_available_models()
                except Exception:
                    pass
                yield {
                    "type": "stage",
                    "stage": "autoload_done",
                    "progress": 76,
                    "label": f"Модель {short_prev} готова",
                }

    if lm_online_url or lms_installed or lm_app_path:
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

    yield {
        "type": "stage",
        "stage": "ollama",
        "progress": 82,
        "label": "Поиск нейросетей: Ollama...",
    }

    ollama_bin = _find_ollama_binary()
    ollama_base = "http://127.0.0.1:11434/v1"
    ollama_tags = _http_get_json("http://127.0.0.1:11434/api/tags", timeout=1.2)
    ollama_online = ollama_tags is not None
    if ollama_bin and not ollama_online:
        yield {
            "type": "stage",
            "stage": "ollama_start",
            "progress": 87,
            "label": "Запуск локального сервиса Ollama...",
        }
        if _ensure_ollama_running(ollama_bin):
            ollama_tags = _http_get_json("http://127.0.0.1:11434/api/tags", timeout=1.2)
            ollama_online = ollama_tags is not None
            if ollama_online and not auto_started_provider:
                auto_started_provider = "ollama"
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

    yield {
        "type": "stage",
        "stage": "others",
        "progress": 93,
        "label": "Проверка локальных OpenAI-совместимых серверов...",
    }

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

    discovered_models.sort(key=lambda m: (not m["is_multimodal"], not m["loaded"], m["model_id"]))

    yield {
        "type": "result",
        "progress": 100,
        "label": "Поиск нейросетей завершён",
        "data": {
            "os": sys.platform,
            "system_ram_gb": ram_gb,
            "providers": providers,
            "models": discovered_models,
            "recommended_model": discovered_models[0] if discovered_models else None,
            "recommended_ollama_model": recommended_ollama,
            "ollama_installed": bool(ollama_bin or ollama_online),
            "auto_started_provider": auto_started_provider,
            "auto_loaded_previous_model": auto_loaded_previous_model,
        },
    }


def scan_local_llm_providers(project_dir: Path) -> Dict[str, Any]:
    """Результат скана локальных нейросетей (проигрывает стрим стадий до конца и возвращает result)."""
    result: Dict[str, Any] = {}
    for evt in scan_local_llm_providers_stream(project_dir):
        if evt.get("type") == "result":
            result = evt["data"]
    return result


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
        ollama_env = os.environ.copy()
        if not ollama_env.get("OLLAMA_CONTEXT_LENGTH"):
            ram_gb = get_system_ram_gb()
            ollama_env["OLLAMA_CONTEXT_LENGTH"] = "24576" if ram_gb >= 20.0 else ("16384" if ram_gb >= 10.0 else "8192")
        subprocess.Popen(
            [ollama_bin, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=ollama_env,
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
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    proc = subprocess.run(
                        ["winget", "install", "-e", "--id", "Ollama.Ollama", "--accept-package-agreements", "--accept-source-agreements"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=300,
                        creationflags=creationflags,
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
            pull_kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if sys.platform == "win32":
                pull_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                [ollama_bin, "pull", target_model],
                **pull_kwargs,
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
            links: List[str] = []
            seen_links = set()
            for p in reader.pages:
                annots = p.get("/Annots") or []
                for annot_ref in annots:
                    try:
                        annot = annot_ref.get_object()
                        action = annot.get("/A") if hasattr(annot, "get") else None
                        uri = action.get("/URI") if action and hasattr(action, "get") else None
                        if uri:
                            u_str = str(uri).strip()
                            if u_str and u_str not in seen_links:
                                seen_links.add(u_str)
                                links.append(u_str)
                    except Exception:
                        continue
            text = "\n\n".join(p for p in pages if p).strip()
            if text:
                if links:
                    text = f"{text}\n\nСсылки в документе:\n" + "\n".join(links[:30])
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
            links: List[str] = []
            seen_links = set()
            try:
                for rel in doc.part.rels.values():
                    if "hyperlink" in str(getattr(rel, "reltype", "")).lower():
                        target_ref = str(getattr(rel, "target_ref", "") or "").strip()
                        if target_ref and target_ref not in seen_links:
                            seen_links.add(target_ref)
                            links.append(target_ref)
            except Exception:
                pass
            text = "\n".join(parts).strip()
            if text:
                if links:
                    text = f"{text}\n\nСсылки в документе:\n" + "\n".join(links[:30])
                return text
        except Exception:
            pass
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


def _extract_partial_items_from_truncated_json(raw_text: str) -> Optional[Dict[str, Any]]:
    """Пытается спасти завершённые элементы массива "items": [ {...}, ... ] при обрыве ответа LLM по max_tokens."""
    if not raw_text:
        return None
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip() or raw_text.strip()
    m = re.search(r'"items"\s*:\s*\[', cleaned)
    if not m:
        return None
    pos = m.end()
    n = len(cleaned)
    items: List[Dict[str, Any]] = []
    while pos < n:
        obj_start = cleaned.find("{", pos)
        if obj_start == -1:
            break
        depth = 0
        in_str = False
        esc = False
        obj_end = -1
        for i in range(obj_start, n):
            ch = cleaned[i]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        obj_end = i
                        break
        if obj_end == -1:
            break
        snippet = cleaned[obj_start:obj_end + 1]
        snippet = re.sub(r',\s*([}\]])', r'\1', snippet)
        try:
            obj = json.loads(snippet)
            if isinstance(obj, dict) and obj.get("keywords"):
                items.append(obj)
        except Exception:
            pass
        pos = obj_end + 1
    if items:
        return {"items": items}
    return None


def _validate_onboarding_payload(parsed: Dict[str, Any], required_keys: Optional[List[str]]) -> bool:
    if not isinstance(parsed, dict) or not parsed:
        return False
    if not required_keys:
        return True
    for k in required_keys:
        if k not in parsed:
            return False
        if k == "items":
            val = parsed.get("items")
            if not isinstance(val, list):
                return False
    return True


def _call_onboarding_llm_json(
    cfg: Dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 2400,
    required_keys: Optional[List[str]] = None,
    max_attempts: int = 3,
    allow_partial_items: bool = False,
) -> Dict[str, Any]:
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    model_name = cfg.get("model_name", "")
    client = llm.get_llm_client(base_url=lm_url)
    last_error = "Нейросеть вернула некорректный JSON-ответ."

    for attempt in range(1, max(1, max_attempts) + 1):
        print(f"[Onboarding LLM] Запрос к {model_name} ({lm_url}) [попытка {attempt}/{max_attempts}]...")
        eff_prompt = user_prompt
        if attempt > 1:
            eff_prompt = (
                user_prompt
                + "\n\nВАЖНО: предыдущий ответ не прошёл парсинг/валидацию JSON. "
                "Верни ТОЛЬКО строго валидный, полностью закрытый JSON без markdown-пояснений и без лишнего текста, будь лаконичен в формулировках."
            )
        resp = llm.safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": eff_prompt},
            ],
            temperature=0.2 if attempt == 1 else 0.05,
            max_tokens=max_tokens,
            task_name="onboarding_setup",
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = (getattr(msg, "reasoning_content", "") or "").strip()
        raw = content or reasoning

        parsed = llm.parse_general_json(raw)
        if not _validate_onboarding_payload(parsed, required_keys) and reasoning and content:
            parsed = llm.parse_general_json(reasoning)

        if not _validate_onboarding_payload(parsed, required_keys) and allow_partial_items:
            partial = _extract_partial_items_from_truncated_json(raw)
            if partial and _validate_onboarding_payload(partial, required_keys):
                if attempt == max_attempts or len(partial.get("items", [])) >= 3:
                    return partial

        if _validate_onboarding_payload(parsed, required_keys):
            return parsed

        last_error = "Нейросеть вернула некорректный или неполный JSON-ответ."

    raise ValueError(last_error)


def _merge_candidate_fields(cfg: Dict[str, Any], extracted: Dict[str, Any], lang: str) -> None:
    cand = cfg.setdefault("candidate", {})
    if not isinstance(cand, dict):
        cand = {}
        cfg["candidate"] = cand

    ru_only_keys = {"name", "city_ru"}
    en_only_keys = {"name_en", "city_en"}

    for key, val in extracted.items():
        if not val or _is_placeholder(val):
            continue
        cleaned = str(val).strip()
        if not cleaned:
            continue
        if lang == "en" and key in ru_only_keys and cand.get(key) and not _is_placeholder(cand.get(key)):
            continue
        if lang == "ru" and key in en_only_keys and cand.get(key) and not _is_placeholder(cand.get(key)):
            continue
        cand[key] = cleaned

    if lang == "ru" and extracted.get("city_ru") and _is_placeholder(cfg.get("city")):
        cfg["city"] = str(extracted["city_ru"]).strip()
    if lang == "en" and extracted.get("name_en"):
        cand["name_en"] = str(extracted["name_en"]).strip()


def _select_missing_hr_checklist_items_with_llm(
    cfg: Dict[str, Any],
    existing_answers: List[Dict[str, Any]],
    lang_norm: str,
) -> List[Dict[str, Any]]:
    """
    Семантически через LLM определяет, каких пунктов HR_CHECKLIST_ITEMS действительно не хватает в базе Q&A.
    При пустой базе возвращает весь чеклист без лишнего вызова LLM.
    При ошибке LLM безопасно возвращает [], не создавая дублей по эвристикам.
    """
    if not existing_answers:
        return list(HR_CHECKLIST_ITEMS)

    existing_block = llm._format_qa_entries_for_dedup(existing_answers, max_kw=6, max_ans_chars=180)
    checklist_block = "\n".join(
        f"{idx}. {item['topic']} (ориентир: {item['hint']})"
        for idx, item in enumerate(HR_CHECKLIST_ITEMS)
    )
    sys_prompt = (
        "Ты проверяешь полноту базы Q&A соискателя. Не допускай дублей: если тема из чеклиста уже покрыта "
        "по смыслу (на русском или английском, отдельной или объединённой карточкой), НЕ включай её в missing_indices. "
        "Отвечай строго валидным JSON."
    )
    user_prompt = f"""Язык загружаемого резюме: {lang_norm.upper()}.

СУЩЕСТВУЮЩАЯ БАЗА Q&A:
{existing_block}

HR-ЧЕКЛИСТ (индексы 0..{len(HR_CHECKLIST_ITEMS) - 1}):
{checklist_block}

Верни индексы ТОЛЬКО тех пунктов чеклиста, ответа на которые реально НЕТ в существующей базе Q&A.
- Если в базе уже есть комбинированная запись (например, зарплата сразу в RUB и USD/EUR, или ФИО RU+EN, или телефон RU+EN, или локация/город, или образование/вуз/год выпуска, или релокация/формат) — соответствующий пункт СЧИТАЕТСЯ ПОКРЫТЫМ!
- Для EN-резюме поверх существующей RU-базы не добавляй сугубо РФ-пункты (воинский учёт, ТК РФ, СТД-Р), если они не актуальны или уже есть.
- Если все пункты уже покрыты, верни пустой массив `[]`.

Ответь строго JSON:
{{"missing_indices": [<int>, ...]}}"""
    try:
        res = _call_onboarding_llm_json(
            cfg,
            sys_prompt,
            user_prompt,
            max_tokens=600,
            required_keys=["missing_indices"],
            max_attempts=2,
        )
        raw_indices = res.get("missing_indices") if isinstance(res, dict) else []
        if not isinstance(raw_indices, list):
            return []
        picked: List[Dict[str, Any]] = []
        seen = set()
        for idx in raw_indices:
            if isinstance(idx, int) and 0 <= idx < len(HR_CHECKLIST_ITEMS) and idx not in seen:
                seen.add(idx)
                picked.append(HR_CHECKLIST_ITEMS[idx])
        return picked
    except Exception:
        return []


def _merge_qa_items(
    existing_answers: List[Dict[str, Any]],
    new_items: List[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Семантически объединяет новые Q&A-кандидаты с существующей базой через LLM (без keyword-матчинга)."""
    client = None
    model_name = ""
    if isinstance(cfg, dict) and cfg.get("model_name"):
        try:
            client = llm.get_llm_client(cfg.get("lm_studio_url"))
            model_name = str(cfg.get("model_name") or "").strip()
        except Exception:
            client = None
    return llm.semantic_merge_new_qa_items(client, model_name, existing_answers, new_items)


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

    yield {"type": "stage", "stage": "profile", "label": "Формирование профиля кандидата и шаблона писем..."}
    yield {"type": "log", "text": "[LLM 1/5] Извлечение профиля, контактов и шаблона писем..."}
    profile_sys = (
        "Ты — карьерный ассистент. Извлеки структурированный профиль кандидата из текста резюме. "
        "Отвечай СТРОГО валидным JSON без пояснений и markdown."
    )
    val_prompt_instruction = (
        "готовый промпт критериев валидации вакансий ДЛЯ РОССИЙСКИХ КОМПАНИЙ (рынок РФ) строго по этому RU-резюме: целевой стек, инженерный домен/экосистема и роли (7-10), грейд, а также ЯВНЫЕ доменные и стековые исключения (<=4) — включая чужой домен/платформу на том же языке программирования (если ключевая платформа/фреймворк/инфраструктура вакансии отсутствует в резюме кандидата). ОБЯЗАТЕЛЬНО: включать проверку ЯВНО указанного в тексте вакансии графика работы (явно указанный офис/гибрид при предпочтении кандидата только удалённой работой -> дисквалификация fit_score <= 4; график в тексте не указан -> не снижать оценку) и НЕ включать проверки зарубежных виз/языкового барьера"
        if lang_norm == "ru"
        else "готовый промпт критериев валидации вакансий ДЛЯ ЗАРУБЕЖНЫХ КОМПАНИЙ И РЕЛОКАЦИИ (на русском языке, с 4 осями): 1) целевой стек, инженерный домен/экосистема/платформа, роли и грейд строго по этому EN-резюме + ЯВНЫЕ исключения чужих доменов даже при совпадении языка программирования (<=4, is_target_stack=false, если ключевая платформа/экосистема/инфраструктура вакансии отсутствует в резюме); 2) формат работы (Global Remote/B2B/EOR не накладывает гео-штрафа и даёт 9-10 ТОЛЬКО при сильном совпадении по Оси 1; гео-залоченный Remote EU/US only или офис без спонсорства -> <=4; релокация с визовой поддержкой в комфортные/дружественные хабы -> 7-9 при совпадении Оси 1); 3) языковой барьер (уровень английского из резюме допустим, Native/C2 или обязательный локальный язык -> <=4); 4) бонус за дружественную/русскоязычную среду (+1..+2 при совпадении Оси 1), без отмены проверки разрешения на работу и релокации"
    )
    profile_user = f"""Язык резюме: {lang_norm.upper()}
ТЕКСТ РЕЗЮМЕ (включая извлечённые ссылки документа в конце):
{resume_excerpt}

Извлеки максимум реальных данных соискателя из текста и ссылок (телефон, email, Telegram, GitHub, LinkedIn, сайт/портфолио, город, уровень английского, текущая компания/должность, зарплатные ожидания, если указаны).
Верни JSON строго следующей структуры (оставляй "" только для полей, которых действительно нет в резюме):
{{
  "resume_title": "короткий заголовок позиции строго из резюме кандидата (без выдуманных технологий)",
  "resume_structured": "подробная структурированная выжимка опыта, стека, доменов, платформ и достижений кандидата для LLM-скоринга вакансий (на языке {lang_norm.upper()})",
  "vacancy_validation_prompt": "{val_prompt_instruction}",
  "resume_short": "краткое 3-5 предложений резюме кандидата",
  "cover_letter_template": "универсальный лаконичный шаблон сопроводительного письма на языке {lang_norm.upper()}",
  "cover_letter_tone": "ТОЛЬКО тон, манера общения и характер акцента в письмах (1 короткое предложение БЕЗ перечисления технологий, стека, доменов и должностей — например: Уверенный, спокойный и лаконичный стиль от первого лица без штампов, с фокусом на практическую пользу для задач команды)",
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
    "location": "",
    "english_level": "",
    "current_employer": "",
    "current_title": "",
    "salary_expectation_rub": "",
    "salary_expectation_usd": ""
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
    raw_val_prompt = str(profile_json.get("vacancy_validation_prompt") or "").strip()
    if raw_val_prompt and not _is_placeholder(raw_val_prompt):
        cfg[f"vacancy_validation_prompt_{lang_norm}"] = raw_val_prompt
    else:
        cfg[f"vacancy_validation_prompt_{lang_norm}"] = llm.build_default_vacancy_validation_prompt(lang_norm, cfg)
    _save_json(cfg_path, cfg)
    yield {"type": "log", "text": f"[LLM 1/5] Профиль сохранён: {profile_json.get('resume_title') or 'OK'}"}

    yield {"type": "stage", "stage": "qa_hr", "label": "Генерация HR-вопросов и анкетного скрининга..."}
    yield {"type": "log", "text": "[LLM 2/5] Проверяем покрытие HR- и организационных вопросов..."}
    qa_data = _load_json(qa_path, {"answers": []})
    existing_answers = qa_data.get("answers", []) if isinstance(qa_data, dict) else []

    qa_sys = (
        "Ты — карьерный агент. Формируешь компактную базу ответов Q&A для откликов на HH, Хабр, GetMatch, LinkedIn и зарубежных ATS. "
        "НИКОГДА не выдумывай зарплату, визовый статус, причины увольнения, готовность к тестовому/ИИ-ботам или срок выхода, если их прямо нет в резюме — для отсутствующих фактов ставь answer=\"\" и needs_review=true. "
        "НИКОГДА не создавай дубль вопроса, ответ на который уже есть в существующей базе (даже на другом языке или другими словами). "
        "Ответы формулируй кратко (1–2 предложения). Отвечай СТРОГО валидным JSON."
    )

    merged_answers = list(existing_answers)
    added_hr = 0
    needs_review_count = sum(1 for a in merged_answers if isinstance(a, dict) and a.get("needs_review"))

    missing_hr_items = _select_missing_hr_checklist_items_with_llm(cfg, merged_answers, lang_norm)
    hr_chunk_size = 9
    hr_chunks = (
        [missing_hr_items[i:i + hr_chunk_size] for i in range(0, len(missing_hr_items), hr_chunk_size)]
        if missing_hr_items
        else []
    )

    if not hr_chunks:
        yield {"type": "log", "text": "[LLM 2/5] Все HR-темы уже покрыты существующей базой Q&A — новых вопросов не требуется"}

    for chunk_idx, chunk in enumerate(hr_chunks, 1):
        existing_text = llm._format_qa_entries_for_dedup(merged_answers, max_kw=5, max_ans_chars=160)
        checklist_text = "\n".join(
            f"- {item['topic']} (ключи: {', '.join(item['keywords'][:5])}; ориентир: {item['hint']})"
            for item in chunk
        )
        qa_hr_user = f"""Язык резюме: {lang_norm.upper()}. Пакет HR {chunk_idx}/{len(hr_chunks)}.
УЖЕ ЕСТЬ В БАЗЕ (НЕ ДУБЛИРУЙ ПО СМЫСЛУ НИ ОДИН ИЗ ЭТИХ ОТВЕТОВ!):
{existing_text}

ЧЕКЛИСТ НЕДОСТАЮЩИХ ТЕМ ЭТОГО ПАКЕТА:
{checklist_text}

РЕЗЮМЕ:
{resume_excerpt[:9000]}

Задача:
1) Создай по 1 элементу ТОЛЬКО для тех пунктов чеклиста выше, которых реально НЕТ в существующей базе (и кроме сугубо РФ-пунктов при EN-резюме поверх RU-базы). Если всё уже покрыто — верни `"items": []`.
2) Если факт точно есть в резюме — заполни краткий answer (1–2 предложения) и needs_review=false. Если нет — answer="" и needs_review=true.
3) Укажи keywords (3–4 узкие фразы RU/EN) и source_questions (1–2 вопроса).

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
            qa_hr_json = _call_onboarding_llm_json(
                cfg,
                qa_sys,
                qa_hr_user,
                max_tokens=2200,
                required_keys=["items"],
                max_attempts=3,
                allow_partial_items=True,
            )
            hr_items = qa_hr_json.get("items") if isinstance(qa_hr_json.get("items"), list) else []
            if hr_items:
                merged_answers, chunk_added, needs_review_count = _merge_qa_items(merged_answers, hr_items, cfg=cfg)
                added_hr += chunk_added
                qa_data["answers"] = merged_answers
                _save_json(qa_path, qa_data)
        except Exception as e:
            yield {"type": "log", "text": f"[Предупреждение HR {chunk_idx}/{len(hr_chunks)}] {e}"}

    yield {"type": "log", "text": f"[LLM 2/5] HR/анкетный блок готов: +{added_hr} вопросов"}

    yield {"type": "stage", "stage": "qa_exp", "label": "Генерация вопросов по стажу и стеку..."}
    yield {"type": "log", "text": "[LLM 3/5] Проверяем пробелы по стажу в годах и ключевому стеку..."}
    exp_target = "3–4" if (lang_norm == "en" and len(merged_answers) >= 15) else "4–5"
    current_topics_text = llm._format_qa_entries_for_dedup(merged_answers, max_kw=5, max_ans_chars=160)

    qa_exp_user = f"""Язык резюме: {lang_norm.upper()}.
УЖЕ СУЩЕСТВУЮЩИЕ ЗАПИСИ В БАЗЕ (СТРОГО НЕ ДУБЛИРУЙ ИХ ПО СМЫСЛУ!):
{current_topics_text}

РЕЗЮМЕ:
{resume_excerpt[:9000]}

Задача: сгенерируй ДО {exp_target} ОТДЕЛЬНЫХ вопросов про стаж в годах ТОЛЬКО по тем ключевым языкам, фреймворкам и базам данных из резюме, для которых в базе выше ЕЩЁ НЕТ ответа о стаже/опыте.
- Если все ключевые технологии кандидата уже покрыты записями выше (на русском или английском) — верни пустой список `{{"items": []}}`!
- Ответ краткий и точный строго по датам/опыту из резюме (1–2 предложения, needs_review=false).
- Укажи keywords (3–4 узких термина без общих слов "опыт"/"работа") и 1–2 source_questions.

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
    added_exp = 0
    try:
        qa_exp_json = _call_onboarding_llm_json(
            cfg,
            qa_sys,
            qa_exp_user,
            max_tokens=1800,
            required_keys=["items"],
            max_attempts=3,
            allow_partial_items=True,
        )
        exp_items = qa_exp_json.get("items") if isinstance(qa_exp_json.get("items"), list) else []
        if exp_items:
            merged_answers, added_exp, needs_review_count = _merge_qa_items(merged_answers, exp_items, cfg=cfg)
            qa_data["answers"] = merged_answers
            _save_json(qa_path, qa_data)
        yield {"type": "log", "text": f"[LLM 3/5] Вопросы по стажу готовы: +{added_exp}"}
    except Exception as e:
        yield {"type": "log", "text": f"[Предупреждение 3/5] {e}"}

    yield {"type": "stage", "stage": "qa_tech", "label": "Генерация проектных и технических вопросов..."}
    yield {"type": "log", "text": "[LLM 4/5] Проверяем пробелы по проектным и техническим вопросам..."}
    tech_target_range = "3–4" if (lang_norm == "en" and len(merged_answers) >= 15) else "4–6"
    current_topics_text = llm._format_qa_entries_for_dedup(merged_answers, max_kw=5, max_ans_chars=160)

    qa_tech_user = f"""Язык резюме: {lang_norm.upper()}.
УЖЕ СУЩЕСТВУЮЩИЕ ЗАПИСИ В БАЗЕ (СТРОГО НЕ ДУБЛИРУЙ ИХ ПО СМЫСЛУ!):
{current_topics_text}

РЕЗЮМЕ:
{resume_excerpt[:9000]}

Задача: сгенерируй ДО {tech_target_range} практических технических и проектных вопросов ТОЛЬКО по темам из резюме, которых ЕЩЁ НЕТ в базе выше:
1) Архитектура, highload, базы данных, интеграции/брокеры, DevOps/CI-CD (с примерами из проектов кандидата).
2) Достижения, роль в команде/менторство и границы стека (строго по фактам резюме).
Если эти темы уже покрыты существующими карточками выше — верни пустой список `{{"items": []}}`!
Ответ формулируй кратко (1–2 предложения, needs_review=false). Для каждого элемента укажи keywords (3–4 узкие фразы RU/EN) и 1–2 source_questions.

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
    added_tech = 0
    try:
        qa_tech_json = _call_onboarding_llm_json(
            cfg,
            qa_sys,
            qa_tech_user,
            max_tokens=2000,
            required_keys=["items"],
            max_attempts=3,
            allow_partial_items=True,
        )
        tech_items = qa_tech_json.get("items") if isinstance(qa_tech_json.get("items"), list) else []
        if tech_items:
            merged_answers, added_tech, needs_review_count = _merge_qa_items(merged_answers, tech_items, cfg=cfg)
            qa_data["answers"] = merged_answers
            _save_json(qa_path, qa_data)
    except Exception as e:
        yield {"type": "log", "text": f"[Предупреждение 4/5] {e}"}

    added_count = added_hr + added_exp + added_tech
    try:
        llm.invalidate_runtime_caches()
    except Exception:
        pass
    yield {"type": "log", "text": f"[LLM 4/5] База Q&A обновлена: добавлено {added_count} (HR +{added_hr}, стаж +{added_exp}, проекты +{added_tech}), всего {len(merged_answers)}, требуют ответа {needs_review_count}"}

    yield {"type": "stage", "stage": "queries", "label": "Подбор ключевых поисковых запросов по вакансиям..."}
    yield {"type": "log", "text": "[LLM 5/5] Подбор ключевых запросов для поиска вакансий..."}
    queries_sys = (
        "Ты формируешь КОРОТКИЕ поисковые запросы (строго 1–2 слова) для агрегаторов вакансий "
        "(HeadHunter, Хабр Карьера, Hirify, LinkedIn). Агрегаторы ищут по логическому И (AND) всех слов в запросе: "
        "длинные фразы из 3–4 слов убивают выдачу и находят 0–2 вакансии. Отвечай СТРОГО валидным JSON."
    )
    queries_user = f"""Язык резюме: {lang_norm.upper()}.
Должность кандидата: {profile_json.get("resume_title", "")}
Резюме:
{resume_excerpt[:5000]}

Сгенерируй 4–6 КОРОТКИХ непересекающихся поисковых запросов для агрегаторов (каждый запрос запускает ОТДЕЛЬНЫЙ поиск).
Фильтровать по грейду, домену и точному стеку будет отдельный LLM-скоринг — задача поискового запроса дать ШИРОКУЮ релевантную выдачу!

ЖЁСТКИЕ ПРАВИЛА (НАРУШЕНИЕ ЗАПРЕЩЕНО):
1) ДЛИНА КАЖДОГО ЗАПРОСА — СТРОГО 1 СЛОВО (предпочтительно) или МАКСИМУМ 2 СЛОВА. ЗАПРЕЩЕНЫ фразы из 3 и более слов!
2) Подбирай запросы СТРОГО по реальным технологиям, языкам и платформам из резюме кандидата (не добавляй чужие языки и домены).
3) ДЛЯ RU-ПЛОЩАДОК (`search_queries`, `target_query` — HH, Хабр, Hirify):
   - Для основных языков/технологий используй ОДНО слово (`"Java"`, `"Kotlin"`, `"Python"`, `"Go"`, `"LLM"`, `"Swift"`).
   - Используй 2 слова ТОЛЬКО если одно слово слишком широкое или это составное название платформы/направления (`"Unreal Engine"`, `"Spring AI"`, `"AI Backend"`, `"Data Engineer"`, `"Embedded Linux"`, `"Gameplay Programmer"`).
4) ДЛЯ LINKEDIN (`linkedin_queries`):
   - Используй 1–2 слова на английском (`"Java Developer"`, `"Kotlin Developer"`, `"LLM Engineer"`, `"Unreal Engine"`, `"Gameplay Programmer"`, `"Python Developer"`). Никогда 3+ слова!
5) НЕ СКЛЕИВАЙ разные технологии в один запрос и НЕ ПОВТОРЯЙ одно и то же базовое слово в 3+ запросах!
   - ❌ ПЛОХО (находят 0–2 вакансии): "Java Kotlin Backend", "Java Backend FinTech", "Java Spring Boot микросервисы", "Java разработчик highload", "Senior Java Backend Engineer", "Java Developer Kubernetes AWS", "Senior Unreal Engine C++ Multiplayer".
   - ✅ ХОРОШО:
     * для бэкенд/AI-резюме -> `search_queries`: ["Java", "Kotlin", "LLM", "AI Backend", "Spring AI"], `linkedin_queries`: ["Java Developer", "Kotlin Developer", "LLM Engineer", "AI Backend"];
     * для GameDev/Unreal-резюме -> `search_queries`: ["Unreal Engine", "Gameplay Programmer", "UE5"], `linkedin_queries`: ["Unreal Engine", "Unreal Engine Developer", "Gameplay Programmer"];
     * для Python/ML-резюме -> `search_queries`: ["Python", "ML Engineer", "LLM"], `linkedin_queries`: ["Python Developer", "ML Engineer", "AI Engineer"].
6) КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО добавлять в запросы грейды ("Senior", "Middle", "Junior", "Lead"), слова-свойства ("highload", "FinTech", "микросервисы", "microservices", "разработчик", "AWS", "Kubernetes" рядом с языком).

Верни JSON:
{{
  "target_query": "<главный 1-словный (или 2-словный для составной платформы) запрос для HH строго по резюме>",
  "search_queries": ["<1-2 слова>", "<1-2 слова>", "<1-2 слова>"],
  "linkedin_queries": ["<1-2 EN words>", "<1-2 EN words>", "<1-2 EN words>"],
  "city": "город из резюме или пустая строка",
  "only_remote": false
}}"""
    try:
        q_json = _call_onboarding_llm_json(cfg, queries_sys, queries_user, max_tokens=800)
    except Exception:
        q_json = {}

    ru_queries = _dedupe_short_queries(q_json.get("search_queries") or [], limit=8)
    en_queries = _dedupe_short_queries(q_json.get("linkedin_queries") or [], limit=8)
    raw_target_q = str(q_json.get("target_query") or "").strip()

    compaction_issues = _queries_need_compaction(ru_queries, en_queries, raw_target_q)
    if compaction_issues:
        yield {"type": "log", "text": f"[LLM 5/5] Запросы слишком узкие ({'; '.join(compaction_issues)}) — сокращаем до 1–2 слов..."}
        repair_user = f"""Предыдущий список поисковых запросов нарушил ограничения длины/уникальности ({'; '.join(compaction_issues)}):
{json.dumps({"target_query": raw_target_q, "search_queries": ru_queries, "linkedin_queries": en_queries}, ensure_ascii=False)}

ИСПРАВЬ запросы строго по правилам:
1) КАЖДЫЙ элемент в `target_query`, `search_queries` и `linkedin_queries` ДОЛЖЕН содержать СТРОГО 1 или МАКСИМУМ 2 слова (НИ ОДНОЙ фразы из 3+ слов!).
2) Убери грейды ("Senior", "Middle", "Lead") и сужающие слова ("FinTech", "highload", "микросервисы", "microservices", "разработчик", "Kubernetes", "AWS").
3) Разбей склеенные технологии на отдельные короткие запросы и убери повторы одного и того же первого слова в 3+ запросах (один запрос по базовому языку уже покрывает все вакансии этого языка).
4) Оставь только технологии из исходного резюме кандидата (не выдумывай чужой стек).

Верни ТОЛЬКО исправленный JSON с ключами "target_query", "search_queries", "linkedin_queries"."""
        try:
            repaired_json = _call_onboarding_llm_json(cfg, queries_sys, repair_user, max_tokens=600)
            rep_ru = _dedupe_short_queries(repaired_json.get("search_queries") or [], limit=8)
            rep_en = _dedupe_short_queries(repaired_json.get("linkedin_queries") or [], limit=8)
            rep_target = str(repaired_json.get("target_query") or "").strip()
            if rep_ru:
                ru_queries = rep_ru
            if rep_en:
                en_queries = rep_en
            if rep_target:
                raw_target_q = rep_target
        except Exception as e_rep:
            yield {"type": "log", "text": f"[Предупреждение 5/5] Не удалось сократить запросы: {e_rep}"}

    if lang_norm == "ru" or not cfg.get("search_queries"):
        if ru_queries:
            cfg["search_queries"] = ru_queries
        if raw_target_q:
            cfg["target_query"] = raw_target_q
        elif ru_queries:
            cfg["target_query"] = ru_queries[0]
    if en_queries:
        li_cfg = cfg.setdefault("linkedin", {})
        if isinstance(li_cfg, dict):
            li_cfg["search_queries"] = en_queries
    if q_json.get("city") and _is_placeholder(cfg.get("city")):
        cfg["city"] = str(q_json["city"]).strip()
    if isinstance(q_json.get("only_remote"), bool):
        cfg["only_remote"] = q_json["only_remote"]

    _save_json(cfg_path, cfg)
    yield {"type": "log", "text": f"[LLM 5/5] Готово! Поисковые запросы: {', '.join(cfg.get('search_queries', [])[:6])}"}

    yield {
        "type": "result",
        "progress": 100,
        "label": "Поиск нейросетей завершён",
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


def _queries_need_compaction(
    ru_queries: List[str],
    en_queries: List[str],
    target_query: str = "",
) -> List[str]:
    """
    Чисто структурная проверка сгенерированных поисковых запросов (без семантических эвристик):
    выявляет фразы длиннее 2 слов и дублирование одного и того же первого слова в >= 3 запросах,
    которые убивают выдачу агрегаторов (поиск работает по логическому AND).
    """
    issues: List[str] = []
    too_long = [
        q for q in ([target_query] + list(ru_queries) + list(en_queries))
        if q and len(q.split()) > 2
    ]
    if too_long:
        issues.append(f"фразы длиннее 2 слов: {', '.join(too_long[:6])}")

    for label, qlist in (("search_queries", ru_queries), ("linkedin_queries", en_queries)):
        first_word_counts: Dict[str, int] = {}
        for q in qlist:
            parts = [p.lower() for p in q.split() if p.strip()]
            if parts:
                first_word_counts[parts[0]] = first_word_counts.get(parts[0], 0) + 1
        repeated = [w for w, cnt in first_word_counts.items() if cnt >= 3]
        if repeated:
            issues.append(f"повтор базового слова в {label}: {', '.join(repeated)}")
    return issues


def _dedupe_short_queries(items: List[str], limit: int = 8) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        s = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not s:
            continue
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= limit:
            break
    return out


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
    try:
        llm.invalidate_runtime_caches()
    except Exception:
        pass
    return {"status": "ok", "search_queries": cleaned_queries, "target_query": cfg.get("target_query", "")}


def save_resume_summary_edits(data_dir: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Сохраняет ручные правки профиля резюме в config.json и синхронизирует общие поля с qa_answers.json."""
    ensure_local_workspace_initialized(data_dir)
    cfg_path = data_dir / "config.json"
    qa_path = data_dir / "qa_answers.json"
    cfg = _load_json(cfg_path, {})
    qa_data = _load_json(qa_path, {"answers": []})
    qa_changed = False

    if "resume_title" in payload and payload["resume_title"] is not None:
        new_title = str(payload["resume_title"]).strip()
        titles = cfg.setdefault("resume_titles", {})
        if not isinstance(titles, dict):
            titles = {}
            cfg["resume_titles"] = titles
        if titles.get("ru") or not titles.get("en"):
            titles["ru"] = new_title
        else:
            titles["en"] = new_title

    if isinstance(payload.get("resume_titles"), dict):
        titles = cfg.setdefault("resume_titles", {})
        if not isinstance(titles, dict):
            titles = {}
            cfg["resume_titles"] = titles
        for lang_k in ("ru", "en"):
            if lang_k in payload["resume_titles"] and payload["resume_titles"][lang_k] is not None:
                titles[lang_k] = str(payload["resume_titles"][lang_k]).strip()

    if "target_query" in payload and payload["target_query"] is not None:
        cfg["target_query"] = str(payload["target_query"]).strip()

    if "search_queries" in payload and isinstance(payload["search_queries"], list):
        cfg["search_queries"] = [str(q).strip() for q in payload["search_queries"] if str(q).strip()]

    if "linkedin_queries" in payload and isinstance(payload["linkedin_queries"], list):
        li_cfg = cfg.setdefault("linkedin", {})
        if not isinstance(li_cfg, dict):
            li_cfg = {}
            cfg["linkedin"] = li_cfg
        li_cfg["search_queries"] = [str(q).strip() for q in payload["linkedin_queries"] if str(q).strip()]

    if "city" in payload and payload["city"] is not None:
        cfg["city"] = str(payload["city"]).strip()

    if "only_remote" in payload and payload["only_remote"] is not None:
        cfg["only_remote"] = bool(payload["only_remote"])

    if "min_fit_score" in payload and payload["min_fit_score"] is not None:
        try:
            score_val = int(payload["min_fit_score"])
            cfg["min_fit_score"] = max(1, min(10, score_val))
        except (TypeError, ValueError):
            pass

    if "cover_letter_tone" in payload and payload["cover_letter_tone"] is not None:
        cfg["cover_letter_tone"] = str(payload["cover_letter_tone"]).strip()

    if isinstance(payload.get("cover_letters"), dict):
        letters = cfg.setdefault("cover_letters", {})
        if not isinstance(letters, dict):
            letters = {}
            cfg["cover_letters"] = letters
        for lang_k in ("ru", "en"):
            if lang_k in payload["cover_letters"] and payload["cover_letters"][lang_k] is not None:
                letters[lang_k] = str(payload["cover_letters"][lang_k]).strip()

    if "resume_structured_ru" in payload and payload["resume_structured_ru"] is not None:
        cfg["resume_structured_ru"] = str(payload["resume_structured_ru"]).strip()

    if "resume_structured_en" in payload and payload["resume_structured_en"] is not None:
        cfg["resume_structured_en"] = str(payload["resume_structured_en"]).strip()

    if "vacancy_validation_prompt_ru" in payload and payload["vacancy_validation_prompt_ru"] is not None:
        cfg["vacancy_validation_prompt_ru"] = str(payload["vacancy_validation_prompt_ru"]).strip()

    if "vacancy_validation_prompt_en" in payload and payload["vacancy_validation_prompt_en"] is not None:
        cfg["vacancy_validation_prompt_en"] = str(payload["vacancy_validation_prompt_en"]).strip()

    if isinstance(payload.get("candidate"), dict):
        cand = cfg.setdefault("candidate", {})
        if not isinstance(cand, dict):
            cand = {}
            cfg["candidate"] = cand
        for k, raw_val in payload["candidate"].items():
            if raw_val is None:
                continue
            val = str(raw_val).strip()
            if val:
                cand[k] = val
            else:
                cand.pop(k, None)
            if k == "city_ru" and val:
                cfg["city"] = val
            if _sync_candidate_field_to_qa(qa_data, k, val):
                qa_changed = True

    _save_json(cfg_path, cfg)
    if qa_changed:
        _save_json(qa_path, qa_data)

    try:
        llm.invalidate_runtime_caches()
    except Exception:
        pass

    return get_resume_summary(data_dir)
