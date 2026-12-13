import os
import sys
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import time
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from ats.ats_handler import apply_to_external_site

def run_test():
    target_url = "https://jobs.ashbyhq.com/egym/31e7f2b4-d7a0-41f8-8781-f8f3573849c6?utm_source=LinkedInJobWrapping"
    vacancy_title = "Senior backend Engineer"
    company = "EGYM"

    print("=" * 70)
    print("ТЕСТИРОВАНИЕ ОТКЛИКА НА НЕИЗВЕСТНОМ САЙТЕ (ATS / КАРЬЕРНЫЙ ПОРТАЛ)")
    print(f"Целевой URL: {target_url}")
    print(f"Компания: {company}")
    print(f"Вакансия: {vacancy_title}")
    print("=" * 70)

    with open("config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    with open("qa_answers.json", "r", encoding="utf-8") as f:
        qa_cfg = json.load(f)

    candidate_cfg = cfg.get("candidate", {})
    chosen_letter = cfg.get("cover_letters", {}).get("ru", "")
    pdf_path = cfg.get("cv_files", {}).get("ru", "")

    test_user_data_dir = os.path.abspath("./scratch/test_browser_data")

    with sync_playwright() as p:
        print(f"\n Запуск браузера с тестовым профилем: {test_user_data_dir}...")
        context = p.chromium.launch_persistent_context(
            user_data_dir=test_user_data_dir,
            channel="chrome",
            headless=True,
            chromium_sandbox=True,
            viewport={"width": 1080, "height": 1920},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            ignore_default_args=["--enable-automation"],
            args=["--test-type", "--disable-blink-features=AutomationControlled"]
        )

        page = context.pages[0] if context.pages else context.new_page()
        Stealth().apply_stealth_sync(page)

        print(f"Переход на страницу вакансии: {target_url}")
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
        except Exception as e_nav:
            print(f"Ошибка при переходе: {e_nav}")

        print(f"Заголовок страницы: {page.title()}")
        print(f"Текущий URL: {page.url}")

        print("\n Запуск универсального обработчика ATS (apply_to_external_site)...")
        start_time = time.time()
        ok, ats_reason = apply_to_external_site(
            page=page,
            candidate_cfg=candidate_cfg,
            cover_letter=chosen_letter,
            pdf_path=pdf_path,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            playwright_instance=p
        )
        duration = round(time.time() - start_time, 2)

        print("\n" + "=" * 70)
        print("РЕЗУЛЬТАТ ТЕСТИРОВАНИЯ:")
        print(f"  • Успех (ok): {ok}")
        print(f"  • Причина / Статус: {ats_reason}")
        print(f"  • Время выполнения: {duration} сек")
        print("=" * 70)

        context.close()

if __name__ == "__main__":
    run_test()
