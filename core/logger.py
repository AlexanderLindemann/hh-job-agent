import inspect
import os
from datetime import datetime
from typing import Optional, List, Dict, Any
from core import db


def _is_failure_status(status: str) -> bool:
    st = (status or "").strip().upper()
    if not st:
        return False
    return any(tok in st for tok in ("НЕ УДАЛОСЬ", "ОШИБКА", "FAILED", "ERROR"))


def _is_success_status(status: str) -> bool:
    st = (status or "").strip().upper()
    if not st:
        return False
    return any(tok in st for tok in ("УСПЕШ", "ОТПРАВЛЕНО", "ОТКЛИКНУЛИСЬ", "ДОСТАВЛЕНО"))


def _get_min_fit_score() -> int:
    try:
        import json
        cfg_path = db.get_data_path("config.json")
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            val = int(data.get("min_fit_score", 7))
            if val > 0:
                return val
    except Exception:
        pass
    return 7


def _sync_failed_queue_state(
    platform: str,
    title: str,
    company: str,
    url: str,
    score: int,
    lang: str,
    status: str,
    reason: str,
    cover_letter: str = "",
) -> None:
    if not url:
        return
    try:
        if _is_success_status(status):
            db.resolve_failed_queue_items_by_url(url)
            return
        if _is_failure_status(status) and score >= _get_min_fit_score():
            db.enqueue_failed_application(
                source=platform or "external",
                url=url,
                title=title,
                company=company,
                cover_letter=cover_letter or "",
                score=score,
                lang=lang or "ru",
                reason=reason or status,
            )
    except Exception:
        pass


def _infer_caller_location() -> tuple[str, str]:
    """Определяет вызывающий файл и функцию агента (пропуская logger.py)."""
    try:
        for frame_info in inspect.stack()[2:10]:
            fname = os.path.basename(frame_info.filename or "")
            if fname and fname not in ("logger.py", "db.py"):
                return fname, frame_info.function or ""
    except Exception:
        pass
    return "logger.py", "log_application"


def _maybe_report_failure_incident(
    platform: str,
    title: str,
    company: str,
    url: str,
    status: str,
    reason: str,
) -> None:
    if not _is_failure_status(status):
        return
    try:
        from core import error_reporter
        src_file, fn_name = _infer_caller_location()
        error_reporter.report_failure_incident(
            platform=platform,
            source_file=src_file,
            function_name=fn_name,
            error_message=reason or status,
            url=url,
            extra={"status": status, "title": title, "company": company},
        )
    except Exception:
        pass

def _matches_url(u1, u2):
    """Сравнивает два URL на эквивалентность через канонизацию."""
    return db.canonical_url(u1) == db.canonical_url(u2) if (u1 and u2) else False

def log_application(
    platform: str,
    title: str,
    company: str,
    url: str,
    score: Any,
    lang: str = "ru",
    status: str = "ОТПРАВЛЕНО",
    reason: str = "",
    verdict: Optional[str] = None,
    cover_letter: Optional[str] = None,
    details: Optional[str] = None,
    ext_urls: Optional[List[str]] = None,
    extra_data: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Записывает или обновляет запись о вакансии напрямую в базе данных SQLite (job_agent.db).
    Исключает дублирование данных и сторонние текстовые файлы.
    """
    clean_title = (title or "").replace("|", "-").strip()
    clean_company = (company or "").replace("|", "-").strip()
    clean_reason = (reason or "").replace("|", "-").strip()
    score_val = score if isinstance(score, int) else 0

    data = {
        "url": url,
        "platform": platform,
        "title": clean_title,
        "company": clean_company,
        "score": score_val,
        "lang": lang or "ru",
        "status": status,
        "reason": clean_reason,
        "applied_at": datetime.now().isoformat()
    }
    if verdict:
        data["verdict"] = verdict
    if cover_letter:
        data["cover_letter"] = cover_letter
    if details:
        data["details"] = details
    if ext_urls:
        data["ext_urls"] = ext_urls
    if extra_data and isinstance(extra_data, dict):
        data.update(extra_data)

    try:
        res = db.upsert_vacancy(data)
        _maybe_report_failure_incident(
            platform=platform,
            title=clean_title,
            company=clean_company,
            url=url,
            status=status,
            reason=clean_reason,
        )
        _sync_failed_queue_state(
            platform=platform,
            title=clean_title,
            company=clean_company,
            url=url,
            score=score_val,
            lang=lang or "ru",
            status=status,
            reason=clean_reason,
            cover_letter=cover_letter or "",
        )
        return res
    except Exception as e_db:
        print(f"Ошибка сохранения в SQLite (log_application): {e_db}")
        return {}

def update_application_log(
    url: str,
    status: str,
    reason: str = "",
    platform: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None,
    score: Optional[int] = None,
    lang: str = "ru",
    keep_date: bool = True,
    fallback_date: Optional[str] = None
) -> Dict[str, Any]:
    """
    Обновляет статус и причину вакансии в SQLite (job_agent.db).
    """
    clean_reason = (reason or "").replace("|", "-").strip()
    score_val = score if isinstance(score, int) else None

    try:
        res = db.update_vacancy_status(
            url=url,
            status=status,
            reason=clean_reason,
            platform=platform,
            company=company,
            title=title,
            score=score_val,
            lang=lang,
            keep_date=keep_date,
            fallback_date=fallback_date
        )
        _maybe_report_failure_incident(
            platform=platform or (res.get("platform") if isinstance(res, dict) else "") or "",
            title=title or (res.get("title") if isinstance(res, dict) else "") or "",
            company=company or (res.get("company") if isinstance(res, dict) else "") or "",
            url=url,
            status=status,
            reason=clean_reason,
        )
        if _is_success_status(status):
            _sync_failed_queue_state(
                platform=platform or "",
                title=title or "",
                company=company or "",
                url=url,
                score=score_val or 0,
                lang=lang or "ru",
                status=status,
                reason=clean_reason,
            )
        return res
    except Exception as e_db:
        print(f"Ошибка обновления в SQLite (update_application_log): {e_db}")
        return {}

def export_vacancies_to_csv(filepath: str = "vacancies_export.csv"):
    """Экспортирует текущую базу вакансий в CSV по требованию (для просмотра в Excel/Sheets)."""
    import csv
    vacancies = db.get_all_vacancies()
    with open(filepath, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["ID", "URL", "Площадка", "Компания", "Вакансия", "Оценка", "Язык", "Статус", "Причина", "Дата отклика"])
        for v in vacancies:
            writer.writerow([
                v.get("id"),
                v.get("url"),
                v.get("platform"),
                v.get("company"),
                v.get("title"),
                v.get("score"),
                v.get("lang"),
                v.get("status"),
                v.get("reason"),
                v.get("applied_at")
            ])

