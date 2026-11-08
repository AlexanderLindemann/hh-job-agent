import os
import sys
import time
from playwright.sync_api import sync_playwright

HABR_USER_DATA_DIR = os.path.abspath("./habr_browser_data")

def is_habr_logged_in(page):
    try:
        # Признаки авторизованного пользователя на Хабр Карьере
        selectors = [
            'a[href*="/resumes/mine"]',
            'a[href*="/responses"]',
            '.user-info',
            'text="Мой профиль"',
            'text="Мои отклики"'
        ]
        for sel in selectors:
            if page.query_selector(sel):
                return True
        cookies = page.context.cookies()
        cookie_names = [c["name"] for c in cookies]
        if "connect.sid" in cookie_names or "_career_session" in cookie_names or "habr_uuid" in cookie_names:
            if "/auth" not in page.url and "/login" not in page.url:
                # Проверим наличие кнопки "Войти"
                if not page.query_selector('text="Войти через Хабр Аккаунт"'):
                    return True
    except Exception:
        pass
    return False

def run_habr_login():
    print("=" * 70)
    print("🚀 Запуск браузера для авторизации на Хабр Карьере...")
    print(f"📁 Сессия будет сохранена в: {HABR_USER_DATA_DIR}")
    print("=" * 70)
    
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=HABR_USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )
        
        page = context.new_page()
        print("🌐 Открываем страницу входа на Хабр Карьеру...")
        page.goto("https://career.habr.com/users/auth/tmid", wait_until="domcontentloaded")
        
        print("\n" + "!" * 70)
        print("👉 В открывшемся окне авторизуйтесь в вашем Хабр Аккаунте.")
        print("👉 Скрипт сам автоматически заметит, когда вход будет выполнен!")
        print("!" * 70 + "\n")
        
        logged_in = False
        start_time = time.time()
        
        while time.time() - start_time < 300:
            if is_habr_logged_in(page):
                logged_in = True
                break
            time.sleep(2)
            
        if logged_in:
            print("\n🎉 Успешная авторизация на Хабр Карьере обнаружена!")
            page.wait_for_timeout(2000)
            print("💾 Сессия сохранена в папку habr_browser_data.")
        else:
            print("\n⚠️ Время ожидания истекло.")
            
        context.close()

if __name__ == "__main__":
    run_habr_login()
