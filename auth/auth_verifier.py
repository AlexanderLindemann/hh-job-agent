"""
Universal Authentication Verifier & Smart Login Watcher.
Использует гибридный подход (анализ структуры DOM, куки + нейросетевая верификация через LLM / Vision)
для 100% надежного определения статуса авторизации на площадках:
- Хабр Карьера (Habr Career)
- Hirify.me
- Telegram Web
- Google / Gmail
- HeadHunter (hh.ru)
- GetMatch
- LinkedIn
"""

import os
import sys
import time
import json
import re
import subprocess
import threading
from typing import Optional, Dict, Any, Tuple

from playwright.sync_api import sync_playwright, Page, BrowserContext

try:
    from core.llm import get_llm_client, safe_chat_completion, extract_json_safely
except ImportError:
    get_llm_client = None
    safe_chat_completion = None
    extract_json_safely = None


class AuthState:
    LOGGED_IN = "LOGGED_IN"
    CONSENT_REQUIRED = "CONSENT_REQUIRED"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    CAPTCHA = "CAPTCHA"
    UNKNOWN = "UNKNOWN"


class AuthCheckResult:
    def __init__(
        self,
        status: str,
        platform: str,
        details: str = "",
        action_button: Optional[str] = None,
        user_info: Optional[str] = None,
        confidence: float = 1.0
    ):
        self.status = status
        self.platform = platform
        self.details = details
        self.action_button = action_button
        self.user_info = user_info
        self.confidence = confidence

    @property
    def is_logged_in(self) -> bool:
        return self.status == AuthState.LOGGED_IN

    @property
    def is_consent_required(self) -> bool:
        return self.status == AuthState.CONSENT_REQUIRED

    def __repr__(self):
        return f"AuthCheckResult(platform='{self.platform}', status='{self.status}', action='{self.action_button}', details='{self.details}')"


def cleanup_stale_singleton_lock(data_dir: str):
    """Очищает устаревшие lock-файлы Chromium профиля."""
    if not os.path.exists(data_dir):
        return
    for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lock_file = os.path.join(data_dir, fname)
        if os.path.exists(lock_file) or os.path.islink(lock_file):
            try:
                os.remove(lock_file)
            except Exception:
                pass


def inject_platform_cookies(context: BrowserContext, target_url: Optional[str] = None) -> list:
    """
    Инжектирует сохраненные cookies из *_auth_state.json в активный Playwright BrowserContext.
    Позволяет сквозным образом использовать авторизацию (hh.ru, habr.com, getmatch.ru, linkedin.com, hirify.me)
    внутри любого профиля браузера (например, telegram_browser_data).
    """
    if not context:
        return []

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    platform_state_files = {
        "hh": [
            os.path.join(project_root, "hh_auth_state.json"),
            os.path.join(project_root, "browser_data", "auth_state.json")
        ],
        "habr": [
            os.path.join(project_root, "habr_auth_state.json"),
            os.path.join(project_root, "habr_browser_data", "auth_state.json")
        ],
        "getmatch": [
            os.path.join(project_root, "getmatch_auth_state.json"),
            os.path.join(project_root, "getmatch_browser_data", "auth_state.json")
        ],
        "linkedin": [
            os.path.join(project_root, "linkedin_auth_state.json"),
            os.path.join(project_root, "linkedin_browser_data", "auth_state.json")
        ],
        "hirify": [
            os.path.join(project_root, "hirify_auth_state.json"),
            os.path.join(project_root, "hirify_browser_data", "auth_state.json")
        ],
        "gmail": [
            os.path.join(project_root, "gmail_auth_state.json"),
            os.path.join(project_root, "gmail_browser_data", "auth_state.json")
        ]
    }

    platforms_to_load = []
    if target_url:
        u_low = target_url.lower()
        if "hh.ru" in u_low or "headhunter" in u_low:
            platforms_to_load.append("hh")
        elif "habr.com" in u_low:
            platforms_to_load.append("habr")
        elif "getmatch.ru" in u_low:
            platforms_to_load.append("getmatch")
        elif "linkedin.com" in u_low:
            platforms_to_load.append("linkedin")
        elif "hirify.me" in u_low:
            platforms_to_load.append("hirify")
        elif "mail.google.com" in u_low or "accounts.google.com" in u_low or "gmail" in u_low:
            platforms_to_load.append("gmail")

    if not platforms_to_load:
        platforms_to_load = list(platform_state_files.keys())

    loaded_platforms = []
    for plat in platforms_to_load:
        candidates = platform_state_files.get(plat, [])
        state_file = next((f for f in candidates if os.path.exists(f) and os.path.getsize(f) > 10), None)
        if not state_file:
            continue
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state_data = json.load(f)
            cookies = state_data.get("cookies", [])
            if cookies:
                valid_cookies = []
                for c in cookies:
                    if not c.get("name") or not c.get("value") or not c.get("domain"):
                        continue
                    clean_c = {
                        "name": str(c["name"]),
                        "value": str(c["value"]),
                        "domain": str(c["domain"]),
                        "path": str(c.get("path", "/"))
                    }
                    if "expires" in c and isinstance(c["expires"], (int, float)):
                        clean_c["expires"] = c["expires"]
                    if "httpOnly" in c:
                        clean_c["httpOnly"] = bool(c["httpOnly"])
                    if "secure" in c:
                        clean_c["secure"] = bool(c["secure"])
                    if c.get("sameSite") in ["Strict", "Lax", "None"]:
                        clean_c["sameSite"] = c["sameSite"]
                    valid_cookies.append(clean_c)

                if valid_cookies:
                    context.add_cookies(valid_cookies)
                    loaded_platforms.append(f"{plat.upper()} ({len(valid_cookies)} cookies)")
        except Exception as e:
            print(f"[Auth Verifier] Ошибка загрузки cookies {plat}: {e}")

    if loaded_platforms:
        print(f"[Auth Sync] Успешно синхронизированы сессии: {', '.join(loaded_platforms)}")
    return loaded_platforms


def _find_chrome_browser_pid(user_data_dir: str) -> Optional[int]:
    """Находит PID главного процесса Google Chrome, запущенного с указанным профилем."""
    if sys.platform != "darwin" or not user_data_dir:
        return None
    target_dir = os.path.abspath(user_data_dir)
    try:
        res = subprocess.run(
            ["ps", "-Ao", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=2.0
        )
        if res.returncode != 0:
            return None
        for line in res.stdout.splitlines():
            line_stripped = line.strip()
            if not line_stripped:
                continue
            parts = line_stripped.split(None, 1)
            if len(parts) < 2:
                continue
            pid_str, cmd = parts
            if (target_dir in cmd or user_data_dir in cmd) and ("Google Chrome" in cmd or "Chromium" in cmd) and "--type=" not in cmd:
                try:
                    return int(pid_str)
                except ValueError:
                    continue
    except Exception:
        pass
    return None


def _make_chrome_windows_invisible_cgs(pid: Optional[int]) -> bool:
    """Делает все окна процесса Chrome на экране полностью прозрачными (alpha=0).

    Работает через приватный CGS-API WindowServer и НЕ требует TCC-разрешений
    (в отличие от osascript/System Events, который на macOS 27 падает с ошибкой -1743).
    Окно остаётся в списке окон, но визуально invisible; CDP Screencast в Studio
    продолжает работать, т.к. снимает кадр через композитор, а не с экрана.
    """
    if sys.platform != "darwin" or not pid:
        return False
    try:
        import ctypes
        import ctypes.util
        import Quartz  # pyobjc установлен в .venv проекта
        cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
        cg.CGSMainConnectionID.restype = ctypes.c_uint
        cg.CGSSetWindowAlpha.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_float]
        cg.CGSSetWindowAlpha.restype = ctypes.c_int
        conn = cg.CGSMainConnectionID()
        hidden = 0
        for w in Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ):
            win_id = w.get("kCGWindowNumber")
            if w.get("kCGWindowOwnerPID") == pid and win_id:
                if cg.CGSSetWindowAlpha(conn, int(win_id), 0.0) == 0:
                    hidden += 1
        if hidden == 0:
            return False
        # На macOS 27 CGSSetWindowAlpha может вернуть «успех», но WindowServer
        # игнорирует установку — обязательна реальная верификация alpha после
        # установки, иначе fallback (System Events) не срабатывает и окно
        # остаётся видимым.
        for w in Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ):
            if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowNumber"):
                if (w.get("kCGWindowAlpha") or 1.0) > 0.01:
                    return False
        return True
    except Exception:
        return False


def _hide_macos_chrome_by_pid(pid: Optional[int], user_data_dir: str = "") -> bool:
    """Скрывает окно конкретного процесса Chrome на macOS без сворачивания других окон браузера.

    Основной механизм на macOS 27+ — System Events (set visible to false), т.к. WindowServer
    игнорирует сторонний CGSSetWindowAlpha. CGS alpha=0 оставлен как fallback при отсутствии
    TCC-разрешения Automation.
    """
    if sys.platform != "darwin":
        return False
    target_pid = pid or _find_chrome_browser_pid(user_data_dir)
    if not target_pid:
        return False
    try:
        script = f'tell application "System Events" to set visible of (first process whose unix id is {target_pid}) to false'
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=1.5
        )
        if res.returncode == 0:
            return True
    except Exception:
        pass
    return _make_chrome_windows_invisible_cgs(target_pid)


def _schedule_early_hide(user_data_dir: str, timeout: float = 30.0) -> None:
    """Скрывает окно Chrome-агента ДО возврата из блокирующего launch_persistent_context.

    Не завершается после первого успешного вызова: Chrome создаёт главное окно спустя
    ~0.2-0.8с после старта PID, поэтому после обнаружения PID продолжаем удерживать
    окно скрытым ещё 2.5с (шаг 50мс), пока не запустится основной watchdog — без вспышки
    окна на рабочем столе и без перехвата фокуса.
    """
    if sys.platform != "darwin" or not user_data_dir:
        return

    def _loop():
        deadline = time.time() + timeout
        hold_until = None
        tracked_pid = None
        while time.time() < deadline:
            pid = tracked_pid or _find_chrome_browser_pid(user_data_dir)
            if pid:
                tracked_pid = pid
                if hold_until is None:
                    hold_until = time.time() + 2.5
                try:
                    os.kill(pid, 0)
                except OSError:
                    return
                _hide_macos_chrome_by_pid(pid, user_data_dir)
                if time.time() >= hold_until:
                    return
                time.sleep(0.05)
            else:
                time.sleep(0.03)

    threading.Thread(target=_loop, daemon=True, name="chrome-early-hide").start()


def _start_macos_hide_watchdog(user_data_dir: str, pid: Optional[int] = None) -> None:
    """Постоянный watchdog скрытия окон Chrome-агента на macOS.

    Chrome сам может снова активировать окно (новая вкладка, CDP bring_to_front
    при работе на внешних сайтах) — окно становится видимым на рабочем столе.
    Тихо перескрываем его (alpha=0). Скрытое окно не может стать frontmost —
    macOS не даёт фокус приложению с невидимыми окнами (проверено эмпирически),
    поэтому перехвата фокуса пользователя не происходит.
    Демон-поток завершается сам.
    """
    if sys.platform != "darwin":
        return

    def _loop():
        while True:
            current = pid or _find_chrome_browser_pid(user_data_dir)
            if not current:
                current = _find_chrome_browser_pid(user_data_dir)
                if not current:
                    return
            _hide_macos_chrome_by_pid(current, user_data_dir)
            time.sleep(0.25)

    threading.Thread(target=_loop, daemon=True, name="chrome-hide-watchdog").start()


def _schedule_hide_macos_chrome(user_data_dir: str, pid: Optional[int] = None, delay: float = 0.15):
    """Асинхронно скрывает окно фонового Chrome, не блокируя event loop Playwright."""
    if sys.platform != "darwin":
        return
    t = threading.Timer(delay, _hide_macos_chrome_by_pid, args=(pid, user_data_dir))
    t.daemon = True
    t.start()


def launch_auth_browser(
    playwright_instance,
    user_data_dir: str,
    headless: Optional[bool] = None,
    viewport: Optional[Dict[str, int]] = None,
    user_agent: Optional[str] = None,
    offscreen_mode: Optional[bool] = None,
    locale: Optional[str] = None,
    timezone_id: Optional[str] = None,
    prefer_system_chrome: Optional[bool] = None,
    hide_window: Optional[bool] = None,
) -> BrowserContext:
    """
    Универсальный запуск браузера для авторизации и работы агентов:
    - chromium_sandbox=True: УДАЛЯЕТ флаг --no-sandbox на уровне ядра Playwright!
    - '--test-type': подавляет любые предупреждающие инфобары Chromium.
    - '--disable-blink-features=AutomationControlled': скрывает автоматизацию.
    - В обычном фоновом режиме (headless=True, offscreen_mode=False по умолчанию) запускается
      встроенный headless Chromium без создания отдельных окон на рабочем столе; трансляция
      в Studio идёт через CDP Screencast.
    - Отдельное видимое окно открывается только при headless=False (режим логина).
    - Для системного Google Chrome (prefer_system_chrome=True + offscreen_mode=True, например Gmail)
      headful запуск необходим (Google отклоняет headless-вход), а окно скрывается через CGS alpha=0
      по PID — видимого окна на рабочем столе нет, работа видна только в встроенном стриме Studio.
    """
    cleanup_stale_singleton_lock(user_data_dir)
    os.makedirs(user_data_dir, exist_ok=True)

    if headless is None:
        headless = False

    if offscreen_mode is None:
        offscreen_mode = False

    if viewport is None:
        viewport = {"width": 1080, "height": 1920}

    use_offscreen = bool(offscreen_mode and headless and sys.platform == "darwin")
    actual_headless = False if use_offscreen else headless
    if prefer_system_chrome is None:
        prefer_system_chrome = bool(use_offscreen)

    launch_args = [
        "--test-type",
        "--disable-blink-features=AutomationControlled",
        "--no-default-browser-check",
        "--no-first-run"
    ]
    if use_offscreen:
        # Только --start-minimized (без --window-position, который порождает вспышки
        # вспомогательных окон) + раннее непрерывное скрытие System Events = 0 видимых кадров.
        launch_args.append("--start-minimized")
    elif not actual_headless:
        if hide_window:
            # Рабочая автоматизация (не логин): окно не должно появляться на экране вообще.
            # Launch-флаг (проверено эмпирически на macOS 27): окно не появляется on-screen —
            # вспышки при лаунче нет. --window-position здесь НЕ добавляем (в отличие от
            # offscreen-режима Gmail): он порождает мелькающие вспомогательные окна.
            # CGS alpha=0 (early-hide + watchdog) остаётся запасным контуром скрытия.
            launch_args.append("--start-minimized")
        else:
            # Режим логина: видимое окно намеренно.
            launch_args.append("--start-maximized")
    if sys.platform.startswith("linux"):
        launch_args.extend(["--disable-dev-shm-usage", "--disable-gpu"])

    kwargs = {
        "user_data_dir": user_data_dir,
        "headless": actual_headless,
        "viewport": viewport,
        "chromium_sandbox": True,
        "ignore_default_args": ["--enable-automation"],
        "args": launch_args
    }

    if user_agent:
        kwargs["user_agent"] = user_agent
    if locale:
        kwargs["locale"] = locale
    if timezone_id:
        kwargs["timezone_id"] = timezone_id

    # Раннее скрытие окна: гасим alpha=0 сразу после появления процесса Chrome,
    # до первого рендера — иначе headed-окно мелькает на рабочем столе ~1-2с.
    if sys.platform == "darwin" and (use_offscreen or (not actual_headless and hide_window)):
        _schedule_early_hide(user_data_dir)

    if prefer_system_chrome:
        try:
            context = playwright_instance.chromium.launch_persistent_context(
                channel="chrome",
                **kwargs
            )
        except Exception:
            context = playwright_instance.chromium.launch_persistent_context(
                **kwargs
            )
    else:
        try:
            context = playwright_instance.chromium.launch_persistent_context(
                channel="chromium",
                **kwargs
            )
        except Exception:
            context = playwright_instance.chromium.launch_persistent_context(
                **kwargs
            )

    if use_offscreen and sys.platform == "darwin":
        chrome_pid = None
        for _ in range(12):
            chrome_pid = _find_chrome_browser_pid(user_data_dir)
            if chrome_pid:
                break
            time.sleep(0.05)
        _hide_macos_chrome_by_pid(chrome_pid, user_data_dir)
        _schedule_hide_macos_chrome(user_data_dir, chrome_pid, delay=0.15)
        _schedule_hide_macos_chrome(user_data_dir, chrome_pid, delay=0.5)
        _schedule_hide_macos_chrome(user_data_dir, chrome_pid, delay=1.2)
        _start_macos_hide_watchdog(user_data_dir, chrome_pid)
        try:
            context.on("page", lambda _p: _schedule_hide_macos_chrome(user_data_dir, chrome_pid, delay=0.05))
        except Exception:
            pass
    elif not actual_headless and not use_offscreen and sys.platform == "darwin":
        chrome_pid = None
        for _ in range(3):
            chrome_pid = _find_chrome_browser_pid(user_data_dir)
            if chrome_pid:
                break
            time.sleep(0.2)
        if hide_window:
            # Режим рабочей автоматизации (не логина): окно скрываем по PID
            # с постоянным watchdog — видимого окна на рабочем столе нет,
            # работа видна только в CDP-стриме Studio; скрытое окно не может
            # перехватить фокус ОС.
            _hide_macos_chrome_by_pid(chrome_pid, user_data_dir)
            _start_macos_hide_watchdog(user_data_dir, chrome_pid)
            print(f"[BROWSER] Рабочее окно агента скрыто (PID {chrome_pid}) + watchdog перескрытия — трансляция CDP продолжается.")
        else:
            try:
                if context.pages:
                    context.pages[0].bring_to_front()
            except Exception:
                pass
            try:
                if chrome_pid:
                    script = f'tell application "System Events" to set frontmost of (first process whose unix id is {chrome_pid}) to true'
                    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=1.5)
                else:
                    subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], capture_output=True, timeout=1.5)
            except Exception:
                pass

    try:
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
            if (navigator.userAgent && navigator.userAgent.includes('HeadlessChrome')) {
                const _cleanUa = navigator.userAgent.replace(/HeadlessChrome\\//g, 'Chrome/');
                Object.defineProperty(navigator, 'userAgent', {
                    get: () => _cleanUa
                });
            }
            const _origOpen = window.open;
            window.open = function(url, target, features) {
                return _origOpen.call(this, url, target || '_blank');
            };
            window.close = function() {
                console.log('[Autopilot] Intercepted window.close() call');
            };
        """)
    except Exception:
        pass

    return context



def check_habr_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации на Хабр Карьере и Хабр Аккаунте."""
    try:
        url = page.url.lower()
        title = page.title()

        if "/users/bind_ha" in url or "подтверждение связки" in title.lower():
            btn = page.query_selector('button:has-text("Да"), a:has-text("Да"), input[value="Да"]')
            btn_text = "Да" if btn else None
            return AuthCheckResult(
                status=AuthState.CONSENT_REQUIRED,
                platform="habr",
                details="Требуется подтвердить связку профиля Хабр ('Это вы?').",
                action_button=btn_text
            )

        if "account.habr.com" in url:
            if "/oauth" in url or "запрашивает доступ" in page.content().lower():
                for cand in ["Разрешить", "Войти как", "Продолжить"]:
                    btn = page.query_selector(f'button:has-text("{cand}"), a:has-text("{cand}"), input[value*="{cand}"]')
                    if btn:
                        return AuthCheckResult(
                            status=AuthState.CONSENT_REQUIRED,
                            platform="habr",
                            details=f"Требуется нажать '{cand}' на странице Хабр ID.",
                            action_button=cand
                        )
            if "/login" in url or "войти в хабр" in title.lower():
                return AuthCheckResult(
                    status=AuthState.LOGIN_REQUIRED,
                    platform="habr",
                    details="Открыта форма ввода логина/пароля Хабр ID."
                )

        if "career.habr.com" in url:
            eval_res = page.evaluate("""() => {
                const links = Array.from(document.querySelectorAll('a')).map(a => a.getAttribute('href') || '');
                const hasResponses = links.some(h => h.includes('/responses'));
                const hasResumesMine = links.some(h => h.includes('/resumes/mine'));
                const hasPreferences = links.some(h => h.includes('/preferences'));
                const loginBtn = Array.from(document.querySelectorAll('a, button'))
                    .find(el => {
                        const txt = (el.innerText || '').trim();
                        return (txt === 'Войти' || txt === 'Войти через Хабр Аккаунт') && el.offsetWidth > 0;
                    });
                return {
                    hasResponses: hasResponses,
                    hasResumesMine: hasResumesMine,
                    hasPreferences: hasPreferences,
                    hasVisibleLogin: !!loginBtn
                };
            }""")

            if (eval_res.get("hasResponses") or eval_res.get("hasResumesMine") or eval_res.get("hasPreferences")) and not eval_res.get("hasVisibleLogin"):
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="habr",
                    details="Обнаружен авторизованный профиль Хабр Карьеры (видны разделы откликов и настроек)."
                )

            if eval_res.get("hasVisibleLogin"):
                return AuthCheckResult(
                    status=AuthState.LOGIN_REQUIRED,
                    platform="habr",
                    details="На Хабр Карьере отображается кнопка 'Войти'."
                )

    except Exception:
        pass
    return None


def check_hirify_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации на Hirify.me."""
    try:
        url = page.url.lower()

        if "accounts.google.com" in url:
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="hirify",
                details="Выполняется вход через Google OAuth..."
            )

        if "hirify.me" in url:
            cookies = page.context.cookies()
            cookie_names = [c["name"] for c in cookies if "hirify" in c.get("domain", "")]
            has_auth_cookie = any(
                cn.startswith("remember_web_") or cn == "hirifyme_session"
                for cn in cookie_names
            )

            modal = page.query_selector('[role="dialog"]:has-text("нужен аккаунт"), [role="dialog"]:has-text("Введите email и пароль"), [role="dialog"]:has-text("Войдите в аккаунт")')
            modal_visible = modal and modal.is_visible()

            profile_selectors = [
                'a[href*="/responses"]',
                'a:has-text("Отклики")',
                'a:has-text("Мэтчи")',
                'button:has-text("Plus")',
                'a:has-text("Plus")',
                '.user-menu',
                '.avatar'
            ]
            found_profile = False
            for sel in profile_selectors:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    found_profile = True
                    break

            if found_profile and not modal_visible:
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="hirify",
                    details="Обнаружен авторизованный профиль Hirify.me (видны разделы 'Отклики'/'Мэтчи')."
                )

            if modal_visible:
                return AuthCheckResult(
                    status=AuthState.LOGIN_REQUIRED,
                    platform="hirify",
                    details="Открыто модальное окно авторизации Hirify.me."
                )

            if has_auth_cookie:
                login_btn = page.query_selector('button:has-text("Войти"), a:has-text("Войти")')
                if not login_btn or not login_btn.is_visible():
                    return AuthCheckResult(
                        status=AuthState.LOGGED_IN,
                        platform="hirify",
                        details="Обнаружена активная сессия пользователя Hirify (remember_web cookie)."
                    )

    except Exception:
        pass
    return None


def check_telegram_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации в Telegram Web."""
    try:
        url = page.url.lower()
        if "telegram.org" not in url:
            return None

        chats = page.query_selector_all(
            '.chatlist-chat, a.chatlist-chat, .chat-item, .chatlist-parts, '
            '#telegram-search-input, div[data-peer-id]'
        )
        if len(chats) > 0:
            return AuthCheckResult(
                status=AuthState.LOGGED_IN,
                platform="telegram",
                details=f"Telegram Web полностью подключен (найдено активных элементов чатов: {len(chats)})."
            )

        qr_selectors = [
            '.auth-image',
            'div.qr-container',
            'canvas.qr',
            '.login-header',
            'button:has-text("Log in by phone Number")',
            'button:has-text("Вход по номеру телефона")',
            'text="Log in to Telegram by QR Code"',
            'text="Вход по QR-коду"'
        ]
        for sel in qr_selectors:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return AuthCheckResult(
                    status=AuthState.LOGIN_REQUIRED,
                    platform="telegram",
                    details="Отображается QR-код для входа в Telegram Web."
                )

    except Exception:
        pass
    return None


def check_gmail_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации в Google Почте (Gmail)."""
    try:
        url = page.url.lower()
        title = page.title()

        if "mail.google.com/mail" in url and "signin" not in url and "accounts.google.com" not in url:
            rows = page.query_selector_all('tr.zA')
            compose_btn = page.query_selector('.T-I.T-I-KE.L3, [role="button"]:has-text("Написать"), [role="button"]:has-text("Compose")')
            main_view = page.query_selector('div[role="main"]')
            account_circle = page.query_selector('a[aria-label*="Google Account"], a[aria-label*="Аккаунт Google"]')

            if rows or compose_btn or main_view or account_circle:
                email_match = re.search(r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', title)
                user_email = email_match.group(1) if email_match else None
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="gmail",
                    details=f"Gmail Inbox открыт и готов к работе (строк писем: {len(rows)}).",
                    user_info=user_email
                )

        if "accounts.google.com" in url:
            acc_cand = page.query_selector('div[data-identifier], div[role="link"]:has-text("@gmail.com")')
            if acc_cand and acc_cand.is_visible():
                acc_text = acc_cand.inner_text().strip().split("\n")[0]
                return AuthCheckResult(
                    status=AuthState.CONSENT_REQUIRED,
                    platform="gmail",
                    details=f"Требуется кликнуть сохраненный аккаунт Google: {acc_text}",
                    action_button=acc_text
                )

            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="gmail",
                details="Требуется ввод логина или пароля Google."
            )

    except Exception:
        pass
    return None


def auto_handle_google_account_chooser(page) -> bool:
    """
    Если открыта страница выбора аккаунта Google (accounts.google.com / signin),
    автоматически находит сохраненный профиль пользователя и кликает его для мгновенного входа.
    """
    if not page:
        return False
    try:
        if getattr(page, "is_closed", lambda: True)():
            return False
        url = getattr(page, "url", "") or ""
        if "accounts.google.com" not in url and "signin" not in url:
            return False

        selectors = []
        try:
            from core.llm import get_candidate_own_identifiers
            own_emails = sorted(get_candidate_own_identifiers().get("emails") or [])
            for em in own_emails:
                selectors.append(f'div[data-identifier*="{em}"]')
                selectors.append(f'li:has-text("{em}")')
                selectors.append(f'div:has-text("{em}")')
        except Exception:
            pass
        selectors.extend([
            'div[data-identifier]',
            'div[role="link"][data-email]',
            'div[role="link"]:has-text("@gmail.com")',
            '[data-profileindex="0"]',
        ])
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    acc_name = el.inner_text().split("\n")[0].strip() if hasattr(el, "inner_text") else ""
                    print(f"[Google Auth] Обнаружен сохраненный профиль Google ({acc_name or sel}), выполняем автовход...")
                    el.click()
                    time.sleep(2.0)
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False


def check_hh_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации на hh.ru (детерминированная часть)."""
    try:
        url = page.url.lower()
        if "hh.ru" not in url:
            return None

        try:
            api_auth = page.evaluate("""async () => {
                try {
                    const r = await fetch('/applicant/resumes', { method: 'HEAD' });
                    return r.status === 200;
                } catch (e) {
                    return false;
                }
            }""")
            if api_auth:
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="hh",
                    details="Полноценная авторизация соискателя на hh.ru подтверждена (активен доступ к личным резюме)."
                )
        except Exception:
            pass

        auth_detected = page.evaluate("""() => {
            const authSelectors = [
                '[data-qa="mainmenu_applicantProfile"]',
                '[data-qa="mainmenu_applicantName"]',
                '[data-qa="mainmenu_myResumes"]',
                '[data-qa="mainmenu_negotiations"]',
                '[data-qa="mainmenu_chats"]',
                '[data-qa="mainmenu_chat"]',
                '[data-qa="chatik-badge"]',
                '[data-qa="applicant-menu-item"]',
                '[data-qa="header-applicant-avatar"]',
                'a[href*="/applicant/resumes"]',
                'a[href*="/applicant/negotiations"]',
                'a[href*="/applicant/settings"]'
            ];
            for (const sel of authSelectors) {
                const el = document.querySelector(sel);
                if (el && (el.offsetWidth > 0 || el.offsetHeight > 0)) {
                    return true;
                }
            }

            const navLinks = Array.from(document.querySelectorAll('header a, nav a, [data-qa*="header"] a'));
            for (const a of navLinks) {
                const txt = (a.innerText || '').trim().toLowerCase();
                const href = (a.getAttribute('href') || '').toLowerCase();
                if (txt === 'мои резюме' || txt === 'отклики' || href.includes('/applicant/resumes') || href.includes('/applicant/negotiations')) {
                    return true;
                }
            }
            return false;
        }""")

        if auth_detected:
            return AuthCheckResult(
                status=AuthState.LOGGED_IN,
                platform="hh",
                details="Обнаружен авторизованный профиль соискателя на hh.ru (видны разделы 'Мои резюме'/'Отклики')."
            )

        consent_btn = page.query_selector('button:has-text("Продолжить как"), button:has-text("Да, это я"), button:has-text("Подтвердить")')
        if consent_btn and consent_btn.is_visible():
            txt = consent_btn.inner_text().strip()
            return AuthCheckResult(
                status=AuthState.CONSENT_REQUIRED,
                platform="hh",
                details=f"Требуется нажать '{txt}' на hh.ru.",
                action_button=txt
            )

        has_login_inputs = page.evaluate("""() => {
            const inputs = Array.from(document.querySelectorAll(
                'input[data-qa="account-signup-email"], input[name="login"], input[type="password"], input[data-qa="otp-code-input"], input[autocomplete="one-time-code"], input[name="account-type"], [data-qa*="account-type-card"]'
            ));
            return inputs.some(inp => inp.offsetWidth > 0 || inp.offsetHeight > 0);
        }""")
        if has_login_inputs:
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="hh",
                details="Отображаются поля ввода логина, пароля, SMS-кода или выбор роли соискателя hh.ru."
            )

        has_login_button = page.evaluate("""() => {
            const btn = document.querySelector('[data-qa="mainmenu_login"], [data-qa*="mainmenu_loginButton"], [data-qa="login-button"]');
            if (btn && (btn.offsetWidth > 0 || btn.offsetHeight > 0)) {
                return true;
            }
            return false;
        }""")
        if has_login_button:
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="hh",
                details="На hh.ru отображается кнопка входа соискателя ('Войти')."
            )

        if any(p in url for p in ["/login", "/account/login", "/account/signup"]):
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="hh",
                details="Открыта страница входа / регистрации hh.ru."
            )

    except Exception:
        pass
    return None


def check_getmatch_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации на getmatch.ru."""
    try:
        url = page.url.lower()
        if "getmatch.ru" not in url:
            return None

        auth_sel = [
            'a[href*="/profile"]',
            'a[href*="/settings"]',
            'a[href*="/offers"]',
            '.b-header-profile',
            '.user-avatar',
            'button:has-text("Выйти")',
            'a:has-text("Мой профиль")'
        ]
        for sel in auth_sel:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="getmatch",
                    details="Обнаружен авторизованный профиль на GetMatch."
                )

        if "/login" in url or page.query_selector('button:has-text("Войти")'):
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="getmatch",
                details="На GetMatch требуется вход в аккаунт."
            )

    except Exception:
        pass
    return None


def check_linkedin_structure(page: Page) -> Optional[AuthCheckResult]:
    """Проверка авторизации в LinkedIn."""
    try:
        url = page.url.lower()
        if "linkedin.com" not in url:
            return None

        if any(bad in url for bad in ["/login", "/uas/login", "/signup", "/checkpoint"]):
            return AuthCheckResult(
                status=AuthState.LOGIN_REQUIRED,
                platform="linkedin",
                details="Открыта страница входа или контрольная проверка LinkedIn."
            )

        auth_sel = [
            'nav.global-nav',
            'img.global-nav__me-photo',
            'button[id*="nav-settings__dropdown-trigger"]',
            'button:has-text("Me")',
            'button:has-text("Вы")',
            'a[href*="/feed"]',
            '.feed-identity-module'
        ]
        for sel in auth_sel:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return AuthCheckResult(
                    status=AuthState.LOGGED_IN,
                    platform="linkedin",
                    details="Обнаружен авторизованный аккаунт LinkedIn (активна лента/навигация)."
                )

    except Exception:
        pass
    return None



def verify_auth_with_llm(
    page: Page,
    platform: str,
    client=None,
    model: Optional[str] = None
) -> Optional[AuthCheckResult]:
    """
    Интеллектуальный анализ состояния страницы через локальную нейросеть:
    Извлекает DOM-структуру, заголовки, поля ввода, интерактивные кнопки, URL и текст.
    Определяет, авторизован ли пользователь, требуется ли клик подтверждения или ввод данных.
    """
    if not get_llm_client or not safe_chat_completion:
        return None

    try:
        if client is None:
            client = get_llm_client()
        if not model:
            try:
                from core.llm import load_config
                model = load_config().get("model_name") or "google/gemma-4-26b-a4b-qat"
            except Exception:
                model = "google/gemma-4-26b-a4b-qat"

        url = page.url or ""
        if not url or url == "about:blank" or url.startswith("chrome-error://"):
            return None
        title = page.title()

        page_summary = page.evaluate("""() => {
            const buttons = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"]'))
                .filter(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).display !== 'none';
                })
                .map(el => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim())
                .filter(txt => txt.length > 0 && txt.length < 50)
                .slice(0, 25);

            const headings = Array.from(document.querySelectorAll('h1, h2, h3, .title, .header'))
                .map(el => (el.innerText || '').trim())
                .filter(txt => txt.length > 0)
                .slice(0, 6);

            const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"])'))
                .filter(el => {
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).display !== 'none';
                })
                .map(el => {
                    const placeholder = el.getAttribute('placeholder') || '';
                    const name = el.getAttribute('name') || '';
                    const type = el.getAttribute('type') || '';
                    const qa = el.getAttribute('data-qa') || '';
                    return `${type}: ${placeholder || name || qa}`.trim();
                })
                .slice(0, 10);

            const bodySnippet = (document.body ? document.body.innerText : '')
                .replace(/\\s+/g, ' ')
                .trim()
                .slice(0, 1000);

            return {
                buttons: buttons,
                headings: headings,
                inputs: inputs,
                bodySnippet: bodySnippet
            };
        }""")

        prompt = f"""You are an expert autonomous web authentication classifier.
Analyze the current webpage state for the platform '{platform}':

URL: {url}
PAGE TITLE: {title}
HEADINGS: {json.dumps(page_summary.get('headings', []), ensure_ascii=False)}
INPUT FIELDS: {json.dumps(page_summary.get('inputs', []), ensure_ascii=False)}
VISIBLE BUTTONS / LINKS: {json.dumps(page_summary.get('buttons', []), ensure_ascii=False)}
PAGE TEXT SNIPPET: {page_summary.get('bodySnippet', '')[:500]}

CRITICAL AUTHENTICATION CLASSIFICATION RULES:
1. "LOGIN_REQUIRED":
   - The user is NOT logged in.
   - Any screen where the user selects account type (e.g. "Я ищу работу", "Я работодатель"), enters login/phone/email/password/SMS code/OTP, or clicks "Войти" / "Зарегистрироваться" / "Sign in" / "Log in".
   - If there are visible login/password/phone/OTP inputs, it is ALWAYS LOGIN_REQUIRED.
   - A public landing or search page with a visible "Войти" (Log In) or "Регистрация" button is LOGIN_REQUIRED.

2. "LOGGED_IN":
   - The user IS FULLY AUTHENTICATED.
   - Their private personal account or dashboard is visible: e.g. their personal name, avatar, "Мои резюме", "Отклики", "Сообщения", "Мой профиль", or "Выйти" (Logout).
   - There are NO login or registration forms and NO "Войти" button.
   - You MUST extract user_identifier (e.g. user's name or email) if found.

3. "CONSENT_REQUIRED":
   - A confirmation button after login (e.g. "Продолжить как [Имя]", "Разрешить доступ", "Подтвердить вход", "Это вы?").
   - action_button MUST contain the exact text of the button to click.

4. "CAPTCHA":
   - Cloudflare challenge, hCaptcha, reCAPTCHA, puzzle check.

Respond strictly in valid JSON:
{{
  "status": "LOGGED_IN" | "CONSENT_REQUIRED" | "LOGIN_REQUIRED" | "CAPTCHA",
  "action_button": "<exact text of button to click if consent required, else null>",
  "user_identifier": "<detected user name or email if visible, else null>",
  "explanation": "<short explanation in Russian>"
}}"""

        resp = safe_chat_completion(
            client=client,
            model=model,
            messages=[
                {"role": "system", "content": "You are a precise web state classifier. Output valid JSON only."},
                {"role": "user", "content": prompt}
            ],
            task_name="auth_state_verification"
        )

        content = resp.choices[0].message.content or ""
        data = extract_json_safely(content)
        if not data or not isinstance(data, dict):
            try:
                data = json.loads(re.search(r'\{.*\}', content, re.DOTALL).group(0))
            except Exception:
                return None

        status = data.get("status", AuthState.UNKNOWN)
        action_btn = data.get("action_button")
        explanation = data.get("explanation", "")
        user_id = data.get("user_identifier")

        return AuthCheckResult(
            status=status,
            platform=platform,
            details=f"Нейросеть ({model}): {explanation}",
            action_button=action_btn,
            user_info=user_id,
            confidence=0.95
        )

    except Exception as e:
        return None



def classify_auth_state(
    page: Page,
    platform: str,
    use_llm: bool = True
) -> AuthCheckResult:
    """
    Универсальная классификация текущего состояния авторизации:
    1. Проверяет быстрые детерминированные структурные селекторы для указанной платформы.
    2. Если детерминированная проверка видит активный экран входа или запрос согласия — возвращает его сразу.
    3. Если есть подозрение на LOGGED_IN или состояние неоднозначно — подключает LLM для подтверждения.
    """
    res: Optional[AuthCheckResult] = None
    p_lower = platform.lower()

    if "habr" in p_lower:
        res = check_habr_structure(page)
    elif "hirify" in p_lower:
        res = check_hirify_structure(page)
    elif "telegram" in p_lower:
        res = check_telegram_structure(page)
    elif "gmail" in p_lower or "google" in p_lower:
        res = check_gmail_structure(page)
    elif "hh" in p_lower:
        res = check_hh_structure(page)
    elif "getmatch" in p_lower:
        res = check_getmatch_structure(page)
    elif "linkedin" in p_lower:
        res = check_linkedin_structure(page)

    if res and res.status in (AuthState.LOGIN_REQUIRED, AuthState.CONSENT_REQUIRED):
        return res

    if use_llm:
        llm_res = verify_auth_with_llm(page, platform)
        if llm_res and llm_res.status != AuthState.UNKNOWN:
            return llm_res

    if res:
        return res

    return AuthCheckResult(
        status=AuthState.UNKNOWN,
        platform=platform,
        details="Состояние авторизации пока не распознано (страница загружается)."
    )



def smart_auth_login_watcher(
    page: Page,
    context: BrowserContext,
    platform: str,
    user_data_dir: str,
    on_consent_auto_click: bool = True,
    timeout: int = 300,
    check_interval: float = 2.0
) -> bool:
    """
    Универсальный диспетчер авторизации:
    1. Сразу после открытия проверяет, не авторизован ли аккаунт УЖЕ (через нейросеть).
       Если авторизован — немедленно сообщает об этом, ждет 2 сек и закрывает браузер.
    2. Если требуется согласие ("Это вы?", "Разрешить", "Войти как...") —
       автоматически нажимает подтверждение (если разрешено) или четко уведомляет пользователя.
    3. Отслеживает момент завершения авторизации (вход через Google, SMS, QR и т.д.),
       подтверждает успешный вход через нейросеть, надежно сохраняет сессию и автоматически закрывает браузер.
    """
    print("=" * 70)
    print(f"[Smart Auth] Запуск интеллектуального аудита авторизации: {platform.upper()}")
    print(f"Сессионный профиль: {user_data_dir}")
    print("=" * 70)

    try:
        page.bring_to_front()
    except Exception:
        pass
    page.wait_for_timeout(400)

    from core.browser_streamer import BrowserStreamer, get_active_streamer
    streamer = get_active_streamer() or BrowserStreamer(stage_name=f"Вход {platform.upper()}")
    streamer.idle_refresh_interval = 30.0
    streamer.attach(page, context)
    streamer.update(action=f"Авторизация {platform.upper()}...", url=getattr(page, "url", ""))

    def _save_auth_state_files():
        try:
            os.makedirs(user_data_dir, exist_ok=True)
            state_file = os.path.join(user_data_dir, "auth_state.json")
            context.storage_state(path=state_file)
            root_state = os.path.join(os.path.abspath("."), f"{platform}_auth_state.json")
            context.storage_state(path=root_state)
            print(f"Сессия надежно сохранена в auth_state.json и {platform}_auth_state.json")
        except Exception as e_save:
            print(f"Ошибка сохранения storage_state: {e_save}")

    def _is_external_oauth_or_login_url(url_str: str) -> bool:
        low = (url_str or "").lower()
        return any(
            h in low
            for h in (
                "appleid.apple.com",
                "accounts.google.com/signin",
                "accounts.google.com/v3/signin",
                "accounts.google.com/o/oauth2",
                "login.live.com",
                "github.com/login",
                "oauth.vk.com",
            )
        )

    for p in reversed(context.pages):
        if not p.is_closed():
            p_url = getattr(p, "url", "") or ""
            if not p_url or p_url == "about:blank" or p_url.startswith("chrome-error://"):
                continue
            fast_init = classify_auth_state(p, platform, use_llm=False)
            if fast_init and fast_init.status == AuthState.LOGIN_REQUIRED:
                continue
            init_res = fast_init if (fast_init and fast_init.is_logged_in) else classify_auth_state(p, platform, use_llm=True)
            if init_res and init_res.is_logged_in:
                print("\n" + "" * 25)
                print(f"[{platform.upper()}] АККАУНТ УЖЕ ПОЛНОСТЬЮ АВТОРИЗОВАН!")
                print(f"Статус: {init_res.details}")
                if init_res.user_info:
                    print(f"Пользователь: {init_res.user_info}")
                print("Повторный вход не требуется, все доступы активны.")
                print("" * 25 + "\n")
                _save_auth_state_files()
                p.wait_for_timeout(1000)
                return True

    print("\n" + "" * 25)
    print(f"Пожалуйста, выполните вход в свой аккаунт {platform.upper()} в открывшемся окне Chrome.")
    print("Ожидаем завершения авторизации...")
    print("" * 25 + "\n")

    start_time = time.time()
    last_consent_click_time = 0.0
    last_llm_check_time = 0.0
    last_llm_page_sig: Dict[int, str] = {}
    last_log_time = time.time()
    login_confirmed = False
    reported_net_error = False

    def _pump_wait(pg: Optional[Page], seconds: float):
        ms = max(50, int(seconds * 1000))
        if pg:
            try:
                if not pg.is_closed():
                    pg.wait_for_timeout(ms)
                    return
            except Exception:
                pass
        time.sleep(seconds)

    while time.time() - start_time < timeout:
        active_pages = [p for p in reversed(context.pages) if not p.is_closed()]
        if not active_pages:
            if login_confirmed:
                print("Окно браузера закрыто, сессия сохранена.")
                _save_auth_state_files()
                return True
            print(f"[{platform.upper()}] Окно авторизации закрыто до завершения входа.")
            return False

        current_res = None
        target_page = active_pages[0]
        _pump_wait(target_page, 0.05)
        active_pages = [p for p in reversed(context.pages) if not p.is_closed()]
        if not active_pages:
            continue
        target_page = active_pages[0]
        target_url = ""
        try:
            target_url = target_page.url or ""
        except Exception:
            target_url = ""

        if target_url.startswith("chrome-error://"):
            if not reported_net_error:
                reported_net_error = True
                err_hint = ""
                try:
                    body_txt = (target_page.inner_text("body") or "").strip()
                    m_err = re.search(r"ERR_[A-Z0-9_]+", body_txt)
                    if m_err:
                        err_hint = f" ({m_err.group(0)})"
                except Exception:
                    pass
                print(
                    f"[{platform.upper()}] Не удалось загрузить страницу входа{err_hint}. "
                    f"Если сервис недоступен в вашей сети, включите VPN и обновите страницу в открывшемся окне Chrome."
                )
            if streamer:
                streamer.update(
                    action=f"Нет соединения при входе в {platform.upper()} — проверьте VPN/сеть и обновите вкладку",
                    url=target_url
                )
            _pump_wait(target_page, check_interval)
            continue
        else:
            reported_net_error = False

        if streamer:
            streamer.process_interactions(target_page)
            if streamer.active_page != target_page:
                streamer.attach(target_page, context)
            streamer.update(action=f"Ожидание авторизации {platform.upper()}...", url=target_url)

        pages_explicit_login = set()
        for p in active_pages:
            fast_res = classify_auth_state(p, platform, use_llm=False)
            if fast_res and fast_res.is_logged_in:
                current_res = fast_res
                target_page = p
                break
            elif fast_res and fast_res.is_consent_required and not current_res:
                current_res = fast_res
                target_page = p
            elif fast_res and fast_res.status == AuthState.LOGIN_REQUIRED:
                pages_explicit_login.add(id(p))

        if current_res and current_res.is_logged_in:
            login_confirmed = True
            print("\n" + "" * 25)
            print(f"[{platform.upper()}] УСПЕШНАЯ АВТОРИЗАЦИЯ ОБНАРУЖЕНА И ПОДТВЕРЖДЕНА!")
            print(f"Детали: {current_res.details}")
            if current_res.user_info:
                print(f"Профиль: {current_res.user_info}")
            print(f"Сессия надежно сохранена в папку {os.path.basename(user_data_dir)}.")
            print("" * 25 + "\n")

            _save_auth_state_files()
            target_page.wait_for_timeout(2000)
            return True

        if current_res and current_res.is_consent_required:
            print(f"[Smart Auth] Обнаружен запрос подтверждения: {current_res.details}")
            if on_consent_auto_click and current_res.action_button:
                if time.time() - last_consent_click_time > 4.0:
                    btn_text = current_res.action_button
                    print(f"[Smart Auth] Автоматически нажимаем кнопку '{btn_text}' для подтверждения...")
                    clicked = False
                    for selector in [
                        f'button:has-text("{btn_text}")',
                        f'a:has-text("{btn_text}")',
                        f'input[value="{btn_text}"]',
                        f'[role="button"]:has-text("{btn_text}")'
                    ]:
                        btn = target_page.query_selector(selector)
                        if btn and btn.is_visible():
                            try:
                                btn.click()
                                clicked = True
                                last_consent_click_time = time.time()
                                break
                            except Exception:
                                pass
                    if clicked:
                        target_page.wait_for_timeout(2500)
                        continue

        now_t = time.time()
        if now_t - last_llm_check_time >= 4.0:
            for p in active_pages:
                p_url = getattr(p, "url", "") or ""
                if (
                    not p_url
                    or p_url == "about:blank"
                    or p_url.startswith("chrome-error://")
                    or id(p) in pages_explicit_login
                    or _is_external_oauth_or_login_url(p_url)
                ):
                    continue
                sig = p_url
                if last_llm_page_sig.get(id(p)) == sig and (now_t - last_llm_check_time < 12.0):
                    continue
                last_llm_check_time = now_t
                last_llm_page_sig[id(p)] = sig
                print(f"[Smart Auth] Проверка состояния страницы через нейросеть (URL: {p_url[:60]})...")
                llm_res = verify_auth_with_llm(p, platform)
                if llm_res and llm_res.is_logged_in:
                    login_confirmed = True
                    print("\n" + "" * 25)
                    print(f"[{platform.upper()}] УСПЕШНАЯ АВТОРИЗАЦИЯ ПОДТВЕРЖДЕНА НЕЙРОСЕТЬЮ!")
                    print(f"Детали: {llm_res.details}")
                    if llm_res.user_info:
                        print(f"Профиль: {llm_res.user_info}")
                    print(f"Сессия надежно сохранена в папку {os.path.basename(user_data_dir)}.")
                    print("" * 25 + "\n")
                    _save_auth_state_files()
                    p.wait_for_timeout(2000)
                    return True
                elif llm_res and llm_res.is_consent_required and on_consent_auto_click and llm_res.action_button:
                    btn_text = llm_res.action_button
                    print(f"[Smart Auth] Нейросеть обнаружила кнопку подтверждения '{btn_text}', нажимаем...")
                    for selector in [
                        f'button:has-text("{btn_text}")',
                        f'a:has-text("{btn_text}")',
                        f'input[value="{btn_text}"]',
                        f'[role="button"]:has-text("{btn_text}")'
                    ]:
                        btn = p.query_selector(selector)
                        if btn and btn.is_visible():
                            try:
                                btn.click()
                                last_consent_click_time = time.time()
                                break
                            except Exception:
                                pass

        if time.time() - last_log_time >= 10.0:
            elapsed = int(time.time() - start_time)
            print(f"[Smart Auth] Ожидание завершения авторизации ({elapsed}/{timeout} сек, URL: {target_page.url[:65]})...")
            last_log_time = time.time()

        _pump_wait(target_page, check_interval)

    print(f"\n [{platform.upper()}] Время ожидания авторизации ({timeout} сек) истекло.")
    return False
