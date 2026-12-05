"""
Data migration script: migrates all historical records, logs, chat states,
bot interviews, and employer questions into SQLite (job_agent.db).
Safely backs up original files before doing anything.
"""

import os
import csv
import json
import shutil
from datetime import datetime
from pathlib import Path

import db

PROJECT_DIR = Path(__file__).resolve().parent

def run_migration():
    print("=" * 70)
    print("🚀 НАЧАЛО МИГРАЦИИ ВСЕХ ДАННЫХ В SQLITE (job_agent.db)")
    print("=" * 70)

    # 1. Создаем надежный бэкап
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = PROJECT_DIR / "data_backups" / f"backup_pre_sqlite_{timestamp_str}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    
    files_to_backup = [
        "applied_history.json",
        "applications_log.csv",
        "applications_log.md",
        "hh_chat_states.json",
        "questions_from_employers.json",
        "bot_interviews.json"
    ]
    
    print(f"\n📦 1. Создание резервной копии файлов в {backup_dir.name}...")
    backed_up_count = 0
    for fname in files_to_backup:
        p = PROJECT_DIR / fname
        if p.exists():
            shutil.copy2(p, backup_dir / fname)
            backed_up_count += 1
            print(f"   ✓ {fname} ({p.stat().st_size / 1024:.1f} KB)")
            
    print(f"   Резервная копия создана ({backed_up_count} файлов).")

    # 2. Инициализируем схему БД
    print("\n🗄️ 2. Инициализация таблиц и индексов в job_agent.db...")
    db.init_db()

    # 3. Миграция applied_history.json
    hist_path = PROJECT_DIR / "applied_history.json"
    vacancies_migrated = 0
    if hist_path.exists():
        print(f"\n📑 3. Миграция истории вакансий ({hist_path.name})...")
        try:
            with open(hist_path, "r", encoding="utf-8") as f:
                hist_data = json.load(f)
            if isinstance(hist_data, list):
                print(f"   Найдено {len(hist_data)} записей в JSON. Перенос в SQLite...")
                for item in hist_data:
                    if isinstance(item, dict) and item.get("url"):
                        db.upsert_vacancy(item)
                        vacancies_migrated += 1
                print(f"   ✓ Успешно перенесено вакансий: {vacancies_migrated}")
        except Exception as e:
            print(f"   ⚠️ Ошибка чтения {hist_path.name}: {e}")

    # 4. Проверка и обогащение из applications_log.csv (если там есть уникальные вакансии)
    csv_path = PROJECT_DIR / "applications_log.csv"
    csv_extra = 0
    if csv_path.exists():
        print(f"\n📊 4. Проверка журнала ({csv_path.name})...")
        try:
            with open(csv_path, "r", encoding="utf-8") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                for row in reader:
                    if not row or len(row) < 5:
                        continue
                    # ["Дата и время", "Площадка", "Компания", "Вакансия", "Ссылка", "Оценка", "Язык", "Статус", "Причина"]
                    dt_str = row[0].strip() if len(row) > 0 else ""
                    plat = row[1].strip() if len(row) > 1 else ""
                    comp = row[2].strip() if len(row) > 2 else ""
                    title = row[3].strip() if len(row) > 3 else ""
                    url = row[4].strip() if len(row) > 4 else ""
                    score_raw = row[5].strip() if len(row) > 5 else "0"
                    lang = row[6].strip() if len(row) > 6 else "ru"
                    stat = row[7].strip() if len(row) > 7 else ""
                    reason = row[8].strip() if len(row) > 8 else ""

                    if not url:
                        continue

                    # Проверяем наличие
                    existing = db.get_vacancy_by_url(url)
                    if not existing:
                        score_val = 0
                        try:
                            score_val = int(score_raw.split("/")[0])
                        except Exception:
                            pass
                        db.upsert_vacancy({
                            "url": url,
                            "platform": plat,
                            "company": comp,
                            "title": title,
                            "score": score_val,
                            "lang": lang,
                            "status": stat,
                            "reason": reason,
                            "applied_at": dt_str or datetime.now().isoformat()
                        })
                        csv_extra += 1
            print(f"   ✓ Найдено и добавлено уникальных вакансий из CSV: {csv_extra}")
        except Exception as e:
            print(f"   ⚠️ Ошибка чтения {csv_path.name}: {e}")

    # 5. Миграция hh_chat_states.json
    chat_path = PROJECT_DIR / "hh_chat_states.json"
    chats_migrated = 0
    if chat_path.exists():
        print(f"\n💬 5. Миграция состояний чатов ({chat_path.name})...")
        try:
            with open(chat_path, "r", encoding="utf-8") as f:
                chat_data = json.load(f)
            if isinstance(chat_data, dict):
                print(f"   Найдено {len(chat_data)} чатов. Перенос в SQLite...")
                for url, state_dict in chat_data.items():
                    if isinstance(state_dict, dict):
                        db.save_chat_state(url, state_dict)
                        chats_migrated += 1
                print(f"   ✓ Успешно перенесено состояний чатов: {chats_migrated}")
        except Exception as e:
            print(f"   ⚠️ Ошибка чтения {chat_path.name}: {e}")

    # 6. Миграция questions_from_employers.json
    q_path = PROJECT_DIR / "questions_from_employers.json"
    questions_migrated = 0
    if q_path.exists():
        print(f"\n❓ 6. Миграция вопросов работодателей ({q_path.name})...")
        try:
            with open(q_path, "r", encoding="utf-8") as f:
                q_data = json.load(f)
            if isinstance(q_data, list):
                print(f"   Найдено {len(q_data)} вопросов. Перенос в SQLite...")
                with db.get_connection() as conn:
                    for item in q_data:
                        if isinstance(item, dict) and item.get("question"):
                            conn.execute("""
                                INSERT INTO employer_questions (source, question, answer, timestamp)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(question, answer) DO UPDATE SET
                                    source = excluded.source,
                                    timestamp = excluded.timestamp
                            """, (
                                item.get("source", "questionnaire"),
                                item.get("question", "").strip(),
                                item.get("answer", "").strip(),
                                item.get("timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            ))
                            questions_migrated += 1
                print(f"   ✓ Успешно перенесено вопросов: {questions_migrated}")
        except Exception as e:
            print(f"   ⚠️ Ошибка чтения {q_path.name}: {e}")

    # 7. Миграция bot_interviews.json
    interviews_path = PROJECT_DIR / "bot_interviews.json"
    interviews_migrated = 0
    if interviews_path.exists():
        print(f"\n🤝 7. Миграция приглашений на интервью ({interviews_path.name})...")
        try:
            with open(interviews_path, "r", encoding="utf-8") as f:
                inv_data = json.load(f)
            if isinstance(inv_data, list):
                print(f"   Найдено {len(inv_data)} записей. Перенос в SQLite...")
                for item in inv_data:
                    if isinstance(item, dict):
                        db.add_bot_interview(item)
                        interviews_migrated += 1
                print(f"   ✓ Успешно перенесено интервью: {interviews_migrated}")
        except Exception as e:
            print(f"   ⚠️ Ошибка чтения {interviews_path.name}: {e}")

    # 8. Итоговая валидация базы данных
    print("\n" + "=" * 70)
    print("✅ ИТОГОВАЯ ВАЛИДАЦИЯ ДАННЫХ В SQLITE:")
    print("=" * 70)
    total_vacancies = db.get_vacancies_count()
    settled, failed = db.get_settled_and_failed_urls()
    total_chats = len(db.get_chat_states())
    total_questions = db.get_employer_questions_count()
    total_interviews = len(db.get_bot_interviews())

    print(f"• Всего вакансий в SQLite (таблица vacancies):         {total_vacancies}")
    print(f"  - Завершенные (settled URLs):                         {len(settled)}")
    print(f"  - Требующие повторной проверки (failed URLs):        {len(failed)}")
    print(f"• Состояний чатов в SQLite (таблица chat_states):      {total_chats}")
    print(f"• Вопросов работодателей (таблица employer_questions): {total_questions}")
    print(f"• Приглашений на интервью (таблица bot_interviews):    {total_interviews}")
    print(f"• Размер файла job_agent.db:                           {db.DB_PATH.stat().st_size / (1024 * 1024):.2f} MB")
    print("=" * 70)
    print("🎉 МИГРАЦИЯ УСПЕШНО ЗАВЕРШЕНА!")

if __name__ == "__main__":
    run_migration()
