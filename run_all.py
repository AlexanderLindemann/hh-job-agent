#!/Users/aleksandrlindemann/Desktop/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import time
import argparse
import db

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
    for p in PROJECT_DIR.glob("*browser_data"):
        lock_f = p / "SingletonLock"
        if lock_f.is_symlink():
            try:
                target = os.readlink(str(lock_f))
                parts = target.split("-")
                if len(parts) >= 2 and parts[-1].isdigit():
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

    print("\n" + "🚀 " * 25)
    print("🤖 ПОЛНЫЙ АВТОНОМНЫЙ АВТОПИЛОТ ПОИСКА РАБОТЫ (HH + ХАБР + GETMATCH + HIRIFY + TELEGRAM + GMAIL + LINKEDIN)")
    if selected_stages:
        print(f"🎯 Выбранные платформы: {', '.join(selected_stages)}")
    print("🚀 " * 25 + "\n")

    # Гарантируем, что старые процессы браузера не блокируют профили
    cleanup_browser_processes()
    time.sleep(1)

    # Предварительная проверка готовности локальной нейросети
    try:
        from check_llm_status import check_llm_health
        llm_ready = check_llm_health(auto_fix=True)
        if not llm_ready:
            print("⚠️ ВНИМАНИЕ: Локальная нейросеть недоступна. Автопилот продолжит работу в базовом режиме эвристик.")
            time.sleep(2)
    except Exception as e:
        print(f"⚠️ Ошибка проверки LLM: {e}")

    history_before = db.get_vacancies_count()

    # 0. Повторная обработка и анализ неуспешных откликов за последние 24 часа через LLM
    print("\n" + "=" * 70)
    print("🔹 ЭТАП 0: Анализ прошедшей работы за 24 часа и повторная отправка неуспешных откликов...")
    print("=" * 70)
    os.system("./.venv/bin/python -u retry_failed_agent.py")

    # Пауза и очистка перед следующим этапом
    cleanup_browser_processes()
    time.sleep(2)

    # 1. Запуск агента HeadHunter
    if not selected_stages or "hh" in selected_stages or "headhunter" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 1: Обработка чатов и авто-отклики на HeadHunter (hh.ru)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u search_and_apply.py --no-retry")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 2. Запуск агента Хабр Карьеры
    if not selected_stages or "habr" in selected_stages or "хабр" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 2: Поиск и авто-отклики на Хабр Карьере (career.habr.com)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u habr_agent.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 3. Запуск агента GetMatch
    if not selected_stages or "getmatch" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 3: Поиск и авто-отклики на GetMatch (getmatch.ru)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u getmatch_agent.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 4. Запуск агента Hirify.me
    if not selected_stages or "hirify" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 4: Поиск и сбор контактов в очередь на Hirify.me...")
        print("=" * 70)
        os.system("./.venv/bin/python -u hirify_agent.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 5. Запуск агента Telegram каналов
    if not selected_stages or "telegram" in selected_stages or "tg" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 5: Поиск и сбор вакансий в каналах Telegram (Java)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u telegram_job_agent.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 5.1. Отправка откликов на сторонних сайтах (ATS) запускается только при явном выборе (--only ats)
    # или если этап 'deferred' включен в stages_settings.json (без автозапуска после Telegram-каналов).
    stages_cfg = load_json("stages_settings.json", {})
    deferred_enabled = isinstance(stages_cfg, dict) and stages_cfg.get("deferred", {}).get("enabled", False)
    if (selected_stages and "ats" in selected_stages) or (not selected_stages and deferred_enabled):
        print("\n" + "=" * 70)
        print("🔹 Пакетный отклик на сторонних сайтах (ATS) из очереди...")
        print("=" * 70)
        os.system("./.venv/bin/python -u ats_handler.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 6. Запуск агента проверки входящей почты Gmail (отказы, ответы с резюме, внимание)
    if not selected_stages or "gmail" in selected_stages or "email" in selected_stages or "почта" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 6: Проверка входящих писем Gmail (отказы, ответы с резюме, внимание)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u gmail_inbox_agent.py")

        # Пауза и очистка перед следующим этапом
        cleanup_browser_processes()
        time.sleep(3)

    # 7. Запуск агента LinkedIn
    if not selected_stages or "linkedin" in selected_stages:
        print("\n" + "=" * 70)
        print("🔹 ЭТАП 7: Поиск и авто-отклики на LinkedIn (Easy Apply + ATS Handler)...")
        print("=" * 70)
        os.system("./.venv/bin/python -u linkedin_agent.py")

        # Пауза и очистка
        cleanup_browser_processes()
        time.sleep(2)

    # Итоги
    history_after_count = db.get_vacancies_count()
    new_applications = history_after_count - history_before
    bot_interviews = db.get_bot_interviews()

    print("\n" + "🎉 " * 25)
    print("🏁 ПОЛНЫЙ ЦИКЛ АВТОПИЛОТА ЗАВЕРШЕН!")
    print(f"📊 Всего отправлено откликов за этот запуск: {max(0, new_applications)}")
    print(f"📁 Общая история откликов: {history_after_count} записей в SQLite (job_agent.db)")

    if bot_interviews:
        print("\n" + "🤖 " * 20)
        print("🔔 НАПОМИНАНИЕ: НАЙДЕНЫ ПРИГЛАШЕНИЯ НА ИНТЕРВЬЮ В БОТЕ:")
        for idx, b in enumerate(bot_interviews, 1):
            print(f"  {idx}. {b.get('company')} — {b.get('vacancy')}")
            if b.get('url'):
                print(f"     Ссылка: {b.get('url')}")
            if b.get('message'):
                print(f"     Сообщение: {b.get('message')[:100]}...")
        print("🤖 " * 20)

    print("🗄️ База данных вакансий и откликов: job_agent.db")
    print("🎉 " * 25 + "\n")

if __name__ == "__main__":
    main()
