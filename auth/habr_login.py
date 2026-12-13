

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import sys
import time
from playwright.sync_api import sync_playwright

from auth.auth_verifier import (
    launch_auth_browser,
    smart_auth_login_watcher,
    cleanup_stale_singleton_lock
)

HABR_USER_DATA_DIR = os.path.abspath("./habr_browser_data")

def run_habr_login():
    print("=" * 70)
    print("Запуск браузера для авторизации на Хабр Карьере...")
    print(f"Сессия будет сохранена в: {HABR_USER_DATA_DIR}")
    print("=" * 70)

    cleanup_stale_singleton_lock(HABR_USER_DATA_DIR)
    is_headless = False
    if "--headless" in sys.argv:
        is_headless = True
    elif "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False

    with sync_playwright() as p:
        context = launch_auth_browser(
            p,
            user_data_dir=HABR_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920}
        )
        try:
            from agents.habr_agent import install_habr_ad_blocker
            install_habr_ad_blocker(context)
        except Exception:
            pass

        page = context.pages[0] if context.pages else context.new_page()
        print("Открываем страницу входа на Хабр Карьеру...")
        try:
            page.goto("https://career.habr.com/users/auth/tmid", wait_until="commit", timeout=4000)
        except Exception as e:
            if "Timeout" in str(e):
                print("Страница входа загружается в окне Chrome...")
            else:
                print(f"Загрузка: {e}")

        success = smart_auth_login_watcher(
            page=page,
            context=context,
            platform="habr",
            user_data_dir=HABR_USER_DATA_DIR,
            on_consent_auto_click=True,
            timeout=300
        )

        try:
            context.close()
        except Exception:
            pass

        return success

if __name__ == "__main__":
    sys.exit(0 if run_habr_login() else 1)
