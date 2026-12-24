#!/usr/bin/env python3
"""
HH Job Agent Studio - Backend Server
FastAPI + WebSocket server for managing the job agent pipeline,
streaming live logs, reordering stages, executing single stages,
and handling logins safely.
"""

import os
import sys
import json
import csv
import time
import re
import asyncio
import signal
import subprocess
import gc
import plistlib
import shutil
import tempfile
import secrets
import shlex
import argparse
import inspect
import socket
from urllib.parse import urlparse, parse_qs
from typing import List, Optional, Dict, Any
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from pydantic import BaseModel
from core.logger import _matches_url, update_application_log
from core.llm import ensure_vacancy_in_cover_letter
from core import browser_resilience
from core import db

PROJECT_DIR = Path(__file__).resolve().parent
os.chdir(PROJECT_DIR)
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _win_no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _resolve_git_executable() -> str:
    found = shutil.which("git")
    if found:
        return found
    if sys.platform == "win32":
        for cand in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
        ):
            if os.path.exists(cand):
                return cand
    return "git"


def _resolve_npm_executable() -> str:
    found = shutil.which("npm")
    if found:
        return found
    if sys.platform == "win32":
        return shutil.which("npm.cmd") or "npm.cmd"
    return "npm"

def _resolve_python_executable(project_dir: Path) -> str:
    """Возвращает путь к Python из .venv для текущей ОС или sys.executable."""
    candidates = (
        [project_dir / ".venv" / "Scripts" / "python.exe", project_dir / ".venv" / "Scripts" / "python"]
        if sys.platform == "win32"
        else [project_dir / ".venv" / "bin" / "python3", project_dir / ".venv" / "bin" / "python"]
    )
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return sys.executable

PYTHON_EXEC = _resolve_python_executable(PROJECT_DIR)
EXECUTION_LOG_PATH = PROJECT_DIR / "pipeline_execution.log"
LAUNCH_LOG_PATH = PROJECT_DIR / "app_launch.log"


def _get_git_head_sha(project_dir: Path = PROJECT_DIR) -> str:
    """Возвращает текущий SHA коммита git (или пустую строку, если это не git-репозиторий)."""
    if not (project_dir / ".git").exists():
        return ""
    try:
        res = subprocess.run(
            [_resolve_git_executable(), "rev-parse", "HEAD"],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=_win_no_window_flags(),
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def _read_agent_version(project_dir: Path) -> str:
    """Читает SemVer-версию установленного агента из VERSION (фолбэк: frontend/package.json)."""
    vf = project_dir / "VERSION"
    if vf.exists():
        try:
            v = vf.read_text(encoding="utf-8").strip()
            if v:
                return v
        except Exception:
            pass
    pkg = project_dir / "frontend" / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            v = str(data.get("version") or "").strip()
            if v:
                return v
        except Exception:
            pass
    return "0.0.0"


SERVER_BOOT_COMMIT = _get_git_head_sha(PROJECT_DIR)
AGENT_VERSION = _read_agent_version(PROJECT_DIR)
BRIDGE_TOKEN_PATH = PROJECT_DIR / ".bridge_token"
SERVER_START_TIME = time.time()

def _load_or_create_bridge_token() -> str:
    """Загружает или создаёт постоянный токен сопряжения для внешних веб-клиентов (Vercel)."""
    env_token = os.environ.get("JOB_AGENT_BRIDGE_TOKEN", "").strip()
    if env_token:
        return env_token
    if BRIDGE_TOKEN_PATH.exists():
        try:
            saved = BRIDGE_TOKEN_PATH.read_text(encoding="utf-8").strip()
            if saved:
                return saved
        except Exception:
            pass
    token = secrets.token_urlsafe(24)
    try:
        BRIDGE_TOKEN_PATH.write_text(token, encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(BRIDGE_TOKEN_PATH, 0o600)
    except Exception:
        pass
    return token

BRIDGE_TOKEN = _load_or_create_bridge_token()

def _is_local_origin(origin: str) -> bool:
    if not origin:
        return True
    try:
        host = (urlparse(origin).hostname or "").lower()
        return host in ("localhost", "127.0.0.1", "::1")
    except Exception:
        return False

def _is_loopback_client(client_host: str) -> bool:
    host = (client_host or "").strip().lower()
    if host.startswith("::ffff:"):
        host = host[7:]
    return host in ("", "127.0.0.1", "::1", "localhost", "testclient")

def _requires_bridge_token(origin: str, client_host: str) -> bool:
    if os.environ.get("JOB_AGENT_REQUIRE_TOKEN") == "1":
        return True
    if origin and not _is_local_origin(origin):
        return True
    if not _is_loopback_client(client_host):
        return True
    return False

def _get_lan_ip() -> str:
    """Определяет локальный IP-адрес компьютера в Wi-Fi / LAN без отправки трафика."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"

def _get_configured_allowed_origins() -> List[str]:
    origins = [
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    ]
    env_origins = os.environ.get("JOB_AGENT_ALLOWED_ORIGINS", "")
    for item in env_origins.split(","):
        cleaned = item.strip().rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)
    cfg_path = PROJECT_DIR / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            for item in cfg.get("allowed_origins", []) or []:
                cleaned = str(item).strip().rstrip("/")
                if cleaned and cleaned not in origins:
                    origins.append(cleaned)
        except Exception:
            pass
    return origins

NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0"
}

STAGES_CONFIG: Dict[str, Dict[str, Any]] = {
    "hh_chats": {
        "id": "hh_chats",
        "name": "Чаты HeadHunter (hh.ru)",
        "platform": "HeadHunter",
        "description": "Проверка входящих диалогов, отказов и ответов рекрутерам через LLM",
        "command": [PYTHON_EXEC, "-u", "agents/hh_messages.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/login.py", "--headful"],
        "enabled": True,
        "period": "3",
        "icon": "MessageSquare",
        "color": "#f43f5e"
    },
    "hh": {
        "id": "hh",
        "name": "HeadHunter (hh.ru)",
        "platform": "HeadHunter",
        "description": "Поиск вакансий и отправка резюме с сопроводительными письмами",
        "command": [PYTHON_EXEC, "-u", "agents/search_and_apply.py", "--no-retry", "--no-chats"],
        "login_command": [PYTHON_EXEC, "-u", "auth/login.py", "--headful"],
        "enabled": True,
        "period": "3",
        "icon": "Briefcase",
        "color": "#ef4444"
    },
    "habr": {
        "id": "habr",
        "name": "Хабр Карьера",
        "platform": "Habr Career",
        "description": "Поиск и авто-отклики на career.habr.com",
        "command": [PYTHON_EXEC, "-u", "agents/habr_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/habr_login.py", "--headful"],
        "enabled": True,
        "period": "7",
        "icon": "Code2",
        "color": "#3b82f6"
    },
    "getmatch": {
        "id": "getmatch",
        "name": "GetMatch",
        "platform": "GetMatch",
        "description": "Поиск и авто-отклики на платформе GetMatch",
        "command": [PYTHON_EXEC, "-u", "agents/getmatch_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/getmatch_login.py", "--headful"],
        "enabled": True,
        "period": "7",
        "icon": "Layers",
        "color": "#10b981"
    },
    "hirify": {
        "id": "hirify",
        "name": "Hirify.me",
        "platform": "Hirify",
        "description": "Сбор свежих IT-вакансий и контактов с Hirify.me в очередь отложенных сообщений",
        "command": [PYTHON_EXEC, "-u", "agents/hirify_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/hirify_login.py", "--headful"],
        "enabled": True,
        "period": "1",
        "icon": "Zap",
        "color": "#f59e0b"
    },
    "telegram": {
        "id": "telegram",
        "name": "Telegram каналы",
        "platform": "Telegram",
        "description": "Парсинг каналов вакансий и отправка откликов",
        "command": [PYTHON_EXEC, "-u", "agents/telegram_job_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/telegram_login.py", "--headful"],
        "enabled": True,
        "period": "3",
        "icon": "Send",
        "color": "#06b6d4"
    },
    "gmail": {
        "id": "gmail",
        "name": "Gmail Inbox",
        "platform": "Gmail",
        "description": "Проверка отказов, приглашений и новых сообщений от рекрутеров",
        "command": [PYTHON_EXEC, "-u", "agents/gmail_inbox_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/gmail_login.py", "--headful"],
        "enabled": True,
        "period": "all",
        "icon": "Mail",
        "color": "#ea580c"
    },
    "linkedin": {
        "id": "linkedin",
        "name": "LinkedIn (Easy Apply)",
        "platform": "LinkedIn",
        "description": "Поиск вакансий и автозаполнение нативных форм Easy Apply",
        "command": [PYTHON_EXEC, "-u", "agents/linkedin_agent.py"],
        "login_command": [PYTHON_EXEC, "-u", "auth/linkedin_login.py", "--headful"],
        "enabled": True,
        "period": "1",
        "icon": "Globe",
        "color": "#0284c7"
    },
    "deferred": {
        "id": "deferred",
        "name": "Отложенные сообщения",
        "platform": "Multichannel",
        "description": "Пакетная отправка накопленных сообщений (Telegram, Gmail, сторонние сайты ATS)",
        "command": [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "all"],
        "login_command": None,
        "enabled": False,
        "is_manual_only": True,
        "period": "all",
        "icon": "Clock",
        "color": "#8b5cf6",
        "substages": [
            {
                "id": "deferred_telegram",
                "substage_id": "telegram",
                "name": "Отправка в Telegram",
                "channel_type": "telegram",
                "icon": "Send",
                "enabled": True,
                "description": "Рассылка персональных сообщений и резюме по найденным Telegram-контактам"
            },
            {
                "id": "deferred_email",
                "substage_id": "email",
                "name": "Отправка в Gmail",
                "channel_type": "email",
                "icon": "Mail",
                "enabled": True,
                "description": "Рассылка писем с PDF-резюме по найденным адресам электронной почты"
            },
            {
                "id": "deferred_ats",
                "substage_id": "ats",
                "name": "Сторонние сайты (ATS)",
                "channel_type": "ats",
                "icon": "Globe",
                "enabled": True,
                "description": "Автоматический переход и заполнение форм на карьерных сайтах компаний"
            },
            {
                "id": "deferred_failed",
                "substage_id": "failed",
                "name": "Неуспешные отклики",
                "channel_type": "failed",
                "icon": "RotateCcw",
                "enabled": True,
                "description": "Повторная отправка и диагностика неуспешных откликов"
            }
        ]
    },
    "deferred_telegram": {
        "id": "deferred_telegram",
        "name": "Отложенные: Отправка в Telegram",
        "platform": "Telegram",
        "description": "Рассылка накопленных персональных сообщений и резюме в Telegram",
        "command": [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "telegram"],
        "login_command": [PYTHON_EXEC, "-u", "auth/telegram_login.py", "--headful"],
        "enabled": True,
        "is_substage": True,
        "parent_stage_id": "deferred",
        "icon": "Send",
        "color": "#06b6d4"
    },
    "deferred_email": {
        "id": "deferred_email",
        "name": "Отложенные: Отправка в Gmail",
        "platform": "Gmail",
        "description": "Рассылка накопленных писем с PDF-резюме по найденным адресам электронной почты",
        "command": [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "email"],
        "login_command": [PYTHON_EXEC, "-u", "auth/gmail_login.py", "--headful"],
        "enabled": True,
        "is_substage": True,
        "parent_stage_id": "deferred",
        "icon": "Mail",
        "color": "#f43f5e"
    },
    "deferred_ats": {
        "id": "deferred_ats",
        "name": "Отложенные: Сторонние сайты (ATS)",
        "platform": "ATS",
        "description": "Подача резюме на накопленных сторонних карьерных сайтах компаний",
        "command": [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "ats"],
        "login_command": None,
        "enabled": True,
        "is_substage": True,
        "parent_stage_id": "deferred",
        "icon": "Globe",
        "color": "#3b82f6"
    },
    "deferred_failed": {
        "id": "deferred_failed",
        "name": "Отложенные: Неуспешные отклики",
        "platform": "Smart Retry",
        "description": "Повторная отправка неуспешных откликов из очереди",
        "command": [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "failed"],
        "login_command": None,
        "enabled": True,
        "is_substage": True,
        "parent_stage_id": "deferred",
        "icon": "RotateCcw",
        "color": "#a855f7"
    }
}

DEFAULT_STAGE_ORDER = [
    "hh_chats", "hh", "habr", "getmatch", "hirify", "telegram", "gmail", "linkedin"
]

def _data_dir() -> Path:
    return Path(db.DATA_DIR)


def _data_path(filename: str) -> Path:
    return db.get_data_path(filename)


def _sync_profile_paths() -> None:
    """Обновляет пути конфига и кастомных этапов после переключения активного профиля."""
    global CUSTOM_STAGES_PATH, STAGES_ORDER_PATH, STAGES_SETTINGS_PATH
    CUSTOM_STAGES_PATH = _data_path("custom_stages.json")
    STAGES_ORDER_PATH = _data_path("stages_order.json")
    STAGES_SETTINGS_PATH = _data_path("stages_settings.json")


CUSTOM_STAGES_PATH = _data_path("custom_stages.json")
STAGES_ORDER_PATH = _data_path("stages_order.json")
STAGES_SETTINGS_PATH = _data_path("stages_settings.json")

def cleanup_browser_processes():
    """Безопасно очищает ТОЛЬКО устаревшие файлы блокировок браузеров от завершившихся процессов."""
    for p in PROJECT_DIR.glob("*browser_data"):
        lock_f = p / "SingletonLock"
        if lock_f.is_symlink():
            try:
                target = os.readlink(str(lock_f))
                parts = target.split("-")
                if len(parts) >= 2 and parts[-1].isdigit() and sys.platform != "win32":
                    pid = int(parts[-1])
                    os.kill(pid, 0)
                    continue
            except OSError:
                pass
        for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
            f = p / fname
            if f.exists() or f.is_symlink():
                try:
                    f.unlink()
                except Exception:
                    pass

def _read_bundle_short_version(bundle_path: Path) -> Optional[str]:
    """Читает CFBundleShortVersionString из Info.plist приложения или клона macOS."""
    plist_path = bundle_path / "Contents" / "Info.plist"
    if not plist_path.exists():
        return None
    try:
        with open(plist_path, "rb") as f:
            data = plistlib.load(f)
        ver = data.get("CFBundleShortVersionString")
        return str(ver) if ver else None
    except Exception:
        return None


def _is_google_chrome_running() -> bool:
    """Проверяет, запущен ли системный Google Chrome."""
    if sys.platform == "win32":
        return False
    try:
        res = subprocess.run(
            ["pgrep", "-x", "Google Chrome"],
            capture_output=True,
            timeout=3,
        )
        return res.returncode == 0
    except Exception:
        return True


def cleanup_chrome_code_sign_clones(
    clone_root: Optional[Path] = None,
    chrome_app_path: Path = Path("/Applications/Google Chrome.app"),
    min_age_seconds: int = 120,
) -> int:
    """
    Удаляет накопленные временные APFS-клоны Google Chrome (com.google.Chrome.code_sign_clone).
    Всегда удаляет клоны от устаревших версий Chrome; для текущей версии при запущенном Chrome
    сохраняет самый свежий клон и любые клоны моложе min_age_seconds.
    """
    if sys.platform != "darwin" and clone_root is None:
        return 0

    if clone_root is None:
        clone_root = Path(tempfile.gettempdir()).parent / "X" / "com.google.Chrome.code_sign_clone"

    if not clone_root.exists() or not clone_root.is_dir():
        return 0

    current_version = _read_bundle_short_version(chrome_app_path)
    chrome_running = _is_google_chrome_running()
    now = time.time()

    entries = [p for p in clone_root.iterdir() if p.is_dir() and p.name.startswith("code_sign_clone.")]
    if not entries:
        return 0

    keep_path: Optional[Path] = None
    if chrome_running and current_version:
        current_entries = []
        for entry in entries:
            ver = _read_bundle_short_version(entry / "Google Chrome.app.bundle")
            if ver == current_version:
                try:
                    current_entries.append((entry.stat().st_mtime, entry))
                except OSError:
                    pass
        if current_entries:
            current_entries.sort(key=lambda item: item[0], reverse=True)
            keep_path = current_entries[0][1]

    removed = 0
    for entry in entries:
        if keep_path is not None and entry == keep_path:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue

        ver = _read_bundle_short_version(entry / "Google Chrome.app.bundle")
        is_old_version = bool(current_version and ver and ver != current_version)
        if not is_old_version and (now - mtime) < min_age_seconds:
            continue

        try:
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                removed += 1
        except Exception:
            pass

    return removed

def release_all_system_resources():
    """
    Полное освобождение системных ресурсов при выходе/завершении работы:
    1. Принудительно завершает процессы браузеров Chromium/Playwright, привязанные к профилям проекта.
    2. Очищает все файлы блокировок SingletonLock, SingletonCookie, SingletonSocket.
    3. Выгружает все локальные модели нейросетей из оперативной / видеопамяти (lms unload --all).
    4. Останавливает локальный сервер инференса LM Studio (lms server stop).
    5. Запускает сборщик мусора Python (gc.collect()).
    """
    for p in PROJECT_DIR.glob("*browser_data"):
        lock_f = p / "SingletonLock"
        if lock_f.is_symlink():
            try:
                target = os.readlink(str(lock_f))
                parts = target.split("-")
                if len(parts) >= 2 and parts[-1].isdigit():
                    pid = int(parts[-1])
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
            except Exception:
                pass
        for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
            f = p / fname
            if f.exists() or f.is_symlink():
                try:
                    f.unlink()
                except Exception:
                    pass

    try:
        from core import check_llm_status
        lms_bin = check_llm_status.LMS_BIN
    except Exception:
        lms_bin = os.path.expanduser("~/.lmstudio/bin/lms.exe" if sys.platform == "win32" else "~/.lmstudio/bin/lms")
    if lms_bin and os.path.exists(lms_bin):
        win_flags = _win_no_window_flags()
        try:
            subprocess.run(
                [lms_bin, "unload", "--all"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=win_flags,
            )
        except Exception:
            pass
        try:
            res = subprocess.run(
                [lms_bin, "ps", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=win_flags,
            )
            if res.returncode == 0 and res.stdout.strip():
                items = json.loads(res.stdout)
                for item in items:
                    mid = item.get("identifier") or item.get("modelKey")
                    if mid:
                        subprocess.run(
                            [lms_bin, "unload", str(mid)],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=10,
                            creationflags=win_flags,
                        )
        except Exception:
            pass
        try:
            subprocess.run(
                [lms_bin, "server", "stop"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=win_flags,
            )
        except Exception:
            pass

    try:
        removed_clones = cleanup_chrome_code_sign_clones()
        if removed_clones:
            print(f"Очищено временных клонов Google Chrome: {removed_clones}")
    except Exception:
        pass

    gc.collect()

def load_json_file(file_path: Path, default=None):
    if default is None:
        default = []
    if not file_path.exists():
        return default
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json_file(file_path: Path, data: Any):
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения {file_path}: {e}")

def apply_saved_stages_settings():
    """Применяет сохраненные пользовательские настройки (enabled, period, substages) для всех этапов."""
    settings = load_json_file(STAGES_SETTINGS_PATH, {})
    if isinstance(settings, dict):
        for sid, s_set in settings.items():
            if sid in STAGES_CONFIG and isinstance(s_set, dict):
                if "enabled" in s_set:
                    STAGES_CONFIG[sid]["enabled"] = s_set["enabled"]
                if "period" in s_set:
                    STAGES_CONFIG[sid]["period"] = str(s_set["period"])
                if "substages" in s_set and isinstance(s_set["substages"], list):
                    clean_subs = [s for s in s_set["substages"] if s.get("id") != "telegram_ats" and s.get("channel_type") != "ats"] if sid == "telegram" else s_set["substages"]
                    STAGES_CONFIG[sid]["substages"] = clean_subs
                    if sid == "telegram":
                        for sub in clean_subs:
                            sub_id = sub.get("id")
                            target = sub.get("channel_target") or sub.get("substage_id") or sub_id
                            if sub_id:
                                STAGES_CONFIG[sub_id] = {
                                    "id": sub_id,
                                    "name": f"Telegram: {sub.get('name', sub_id)}",
                                    "platform": "Telegram",
                                    "description": sub.get("description") or f"Поиск вакансий в канале {sub.get('name', sub_id)}",
                                    "command": [PYTHON_EXEC, "-u", "agents/telegram_job_agent.py", "--channel", target],
                                    "login_command": [PYTHON_EXEC, "-u", "auth/telegram_login.py", "--headful"],
                                    "enabled": sub.get("enabled", True),
                                    "is_substage": True,
                                    "parent_stage_id": "telegram",
                                    "icon": "Send",
                                    "color": "#06b6d4"
                                }
                    elif sid == "deferred":
                        if not any((s.get("channel_type") == "failed" or s.get("id") == "deferred_failed") for s in clean_subs):
                            clean_subs = list(clean_subs) + [{
                                "id": "deferred_failed",
                                "substage_id": "failed",
                                "name": "Неуспешные отклики",
                                "channel_type": "failed",
                                "icon": "RotateCcw",
                                "enabled": True,
                                "description": "Повторная отправка и диагностика неуспешных откликов"
                            }]
                            STAGES_CONFIG[sid]["substages"] = clean_subs
                        for sub in clean_subs:
                            sub_id = sub.get("id")
                            target = (sub.get("substage_id") or sub.get("channel_type") or "").lower().replace("deferred_", "")
                            if sub_id:
                                if target == "failed" or sub.get("channel_type") == "failed":
                                    cmd = [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "failed"]
                                    l_cmd = None
                                    plat = "Smart Retry"
                                    ic = "RotateCcw"
                                    col = "#a855f7"
                                elif target == "ats" or sub.get("channel_type") == "ats":
                                    cmd = [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "ats"]
                                    l_cmd = None
                                    plat = "ATS"
                                    ic = "Globe"
                                    col = "#3b82f6"
                                elif target == "email" or sub.get("channel_type") == "email":
                                    cmd = [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "email"]
                                    l_cmd = [PYTHON_EXEC, "-u", "auth/gmail_login.py", "--headful"]
                                    plat = "Gmail"
                                    ic = "Mail"
                                    col = "#f43f5e"
                                else:
                                    cmd = [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", "telegram"]
                                    l_cmd = [PYTHON_EXEC, "-u", "auth/telegram_login.py", "--headful"]
                                    plat = "Telegram"
                                    ic = "Send"
                                    col = "#06b6d4"
                                STAGES_CONFIG[sub_id] = {
                                    "id": sub_id,
                                    "name": sub.get("name", sub_id),
                                    "platform": plat,
                                    "description": sub.get("description", ""),
                                    "command": cmd,
                                    "login_command": l_cmd,
                                    "enabled": sub.get("enabled", True),
                                    "is_substage": True,
                                    "parent_stage_id": "deferred",
                                    "icon": ic,
                                    "color": col
                                }
                else:
                    if "substages" in STAGES_CONFIG[sid]:
                        del STAGES_CONFIG[sid]["substages"]

apply_saved_stages_settings()

def load_custom_stages() -> List[Dict[str, Any]]:
    return load_json_file(CUSTOM_STAGES_PATH, [])

def register_custom_stage(stage_dict: Dict[str, Any]):
    stage_id = stage_dict["id"]
    raw_url = stage_dict.get("url", "")
    name = stage_dict.get("name") or raw_url
    STAGES_CONFIG[stage_id] = {
        "id": stage_id,
        "name": name,
        "platform": stage_dict.get("platform", "Прямой URL"),
        "description": stage_dict.get("description", f"Прямой отклик по ссылке {raw_url}"),
        "command": [PYTHON_EXEC, "-u", "agents/custom_url_agent.py", "--url", raw_url],
        "login_command": None,
        "enabled": stage_dict.get("enabled", True),
        "period": stage_dict.get("period", "all"),
        "is_custom": True,
        "url": raw_url,
        "icon": "Globe",
        "color": "#06b6d4"
    }

EMOJI_PATTERN = re.compile(
    r"["
    r"\U00010000-\U0010ffff"
    r"\u200d\ufe0e\ufe0f"
    r"\u2300-\u23ff"
    r"\u2460-\u24ff"
    r"\u25a0-\u25ff"
    r"\u2600-\u27bf"
    r"\u2b00-\u2bff"
    r"]+",
    flags=re.UNICODE
)

def strip_emojis(text: str) -> str:
    if not text:
        return ""
    clean = EMOJI_PATTERN.sub("", text)
    clean = re.sub(r" +", " ", clean).strip()
    return clean

def is_separator_line(text: str) -> bool:
    if not text:
        return True
    t = text.strip()
    return len(t) >= 3 and bool(re.match(r"^[-=_~*─—]+$", t))

class PipelineManager:
    def __init__(self):
        self.is_running = False
        self.current_stage: Optional[str] = None
        self.current_process: Optional[asyncio.subprocess.Process] = None
        self.stop_requested = False
        self.llm_fatal_abort = False
        self.logs_buffer: List[Dict[str, Any]] = []
        self.max_buffer_size = 2000
        self.log_seq = 0
        self._last_input_time = 0.0
        self._last_input_text = ""
        self.stats_task: Optional[asyncio.Task] = None
        if LAUNCH_LOG_PATH.exists():
            try:
                with open(LAUNCH_LOG_PATH, "r", encoding="utf-8") as f_launch:
                    for line in f_launch.readlines()[-30:]:
                        clean_line = strip_emojis(line.rstrip())
                        if clean_line and not clean_line.startswith("===") and not is_separator_line(clean_line):
                            lvl = "info"
                            if "ошибка" in clean_line.lower() or "error" in clean_line.lower():
                                lvl = "error"
                            elif "внимание" in clean_line.lower() or "warning" in clean_line.lower():
                                lvl = "warning"
                            elif "успешно" in clean_line.lower() or "success" in clean_line.lower():
                                lvl = "success"
                            self.logs_buffer.append({
                                "type": "log",
                                "text": clean_line,
                                "stage": "STARTUP",
                                "level": lvl,
                                "timestamp": clean_line[1:9] if clean_line.startswith("[") and len(clean_line) >= 9 else time.strftime("%H:%M:%S")
                            })
            except Exception:
                pass

        if EXECUTION_LOG_PATH.exists():
            try:
                with open(EXECUTION_LOG_PATH, "r", encoding="utf-8") as f_init:
                    tail_lines = f_init.readlines()[-200:]
                    for tl in tail_lines:
                        clean_tl = tl.rstrip()
                        if clean_tl:
                            m = re.match(r"^\[\d{4}-\d{2}-\d{2}\s+(\d{2}:\d{2}:\d{2})\]\s*(?:\[([^\]]+)\]\s*)?(?:\[([A-Z]+)\]\s*)?(.*)$", clean_tl)
                            if m:
                                ts_str = m.group(1)
                                stage_raw = m.group(2)
                                lvl_raw = (m.group(3) or "INFO").lower()
                                msg_text = strip_emojis(m.group(4))
                                if not msg_text or is_separator_line(msg_text):
                                    continue
                                self.logs_buffer.append({
                                    "type": "log",
                                    "text": msg_text,
                                    "stage": stage_raw if stage_raw and stage_raw != "PIPELINE" else None,
                                    "level": "warning" if lvl_raw in ["warning", "warn"] else "error" if lvl_raw == "error" else "success" if lvl_raw == "success" else "info",
                                    "timestamp": ts_str
                                })
                            else:
                                stripped = strip_emojis(clean_tl)
                                if stripped and not is_separator_line(stripped):
                                    self.logs_buffer.append({
                                        "type": "log",
                                        "text": stripped,
                                        "stage": "LOGS",
                                        "level": "info",
                                        "timestamp": time.strftime("%H:%M:%S")
                                    })
            except Exception:
                pass

        for idx, entry in enumerate(self.logs_buffer, start=1):
            entry["seq"] = idx
        self.log_seq = len(self.logs_buffer)

        self.connected_websockets: List[WebSocket] = []
        self.run_task: Optional[asyncio.Task] = None
        self.stats_task: Optional[asyncio.Task] = None
        self.stage_statuses: Dict[str, str] = {
            s: "idle" for s in (DEFAULT_STAGE_ORDER + ["deferred", "deferred_telegram", "deferred_email", "deferred_ats", "deferred_failed"])
        }
        self.stage_auth_needed: Dict[str, bool] = {}
        self.current_browser_state: Dict[str, Any] = {
            "url": "",
            "title": "",
            "company": "",
            "action": "Ожидание запуска",
            "frame": None,
            "score": None,
            "platform": None,
            "timestamp": time.time()
        }
        self.pending_interactions: List[Dict[str, Any]] = []
        self.interactions_lock = asyncio.Lock()

    async def add_interaction(self, item: Dict[str, Any]):
        async with self.interactions_lock:
            if item.get("type") == "refresh_frame":
                if any(p.get("type") == "refresh_frame" for p in self.pending_interactions):
                    return
            self.pending_interactions.append(item)

    async def pop_interactions(self) -> List[Dict[str, Any]]:
        async with self.interactions_lock:
            if not self.pending_interactions:
                return []
            items = list(self.pending_interactions)
            self.pending_interactions.clear()
            return items

    async def broadcast_browser_state(self, state_data: Optional[Dict[str, Any]] = None):
        if state_data:
            self.current_browser_state.update(state_data)
        msg = {
            "type": "browser_update",
            **self.current_browser_state
        }
        dead_ws = []
        for ws in self.connected_websockets:
            try:
                await ws.send_json(msg)
            except Exception:
                dead_ws.append(ws)
        for ws in dead_ws:
            if ws in self.connected_websockets:
                self.connected_websockets.remove(ws)

    async def broadcast_log(self, text: str, stage: Optional[str] = None, level: str = "info"):
        clean_text = strip_emojis(text)
        if not clean_text or is_separator_line(clean_text):
            return
        timestamp_str = time.strftime("%H:%M:%S")
        self.log_seq += 1
        log_entry = {
            "type": "log",
            "text": clean_text,
            "stage": stage,
            "level": level,
            "timestamp": timestamp_str,
            "seq": self.log_seq
        }
        self.logs_buffer.append(log_entry)
        if len(self.logs_buffer) > self.max_buffer_size:
            self.logs_buffer.pop(0)

        try:
            full_date_str = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(EXECUTION_LOG_PATH, "a", encoding="utf-8") as f_log:
                f_log.write(f"[{full_date_str}] [{stage or 'PIPELINE'}] [{level.upper()}] {text}\n")
        except Exception:
            pass

        dead_ws = []
        for ws in self.connected_websockets:
            try:
                await ws.send_json(log_entry)
            except Exception:
                dead_ws.append(ws)
        for ws in dead_ws:
            if ws in self.connected_websockets:
                self.connected_websockets.remove(ws)

    async def broadcast_status(self):
        status_data = {
            "type": "status",
            "is_running": self.is_running,
            "current_stage": self.current_stage,
            "stage_statuses": self.stage_statuses
        }
        dead_ws = []
        for ws in self.connected_websockets:
            try:
                await ws.send_json(status_data)
            except Exception:
                dead_ws.append(ws)
        for ws in dead_ws:
            if ws in self.connected_websockets:
                self.connected_websockets.remove(ws)

    async def broadcast_stats(self):
        try:
            stats = compute_daily_stats()
            total_apps = db.get_vacancies_count()
            bot_interviews = db.get_bot_interviews()
            deferred_counts = db.get_queue_counts()
            stats_data = {
                "type": "stats",
                "daily_stats": stats,
                "total_applications": total_apps,
                "interviews": bot_interviews,
                "deferred": {
                    "total": sum(deferred_counts.values()),
                    "counts": deferred_counts
                }
            }
            dead_ws = []
            for ws in self.connected_websockets:
                try:
                    await ws.send_json(stats_data)
                except Exception:
                    dead_ws.append(ws)
            for ws in dead_ws:
                if ws in self.connected_websockets:
                    self.connected_websockets.remove(ws)
        except Exception as e:
            print(f"Ошибка broadcast_stats: {e}")

    async def broadcast_stages(self):
        try:
            stages_res = get_stages()
            stages_list = stages_res.get("stages", [])
            msg = {
                "type": "stages",
                "stages": stages_list,
                "deferred": stages_res.get("deferred")
            }
            dead_ws = []
            for ws in self.connected_websockets:
                try:
                    await ws.send_json(msg)
                except Exception:
                    dead_ws.append(ws)
            for ws in dead_ws:
                if ws in self.connected_websockets:
                    self.connected_websockets.remove(ws)
        except Exception as e:
            print(f"Ошибка broadcast_stages: {e}")

    async def broadcast_llm_activity(self):
        try:
            from core import llm_tracker
            activity = llm_tracker.get_runtime_state()
            msg = {
                "type": "llm_activity",
                "activity": activity
            }
            dead_ws = []
            for ws in self.connected_websockets:
                try:
                    await ws.send_json(msg)
                except Exception:
                    dead_ws.append(ws)
            for ws in dead_ws:
                if ws in self.connected_websockets:
                    self.connected_websockets.remove(ws)
        except Exception:
            pass

    async def _stats_monitor_loop(self):
        last_db_mtime = 0
        last_llm_mtime = 0
        llm_file = PROJECT_DIR / "llm_runtime_state.json"
        while self.is_running:
            try:
                db_mtime = db.get_db_mtime()
                llm_mtime = llm_file.stat().st_mtime if llm_file.exists() else 0

                if db_mtime != last_db_mtime:
                    last_db_mtime = db_mtime
                    await self.broadcast_stats()

                if llm_mtime != last_llm_mtime:
                    last_llm_mtime = llm_mtime
                    await self.broadcast_llm_activity()
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def run_single_stage_process(self, stage_id: str, command: List[str], is_login: bool = False) -> bool:
        self.current_stage = f"login_{stage_id}" if is_login else stage_id
        self.stage_statuses[stage_id] = "running"
        stage_info = STAGES_CONFIG.get(stage_id, {})
        action_text = (
            f"Открытие отдельного окна для авторизации в {stage_info.get('name', stage_id)}..."
            if is_login else
            f"Запуск браузера для этапа {stage_info.get('name', stage_id)}..."
        )
        self.current_browser_state = {
            "url": "",
            "title": "",
            "company": "",
            "action": action_text,
            "frame": None,
            "score": None,
            "platform": stage_info.get("platform", stage_id),
            "timestamp": time.time()
        }
        await self.broadcast_browser_state()
        await self.broadcast_status()
        stage_period = stage_info.get("period", "all")
        period_label = f" [период: {stage_period} дн.]" if str(stage_period).isdigit() else f" [период: {stage_period}]"
        log_msg = (
            f"Запуск отдельного окна браузера для авторизации: {stage_info.get('name', stage_id)}"
            if is_login else
            f"Начало этапа: {stage_info.get('name', stage_id)}{period_label}"
        )
        await self.broadcast_log(log_msg, stage_id, "info" if is_login else "stage_start")

        try:
            env = dict(
                os.environ,
                PYTHONUNBUFFERED="1",
                PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8",
                # Рабочие этапы идут в headless Chromium (channel="chromium"): 0 окон, 0 перехвата фокуса,
                # не убивается macOS BTM (BTM убивает только headless Google Chrome.app).
                AGENT_HEADLESS="0" if is_login else os.environ.get("AGENT_HEADLESS", "1"),
                BROWSER_STREAM="1",
                LLM_PREFLIGHT_VERIFIED="0" if is_login else "1",
                JOB_AGENT_DATA_DIR=str(_data_dir()),
            )
            cmd_to_run = list(command)
            if is_login:
                if "--headful" not in cmd_to_run and "--no-headless" not in cmd_to_run:
                    cmd_to_run.append("--headful")
            else:
                if "--period" not in cmd_to_run:
                    cmd_to_run.extend(["--period", str(stage_period)])

            subproc_kwargs: Dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.STDOUT,
                "cwd": str(PROJECT_DIR),
                "env": env,
            }
            if sys.platform == "win32":
                subproc_kwargs["creationflags"] = _win_no_window_flags()

            self.current_process = await asyncio.create_subprocess_exec(
                *cmd_to_run,
                **subproc_kwargs,
            )

            last_stats_broadcast = time.time()
            auth_required_detected = False
            while True:
                line = await self.current_process.stdout.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip()
                if decoded:
                    if decoded.startswith("[AUTH_REQUIRED]"):
                        auth_required_detected = True
                        continue
                    level = "info"
                    lower = decoded.lower()
                    stripped = decoded.strip()
                    if stripped.startswith("Traceback") or "[FAIL]" in decoded or "[ERROR]" in decoded:
                        level = "error"
                    elif "warning" in lower or "предупреждени" in lower:
                        level = "warning"
                    elif ("успешно" in lower or "success" in lower or "отправлен отклик" in lower or "резюме отправлено" in lower or "письмо отправлено" in lower) and "напоминать рано" not in lower and "рано" not in lower:
                        level = "success"
                    if "[LLM_LIVE_START]" in decoded or "[LLM_LIVE_END]" in decoded:
                        asyncio.create_task(self.broadcast_llm_activity())

                    url_m = re.search(r'(https?://[^\s\)\'\"]+)', decoded)
                    state_changed = False
                    if url_m:
                        self.current_browser_state["url"] = url_m.group(1).rstrip('.,;:')
                        state_changed = True
                    if stage_id in STAGES_CONFIG:
                        self.current_browser_state["platform"] = STAGES_CONFIG[stage_id].get("platform", stage_id)
                    if any(k in lower for k in ["ваканси", "открыта", "отклик", "шаг", "письмо", "форма", "поиск", "капча", "опросник", "score"]):
                        self.current_browser_state["action"] = decoded[:120]
                        self.current_browser_state["timestamp"] = time.time()
                        state_changed = True
                    if "score:" in lower or "оценка" in lower:
                        score_m = re.search(r'(?:score|оценка)[\s:]*([0-9]+(?:\.[0-9]+)?)', decoded, re.IGNORECASE)
                        if score_m:
                            try:
                                self.current_browser_state["score"] = float(score_m.group(1))
                                state_changed = True
                            except ValueError:
                                pass
                    if state_changed:
                        asyncio.create_task(self.broadcast_browser_state())

                    await self.broadcast_log(decoded, stage_id, level)

                    now = time.time()
                    if any(k in lower for k in ["лог", "отклик", "успешно", "ваканси", "отправлен", "пропущ", "score", "очередь"]):
                        last_stats_broadcast = now
                        asyncio.create_task(self.broadcast_stats())
                        if any(k in lower for k in ["очередь", "пакетн", "контакт"]):
                            asyncio.create_task(self.broadcast_stages())

            await self.current_process.wait()
            ret_code = self.current_process.returncode

            if self.stop_requested:
                self.stage_statuses[stage_id] = "stopped"
                await self.broadcast_log(f"Этап остановлен пользователем: {stage_id}", stage_id, "warning")
                await self.broadcast_stats()
                await self.broadcast_stages()
                return False

            if ret_code == 0:
                self.stage_statuses[stage_id] = "success"
                auth_group = ["hh", "hh_chats"] if stage_id in ("hh", "hh_chats") else [stage_id]
                for sid in auth_group:
                    self.stage_auth_needed[sid] = False
                success_msg = f"Авторизация успешно сохранена: {STAGES_CONFIG[stage_id]['name']}" if is_login else f"Этап завершен успешно: {STAGES_CONFIG[stage_id]['name']}"
                await self.broadcast_log(success_msg, stage_id, "success")
                await self.broadcast_stats()
                await self.broadcast_stages()
                await self.broadcast_status()
                return True
            elif not is_login and (ret_code == 3 or auth_required_detected):
                self.stage_statuses[stage_id] = "auth_required"
                auth_group = ["hh", "hh_chats"] if stage_id in ("hh", "hh_chats") else [stage_id]
                for sid in auth_group:
                    self.stage_auth_needed[sid] = True
                stage_name = STAGES_CONFIG.get(stage_id, {}).get("name", stage_id)
                await self.broadcast_log(
                    f"Для этапа «{stage_name}» требуется вход в аккаунт — нажмите кнопку «Логин» рядом с этапом.",
                    stage_id,
                    "warning"
                )
                await self.broadcast_stats()
                await self.broadcast_stages()
                await self.broadcast_status()
                return False
            else:
                self.stage_statuses[stage_id] = "error"
                if not is_login and ret_code == 2:
                    self.llm_fatal_abort = True
                fail_msg = f"Окно авторизации закрыто или завершилось с кодом {ret_code}: {stage_id}" if is_login else f"Этап завершился с кодом ошибки {ret_code}: {stage_id}"
                await self.broadcast_log(fail_msg, stage_id, "error")
                await self.broadcast_stats()
                await self.broadcast_stages()
                await self.broadcast_status()
                return False

        except Exception as e:
            self.stage_statuses[stage_id] = "error"
            await self.broadcast_log(f"Исключение при выполнении этапа {stage_id}: {e}", stage_id, "error")
            await self.broadcast_stats()
            await self.broadcast_stages()
            return False
        finally:
            self.current_process = None
            try:
                from core import llm_tracker
                s = llm_tracker.load_state()
                if s.get("is_active"):
                    s["is_active"] = False
                    llm_tracker.save_state(s)
                    asyncio.create_task(self.broadcast_llm_activity())
            except Exception:
                pass
            cleanup_browser_processes()
            await asyncio.sleep(1)

    async def execute_pipeline(self, stage_ids: List[str], custom_commands: Optional[Dict[str, List[str]]] = None):
        try:
            self.is_running = True
            self.stop_requested = False
            self.llm_fatal_abort = False
            for s in STAGES_CONFIG:
                self.stage_statuses[s] = "idle"

            await self.broadcast_status()
            await self.broadcast_stats()
            await self.broadcast_log("Запуск цепочки автопилота...", None, "info")
            cleanup_browser_processes()
            await asyncio.sleep(1)

            await self.broadcast_log("Проверка локальных нейросетей (LM Studio / Bionic)...", None, "info")
            try:
                import importlib
                from core import check_llm_status
                importlib.reload(check_llm_status)
                llm_stat = await asyncio.to_thread(
                    check_llm_status.get_llm_detailed_status,
                    auto_fix=True,
                    run_inference=True
                )
                await self.broadcast_llm_activity()
                if not llm_stat.get("server_online"):
                    await self.broadcast_log(
                        "Сервер LM Studio / Bionic недоступен (порт 1235). Запуск остановлен — работа без нейросети невозможна.",
                        None,
                        "error"
                    )
                    return
                if not llm_stat.get("ready"):
                    text_info = (llm_stat.get("models") or {}).get("text") or {}
                    model_label = text_info.get("name") or "LLM"
                    reason = llm_stat.get("error") or text_info.get("error") or "модель не загрузилась в память или не отвечает на тест"
                    await self.broadcast_log(
                        f"Локальная нейросеть '{model_label}' не готова к работе: {reason}. Запуск остановлен — работа без LLM невозможна.",
                        None,
                        "error"
                    )
                    return
                text_info = (llm_stat.get("models") or {}).get("text") or {}
                await self.broadcast_log(
                    f"Локальная нейросеть '{text_info.get('name', 'LLM')}' активна и прошла тест ({text_info.get('speed_tok_s', 0)} ток/с)",
                    None,
                    "success"
                )
            except Exception as e_llm:
                await self.broadcast_log(
                    f"Ошибка предполётной проверки LLM: {e_llm}. Запуск остановлен.",
                    None,
                    "error"
                )
                return

            self.stats_task = asyncio.create_task(self._stats_monitor_loop())

            for stage_id in stage_ids:
                if self.stop_requested or self.llm_fatal_abort:
                    break
                if stage_id not in STAGES_CONFIG:
                    continue

                cmd_to_exec = (custom_commands or {}).get(stage_id) or STAGES_CONFIG[stage_id]["command"]
                success = await self.run_single_stage_process(stage_id, cmd_to_exec)
                if not success and (self.stop_requested or self.llm_fatal_abort):
                    if self.llm_fatal_abort:
                        await self.broadcast_log(
                            "Пайплайн остановлен: локальная нейросеть перестала отвечать или не смогла загрузиться.",
                            None,
                            "error"
                        )
                    break
                await asyncio.sleep(2)

        except asyncio.CancelledError:
            await self.broadcast_log("Пайплайн был отменен", None, "warning")
        except Exception as e:
            import traceback
            traceback.print_exc()
            await self.broadcast_log(f"Ошибка выполнения пайплайна: {e}", None, "error")
        finally:
            if hasattr(self, "stats_task") and self.stats_task and not self.stats_task.done():
                self.stats_task.cancel()
            self.is_running = False
            self.current_stage = None
            self.stop_requested = False
            cleanup_browser_processes()
            await self.broadcast_status()
            await self.broadcast_stats()
            await self.broadcast_log("Работа пайплайна полностью завершена.", None, "info")

    def start_pipeline(self, stage_ids: List[str]):
        if self.is_running:
            raise HTTPException(status_code=400, detail="Пайплайн уже запущен")
        self.run_task = asyncio.create_task(self.execute_pipeline(stage_ids))

    def start_single_stage(self, stage_id: str):
        if self.is_running:
            raise HTTPException(status_code=400, detail="Пайплайн уже запущен")
        if stage_id not in STAGES_CONFIG:
            raise HTTPException(status_code=404, detail="Этап не найден")
        self.run_task = asyncio.create_task(self.execute_pipeline([stage_id]))

    def start_single_stage_with_command(self, stage_id: str, command: List[str]):
        if self.is_running:
            raise HTTPException(status_code=400, detail="Пайплайн уже запущен")
        if stage_id not in STAGES_CONFIG:
            raise HTTPException(status_code=404, detail="Этап не найден")
        self.run_task = asyncio.create_task(
            self.execute_pipeline([stage_id], custom_commands={stage_id: command})
        )

    async def run_login_flow(self, stage_id: str):
        if self.is_running:
            raise HTTPException(status_code=400, detail="Пайплайн занят другой задачей")
        stage = STAGES_CONFIG.get(stage_id)
        if not stage or not stage.get("login_command"):
            raise HTTPException(status_code=400, detail="У этого сервиса нет отдельного скрипта авторизации")

        self.is_running = True
        self.current_stage = f"login_{stage_id}"
        await self.broadcast_status()
        await self.broadcast_log(f"Запуск окна авторизации для {stage['name']}...", stage_id, "info")

        try:
            await self.run_single_stage_process(stage_id, stage["login_command"], is_login=True)
        finally:
            self.is_running = False
            self.current_stage = None
            await self.broadcast_status()

    async def send_input(self, text: str) -> bool:
        """Отправляет пользовательский ввод (текст капчи, ответ, подтверждение) в stdin активного процесса и стример браузера."""
        cleaned_text = (text or "").strip()
        now = time.time()
        if cleaned_text and cleaned_text == self._last_input_text and (now - self._last_input_time < 1.0):
            return True
        self._last_input_time = now
        self._last_input_text = cleaned_text

        display_text = f"> {text}" if cleaned_text else "> [Enter]"

        if cleaned_text:
            await self.add_interaction({"type": "captcha_text", "text": cleaned_text})
        else:
            await self.add_interaction({"type": "key", "key": "Enter"})

        sent_stdin = False
        if self.current_process and self.current_process.stdin and not self.current_process.stdin.is_closing():
            try:
                line = text if text.endswith("\n") else text + "\n"
                self.current_process.stdin.write(line.encode("utf-8"))
                await self.current_process.stdin.drain()
                sent_stdin = True
            except Exception as e:
                await self.broadcast_log(f"Ошибка отправки ввода в stdin: {e}", "SYSTEM", "error")

        stage_label = self.current_stage or "TERMINAL"
        if not sent_stdin and not self.is_running:
            await self.broadcast_log(f"{display_text} (процесс не запущен)", stage_label, "warning")
            return False

        await self.broadcast_log(display_text, stage_label, "info")
        return True

    async def stop(self):
        self.stop_requested = True
        if self.current_process and self.current_process.stdin and not self.current_process.stdin.is_closing():
            try:
                self.current_process.stdin.close()
            except Exception:
                pass
        if self.current_process and self.current_process.returncode is None:
            try:
                if sys.platform == "win32":
                    self.current_process.terminate()
                    await asyncio.sleep(1)
                    if self.current_process.returncode is None:
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(self.current_process.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=3,
                                creationflags=_win_no_window_flags(),
                            )
                        except Exception:
                            self.current_process.kill()
                else:
                    self.current_process.send_signal(signal.SIGINT)
                    await asyncio.sleep(1)
                    if self.current_process.returncode is None:
                        self.current_process.terminate()
            except Exception:
                pass
        if self.run_task and not self.run_task.done():
            self.run_task.cancel()
        cleanup_browser_processes()
        self.is_running = False
        self.current_stage = None
        await self.broadcast_status()
        await self.broadcast_log("Все процессы остановлены и профили браузеров очищены.", None, "warning")

pipeline_mgr = PipelineManager()

for _cs in load_custom_stages():
    register_custom_stage(_cs)
    pipeline_mgr.stage_statuses[_cs["id"]] = "idle"

_last_client_activity_at = time.time()
BRIDGE_IDLE_TIMEOUT_SECONDS = int(os.environ.get("JOB_AGENT_BRIDGE_IDLE_TIMEOUT", "900"))


def touch_client_activity() -> None:
    global _last_client_activity_at
    _last_client_activity_at = time.time()


def _should_shutdown_for_idle(
    *,
    now: float,
    server_started_at: float,
    last_activity_at: float,
    no_clients_since: Optional[float],
    is_running: bool,
    active_ws: int,
    is_bridge: bool,
    idle_timeout: float,
    initial_grace: float,
) -> tuple[bool, Optional[float]]:
    if idle_timeout <= 0 or is_running or active_ws > 0:
        return False, None
    if is_bridge:
        inactive_for = now - max(server_started_at, last_activity_at)
        return inactive_for >= idle_timeout, max(server_started_at, last_activity_at)
    if now - server_started_at < initial_grace:
        return False, no_clients_since
    since = now if no_clients_since is None else no_clients_since
    return (now - since) >= idle_timeout, since


async def idle_shutdown_monitor():
    """
    Автоматически завершает работу сервера при простое, чтобы процесс не висел в памяти сутками:
    - В обычном (desktop) режиме: через 30 сек после закрытия всех WS-клиентов.
    - В режиме --bridge / JOB_AGENT_KEEP_ALIVE=1: через BRIDGE_IDLE_TIMEOUT_SECONDS (по умолчанию 15 мин)
      при отсутствии активного пайплайна, открытых WS и любых HTTP-запросов (учитывает HTTP-polling fallback).
      Отключить можно через JOB_AGENT_BRIDGE_IDLE_TIMEOUT=0.
    """
    is_bridge = os.environ.get("JOB_AGENT_KEEP_ALIVE") == "1" or "--bridge" in sys.argv
    idle_timeout = (
        int(os.environ.get("JOB_AGENT_BRIDGE_IDLE_TIMEOUT", str(BRIDGE_IDLE_TIMEOUT_SECONDS)))
        if is_bridge
        else 30
    )
    if idle_timeout <= 0:
        return

    initial_grace = 60
    server_started_at = time.time()
    no_clients_since: Optional[float] = None

    while True:
        await asyncio.sleep(5 if is_bridge else 3)
        now = time.time()
        should_stop, no_clients_since = _should_shutdown_for_idle(
            now=now,
            server_started_at=server_started_at,
            last_activity_at=_last_client_activity_at,
            no_clients_since=no_clients_since,
            is_running=pipeline_mgr.is_running,
            active_ws=len(pipeline_mgr.connected_websockets),
            is_bridge=is_bridge,
            idle_timeout=idle_timeout,
            initial_grace=initial_grace,
        )
        if should_stop:
            idle_duration = int(now - (no_clients_since or server_started_at))
            print(f"Простой агента {idle_duration} сек. без активных клиентов и пайплайна — штатная выгрузка сервера.")
            try:
                cleanup_browser_processes()
                cleanup_chrome_code_sign_clones()
                db.close_thread_connection()
            except Exception:
                pass
            os.kill(os.getpid(), signal.SIGTERM)
            break

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        from core import onboarding
        onboarding.ensure_local_workspace_initialized(_data_dir(), template_dir=PROJECT_DIR)
    except Exception as e:
        print(f"Ошибка инициализации рабочего пространства: {e}")
    task = asyncio.create_task(idle_shutdown_monitor())
    yield
    task.cancel()

class BridgeAuthMiddleware:
    """Проверяет X-Bridge-Token / ?token= для запросов с внешних веб-источников (например, Vercel)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        touch_client_activity()
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        if method == "OPTIONS" or not path.startswith("/api/") or path == "/api/health":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        origin = headers.get(b"origin", "")
        client = scope.get("client")
        client_host = client[0] if isinstance(client, (tuple, list)) and client else ""
        require_token = _requires_bridge_token(origin, client_host)

        if require_token:
            provided = headers.get(b"x-bridge-token", "").strip()
            if not provided:
                qs = parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
                provided = (qs.get("token", [""])[0] or "").strip()
            if not provided or not secrets.compare_digest(provided, BRIDGE_TOKEN):
                resp = JSONResponse({"detail": "Bridge token required"}, status_code=401)
                await resp(scope, receive, send)
                return

        await self.app(scope, receive, send)


class PrivateNetworkAccessMiddleware:
    """Добавляет Access-Control-Allow-Private-Network: true для Chrome при запросах с HTTPS-сайта на 127.0.0.1."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_pna(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                has_pna = any(k.lower() == b"access-control-allow-private-network" for k, _ in headers)
                if not has_pna:
                    headers.append((b"access-control-allow-private-network", b"true"))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_pna)


app = FastAPI(title="HH Job Agent Studio API", lifespan=lifespan)

app.add_middleware(BridgeAuthMiddleware)
_cors_kwargs: Dict[str, Any] = {
    "allow_origins": _get_configured_allowed_origins(),
    "allow_origin_regex": r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$|^https://[a-zA-Z0-9-]+\.vercel\.app$",
    "allow_credentials": True,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
}
if "allow_private_network" in inspect.signature(CORSMiddleware.__init__).parameters:
    _cors_kwargs["allow_private_network"] = True
app.add_middleware(CORSMiddleware, **_cors_kwargs)
app.add_middleware(PrivateNetworkAccessMiddleware)

@app.get("/api/health")
def bridge_health():
    """Открытый health-check для обнаружения локального агента и проверки доступности SQLite."""
    db_ok, db_err = db.check_db_health()
    payload = {
        "status": "ok" if db_ok else "degraded",
        "app": "hh-job-agent",
        "version": AGENT_VERSION,
        "commit": SERVER_BOOT_COMMIT[:7] if SERVER_BOOT_COMMIT else "",
        "platform": sys.platform,
        "requires_token": True,
        "db_ok": db_ok,
    }
    if not db_ok:
        payload["detail"] = db_err
        return JSONResponse(payload, status_code=503)
    return payload

@app.get("/api/lan_access")
def get_lan_access(request: Request):
    """Возвращает LAN-адрес и URL с токеном для открытия интерфейса с телефона в той же Wi-Fi сети."""
    ip = _get_lan_ip()
    server = request.scope.get("server")
    port = None
    if (
        isinstance(server, (tuple, list))
        and len(server) >= 2
        and server[0] != "testserver"
        and isinstance(server[1], int)
        and server[1] > 0
    ):
        port = server[1]
    if not port:
        try:
            port = int(os.environ.get("PORT", 8000))
        except Exception:
            port = 8000
    is_lan_available = ip not in ("", "127.0.0.1", "0.0.0.0")
    base_url = f"http://{ip}:{port}"
    return {
        "ip": ip,
        "port": port,
        "base_url": base_url,
        "url": f"{base_url}/#token={BRIDGE_TOKEN}",
        "is_lan_available": is_lan_available,
    }

class RunRequest(BaseModel):
    stages: Optional[List[str]] = None
    single_stage: Optional[str] = None

class LoginRequest(BaseModel):
    stage_id: str

class OpenUrlRequest(BaseModel):
    url: str

class CustomStageRequest(BaseModel):
    url: str
    name: Optional[str] = None
    enabled: Optional[bool] = True

class SaveOrderRequest(BaseModel):
    stages: List[Any]

class QaUpdateRequest(BaseModel):
    index: Optional[int] = None
    keywords: List[str]
    answer: str
    auto_learned: Optional[bool] = False
    needs_review: Optional[bool] = False
    source_questions: Optional[List[str]] = None
    candidate_field: Optional[str] = None


class ResumeSummaryUpdateRequest(BaseModel):
    resume_title: Optional[str] = None
    resume_titles: Optional[Dict[str, str]] = None
    target_query: Optional[str] = None
    search_queries: Optional[List[str]] = None
    linkedin_queries: Optional[List[str]] = None
    city: Optional[str] = None
    only_remote: Optional[bool] = None
    min_fit_score: Optional[int] = None
    cover_letter_tone: Optional[str] = None
    cover_letters: Optional[Dict[str, str]] = None
    candidate: Optional[Dict[str, str]] = None
    resume_structured_ru: Optional[str] = None
    resume_structured_en: Optional[str] = None
    vacancy_validation_prompt_ru: Optional[str] = None
    vacancy_validation_prompt_en: Optional[str] = None

class OnboardingSetupLlmRequest(BaseModel):
    mode: str = "connect"
    base_url: str = ""
    model_name: str = ""

class OnboardingResumeUploadRequest(BaseModel):
    lang: str = "ru"
    filename: str = ""
    content_base64: Optional[str] = None
    raw_text: str = ""

class OnboardingSearchSettingsRequest(BaseModel):
    search_queries: List[str]
    target_query: str = ""
    city: str = ""
    only_remote: bool = False
    min_salary: Optional[int] = None

class ProfileSwitchRequest(BaseModel):
    profile_id: str

class QaDeleteRequest(BaseModel):
    index: int

class InterviewDeleteRequest(BaseModel):
    index: Optional[int] = None
    url: Optional[str] = None
    company: Optional[str] = None
    vacancy: Optional[str] = None
    timestamp: Optional[str] = None

class MarkManualApplicationRequest(BaseModel):
    url: str
    title: Optional[str] = None
    company: Optional[str] = None
    platform: Optional[str] = None
    date: Optional[str] = None

class DeferredManualToggleRequest(BaseModel):
    is_manual: bool = True

class ResolveRecurringErrorRequest(BaseModel):
    error_signature: str
    resolution_note: str = ""

class DismissRecurringErrorRequest(BaseModel):
    error_signature: str

@app.get("/api/qa")
def get_qa_answers():
    qa_path = _data_path("qa_answers.json")
    data = load_json_file(qa_path, {"answers": [], "default_fallback": ""})
    return data

@app.post("/api/qa/update")
def update_qa_answer(req: QaUpdateRequest):
    qa_path = _data_path("qa_answers.json")
    data = load_json_file(qa_path, {"answers": [], "default_fallback": ""})
    answers = data.setdefault("answers", [])
    
    clean_kw = [k.strip() for k in req.keywords if k.strip()]
    if not clean_kw:
        clean_kw = ["вопрос"]
    clean_ans = req.answer.strip()
    
    if req.index is not None and 0 <= req.index < len(answers):
        existing = answers[req.index] if isinstance(answers[req.index], dict) else {}
        src_qs = req.source_questions if req.source_questions is not None else existing.get("source_questions", [])
        cand_field = req.candidate_field if req.candidate_field is not None else existing.get("candidate_field")
        updated_item: Dict[str, Any] = {
            "keywords": clean_kw,
            "answer": clean_ans,
            "auto_learned": bool(req.auto_learned),
            "needs_review": bool(req.needs_review),
            "source_questions": src_qs,
        }
        if cand_field:
            updated_item["candidate_field"] = cand_field
        answers[req.index] = updated_item
    else:
        updated_item = {
            "keywords": clean_kw,
            "answer": clean_ans,
            "auto_learned": bool(req.auto_learned),
            "needs_review": bool(req.needs_review),
            "source_questions": req.source_questions or [],
        }
        if req.candidate_field:
            updated_item["candidate_field"] = req.candidate_field
        answers.append(updated_item)

    with open(qa_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    if updated_item.get("candidate_field"):
        try:
            from core import onboarding
            onboarding.sync_qa_item_to_candidate(_data_dir(), updated_item)
        except Exception:
            pass

    try:
        from core import llm
        llm.invalidate_runtime_caches()
    except Exception:
        pass

    return {"status": "ok", "answers": answers}

@app.post("/api/qa/delete")
def delete_qa_answer(req: QaDeleteRequest):
    qa_path = _data_path("qa_answers.json")
    data = load_json_file(qa_path, {"answers": [], "default_fallback": ""})
    answers = data.setdefault("answers", [])
    
    if 0 <= req.index < len(answers):
        answers.pop(req.index)
        with open(qa_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            from core import llm
            llm.invalidate_runtime_caches()
        except Exception:
            pass
        return {"status": "ok", "answers": answers}
    return {"status": "error", "message": "Index out of range"}


@app.post("/api/qa/deduplicate")
def deduplicate_qa_answers():
    qa_path = _data_path("qa_answers.json")
    cfg = load_json_file(_data_path("config.json"), {})
    model_name = str(cfg.get("model_name") or "").strip()
    if not model_name:
        return {"status": "error", "message": "Нейросеть не настроена. Подключите модель в настройках."}
    try:
        from core import llm
        client = llm.get_llm_client(cfg.get("lm_studio_url"))
        result = llm.deduplicate_qa_database(client, model_name, file_path=qa_path)
        return result
    except Exception as e:
        return {"status": "error", "message": f"Не удалось объединить дубли: {e}"}

@app.post("/api/open_url")
def open_url(req: OpenUrlRequest):
    import webbrowser
    url = req.url.strip()
    if url.startswith(("http://", "https://", "tg://", "mailto:")):
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", url])
            elif sys.platform == "win32":
                os.startfile(url)
            else:
                subprocess.Popen(["xdg-open", url])
            return {"status": "ok"}
        except Exception:
            webbrowser.open(url)
            return {"status": "ok"}
    return {"status": "invalid_url"}

@app.get("/api/interviews")
def get_interviews():
    return {"status": "ok", "interviews": db.get_bot_interviews()}

@app.post("/api/interviews/delete")
async def delete_interview(req: InterviewDeleteRequest):
    if req.url:
        db.delete_bot_interview(req.url)
    elif req.index is not None:
        db.delete_bot_interview(req.index)
    try:
        await pipeline_mgr.broadcast_stats()
    except Exception as e:
        print(f"Ошибка broadcast_stats после удаления интервью: {e}")
    return {"status": "ok", "interviews": db.get_bot_interviews()}

@app.post("/api/interviews/clear")
async def clear_all_interviews():
    db.clear_bot_interviews()
    try:
        await pipeline_mgr.broadcast_stats()
    except Exception as e:
        print(f"Ошибка broadcast_stats после очистки интервью: {e}")
    return {"status": "ok", "interviews": []}

@app.get("/api/stages")
def get_stages():
    custom_list = load_custom_stages()
    for cs in custom_list:
        register_custom_stage(cs)
        if cs["id"] not in pipeline_mgr.stage_statuses:
            pipeline_mgr.stage_statuses[cs["id"]] = "idle"

    apply_saved_stages_settings()

    def _stage_has_saved_auth(sid: str) -> bool:
        auth_files_map = {
            "hh": (["hh_auth_state.json", "browser_data/auth_state.json"], None),
            "hh_chats": (["hh_auth_state.json", "browser_data/auth_state.json"], None),
            "habr": (["habr_auth_state.json", "habr_browser_data/auth_state.json"], None),
            "getmatch": (["getmatch_auth_state.json", "getmatch_browser_data/auth_state.json"], None),
            "hirify": (["hirify_auth_state.json", "hirify_browser_data/auth_state.json"], None),
            "telegram": (["telegram_auth_state.json", "telegram_browser_data/auth_state.json"], None),
            "gmail": (["gmail_auth_state.json", "gmail_browser_data/auth_state.json"], None),
            "linkedin": (["linkedin_auth_state.json", "linkedin_browser_data/auth_state.json"], "li_at"),
        }
        spec = auth_files_map.get(sid)
        if not spec:
            return True
        candidates, required_cookie = spec
        for rel in candidates:
            p = PROJECT_DIR / rel
            if p.exists() and p.stat().st_size > 10:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    cookies = data.get("cookies") if isinstance(data, dict) else None
                    origins = data.get("origins") if isinstance(data, dict) else None
                    if required_cookie:
                        if isinstance(cookies, list) and any(
                            isinstance(c, dict) and c.get("name") == required_cookie and c.get("value")
                            for c in cookies
                        ):
                            return True
                    else:
                        if (isinstance(cookies, list) and len(cookies) > 0) or (
                            sid == "telegram" and isinstance(origins, list) and len(origins) > 0
                        ):
                            return True
                except Exception:
                    pass
        if sid == "telegram":
            tg_ls = PROJECT_DIR / "telegram_browser_data" / "Default" / "Local Storage" / "leveldb"
            if tg_ls.exists() and any(tg_ls.iterdir()):
                return True
        return False

    def enrich_stage(st: Dict[str, Any]) -> Dict[str, Any]:
        d = dict(st)
        from core import db
        sid = d.get("id", "")
        if d.get("login_command"):
            if sid in pipeline_mgr.stage_auth_needed:
                d["needs_login"] = bool(pipeline_mgr.stage_auth_needed[sid])
            else:
                d["needs_login"] = not _stage_has_saved_auth(sid)
        else:
            d["needs_login"] = False
        if d.get("substages"):
            stage_period = d.get("period")
            counts = db.get_queue_counts(d["id"], period=stage_period)
            all_counts = db.get_queue_counts(period=stage_period)
            enriched_sub = []
            for sub in d["substages"]:
                sub_copy = dict(sub)
                c_type = sub_copy.get("channel_type", "")
                if d["id"] == "deferred":
                    sub_copy["queue_count"] = all_counts.get(c_type, 0)
                elif c_type == "ats":
                    sub_copy["queue_count"] = all_counts.get("ats", 0)
                elif c_type:
                    sub_copy["queue_count"] = counts.get(c_type, 0)
                else:
                    sub_copy["queue_count"] = 0
                enriched_sub.append(sub_copy)
            d["substages"] = enriched_sub
            if d["id"] == "deferred":
                d["queue_count"] = sum(all_counts.values())
        return d

    deferred_info = enrich_stage(STAGES_CONFIG["deferred"]) if "deferred" in STAGES_CONFIG else None

    saved_order = load_json_file(STAGES_ORDER_PATH, None)
    if saved_order and isinstance(saved_order, list):
        ordered = []
        for sid in saved_order:
            if sid in STAGES_CONFIG and not STAGES_CONFIG[sid].get("is_substage") and not STAGES_CONFIG[sid].get("is_manual_only"):
                ordered.append(enrich_stage(STAGES_CONFIG[sid]))
        for sid, s in STAGES_CONFIG.items():
            if sid not in saved_order and not s.get("is_substage") and not s.get("is_manual_only") and s not in ordered:
                ordered.append(enrich_stage(s))
        return {
            "stages": ordered,
            "default_order": DEFAULT_STAGE_ORDER,
            "deferred": deferred_info
        }

    ordered = []
    for sid in DEFAULT_STAGE_ORDER:
        if sid in STAGES_CONFIG and not STAGES_CONFIG[sid].get("is_substage") and not STAGES_CONFIG[sid].get("is_manual_only"):
            ordered.append(enrich_stage(STAGES_CONFIG[sid]))
    for cs in custom_list:
        if cs["id"] in STAGES_CONFIG and not STAGES_CONFIG[cs["id"]].get("is_substage") and not STAGES_CONFIG[cs["id"]].get("is_manual_only") and STAGES_CONFIG[cs["id"]] not in ordered:
            ordered.append(enrich_stage(STAGES_CONFIG[cs["id"]]))
    return {
        "stages": ordered,
        "default_order": DEFAULT_STAGE_ORDER,
        "deferred": deferred_info
    }

@app.post("/api/stages/custom")
def add_custom_stage(req: CustomStageRequest):
    raw_url = req.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL не может быть пустым")
    if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        raw_url = "https://" + raw_url

    stage_id = f"custom_url_{int(time.time() * 1000)}"
    stage_obj = {
        "id": stage_id,
        "name": req.name or raw_url,
        "url": raw_url,
        "platform": "Прямой URL",
        "description": f"Прямой отклик по ссылке {raw_url}",
        "command": [PYTHON_EXEC, "-u", "agents/custom_url_agent.py", "--url", raw_url],
        "login_command": None,
        "enabled": True if req.enabled is None else req.enabled,
        "is_custom": True,
        "icon": "Globe",
        "color": "#06b6d4"
    }

    current_customs = load_custom_stages()
    current_customs.append(stage_obj)
    save_json_file(CUSTOM_STAGES_PATH, current_customs)

    register_custom_stage(stage_obj)
    pipeline_mgr.stage_statuses[stage_id] = "idle"

    saved_order = load_json_file(STAGES_ORDER_PATH, None)
    if saved_order and isinstance(saved_order, list):
        new_order = [sid for sid in saved_order if sid != stage_id] + [stage_id]
        save_json_file(STAGES_ORDER_PATH, new_order)
    else:
        new_order = DEFAULT_STAGE_ORDER + [c["id"] for c in current_customs if c["id"] != stage_id] + [stage_id]
        save_json_file(STAGES_ORDER_PATH, new_order)

    return {"status": "ok", "stage": stage_obj}

@app.delete("/api/stages/custom/{stage_id}")
def delete_custom_stage(stage_id: str):
    current_customs = load_custom_stages()
    current_customs = [c for c in current_customs if c.get("id") != stage_id]
    save_json_file(CUSTOM_STAGES_PATH, current_customs)

    if stage_id in STAGES_CONFIG:
        del STAGES_CONFIG[stage_id]
    if stage_id in pipeline_mgr.stage_statuses:
        del pipeline_mgr.stage_statuses[stage_id]

    saved_order = load_json_file(STAGES_ORDER_PATH, None)
    if saved_order and isinstance(saved_order, list):
        new_order = [sid for sid in saved_order if sid != stage_id]
        save_json_file(STAGES_ORDER_PATH, new_order)

    return {"status": "ok", "deleted": stage_id}

def parse_telegram_target_info(raw: str) -> Dict[str, str]:
    """Универсальный парсер ссылок, адресов и ID Telegram каналов и групп."""
    from agents.telegram_sender import parse_telegram_channel_target

    info = parse_telegram_channel_target(raw)
    if not info:
        return {}
    return {
        "id": info["id"],
        "substage_id": info["substage_id"],
        "name": info["name"],
        "channel_target": info["channel_target"],
    }

class TelegramSubstageRequest(BaseModel):
    channel: str

@app.post("/api/stages/telegram/substage")
def add_telegram_substage(req: TelegramSubstageRequest):
    info = parse_telegram_target_info(req.channel)
    if not info or not info.get("channel_target"):
        raise HTTPException(status_code=400, detail="Не удалось распознать канал или ссылку Telegram")

    sub_id = info["id"]
    target = info["channel_target"]
    display_name = info["name"]

    new_sub = {
        "id": sub_id,
        "substage_id": target,
        "name": display_name,
        "channel_type": "telegram",
        "channel_target": target,
        "icon": "Send",
        "enabled": True,
        "is_custom": True,
        "description": f"Поиск и отклик в {display_name}"
    }

    settings = load_json_file(STAGES_SETTINGS_PATH, {})
    if not isinstance(settings, dict):
        settings = {}
    if "telegram" not in settings or not isinstance(settings["telegram"], dict):
        settings["telegram"] = {"enabled": True, "period": "3"}
    subs = settings["telegram"].get("substages", [])
    if not isinstance(subs, list):
        subs = []
    for s in subs:
        if s.get("id") == sub_id or (s.get("channel_target") or "").lower() == target.lower():
            raise HTTPException(status_code=400, detail="Этот канал уже есть в списке")

    ats_idx = next((i for i, s in enumerate(subs) if s.get("id") == "telegram_ats" or s.get("channel_type") == "ats"), -1)
    if ats_idx != -1:
        subs.insert(ats_idx, new_sub)
    else:
        subs.append(new_sub)

    settings["telegram"]["substages"] = subs
    settings["telegram"]["substages_order"] = [s.get("substage_id") or s.get("id") for s in subs]
    save_json_file(STAGES_SETTINGS_PATH, settings)

    apply_saved_stages_settings()
    pipeline_mgr.stage_statuses[sub_id] = "idle"
    return {"status": "ok", "substage": new_sub}

@app.delete("/api/stages/telegram/substage/{substage_id}")
def delete_telegram_substage(substage_id: str):
    if substage_id in ["telegram_ats", "ats"] or substage_id == "tg_ats":
        raise HTTPException(status_code=400, detail="Нельзя удалить встроенный этап ATS")

    settings = load_json_file(STAGES_SETTINGS_PATH, {})
    if isinstance(settings, dict) and "telegram" in settings and isinstance(settings["telegram"].get("substages"), list):
        subs = [s for s in settings["telegram"]["substages"] if s.get("id") != substage_id and s.get("substage_id") != substage_id]
        settings["telegram"]["substages"] = subs
        settings["telegram"]["substages_order"] = [s.get("substage_id") or s.get("id") for s in subs]
        save_json_file(STAGES_SETTINGS_PATH, settings)

    if substage_id in STAGES_CONFIG:
        del STAGES_CONFIG[substage_id]
    if substage_id in pipeline_mgr.stage_statuses:
        del pipeline_mgr.stage_statuses[substage_id]

    apply_saved_stages_settings()
    return {"status": "ok", "deleted": substage_id}

@app.post("/api/stages/order")
def save_stage_order(req: SaveOrderRequest):
    order_ids = []
    settings = load_json_file(STAGES_SETTINGS_PATH, {})
    if not isinstance(settings, dict):
        settings = {}

    for s in req.stages:
        if isinstance(s, dict):
            sid = s.get("id")
            if sid and sid != "deferred":
                order_ids.append(sid)
                if sid not in settings:
                    settings[sid] = {}
                if "enabled" in s:
                    if sid in STAGES_CONFIG:
                        STAGES_CONFIG[sid]["enabled"] = s["enabled"]
                    settings[sid]["enabled"] = s["enabled"]
                if "period" in s:
                    p_val = str(s["period"])
                    if sid in STAGES_CONFIG:
                        STAGES_CONFIG[sid]["period"] = p_val
                    settings[sid]["period"] = p_val
                if "substages" in s and isinstance(s["substages"], list):
                    if sid in STAGES_CONFIG:
                        STAGES_CONFIG[sid]["substages"] = s["substages"]
                    settings[sid]["substages"] = s["substages"]
                    settings[sid]["substages_order"] = [sub.get("substage_id") or sub.get("id") for sub in s["substages"]]
        elif isinstance(s, str) and s != "deferred":
            order_ids.append(s)

    save_json_file(STAGES_ORDER_PATH, order_ids)
    save_json_file(STAGES_SETTINGS_PATH, settings)

    custom_list = load_custom_stages()
    custom_modified = False
    for cs in custom_list:
        cs_id = cs["id"]
        for s in req.stages:
            if isinstance(s, dict) and s.get("id") == cs_id and "enabled" in s:
                if cs.get("enabled") != s["enabled"]:
                    cs["enabled"] = s["enabled"]
                    custom_modified = True
    if custom_modified:
        save_json_file(CUSTOM_STAGES_PATH, custom_list)

    return {"status": "ok", "order": order_ids}

@app.get("/api/status")
def get_status():
    total_applications = db.get_vacancies_count()
    bot_interviews = db.get_bot_interviews()
    config = load_json_file(_data_path("config.json"), {})

    return {
        "is_running": pipeline_mgr.is_running,
        "current_stage": pipeline_mgr.current_stage,
        "stage_statuses": pipeline_mgr.stage_statuses,
        "total_applications": total_applications,
        "total_interviews": len(bot_interviews),
        "agent_version": AGENT_VERSION,
        "agent_commit": SERVER_BOOT_COMMIT[:7] if SERVER_BOOT_COMMIT else "",
        "config_summary": {
            "target_query": config.get("target_query", "Не указано"),
            "only_remote": config.get("only_remote", False),
            "min_salary": config.get("min_salary", None)
        }
    }

@app.get("/api/logs")
def get_logs(limit: int = 200):
    """Копия буфера логов для HTTP-опроса, когда WebSocket недоступен (например, LNA-ограничение Chrome на локальную сеть)."""
    capped = max(1, min(limit, pipeline_mgr.max_buffer_size))
    return {"logs": pipeline_mgr.logs_buffer[-capped:]}

@app.post("/api/logs/clear")
async def clear_logs():
    """Очищает буфер логов на мосту, чтобы после очистки они не возвращались при HTTP-опросе/переподключении WS."""
    pipeline_mgr.logs_buffer.clear()
    pipeline_mgr.log_seq = 0
    cleared_msg = {"type": "logs_cleared"}
    dead_ws = []
    for ws in pipeline_mgr.connected_websockets:
        try:
            await ws.send_json(cleared_msg)
        except Exception:
            dead_ws.append(ws)
    for ws in dead_ws:
        if ws in pipeline_mgr.connected_websockets:
            pipeline_mgr.connected_websockets.remove(ws)
    return {"status": "cleared"}

def compute_daily_stats():
    from collections import defaultdict

    def simplify_plat(p):
        p_lower = str(p).lower()
        if "headhunter" in p_lower or "hh.ru" in p_lower or "hh" in p_lower:
            return "HeadHunter"
        if "habr" in p_lower or "хабр" in p_lower:
            return "Хабр"
        if "linkedin" in p_lower:
            return "LinkedIn"
        if "getmatch" in p_lower:
            return "GetMatch"
        if "hirify" in p_lower:
            return "Hirify"
        if "telegram" in p_lower or "tg" in p_lower or "t.me" in p_lower:
            return "Telegram"
        if "gmail" in p_lower or "почта" in p_lower:
            return "Gmail"
        return "Другое"

    generic_companies = {
        "",
        "it-компания",
        "из поисковой выдачи",
        "работодатель",
        "компания",
        "неизвестно",
        "unknown",
    }
    repeat_skip_statuses = {
        "УЖЕ ОТКЛИКНУЛИСЬ",
        "УЖЕ_ОТКЛИКНУЛИСЬ",
        "РАНЕЕ ОТКАЗ",
    }

    def _norm_stat_text(val: Any) -> str:
        return " ".join(str(val or "").replace("\xa0", " ").split()).strip().lower()

    days = defaultdict(lambda: {
        "applied": 0,
        "scanned": 0,
        "platforms": defaultdict(lambda: {
            "applied": 0,
            "scanned": 0,
            "vacancies": []
        })
    })

    best_by_key = {}
    vacancies = db.get_all_vacancies()
    for idx, item in enumerate(vacancies):
        raw_dt = item.get("applied_at", "")
        if not raw_dt or len(raw_dt[:10]) != 10:
            continue
        plat = simplify_plat(item.get("platform") or item.get("url") or "")
        status_raw = str(item.get("status") or "").strip()
        status_upper = status_raw.upper()
        reason_raw = str(item.get("reason") or "").strip()

        is_manual = "ВРУЧНУЮ" in status_upper or bool(item.get("is_manual") or item.get("manual"))
        is_post_apply_rejection = (
            status_upper in ("МОЛЧАЛИВЫЙ_ОТКАЗ", "ОТКАЗ_В_ЧАТЕ")
            or status_upper.startswith("ОТКАЗ (")
            or status_upper.startswith("ОТКАЗ_")
        )
        is_applied = is_manual or "УСПЕШНО" in status_upper or "ОТПРАВЛЕН" in status_upper or is_post_apply_rejection
        if not is_applied and status_upper in repeat_skip_statuses:
            continue

        is_error = not is_applied and (
            "ОШИБК" in status_upper
            or "НЕ УДАЛОСЬ" in status_upper
            or "FAIL" in status_upper
            or "ERROR" in status_upper
            or "ОШИБК" in reason_raw.upper()
        )
        prio = 0 if is_applied else (1 if is_error else 2)

        norm_co = _norm_stat_text(item.get("company"))
        norm_ti = _norm_stat_text(item.get("title"))
        vac_url = (item.get("url") or "").strip()
        if norm_co not in generic_companies and norm_ti:
            dedup_key = ("tc", norm_co, norm_ti)
        else:
            dedup_key = ("url", db.canonical_url(vac_url) or vac_url or str(idx))

        prev = best_by_key.get(dedup_key)
        if prev is None or (prio, raw_dt) < (prev[0], prev[1]):
            best_by_key[dedup_key] = (prio, raw_dt, plat, is_applied, is_error, is_manual, item)

    for _, raw_dt, plat, is_applied, is_error, is_manual, item in best_by_key.values():
        d = raw_dt[:10]
        status_raw = str(item.get("status") or "").strip()
        reason_raw = str(item.get("reason") or "").strip()
        vac_url = (item.get("url") or "").strip()

        verdict_val = item.get("verdict") or ""
        cover_letter_val = item.get("cover_letter") or ""
        details_val = item.get("details") or ""
        if isinstance(details_val, list):
            details_val = "\n".join(str(s) for s in details_val)

        days[d]["scanned"] += 1
        days[d]["platforms"][plat]["scanned"] += 1
        if is_applied:
            days[d]["applied"] += 1
            days[d]["platforms"][plat]["applied"] += 1

        time_str = raw_dt[11:16] if len(raw_dt) >= 16 else ""

        days[d]["platforms"][plat]["vacancies"].append({
            "title": item.get("title") or "Вакансия",
            "company": item.get("company") or "Компания",
            "url": vac_url,
            "time": time_str,
            "date_time": raw_dt,
            "is_successful": is_applied,
            "is_error": is_error,
            "is_manual": is_manual,
            "score": str(item.get("score") or ""),
            "lang": item.get("lang") or "",
            "status": status_raw,
            "reason": reason_raw,
            "verdict": verdict_val,
            "cover_letter": cover_letter_val,
            "details": details_val
        })

    if not days:
        from datetime import date as _date, timedelta as _timedelta
        _today = _date.today()
        for _offset in range(7):
            days[(_today - _timedelta(days=_offset)).isoformat()]

    result = []
    sorted_days = sorted(days.keys(), reverse=True)[:14]
    for idx, d in enumerate(sorted_days):
        plat_dict = {}
        for plat_name, counts in days[d]["platforms"].items():
            v_list = counts.get("vacancies", [])
            def get_sort_prio(v):
                if v.get("is_successful") or v.get("is_manual"):
                    return 0
                if v.get("is_error"):
                    return 1
                return 2

            v_list_sorted = sorted(
                v_list,
                key=lambda x: x.get("date_time") or x.get("time") or "",
                reverse=True
            )
            v_list_sorted.sort(key=get_sort_prio)

            clean_vacancies = []
            for v in v_list_sorted:
                clean_vacancies.append({
                    "title": (v.get("title") or "Вакансия")[:100],
                    "company": (v.get("company") or "Компания")[:80],
                    "url": v.get("url") or "",
                    "time": v.get("time") or "",
                    "date_time": v.get("date_time") or "",
                    "is_successful": v.get("is_successful", False),
                    "is_error": v.get("is_error", False),
                    "is_manual": v.get("is_manual", False),
                    "score": str(v.get("score") or ""),
                    "lang": v.get("lang") or "",
                    "status": v.get("status") or "",
                    "reason": (v.get("reason") or "")[:120],
                    "verdict": (v.get("verdict") or "")[:250],
                    "cover_letter": (v.get("cover_letter") or "")[:250],
                    "details": (v.get("details") or "")[:250]
                })
            plat_dict[plat_name] = {
                "applied": counts["applied"],
                "scanned": counts["scanned"],
                "vacancies": clean_vacancies
            }

        deferred_counts = db.get_queue_counts()
        deferred_pending_items = db.get_pending_queue_items()
        clean_deferred_items = []
        for it in deferred_pending_items:
            it_title = it.get("title") or "Вакансия"
            it_letter = ensure_vacancy_in_cover_letter(it.get("cover_letter") or "", it_title, lang=it.get("lang") or None)
            clean_deferred_items.append({
                "id": it["id"],
                "source": it.get("source") or "",
                "channel_type": it.get("channel_type") or "",
                "target": it.get("target") or "",
                "vac_url": it.get("vac_url") or "",
                "title": it_title,
                "company": it.get("company") or "Компания",
                "score": str(it.get("score") or ""),
                "lang": it.get("lang") or "",
                "cover_letter": it_letter[:300],
                "created_at": it.get("created_at") or ""
            })

        day_stat_entry = {
            "date": d,
            "applied": days[d]["applied"],
            "scanned": days[d]["scanned"],
            "platforms": plat_dict
        }
        if idx == 0:
            day_stat_entry["deferred"] = {
                "total": sum(deferred_counts.values()),
                "counts": deferred_counts,
                "items": clean_deferred_items
            }

        result.append(day_stat_entry)
    return result

@app.get("/api/deferred_messages")
def get_deferred_messages(include_manual: bool = True, period: Optional[str] = None):
    if period is None:
        apply_saved_stages_settings()
        period = STAGES_CONFIG.get("deferred", {}).get("period", "all")

    counts = db.get_queue_counts(period=period, status="pending")
    manual_counts = db.get_queue_counts(period=period, status="manual")
    items = db.get_deferred_queue_items(period=period, include_manual=include_manual)
    clean_items = []
    for it in items:
        item_status = it.get("status") or "pending"
        it_title = it.get("title") or "Вакансия"
        it_letter = ensure_vacancy_in_cover_letter(it.get("cover_letter") or "", it_title, lang=it.get("lang") or None)
        clean_items.append({
            "id": it["id"],
            "source": it.get("source") or "",
            "channel_type": it.get("channel_type") or "",
            "target": it.get("target") or "",
            "vac_url": it.get("vac_url") or "",
            "title": it_title,
            "company": it.get("company") or "Компания",
            "score": str(it.get("score") or ""),
            "lang": it.get("lang") or "",
            "cover_letter": it_letter,
            "status": item_status,
            "is_manual": item_status == "manual",
            "error_msg": it.get("error_msg") or "",
            "created_at": it.get("created_at") or "",
            "updated_at": it.get("updated_at") or ""
        })
    return {
        "total": sum(counts.values()),
        "counts": counts,
        "manual_counts": manual_counts,
        "manual_total": sum(manual_counts.values()),
        "items": clean_items
    }

@app.post("/api/deferred_messages/{item_id}/manual")
async def toggle_deferred_message_manual(item_id: int, req: DeferredManualToggleRequest):
    updated = db.set_queue_item_manual(item_id, is_manual=req.is_manual)
    if not updated:
        raise HTTPException(status_code=404, detail="Отложенное сообщение не найдено")

    channel_type = (updated.get("channel_type") or "").lower()
    source_name = (updated.get("source") or "Отложенные").strip() or "Отложенные"
    channel_label = {
        "telegram": "Telegram",
        "email": "Email",
        "ats": "ATS",
        "failed": "Повтор",
    }.get(channel_type, "ATS")
    platform_label = f"{source_name.title()} ({channel_label})"
    vac_url = (updated.get("vac_url") or "").strip()
    target = (updated.get("target") or "").strip()

    track_url = vac_url or target
    if not vac_url and channel_type == "telegram" and target and not target.startswith("http"):
        clean_tg = target.lstrip("@")
        if clean_tg:
            track_url = f"https://t.me/{clean_tg}"

    if req.is_manual and track_url:
        try:
            raw_score = updated.get("score")
            parsed_score = int(raw_score) if raw_score is not None and str(raw_score).isdigit() and int(raw_score) > 0 else None
            db.mark_vacancy_manual(
                url=track_url,
                title=updated.get("title") or "Вакансия",
                company=updated.get("company") or "Компания",
                platform=platform_label,
                score=parsed_score,
                cover_letter=updated.get("cover_letter") or ""
            )
        except Exception as e:
            print(f"Ошибка фиксации ручного отклика для элемента очереди #{item_id}: {e}")
    elif not req.is_manual and track_url:
        try:
            db.revert_manual_vacancy_if_created(track_url)
        except Exception as e:
            print(f"Ошибка отката ручного отклика для элемента очереди #{item_id}: {e}")

    await pipeline_mgr.broadcast_stats()
    await pipeline_mgr.broadcast_stages()

    if req.is_manual:
        label = updated.get("title") or target or f"#{item_id}"
        await pipeline_mgr.broadcast_log(
            f"Отмечен ручной отклик [{channel_label}]: {label}",
            stage="MANUAL",
            level="success"
        )

    apply_saved_stages_settings()
    period = STAGES_CONFIG.get("deferred", {}).get("period", "all")
    counts = db.get_queue_counts(period=period, status="pending")
    manual_counts = db.get_queue_counts(period=period, status="manual")
    updated_daily_stats = compute_daily_stats()
    total_apps = db.get_vacancies_count()
    item_status = updated.get("status") or "pending"
    return {
        "status": "ok",
        "item": {
            "id": updated["id"],
            "source": updated.get("source") or "",
            "channel_type": updated.get("channel_type") or "",
            "target": updated.get("target") or "",
            "vac_url": updated.get("vac_url") or "",
            "title": updated.get("title") or "Вакансия",
            "company": updated.get("company") or "Компания",
            "score": str(updated.get("score") or ""),
            "lang": updated.get("lang") or "",
            "cover_letter": updated.get("cover_letter") or "",
            "status": item_status,
            "is_manual": item_status == "manual",
            "error_msg": updated.get("error_msg") or "",
            "created_at": updated.get("created_at") or "",
            "updated_at": updated.get("updated_at") or ""
        },
        "total": sum(counts.values()),
        "counts": counts,
        "manual_counts": manual_counts,
        "manual_total": sum(manual_counts.values()),
        "daily_stats": updated_daily_stats,
        "total_applied": total_apps
    }

@app.post("/api/deferred_messages/{item_id}/run")
async def run_single_deferred_message(item_id: int):
    if pipeline_mgr.is_running:
        raise HTTPException(status_code=400, detail="Пайплайн уже запущен")
    item = db.get_queue_item_by_id(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Отложенное сообщение не найдено")

    ch = (item.get("channel_type") or "ats").lower()
    if ch not in ("telegram", "email", "ats", "failed"):
        raise HTTPException(status_code=400, detail=f"Неподдерживаемый канал: {ch}")

    stage_id = f"deferred_{ch}"
    cmd = [PYTHON_EXEC, "-u", "agents/deferred_agent.py", "--channel", ch, "--item-id", str(item_id)]
    pipeline_mgr.start_single_stage_with_command(stage_id, cmd)
    return {"status": "started", "item_id": item_id, "stage": stage_id, "channel_type": ch}

@app.delete("/api/deferred_messages/{item_id}")
async def delete_deferred_message(item_id: int):
    removed = db.dismiss_queue_item(item_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Отложенное сообщение не найдено")

    await pipeline_mgr.broadcast_stats()
    await pipeline_mgr.broadcast_stages()
    label = removed.get("title") or removed.get("target") or f"#{item_id}"
    await pipeline_mgr.broadcast_log(
        f"Ссылка удалена из очереди отложенных сообщений: {label}",
        stage="DEFERRED",
        level="info"
    )

    apply_saved_stages_settings()
    period = STAGES_CONFIG.get("deferred", {}).get("period", "all")
    counts = db.get_queue_counts(period=period, status="pending")
    manual_counts = db.get_queue_counts(period=period, status="manual")
    return {
        "status": "ok",
        "deleted_id": item_id,
        "total": sum(counts.values()),
        "counts": counts,
        "manual_counts": manual_counts,
        "manual_total": sum(manual_counts.values())
    }


@app.get("/api/recurring_errors")
def get_recurring_errors(min_count: int = 2):
    from core import error_reporter
    return error_reporter.get_recurring_errors_payload(min_occurrences=max(1, int(min_count)))


@app.post("/api/recurring_errors/resolve")
def resolve_recurring_error(req: ResolveRecurringErrorRequest):
    import re
    from core import error_reporter
    sig = (req.error_signature or "").strip()
    if not sig:
        raise HTTPException(status_code=400, detail="error_signature обязателен")
    note = re.sub(r"^(?:FIX_SUMMARY\s*:?\s*)+", "", (req.resolution_note or "").strip(), flags=re.IGNORECASE).strip()
    if len(note) < 10:
        raise HTTPException(
            status_code=400,
            detail="Вставьте краткий отчёт от нейросети (FIX_SUMMARY) о том, что было исправлено (минимум 10 символов)",
        )
    ok = db.resolve_error_incident(sig, resolution_note=note)
    if not ok:
        raise HTTPException(status_code=404, detail="Инцидент ошибки не найден")
    error_reporter.generate_recurring_error_report(min_occurrences=2)
    return {"status": "ok", "resolved": sig, **error_reporter.get_recurring_errors_payload(min_occurrences=2)}


@app.post("/api/recurring_errors/dismiss")
def dismiss_recurring_error(req: DismissRecurringErrorRequest):
    from core import error_reporter
    sig = (req.error_signature or "").strip()
    if not sig:
        raise HTTPException(status_code=400, detail="error_signature обязателен")
    ok = db.dismiss_error_incident(sig)
    if not ok:
        raise HTTPException(status_code=404, detail="Инцидент ошибки не найден")
    return {"status": "ok", "dismissed": sig, **error_reporter.get_recurring_errors_payload(min_occurrences=2)}

@app.get("/api/stats")
def get_stats():
    total_applied = db.get_vacancies_count()
    bot_interviews = db.get_bot_interviews()
    daily_stats = compute_daily_stats()
    deferred_counts = db.get_queue_counts()
    
    recent_vacancies = db.get_all_vacancies()
    recent_applications = recent_vacancies[-15:] if len(recent_vacancies) >= 15 else recent_vacancies

    return {
        "total_applied": total_applied,
        "interviews_count": len(bot_interviews),
        "interviews": bot_interviews,
        "recent_applications": recent_applications,
        "daily_stats": daily_stats,
        "deferred": {
            "total": sum(deferred_counts.values()),
            "counts": deferred_counts
        }
    }

@app.post("/api/vacancies/mark_manual")
async def mark_manual_application(req: MarkManualApplicationRequest):
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL вакансии обязателен")

    from datetime import datetime
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    manual_status = "УСПЕШНО (ВРУЧНУЮ)"
    manual_reason = "Отклик успешно отправлен вручную пользователем"

    fallback_dt = f"{req.date} {now_dt.strftime('%H:%M:%S')}" if req.date else now_str
    db.mark_vacancy_manual(
        url=url,
        title=req.title or "Вакансия",
        company=req.company or "Компания",
        platform=req.platform or "Другое",
        fallback_date=fallback_dt
    )

    try:
        update_application_log(
            url=url,
            status=manual_status,
            reason=manual_reason,
            platform=req.platform,
            company=req.company,
            title=req.title,
            fallback_date=fallback_dt
        )
    except Exception as e:
        print(f"Ошибка вызова update_application_log: {e}")

    updated_daily_stats = compute_daily_stats()
    total_apps = db.get_vacancies_count()

    await pipeline_mgr.broadcast_stats()
    vac_label = req.title or url
    if req.company:
        vac_label = f"{vac_label} ({req.company})"
    await pipeline_mgr.broadcast_log(f"Отмечен ручной отклик на вакансию: {vac_label}", stage="MANUAL", level="success")

    return {
        "status": "ok",
        "url": url,
        "daily_stats": updated_daily_stats,
        "total_applied": total_apps
    }

@app.get("/api/check_llm")
def check_llm(deep: bool = False, target: Optional[str] = None):
    try:
        import importlib
        from core import check_llm_status
        importlib.reload(check_llm_status)
        from core import llm_tracker
        res = check_llm_status.get_llm_detailed_status(auto_fix=deep, run_inference=deep, target_model=target)
        res["activity"] = llm_tracker.get_runtime_state()
        res["message"] = (
            "Обе нейросети готовы (Text + Vision)"
            if res.get("both_ready")
            else ("Текстовая LLM готова" if res.get("ready") else "Нейросети недоступны (проверьте LM Studio)")
        )
        return res
    except Exception as e:
        return {"ready": False, "both_ready": False, "server_online": False, "message": str(e)}

@app.get("/api/check_llm_stream")
async def check_llm_stream(target: Optional[str] = None):
    """Потоковая проверка Bionic / LM Studio с трансляцией этапов в реальном времени."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def progress_cb(stage: str, label: str):
        loop.call_soon_threadsafe(
            queue.put_nowait,
            json.dumps({"type": "stage", "stage": stage, "label": label}, ensure_ascii=False) + "\n"
        )

    def _run_check():
        try:
            import importlib
            from core import check_llm_status
            importlib.reload(check_llm_status)
            from core import llm_tracker
            res = check_llm_status.get_llm_detailed_status(
                auto_fix=True,
                run_inference=True,
                target_model=target,
                progress_cb=progress_cb
            )
            res["activity"] = llm_tracker.get_runtime_state()
            res["message"] = (
                "Обе нейросети готовы (Text + Vision)"
                if res.get("both_ready")
                else ("Текстовая LLM готова" if res.get("ready") else "Нейросети недоступны (проверьте LM Studio)")
            )
            loop.call_soon_threadsafe(
                queue.put_nowait,
                json.dumps({"type": "result", "data": res}, ensure_ascii=False) + "\n"
            )
        except Exception as e:
            err_res = {"ready": False, "both_ready": False, "server_online": False, "bionic_online": False, "message": str(e)}
            loop.call_soon_threadsafe(
                queue.put_nowait,
                json.dumps({"type": "result", "data": err_res}, ensure_ascii=False) + "\n"
            )
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def event_generator():
        task = asyncio.create_task(asyncio.to_thread(_run_check))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():
                await task
            await pipeline_mgr.broadcast_llm_activity()

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson",
        headers=NO_CACHE_HEADERS
    )

@app.get("/api/llm_status")
def get_llm_status():
    try:
        import importlib
        from core import check_llm_status
        importlib.reload(check_llm_status)
        from core import llm_tracker
        res = check_llm_status.get_llm_detailed_status(auto_fix=False, run_inference=False)
        res["activity"] = llm_tracker.get_runtime_state()
        return res
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/available_models")
def get_available_models():
    """Список LLM-моделей, установленных в Bionic/LM Studio, и текущая активная модель."""
    try:
        import importlib
        from core import check_llm_status
        importlib.reload(check_llm_status)
        models = check_llm_status.list_available_models()
        cfg = check_llm_status.load_config()
        return {"models": models, "current": cfg.get("model_name", "")}
    except Exception as e:
        return {"models": [], "current": "", "error": str(e)}

class SwitchModelRequest(BaseModel):
    model_key: str

@app.post("/api/switch_model")
async def switch_model(req: SwitchModelRequest):
    """Переключение активной нейросети: выгрузка старой модели из памяти и загрузка новой.
    Стримит стадии через ndjson: {"type":"stage",...} затем {"type":"result",...}."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def progress_cb(stage: str, label: str):
        loop.call_soon_threadsafe(
            queue.put_nowait,
            json.dumps({"type": "stage", "stage": stage, "label": label}, ensure_ascii=False) + "\n"
        )

    def _run_switch():
        try:
            import importlib
            from core import check_llm_status
            importlib.reload(check_llm_status)
            from core import llm_tracker
            ok, message = check_llm_status.switch_active_model(req.model_key, progress_cb=progress_cb)
            res = {"switched": ok, "message": message}
            if ok:
                status = check_llm_status.get_llm_detailed_status(auto_fix=False, run_inference=False)
                res["status"] = status
            res["activity"] = llm_tracker.get_runtime_state()
            loop.call_soon_threadsafe(
                queue.put_nowait,
                json.dumps({"type": "result", "data": res}, ensure_ascii=False) + "\n"
            )
        except Exception as e:
            err_res = {"switched": False, "message": str(e)}
            loop.call_soon_threadsafe(
                queue.put_nowait,
                json.dumps({"type": "result", "data": err_res}, ensure_ascii=False) + "\n"
            )
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def event_generator():
        task = asyncio.create_task(asyncio.to_thread(_run_switch))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():
                await task
            await pipeline_mgr.broadcast_llm_activity()

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson",
        headers=NO_CACHE_HEADERS
    )

@app.post("/api/run")
async def run_pipeline(req: RunRequest):
    for cs in load_custom_stages():
        register_custom_stage(cs)
        if cs["id"] not in pipeline_mgr.stage_statuses:
            pipeline_mgr.stage_statuses[cs["id"]] = "idle"

    if req.single_stage:
        pipeline_mgr.start_single_stage(req.single_stage)
        return {"status": "started", "mode": "single", "stage": req.single_stage}
    else:
        raw_stages = req.stages or DEFAULT_STAGE_ORDER
        stages_to_run = [sid for sid in raw_stages if sid != "deferred"]
        pipeline_mgr.start_pipeline(stages_to_run)
        return {"status": "started", "mode": "pipeline", "stages": stages_to_run}

def _ndjson_stream_from_generator(gen_fn):
    """Оборачивает синхронный генератор событий онбординга в NDJSON StreamingResponse."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def _worker():
        try:
            for evt in gen_fn():
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    json.dumps(evt, ensure_ascii=False) + "\n",
                )
        except Exception as e:
            loop.call_soon_threadsafe(
                queue.put_nowait,
                json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n",
            )
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def event_generator():
        task = asyncio.create_task(asyncio.to_thread(_worker))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_generator(), media_type="application/x-ndjson", headers=NO_CACHE_HEADERS)


@app.get("/api/onboarding/status")
def onboarding_status():
    from core import onboarding
    return onboarding.get_onboarding_status(_data_dir())


@app.get("/api/onboarding/scan_llm")
def onboarding_scan_llm():
    from core import onboarding
    return onboarding.scan_local_llm_providers(_data_dir())


@app.get("/api/onboarding/scan_llm_stream")
async def onboarding_scan_llm_stream():
    from core import onboarding
    return _ndjson_stream_from_generator(
        lambda: onboarding.scan_local_llm_providers_stream(_data_dir())
    )


@app.post("/api/onboarding/setup_llm")
async def onboarding_setup_llm(req: OnboardingSetupLlmRequest):
    from core import onboarding
    return _ndjson_stream_from_generator(
        lambda: onboarding.setup_llm_provider_stream(
            _data_dir(),
            mode=req.mode,
            base_url=req.base_url,
            model_name=req.model_name,
        )
    )


@app.post("/api/onboarding/upload_resume")
async def onboarding_upload_resume(req: OnboardingResumeUploadRequest):
    import base64
    from core import onboarding

    file_bytes: Optional[bytes] = None
    if req.content_base64:
        try:
            file_bytes = base64.b64decode(req.content_base64)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Некорректный base64 файла: {e}")

    return _ndjson_stream_from_generator(
        lambda: onboarding.process_uploaded_resume_stream(
            _data_dir(),
            lang=req.lang,
            filename=req.filename,
            file_bytes=file_bytes,
            raw_text=req.raw_text,
        )
    )


@app.post("/api/onboarding/search_settings")
def onboarding_save_search_settings(req: OnboardingSearchSettingsRequest):
    from core import onboarding
    return onboarding.save_onboarding_search_settings(
        _data_dir(),
        search_queries=req.search_queries,
        target_query=req.target_query,
        city=req.city,
        only_remote=req.only_remote,
        min_salary=req.min_salary,
    )


@app.get("/api/resume_summary")
def get_resume_summary_endpoint():
    from core import onboarding
    return onboarding.get_resume_summary(_data_dir())


@app.post("/api/resume_summary/update")
def update_resume_summary_endpoint(req: ResumeSummaryUpdateRequest):
    from core import onboarding
    payload = req.model_dump(exclude_none=True)
    return onboarding.save_resume_summary_edits(_data_dir(), payload)


@app.get("/api/profiles")
def get_profiles_endpoint():
    from core import onboarding
    return onboarding.get_profiles_state(PROJECT_DIR)


@app.post("/api/profiles/switch")
async def switch_profile_endpoint(req: ProfileSwitchRequest):
    if pipeline_mgr.is_running:
        raise HTTPException(status_code=409, detail="Остановите запущенный пайплайн перед переключением профиля")
    from core import onboarding
    try:
        res = onboarding.switch_active_profile(PROJECT_DIR, req.profile_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _sync_profile_paths()
    apply_saved_stages_settings()
    for _cs in load_custom_stages():
        register_custom_stage(_cs)
    await pipeline_mgr.broadcast_status()
    await pipeline_mgr.broadcast_stages()
    await pipeline_mgr.broadcast_stats()
    return res


@app.post("/api/profiles/reset_sandbox")
async def reset_sandbox_profile_endpoint():
    if pipeline_mgr.is_running:
        raise HTTPException(status_code=409, detail="Остановите запущенный пайплайн перед сбросом Профиля 2")
    from core import onboarding
    res = onboarding.reset_sandbox_profile(PROJECT_DIR)
    _sync_profile_paths()
    apply_saved_stages_settings()
    await pipeline_mgr.broadcast_status()
    await pipeline_mgr.broadcast_stages()
    await pipeline_mgr.broadcast_stats()
    return res


@app.post("/api/stop")
async def stop_pipeline():
    await pipeline_mgr.stop()
    return {"status": "stopped"}

@app.post("/api/shutdown")
async def shutdown_server():
    """Мгновенно останавливает пайплайн, выгружает модели нейросетей из памяти, закрывает браузеры и завершает работу сервера."""
    if pipeline_mgr.is_running:
        await pipeline_mgr.stop()
    release_all_system_resources()
    loop = asyncio.get_running_loop()
    loop.call_later(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM))
    return {"status": "shutting_down", "message": "Сервер останавливается, память освобождена"}

@app.post("/api/cleanup")
def force_cleanup():
    cleanup_browser_processes()
    removed_clones = cleanup_chrome_code_sign_clones()
    return {"status": "cleaned", "removed_chrome_clones": removed_clones}

@app.post("/api/login")
async def launch_login(req: LoginRequest):
    asyncio.create_task(pipeline_mgr.run_login_flow(req.stage_id))
    return {"status": "login_started", "stage": req.stage_id}

class TerminalInputPayload(BaseModel):
    input: str

@app.post("/api/terminal/input")
async def terminal_input(payload: TerminalInputPayload):
    """Принимает ввод из веб-терминала и отправляет в stdin запущенного процесса."""
    ok = await pipeline_mgr.send_input(payload.input)
    return {"status": "ok" if ok else "process_not_running"}

class BrowserFrameInput(BaseModel):
    frame: Optional[str] = None
    url: Optional[str] = None
    title: Optional[str] = None
    company: Optional[str] = None
    action: Optional[str] = None
    score: Optional[float] = None
    platform: Optional[str] = None

@app.get("/api/browser/state")
async def get_browser_state():
    return pipeline_mgr.current_browser_state

@app.post("/api/browser/frame")
async def post_browser_frame(payload: BrowserFrameInput):
    data = {k: v for k, v in payload.dict().items() if v is not None}
    await pipeline_mgr.broadcast_browser_state(data)
    pending = await pipeline_mgr.pop_interactions()
    return {"status": "ok", "interactions": pending}

class BrowserInteractPayload(BaseModel):
    type: str = "click"
    x: Optional[int] = None
    y: Optional[int] = None
    text: Optional[str] = None
    key: Optional[str] = None
    deltaX: Optional[float] = None
    deltaY: Optional[float] = None

@app.post("/api/browser/interact")
async def handle_browser_interact(payload: BrowserInteractPayload):
    """Принимает клик, прокрутку или ввод клавиш от пользователя и сохраняет в очередь для активного браузера."""
    try:
        await pipeline_mgr.add_interaction(payload.dict())
        return {"status": "ok", "enqueued": True}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/api/browser/latest_screenshot")
async def get_latest_screenshot():
    """Возвращает самый свежий снимок экрана отклика или формы из текущей сессии."""
    try:
        frame_b64 = pipeline_mgr.current_browser_state.get("frame")
        if frame_b64:
            import base64
            from fastapi import Response
            img_bytes = base64.b64decode(frame_b64)
            return Response(content=img_bytes, media_type="image/jpeg", headers=NO_CACHE_HEADERS)
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="Скриншот еще не сформирован")

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    origin = websocket.headers.get("origin", "")
    client_host = websocket.client.host if websocket.client else ""
    require_token = _requires_bridge_token(origin, client_host)
    if require_token:
        provided = (websocket.query_params.get("token") or "").strip()
        if not provided or not secrets.compare_digest(provided, BRIDGE_TOKEN):
            await websocket.close(code=4401)
            return

    await websocket.accept()
    pipeline_mgr.connected_websockets.append(websocket)
    try:
        total_applications = db.get_vacancies_count()
        bot_interviews = db.get_bot_interviews()
        qa_data = load_json_file(_data_path("qa_answers.json"), {"answers": []})

        llm_stat = {}
        try:
            import importlib
            from core import check_llm_status
            importlib.reload(check_llm_status)
            from core import llm_tracker
            llm_stat = check_llm_status.get_llm_detailed_status(auto_fix=False, run_inference=False)
            llm_stat["activity"] = llm_tracker.get_runtime_state()
        except Exception:
            pass

        stages_payload = get_stages()
        await websocket.send_json({
            "type": "init",
            "logs": pipeline_mgr.logs_buffer[-200:],
            "is_running": pipeline_mgr.is_running,
            "current_stage": pipeline_mgr.current_stage,
            "stage_statuses": pipeline_mgr.stage_statuses,
            "stages": stages_payload.get("stages", []),
            "deferred": stages_payload.get("deferred"),
            "daily_stats": compute_daily_stats(),
            "total_applications": total_applications,
            "interviews": bot_interviews,
            "qa_answers": qa_data.get("answers", []),
            "llm_status": llm_stat,
            "browser_state": pipeline_mgr.current_browser_state
        })
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
            else:
                try:
                    msg = json.loads(data)
                    if isinstance(msg, dict) and msg.get("type") == "input":
                        await pipeline_mgr.send_input(msg.get("text", ""))
                except Exception:
                    pass
    except WebSocketDisconnect:
        if websocket in pipeline_mgr.connected_websockets:
            pipeline_mgr.connected_websockets.remove(websocket)
    except Exception:
        if websocket in pipeline_mgr.connected_websockets:
            pipeline_mgr.connected_websockets.remove(websocket)

@app.get("/api/diagnostics")
async def get_diagnostics():
    """Возвращает информацию о состоянии системы, процессах и логах запуска."""
    launch_logs = []
    if LAUNCH_LOG_PATH.exists():
        try:
            with open(LAUNCH_LOG_PATH, "r", encoding="utf-8") as f:
                launch_logs = [line.strip() for line in f.readlines()[-40:] if line.strip()]
        except Exception:
            pass

    server_log_file = PROJECT_DIR / "studio_server.log"
    server_errors = []
    if server_log_file.exists():
        try:
            with open(server_log_file, "r", encoding="utf-8") as f:
                lines = f.readlines()[-30:]
                server_errors = [l.strip() for l in lines if any(k in l.lower() for k in ["error", "exception", "failed", "errno", "traceback"])]
        except Exception:
            pass

    dist_index = dist_path / "index.html"
    dist_mtime = dist_index.stat().st_mtime if dist_index.exists() else 0

    return {
        "status": "ok",
        "pid": os.getpid(),
        "port": int(os.environ.get("PORT", 8000)),
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
        "frontend_build_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(dist_mtime)) if dist_mtime else None,
        "launch_logs": launch_logs,
        "recent_server_errors": server_errors
    }

def _frontend_build_needed(frontend_dir: Optional[Path] = None) -> bool:
    """True, если в frontend/src есть файлы новее последней сборки dist (аналогия launcher.check_and_build_frontend)."""
    base = frontend_dir or (PROJECT_DIR / "frontend")
    src_dir = base / "src"
    dist_index = base / "dist" / "index.html"
    if not dist_index.exists():
        return True
    if not src_dir.exists():
        return False
    dist_mtime = dist_index.stat().st_mtime
    for root, _, files in os.walk(src_dir):
        for name in files:
            f_path = Path(root) / name
            if f_path.suffix in [".ts", ".tsx", ".js", ".jsx", ".css", ".html"] and f_path.stat().st_mtime > dist_mtime:
                return True
    return False

async def _run_frontend_build() -> tuple:
    """npm run build в frontend/; возвращает (успех, вывод)."""
    frontend_dir = PROJECT_DIR / "frontend"
    try:
        build_kwargs: Dict[str, Any] = {
            "cwd": str(frontend_dir),
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
        }
        if sys.platform == "win32":
            build_kwargs["creationflags"] = _win_no_window_flags()
        proc = await asyncio.create_subprocess_exec(
            _resolve_npm_executable(), "run", "build",
            **build_kwargs,
        )
        stdout, _ = await proc.communicate()
        return proc.returncode == 0, stdout.decode("utf-8", errors="replace")
    except Exception as e:
        return False, str(e)

@app.post("/api/rebuild_frontend")
async def rebuild_frontend():
    """Запускает компиляцию фронтенда через npm run build."""
    frontend_dir = PROJECT_DIR / "frontend"
    if not frontend_dir.exists():
        raise HTTPException(status_code=404, detail="Папка frontend не найдена")

    ok, output = await _run_frontend_build()
    if ok:
        await pipeline_mgr.broadcast_log("Фронтенд успешно пересобран (npm run build)", "STUDIO", "success")
        return {"status": "success", "output": output}
    await pipeline_mgr.broadcast_log(f"Ошибка сборки фронтенда:\n{output}", "STUDIO", "error")
    return {"status": "error", "output": output}

def _spawn_restarted_server(delay_seconds: float = 2.0) -> None:
    """Поднимает отсроченный detached-процесс нового сервера с тем же портом/режимом (после остановки текущего)."""
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    keep_alive = bool(os.environ.get("JOB_AGENT_KEEP_ALIVE"))
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if sys.platform == "win32":
        target_cmd = [
            sys.executable,
            "-u",
            str(PROJECT_DIR / "app_server.py"),
            "--port",
            str(port),
            "--host",
            host,
        ]
        if keep_alive:
            target_cmd.append("--bridge")
        helper = "\n".join([
            "import socket, subprocess, sys, time",
            "delay = float(sys.argv[1])",
            "port = int(sys.argv[2])",
            "log_path = sys.argv[3]",
            "cmd = sys.argv[4:]",
            "time.sleep(delay)",
            "deadline = time.time() + 5.0",
            "while time.time() < deadline:",
            "    try:",
            "        with socket.create_connection(('127.0.0.1', port), timeout=0.3):",
            "            time.sleep(0.25)",
            "    except OSError:",
            "        break",
            "flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) | getattr(subprocess, 'CREATE_NO_WINDOW', 0)",
            "lf = open(log_path, 'a', encoding='utf-8')",
            "subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, creationflags=flags)",
        ])
        win_flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                helper,
                str(delay_seconds),
                str(port),
                str(PROJECT_DIR / "studio_server.log"),
                *target_cmd,
            ],
            cwd=str(PROJECT_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=win_flags,
        )
    else:
        cmd = (
            f"sleep {delay_seconds} && exec {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(PROJECT_DIR / 'app_server.py'))} --port {port} --host {shlex.quote(host)}"
        )
        if keep_alive:
            cmd += " --bridge"
        with open(PROJECT_DIR / "studio_server.log", "a", encoding="utf-8") as log_file:
            subprocess.Popen(
                ["/bin/sh", "-c", cmd],
                cwd=str(PROJECT_DIR),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
    with open(LAUNCH_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"=== Перезапуск агента из интерфейса ({time.strftime('%Y-%m-%d %H:%M:%S')}) ===\n")

@app.post("/api/restart_agent")
async def restart_agent():
    """Перезапуск сервера с актуальным кодом: стоп пайплайна, пересборка UI при изменении src, detached-рестарт процесса."""
    if pipeline_mgr.is_running:
        await pipeline_mgr.stop()

    if _frontend_build_needed():
        ok, output = await _run_frontend_build()
        if ok:
            await pipeline_mgr.broadcast_log("UI пересобран перед перезапуском агента", "STUDIO", "success")
        else:
            await pipeline_mgr.broadcast_log(f"Сборка UI перед перезапуском не удалась:\n{output}", "STUDIO", "error")

    _spawn_restarted_server()
    _schedule_self_shutdown()
    return {"status": "restarting", "message": "Агент перезапускается с актуальным кодом"}


def _check_and_apply_agent_update_stream(
    project_dir: Path = PROJECT_DIR,
    boot_commit: Optional[str] = None,
    is_busy: bool = False,
):
    """
    Потоковая проверка и автообновление локального агента на Шаге 1:
    - Проверяет наличие новых коммитов на origin/<branch> (git fetch + git pull --ff-only) при чистом рабочем дереве.
    - Если код на диске обновился (pull или сменился HEAD со времени старта сервера) — сигнализирует о перезапуске.
    - При офлайне, отсутствии git или локальных незакоммиченных правках завершается безопасно без ошибок.
    """
    yield {"type": "stage", "stage": "check", "progress": 30, "label": "Проверка версии агента..."}

    if is_busy:
        yield {
            "type": "result",
            "updated": False,
            "restarting": False,
            "commits": 0,
            "status": "busy",
            "progress": 100,
            "label": "Агент активен",
        }
        return

    if not (project_dir / ".git").exists():
        yield {
            "type": "result",
            "updated": False,
            "restarting": False,
            "commits": 0,
            "status": "no_git",
            "progress": 100,
            "label": "Агент актуален",
        }
        return

    git_bin = _resolve_git_executable()
    win_flags = _win_no_window_flags()
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def _git(args: List[str], timeout: float = 15.0):
        return subprocess.run(
            [git_bin, *args],
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=git_env,
            creationflags=win_flags,
        )

    eff_boot = SERVER_BOOT_COMMIT if boot_commit is None else boot_commit
    head_before = _get_git_head_sha(project_dir)
    need_restart = bool(eff_boot and head_before and head_before != eff_boot)
    updated = False
    commits_pulled = 0

    try:
        # Игнорируем неотслеживаемые рантайм-файлы (Thumbs.db, временные файлы и т.п.),
        # чтобы они никогда не блокировали автообновление у пользователей; локальные правки
        # отслеживаемых файлов кода по-прежнему защищены.
        st_res = _git(["status", "--porcelain", "--untracked-files=no"], timeout=5.0)
        is_clean = (st_res.returncode == 0 and not st_res.stdout.strip())
    except Exception:
        is_clean = False

    if is_clean:
        try:
            br_res = _git(["rev-parse", "--abbrev-ref", "HEAD"], timeout=4.0)
            branch = br_res.stdout.strip() if br_res.returncode == 0 else ""
            if branch and branch != "HEAD":
                yield {"type": "stage", "stage": "fetch", "progress": 50, "label": "Проверка обновлений..."}
                fetch_res = _git(["fetch", "origin", branch], timeout=20.0)
                if fetch_res.returncode == 0:
                    cnt_res = _git(["rev-list", "--count", f"HEAD..origin/{branch}"], timeout=5.0)
                    behind = int(cnt_res.stdout.strip()) if cnt_res.returncode == 0 and cnt_res.stdout.strip().isdigit() else 0
                    if behind > 0:
                        yield {
                            "type": "stage",
                            "stage": "pull",
                            "progress": 68,
                            "label": f"Загрузка обновлений агента ({behind})...",
                        }
                        pull_res = _git(["pull", "--ff-only", "origin", branch], timeout=45.0)
                        if pull_res.returncode == 0:
                            head_after = _get_git_head_sha(project_dir)
                            if head_after and head_after != head_before:
                                updated = True
                                need_restart = True
                                commits_pulled = behind
                                diff_res = _git(["diff", "--name-only", head_before, head_after], timeout=5.0)
                                changed_files = diff_res.stdout.splitlines() if diff_res.returncode == 0 else []
                                if "requirements.txt" in changed_files:
                                    yield {
                                        "type": "stage",
                                        "stage": "deps",
                                        "progress": 80,
                                        "label": "Обновление зависимостей агента...",
                                    }
                                    try:
                                        py_exec = _resolve_python_executable(project_dir)
                                        subprocess.run(
                                            [py_exec, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                                            cwd=str(project_dir),
                                            capture_output=True,
                                            timeout=180,
                                            creationflags=win_flags,
                                        )
                                        req_diff = _git(["diff", head_before, head_after, "--", "requirements.txt"], timeout=5.0)
                                        if req_diff.returncode == 0 and "playwright" in req_diff.stdout.lower():
                                            subprocess.run(
                                                [py_exec, "-m", "playwright", "install", "chromium"],
                                                cwd=str(project_dir),
                                                capture_output=True,
                                                timeout=240,
                                                creationflags=win_flags,
                                            )
                                    except Exception:
                                        pass
                                if any(f.startswith("frontend/src/") or f == "frontend/package.json" for f in changed_files) and _frontend_build_needed():
                                    yield {
                                        "type": "stage",
                                        "stage": "build",
                                        "progress": 88,
                                        "label": "Обновление интерфейса...",
                                    }
                                    try:
                                        npm_bin = _resolve_npm_executable()
                                        if "frontend/package.json" in changed_files:
                                            subprocess.run(
                                                [npm_bin, "install", "--silent"],
                                                cwd=str(project_dir / "frontend"),
                                                capture_output=True,
                                                timeout=120,
                                                creationflags=win_flags,
                                            )
                                        subprocess.run(
                                            [npm_bin, "run", "build"],
                                            cwd=str(project_dir / "frontend"),
                                            capture_output=True,
                                            timeout=90,
                                            creationflags=win_flags,
                                        )
                                    except Exception:
                                        pass
        except Exception:
            pass

    if need_restart:
        yield {
            "type": "stage",
            "stage": "restart",
            "progress": 94,
            "label": "Перезапуск агента с новой версией...",
        }
        yield {
            "type": "result",
            "updated": updated,
            "restarting": True,
            "commits": commits_pulled,
            "status": "restarting",
            "progress": 96,
            "label": "Агент обновлён, перезапуск...",
        }
        return

    yield {
        "type": "result",
        "updated": False,
        "restarting": False,
        "commits": 0,
        "status": "up_to_date" if is_clean else "local_changes",
        "progress": 100,
        "label": "Агент актуален",
    }


@app.post("/api/agent/check_update_stream")
async def check_agent_update_stream():
    """Проверяет обновления локального агента и при наличии изменений автоматически обновляет и перезапускает его."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    should_restart = {"flag": False}

    def _worker():
        try:
            for event in _check_and_apply_agent_update_stream(
                project_dir=PROJECT_DIR,
                boot_commit=SERVER_BOOT_COMMIT,
                is_busy=pipeline_mgr.is_running,
            ):
                if event.get("type") == "result" and event.get("restarting"):
                    should_restart["flag"] = True
                line = json.dumps(event, ensure_ascii=False) + "\n"
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except Exception as e:
            err_line = json.dumps(
                {
                    "type": "result",
                    "updated": False,
                    "restarting": False,
                    "commits": 0,
                    "status": "error",
                    "progress": 100,
                    "label": "Агент готов",
                    "error": str(e),
                },
                ensure_ascii=False,
            ) + "\n"
            loop.call_soon_threadsafe(queue.put_nowait, err_line)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def event_generator():
        task = asyncio.create_task(asyncio.to_thread(_worker))
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():
                task.cancel()
            if should_restart["flag"]:
                _spawn_restarted_server()
                _schedule_self_shutdown(delay=0.6)

    return StreamingResponse(event_generator(), media_type="application/x-ndjson", headers=NO_CACHE_HEADERS)

def _schedule_self_shutdown(delay: float = 0.5) -> None:
    """Завершает текущий процесс сервера после ответа клиенту (новый процесс уже поднят с задержкой)."""
    loop = asyncio.get_running_loop()
    loop.call_later(delay, lambda: os.kill(os.getpid(), signal.SIGTERM))

dist_path = PROJECT_DIR / "frontend" / "dist"
if dist_path.exists():
    app.mount("/assets", StaticFiles(directory=str(dist_path / "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        file = dist_path / full_path
        if file.exists() and file.is_file():
            if file.suffix in [".html", ".htm"]:
                return FileResponse(file, headers=NO_CACHE_HEADERS)
            return FileResponse(file)
        return FileResponse(dist_path / "index.html", headers=NO_CACHE_HEADERS)

if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser(description="HH Job Agent Studio Backend")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    parser.add_argument("--host", type=str, default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument(
        "--bridge",
        action="store_true",
        help="Режим локального моста для внешнего фронтенда (отключает автозавершение при простое)",
    )
    args, _ = parser.parse_known_args()
    os.environ["PORT"] = str(args.port)
    if args.bridge:
        os.environ["JOB_AGENT_KEEP_ALIVE"] = "1"
    print(f"Запуск HH Job Agent Studio на http://{args.host}:{args.port}")
    print(f"Bridge Token (для подключения с Vercel и по Wi-Fi): {BRIDGE_TOKEN}")
    uvicorn.run("app_server:app", host=args.host, port=args.port, reload=False)
