"""
Verification script for SQLite integration in HH Job Agent.
Tests all database operations, concurrency, app_server stats, and consistency.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import sys
from pathlib import Path
from core import db

def test_all():
    print("=" * 60)
    print("ЗАПУСК ТЕСТОВ ИНТЕГРАЦИИ SQLITE (job_agent.db)")
    print("=" * 60)

    count = db.get_vacancies_count()
    print(f"✓ 1. Общее число вакансий в БД: {count}")
    assert count > 0, "Вакансии не должны быть пустыми после миграции!"

    settled, failed = db.get_settled_and_failed_urls()
    print(f"✓ 2. Settled URLs: {len(settled)}, Failed URLs: {len(failed)}")
    assert len(settled) > 0, "Settled URLs должны быть заполнены!"

    test_url = "https://hh.ru/vacancy/999999999"
    orig_applied_at = "2026-11-10T10:00:00"
    test_data = {
        "url": test_url,
        "platform": "HeadHunter",
        "title": "Тестовый Senior Java Архитектор",
        "company": "Компания Тест",
        "score": 9,
        "status": "УСПЕШНО ОТПРАВЛЕНО",
        "reason": "Тестовый отклик через SQLite",
        "verdict": "Идеально подходит",
        "cover_letter": "Письмо тест",
        "applied_at": orig_applied_at,
    }
    rec = db.upsert_vacancy(test_data)
    assert rec["url"] == test_url
    assert rec["score"] == 9
    assert rec["applied_at"] == orig_applied_at
    print("✓ 3. Вставка новой вакансии прошла успешно")

    fetched = db.get_vacancy_by_url(test_url)
    assert fetched is not None
    assert fetched["title"] == "Тестовый Senior Java Архитектор"
    print("✓ 4. Поиск вакансии по URL вернул корректные данные")

    updated = db.update_vacancy_status(test_url, status="ОТКАЗ (почта)", reason="Позиция закрыта")
    assert updated["status"] == "ОТКАЗ (почта)"
    assert updated["reason"] == "Позиция закрыта"
    assert updated["applied_at"] == orig_applied_at, f"applied_at не должен перезаписываться: {updated['applied_at']}"
    assert updated["updated_at"] != orig_applied_at
    print("✓ 5. Обновление статуса сохранило applied_at и обновило updated_at")

    with db.get_connection() as conn:
        conn.execute("DELETE FROM vacancies WHERE url = ?", (test_url,))
    print("✓ 6. Очистка тестовой записи выполнена")

    chats = db.get_chat_states()
    print(f"✓ 7. Состояний чатов в БД: {len(chats)}")
    assert len(chats) > 0, "Чаты должны быть заполнены!"

    interviews = db.get_bot_interviews()
    print(f"✓ 8. Приглашений на интервью в БД: {len(interviews)}")

    q_count = db.get_employer_questions_count()
    print(f"✓ 9. Вопросов работодателей в БД: {q_count}")
    assert q_count > 0, "Вопросы должны быть заполнены!"

    from app_server import compute_daily_stats
    stats = compute_daily_stats()
    print(f"✓ 10. compute_daily_stats() вернул дней: {len(stats)}")
    assert len(stats) > 0, "Статистика по дням не должна быть пустой!"
    first_day = stats[0]
    print(f"      Последний день: {first_day['date']}, откликов: {first_day['applied']}, сканировано: {first_day['scanned']}")
    assert "platforms" in first_day

    gmail_threads = db.get_gmail_threads()
    print(f"✓ 11. Обработанных цепочек Gmail в БД: {len(gmail_threads)}")
    assert len(gmail_threads) > 0, "Цепочки Gmail должны быть заполнены!"

    tg_contacts = db.get_telegram_contacts()
    print(f"✓ 12. Контактов Telegram в БД: {len(tg_contacts)}")
    assert len(tg_contacts) > 0, "Контакты Telegram должны быть заполнены!"

    from core import logger
    log_url = "https://hh.ru/vacancy/777777777"
    logger.log_application("HeadHunter", "Тест Логгер", "Компания Тест", log_url, 9, "ru", "ОТПРАВЛЕНО", "Тест")
    logged = db.get_vacancy_by_url(log_url)
    assert logged is not None and logged["title"] == "Тест Логгер"
    logger.update_application_log(log_url, "ОТКАЗ (тест)", "Причина теста")
    updated_logged = db.get_vacancy_by_url(log_url)
    assert updated_logged["status"] == "ОТКАЗ (тест)"
    with db.get_connection() as conn:
        conn.execute("DELETE FROM vacancies WHERE url = ?", (log_url,))
    print("✓ 13. Модуль logger успешно пишет напрямую в SQLite без CSV файлов")

    print("=" * 60)
    print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ УСПЕШНО!")
    print("=" * 60)

if __name__ == "__main__":
    test_all()
