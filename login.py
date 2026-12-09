import os
import sys
import time
from playwright.sync_api import sync_playwright

from auth_verifier import (
    launch_auth_browser,
    smart_auth_login_watcher,
    cleanup_stale_singleton_lock
)

USER_DATA_DIR = os.path.abspath("./browser_data")

def run_login():
    print("=" * 70)
    print("🚀 Запуск браузера для авторизации на hh.ru...")
    print(f"📁 Сессия будет сохранена в: {USER_DATA_DIR}")
    print("=" * 70)

    cleanup_stale_singleton_lock(USER_DATA_DIR)
    # Окно авторизации hh.ru по умолчанию ВСЕГДА открывается в отдельном видимом окне (headful)
    is_headless = False
    if "--headless" in sys.argv:
        is_headless = True
    elif "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False

    with sync_playwright() as p:
        context = launch_auth_browser(
            p,
            user_data_dir=USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920}
        )

        page = context.pages[0] if context.pages else context.new_page()
        target_login_url = "https://hh.ru/account/login?role=applicant&backurl=%2F"
        print(f"🌐 Открываем {target_login_url}...")
        try:
            page.goto(target_login_url, wait_until="commit", timeout=4000)
        except Exception as e:
            if "Timeout" in str(e):
                print("ℹ️ Страница входа загружается в окне Chrome...")
            else:
                print(f"⚠️ Загрузка: {e}")

        success = smart_auth_login_watcher(
            page=page,
            context=context,
            platform="hh",
            user_data_dir=USER_DATA_DIR,
            on_consent_auto_click=True,
            timeout=300
        )

        if success:
            try:
                context.storage_state(path=os.path.join(USER_DATA_DIR, "auth_state.json"))
                context.storage_state(path=os.path.abspath("./hh_auth_state.json"))
            except Exception:
                pass

        try:
            context.close()
        except Exception:
            pass

        return success

if __name__ == "__main__":
    sys.exit(0 if run_login() else 1)
