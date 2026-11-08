import os
import csv
from datetime import datetime

LOG_CSV_PATH = os.path.abspath("./applications_log.csv")
LOG_MD_PATH = os.path.abspath("./applications_log.md")

def init_logs():
    if not os.path.exists(LOG_CSV_PATH):
        with open(LOG_CSV_PATH, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Дата и время", "Площадка", "Компания", "Вакансия", "Ссылка", "Оценка", "Язык", "Статус", "Причина / Детали"])
            
    if not os.path.exists(LOG_MD_PATH):
        with open(LOG_MD_PATH, "w", encoding="utf-8") as f:
            f.write("# 📋 Журнал откликов на вакансии (HH.ru + Хабр Карьера + GetMatch)\n\n")
            f.write("| Дата и время | Площадка | Компания | Вакансия | Оценка | Ссылка | Статус | Причина / Детали |\n")
            f.write("| :--- | :--- | :--- | :--- | :---: | :--- | :--- | :--- |\n")

def log_application(platform, title, company, url, score, lang, status="ОТПРАВЛЕНО", reason=""):
    init_logs()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_title = (title or "").replace("|", "-").strip()
    clean_company = (company or "").replace("|", "-").strip()
    clean_reason = (reason or "").replace("|", "-").strip()
    
    # 1. Запись в CSV
    with open(LOG_CSV_PATH, "a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([now_str, platform, clean_company, clean_title, url, f"{score}/10", (lang or "ru").upper(), status, clean_reason])
        
    # 2. Запись в Markdown
    with open(LOG_MD_PATH, "a", encoding="utf-8") as f:
        f.write(f"| {now_str} | **{platform}** | {clean_company} | {clean_title} | {score}/10 | [Ссылка]({url}) | `{status}` | {clean_reason or '-'} |\n")

    detail_str = f" ({clean_reason})" if clean_reason else ""
    print(f"\n📑 [ЛОГ] {now_str} | {platform} | {clean_company} - {clean_title} | {score}/10 -> {status}{detail_str}")
