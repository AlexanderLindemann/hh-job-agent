#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deferred_agent.py - Единый агент для выполнения отложенных отправлений
(накопленные сообщения в Telegram, Gmail и подача резюме на сторонних сайтах ATS).
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import sys
import argparse
from typing import Optional, List, Dict, Any
from playwright.sync_api import sync_playwright

from core import db
from core import browser_resilience
from core.logger import log_application
from core.browser_streamer import get_active_streamer, BrowserStreamer

def notify_user_macos(title: str, message: str):
    """Отправляет нативное уведомление ОС со звуковым сигналом."""
    try:
        from ats.captcha_solver import notify_macos, alert_sound
        notify_macos(title, message, min_interval_sec=0.0)
        alert_sound(min_interval_sec=0.0)
    except Exception:
        pass

def run_deferred_telegram(
    streamer: Optional[BrowserStreamer] = None,
    playwright_instance=None,
    source: Optional[str] = "all",
    period: Optional[str] = "all",
    item_id: Optional[int] = None
) -> int:
    """Пакетная отправка накопленных сообщений через Telegram Web по очереди multichannel_queue."""
    src_filter = None if (not source or source.lower() == "all") else source.lower()
    items = db.get_pending_queue_items(channel_type="telegram", source=src_filter, period=period, item_id=item_id)
    if not items:
        label = f" (источник: {src_filter})" if src_filter else ""
        period_label = f", за {period} дн." if str(period).isdigit() else ""
        print(f"[Отложенные Telegram] В очереди Telegram{label}{period_label} нет ожидающих контактов.")
        return 0

    tg_tasks = []
    for it in items:
        source_name = it.get("source") or "Отложенные"
        tg_tasks.append({
            "queue_id": it["id"],
            "target": it["target"],
            "vacancy_title": it.get("title", ""),
            "company": it.get("company", ""),
            "message_text": it.get("cover_letter", ""),
            "cv_file": it.get("pdf_path", ""),
            "vac_url": it.get("vac_url", ""),
            "score": it.get("score", 8),
            "lang": it.get("lang", "ru"),
            "platform": f"{source_name.title()} (Telegram)"
        })

    from agents.telegram_sender import batch_send_telegram_applications
    print(f"\n [Отложенные Telegram] Запуск пакетной отправки {len(tg_tasks)} сообщений через веб-версию Telegram...")
    results_tg = batch_send_telegram_applications(
        tasks=tg_tasks,
        streamer=streamer,
        playwright_instance=playwright_instance
    )
    sent_count = 0
    for res in results_tg:
        q_id = res.get("queue_id")
        if res.get("success"):
            sent_count += 1
            if q_id:
                db.mark_queue_item_status(q_id, "sent")
            log_application(
                platform=res.get("platform", "Отложенные (Telegram)"),
                title=res.get("vacancy_title", ""),
                company=res.get("company", ""),
                url=res.get("vac_url", ""),
                score=res.get("score", 8),
                lang=res.get("lang", "ru"),
                status="Успешно",
                reason=f"Telegram ({res.get('target')}): {res.get('reason')}",
                cover_letter=res.get("message_text", ""),
                details=f"Telegram ({res.get('target')}): {res.get('reason')}"
            )
            notify_user_macos("Отложенные Отклик отправлен (Telegram)!", f"{res['vacancy_title']} в {res['company']}")
        elif res.get("skipped"):
            if q_id:
                db.mark_queue_item_status(q_id, "dismissed", str(res.get("reason", "Пропущено при отправке в Telegram")))
        else:
            if q_id:
                db.mark_queue_item_status(q_id, "failed", str(res.get("reason", "Ошибка отправки в Telegram")))
    print(f"[Отложенные Telegram] Завершено: успешно {sent_count} из {len(tg_tasks)}")
    return sent_count

def run_deferred_email(
    streamer: Optional[BrowserStreamer] = None,
    playwright_instance=None,
    source: Optional[str] = "all",
    period: Optional[str] = "all",
    item_id: Optional[int] = None
) -> int:
    """Пакетная отправка накопленных писем через Gmail Web по очереди multichannel_queue."""
    src_filter = None if (not source or source.lower() == "all") else source.lower()
    items = db.get_pending_queue_items(channel_type="email", source=src_filter, period=period, item_id=item_id)
    if not items:
        label = f" (источник: {src_filter})" if src_filter else ""
        period_label = f", за {period} дн." if str(period).isdigit() else ""
        print(f"[Отложенные Email] В очереди Email{label}{period_label} нет ожидающих адресов.")
        return 0

    email_tasks = []
    for it in items:
        source_name = it.get("source") or "Отложенные"
        email_tasks.append({
            "queue_id": it["id"],
            "to_email": it["target"],
            "vacancy_title": it.get("title", ""),
            "company": it.get("company", ""),
            "cover_letter": it.get("cover_letter", ""),
            "cv_pdf_path": it.get("pdf_path", ""),
            "vac_url": it.get("vac_url", ""),
            "score": it.get("score", 8),
            "lang": it.get("lang", "ru"),
            "platform": f"{source_name.title()} (Email)"
        })

    from agents.email_sender import batch_send_gmail_applications
    print(f"\n [Отложенные Email] Запуск пакетной отправки {len(email_tasks)} писем через веб-версию Gmail...")
    results_emails = batch_send_gmail_applications(
        tasks=email_tasks,
        streamer=streamer,
        playwright_instance=playwright_instance
    )
    sent_count = 0
    for res in results_emails:
        q_id = res.get("queue_id")
        if res.get("success"):
            sent_count += 1
            if q_id:
                db.mark_queue_item_status(q_id, "sent")
            log_application(
                platform=res.get("platform", "Отложенные (Email)"),
                title=res.get("vacancy_title", ""),
                company=res.get("company", ""),
                url=res.get("vac_url", ""),
                score=res.get("score", 8),
                lang=res.get("lang", "ru"),
                status="Успешно",
                reason=f"Email ({res.get('to_email')}): {res.get('reason')}",
                cover_letter=res.get("cover_letter", ""),
                details=f"Email ({res.get('to_email')}): {res.get('reason')}"
            )
            notify_user_macos("Отложенные Отклик отправлен (Email)!", f"{res['vacancy_title']} в {res['company']}")
        elif res.get("skipped"):
            if q_id:
                db.mark_queue_item_status(q_id, "dismissed", str(res.get("reason", "Пропущено при отправке Email")))
        else:
            if q_id:
                db.mark_queue_item_status(q_id, "failed", str(res.get("reason", "Ошибка отправки Email")))
    print(f"[Отложенные Email] Завершено: успешно {sent_count} из {len(email_tasks)}")
    return sent_count

def run_deferred_ats(
    streamer: Optional[BrowserStreamer] = None,
    playwright_instance=None,
    is_headless: bool = True,
    source: Optional[str] = "all",
    period: Optional[str] = "all",
    item_id: Optional[int] = None
) -> int:
    """Подача резюме на накопленных сторонних карьерных сайтах компаний через универсальный ats_handler."""
    from ats.ats_handler import process_ats_queue
    if streamer:
        streamer.stage_name = "ATS Portal"
    src_filter = None if (not source or source.lower() == "all") else source.lower()
    return process_ats_queue(
        streamer=streamer,
        playwright_instance=playwright_instance,
        is_headless=is_headless,
        source=src_filter,
        period=period,
        item_id=item_id
    )

def run_deferred_failed(
    source: Optional[str] = "all",
    period: Optional[str] = "all",
    item_id: Optional[int] = None
) -> int:
    """Повторная отправка неуспешных откликов из очереди отложенных сообщений."""
    src_filter = None if (not source or source.lower() == "all") else source.lower()
    items = db.get_pending_queue_items(channel_type="failed", source=src_filter, period=period, item_id=item_id)
    if not items:
        print("[Отложенные Неуспешные] В очереди нет ожидающих неуспешных откликов.")
        return 0
    from agents.retry_failed_agent import run_retry_failed_vacancies
    sent, _ = run_retry_failed_vacancies(hours_limit=None, target_items=items)
    return sent


def get_deferred_substages_config():
    """Считывает порядок и включенность подэтапов deferred из stages_settings.json."""
    default_order = ["telegram", "email", "ats", "failed"]
    default_settings = {k: True for k in default_order}
    try:
        import json
        from pathlib import Path
        cfg_path = Path("./stages_settings.json")
        if cfg_path.exists():
            with open(cfg_path, "r", encoding="utf-8") as f:
                settings = json.load(f)
            def_cfg = settings.get("deferred", {})
            order = list(def_cfg.get("substages_order") or default_order)
            if "failed" not in order:
                order.append("failed")
            sub_cfg = {}
            for s in def_cfg.get("substages", []):
                sid = (s.get("substage_id") or s.get("channel_type") or "").lower()
                sub_cfg[sid] = s.get("enabled", True)
            return order, sub_cfg
    except Exception:
        pass
    return default_order, default_settings

def run_deferred_all(
    streamer: Optional[BrowserStreamer] = None,
    playwright_instance=None,
    is_headless: bool = True,
    source: Optional[str] = "all",
    period: Optional[str] = "all"
) -> int:
    """Запуск включенных отложенных процессов в порядке, настроенном пользователем."""
    total_sent = 0
    order, sub_cfg = get_deferred_substages_config()
    period_label = f" [период: {period} дн.]" if str(period).isdigit() else f" [период: {period}]"
    print("\n" + "=" * 70)
    print(f"[Отложенные сообщения] НАЧАЛО ЦИКЛА ОТПРАВКИ НАКОПЛЕННЫХ ОТКЛИКОВ{period_label}")
    print(f"Порядок подэтапов: {' -> '.join(order)}")
    print("=" * 70)

    for st in order:
        st_lower = st.lower().strip()
        is_enabled = sub_cfg.get(st_lower, True)
        if not is_enabled:
            print(f"[Отложенные сообщения] Подэтап '{st_lower}' отключен в настройках. Пропуск.")
            continue

        if st_lower == "telegram":
            total_sent += run_deferred_telegram(
                streamer=streamer,
                playwright_instance=playwright_instance,
                source=source,
                period=period
            )
        elif st_lower in ("email", "gmail"):
            total_sent += run_deferred_email(
                streamer=streamer,
                playwright_instance=playwright_instance,
                source=source,
                period=period
            )
        elif st_lower == "ats":
            total_sent += run_deferred_ats(
                streamer=streamer,
                playwright_instance=playwright_instance,
                is_headless=is_headless,
                source=source,
                period=period
            )
        elif st_lower == "failed" and playwright_instance is None:
            total_sent += run_deferred_failed(
                source=source,
                period=period
            )

    print("\n" + "=" * 70)
    print(f"[Отложенные сообщения] ЦИКЛ ЗАВЕРШЕН. Всего отправлено: {total_sent}")
    print("=" * 70)
    return total_sent

def main():
    parser = argparse.ArgumentParser(description="Запуск отложенных отправлений (Telegram, Gmail, ATS).")
    parser.add_argument(
        "--channel",
        choices=["telegram", "email", "ats", "failed", "all"],
        default="all",
        help="Какой канал запустить: telegram, email, ats, failed или all (все последовательно)"
    )
    parser.add_argument(
        "--source",
        default="all",
        help="Фильтр по источнику (hirify, telegram, linkedin, all). По умолчанию 'all'."
    )
    parser.add_argument(
        "--period",
        type=str,
        default="all",
        help="Период отбора отложенных сообщений (количество дней или 'all')"
    )
    parser.add_argument(
        "--item-id",
        type=int,
        default=None,
        help="Запуск отправки только для одной записи очереди по ID"
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=None,
        help="Запуск браузера в фоновом режиме без GUI (по умолчанию определяется AGENT_HEADLESS=1)"
    )
    parser.add_argument(
        "--headful",
        action="store_false",
        dest="headless",
        help="Запуск браузера с отображением окна"
    )
    args, _ = parser.parse_known_args()
    is_headless = (os.environ.get("AGENT_HEADLESS", "1") == "1") if args.headless is None else bool(args.headless)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit(f"Отложенные ({args.channel})")

    streamer = get_active_streamer()
    created_streamer = False
    if streamer is None:
        stage_label = {
            "telegram": "Telegram Web",
            "email": "Gmail Web",
            "ats": "ATS Portal",
            "failed": "Неуспешные отклики",
        }.get(args.channel, "Отложенные сообщения")
        streamer = BrowserStreamer(stage_name=stage_label)
        created_streamer = True

    try:
        if args.channel == "failed":
            run_deferred_failed(source=args.source, period=args.period, item_id=args.item_id)
        else:
            with sync_playwright() as p:
                if args.channel == "telegram":
                    run_deferred_telegram(streamer=streamer, playwright_instance=p, source=args.source, period=args.period, item_id=args.item_id)
                elif args.channel == "email":
                    run_deferred_email(streamer=streamer, playwright_instance=p, source=args.source, period=args.period, item_id=args.item_id)
                elif args.channel == "ats":
                    run_deferred_ats(streamer=streamer, playwright_instance=p, is_headless=is_headless, source=args.source, period=args.period, item_id=args.item_id)
                else:
                    run_deferred_all(streamer=streamer, playwright_instance=p, is_headless=is_headless, source=args.source, period=args.period)
            if args.channel == "all":
                order, sub_cfg = get_deferred_substages_config()
                if "failed" in [s.lower().strip() for s in order] and sub_cfg.get("failed", True):
                    run_deferred_failed(source=args.source, period=args.period)
    finally:
        if created_streamer:
            try:
                streamer.stop()
            except Exception:
                pass

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
