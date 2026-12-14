#!/Users/aleksandrlindemann/Projects/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import time
import argparse
import subprocess
from pathlib import Path
from core import db

def _run_stage_script(*script_args: str) -> int:
    return subprocess.run([sys.executable, "-u", *script_args], cwd=PROJECT_DIR, check=False).returncode

def load_json(path, default=None):
    if default is None:
        default = []
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def cleanup_browser_processes():
    """Безопасно очищает устаревшие блокировки профилей браузеров от завершившихся процессов."""
    for p in Path(PROJECT_DIR).glob("*browser_data"):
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

def main():
    parser = argparse.ArgumentParser(description="Автопилот поиска работы")
    parser.add_argument("--only", type=str, default=None, help="Площадки через запятую: hh,habr,getmatch,hirify,telegram,gmail,linkedin (по умолчанию все)")
    args = parser.parse_args()

    selected_stages = None
    if args.only:
        selected_stages = set(s.strip().lower() for s in args.only.split(","))

    print("\n" + "" * 25)
    print("ПОЛНЫЙ АВТОНОМНЫЙ АВТОПИЛОТ ПОИСКА РАБОТЫ (HH + ХАБР + GETMATCH + HIRIFY + TELEGRAM + GMAIL + LINKEDIN)")
    if selected_stages:
        print(f"Выбранные платформы: {', '.join(selected_stages)}")
    print("" * 25 + "\n")

    cleanup_browser_processes()
    time.sleep(1)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Автопилот")
    os.environ["LLM_PREFLIGHT_VERIFIED"] = "1"

    history_before = db.get_vacancies_count()

    print("\n" + "=" * 70)
    print("ЭТАП 0: Анализ прошедшей работы за 24 часа и повторная отправка неуспешных откликов...")
    print("=" * 70)
    _run_stage_script("agents/retry_failed_agent.py")

    cleanup_browser_processes()
    time.sleep(2)

    if not selected_stages or "hh" in selected_stages or "headhunter" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 1: Обработка чатов и авто-отклики на HeadHunter (hh.ru)...")
        print("=" * 70)
        _run_stage_script("agents/search_and_apply.py", "--no-retry")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "habr" in selected_stages or "хабр" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 2: Поиск и авто-отклики на Хабр Карьере (career.habr.com)...")
        print("=" * 70)
        _run_stage_script("agents/habr_agent.py")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "getmatch" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 3: Поиск и авто-отклики на GetMatch (getmatch.ru)...")
        print("=" * 70)
        _run_stage_script("agents/getmatch_agent.py")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "hirify" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 4: Поиск и сбор контактов в очередь на Hirify.me...")
        print("=" * 70)
        _run_stage_script("agents/hirify_agent.py")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "telegram" in selected_stages or "tg" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 5: Поиск и сбор вакансий в каналах Telegram (Java)...")
        print("=" * 70)
        _run_stage_script("agents/telegram_job_agent.py")

        cleanup_browser_processes()
        time.sleep(3)

    stages_cfg = load_json("stages_settings.json", {})
    deferred_enabled = isinstance(stages_cfg, dict) and stages_cfg.get("deferred", {}).get("enabled", False)
    if (selected_stages and "ats" in selected_stages) or (not selected_stages and deferred_enabled):
        print("\n" + "=" * 70)
        print("Пакетный отклик на сторонних сайтах (ATS) из очереди...")
        print("=" * 70)
        _run_stage_script("ats/ats_handler.py")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "gmail" in selected_stages or "email" in selected_stages or "почта" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 6: Проверка входящих писем Gmail (отказы, ответы с резюме, внимание)...")
        print("=" * 70)
        _run_stage_script("agents/gmail_inbox_agent.py")

        cleanup_browser_processes()
        time.sleep(3)

    if not selected_stages or "linkedin" in selected_stages:
        print("\n" + "=" * 70)
        print("ЭТАП 7: Поиск и авто-отклики на LinkedIn (Easy Apply + ATS Handler)...")
        print("=" * 70)
        _run_stage_script("agents/linkedin_agent.py")

        cleanup_browser_processes()
        time.sleep(2)

    history_after_count = db.get_vacancies_count()
    new_applications = history_after_count - history_before
    bot_interviews = db.get_bot_interviews()

    print("\n" + "" * 25)
    print("ПОЛНЫЙ ЦИКЛ АВТОПИЛОТА ЗАВЕРШЕН!")
    print(f"Всего отправлено откликов за этот запуск: {max(0, new_applications)}")
    print(f"Общая история откликов: {history_after_count} записей в SQLite (job_agent.db)")

    if bot_interviews:
        print("\n" + "" * 20)
        print("НАПОМИНАНИЕ: НАЙДЕНЫ ПРИГЛАШЕНИЯ НА ИНТЕРВЬЮ В БОТЕ:")
        for idx, b in enumerate(bot_interviews, 1):
            print(f"  {idx}. {b.get('company')} — {b.get('vacancy')}")
            if b.get('url'):
                print(f"     Ссылка: {b.get('url')}")
            if b.get('message'):
                print(f"     Сообщение: {b.get('message')[:100]}...")
        print("" * 20)

    print("База данных вакансий и откликов: job_agent.db")
    print("" * 25 + "\n")

if __name__ == "__main__":
    main()
