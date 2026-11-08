import os
import sys
import json
import time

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

def main():
    print("\n" + "🚀 " * 25)
    print("🤖 ПОЛНЫЙ АВТОНОМНЫЙ АВТОПИЛОТ ПОИСКА РАБОТЫ (HH.RU + ХАБР + GETMATCH + HIRIFY)")
    print("🚀 " * 25 + "\n")

    # Гарантируем, что старые процессы браузера не блокируют профили
    os.system("pkill -f 'Google Chrome for Testing' 2>/dev/null || true")
    time.sleep(1)

    history_before = len(load_json("./applied_history.json", []))

    # 1. Запуск агента HeadHunter
    print("\n" + "=" * 70)
    print("🔹 ЭТАП 1: Обработка чатов и авто-отклики на HeadHunter (hh.ru)...")
    print("=" * 70)
    os.system("./.venv/bin/python -u search_and_apply.py")

    # Пауза и очистка перед следующим этапом
    os.system("pkill -f 'Google Chrome for Testing' 2>/dev/null || true")
    time.sleep(3)

    # 2. Запуск агента Хабр Карьеры
    print("\n" + "=" * 70)
    print("🔹 ЭТАП 2: Поиск и авто-отклики на Хабр Карьере (career.habr.com)...")
    print("=" * 70)
    os.system("./.venv/bin/python -u habr_agent.py")

    # Пауза и очистка перед следующим этапом
    os.system("pkill -f 'Google Chrome for Testing' 2>/dev/null || true")
    time.sleep(3)

    # 3. Запуск агента GetMatch
    print("\n" + "=" * 70)
    print("🔹 ЭТАП 3: Поиск и авто-отклики на GetMatch (getmatch.ru)...")
    print("=" * 70)
    os.system("./.venv/bin/python -u getmatch_agent.py")

    # Пауза и очистка перед следующим этапом
    os.system("pkill -f 'Google Chrome for Testing' 2>/dev/null || true")
    time.sleep(3)

    # 4. Запуск агента Hirify.me
    print("\n" + "=" * 70)
    print("🔹 ЭТАП 4: Поиск и авто-отклики на Hirify.me (Java, <= 24ч, бесплатные)...")
    print("=" * 70)
    os.system("./.venv/bin/python -u hirify_agent.py")

    # Итоги
    history_after = load_json("./applied_history.json", [])
    new_applications = len(history_after) - history_before

    print("\n" + "🎉 " * 25)
    print("🏁 ПОЛНЫЙ ЦИКЛ АВТОПИЛОТА ЗАВЕРШЕН ПО ВСЕМ 4 ПЛОЩАДКАМ!")
    print(f"📊 Всего отправлено откликов за этот запуск: {max(0, new_applications)}")
    print(f"📁 Общая история откликов: {len(history_after)} записей в applied_history.json")
    print("📝 Человекочитаемый лог: applications_log.md")
    print("📊 Табличный лог (Excel/Sheets): applications_log.csv")
    print("🎉 " * 25 + "\n")

if __name__ == "__main__":
    main()
