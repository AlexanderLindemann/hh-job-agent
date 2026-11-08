import os
import sys
import time
from playwright.sync_api import sync_playwright

USER_DATA_DIR = os.path.abspath("./browser_data")

def is_logged_in(page):
    try:
        # Проверяем элементы профиля соискателя на hh.ru
        selectors = [
            '[data-qa="mainmenu_applicantProfile"]',
            '[data-qa="mainmenu_myResumes"]',
            'a[href*="/applicant/resumes"]',
            'a[href*="/applicant/negotiations"]',
            'text="Мои резюме"',
            'text="Отклики"'
        ]
        for sel in selectors:
            if page.query_selector(sel):
                return True
        # Проверяем куки
        cookies = page.context.cookies()
        cookie_names = [c["name"] for c in cookies]
        if "hhtoken" in cookie_names or "hhuid" in cookie_names:
            # Если не на странице логина
            if "/login" not in page.url:
                return True
    except Exception:
        pass
    return False

def run_login():
    print("=" * 70)
    print("🚀 Запуск браузера для авторизации на hh.ru...")
    print(f"📁 Сессия будет сохранена в: {USER_DATA_DIR}")
    print("=" * 70)
    
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )
        
        page = context.new_page()
        print("🌐 Открываем hh.ru/login...")
        page.goto("https://hh.ru/login", wait_until="domcontentloaded")
        
        print("\n" + "!" * 70)
        print("👉 В открывшемся окне браузера авторизуйтесь в своем аккаунте.")
        print("👉 Введите телефон/почту, код из СМС, решите капчу (если появится).")
        print("👉 Скрипт сам автоматически заметит, когда вы войдете в профиль!")
        print("!" * 70 + "\n")
        
        # Ждем успешного входа (до 5 минут)
        logged_in = False
        start_time = time.time()
        
        while time.time() - start_time < 300:
            if is_logged_in(page):
                logged_in = True
                break
            time.sleep(2)
            
        if logged_in:
            print("\n🎉 Успешная авторизация обнаружена!")
            page.wait_for_timeout(2000)
            print("💾 Сессия сохранена в папку browser_data. Браузер закрывается.")
        else:
            print("\n⚠️ Время ожидания (5 мин) истекло или вход не был завершен.")
            
        context.close()

if __name__ == "__main__":
    run_login()
