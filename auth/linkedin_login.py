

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

LINKEDIN_USER_DATA_DIR = os.path.abspath("./linkedin_browser_data")
LINKEDIN_AUTH_STATE_PATH = os.path.abspath("./linkedin_auth_state.json")

def run_linkedin_login():
    print("=" * 75)
    print("ЗАПУСК БРАУЗЕРА ДЛЯ АВТОРИЗАЦИИ НА LINKEDIN")
    print(f"Профиль и сессия сохраняются в: {LINKEDIN_USER_DATA_DIR}")
    print("=" * 75)

    cleanup_stale_singleton_lock(LINKEDIN_USER_DATA_DIR)
    os.makedirs(LINKEDIN_USER_DATA_DIR, exist_ok=True)
    is_headless = False
    if "--headless" in sys.argv:
        is_headless = True
    elif "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False

    with sync_playwright() as p:
        context = launch_auth_browser(
            p,
            user_data_dir=LINKEDIN_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        )

        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.bring_to_front()
        except Exception:
            pass

        print("\n Переходим на страницу входа https://www.linkedin.com/login...")
        try:
            page.goto("https://www.linkedin.com/login", wait_until="commit", timeout=3500)
        except Exception as e:
            if "Timeout" in str(e):
                print("Страница входа LinkedIn загружается в открывшемся окне Chrome...")
            else:
                print(f"Ошибка начальной загрузки страницы: {e}")

        success = smart_auth_login_watcher(
            page=page,
            context=context,
            platform="linkedin",
            user_data_dir=LINKEDIN_USER_DATA_DIR,
            on_consent_auto_click=True,
            timeout=600
        )

        if success:
            try:
                context.storage_state(path=LINKEDIN_AUTH_STATE_PATH)
                print(f"Резервный файл авторизации сохранен: {LINKEDIN_AUTH_STATE_PATH}")
            except Exception as e_st:
                print(f"Ошибка сохранения auth_state: {e_st}")

        try:
            context.close()
        except Exception:
            pass

        return success

def is_linkedin_logged_in(page) -> bool:
    """Проверяет, авторизован ли пользователь в активной странице LinkedIn."""
    from auth.auth_verifier import check_linkedin_structure, AuthState
    res = check_linkedin_structure(page)
    if res and res.status == AuthState.LOGGED_IN:
        return True
    try:
        url = page.url.lower()
        if any(bad in url for bad in ["/login", "/uas/login", "/signup", "/checkpoint"]):
            return False
        auth_sel = [
            'nav.global-nav',
            '.feed-identity-module',
            '[data-control-name="nav.settings_signout"]',
            '.global-nav__me',
            'a[href*="/in/"]'
        ]
        return any(page.query_selector(s) is not None for s in auth_sel)
    except Exception:
        return False

if __name__ == "__main__":
    sys.exit(0 if run_linkedin_login() else 1)
