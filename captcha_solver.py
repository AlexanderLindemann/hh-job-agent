import time
import os
import subprocess

def notify_macos(title: str, text: str):
    """Показывает системное всплывающее уведомление в macOS."""
    try:
        script = f'display notification "{text}" with title "{title}" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False)
    except Exception:
        pass

def alert_sound():
    """Звуковой сигнал на macOS (системный звук или три бипа)."""
    try:
        os.system('osascript -e "beep 3" 2>/dev/null &')
    except Exception:
        pass

def is_any_captcha_on_page(page) -> tuple[bool, str]:
    """
    Проверяет, есть ли на странице активная капча:
    - SmartCaptcha (Яндекс)
    - Cloudflare Turnstile
    - Модальные окна с капчей
    - Блокирующие страницы (/blocked, /captcha)
    """
    try:
        # 1. Проверяем URL
        current_url = page.url.lower()
        if any(w in current_url for w in ["/blocked", "captcha", "/checkcaptcha"]):
            return True, f"URL блокировки: {current_url}"

        # 2. Проверяем iframe капчи
        for frame in page.frames:
            furl = frame.url.lower()
            if any(w in furl for w in ["smartcaptcha", "checkboxcaptcha", "turnstile", "captcha", "hcaptcha"]):
                try:
                    fe = frame.frame_element()
                    if fe and fe.is_visible():
                        return True, f"Активный фрейм капчи ({frame.name or furl[:40]})"
                except Exception:
                    pass

        # 3. Проверяем модальные окна
        modals = page.query_selector_all('.bloko-modal, [role="dialog"], .modal, div[class*="modal"]')
        for m in modals:
            try:
                if m.is_visible():
                    txt = m.inner_text().lower()
                    if any(w in txt for w in ["не робот", "капч", "smartcaptcha", "введите код", "символы с картинки", "подтвердите, что вы человек"]):
                        return True, "Модальное окно с капчей"
            except Exception:
                pass

        # 4. Проверяем известные CSS-селекторы капчи
        captcha_selectors = [
            ".smart-captcha",
            ".CheckboxCaptcha",
            "#smartcaptcha",
            "[data-qa*='captcha']",
            ".CheckboxCaptcha-Button",
            "div[class*='smart-captcha']",
            "iframe[src*='smartcaptcha']",
            "iframe[src*='captcha']"
        ]
        for sel in captcha_selectors:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return True, f"Виджет капчи ({sel})"

        # 5. Проверяем заголовок вкладки
        title = page.title().lower()
        if any(w in title for w in ["доступ ограничен", "вы не робот", "подтвердите", "проверка"]):
            return True, f"Заголовок страницы: {title}"

    except Exception:
        pass
    return False, ""

def attempt_solve_smart_captcha(page, attempt_num: int = 1) -> bool:
    """
    Пытается автоматически кликнуть чекбокс SmartCaptcha.
    Возвращает True, если капча исчезла / решилась.
    """
    print(f"🤖 [SmartCaptcha] Запуск попытки {attempt_num} автопрохождения...")

    clicked = False

    # 1. Ищем чекбокс во всех фреймах
    for frame in page.frames:
        try:
            checkbox = frame.query_selector(
                '.CheckboxCaptcha-Button, .smart-captcha-checkbox, input[type="checkbox"], #smartcaptcha, button[role="checkbox"], .CheckboxCaptcha-Anchor'
            )
            if checkbox and checkbox.is_visible():
                print(f"👉 [Попытка {attempt_num}] Найден чекбокс во фрейме {frame.name or 'default'}. Кликаем...")
                try:
                    checkbox.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                checkbox.click(timeout=3000)
                clicked = True
                break
        except Exception:
            pass

    # 2. Если во фреймах не нашли, ищем на основной странице
    if not clicked:
        try:
            cb_main = page.query_selector(
                '.smart-captcha-checkbox, .CheckboxCaptcha-Button, #smartcaptcha, [data-qa*="captcha-checkbox"]'
            )
            if cb_main and cb_main.is_visible():
                print(f"👉 [Попытка {attempt_num}] Найден чекбокс на главной странице. Кликаем...")
                cb_main.click(timeout=3000)
                clicked = True
        except Exception:
            pass

    # Ждем реакцию SmartCaptcha (2.5 - 3.5 сек)
    wait_time = 3.0 if attempt_num == 1 else 3.5
    page.wait_for_timeout(int(wait_time * 1000))

    # Проверяем, осталась ли капча
    has_cap, _ = is_any_captcha_on_page(page)
    if not has_cap:
        print(f"✅ [SmartCaptcha] Попытка {attempt_num} успешна! Капча пройдена.")
        return True

    print(f"⚠️ [SmartCaptcha] После попытки {attempt_num} капча все еще активна.")
    return False

def check_and_solve_captcha(page, context_msg: str = "") -> bool:
    """
    Основная логика работы с капчей:
    1. Проверяет наличие капчи. Если нет — сразу True.
    2. Попытка 1 автопрохождения (клик по чекбоксу). Если решилась -> True.
    3. Попытка 2 автопрохождения. Если решилась -> True.
    4. Если обе попытки не увенчались успехом:
       - Подает громкий звуковой сигнал (beep 3).
       - Показывает нативное всплывающее уведомление в macOS.
       - Останавливает скрипт и ожидает решения пользователем в браузере (до 5 минут).
    5. После ручного решения пользователем автоматически продолжает работу!
    """
    has_cap, reason = is_any_captcha_on_page(page)
    if not has_cap:
        return True

    print("\n" + "🛑 " * 28)
    print("🚨 ОБНАРУЖЕНА КАПЧА!")
    print(f"📌 Причина: {reason}")
    if context_msg:
        print(f"ℹ️ Контекст: {context_msg}")
    print("🤖 Запускаем автоматические попытки прохождения...")
    print("🛑 " * 28 + "\n")

    # Попытка 1
    if attempt_solve_smart_captcha(page, attempt_num=1):
        page.wait_for_timeout(1500)
        return True

    page.wait_for_timeout(1000)

    # Попытка 2
    if attempt_solve_smart_captcha(page, attempt_num=2):
        page.wait_for_timeout(1500)
        return True

    # Обе попытки исчерпаны — зовем пользователя
    alert_sound()
    notify_macos(
        "🚨 ТРЕБУЕТСЯ ПОМОЩЬ С КАПЧЕЙ!",
        "Автопопытки исчерпаны. Пожалуйста, решите капчу в открытом окне Chrome!"
    )

    print("\n" + "⚠️ " * 28)
    print("🚨 ДВЕ АВТОПОПЫТКИ НЕ СРАБОТАЛИ (появились картинки / сложная проверка)!")
    print("👉 Пожалуйста, перейдите в открытое окно Chrome и решите капчу вручную!")
    print("⏳ Агент ПОЛНОСТЬЮ ПРИОСТАНОВЛЕН и ждет вас (до 5 минут)...")
    print("⚠️ " * 28 + "\n")

    start_wait = time.time()
    while True:
        has_cap, _ = is_any_captcha_on_page(page)
        if not has_cap:
            print("\n🎉 КАПЧА УСПЕШНО РЕШЕНА ВРУЧНУЮ! Продолжаем процесс отклика...\n")
            page.wait_for_timeout(1500)
            return True

        if time.time() - start_wait > 300:
            print("❌ Ожидание решения капчи превысило 5 минут. Прерываем отклик.")
            return False

        time.sleep(2)

if __name__ == "__main__":
    print("Скрипт captcha_solver готов к использованию.")
