import os
import sys
import time
from playwright.sync_api import sync_playwright

TG_USER_DATA_DIR = os.path.abspath("./telegram_browser_data")

def main():
    print("=" * 70)
    print("🚀 Открываем Telegram Web в Chrome")
    print(f"📁 Папка профиля: {TG_USER_DATA_DIR}")
    print("=" * 70)
    print("👉 Окно браузера открыто и НЕ БУДЕТ закрываться автоматически!")
    print("👉 Спокойно отсканируйте QR-код в приложении Telegram на телефоне.")
    print("👉 Когда войдете и увидите свои чаты — можете просто закрыть окно браузера")
    print("   или написать мне в чат: 'Я авторизовался в Telegram'.")
    print("=" * 70 + "\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=TG_USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            args=["--disable-blink-features=AutomationControlled", "--start-maximized"]
        )
        page = context.new_page()
        try:
            page.goto("https://web.telegram.org/k/", wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"Загрузка: {e}")

        # Держим браузер открытым до тех пор, пока пользователь сам не закроет окно
        try:
            while not page.is_closed() and len(context.pages) > 0:
                time.sleep(1)
        except (KeyboardInterrupt, Exception):
            pass

        try:
            context.close()
        except Exception:
            pass

        print("\n✅ Сессия надежно сохранена в telegram_browser_data!")

if __name__ == "__main__":
    main()
