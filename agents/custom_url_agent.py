#!/usr/bin/env python3
"""
Custom URL Job Agent
Выполняет прямой отклик на вакансию по указанному веб-адресу (URL)
через единый платформенный роутер (`platform_router`).
"""

import os
import sys
import time
import json
import argparse
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
os.chdir(PROJECT_DIR)
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from playwright.sync_api import sync_playwright
from core.logger import log_application
from core.browser_streamer import BrowserStreamer
from ats.platform_router import BrowserContextManager, route_and_apply

CONFIG_PATH = PROJECT_DIR / "config.json"
QA_PATH = PROJECT_DIR / "qa_answers.json"

def load_json(path, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def run_custom_url_apply(target_url: str) -> bool:
    print("=" * 70)
    print("[CUSTOM_URL] ЗАПУСК ОТКЛИКА НА ВАКАНСИЮ ПО ПРЯМОЙ ССЫЛКЕ")
    print(f"Целевой URL: {target_url}")
    print(f"Время старта: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)

    cfg = load_json(CONFIG_PATH, {})
    qa_cfg = load_json(QA_PATH, {})
    candidate_cfg = cfg.get("candidate", {})

    # macOS BTM убивает Chrome без видимого UI (force quit) — по умолчанию headed.
    is_headless = os.environ.get("AGENT_HEADLESS", "0") == "1"
    streamer = BrowserStreamer(stage_name="Direct Link")

    start_time = time.time()
    with sync_playwright() as p:
        ctx_mgr = BrowserContextManager(
            playwright_instance=p,
            is_headless=is_headless,
            streamer=streamer,
        )
        try:
            outcome = route_and_apply(
                url=target_url,
                context_manager=ctx_mgr,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title="",
                company="",
                cover_letter=cfg.get("cover_letters", {}).get("ru", ""),
                pdf_path=cfg.get("cv_files", {}).get("ru", ""),
                score=0,
                lang="ru",
                rescore=True,
                enforce_min_score=False,
                skip_if_settled=False,
                playwright_instance=p,
                defer_nested_external=True,
                queue_source="custom_url",
            )
        finally:
            ctx_mgr.close()
            try:
                streamer.stop()
            except Exception:
                pass

    duration = round(time.time() - start_time, 2)
    ok = outcome.success and outcome.status in ("applied", "already_applied", "routed_to_contacts")
    status_label = (
        "ПЕРЕНЕСЕНО В ОТЛОЖЕННЫЕ"
        if outcome.status == "routed_to_contacts"
        else (
            "УЖЕ_ОТКЛИКНУЛИСЬ"
            if outcome.status == "already_applied"
            else (
                "ПРОПУЩЕНО (Регистрация)"
                if outcome.status == "skipped_auth"
                else ("УСПЕШНО ОТПРАВЛЕНО" if ok else "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ")
            )
        )
    )
    platform_label = outcome.platform_label or "Прямой URL"
    title = outcome.title or "Вакансия"
    company = outcome.company or "Внешняя компания"
    final_url = outcome.final_url or target_url
    verdict = outcome.verdict or "Отклик по прямой ссылке пользователя (10/10)"

    print("-" * 70)
    print(f"[CUSTOM_URL] Время обработки ({platform_label}): {duration} сек")
    print(f"[CUSTOM_URL] Результат: {status_label}")
    print(f"[CUSTOM_URL] Детали: {outcome.reason}")
    print("-" * 70)

    if outcome.status != "routed_to_contacts":
        try:
            log_application(
                platform=platform_label,
                title=title,
                company=company,
                url=final_url,
                score=outcome.score or 10,
                lang=outcome.lang or "ru",
                status=status_label,
                reason=outcome.reason,
                verdict=verdict,
                cover_letter=outcome.cover_letter or None,
            )
        except Exception as e_log:
            print(f"Ошибка записи в log/SQLite: {e_log}")

    return ok

def main():
    parser = argparse.ArgumentParser(description="Custom URL Job Agent")
    parser.add_argument("--url", required=True, help="URL вакансии или карьерной страницы для отклика")
    parser.add_argument("--period", type=str, default="all", help="Период поиска (для совместимости)")
    args = parser.parse_args()

    url = args.url.strip()
    if not url:
        print("[CUSTOM_URL] Не передан URL!")
        sys.exit(1)

    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    success = run_custom_url_apply(url)
    if success:
        print("[CUSTOM_URL] Работа этапа успешно завершена.")
        sys.exit(0)
    else:
        print("[CUSTOM_URL] Этап завершился с ошибкой или отклик не был завершен.")
        sys.exit(1)

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
