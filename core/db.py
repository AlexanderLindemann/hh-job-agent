"""
Database module for HH Job Agent.
Provides robust, high-performance SQLite storage with WAL mode, transactions,
and thread/process concurrency safety.
"""

import os
import re
import json
import atexit
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple

PROJECT_DIR = Path(__file__).resolve().parent.parent


def _resolve_initial_data_dir() -> Path:
    env_dir = os.environ.get("JOB_AGENT_DATA_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    active_file = PROJECT_DIR / ".active_profile"
    if active_file.exists():
        try:
            pid = active_file.read_text(encoding="utf-8").strip()
            if pid == "profile_2":
                p = PROJECT_DIR / "profiles" / "profile_2"
                p.mkdir(parents=True, exist_ok=True)
                return p
        except Exception:
            pass
    return PROJECT_DIR


DATA_DIR = _resolve_initial_data_dir()
DB_PATH = DATA_DIR / "job_agent.db"


def get_active_profile_id() -> str:
    active_file = PROJECT_DIR / ".active_profile"
    if active_file.exists():
        try:
            if active_file.read_text(encoding="utf-8").strip() == "profile_2":
                return "profile_2"
        except Exception:
            pass
    if Path(DATA_DIR).resolve() == (PROJECT_DIR / "profiles" / "profile_2").resolve():
        return "profile_2"
    return "profile_1"


def get_data_path(filename: str) -> Path:
    return Path(DATA_DIR) / filename


def set_active_data_dir(new_dir: Path) -> None:
    """Безопасно переключает активный каталог данных и SQLite-базу без потери данных других профилей."""
    global DATA_DIR, DB_PATH
    close_thread_connection()
    target = Path(new_dir)
    target.mkdir(parents=True, exist_ok=True)
    DATA_DIR = target
    DB_PATH = target / "job_agent.db"
    os.environ["JOB_AGENT_DATA_DIR"] = str(target)
    init_db()

_local = threading.local()
_pool_lock = threading.Lock()
_conn_pool: List[sqlite3.Connection] = []
_pool_key: Optional[Tuple[int, str]] = None
_MAX_POOL_SIZE = 4


def _open_new_connection(target_db: str, timeout: float = 30.0) -> sqlite3.Connection:
    conn = sqlite3.connect(target_db, timeout=timeout, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _safe_close_conn(conn: Optional[sqlite3.Connection]) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _acquire_pooled_connection(target_db: str, timeout: float = 30.0) -> sqlite3.Connection:
    global _pool_key
    key = (os.getpid(), target_db)
    stale_to_close: List[sqlite3.Connection] = []
    reused: Optional[sqlite3.Connection] = None

    with _pool_lock:
        if _pool_key != key:
            # После fork или смены DB_PATH очищаем старые соединения;
            # после fork в дочернем процессе закрывать чужие соединения не нужно.
            if _pool_key is not None and _pool_key[0] == key[0]:
                stale_to_close = list(_conn_pool)
            _conn_pool.clear()
            _pool_key = key
        if _conn_pool:
            reused = _conn_pool.pop()

    for old_conn in stale_to_close:
        _safe_close_conn(old_conn)

    if reused is not None:
        return reused
    return _open_new_connection(target_db, timeout=timeout)


def _release_pooled_connection(conn: sqlite3.Connection, key: Tuple[int, str], broken: bool = False) -> None:
    if broken:
        _safe_close_conn(conn)
        return
    current_key = (os.getpid(), str(DB_PATH))
    if key != current_key:
        _safe_close_conn(conn)
        return

    keep = False
    with _pool_lock:
        if _pool_key == current_key and len(_conn_pool) < _MAX_POOL_SIZE:
            _conn_pool.append(conn)
            keep = True
    if not keep:
        _safe_close_conn(conn)


@contextmanager
def get_connection(timeout: float = 30.0):
    """
    Ограниченный пул SQLite-соединений с поддержкой вложенных вызовов внутри одного потока.

    Почему это важно для FastAPI/anyio на Python 3.14:
    anyio.WorkerThread регулярно создаёт и уничтожает простаивающие потоки (MAX_IDLE_TIME=10s).
    Хранение соединений в threading.local() без явного возврата приводило к зависанию
    сотен незакрытых FD (.db + -wal) до прохода GC и исчерпанию лимита maxfiles=256 на macOS.
    Здесь поток держит ссылку только на время блока `with`, после чего соединение возвращается
    в ограниченный пул (<= _MAX_POOL_SIZE) или явно закрывается.
    """
    key = (os.getpid(), str(DB_PATH))
    active_conn: Optional[sqlite3.Connection] = getattr(_local, "active_conn", None)
    active_key: Optional[Tuple[int, str]] = getattr(_local, "active_key", None)

    if active_conn is not None and active_key == key:
        _local.depth = getattr(_local, "depth", 1) + 1
        try:
            yield active_conn
        finally:
            _local.depth = max(0, getattr(_local, "depth", 1) - 1)
        return

    conn = _acquire_pooled_connection(key[1], timeout=timeout)
    _local.active_conn = conn
    _local.active_key = key
    _local.depth = 1
    broken = False
    try:
        yield conn
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            broken = True
        if isinstance(exc, sqlite3.Error):
            broken = True
        raise
    finally:
        _local.active_conn = None
        _local.active_key = None
        _local.depth = 0
        _release_pooled_connection(conn, key, broken=broken)


def close_thread_connection():
    """Закрывает активное соединение текущего потока и все простаивающие соединения в пуле."""
    global _pool_key
    active = getattr(_local, "active_conn", None)
    if active is not None:
        _safe_close_conn(active)
        _local.active_conn = None
        _local.active_key = None
        _local.depth = 0

    with _pool_lock:
        pooled = list(_conn_pool)
        _conn_pool.clear()
        _pool_key = None
    for conn in pooled:
        _safe_close_conn(conn)


def check_db_health(timeout: float = 2.0) -> Tuple[bool, str]:
    """Быстрая проверка доступности SQLite для /api/health."""
    try:
        with get_connection(timeout=timeout) as conn:
            conn.execute("SELECT 1").fetchone()
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


atexit.register(close_thread_connection)

def canonical_url(url: Optional[str]) -> str:
    """Нормализует URL вакансии для точного сопоставления между платформами."""
    if not url:
        return ""
    u = str(url).strip()
    
    m_hh = re.search(r'/vacancy/(\d+)', u)
    if m_hh:
        return f"https://hh.ru/vacancy/{m_hh.group(1)}"
        
    m_li = re.search(r'jobs/view/(\d+)', u)
    if m_li:
        return f"https://www.linkedin.com/jobs/view/{m_li.group(1)}"

    m_li_act = re.search(r'linkedin\.com/.*?(?:urn:li:activity:|posts/[^?#]+-)(\d{15,22})(?:[-/?#]|$)', u, flags=re.IGNORECASE)
    if m_li_act:
        return f"https://www.linkedin.com/feed/update/urn:li:activity:{m_li_act.group(1)}"
        
    m_gm = re.search(r'getmatch\.ru/vacancies/(\d+)', u, flags=re.IGNORECASE)
    if m_gm:
        return f"https://getmatch.ru/vacancies/{m_gm.group(1)}"

    m_hb = re.search(r'(?:career\.habr\.com|^)/vacancies/(\d+)', u, flags=re.IGNORECASE)
    if m_hb:
        return f"https://career.habr.com/vacancies/{m_hb.group(1)}"
        
    c = re.sub(r'^https?://(www\.)?', '', u, flags=re.IGNORECASE).split('?')[0].rstrip('/').lower()
    return f"norm://{c}" if c else u


def init_db():
    """Инициализирует схему таблиц и индексы."""
    with get_connection() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS vacancies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            canonical_url TEXT,
            platform TEXT,
            title TEXT,
            company TEXT,
            score INTEGER DEFAULT 0,
            lang TEXT DEFAULT 'ru',
            status TEXT,
            reason TEXT,
            verdict TEXT,
            cover_letter TEXT,
            applied_at TEXT,
            updated_at TEXT,
            is_manual INTEGER DEFAULT 0,
            details TEXT,
            ext_urls TEXT,
            extra_data TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_vacancies_canonical_url ON vacancies(canonical_url);
        CREATE INDEX IF NOT EXISTS idx_vacancies_status ON vacancies(status);
        CREATE INDEX IF NOT EXISTS idx_vacancies_applied_at ON vacancies(applied_at);
        CREATE INDEX IF NOT EXISTS idx_vacancies_platform ON vacancies(platform);

        CREATE TABLE IF NOT EXISTS chat_states (
            url TEXT PRIMARY KEY NOT NULL,
            chat_id TEXT,
            platform TEXT,
            company TEXT,
            title TEXT,
            status TEXT,
            remind_count INTEGER DEFAULT 0,
            last_checked_at TEXT,
            next_check_not_before TEXT,
            notes TEXT,
            last_incoming_hash TEXT,
            last_incoming_text TEXT,
            last_msg_snippet TEXT,
            last_msg_time TEXT,
            extra_data TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_chat_states_status ON chat_states(status);
        CREATE INDEX IF NOT EXISTS idx_chat_states_chat_id ON chat_states(chat_id);

        CREATE TABLE IF NOT EXISTS bot_interviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company TEXT,
            vacancy TEXT,
            url TEXT,
            chat_url TEXT,
            chat_id TEXT,
            message TEXT,
            reason TEXT,
            timestamp TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_bot_interviews_url ON bot_interviews(url);

        CREATE TABLE IF NOT EXISTS employer_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            question TEXT,
            answer TEXT,
            timestamp TEXT,
            UNIQUE(question, answer)
        );

        CREATE INDEX IF NOT EXISTS idx_questions_timestamp ON employer_questions(timestamp);

        CREATE TABLE IF NOT EXISTS gmail_threads (
            thread_id TEXT PRIMARY KEY NOT NULL,
            status TEXT,
            company TEXT,
            subject TEXT,
            processed_at TEXT,
            extra_data TEXT
        );

        CREATE TABLE IF NOT EXISTS telegram_contacts (
            username TEXT PRIMARY KEY NOT NULL,
            status TEXT,
            reason TEXT,
            updated_at TEXT,
            extra_data TEXT
        );

        CREATE TABLE IF NOT EXISTS multichannel_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT DEFAULT 'hirify',
            channel_type TEXT NOT NULL,
            target TEXT NOT NULL,
            vac_url TEXT NOT NULL,
            title TEXT,
            company TEXT,
            cover_letter TEXT,
            pdf_path TEXT,
            score INTEGER DEFAULT 0,
            lang TEXT DEFAULT 'ru',
            status TEXT DEFAULT 'pending',
            error_msg TEXT,
            created_at TEXT,
            updated_at TEXT,
            UNIQUE(source, channel_type, target, vac_url)
        );

        CREATE INDEX IF NOT EXISTS idx_mc_queue_status ON multichannel_queue(status);
        CREATE INDEX IF NOT EXISTS idx_mc_queue_channel ON multichannel_queue(channel_type);
        CREATE INDEX IF NOT EXISTS idx_mc_queue_source ON multichannel_queue(source);

        CREATE TABLE IF NOT EXISTS ats_playbooks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playbook_key TEXT UNIQUE NOT NULL,
            domain TEXT NOT NULL,
            ats_family TEXT DEFAULT '',
            scope TEXT DEFAULT 'full',
            playbook_json TEXT NOT NULL,
            success_count INTEGER DEFAULT 0,
            partial_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            avg_steps REAL DEFAULT 0.0,
            last_steps INTEGER DEFAULT 0,
            last_used_at TEXT,
            updated_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_ats_playbooks_domain ON ats_playbooks(domain);
        CREATE INDEX IF NOT EXISTS idx_ats_playbooks_family ON ats_playbooks(ats_family);

        CREATE TABLE IF NOT EXISTS ats_action_telemetry (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT NOT NULL,
            ats_family TEXT DEFAULT '',
            action_name TEXT NOT NULL,
            strategy_id TEXT NOT NULL,
            success_count INTEGER DEFAULT 0,
            fail_count INTEGER DEFAULT 0,
            last_error TEXT DEFAULT '',
            updated_at TEXT,
            UNIQUE(domain, ats_family, action_name, strategy_id)
        );

        CREATE INDEX IF NOT EXISTS idx_ats_telemetry_domain ON ats_action_telemetry(domain, action_name);
        CREATE INDEX IF NOT EXISTS idx_ats_telemetry_family ON ats_action_telemetry(ats_family, action_name);

        CREATE TABLE IF NOT EXISTS error_incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            error_signature TEXT UNIQUE NOT NULL,
            platform TEXT DEFAULT '',
            source_file TEXT DEFAULT '',
            function_name TEXT DEFAULT '',
            human_summary TEXT DEFAULT '',
            sample_url TEXT DEFAULT '',
            sample_urls_json TEXT DEFAULT '[]',
            last_error_message TEXT DEFAULT '',
            last_dom_snapshot_json TEXT DEFAULT '{}',
            last_extra_json TEXT DEFAULT '{}',
            occurrence_count INTEGER DEFAULT 1,
            status TEXT DEFAULT 'open',
            resolved_at TEXT DEFAULT '',
            fix_attempts INTEGER DEFAULT 0,
            regression_count INTEGER DEFAULT 0,
            resolution_note TEXT DEFAULT '',
            fix_history_json TEXT DEFAULT '[]',
            first_seen_at TEXT,
            last_seen_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_error_incidents_status ON error_incidents(status);
        CREATE INDEX IF NOT EXISTS idx_error_incidents_count ON error_incidents(occurrence_count);

        CREATE TABLE IF NOT EXISTS telegram_seen_posts (
            post_key TEXT PRIMARY KEY NOT NULL,
            channel TEXT DEFAULT '',
            post_link TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            seen_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_tg_seen_channel ON telegram_seen_posts(channel);

        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY NOT NULL,
            value_json TEXT DEFAULT '{}',
            updated_at TEXT
        );
        """)
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(error_incidents)").fetchall()
        }
        for col_name, col_def in [
            ("human_summary", "TEXT DEFAULT ''"),
            ("resolved_at", "TEXT DEFAULT ''"),
            ("fix_attempts", "INTEGER DEFAULT 0"),
            ("regression_count", "INTEGER DEFAULT 0"),
            ("resolution_note", "TEXT DEFAULT ''"),
            ("fix_history_json", "TEXT DEFAULT '[]'"),
        ]:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE error_incidents ADD COLUMN {col_name} {col_def}")

        existing_q_cols = {row["name"] for row in conn.execute("PRAGMA table_info(multichannel_queue)").fetchall()}
        if "fail_count" not in existing_q_cols:
            conn.execute("ALTER TABLE multichannel_queue ADD COLUMN fail_count INTEGER DEFAULT 0")


def row_to_vacancy_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Преобразует строку БД в словарь формата истории вакансий."""
    if not row:
        return {}
    d = dict(row)
    if d.get("ext_urls"):
        try:
            d["ext_urls"] = json.loads(d["ext_urls"])
        except Exception:
            d["ext_urls"] = [d["ext_urls"]]
    else:
        d["ext_urls"] = []

    extra = {}
    if d.get("extra_data"):
        try:
            extra = json.loads(d["extra_data"])
        except Exception:
            extra = {}

    d.pop("extra_data", None)
    
    for k, v in extra.items():
        if k not in d or d[k] is None:
            d[k] = v
            
    d["is_manual"] = bool(d.get("is_manual", 0))
    d["manual"] = d["is_manual"]
    return d

def upsert_vacancy(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Добавляет или обновляет запись о вакансии.
    При обновлении объединяет новые поля с существующими и обновляет updated_at.
    """
    if not data or not isinstance(data, dict):
        return {}
        
    url = (data.get("url") or "").strip()
    if not url:
        return {}
        
    canon = canonical_url(url)
    now_iso = datetime.now().isoformat()
    
    known_cols = {
        "url", "canonical_url", "platform", "title", "company", "score",
        "lang", "status", "reason", "verdict", "cover_letter", "applied_at",
        "updated_at", "is_manual", "details", "ext_urls", "extra_data"
    }
    
    with get_connection() as conn:
        cur = conn.execute(
            "SELECT * FROM vacancies WHERE url = ? OR (canonical_url = ? AND canonical_url != '') LIMIT 1",
            (url, canon)
        )
        existing = cur.fetchone()
        
        if existing:
            rec = row_to_vacancy_dict(existing)
            is_new_success = "УСПЕШ" in str(data.get("status", "")).upper()
            if is_new_success:
                rec.pop("diagnosed", None)
                rec.pop("diagnosed_at", None)
                
            rec.update(data)
            rec["url"] = existing["url"]
            rec["canonical_url"] = canon or existing["canonical_url"]
            rec["applied_at"] = existing["applied_at"] or data.get("applied_at") or now_iso
            rec["updated_at"] = now_iso
            
            ext_urls_val = json.dumps(rec.get("ext_urls", []), ensure_ascii=False) if rec.get("ext_urls") else None
            extra = {k: v for k, v in rec.items() if k not in known_cols and k not in ("id", "manual")}
            
            is_manual_val = 1 if (rec.get("is_manual") or rec.get("manual") or "ВРУЧНУЮ" in str(rec.get("status", "")).upper()) else 0
            
            conn.execute("""
                UPDATE vacancies SET
                    canonical_url = ?,
                    platform = ?,
                    title = ?,
                    company = ?,
                    score = ?,
                    lang = ?,
                    status = ?,
                    reason = ?,
                    verdict = ?,
                    cover_letter = ?,
                    applied_at = COALESCE(?, applied_at),
                    updated_at = ?,
                    is_manual = ?,
                    details = ?,
                    ext_urls = ?,
                    extra_data = ?
                WHERE id = ?
            """, (
                rec.get("canonical_url"),
                rec.get("platform"),
                rec.get("title"),
                rec.get("company"),
                rec.get("score") or 0,
                rec.get("lang") or "ru",
                rec.get("status"),
                rec.get("reason"),
                rec.get("verdict"),
                rec.get("cover_letter"),
                rec.get("applied_at"),
                now_iso,
                is_manual_val,
                rec.get("details"),
                ext_urls_val,
                json.dumps(extra, ensure_ascii=False) if extra else None,
                existing["id"]
            ))
            rec["is_manual"] = bool(is_manual_val)
            rec["manual"] = bool(is_manual_val)
            return rec
        else:
            rec = dict(data)
            rec["url"] = url
            rec["canonical_url"] = canon
            rec["applied_at"] = rec.get("applied_at") or now_iso
            rec["updated_at"] = now_iso
            is_manual_val = 1 if (rec.get("is_manual") or rec.get("manual") or "ВРУЧНУЮ" in str(rec.get("status", "")).upper()) else 0
            
            ext_urls_val = json.dumps(rec.get("ext_urls", []), ensure_ascii=False) if rec.get("ext_urls") else None
            extra = {k: v for k, v in rec.items() if k not in known_cols and k not in ("id", "manual")}
            
            conn.execute("""
                INSERT INTO vacancies (
                    url, canonical_url, platform, title, company, score, lang,
                    status, reason, verdict, cover_letter, applied_at, updated_at,
                    is_manual, details, ext_urls, extra_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                url,
                canon,
                rec.get("platform"),
                rec.get("title"),
                rec.get("company"),
                rec.get("score") or 0,
                rec.get("lang") or "ru",
                rec.get("status"),
                rec.get("reason"),
                rec.get("verdict"),
                rec.get("cover_letter"),
                rec.get("applied_at"),
                now_iso,
                is_manual_val,
                rec.get("details"),
                ext_urls_val,
                json.dumps(extra, ensure_ascii=False) if extra else None
            ))
            rec["is_manual"] = bool(is_manual_val)
            rec["manual"] = bool(is_manual_val)
            return rec

def get_vacancy_by_url(url: str) -> Optional[Dict[str, Any]]:
    """Находит вакансию по прямому URL или нормализованному каноническому URL."""
    if not url:
        return None
    url = url.strip()
    canon = canonical_url(url)
    
    with get_connection() as conn:
        cur = conn.execute(
            "SELECT * FROM vacancies WHERE url = ? OR (canonical_url = ? AND canonical_url != '') LIMIT 1",
            (url, canon)
        )
        row = cur.fetchone()
        return row_to_vacancy_dict(row) if row else None

def get_all_vacancies() -> List[Dict[str, Any]]:
    """Возвращает все вакансии в хронологическом порядке добавления."""
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM vacancies ORDER BY id ASC")
        return [row_to_vacancy_dict(r) for r in cur.fetchall()]

def get_vacancies_count() -> int:
    """Возвращает общее количество вакансий."""
    with get_connection() as conn:
        cur = conn.execute("SELECT COUNT(*) FROM vacancies")
        return cur.fetchone()[0]

def get_settled_and_failed_urls() -> Tuple[Set[str], Set[str]]:
    """
    Быстро возвращает множества завершенных (settled) и ошибочных (failed) URL вакансий.
    """
    settled = set()
    failed = set()
    
    settled_keywords = ("УСПЕШ", "УЖЕ", "ОТКАЗ", "ПРОПУЩЕНО", "ПРИГЛАШЕНИЕ", "АРХИВ")
    failed_keywords = ("НЕ УДАЛОСЬ", "ОШИБКА", "FAILED", "ERROR")
    
    with get_connection() as conn:
        cur = conn.execute("SELECT url, canonical_url, status, cover_letter FROM vacancies")
        for r in cur.fetchall():
            u = r["url"]
            canon = r["canonical_url"] or canonical_url(u)
            stat = str(r["status"] or "").strip().upper()
            
            is_settled = False
            if not stat:
                is_settled = bool(r["cover_letter"])
            else:
                is_settled = any(kw in stat for kw in settled_keywords)
                
            if is_settled:
                if u: settled.add(u)
                if canon: settled.add(canon)
            elif stat and any(kw in stat for kw in failed_keywords):
                if u: failed.add(u)
                if canon: failed.add(canon)
                
    return settled, failed

def update_vacancy_status(
    url: str,
    status: str,
    reason: Optional[str] = None,
    platform: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None,
    score: Optional[int] = None,
    lang: str = "ru",
    keep_date: bool = True,
    fallback_date: Optional[str] = None,
    cover_letter: Optional[str] = None
) -> Dict[str, Any]:
    """Обновляет статус и причину вакансии, сохраняя исходную дату создания applied_at и обновляя updated_at."""
    norm_url = (url or "").strip()
    canon = canonical_url(norm_url)
    now_iso = fallback_date or datetime.now().isoformat()
    
    with get_connection() as conn:
        cur = conn.execute(
            "SELECT * FROM vacancies WHERE url = ? OR (canonical_url = ? AND canonical_url != '') LIMIT 1",
            (norm_url, canon)
        )
        existing = cur.fetchone()
        
        is_manual_val = 1 if "ВРУЧНУЮ" in status.upper() else 0
        
        if existing:
            new_date = existing["applied_at"] if keep_date and existing["applied_at"] else now_iso
            conn.execute("""
                UPDATE vacancies SET
                    status = ?,
                    reason = COALESCE(?, reason),
                    platform = COALESCE(?, platform),
                    company = COALESCE(?, company),
                    title = COALESCE(?, title),
                    score = COALESCE(?, score),
                    lang = COALESCE(?, lang),
                    cover_letter = COALESCE(?, cover_letter),
                    applied_at = ?,
                    updated_at = ?,
                    is_manual = CASE WHEN ? = 1 THEN 1 ELSE is_manual END
                WHERE id = ?
            """, (
                status,
                reason,
                platform,
                company,
                title,
                score,
                lang,
                cover_letter,
                new_date,
                datetime.now().isoformat(),
                is_manual_val,
                existing["id"]
            ))
            cur = conn.execute("SELECT * FROM vacancies WHERE id = ?", (existing["id"],))
            return row_to_vacancy_dict(cur.fetchone())
        else:
            return upsert_vacancy({
                "url": norm_url,
                "canonical_url": canon,
                "platform": platform or "HeadHunter",
                "company": company or "",
                "title": title or "",
                "score": score or 0,
                "lang": lang,
                "cover_letter": cover_letter or "",
                "status": status,
                "reason": reason or "",
                "applied_at": now_iso,
                "is_manual": is_manual_val
            })

def mark_vacancy_manual(
    url: str,
    title: str = "",
    company: str = "",
    platform: str = "",
    score: Optional[int] = None,
    cover_letter: Optional[str] = None,
    fallback_date: Optional[str] = None
) -> Dict[str, Any]:
    """Помечает отклик на вакансию как успешно отправленный вручную."""
    return update_vacancy_status(
        url=url,
        status="УСПЕШНО (ВРУЧНУЮ)",
        reason="Отклик успешно отправлен вручную пользователем",
        platform=platform or None,
        company=company or None,
        title=title or None,
        score=score,
        cover_letter=cover_letter or None,
        keep_date=True,
        fallback_date=fallback_date
    )

def revert_manual_vacancy_if_created(url: str) -> bool:
    """Удаляет запись о ручном отклике из vacancies, если она была создана только ручной отметкой."""
    norm_url = (url or "").strip()
    if not norm_url:
        return False
    canon = canonical_url(norm_url)
    with get_connection() as conn:
        cur = conn.execute(
            """
            DELETE FROM vacancies
            WHERE (url = ? OR (canonical_url = ? AND canonical_url != ''))
              AND status = 'УСПЕШНО (ВРУЧНУЮ)'
              AND reason = 'Отклик успешно отправлен вручную пользователем'
            """,
            (norm_url, canon)
        )
        return cur.rowcount > 0

def update_rejection_from_inbox(company_name: str, reason: str, subject_or_title: str = "") -> Optional[Dict[str, Any]]:
    """Находит подходящую вакансию и отмечает отказ работодателя из почты."""
    comp_clean = company_name.strip().lower() if company_name else ""
    if comp_clean in ["работодатель", "н/д", "unknown", ""]:
        comp_clean = ""
        
    subj_clean = subject_or_title.strip().lower() if subject_or_title else ""
    now_iso = datetime.now().isoformat()
    
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM vacancies ORDER BY id DESC")
        rows = cur.fetchall()
        
        target = None
        for r in rows:
            c = str(r["company"] or "").strip().lower()
            t = str(r["title"] or "").strip().lower()
            if comp_clean and (comp_clean in c or c in comp_clean):
                if t and len(t) > 6 and (t in subj_clean or subj_clean in t):
                    target = r
                    break
                    
        if not target and subj_clean:
            for r in rows:
                t = str(r["title"] or "").strip().lower()
                if t and len(t) > 6 and (t in subj_clean or subj_clean in t):
                    target = r
                    break
                    
        if not target and comp_clean:
            for r in rows:
                c = str(r["company"] or "").strip().lower()
                if comp_clean in c or c in comp_clean:
                    if "ПРОПУЩЕНО" not in str(r["status"] or "").upper():
                        target = r
                        break
                        
        if target:
            rec = row_to_vacancy_dict(target)
            extra = {}
            if target["extra_data"]:
                try: extra = json.loads(target["extra_data"])
                except Exception: pass
            extra["rejection_reason"] = reason
            extra["rejection_date"] = now_iso
            
            conn.execute("""
                UPDATE vacancies SET
                    status = 'ОТКАЗ (почта)',
                    reason = ?,
                    updated_at = ?,
                    extra_data = ?
                WHERE id = ?
            """, (reason, now_iso, json.dumps(extra, ensure_ascii=False), target["id"]))
            
            rec["status"] = "ОТКАЗ (почта)"
            rec["reason"] = reason
            rec["rejection_reason"] = reason
            rec["rejection_date"] = now_iso
            return rec
            
    return None


def get_chat_states() -> Dict[str, Dict[str, Any]]:
    """Возвращает все состояния чатов сопоставленные по URL вакансии."""
    res = {}
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM chat_states")
        for r in cur.fetchall():
            d = dict(r)
            extra = {}
            if d.get("extra_data"):
                try: extra = json.loads(d["extra_data"])
                except Exception: pass
            d.pop("extra_data", None)
            d.update(extra)
            res[d["url"]] = d
    return res

def save_chat_state(url: str, state_data: Dict[str, Any]):
    """Сохраняет состояние одного чата."""
    if not url or not state_data:
        return
    u = url.strip()
    known = {
        "url", "chat_id", "platform", "company", "title", "status",
        "remind_count", "last_checked_at", "next_check_not_before", "notes",
        "last_incoming_hash", "last_incoming_text", "last_msg_snippet",
        "last_msg_time", "extra_data"
    }
    extra = {k: v for k, v in state_data.items() if k not in known}
    
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO chat_states (
                url, chat_id, platform, company, title, status, remind_count,
                last_checked_at, next_check_not_before, notes, last_incoming_hash,
                last_incoming_text, last_msg_snippet, last_msg_time, extra_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                chat_id = COALESCE(excluded.chat_id, chat_states.chat_id),
                platform = COALESCE(excluded.platform, chat_states.platform),
                company = COALESCE(excluded.company, chat_states.company),
                title = COALESCE(excluded.title, chat_states.title),
                status = COALESCE(excluded.status, chat_states.status),
                remind_count = COALESCE(excluded.remind_count, chat_states.remind_count),
                last_checked_at = COALESCE(excluded.last_checked_at, chat_states.last_checked_at),
                next_check_not_before = COALESCE(excluded.next_check_not_before, chat_states.next_check_not_before),
                notes = COALESCE(excluded.notes, chat_states.notes),
                last_incoming_hash = COALESCE(excluded.last_incoming_hash, chat_states.last_incoming_hash),
                last_incoming_text = COALESCE(excluded.last_incoming_text, chat_states.last_incoming_text),
                last_msg_snippet = COALESCE(excluded.last_msg_snippet, chat_states.last_msg_snippet),
                last_msg_time = COALESCE(excluded.last_msg_time, chat_states.last_msg_time),
                extra_data = excluded.extra_data
        """, (
            u,
            state_data.get("chat_id"),
            state_data.get("platform") or "HeadHunter",
            state_data.get("company"),
            state_data.get("title"),
            state_data.get("status") or "waiting",
            state_data.get("remind_count", 0),
            state_data.get("last_checked_at"),
            state_data.get("next_check_not_before"),
            state_data.get("notes"),
            state_data.get("last_incoming_hash"),
            state_data.get("last_incoming_text"),
            state_data.get("last_msg_snippet"),
            state_data.get("last_msg_time"),
            json.dumps(extra, ensure_ascii=False) if extra else None
        ))

def save_chat_states(states_dict: Dict[str, Dict[str, Any]]):
    """Массово сохраняет словарь состояний чатов."""
    for url, st in states_dict.items():
        save_chat_state(url, st)


def get_bot_interviews() -> List[Dict[str, Any]]:
    """Возвращает список приглашений на интервью / сообщений бота."""
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM bot_interviews ORDER BY id DESC")
        return [dict(r) for r in cur.fetchall()]

def add_bot_interview(data: Dict[str, Any]):
    """Добавляет новое приглашение на интервью (дедуплицируя по chat_url / url)."""
    if not data or not isinstance(data, dict):
        return
    url = data.get("url") or ""
    chat_url = data.get("chat_url") or ""
    chat_id = data.get("chat_id") or ""
    
    with get_connection() as conn:
        if chat_url or url:
            cur = conn.execute(
                "SELECT id FROM bot_interviews WHERE (chat_url = ? AND chat_url != '') OR (url = ? AND url != '') LIMIT 1",
                (chat_url, url)
            )
            if cur.fetchone():
                return
                
        conn.execute("""
            INSERT INTO bot_interviews (company, vacancy, url, chat_url, chat_id, message, reason, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            data.get("company"),
            data.get("vacancy"),
            url,
            chat_url,
            chat_id,
            data.get("message"),
            data.get("reason"),
            data.get("timestamp") or datetime.now().isoformat()
        ))

def delete_bot_interview(identifier: Any) -> bool:
    """Удаляет приглашение по id или url/chat_url."""
    with get_connection() as conn:
        if isinstance(identifier, int) or str(identifier).isdigit():
            cur = conn.execute("DELETE FROM bot_interviews WHERE id = ?", (int(identifier),))
        else:
            s = str(identifier).strip()
            cur = conn.execute("DELETE FROM bot_interviews WHERE url = ? OR chat_url = ? OR chat_id = ?", (s, s, s))
        return cur.rowcount > 0

def clear_bot_interviews():
    """Очищает список всех интервью."""
    with get_connection() as conn:
        conn.execute("DELETE FROM bot_interviews")


def log_employer_question(question_text: str, answer_text: str, source: str = "questionnaire"):
    """Сохраняет вопрос работодателя и ответ в базу данных."""
    q = (question_text or "").strip()
    a = (answer_text or "").strip()
    if not q:
        return
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO employer_questions (source, question, answer, timestamp)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(question, answer) DO UPDATE SET
                source = excluded.source,
                timestamp = excluded.timestamp
        """, (source, q, a, now_str))

def get_employer_questions_count() -> int:
    """Возвращает число сохраненных вопросов от работодателей."""
    with get_connection() as conn:
        cur = conn.execute("SELECT COUNT(*) FROM employer_questions")
        return cur.fetchone()[0]

def get_employer_questions(limit: int = 100) -> List[Dict[str, Any]]:
    """Возвращает последние вопросы работодателей."""
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM employer_questions ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]


def get_gmail_threads() -> Dict[str, Dict[str, Any]]:
    """Возвращает все обработанные ветки Gmail в виде словаря {thread_id: data}."""
    res = {}
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM gmail_threads")
        for r in cur.fetchall():
            d = dict(r)
            extra = {}
            if d.get("extra_data"):
                try: extra = json.loads(d["extra_data"])
                except Exception: pass
            d.pop("extra_data", None)
            d.update(extra)
            tid = d.pop("thread_id")
            res[tid] = d
    return res

def save_gmail_thread(thread_id: str, data: Dict[str, Any]):
    """Сохраняет состояние обработанной ветки Gmail."""
    if not thread_id or not data:
        return
    tid = str(thread_id).strip()
    known = {"status", "company", "subject", "processed_at"}
    extra = {k: v for k, v in data.items() if k not in known}
    
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO gmail_threads (thread_id, status, company, subject, processed_at, extra_data)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                status = COALESCE(excluded.status, gmail_threads.status),
                company = COALESCE(excluded.company, gmail_threads.company),
                subject = COALESCE(excluded.subject, gmail_threads.subject),
                processed_at = COALESCE(excluded.processed_at, gmail_threads.processed_at),
                extra_data = COALESCE(excluded.extra_data, gmail_threads.extra_data)
        """, (
            tid,
            data.get("status"),
            data.get("company"),
            data.get("subject"),
            data.get("processed_at") or datetime.now().isoformat(),
            json.dumps(extra, ensure_ascii=False) if extra else None
        ))

def save_gmail_threads(threads: Dict[str, Dict[str, Any]]):
    """Массово сохраняет словарь обработанных цепочек Gmail в одной транзакции."""
    if not threads:
        return
    known = {"status", "company", "subject", "processed_at"}
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        for thread_id, data in threads.items():
            if not thread_id or not data:
                continue
            tid = str(thread_id).strip()
            extra = {k: v for k, v in data.items() if k not in known}
            conn.execute("""
                INSERT INTO gmail_threads (thread_id, status, company, subject, processed_at, extra_data)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    status = COALESCE(excluded.status, gmail_threads.status),
                    company = COALESCE(excluded.company, gmail_threads.company),
                    subject = COALESCE(excluded.subject, gmail_threads.subject),
                    processed_at = COALESCE(excluded.processed_at, gmail_threads.processed_at),
                    extra_data = COALESCE(excluded.extra_data, gmail_threads.extra_data)
            """, (
                tid,
                data.get("status"),
                data.get("company"),
                data.get("subject"),
                data.get("processed_at") or now_iso,
                json.dumps(extra, ensure_ascii=False) if extra else None
            ))

def clear_gmail_inbox_threads() -> int:
    """
    Удаляет из таблицы gmail_threads записи, относящиеся к разбору Входящих
    (сохраняя записи follow_up / auto_rejected_timeout / employer_replied / no_reply_skipped из Отправленных).
    Возвращает количество удалённых записей.
    """
    with get_connection() as conn:
        cur = conn.execute("""
            DELETE FROM gmail_threads
            WHERE status IS NULL
               OR status NOT IN ('followed_up', 'auto_rejected_timeout', 'employer_replied', 'no_reply_skipped')
        """)
        return cur.rowcount


def clear_linkedin_skipped_history() -> int:
    """
    Удаляет из таблицы vacancies пропущенные или завершившиеся ошибкой записи LinkedIn
    (сохраняя успешные отклики и полученные отказы).
    Возвращает количество удалённых записей.
    """
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, platform, status FROM vacancies WHERE lower(platform) LIKE '%linkedin%'"
        ).fetchall()
        ids_to_delete = []
        for r in rows:
            st = (r["status"] or "").strip().lower()
            if any(k in st for k in ("пропущ", "ошибк", "не удал")):
                ids_to_delete.append((r["id"],))
        if not ids_to_delete:
            return 0
        conn.executemany("DELETE FROM vacancies WHERE id = ?", ids_to_delete)
        return len(ids_to_delete)


def get_telegram_contacts() -> Dict[str, Dict[str, Any]]:
    """Возвращает все кэшированные контакты Telegram {username: data}."""
    res = {}
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM telegram_contacts")
        for r in cur.fetchall():
            d = dict(r)
            extra = {}
            if d.get("extra_data"):
                try: extra = json.loads(d["extra_data"])
                except Exception: pass
            d.pop("extra_data", None)
            d.update(extra)
            u = d.pop("username")
            res[u] = d
    return res

def save_telegram_contact(username: str, status: str, reason: str = "", extra_data: Optional[Dict[str, Any]] = None):
    """Сохраняет или обновляет статус контакта Telegram."""
    clean_u = (username or "").strip().lstrip("@").lower()
    if not clean_u:
        return
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO telegram_contacts (username, status, reason, updated_at, extra_data)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                status = excluded.status,
                reason = excluded.reason,
                updated_at = excluded.updated_at,
                extra_data = COALESCE(excluded.extra_data, telegram_contacts.extra_data)
        """, (
            clean_u,
            status,
            reason,
            now_iso,
            json.dumps(extra_data, ensure_ascii=False) if extra_data else None
        ))

def save_telegram_contacts(contacts: Dict[str, Dict[str, Any]]):
    """Массово сохраняет словарь контактов Telegram."""
    for u, d in contacts.items():
        save_telegram_contact(
            username=u,
            status=d.get("status", ""),
            reason=d.get("reason", ""),
            extra_data={k: v for k, v in d.items() if k not in ("status", "reason", "updated_at")}
        )


def add_to_multichannel_queue(
    source: str,
    channel_type: str,
    target: str,
    title: str = "",
    company: str = "",
    cover_letter: str = "",
    pdf_path: str = "",
    score: Any = 0,
    lang: str = "ru",
    vac_url: str = ""
) -> int:
    """Удобная функция для добавления одного элемента в очередь multichannel_queue."""
    item = {
        "title": title,
        "company": company,
        "cover_letter": cover_letter,
        "pdf_path": pdf_path,
        "score": score,
        "lang": lang,
        "vac_url": vac_url,
        "telegrams": [target] if channel_type == "telegram" else [],
        "emails": [target] if channel_type == "email" else [],
        "external_urls": [target] if channel_type == "ats" else []
    }
    return enqueue_multichannel_items([item], source=source)

_TRACKING_QUERY_PARAMS = frozenset({
    "ysclid", "fbclid", "gclid", "dclid", "yclid", "msclkid", "mc_cid", "mc_eid",
    "ref", "source", "coref", "iis", "iisn", "gh_src", "lever-source",
    "trk", "trkinfo", "trackingid", "refid", "midtoken", "lipi",
})


def canonical_ats_queue_target(url: Optional[str]) -> str:
    """Нормализует URL для дедупликации очереди ATS/failed без потери ID вакансии в query.

    Для известных площадок делегирует в canonical_url(). Для внешних ATS удаляет только
    трекинг-параметры (utm_*, ysclid, fbclid, __cf_chl_*, source, ref и т.п.), сохраняя
    значимые идентификаторы вакансии (jobSeqNo, company, gh_jid, id и т.д.).
    """
    if not url:
        return ""
    u = str(url).strip()
    if not u:
        return ""
    if re.search(
        r'/vacancy/\d+|jobs/view/\d+|linkedin\.com/.*?(?:urn:li:activity:|posts/[^?#]+-)\d{15,22}|'
        r'getmatch\.ru/vacancies/\d+|career\.habr\.com/vacancies/\d+',
        u,
        flags=re.IGNORECASE,
    ):
        return canonical_url(u)

    try:
        from urllib.parse import urlsplit, parse_qsl, urlencode
        parts = urlsplit(u)
        if not parts.netloc:
            return canonical_url(u)
        host = re.sub(r'^www\.', '', parts.netloc.lower())
        path = re.sub(r'/+', '/', parts.path or '').rstrip('/').lower()
        kept_params = []
        for k, v in parse_qsl(parts.query, keep_blank_values=False):
            kl = k.lower().strip()
            if (
                kl.startswith("utm_")
                or kl.startswith("__cf_chl_")
                or kl in _TRACKING_QUERY_PARAMS
            ):
                continue
            kept_params.append((kl, v.strip()))
        kept_params.sort()
        q_str = urlencode(kept_params)
        return f"ats://{host}{path}?{q_str}" if q_str else f"ats://{host}{path}"
    except Exception:
        return canonical_url(u)


def _normalize_contact_dedup_key(channel_type: str, target: str) -> str:
    t = (target or "").strip()
    if not t:
        return ""
    if channel_type == "ats":
        return canonical_ats_queue_target(t)
    if channel_type == "email":
        return t.lower()
    if channel_type == "telegram":
        tl = t.lower()
        if "t.me/" in tl:
            tl = tl.split("t.me/", 1)[-1].split("?", 1)[0].strip("/")
        elif "telegram.me/" in tl:
            tl = tl.split("telegram.me/", 1)[-1].split("?", 1)[0].strip("/")
        return tl.lstrip("@").strip()
    return t.lower()


def enqueue_multichannel_items(items: List[Dict[str, Any]], source: str = "hirify") -> int:
    """Добавляет контакты в персистентную очередь многоканальной отправки с дедупликацией по каноническому target."""
    now_iso = datetime.now().isoformat()
    inserted = 0
    with get_connection() as conn:
        active_keys: Dict[str, set] = {"telegram": set(), "email": set(), "ats": set()}
        exact_pending: Dict[str, set] = {"telegram": set(), "email": set(), "ats": set()}
        for row in conn.execute(
            """
            SELECT source, channel_type, target, vac_url, status
            FROM multichannel_queue
            WHERE status IN ('pending', 'manual', 'sent', 'skipped_auth')
            """
        ).fetchall():
            ch = row["channel_type"]
            st = row["status"]
            tgt = row["target"] or ""
            if ch in active_keys:
                key = _normalize_contact_dedup_key(ch, tgt)
                if key:
                    active_keys[ch].add(key)
                if st == "pending":
                    exact_pending[ch].add((row["source"] or "", tgt, row["vac_url"] or ""))
            elif ch == "failed" and st in ("pending", "manual"):
                key = canonical_ats_queue_target(tgt or row["vac_url"] or "")
                if key:
                    active_keys["ats"].add(key)

        for it in items:
            title = it.get("title", "")
            comp = it.get("company", "")
            cov = it.get("cover_letter", "")
            pdf = it.get("pdf_path", "")
            score = it.get("score", 0)
            lang = it.get("lang", "ru")
            vac_url = it.get("vac_url", "")

            for ch, raw_list in (
                ("telegram", it.get("telegrams", [])),
                ("email", it.get("emails", [])),
                ("ats", it.get("external_urls", [])),
            ):
                for raw_target in raw_list:
                    clean_target = (raw_target or "").strip()
                    if not clean_target:
                        continue
                    dedup_key = _normalize_contact_dedup_key(ch, clean_target)
                    exact_sig = (source, clean_target, vac_url)
                    if dedup_key and dedup_key in active_keys[ch] and exact_sig not in exact_pending[ch]:
                        continue
                    try:
                        conn.execute("""
                            INSERT INTO multichannel_queue (source, channel_type, target, vac_url, title, company, cover_letter, pdf_path, score, lang, status, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                            ON CONFLICT(source, channel_type, target, vac_url) DO UPDATE SET
                                cover_letter = excluded.cover_letter,
                                updated_at = excluded.updated_at
                            WHERE multichannel_queue.status NOT IN ('sent', 'manual', 'dismissed', 'skipped_auth')
                        """, (source, ch, clean_target, vac_url, title, comp, cov, pdf, score, lang, now_iso, now_iso))
                        if dedup_key:
                            active_keys[ch].add(dedup_key)
                        exact_pending[ch].add(exact_sig)
                        inserted += 1
                    except Exception:
                        pass
    return inserted

def get_pending_queue_items(
    channel_type: Optional[str] = None,
    source: Optional[str] = None,
    period: Optional[str] = None,
    item_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Возвращает ожидающие отправки элементы очереди (по источнику, каналу, периоду или конкретному ID)."""
    with get_connection() as conn:
        if item_id is not None:
            conditions = ["id = ?", "status IN ('pending', 'failed')"]
            params: List[Any] = [item_id]
        else:
            conditions = ["status = 'pending'"]
            params = []
        if source and source != "all":
            conditions.append("source = ?")
            params.append(source)
        if channel_type:
            conditions.append("channel_type = ?")
            params.append(channel_type)
        if item_id is None and period and str(period).isdigit() and int(period) > 0:
            cutoff = (datetime.now() - timedelta(days=int(period))).isoformat()
            conditions.append("created_at >= ?")
            params.append(cutoff)
        where_clause = " AND ".join(conditions)
        cur = conn.execute(f"""
            SELECT * FROM multichannel_queue 
            WHERE {where_clause}
            ORDER BY id ASC
        """, tuple(params))
        return [dict(r) for r in cur.fetchall()]

def get_queue_item_by_id(item_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает один элемент очереди multichannel_queue по ID."""
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM multichannel_queue WHERE id = ?", (item_id,))
        row = cur.fetchone()
        return dict(row) if row else None

def enqueue_failed_application(
    source: str,
    url: str,
    title: str = "",
    company: str = "",
    cover_letter: str = "",
    score: int = 0,
    lang: str = "ru",
    reason: str = "",
) -> bool:
    """Добавляет неуспешный веб-отклик в очередь отложенных сообщений (channel_type='failed')."""
    clean_url = (url or "").strip()
    if not clean_url or not clean_url.lower().startswith(("http://", "https://")):
        return False

    canon = canonical_ats_queue_target(clean_url)
    src = (source or "external").strip().lower() or "external"
    now_iso = datetime.now().isoformat()

    with get_connection() as conn:
        existing_rows = conn.execute(
            "SELECT id, vac_url, target, status FROM multichannel_queue WHERE channel_type = 'failed'"
        ).fetchall()
        for row in existing_rows:
            row_canon = canonical_ats_queue_target(row["vac_url"] or row["target"] or "")
            if row_canon and row_canon == canon:
                if row["status"] in ("sent", "manual", "dismissed", "skipped_auth"):
                    return False
                conn.execute(
                    """
                    UPDATE multichannel_queue
                    SET error_msg = ?, title = COALESCE(NULLIF(?, ''), title),
                        company = COALESCE(NULLIF(?, ''), company),
                        cover_letter = COALESCE(NULLIF(?, ''), cover_letter),
                        status = 'pending', updated_at = ?
                    WHERE id = ?
                    """,
                    (reason or "", title or "", company or "", cover_letter or "", now_iso, row["id"]),
                )
                return True

        conn.execute(
            """
            INSERT INTO multichannel_queue
                (source, channel_type, target, vac_url, title, company, cover_letter, pdf_path, score, lang, status, error_msg, created_at, updated_at)
            VALUES (?, 'failed', ?, ?, ?, ?, ?, '', ?, ?, 'pending', ?, ?, ?)
            ON CONFLICT(source, channel_type, target, vac_url) DO UPDATE SET
                error_msg = excluded.error_msg,
                cover_letter = COALESCE(NULLIF(excluded.cover_letter, ''), multichannel_queue.cover_letter),
                status = 'pending',
                updated_at = excluded.updated_at
            WHERE multichannel_queue.status NOT IN ('sent', 'manual', 'dismissed', 'skipped_auth')
            """,
            (src, clean_url, clean_url, title or "", company or "", cover_letter or "", int(score or 0), lang or "ru", reason or "", now_iso, now_iso),
        )
        return True


def resolve_failed_queue_items_by_url(url: str) -> int:
    """Помечает ожидающие неуспешные отклики в очереди как 'sent', когда отклик по URL стал успешным."""
    clean_url = (url or "").strip()
    if not clean_url:
        return 0
    canon = canonical_ats_queue_target(clean_url)
    now_iso = datetime.now().isoformat()
    updated = 0
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, vac_url, target FROM multichannel_queue WHERE channel_type = 'failed' AND status IN ('pending', 'failed')"
        ).fetchall()
        for row in rows:
            row_canon = canonical_ats_queue_target(row["vac_url"] or row["target"] or "")
            if row_canon and row_canon == canon:
                conn.execute(
                    "UPDATE multichannel_queue SET status = 'sent', error_msg = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, row["id"]),
                )
                updated += 1
    return updated


def dismiss_queue_item(item_id: int) -> Optional[Dict[str, Any]]:
    """Удаляет невалидную/устаревшую ссылку из активной очереди (status='dismissed', чтобы не добавилась повторно)."""
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM multichannel_queue WHERE id = ?", (item_id,))
        row = cur.fetchone()
        if not row:
            return None
        conn.execute("""
            UPDATE multichannel_queue
            SET status = 'dismissed', error_msg = 'Удалено пользователем из очереди', updated_at = ?
            WHERE id = ?
        """, (now_iso, item_id))
        return dict(row)

def get_deferred_queue_items(
    channel_type: Optional[str] = None,
    source: Optional[str] = None,
    period: Optional[str] = None,
    include_manual: bool = True
) -> List[Dict[str, Any]]:
    """Возвращает элементы очереди для UI-панели отложенных сообщений (ожидающие + отмеченные вручную)."""
    with get_connection() as conn:
        if include_manual:
            conditions = ["status IN ('pending', 'manual')"]
        else:
            conditions = ["status = 'pending'"]
        params: List[Any] = []
        if source and source != "all":
            conditions.append("source = ?")
            params.append(source)
        if channel_type:
            conditions.append("channel_type = ?")
            params.append(channel_type)
        if period and str(period).isdigit() and int(period) > 0:
            cutoff = (datetime.now() - timedelta(days=int(period))).isoformat()
            conditions.append("created_at >= ?")
            params.append(cutoff)
        where_clause = " AND ".join(conditions)
        cur = conn.execute(f"""
            SELECT * FROM multichannel_queue
            WHERE {where_clause}
            ORDER BY id DESC
        """, tuple(params))
        return [dict(r) for r in cur.fetchall()]

def set_queue_item_manual(item_id: int, is_manual: bool = True) -> Optional[Dict[str, Any]]:
    """Переключает статус элемента очереди между 'manual' и 'pending'."""
    now_iso = datetime.now().isoformat()
    new_status = "manual" if is_manual else "pending"
    err_msg = "Отклик отмечен вручную пользователем" if is_manual else None
    with get_connection() as conn:
        conn.execute("""
            UPDATE multichannel_queue
            SET status = ?, error_msg = ?, updated_at = ?
            WHERE id = ?
        """, (new_status, err_msg, now_iso, item_id))
        cur = conn.execute("SELECT * FROM multichannel_queue WHERE id = ?", (item_id,))
        row = cur.fetchone()
        return dict(row) if row else None

def mark_queue_item_status(
    item_id: int,
    status: str,
    error_msg: Optional[str] = None,
    report_incident: bool = True,
):
    """Обновляет статус элемента очереди (sent, failed, manual, pending) и фиксирует сбои в error_reporter."""
    now_iso = datetime.now().isoformat()
    row_info = None
    with get_connection() as conn:
        if report_incident and (status or "").strip().lower() == "failed":
            row_info = conn.execute(
                "SELECT source, channel_type, target, vac_url, title, company FROM multichannel_queue WHERE id = ?",
                (item_id,),
            ).fetchone()
        conn.execute("""
            UPDATE multichannel_queue 
            SET status = ?, error_msg = ?, updated_at = ?
            WHERE id = ?
        """, (status, error_msg, now_iso, item_id))

    if report_incident and row_info and (status or "").strip().lower() == "failed":
        try:
            from core import error_reporter
            ch = row_info["channel_type"] or "deferred"
            target_url = row_info["target"] or row_info["vac_url"] or ""
            plat = ch if ch in ("telegram", "email") else "external"
            error_reporter.report_failure_incident(
                platform=plat,
                source_file="deferred_agent.py",
                function_name=f"queue_{ch}_send",
                error_message=error_msg or f"Ошибка отправки в очереди {ch}",
                url=target_url,
                extra={
                    "queue_id": item_id,
                    "source": row_info["source"],
                    "title": row_info["title"],
                    "company": row_info["company"],
                },
            )
        except Exception:
            pass

def bump_queue_item_fail_count(item_id: int) -> int:
    """Инкрементирует счётчик сбоев обработки элемента очереди и возвращает новое значение.

    Используется для правила «первый сбой открывает/обрабатывает страницу — элемент
    остаётся в очереди pending; failed ставится только при повторном сбое».
    """
    now_iso = datetime.now().isoformat()
    with get_connection() as conn:
        conn.execute("""
            UPDATE multichannel_queue
            SET fail_count = COALESCE(fail_count, 0) + 1, updated_at = ?
            WHERE id = ?
        """, (now_iso, item_id))
        row = conn.execute("SELECT fail_count FROM multichannel_queue WHERE id = ?", (item_id,)).fetchone()
        return int(row["fail_count"] or 0) if row else 0

def get_queue_counts(source: Optional[str] = None, period: Optional[str] = None, status: str = "pending") -> Dict[str, int]:
    """Возвращает количество контактов в очереди по типам каналов для указанного статуса."""
    with get_connection() as conn:
        conditions = ["status = ?"]
        params: List[Any] = [status]
        if source and source != "all":
            conditions.append("source = ?")
            params.append(source)
        if period and str(period).isdigit() and int(period) > 0:
            cutoff = (datetime.now() - timedelta(days=int(period))).isoformat()
            conditions.append("created_at >= ?")
            params.append(cutoff)
        where_clause = " AND ".join(conditions)
        cur = conn.execute(f"""
            SELECT channel_type, count(*) as cnt 
            FROM multichannel_queue 
            WHERE {where_clause}
            GROUP BY channel_type
        """, tuple(params))
        counts = {"telegram": 0, "email": 0, "ats": 0, "failed": 0}
        for row in cur.fetchall():
            c_type = row["channel_type"]
            if c_type in counts:
                counts[c_type] = row["cnt"]
        return counts

def get_queued_vac_urls(source: Optional[str] = None) -> Set[str]:
    """Возвращает множество vac_url, уже добавленных в multichannel_queue (независимо от статуса)."""
    urls: Set[str] = set()
    with get_connection() as conn:
        if source and source != "all":
            cur = conn.execute("SELECT vac_url, target FROM multichannel_queue WHERE source = ?", (source,))
        else:
            cur = conn.execute("SELECT vac_url, target FROM multichannel_queue")
        for r in cur.fetchall():
            vu = (r["vac_url"] or "").strip()
            if vu:
                urls.add(vu)
                urls.add(canonical_url(vu))
    return urls

def get_active_queue_targets() -> Dict[str, Set[str]]:
    """Возвращает нормализованные цели (telegram, email, ats, failed), уже находящиеся в очереди в статусах pending/sent/manual/dismissed/skipped_auth."""
    res: Dict[str, Set[str]] = {"telegram": set(), "email": set(), "ats": set(), "failed": set()}
    with get_connection() as conn:
        cur = conn.execute("SELECT channel_type, target FROM multichannel_queue WHERE status IN ('pending', 'sent', 'manual', 'dismissed', 'skipped_auth')")
        for r in cur.fetchall():
            ch = (r["channel_type"] or "").strip().lower()
            tgt = (r["target"] or "").strip()
            if not tgt or ch not in res:
                continue
            if ch == "telegram":
                res["telegram"].add(tgt.lower().lstrip("@"))
            elif ch == "email":
                res["email"].add(tgt.lower())
            elif ch == "ats":
                res["ats"].add(tgt.lower().rstrip("/"))
    return res

def get_settled_queue_target_info(url: Optional[str]) -> Optional[Dict[str, Any]]:
    """Проверяет, обработан ли уже целевой URL в multichannel_queue (sent/manual) или как разобранный пост LinkedIn."""
    norm_url = (url or "").strip()
    if not norm_url:
        return None
    canon = canonical_url(norm_url)
    with get_connection() as conn:
        cur = conn.execute(
            "SELECT id, source, channel_type, target, status, updated_at "
            "FROM multichannel_queue WHERE status IN ('sent', 'manual') AND channel_type = 'ats'"
        )
        for r in cur.fetchall():
            tgt = (r["target"] or "").strip()
            if not tgt:
                continue
            if tgt == norm_url or (canon and canonical_url(tgt) == canon):
                return dict(r)
        if "linkedin.com/" in norm_url.lower() and any(seg in norm_url.lower() for seg in ("/posts/", "/feed/update/", "/pulse/")):
            cur_li = conn.execute(
                "SELECT id, source, channel_type, target, vac_url, status, updated_at "
                "FROM multichannel_queue WHERE vac_url != '' AND vac_url IS NOT NULL"
            )
            for r in cur_li.fetchall():
                vu = (r["vac_url"] or "").strip()
                if vu and (vu == norm_url or (canon and canonical_url(vu) == canon)):
                    return dict(r)
    return None


def get_db_mtime() -> float:
    """Возвращает время последней модификации файла БД."""
    if DB_PATH.exists():
        return DB_PATH.stat().st_mtime
    return 0.0

def _is_successful_outreach_status(status: Optional[str]) -> bool:
    """Проверяет статус отклика без учета регистра (включая кириллицу, т.к. SQLite UPPER() работает только с ASCII)."""
    s = (status or "").strip().lower()
    if not s:
        return False
    if any(bad in s for bad in ("ошиб", "пропущ", "отклонен", "failed", "error", "skipped")):
        return False
    return any(ok in s for ok in ("успеш", "отправлен", "приглаш", "собесед", "applied", "sent", "already_applied"))


def _is_within_days(iso_ts: Optional[str], days: int = 365) -> bool:
    """Проверяет, попадает ли ISO-дата в окно последних `days` дней."""
    if days <= 0 or not iso_ts:
        return True
    raw = str(iso_ts).strip()
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        return dt >= (datetime.now() - timedelta(days=days))
    except Exception:
        try:
            dt = datetime.strptime(raw[:10], "%Y-%m-%d")
            return dt >= (datetime.now() - timedelta(days=days))
        except Exception:
            return True


def check_applied_by_email(email: str, days: int = 365) -> bool:
    """Проверяет, отправлялся ли уже отклик на данный email за последние `days` дней."""
    clean = (email or "").strip().lower()
    if not clean:
        return False
    with get_connection() as conn:
        q_cur = conn.execute("""
            SELECT status, updated_at, created_at FROM multichannel_queue
            WHERE channel_type = 'email'
              AND LOWER(TRIM(target)) = ?
              AND status IN ('sent', 'manual')
        """, (clean,))
        for r in q_cur.fetchall():
            if _is_within_days(r["updated_at"] or r["created_at"], days):
                return True

        cur = conn.execute("""
            SELECT status, applied_at, updated_at FROM vacancies
            WHERE LOWER(url) LIKE ? OR LOWER(reason) LIKE ? OR LOWER(extra_data) LIKE ?
        """, (f"%{clean}%", f"%{clean}%", f"%{clean}%"))
        for r in cur.fetchall():
            if _is_successful_outreach_status(r["status"]) and _is_within_days(r["applied_at"] or r["updated_at"], days):
                return True
    return False


def check_applied_by_telegram(username: str, days: int = 365) -> Tuple[bool, str]:
    """Проверяет в SQLite, было ли успешное взаимодействие с @username в Telegram за последние `days` дней."""
    clean_u = (username or "").strip().lstrip("@").lower()
    if not clean_u:
        return False, ""

    with get_connection() as conn:
        tc_cur = conn.execute(
            "SELECT status, reason, updated_at FROM telegram_contacts WHERE LOWER(username) = ? LIMIT 1",
            (clean_u,)
        )
        tc_row = tc_cur.fetchone()
        if tc_row:
            c_status = (tc_row["status"] or "").strip()
            c_reason = (tc_row["reason"] or "").strip()
            if c_status in ("applied", "dialogue_exists") and _is_within_days(tc_row["updated_at"], days):
                return True, c_reason or f"В базе контактов Telegram уже зафиксировано ({c_status})"

        q_cur = conn.execute("""
            SELECT status, updated_at, created_at FROM multichannel_queue
            WHERE channel_type = 'telegram'
              AND LOWER(REPLACE(TRIM(target), '@', '')) = ?
              AND status IN ('sent', 'manual')
        """, (clean_u,))
        for r in q_cur.fetchall():
            if _is_within_days(r["updated_at"] or r["created_at"], days):
                return True, f"В очереди отложенных сообщений уже зафиксирована отправка на @{clean_u}"

        pat = re.compile(rf'(?:^|[^a-z0-9_])(?:@|t\.me/|telegram\.me/){re.escape(clean_u)}(?:[^a-z0-9_]|$)', re.I)
        v_cur = conn.execute("""
            SELECT url, status, reason, extra_data, applied_at, updated_at FROM vacancies
            WHERE LOWER(url) LIKE ? OR LOWER(reason) LIKE ? OR LOWER(extra_data) LIKE ?
        """, (f"%{clean_u}%", f"%{clean_u}%", f"%{clean_u}%"))
        for r in v_cur.fetchall():
            if not _is_successful_outreach_status(r["status"]):
                continue
            if not _is_within_days(r["applied_at"] or r["updated_at"], days):
                continue
            blob = f"{r['url'] or ''} {r['reason'] or ''} {r['extra_data'] or ''}"
            if pat.search(blob):
                return True, f"В истории откликов уже зафиксирована успешная отправка на @{clean_u}"

    return False, ""


_ATS_HOST_FAMILY_SUFFIXES: Tuple[Tuple[str, str], ...] = (
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("myworkdayjobs.com", "workday"),
    ("myworkdaysite.com", "workday"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("ashbyhq.com", "ashby"),
    ("bamboohr.com", "bamboohr"),
    ("workable.com", "workable"),
    ("recruitee.com", "recruitee"),
    ("teamtailor.com", "teamtailor"),
    ("huntflow.ru", "huntflow"),
    ("potok.io", "potok"),
    ("friend.work", "friendwork"),
    ("talantix.ru", "talantix"),
    ("personio.de", "personio"),
    ("personio.com", "personio"),
    ("breezy.hr", "breezy"),
    ("jazz.co", "jazzhr"),
    ("applytojob.com", "jazzhr"),
    ("pinpointhq.com", "pinpoint"),
    ("rippling.com", "rippling"),
    ("icims.com", "icims"),
    ("taleo.net", "taleo"),
    ("successfactors.com", "successfactors"),
    ("successfactors.eu", "successfactors"),
    ("join.com", "join"),
    ("welcometothejungle.com", "wttj"),
    ("careers-page.com", "manatal"),
)


def normalize_ats_domain_and_family(url: Optional[str]) -> Tuple[str, str]:
    """Извлекает нормализованный домен (без порта и www.) и семейство известной ATS-платформы."""
    if not url or not isinstance(url, str):
        return "", ""
    raw = url.strip()
    if not raw:
        return "", ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        from urllib.parse import urlparse
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().strip(".")
    except Exception:
        return "", ""
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return "", ""

    ats_family = ""
    for suffix, family in _ATS_HOST_FAMILY_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            ats_family = family
            break
    return host, ats_family


def _row_to_ats_playbook(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    d = dict(row)
    try:
        d["playbook"] = json.loads(d.get("playbook_json") or "{}")
    except Exception:
        d["playbook"] = {}
    return d


def _is_playbook_healthy(row: sqlite3.Row) -> bool:
    succ = int(row["success_count"] or 0)
    part = int(row["partial_count"] or 0)
    fail = int(row["fail_count"] or 0)
    if fail >= 3 and succ == 0 and part == 0:
        return False
    if fail > (succ * 2 + part + 2):
        return False
    return True


def get_ats_playbook(url: str) -> Optional[Dict[str, Any]]:
    """
    Возвращает наиболее релевантный здоровый плейбук для URL:
    1) точный domain-плейбук со scope='full'
    2) семейный ats-плейбук со scope='full' (если есть доменная навигация — объединяет navigation_steps)
    3) точный domain-плейбук со scope='navigation'
    4) семейный ats-плейбук со scope='navigation'
    """
    domain, ats_family = normalize_ats_domain_and_family(url)
    if not domain and not ats_family:
        return None

    with get_connection() as conn:
        dom_row = None
        fam_row = None
        if domain:
            r = conn.execute(
                "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
                (f"domain:{domain}",)
            ).fetchone()
            if r and _is_playbook_healthy(r):
                dom_row = r
        if ats_family:
            r = conn.execute(
                "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
                (f"ats:{ats_family}",)
            ).fetchone()
            if r and _is_playbook_healthy(r):
                fam_row = r

        if dom_row and dom_row["scope"] == "full":
            return _row_to_ats_playbook(dom_row)

        if fam_row and fam_row["scope"] == "full":
            res = _row_to_ats_playbook(fam_row)
            if dom_row and res:
                dom_data = _row_to_ats_playbook(dom_row)
                dom_nav = (dom_data or {}).get("playbook", {}).get("navigation_steps") or []
                if dom_nav:
                    pb = dict(res.get("playbook") or {})
                    pb["navigation_steps"] = dom_nav
                    res["playbook"] = pb
            return res

        if dom_row:
            return _row_to_ats_playbook(dom_row)
        if fam_row:
            return _row_to_ats_playbook(fam_row)
    return None


def get_ats_playbook_by_key(playbook_key: str) -> Optional[Dict[str, Any]]:
    """Возвращает плейбук по его точному ключу."""
    if not playbook_key:
        return None
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
            (playbook_key,)
        ).fetchone()
        return _row_to_ats_playbook(row)


def _compute_playbook_counters(
    existing: Optional[sqlite3.Row],
    outcome: str,
    steps_count: int = 0
) -> Tuple[int, int, int, float]:
    """Вычисляет обновлённые счётчики успехов/сбоев и среднее число шагов."""
    succ = int(existing["success_count"] or 0) if existing else 0
    part = int(existing["partial_count"] or 0) if existing else 0
    fail = int(existing["fail_count"] or 0) if existing else 0
    avg_steps = float(existing["avg_steps"] or 0.0) if existing else 0.0

    if outcome == "success":
        if steps_count > 0:
            avg_steps = round(((avg_steps * succ) + steps_count) / (succ + 1), 2)
        succ += 1
    elif outcome == "partial":
        part += 1
    elif outcome == "fail":
        fail += 1
    return succ, part, fail, avg_steps


def upsert_ats_playbook(
    playbook_key: str,
    domain: str,
    ats_family: str,
    scope: str,
    playbook_data: Dict[str, Any],
    steps_count: int = 0,
    outcome: str = "success"
) -> Dict[str, Any]:
    """Создаёт или обновляет плейбук прохождения внешнего сайта/ATS."""
    now = datetime.now().isoformat()
    pb_json = json.dumps(playbook_data or {}, ensure_ascii=False)
    clean_scope = "full" if scope == "full" else "navigation"

    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
            (playbook_key,)
        ).fetchone()
        succ, part, fail, new_avg = _compute_playbook_counters(existing, outcome, steps_count)
        if existing:
            final_scope = "full" if (existing["scope"] == "full" or clean_scope == "full") else "navigation"
            conn.execute("""
                UPDATE ats_playbooks
                SET domain = ?,
                    ats_family = ?,
                    scope = ?,
                    playbook_json = ?,
                    success_count = ?,
                    partial_count = ?,
                    fail_count = ?,
                    avg_steps = ?,
                    last_steps = ?,
                    last_used_at = ?,
                    updated_at = ?
                WHERE playbook_key = ?
            """, (
                domain or existing["domain"],
                ats_family if ats_family is not None else existing["ats_family"],
                final_scope,
                pb_json,
                succ,
                part,
                fail,
                new_avg,
                int(steps_count or existing["last_steps"] or 0),
                now,
                now,
                playbook_key,
            ))
        else:
            conn.execute("""
                INSERT INTO ats_playbooks (
                    playbook_key, domain, ats_family, scope, playbook_json,
                    success_count, partial_count, fail_count,
                    avg_steps, last_steps, last_used_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                playbook_key,
                domain,
                ats_family or "",
                clean_scope,
                pb_json,
                succ,
                part,
                fail,
                new_avg,
                int(steps_count or 0),
                now,
                now,
            ))

        row = conn.execute(
            "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
            (playbook_key,)
        ).fetchone()
        return _row_to_ats_playbook(row) or {}


def record_ats_playbook_outcome(playbook_key: str, outcome: str, steps_count: int = 0) -> None:
    """Обновляет статистику успешности/отказов уже использованного плейбука."""
    if not playbook_key:
        return
    now = datetime.now().isoformat()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM ats_playbooks WHERE playbook_key = ?",
            (playbook_key,)
        ).fetchone()
        if not existing:
            return
        succ, part, fail, new_avg = _compute_playbook_counters(existing, outcome, steps_count)
        conn.execute("""
            UPDATE ats_playbooks
            SET success_count = ?,
                partial_count = ?,
                fail_count = ?,
                avg_steps = ?,
                last_steps = CASE WHEN ? > 0 THEN ? ELSE last_steps END,
                last_used_at = ?
            WHERE playbook_key = ?
        """, (succ, part, fail, new_avg, int(steps_count or 0), int(steps_count or 0), now, playbook_key))


def record_action_strategy_outcome(
    url_or_domain: Optional[str],
    action_name: str,
    strategy_id: str,
    success: bool,
    error_text: str = "",
) -> None:
    """Фиксирует успех/сбой конкретной стратегии Action-модуля по домену и семейству ATS."""
    act = (action_name or "").strip().upper()
    strat = (strategy_id or "").strip()
    if not act or not strat:
        return
    domain, ats_family = normalize_ats_domain_and_family(url_or_domain)
    if not domain or domain == "about":
        return

    now = datetime.now().isoformat()
    clean_err = (error_text or "").strip()[:300]
    targets = [(domain, ats_family or "")]
    if ats_family:
        targets.append(("__ats_family__", ats_family))

    with get_connection() as conn:
        for tgt_dom, tgt_fam in targets:
            conn.execute(
                """
                INSERT INTO ats_action_telemetry (
                    domain, ats_family, action_name, strategy_id,
                    success_count, fail_count, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain, ats_family, action_name, strategy_id) DO UPDATE SET
                    success_count = ats_action_telemetry.success_count + excluded.success_count,
                    fail_count = ats_action_telemetry.fail_count + excluded.fail_count,
                    last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE ats_action_telemetry.last_error END,
                    updated_at = excluded.updated_at
                """,
                (
                    tgt_dom,
                    tgt_fam,
                    act,
                    strat,
                    1 if success else 0,
                    0 if success else 1,
                    "" if success else clean_err,
                    now,
                ),
            )


def get_preferred_strategies_for_domain(
    url_or_domain: Optional[str],
    action_name: str,
    default_order: Optional[List[str]] = None,
) -> List[str]:
    """
    Возвращает стратегии Action-модуля в порядке приоритета для сайта/ATS:
    проверенные успешные идут первыми, неиспробованные сохраняют базовый порядок,
    а стабильно проваливающиеся (fail >= 2 при 0 успехов) сдвигаются в конец.
    """
    base = list(dict.fromkeys(default_order or []))
    act = (action_name or "").strip().upper()
    domain, ats_family = normalize_ats_domain_and_family(url_or_domain)
    if not act or not domain or domain == "about":
        return base

    stats: Dict[str, Tuple[int, int, int]] = {}
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT strategy_id, success_count, fail_count,
                   CASE WHEN domain = ? THEN 2 ELSE 1 END AS specificity
            FROM ats_action_telemetry
            WHERE action_name = ? AND (domain = ? OR (ats_family != '' AND ats_family = ?))
            """,
            (domain, act, domain, ats_family or ""),
        ).fetchall()

    for r in rows:
        sid = r["strategy_id"]
        succ = int(r["success_count"] or 0)
        fail = int(r["fail_count"] or 0)
        spec = int(r["specificity"] or 1)
        prev = stats.get(sid)
        if not prev or spec > prev[2]:
            stats[sid] = (succ, fail, spec)
        elif spec == prev[2]:
            stats[sid] = (prev[0] + succ, prev[1] + fail, spec)

    for sid in stats:
        if sid not in base:
            base.append(sid)

    if not stats:
        return base

    base_idx = {sid: i for i, sid in enumerate(base)}

    def _rank_key(sid: str):
        succ, fail, _ = stats.get(sid, (0, 0, 0))
        if succ == 0 and fail == 0:
            tier = 1
            score = 0.0
        elif succ > 0 and succ >= fail:
            tier = 0
            score = -((succ + 1.0) / (succ + fail + 2.0)) - (succ * 0.01)
        elif succ > 0:
            tier = 2
            score = -((succ + 1.0) / (succ + fail + 2.0))
        elif fail >= 2:
            tier = 4
            score = float(fail)
        else:
            tier = 3
            score = float(fail)
        return (tier, score, base_idx.get(sid, 999))

    return sorted(base, key=_rank_key)


def format_action_telemetry_for_prompt(url_or_domain: Optional[str]) -> str:
    """Короткая сводка проверенных рабочих стратегий действий для промпта планировщика.

    Выводит только действия с хотя бы одной подтверждённой рабочей стратегией (succ > 0):
    показ чисто провальных внутренних стратегий (0 ok / N fail) в промпте планировщика
    провоцирует LLM пропускать обязательные поля/загрузки резюме, хотя перебором стратегий
    автоматически управляет исполнитель через get_preferred_strategies_for_domain().
    """
    domain, ats_family = normalize_ats_domain_and_family(url_or_domain)
    if not domain or domain == "about":
        return "None"

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT action_name, strategy_id, SUM(success_count) AS succ, SUM(fail_count) AS fail
            FROM ats_action_telemetry
            WHERE domain = ? OR (ats_family != '' AND ats_family = ? AND domain = '__ats_family__')
            GROUP BY action_name, strategy_id
            HAVING succ > 0
            ORDER BY action_name, succ DESC, fail ASC
            """,
            (domain, ats_family or ""),
        ).fetchall()

    if not rows:
        return "None"

    by_action: Dict[str, List[str]] = {}
    for r in rows:
        act = r["action_name"]
        sid = r["strategy_id"]
        succ = int(r["succ"] or 0)
        fail = int(r["fail"] or 0)
        by_action.setdefault(act, []).append(f"{sid} ({succ} ok / {fail} fail)")

    lines = [
        "Note: Internal strategy selection/retries are handled automatically by the executor — NEVER skip a required field or CV upload based on telemetry."
    ]
    lines.extend(f"- {act}: {', '.join(items[:4])}" for act, items in by_action.items())
    return "\n".join(lines[:7])



def _row_to_error_incident(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    d = dict(row)
    for json_col, out_key, default_val in [
        ("sample_urls_json", "sample_urls", []),
        ("last_dom_snapshot_json", "last_dom_snapshot", {}),
        ("last_extra_json", "last_extra", {}),
        ("fix_history_json", "fix_history", []),
    ]:
        raw = d.get(json_col)
        try:
            d[out_key] = json.loads(raw) if raw else default_val
        except Exception:
            d[out_key] = default_val
    return d


def record_error_incident(
    error_signature: str,
    platform: str = "",
    source_file: str = "",
    function_name: str = "",
    url: str = "",
    error_message: str = "",
    dom_snapshot: Optional[Dict[str, Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
    human_summary: str = "",
) -> Dict[str, Any]:
    """Сохраняет или инкрементирует повторяющийся инцидент сбоя в SQLite (включая фиксацию регрессий)."""
    sig = (error_signature or "").strip()[:240]
    if not sig:
        return {}
    now = datetime.now().isoformat()
    clean_url = (url or "").strip()[:500]
    clean_msg = (error_message or "").strip()[:1500]
    clean_summary = (human_summary or "").strip()[:300]
    snap_json = json.dumps(dom_snapshot or {}, ensure_ascii=False)[:12000]
    extra_json = json.dumps(extra or {}, ensure_ascii=False)[:4000]

    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM error_incidents WHERE error_signature = ?",
            (sig,),
        ).fetchone()

        if existing:
            try:
                urls = json.loads(existing["sample_urls_json"] or "[]")
                if not isinstance(urls, list):
                    urls = []
            except Exception:
                urls = []
            if clean_url and clean_url not in urls:
                urls.append(clean_url)
                urls = urls[-8:]

            prev_status = (existing["status"] or "open").lower()
            was_fixed_state = prev_status in ("verifying", "verified", "resolved", "dismissed")
            new_count = 1 if was_fixed_state else int(existing["occurrence_count"] or 0) + 1
            new_regression = int(existing["regression_count"] or 0) + (1 if was_fixed_state else 0)
            conn.execute("""
                UPDATE error_incidents
                SET platform = COALESCE(NULLIF(?, ''), platform),
                    source_file = COALESCE(NULLIF(?, ''), source_file),
                    function_name = COALESCE(NULLIF(?, ''), function_name),
                    human_summary = COALESCE(NULLIF(?, ''), human_summary),
                    sample_url = COALESCE(NULLIF(?, ''), sample_url),
                    sample_urls_json = ?,
                    last_error_message = ?,
                    last_dom_snapshot_json = ?,
                    last_extra_json = ?,
                    occurrence_count = ?,
                    regression_count = ?,
                    status = 'open',
                    first_seen_at = CASE WHEN ? THEN ? ELSE first_seen_at END,
                    last_seen_at = ?
                WHERE error_signature = ?
            """, (
                platform or "",
                source_file or "",
                function_name or "",
                clean_summary,
                clean_url,
                json.dumps(urls, ensure_ascii=False),
                clean_msg,
                snap_json,
                extra_json,
                new_count,
                new_regression,
                1 if was_fixed_state else 0,
                now,
                now,
                sig,
            ))
        else:
            urls = [clean_url] if clean_url else []
            conn.execute("""
                INSERT INTO error_incidents (
                    error_signature, platform, source_file, function_name, human_summary,
                    sample_url, sample_urls_json, last_error_message,
                    last_dom_snapshot_json, last_extra_json,
                    occurrence_count, status, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'open', ?, ?)
            """, (
                sig,
                platform or "",
                source_file or "",
                function_name or "",
                clean_summary,
                clean_url,
                json.dumps(urls, ensure_ascii=False),
                clean_msg,
                snap_json,
                extra_json,
                now,
                now,
            ))

        row = conn.execute(
            "SELECT * FROM error_incidents WHERE error_signature = ?",
            (sig,),
        ).fetchone()
        return _row_to_error_incident(row) or {}


def get_error_incidents_for_matching(limit: int = 35) -> List[Dict[str, Any]]:
    """Возвращает активные и проверяемые инциденты для семантической кластеризации через LLM."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM error_incidents
            WHERE status IN ('open', 'verifying', 'verified')
            ORDER BY last_seen_at DESC
            LIMIT ?
        """, (max(1, int(limit)),)).fetchall()
        return [r for r in (_row_to_error_incident(row) for row in rows) if r]


def get_recurring_error_incidents(
    min_occurrences: int = 2,
    status: str = "open",
    limit: int = 25,
) -> List[Dict[str, Any]]:
    """Возвращает повторяющиеся инциденты (включая регрессии после предыдущих фиксов даже с count=1)."""
    with get_connection() as conn:
        if status == "open":
            rows = conn.execute("""
                SELECT * FROM error_incidents
                WHERE status = 'open'
                  AND (
                    occurrence_count >= ?
                    OR COALESCE(regression_count, 0) > 0
                    OR last_extra_json LIKE '%"immediate_report": true%'
                    OR last_extra_json LIKE '%"immediate_report":true%'
                  )
                ORDER BY COALESCE(regression_count, 0) DESC, occurrence_count DESC, last_seen_at DESC
                LIMIT ?
            """, (max(1, int(min_occurrences)), max(1, int(limit)))).fetchall()
        elif status:
            rows = conn.execute("""
                SELECT * FROM error_incidents
                WHERE status = ? AND occurrence_count >= ?
                ORDER BY occurrence_count DESC, last_seen_at DESC
                LIMIT ?
            """, (status, max(1, int(min_occurrences)), max(1, int(limit)))).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM error_incidents
                WHERE occurrence_count >= ?
                ORDER BY occurrence_count DESC, last_seen_at DESC
                LIMIT ?
            """, (max(1, int(min_occurrences)), max(1, int(limit)))).fetchall()
        return [r for r in (_row_to_error_incident(row) for row in rows) if r]


def _count_processed_vacancies_since(conn: sqlite3.Connection, since_iso: str, platform: str = "") -> int:
    if not since_iso:
        return 0
    plat = (platform or "").strip().lower()
    if plat == "hh":
        row = conn.execute("""
            SELECT COUNT(*) AS cnt FROM vacancies
            WHERE applied_at > ? AND (LOWER(COALESCE(platform, '')) LIKE '%headhunter%' OR LOWER(COALESCE(platform, '')) = 'hh')
        """, (since_iso,)).fetchone()
    elif plat:
        row = conn.execute("""
            SELECT COUNT(*) AS cnt FROM vacancies
            WHERE applied_at > ? AND LOWER(COALESCE(platform, '')) LIKE ?
        """, (since_iso, f"%{plat}%")).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM vacancies WHERE applied_at > ?",
            (since_iso,),
        ).fetchone()
    return int(row["cnt"] or 0) if row else 0


def resolve_error_incident(error_signature: str, resolution_note: str = "") -> bool:
    """Переводит инцидент в статус наблюдения ('verifying') и сохраняет историю внесённой правки."""
    if not error_signature:
        return False
    now = datetime.now().isoformat()
    clean_note = (resolution_note or "").strip()[:1200]
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT fix_attempts, fix_history_json FROM error_incidents WHERE error_signature = ?",
            (error_signature.strip(),),
        ).fetchone()
        if not existing:
            return False

        try:
            history = json.loads(existing["fix_history_json"] or "[]")
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []

        next_attempt = int(existing["fix_attempts"] or 0) + 1
        if clean_note:
            history.append({
                "attempt": next_attempt,
                "resolved_at": now,
                "note": clean_note,
            })
            history = history[-10:]

        cur = conn.execute("""
            UPDATE error_incidents
            SET status = 'verifying',
                resolved_at = ?,
                fix_attempts = ?,
                resolution_note = COALESCE(NULLIF(?, ''), resolution_note),
                fix_history_json = ?
            WHERE error_signature = ?
        """, (now, next_attempt, clean_note, json.dumps(history, ensure_ascii=False), error_signature.strip()))
        return cur.rowcount > 0


def dismiss_error_incident(error_signature: str) -> bool:
    """Скрывает уже подтверждённый или архивный инцидент из панели."""
    if not error_signature:
        return False
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE error_incidents SET status = 'dismissed' WHERE error_signature = ?",
            (error_signature.strip(),),
        )
        return cur.rowcount > 0


def get_and_refresh_verification_incidents(
    min_hours: float = 24.0,
    min_runs: int = 5,
    fast_runs: int = 15,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """
    Проверяет инциденты в статусах 'verifying' и 'verified':
    если с момента resolved_at прошло достаточно времени и обработано >= min_runs вакансий
    (или >= fast_runs вакансий без единого повторения), переводит их в 'verified'.
    """
    now_dt = datetime.now()
    result: List[Dict[str, Any]] = []
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT * FROM error_incidents
            WHERE status IN ('verifying', 'verified')
            ORDER BY resolved_at DESC, last_seen_at DESC
            LIMIT ?
        """, (max(1, int(limit)),)).fetchall()

        for row in rows:
            item = _row_to_error_incident(row)
            if not item:
                continue
            resolved_at = item.get("resolved_at") or ""
            runs_since = _count_processed_vacancies_since(conn, resolved_at, item.get("platform") or "")
            hours_since = 0.0
            if resolved_at:
                try:
                    hours_since = max(0.0, (now_dt - datetime.fromisoformat(resolved_at)).total_seconds() / 3600.0)
                except Exception:
                    hours_since = 0.0

            is_confirmed = (
                (hours_since >= min_hours and runs_since >= min_runs)
                or (runs_since >= fast_runs)
            )
            if item.get("status") == "verifying" and is_confirmed:
                conn.execute(
                    "UPDATE error_incidents SET status = 'verified' WHERE error_signature = ?",
                    (item["error_signature"],),
                )
                item["status"] = "verified"

            item["hours_since_resolved"] = round(hours_since, 1)
            item["runs_since_resolved"] = runs_since
            item["verify_target_hours"] = min_hours
            item["verify_target_runs"] = min_runs
            result.append(item)
    return result


def mark_telegram_posts_seen(entries: List[Dict[str, str]]) -> int:
    """Сохраняет проанализированные посты Telegram (не-вакансии, дубли), чтобы не проверять их повторно."""
    if not entries:
        return 0
    now_iso = datetime.now().isoformat()
    saved = 0
    with get_connection() as conn:
        for item in entries:
            p_key = (item.get("post_key") or "").strip()
            if not p_key:
                continue
            channel = (item.get("channel") or "").strip()
            post_link = (item.get("post_link") or "").strip()
            reason = (item.get("reason") or "").strip()[:200]
            cur = conn.execute(
                """
                INSERT INTO telegram_seen_posts (post_key, channel, post_link, reason, seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(post_key) DO UPDATE SET
                    post_link = CASE WHEN excluded.post_link != '' THEN excluded.post_link ELSE telegram_seen_posts.post_link END,
                    reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE telegram_seen_posts.reason END,
                    seen_at = excluded.seen_at
                """,
                (p_key, channel, post_link, reason, now_iso),
            )
            if cur.rowcount > 0:
                saved += 1
    return saved


def get_seen_telegram_post_keys() -> Set[str]:
    """Возвращает множество всех ранее проанализированных ключей и ссылок постов Telegram."""
    keys: Set[str] = set()
    with get_connection() as conn:
        cur = conn.execute("SELECT post_key, post_link FROM telegram_seen_posts")
        for r in cur.fetchall():
            pk = (r["post_key"] or "").strip()
            pl = (r["post_link"] or "").strip()
            if pk:
                keys.add(pk)
            if pl:
                keys.add(pl)
    return keys


HH_RESUME_BOOST_STATE_KEY = "hh_resume_boost"


def get_app_state(key: str) -> Optional[Dict[str, Any]]:
    """Читает JSON-состояние из таблицы app_state по ключу."""
    clean_key = (key or "").strip()
    if not clean_key:
        return None
    with get_connection() as conn:
        row = conn.execute(
            "SELECT value_json, updated_at FROM app_state WHERE key = ? LIMIT 1",
            (clean_key,),
        ).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["value_json"] or "{}")
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    if row["updated_at"] and "updated_at" not in data:
        data["updated_at"] = row["updated_at"]
    return data


def set_app_state(key: str, value: Dict[str, Any]) -> Dict[str, Any]:
    """Сохраняет JSON-состояние в таблицу app_state по ключу."""
    clean_key = (key or "").strip()
    if not clean_key:
        return {}
    payload = dict(value) if isinstance(value, dict) else {}
    now_iso = datetime.now().isoformat()
    payload["updated_at"] = now_iso
    serialized = json.dumps(payload, ensure_ascii=False)
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO app_state (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (clean_key, serialized, now_iso),
        )
    return payload


def delete_app_state(key: str) -> bool:
    """Удаляет запись состояния из app_state по ключу."""
    clean_key = (key or "").strip()
    if not clean_key:
        return False
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM app_state WHERE key = ?", (clean_key,))
        return cur.rowcount > 0


def get_hh_resume_boost_state() -> Optional[Dict[str, Any]]:
    """Возвращает сохранённое состояние последнего поднятия резюме на HeadHunter."""
    return get_app_state(HH_RESUME_BOOST_STATE_KEY)


def save_hh_resume_boost_state(
    next_boost_at: str,
    status: str,
    last_boost_at: Optional[str] = None,
    reason: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Сохраняет время последнего/следующего поднятия резюме HH в app_state."""
    prev = get_hh_resume_boost_state() or {}
    payload: Dict[str, Any] = {
        "last_boost_at": last_boost_at if last_boost_at is not None else prev.get("last_boost_at"),
        "next_boost_at": (next_boost_at or "").strip(),
        "status": (status or "").strip(),
        "reason": (reason or "").strip()[:300],
    }
    if isinstance(extra, dict):
        for k, v in extra.items():
            if k not in payload:
                payload[k] = v
    return set_app_state(HH_RESUME_BOOST_STATE_KEY, payload)


init_db()
