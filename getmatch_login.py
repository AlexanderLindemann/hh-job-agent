import os
import sys
import time
from playwright.sync_api import sync_playwright

GETMATCH_USER_DATA_DIR = os.path.abspath("./getmatch_browser_data")

def is_logged_in(page):
    try:
        # Проверяем элементы профиля или иконку пользователя
        selectors = [
            'a[href*="/profile"]',
            'a[href*="/settings"]',
            'a[href*="/offers"]',
            '.b-header-profile',
            '.user-avatar',
            'button:has-text("Выйти")',
            'a:has-text("Мой профиль")',
            'a:has-text("Профиль")'
        ]
        for sel in selectors:
            if page.query_selector(sel):
                return True
                
        # Проверяем наличие авторизационных cookies
        cookies = page.context.cookies()
        cookie_names = [c["name"].lower() for c in cookies]
        for cn in cookie_names:
            if any(term in cn for term in ["token", "session", "auth", "jwt", "user"]):
                if "/login" not in page.url and "/auth" not in page.url:
                    return True
    except Exception:
        pass
    return False

def run_login():
    print("=" * 70)
    print("🚀 Запуск браузера для авторизации на getmatch.ru...")
    print(f"📁 Сессия будет сохранена в: {GETMATCH_USER_DATA_DIR}")
    print("👉 Пожалуйста, войдите в свой аккаунт на getmatch.ru")
    print("=" * 70)

    # Очищаем старые процессы Chrome
    os.system("pkill -f 'Google Chrome for Testing' 2>/dev/null || true")
    time.sleep(1)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=GETMATCH_USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )

        page = context.new_page()
        page.goto("https://getmatch.ru", wait_until="domcontentloaded")

        print("\n⏳ Ожидание авторизации...")
        print("💡 После входа в аккаунт нажмите Enter здесь или подождите автоопределения...")

        # Ожидаем авторизации до 5 минут
        start_time = time.time()
        while time.time() - start_time < 300:
            if is_logged_in(page):
                print("\n" + "🎉 " * 20)
                print("✅ АВТОРИЗАЦИЯ НА GETMATCH УСПЕШНО ОБНАРУЖЕНА!")
                print(f"Текущий URL: {page.url}")
                print("🎉 " * 20)
                page.wait_for_timeout(3000)
                break
            time.sleep(2)

        context.close()
        print("\n✅ Сессия сохранена в getmatch_browser_data. Теперь можно запускать автопилот!")

if __name__ == "__main__":
    run_login()
