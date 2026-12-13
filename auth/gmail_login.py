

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

GMAIL_USER_DATA_DIR = os.path.abspath("./gmail_browser_data")

def main():
    print("=" * 70)
    print("Открываем Google Почту (Gmail) в Chrome для проверки/авторизации")
    print(f"Папка профиля: {GMAIL_USER_DATA_DIR}")
    print("=" * 70)

    cleanup_stale_singleton_lock(GMAIL_USER_DATA_DIR)
    is_headless = False
    if "--headless" in sys.argv:
        is_headless = True
    elif "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False

    with sync_playwright() as p:
        context = launch_auth_browser(
            p,
            user_data_dir=GMAIL_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            prefer_system_chrome=True,
        )

        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="commit", timeout=4000)
        except Exception as e:
            if "Timeout" in str(e):
                print("Страница входа загружается в окне Chrome...")
            else:
                print(f"Загрузка: {e}")

        success = smart_auth_login_watcher(
            page=page,
            context=context,
            platform="gmail",
            user_data_dir=GMAIL_USER_DATA_DIR,
            on_consent_auto_click=True,
            timeout=300
        )

        try:
            context.close()
        except Exception:
            pass

        return success

if __name__ == "__main__":
    sys.exit(0 if main() else 1)
