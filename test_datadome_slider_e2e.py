"""
E2E-тренировка обхода DataDome-слайдера (SmartRecruiters / Miratech).

Сценарий: открываем вакансию в нативном профиле браузера (headed Chrome + stealth),
человекоподобно кликаем кнопку отклика, ждём фрейм челленджа geo.captcha-delivery.com
и прогоняем solve_datadome_slider (человек-подобный drag реальной мышью).

LLM не используется — это чистый браузерный тренировочный стенд.
Скриншоты этапов складываются в scratchpad для разбора инцидентов.
"""
import os
import sys
import time

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

from captcha_solver import find_datadome_challenge_frame, datadome_frame_state, solve_datadome_slider
from ats_action_skills import human_mouse_approach

TARGET_URL = "https://jobs.smartrecruiters.com/Miratech1/744000162837219-java-solution-architect-microservices-contact-centre"
PROFILE_DIR = os.path.abspath("./ats_browser_data")
SCREENSHOT_DIR = os.path.abspath("/Users/aleksandrlindemann/.lmstudio/scratchpads/34/datadome_e2e")


def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def find_apply_button(page):
    """Ищет кнопку отклика: 'I'm interested' (SmartRecruiters) / 'Apply'."""
    for text in ["I'm interested", "I am interested", "Apply now", "Apply"]:
        try:
            loc = page.get_by_role("button", name=text).first
            if loc and loc.is_visible(timeout=2000):
                return loc, text
        except Exception:
            pass
    try:
        loc = page.locator("button:has-text(\"interested\"), a:has-text(\"interested\")").first
        if loc and loc.is_visible(timeout=2000):
            return loc, "interested*"
    except Exception:
        pass
    return None, ""


def wait_for_datadome_frame(page, timeout_sec: float = 90.0):
    """Ждёт появления видимого DataDome-фрейма; параллельно логирует новые
    потенциально-челленджные iframe — DataDome может выдать челлендж с задержкой
    (например, при сабмите формы one-click)."""
    deadline = time.time() + timeout_sec
    seen_frames = set()
    while time.time() < deadline:
        frame = find_datadome_challenge_frame(page)
        if frame is not None:
            state, desc = datadome_frame_state(frame)
            log(f"DataDome frame найден: {desc} (state={state})")
            return frame, state, desc
        for f in page.frames:
            fu = (f.url or "").lower()
            if fu and fu not in seen_frames and not fu.startswith("about:"):
                seen_frames.add(fu)
                if any(k in fu for k in ("captcha", "datadome", "recaptcha", "hcaptcha", "cloudflare", "challenge")):
                    log(f"🔎 Новый потенциально-челленджный iframe: {fu[:120]}")
        page.wait_for_timeout(800)
    log("DataDome frame не появился за отведённое время")
    return None, "", ""


def run_test():
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    log("=" * 70)
    log("🏋️ E2E-ТРЕНИРОВКА DATADOME SLIDER (SmartRecruiters / Miratech)")
    log(f"URL: {TARGET_URL}")
    log(f"Профиль: {PROFILE_DIR}")
    log("=" * 70)

    with sync_playwright() as p:
        try:
            context = p.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                channel="chrome",
                headless=False,
                chromium_sandbox=True,
                viewport={"width": 1280, "height": 900},
                ignore_default_args=["--enable-automation"],
                args=["--test-type", "--disable-blink-features=AutomationControlled"],
            )
        except Exception as e:
            log(f"❌ Не удалось открыть профиль браузера: {e}")
            log("Возможно, профиль ats_browser_data уже открыт другим Chrome — закройте его и повторите.")
            return

        page = context.pages[0] if context.pages else context.new_page()
        Stealth().apply_stealth_sync(page)

        log("🔗 Переход на страницу вакансии...")
        try:
            page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=45000)
        except Exception as e_nav:
            log(f"⚠️ Ошибка навигации: {e_nav}")
        page.wait_for_timeout(3000)
        log(f"📄 Заголовок: {page.title()}")
        page.screenshot(path=os.path.join(SCREENSHOT_DIR, "01_page_loaded.png"))

        # Человеческая пауза «изучения страницы» — DataDome смотрит на поведение до клика
        log("🧍 Имитируем изучение страницы (скролл + пауза)...")
        page.mouse.move(640, 300, steps=10)
        page.wait_for_timeout(600)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(1200)
        page.mouse.wheel(0, -150)
        page.wait_for_timeout(800)

        apply_loc, apply_text = find_apply_button(page)
        if apply_loc is None:
            log("❌ Кнопка отклика не найдена — скриншот для разбора")
            page.screenshot(path=os.path.join(SCREENSHOT_DIR, "no_apply_button.png"))
            context.close()
            return
        log(f"🖱️ Найдена кнопка отклика: '{apply_text}' — кликаем с человеческим подъездом курсора")
        human_mouse_approach(page, apply_loc)
        apply_loc.click(timeout=5000)

        frame, state, desc = wait_for_datadome_frame(page)
        page.screenshot(path=os.path.join(SCREENSHOT_DIR, "02_after_apply_click.png"))

        if frame is None:
            log("✅ DataDome-челлендж не появился — либо проверка прошла сама, либо её нет")
            log(f"Текущий URL: {page.url}")
            context.close()
            return

        if state == "restricted":
            log("🚫 СРАЗУ стена «Доступ временно ограничен» — слайдер не показан (жёсткий бан?)")
            log("Скриншот для разбора сохранён.")
            context.close()
            return

        log("🏋️ Запускаем solve_datadome_slider (до 3 попыток человек-подобного drag)...")
        t0 = time.time()
        solved = solve_datadome_slider(page, max_attempts=3)
        duration = round(time.time() - t0, 1)
        page.wait_for_timeout(1500)
        page.screenshot(path=os.path.join(SCREENSHOT_DIR, "03_after_solve.png"))

        still_frame = find_datadome_challenge_frame(page)
        if still_frame is None:
            log(f"✅ УСПЕХ за {duration} сек — челлендж DataDome пройден, форма отклика открыта!")
        else:
            st, d = datadome_frame_state(still_frame)
            log(f"❌ Не удалось за {duration} сек — состояние фрейма: {st} ({d})")

        # Дадим пользователю посмотреть результат в окне браузера
        log("⏳ Браузер останется открытым 20 сек для визуального контроля (можно закрыть вручную)")
        page.wait_for_timeout(20000)
        context.close()


if __name__ == "__main__":
    run_test()