import time
import os
import sys
import select
import subprocess

_last_notification_time = 0.0
_last_notification_text = ""
_last_alert_sound_time = 0.0

def notify_macos(title: str, text: str, min_interval_sec: float = 25.0):
    """Показывает системное всплывающее уведомление (macOS / Linux) с защитой от спама."""
    global _last_notification_time, _last_notification_text
    now = time.time()
    if (now - _last_notification_time) < min_interval_sec:
        return
    _last_notification_time = now
    _last_notification_text = text
    try:
        if sys.platform == "darwin":
            safe_text = str(text).replace('"', '\\"')
            safe_title = str(title).replace('"', '\\"')
            script = f'display notification "{safe_text}" with title "{safe_title}"'
            subprocess.run(["osascript", "-e", script], check=False)
        elif sys.platform.startswith("linux"):
            subprocess.run(["notify-send", str(title), str(text)], check=False)
    except Exception:
        pass

def alert_sound(min_interval_sec: float = 15.0):
    """Звуковой сигнал (macOS / Windows / терминал) с защитой от частого повтора."""
    global _last_alert_sound_time
    now = time.time()
    if (now - _last_alert_sound_time) < min_interval_sec:
        return
    _last_alert_sound_time = now
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["osascript", "-e", "beep 2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif sys.platform == "win32":
            import winsound
            winsound.MessageBeep()
        else:
            print("\a", end="", flush=True)
    except Exception:
        pass

import re

def is_vacancy_response_container(element) -> bool:
    """Проверяет, является ли элемент формой отклика HH или модальным окном подачи резюме (НЕ капчей)."""
    try:
        is_resp = element.evaluate("""el => {
            const txt = (el.innerText || '').toLowerCase();
            // Если внутри есть явные признаки капчи — это НЕ форма отклика!
            if (txt.includes('пройдите капчу') || txt.includes('текст с картинки') || 
                txt.includes('введите код') || txt.includes('введите символы') ||
                txt.includes('not a robot') || txt.includes('enter the characters')) {
                return false;
            }
            if (el.querySelector('[data-qa*="captcha"]') || el.querySelector('input[placeholder*="картинк" i]')) {
                return false;
            }

            if (el.closest('[data-qa*="vacancy-response"]') || 
                el.closest('[data-qa*="response-popup"]') ||
                (el.closest('[data-qa="modal-container"]') && (el.querySelector('[data-qa*="vacancy-response"]') || el.querySelector('textarea') || el.querySelector('[data-qa*="resume"]'))) ||
                (el.closest('.bloko-modal') && (el.querySelector('[data-qa*="vacancy-response"]') || el.querySelector('textarea') || el.querySelector('[data-qa*="resume"]'))) ||
                el.querySelector('[data-qa*="vacancy-response"]') ||
                el.querySelector('[data-qa*="response-letter"]') ||
                el.querySelector('[data-qa*="resume"]') ||
                el.querySelector('textarea[name*="message"]') ||
                el.querySelector('textarea[data-qa*="letter"]') ||
                el.querySelector('form[data-qa*="response"]')) {
                return true;
            }
            return false;
        }""")
        return bool(is_resp)
    except Exception:
        return False

def is_text_image_captcha_active(page) -> tuple[bool, str]:
    """
    Определяет, появилось ли на странице окно ввода текста/слов с картинки (текстовая капча):
    - HeadHunter модалка 'Пройдите капчу' / 'Чтобы подтвердить, что вы не робот, введите текст с картинки:'
    - Поле ввода с placeholder / label 'Текст с картинки'
    - Селекторы [data-qa*='captcha-input'], [data-qa*='captcha-image']
    - Yandex SmartCaptcha (.AdvancedCaptcha, .Textinput-Control, ввод двух слов)
    - Проверяет как основной DOM, так и вложенные фреймы.
    Обязательно проверяет наличие видимого поля ввода, чтобы исключить ложные срабатывания.
    """
    if not page:
        return False, ""
    try:
        if page.is_closed():
            return False, ""
    except Exception:
        return False, ""

    try:
        # 1. Быстрая структурная проверка через find_text_captcha_elements
        ctx, inp, btn = find_text_captcha_elements(page)
        if inp:
            try:
                if inp.is_visible():
                    return True, "HeadHunter текстовая капча (ввод двух слов с картинки)"
            except Exception:
                pass

        # 2. Проверка через evaluate на странице (overlay + inputs + AdvancedCaptcha)
        res = page.evaluate("""() => {
            // Проверяем наличие .AdvancedCaptcha (SmartCaptcha челлендж со словами)
            const adv = document.querySelector('.AdvancedCaptcha, .smart-captcha-popup, div[class*="AdvancedCaptcha" i]');
            if (adv && (adv.offsetWidth > 40 || adv.offsetHeight > 40)) {
                const inp = adv.querySelector('input');
                if (inp && (inp.offsetWidth > 0 || inp.offsetHeight > 0)) {
                    return {active: true, desc: 'SmartCaptcha челлендж (ввод двух слов с картинки)'};
                }
            }

            // 1. Проверяем наличие активного поля ввода капчи
            const inputs = Array.from(document.querySelectorAll('input[type="text"], input:not([type])'));
            let hasCaptchaInput = false;
            let inputDesc = '';
            for (const inp of inputs) {
                const ph = (inp.getAttribute('placeholder') || '').toLowerCase();
                const aria = (inp.getAttribute('aria-label') || '').toLowerCase();
                const name = (inp.getAttribute('name') || '').toLowerCase();
                const dqa = (inp.getAttribute('data-qa') || '').toLowerCase();
                const cls = (inp.getAttribute('class') || '').toLowerCase();
                if (ph.includes('картинк') || aria.includes('картинк') || dqa.includes('captcha-input') || cls.includes('textinput-control') || (name.includes('captcha') && !name.includes('token'))) {
                    if (inp.offsetWidth > 0 || inp.offsetHeight > 0) {
                        hasCaptchaInput = true;
                        inputDesc = 'Поле ввода текста с картинки (капча)';
                        break;
                    }
                }
            }

            // 2. Проверяем модальные окна и оверлеи с текстом 'Пройдите капчу'
            const overlays = Array.from(document.querySelectorAll('[data-qa="modal-overlay"], [class*="magritte-modal"], [role="dialog"], .bloko-modal, .smart-captcha-popup, div'));
            for (const el of overlays) {
                if (el.offsetWidth > 120 && el.offsetHeight > 80) {
                    const txt = (el.innerText || '').toLowerCase();
                    if (txt.includes('пройдите капчу') || (txt.includes('текст с картинки') && (txt.includes('робот') || txt.includes('введите')))) {
                        const hasInp = Boolean(el.querySelector('input'));
                        if (hasInp) {
                            return {active: true, desc: 'HeadHunter текстовая капча (ввод двух слов с картинки)'};
                        }
                    }
                }
            }

            // 3. Если есть активное поле ввода капчи, проверяем также наличие картинки капчи
            if (hasCaptchaInput) {
                const imgs = Array.from(document.querySelectorAll('img[src*="captcha" i], img[src*="checkcaptcha" i], [data-qa*="captcha-image"], .AdvancedCaptcha-Image, .Captcha-Image, canvas'));
                for (const img of imgs) {
                    if (img.offsetWidth > 30 && img.offsetHeight > 15) {
                        return {active: true, desc: inputDesc || 'Текстовая капча с картинкой'};
                    }
                }
                return {active: true, desc: inputDesc};
            }

            return {active: false, desc: ''};
        }""")
        if res and res.get("active"):
            return True, res.get("desc", "Текстовая капча (ввод двух слов с картинки)")

        # 3. Проверяем фреймы на наличие текстовой капчи
        for frame in page.frames:
            try:
                furl = frame.url.lower()
                if any(w in furl for w in ["smartcaptcha", "checkboxcaptcha", "captcha", "checkcaptcha"]):
                    fe = frame.frame_element()
                    if not fe or not fe.is_visible():
                        continue
                    inp = frame.query_selector('input[data-qa*="captcha-input"], .Textinput-Control, input[type="text"], input:not([type])')
                    if inp and inp.is_visible():
                        img = frame.query_selector('.AdvancedCaptcha-Image, .Captcha-Image, img[src*="captcha" i], canvas')
                        if img and img.is_visible():
                            return True, f"Текстовая капча во фрейме {frame.name or furl[:30]}"
            except Exception:
                pass

    except Exception:
        pass
    return False, ""

def is_interactive_image_captcha_active(page) -> tuple[bool, str]:
    """
    Определяет, появилось ли на странице интерактивное задание с выбором картинок
    (гидранты, пешеходные переходы, светофоры, велосипеды, автобусы и т.д.):
    - Google reCAPTCHA v2 (iframe bframe, #rc-imageselect, prompt text)
    - hCaptcha (iframe hcaptcha challenge, .challenge-container, prompt-text)
    - Cloudflare interactive challenge
    ВНИМАНИЕ: Если на странице есть текстовое поле ввода (два слова с картинки),
    это НЕ интерактивный выбор картинок!
    """
    try:
        # Если обнаружена текстовая капча (ввод слов с картинки), это НЕ интерактивный выбор картинок
        is_txt, _ = is_text_image_captcha_active(page)
        if is_txt:
            return False, ""
    except Exception:
        pass

    try:
        # 1. Проверяем фреймы интерактивного задания (reCAPTCHA bframe, hCaptcha challenge)
        for frame in page.frames:
            try:
                furl = frame.url.lower()
                # Google reCAPTCHA bframe (окно с выбором картинок)
                if "recaptcha" in furl and ("bframe" in furl or "challenge" in furl):
                    fe = frame.frame_element()
                    if fe and fe.is_visible():
                        box = fe.bounding_box()
                        if box and box['width'] > 120 and box['height'] > 120:
                            try:
                                ftext = frame.inner_text("body").lower()
                                return True, f"Google reCAPTCHA (картинки): {ftext[:60].replace(chr(10), ' ')}"
                            except Exception:
                                return True, "Google reCAPTCHA (окно с выбором картинок)"

                # hCaptcha challenge
                if "hcaptcha" in furl and "challenge" in furl:
                    fe = frame.frame_element()
                    if fe and fe.is_visible():
                        box = fe.bounding_box()
                        if box and box['width'] > 120 and box['height'] > 120:
                            try:
                                ftext = frame.inner_text("body").lower()
                                return True, f"hCaptcha (картинки): {ftext[:60].replace(chr(10), ' ')}"
                            except Exception:
                                return True, "hCaptcha (окно с выбором картинок)"
            except Exception:
                pass

        # 2. Селекторы фреймов и контейнеров капчи с картинками на основной странице
        img_selectors = [
            'iframe[src*="bframe"]',
            'iframe[title*="recaptcha challenge" i]',
            'iframe[title*="hcaptcha challenge" i]',
            'iframe[src*="hcaptcha.com/challenge"]',
            '#rc-imageselect',
            '.rc-imageselect-instructions',
            '.rc-imageselect-table'
        ]
        for sel in img_selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    box = el.bounding_box()
                    if box and box['width'] > 80 and box['height'] > 80:
                        return True, f"Виджет выбора картинок капчи ({sel})"
            except Exception:
                pass

        # 3. Анализ элементов капчи с явными инструкциями задания картинок
        # ВНИМАНИЕ: Проверяем ТОЛЬКО специализированные капча-контейнеры (НЕ обычные модалки вакансий)
        captcha_challenge_instruction = re.compile(
            r'(выберите\s+все\s+(изображен|квадрат|картинк|фото)|'
            r'нажмите\s+на\s+все\s+(изображен|квадрат|картинк|фото)|'
            r'отметьте\s+все\s+(изображен|квадрат|картинк|фото)|'
            r'select\s+all\s+(squares|images|photos)|'
            r'click\s+each\s+image)',
            re.IGNORECASE
        )

        challenge_containers = page.query_selector_all(
            'div[class*="captcha" i], div[id*="captcha" i], .smart-captcha-popup, '
            'div[class*="challenge" i], div[id*="challenge" i]'
        )
        for c in challenge_containers:
            try:
                if not c.is_visible():
                    continue
                if is_vacancy_response_container(c):
                    continue
                box = c.bounding_box()
                if not box or box['width'] < 100 or box['height'] < 100:
                    continue
                txt = c.inner_text()
                m_match = captcha_challenge_instruction.search(txt)
                if m_match:
                    return True, f"Задание с картинками: '{m_match.group(0)}'"
            except Exception:
                pass

    except Exception:
        pass

    return False, ""

def is_any_captcha_on_page(page) -> tuple[bool, str]:
    """
    Проверяет, есть ли на странице активная капча или проверка на робота:
    - Текстовая капча (ввод двух слов / символов с картинки)
    - SmartCaptcha (Яндекс)
    - Cloudflare Turnstile
    - Google reCAPTCHA (чекбокс или выбор картинок)
    - hCaptcha
    - Модальные окна с капчей / проверкой "Я не робот"
    - Блокирующие страницы (/blocked, /captcha)
    """
    try:
        # Сначала проверяем текстовую капчу (ввод слов с картинки)
        is_txt, txt_desc = is_text_image_captcha_active(page)
        if is_txt:
            return True, f"Текстовая капча ({txt_desc})"

        # Затем интерактивные картинки
        is_img, img_desc = is_interactive_image_captcha_active(page)
        if is_img:
            return True, f"Интерактивная капча с картинками ({img_desc})"

        # 1. Проверяем специализированные URL блокировки (/blocked, /checkcaptcha, /account/captcha)
        current_url = page.url.lower()
        if any(w in current_url for w in ["/blocked", "/checkcaptcha", "/account/captcha"]):
            is_job = page.query_selector('.vacancy-description, [data-qa="vacancy-description"], .vacancy-title, [data-qa="vacancy-title"]')
            if not is_job:
                is_vis_blocked, v_desc = verify_page_blocked_with_vision(page)
                if is_vis_blocked:
                    return True, f"URL блокировки ({v_desc or current_url})"

        # 2. Проверяем iframe капчи
        for frame in page.frames:
            furl = frame.url.lower()
            if any(w in furl for w in ["smartcaptcha", "checkboxcaptcha", "turnstile", "captcha", "hcaptcha", "recaptcha", "cloudflare"]):
                try:
                    fe = frame.frame_element()
                    if not fe or not fe.is_visible():
                        continue

                    # Проверяем, не является ли это невидимым бейджем reCAPTCHA v3 / invisible
                    is_invisible_badge = fe.evaluate("""el => {
                        if (el.closest('.grecaptcha-badge') || el.classList.contains('grecaptcha-badge')) return true;
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 1 || rect.height <= 1) return true;
                        const style = window.getComputedStyle(el);
                        if (style.visibility === 'hidden' || style.opacity === '0') return true;
                        return false;
                    }""")
                    if is_invisible_badge:
                        continue

                    # Проверяем, не решена ли уже капча reCAPTCHA (галочка уже стоит)
                    if "recaptcha" in furl:
                        is_solved_rc = frame.evaluate("""() => {
                            const anchor = document.querySelector('#recaptcha-anchor, .recaptcha-checkbox');
                            if (anchor && (anchor.getAttribute('aria-checked') === 'true' || anchor.classList.contains('recaptcha-checkbox-checked'))) return true;
                            const resp = document.querySelector('[name="g-recaptcha-response"]');
                            if (resp && resp.value && resp.value.length > 10) return true;
                            return false;
                        }""")
                        if is_solved_rc:
                            continue

                    # Проверяем, не решена ли уже Cloudflare Turnstile
                    if "turnstile" in furl or "cloudflare" in furl:
                        is_solved_cf = page.evaluate("""() => {
                            const resp = document.querySelector('[name="cf-turnstile-response"]');
                            return Boolean(resp && resp.value && resp.value.length > 10);
                        }""")
                        if is_solved_cf:
                            continue

                    # Проверяем, не решена ли SmartCaptcha
                    if "smartcaptcha" in furl or "checkboxcaptcha" in furl:
                        is_solved_sc = frame.evaluate("""() => {
                            const btn = document.querySelector('.CheckboxCaptcha-Button');
                            return Boolean(btn && btn.classList.contains('CheckboxCaptcha-Button_checked'));
                        }""")
                        if is_solved_sc:
                            continue

                    return True, f"Активный фрейм капчи ({frame.name or furl[:40]})"
                except Exception:
                    pass

        # 3. Проверяем модальные окна
        modals = page.query_selector_all('.bloko-modal, [role="dialog"], .modal, div[class*="modal"]')
        for m in modals:
            try:
                if m.is_visible():
                    # Пропускаем модальные окна отклика на вакансию HH и подачи резюме
                    if is_vacancy_response_container(m):
                        continue
                    txt = m.inner_text().lower()
                    if any(w in txt for w in ["не робот", "smartcaptcha", "recaptcha", "turnstile", "введите код с картинки", "символы с картинки", "подтвердите, что вы человек", "not a robot"]):
                        # Gotcha: текст 'I am not a robot' остаётся в модалке и после успешного клика.
                        # Структурно проверяем состояние чекбокса — если галочка уже отмечена, капча не активна.
                        cb_checked, _ = is_robot_verification_checkbox_checked(m)
                        if cb_checked:
                            continue
                        return True, "Модальное окно с капчей / проверкой человека"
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
            "iframe[src*='turnstile']",
            "iframe[src*='cloudflare']",
            ".cf-turnstile",
            ".g-recaptcha"
        ]
        for sel in captcha_selectors:
            el = page.query_selector(sel)
            if el and el.is_visible():
                # Проверяем, не решена ли уже эта капча
                try:
                    is_already_solved = el.evaluate("""el => {
                        if (el.classList.contains('CheckboxCaptcha-Button_checked')) return true;
                        if (el.querySelector('.CheckboxCaptcha-Button_checked')) return true;
                        if (el.getAttribute('aria-checked') === 'true') return true;
                        const resp = document.querySelector('[name="g-recaptcha-response"], [name="cf-turnstile-response"], [name="smart-token"]');
                        if (resp && resp.value && resp.value.length > 10) return true;
                        return false;
                    }""")
                    if is_already_solved:
                        continue
                except Exception:
                    pass
                return True, f"Виджет капчи ({sel})"

        # Отдельная строгая проверка iframe reCAPTCHA (исключаем невидимые бейджи ar=1 и скрытые bframe)
        rc_active = page.evaluate("""() => {
            const iframes = Array.from(document.querySelectorAll('iframe[src*="recaptcha"], iframe[src*="hcaptcha"]'));
            for (const ifr of iframes) {
                const src = (ifr.getAttribute('src') || '').toLowerCase();
                if (src.includes('ar=1') || ifr.closest('.grecaptcha-badge')) continue;
                if (src.includes('bframe')) {
                    const p = ifr.parentElement;
                    if (p) {
                        const style = window.getComputedStyle(p);
                        if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity) < 0.2) continue;
                    }
                    const rect = ifr.getBoundingClientRect();
                    if (rect.width > 200 && rect.height > 200) {
                        return {active: true, desc: 'Активный интерактивный челлендж (bframe)'};
                    }
                    continue;
                }
                try {
                    if (ifr.checkVisibility && ifr.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
                        const rect = ifr.getBoundingClientRect();
                        if (rect.width > 100 && rect.height > 40) {
                            return {active: true, desc: 'Видимый чекбокс капчи'};
                        }
                    }
                } catch(e) {}
            }
            return {active: false, desc: ''};
        }""")
        if rc_active and rc_active.get("active"):
            return True, f"Виджет капчи ({rc_active.get('desc')})"

        # 5. Проверка специализированных URL блокировок через компьютерное зрение Qwen2.5-VL
        # (Полный отказ от ненадежных подстрочных эвристик и списков ключевых слов в заголовках!)
        current_url = page.url.lower()
        if any(w in current_url for w in ["/blocked", "/checkcaptcha", "/account/captcha"]):
            is_job = page.query_selector('.vacancy-description, [data-qa="vacancy-description"], .vacancy-title, [data-qa="vacancy-title"]')
            if not is_job:
                is_vis_blocked, v_desc = verify_page_blocked_with_vision(page)
                if is_vis_blocked:
                    return True, f"Блокирующий экран ({v_desc or current_url})"

    except Exception:
        pass
    return False, ""

# ==================== DataDome slider (geo.captcha-delivery.com) ====================
# SmartRecruiters (и десятки других ATS) при подаче отклика ставит перед собой DataDome:
# вместо классической капчи «Я не робот» он показывает слайдер — ручку, которую нужно
# протянуть влево→вправо (иногда в целещую клетку sliderTarget). Клик по «чекбоксу»
# здесь бесполезен и вреден: в фрейме нет видимой галочки, а JS-клик по скрытому
# элементу — прямой бот-сигнал, после которого сайт отвечает стеной «Доступ временно
# ограничен» (restricted). Поэтому слайдер решается ОДНИМ человеком-подобным drag
# реальными мышинными событиями (page.mouse → CDP Input): динамику жестов записывает
# сам скрипт DataDome и собирает свой проверочный запрос — мы ничего не подделываем.

DATADOME_SLIDER_HANDLE_SEL = "#captcha__element div.slider"
DATADOME_SLIDER_TARGET_SEL = "#captcha__element div.sliderTarget"
DATADOME_PASSED_SEL = "#analyticsCaptchaPassed[data-analytics-captcha-passed='true']"

def find_datadome_challenge_frame(page):
    """Возвращает активный фрейм челленджа DataDome (geo/ct.captcha-delivery.com) или None."""
    try:
        for frame in page.frames:
            furl = (frame.url or "").lower()
            if "captcha-delivery.com" in furl:
                try:
                    fe = frame.frame_element()
                    if fe and fe.is_visible():
                        return frame
                except Exception:
                    return frame
    except Exception:
        pass
    return None

def datadome_frame_state(frame) -> tuple[str, str]:
    """
    Состояние внутри DataDome-фрейма:
    - 'passed' — проверка уже принята;
    - 'restricted' — стена «Доступ временно ограничен» (повторный drag не поможет);
    - 'slider' — виден слайдер с ручкой для протягивания;
    - 'interstitial' — невидимая.device-проверка (без ввода пользователя, решается сама);
    - 'unknown'.
    """
    try:
        passed = frame.evaluate(
            """() => Boolean(document.querySelector(%s))""" % repr(DATADOME_PASSED_SEL)
        )
        if passed:
            return "passed", "DataDome: проверка уже принята"
        body_txt = ""
        try:
            body_txt = frame.evaluate("() => document.body ? document.body.innerText : ''") or ""
        except Exception:
            pass
        low = body_txt.lower()
        if ("restricted" in low) or ("ограничен" in low):
            return "restricted", f"DataDome: доступ временно ограничен ({body_txt.strip()[:60]})"
        handle = frame.query_selector(DATADOME_SLIDER_HANDLE_SEL)
        if handle:
            return "slider", "DataDome: слайдер (протянуть ручку влево→вправо)"
        if "interstitial" in (frame.url or "").lower():
            return "interstitial", "DataDome: невидимая device-проверка (авто)"
        return "unknown", "DataDome: фрейм челленджа (тип не распознан)"
    except Exception:
        return "unknown", "DataDome: ошибка определения состояния фрейма"

def solve_datadome_slider(page, max_attempts: int = 3) -> bool:
    """
    Человекоподобное решение DataDome-слайдера:
    1. Измеряем ручку (#captcha__element div.slider) и цель (#captcha__element div.sliderTarget);
       если цели нет — тянем к правому краю фрейма (классический slide-to-right).
    2. Курсор подъезжает к ручке с расстояния, жмётся в случайной точке внутри ручки.
    3. Drag с человеческой кривой: ускорение→замедление (ease-out), микро-дрожание по Y,
       пауза в середине, мини-овершут и поправка назад — всё реальными событиями page.mouse.
    4. Ждём вердикт: фрейм исчезает (редирект) или появляется 'passed'.
    'restricted'-стену не ретраим — сразу отдаём человеку.
    """
    import random as _rnd

    for attempt in range(1, max_attempts + 1):
        frame = find_datadome_challenge_frame(page)
        if frame is None:
            print(f"✅ [DataDome] Фрейм челленджа исчез до попытки {attempt} — проверка пройдена")
            page.wait_for_timeout(800)
            return True
        state, desc = datadome_frame_state(frame)
        if state == "passed":
            print(f"✅ [DataDome] Проверка уже принята ({desc})")
            page.wait_for_timeout(800)
            return True
        if state == "restricted":
            print(f"🚫 [DataDome] {desc} — повторные попытки бесполезны")
            return False
        if state != "slider":
            print(f"ℹ️ [DataDome] Попытка {attempt}: слайдер не найден (состояние: {state})")
            return False

        try:
            hbox = frame.locator(DATADOME_SLIDER_HANDLE_SEL).first.bounding_box(timeout=3000)
        except Exception:
            hbox = None
        if not hbox or hbox.get("width", 0) <= 0:
            print(f"⚠️ [DataDome] Попытка {attempt}: не удалось измерить ручку слайдера")
            page.wait_for_timeout(1000)
            continue

        # Цель перетаскивания: sliderTarget, иначе — правый край фрейма
        travel = None
        try:
            tbox = frame.locator(DATADOME_SLIDER_TARGET_SEL).first.bounding_box(timeout=1500)
            if tbox and tbox.get("width", 0) > 0:
                travel = (tbox["x"] + tbox["width"] / 2.0) - (hbox["x"] + hbox["width"] / 2.0)
        except Exception:
            pass
        if travel is None:
            try:
                fe = frame.frame_element()
                fbox = fe.bounding_box() if fe else None
                if fbox:
                    travel = fbox["x"] + fbox["width"] - 30.0 - (hbox["x"] + hbox["width"] / 2.0)
            except Exception:
                pass
        if not travel or travel <= 20:
            travel = 250.0  # Фолбэк: обычный slide вправо

        # Случайная точка захвата внутри ручки (не всегда центр) и подъезд с расстояния
        grab_x = hbox["x"] + hbox["width"] * (0.35 + _rnd.random() * 0.3)
        grab_y = hbox["y"] + hbox["height"] * (0.3 + _rnd.random() * 0.4)
        origin_x = grab_x - (80 + _rnd.random() * 160)
        origin_y = grab_y + (_rnd.random() * 2 - 1) * (30 + _rnd.random() * 70)
        drop_x = grab_x + travel
        drop_y = grab_y + (_rnd.random() - 0.5) * 6

        print(f"🖱️ [DataDome] Попытка {attempt}: ручка ({hbox['x']:.0f},{hbox['y']:.0f}), путь {travel:.0f}px")
        try:
            page.mouse.move(origin_x, origin_y, steps=14)
            page.wait_for_timeout(int(80 + _rnd.random() * 160))
            page.mouse.move(grab_x, grab_y, steps=10)
            page.wait_for_timeout(int(60 + _rnd.random() * 140))
            page.mouse.down()
            page.wait_for_timeout(int(120 + _rnd.random() * 200))

            n_steps = max(18, int(travel / 8))
            paused = False
            for i in range(1, n_steps + 1):
                t = i / n_steps
                eased = 1 - (1 - t) ** 2  # ускорение → замедление, как у руки
                cur_x = grab_x + travel * eased
                cur_y = grab_y + (drop_y - grab_y) * eased + (_rnd.random() - 0.5) * 5
                page.mouse.move(cur_x, cur_y, steps=2)
                if not paused and t > 0.45 + _rnd.random() * 0.15:
                    page.wait_for_timeout(int(60 + _rnd.random() * 180))  # микро-пауза в середине
                    paused = True
                page.wait_for_timeout(int(8 + _rnd.random() * 22))

            # Мини-овершут и поправка назад — рука людей всегда чуть «доезжает» и corrections
            page.mouse.move(drop_x + 6 + _rnd.random() * 10, drop_y, steps=3)
            page.wait_for_timeout(int(60 + _rnd.random() * 120))
            page.mouse.move(drop_x, drop_y + (_rnd.random() - 0.5) * 3, steps=3)
            page.wait_for_timeout(int(100 + _rnd.random() * 250))
            page.mouse.up()
        except Exception as e_drag:
            print(f"⚠️ [DataDome] Ошибка drag: {e_drag}")
            try:
                page.mouse.up()
            except Exception:
                pass
            page.wait_for_timeout(800)
            continue

        # Ждём вердикт (до 6 сек): фрейм исчезает после редиректа или показывает 'passed'
        deadline = time.time() + 6
        while time.time() < deadline:
            page.wait_for_timeout(500)
            new_frame = find_datadome_challenge_frame(page)
            if new_frame is None:
                print(f"✅ [DataDome] Слайдер принят с попытки {attempt} — фрейм челленджа исчез")
                page.wait_for_timeout(1000)
                return True
            st, d = datadome_frame_state(new_frame)
            if st == "passed":
                print(f"✅ [DataDome] Слайдер принят с попытки {attempt} ({d})")
                page.wait_for_timeout(1000)
                return True
            if st == "restricted":
                print(f"🚫 [DataDome] {d} — сессия ограничена, нужен человек")
                return False
        print(f"⚠️ [DataDome] Попытка {attempt}: вердикт не пришёл за 6 сек")

    return False

def is_robot_verification_checkbox_checked(page) -> tuple[bool, str]:
    """
    Структурная проверка состояния чекбокса 'Я не робот' / 'I am human':
    ищет видимый чекбокс (input[type=checkbox] / [role=checkbox] / кастомная обёртка с label-меткой),
    чей label/aria матчит робот-паттерн, и возвращает (отмечен_ли, описание_виджета).
    Принимает Page или ElementHandle (модалка/контейнер). Чинит gotcha текстового детектора модалки:
    после успешного клика текст 'I am not a robot' остаётся, а галочка уже отмечена.
    """
    robot_pattern = re.compile(
        r'(я\s+не\s+робот|не\s+робот|not\s+a\s+robot|i\'m\s+not\s+a\s+robot|подтвердите.*человек|я\s+человек|i\s+am\s+human)',
        re.IGNORECASE
    )

    def _robot_label_text(el, ctx) -> str:
        parts = []
        aria = el.get_attribute("aria-label") or ""
        if aria.strip():
            parts.append(aria.strip())
        for_id = el.get_attribute("id")
        if for_id:
            try:
                lbl = ctx.query_selector(f'label[for="{for_id}"]')
                if lbl:
                    parts.append(lbl.inner_text().strip())
            except Exception:
                pass
        try:
            wrap_txt = el.evaluate("""el => {
                const l = el.closest('label');
                if (l) return l.innerText || '';
                const p = el.parentElement;
                const pl = p ? p.querySelector('label') : null;
                return pl ? (pl.innerText || '') : '';
            }""")
            if wrap_txt and wrap_txt.strip():
                parts.append(wrap_txt.strip())
        except Exception:
            pass
        return " ".join(parts)

    def _is_robot_label(txt: str) -> bool:
        return bool(txt) and len(txt) <= 80 and bool(robot_pattern.search(txt))

    contexts = []
    if hasattr(page, "frames"):
        contexts = [page] + [f for f in page.frames if f != page.main_frame]
    else:
        contexts = [page]

    for ctx in contexts:
        try:
            # 1. Нативные input[type=checkbox] и [role=checkbox] с робот-меткой
            for sel in ('input[type="checkbox"]', '[role="checkbox"]'):
                try:
                    cbs = ctx.query_selector_all(sel)
                except Exception:
                    cbs = []
                for cb in cbs:
                    try:
                        if not cb.is_visible():
                            continue
                        lbl_txt = _robot_label_text(cb, ctx)
                        if not _is_robot_label(lbl_txt):
                            continue
                        aria_checked = (cb.get_attribute("aria-checked") or "").lower()
                        cls = (cb.get_attribute("class") or "").lower()
                        is_checked = aria_checked == "true" or "checked" in cls
                        if not is_checked and sel.startswith("input"):
                            try:
                                is_checked = cb.is_checked()
                            except Exception:
                                pass
                        if is_checked:
                            return True, f"Чекбокс 'Я не робот' отмечен ({lbl_txt[:30]})"
                    except Exception:
                        pass

            # 2. Кастомные обёртки (label/div) с робот-меткой и внутренним чекбоксом или aria-checked
            try:
                wrappers = ctx.query_selector_all('label, div[class*="captcha" i], div[class*="robot" i], div[class*="checkbox" i], span[class*="checkbox" i]')
            except Exception:
                wrappers = []
            for w in wrappers:
                try:
                    if not w.is_visible():
                        continue
                    txt = (w.inner_text() or "").strip()
                    aria = w.get_attribute("aria-label") or ""
                    combined = f"{txt} {aria}".strip()
                    if not _is_robot_label(combined):
                        continue
                    inner_cb = w.query_selector('input[type="checkbox"]')
                    if inner_cb:
                        try:
                            if inner_cb.is_checked():
                                return True, f"Чекбокс 'Я не робот' отмечен ({combined[:30]})"
                        except Exception:
                            pass
                    if (w.get_attribute("aria-checked") or "").lower() == "true":
                        return True, f"Чекбокс 'Я не робот' отмечен ({combined[:30]})"
                    if "checked" in (w.get_attribute("class") or "").lower():
                        return True, f"Чекбокс 'Я не робот' отмечен ({combined[:30]})"
                except Exception:
                    pass
        except Exception:
            pass
    return False, ""

# Структурный JS-сигнал: контейнер содержит видимые, активные и пустые заполняемые поля.
# Используется стратегией капчи: перед кликом чекбокса 'Я не робот' форма должна быть заполнена.
_UNFILLED_FIELDS_JS = """(el) => {
    const fields = el.querySelectorAll(
        'input[type="text"], input[type="email"], input[type="tel"], input[type="url"], input[type="password"], input[type="search"], textarea, select'
    );
    for (const f of fields) {
        if (f.disabled || f.readOnly || f.type === 'hidden') continue;
        const style = window.getComputedStyle(f);
        if (style.display === 'none' || style.visibility === 'hidden') continue;
        const rect = f.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;
        if (f.tagName === 'SELECT') {
            // Пустой select без опций (например, город до выбора страны) — не заполняемое поле
            if (!Array.from(f.options).some(o => o.value.trim() !== '')) continue;
            if ((f.value || '').trim() !== '') continue;
            return true;
        }
        if ((f.value || '').trim() !== '') continue;
        return true;
    }
    return false;
}"""

def _modal_form_has_unfilled_fields(m) -> bool:
    """Структурная проверка: есть ли в контейнере видимые, активные и пустые заполняемые поля."""
    try:
        return bool(m.evaluate(_UNFILLED_FIELDS_JS))
    except Exception:
        return False

def has_unfilled_form_fields_near_captcha(page) -> bool:
    """
    Структурная проверка: есть ли в формах рядом с капчей (модалки/диалоги/формы)
    видимые, активные и пустые заполняемые поля. Стратегия модуля капчи: если такие поля есть —
    агент сначала заполняет форму, и только потом кликает чекбокс 'Я не робот'.
    Gotcha recruitgarden.com: метка чекбокса согласия 'I am not a robot' — внутри формы,
    которую нужно заполнить до отправки; клик галочки до заполнения полей не срабатывает.
    """
    try:
        containers = page.query_selector_all('.bloko-modal, [role="dialog"], .modal, div[class*="modal"], form')
        for c in containers:
            try:
                if not c.is_visible():
                    continue
                if _modal_form_has_unfilled_fields(c):
                    return True
            except Exception:
                pass
    except Exception:
        pass
    return False

def solve_robot_verification_or_captcha(page, timeout_sec: float = 4.0) -> tuple[bool, str]:
    """
    Универсальный детектор и авто-решатель проверок 'Я не робот' / капчи:
    1. Cloudflare Turnstile (challenges.cloudflare.com или turnstile iframe)
    2. Google reCAPTCHA v2 (#recaptcha-anchor, .recaptcha-checkbox)
    3. hCaptcha (#checkbox)
    4. Yandex SmartCaptcha (.CheckboxCaptcha-Button, .smart-captcha-checkbox)
    5. Нативные и кастомные чекбоксы/кнопки с надписями 'Я не робот' / 'Not a robot' / 'Я человек'
    
    Возвращает (успешно_кликнуто, описание_виджета).
    """
    try:
        # A. Проверка всех фреймов страницы (Cloudflare Turnstile, reCAPTCHA, hCaptcha, SmartCaptcha)
        for frame in page.frames:
            try:
                furl = frame.url.lower()

                # DataDome (geo/ct.captcha-delivery.com): клик по скрытому «чекбоксу» здесь —
                # прямой бот-сигнал и приводит к стене «Доступ временно ограничен».
                # Слайдер DataDome решается отдельно (solve_datadome_slider — drag реальным мышью),
                # поэтому чекбоксы внутри его фрейма пропускаем.
                if "captcha-delivery.com" in furl:
                    continue

                # 1. Cloudflare Turnstile
                if "challenges.cloudflare.com" in furl or "turnstile" in furl or "cloudflare" in furl:
                    # Проверяем, не решена ли уже Turnstile
                    try:
                        is_already_solved = page.evaluate("""() => {
                            const resp = document.querySelector('[name="cf-turnstile-response"]');
                            return Boolean(resp && resp.value && resp.value.length > 10);
                        }""")
                        if is_already_solved:
                            return True, "Cloudflare Turnstile (уже решена)"
                    except Exception:
                        pass

                    ts_selectors = [
                        'input[type="checkbox"]',
                        '[role="checkbox"]',
                        '.ctp-checkbox-label',
                        'label.ctp-checkbox-label',
                        'span.mark',
                        '#challenge-stage label',
                        '#challenge-stage input',
                        '#challenge-stage'
                    ]
                    clicked = False
                    for sel in ts_selectors:
                        try:
                            el = frame.query_selector(sel)
                            if el and el.is_visible():
                                print(f"🤖 [Turnstile] Найден чекбокс Turnstile ('{sel}'). Кликаем...")
                                try:
                                    el.scroll_into_view_if_needed(timeout=1500)
                                except Exception:
                                    pass
                                try:
                                    el.click(timeout=2500)
                                except Exception:
                                    el.evaluate("e => e.click()")
                                clicked = True
                                break
                        except Exception:
                            pass

                    if not clicked:
                        # Fallback: скроллим фрейм Turnstile в область видимости и кликаем
                        try:
                            fe = frame.frame_element()
                            if fe and fe.is_visible():
                                fe.scroll_into_view_if_needed(timeout=2500)
                                page.wait_for_timeout(400)
                                # 1) Попытка нативного клика элемента фрейма по координатам чекбокса
                                try:
                                    fe.click(position={"x": 35, "y": 32}, timeout=2500)
                                    print("🤖 [Turnstile] Нажат чекбокс Turnstile через fe.click(position={x:35, y:32})...")
                                    clicked = True
                                except Exception:
                                    pass

                                # 2) Если fe.click не сработал — кликаем через вьюпорт-координаты getBoundingClientRect
                                if not clicked:
                                    rect = fe.evaluate("el => el.getBoundingClientRect().toJSON()")
                                    if rect and rect.get('width', 0) > 0 and rect.get('height', 0) > 0:
                                        click_x = rect['x'] + min(rect['width'] * 0.12, 35.0)
                                        click_y = rect['y'] + (rect['height'] / 2.0)
                                        print(f"🤖 [Turnstile] Кликаем по вьюпорт-координатам фрейма ({click_x:.1f}, {click_y:.1f})...")
                                        page.mouse.click(click_x, click_y)
                                        clicked = True
                        except Exception as e_ts:
                            print(f"⚠️ [Turnstile] Ошибка взаимодействия с фреймом: {e_ts}")

                    if clicked:
                        # Ждем реакцию и генерацию токена cf-turnstile-response (до 4 сек)
                        for _ in range(8):
                            page.wait_for_timeout(500)
                            cf_solved = page.evaluate("""() => {
                                const resp = document.querySelector('[name="cf-turnstile-response"]');
                                return Boolean(resp && resp.value && resp.value.length > 10);
                            }""")
                            if cf_solved:
                                print("✅ [Turnstile] Токен подтверждения человека 'I am human' успешно получен!")
                                return True, "Cloudflare Turnstile (токен получен)"
                        return True, "Cloudflare Turnstile (клик выполнен)"

                # 2. Google reCAPTCHA
                if "recaptcha" in furl and any(k in furl for k in ["anchor", "api2", "enterprise"]):
                    rc_selectors = [
                        '#recaptcha-anchor',
                        '.recaptcha-checkbox',
                        'div[role="checkbox"]',
                        'span#recaptcha-anchor',
                        '.recaptcha-checkbox-border'
                    ]
                    clicked = False
                    for sel in rc_selectors:
                        try:
                            el = frame.query_selector(sel)
                            if el and el.is_visible():
                                is_checked = el.get_attribute("aria-checked") == "true" or "recaptcha-checkbox-checked" in (el.get_attribute("class") or "")
                                if is_checked:
                                    print("🤖 [reCAPTCHA] Чекбокс уже отмечен галочкой. Повторный клик не требуется.")
                                    return True, "Google reCAPTCHA (уже подтверждена)"
                                print(f"🤖 [reCAPTCHA] Найден чекбокс reCAPTCHA ('{sel}'). Кликаем...")
                                try:
                                    el.click(timeout=2500)
                                except Exception:
                                    el.evaluate("e => e.click()")
                                clicked = True
                                break
                        except Exception:
                            pass

                    if not clicked:
                        try:
                            fe = frame.frame_element()
                            if fe and fe.is_visible():
                                box = fe.bounding_box()
                                if box and box['width'] > 0 and box['height'] > 0:
                                    click_x = box['x'] + min(box['width'] * 0.15, 28.0)
                                    click_y = box['y'] + (box['height'] / 2.0)
                                    print(f"🤖 [reCAPTCHA] Кликаем по координатам фрейма ({click_x:.1f}, {click_y:.1f})...")
                                    page.mouse.click(click_x, click_y)
                                    clicked = True
                        except Exception:
                            pass

                    if clicked:
                        page.wait_for_timeout(3000)
                        return True, "Google reCAPTCHA"

                # 3. hCaptcha
                if "hcaptcha.com" in furl:
                    hc_selectors = ['#checkbox', '[role="checkbox"]', '#anchor']
                    for sel in hc_selectors:
                        try:
                            el = frame.query_selector(sel)
                            if el and el.is_visible():
                                print(f"🤖 [hCaptcha] Найден чекбокс hCaptcha ('{sel}'). Кликаем...")
                                try:
                                    el.click(timeout=2500)
                                except Exception:
                                    el.evaluate("e => e.click()")
                                page.wait_for_timeout(3000)
                                return True, "hCaptcha"
                        except Exception:
                            pass

                # 4. SmartCaptcha во фрейме
                if "smartcaptcha" in furl or "checkboxcaptcha" in furl:
                    sc_selectors = [
                        '.CheckboxCaptcha-Button',
                        '.smart-captcha-checkbox',
                        '#smartcaptcha',
                        '[role="checkbox"]'
                    ]
                    for sel in sc_selectors:
                        try:
                            el = frame.query_selector(sel)
                            if el and el.is_visible():
                                print(f"🤖 [SmartCaptcha] Найден чекбокс во фрейме ('{sel}'). Кликаем...")
                                try:
                                    el.click(timeout=2500)
                                except Exception:
                                    el.evaluate("e => e.click()")
                                page.wait_for_timeout(3000)
                                return True, "Yandex SmartCaptcha (фрейм)"
                        except Exception:
                            pass

            except Exception:
                pass

        # B. Проверка нативной страницы и фреймов на SmartCaptcha селекторы
        sc_main_selectors = [
            '.smart-captcha-checkbox',
            '.CheckboxCaptcha-Button',
            '#smartcaptcha',
            '[data-qa*="captcha-checkbox"]'
        ]
        for sel in sc_main_selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    print(f"🤖 [SmartCaptcha] Найден виджет на странице ('{sel}'). Кликаем...")
                    try:
                        el.click(timeout=2500)
                    except Exception:
                        el.evaluate("e => e.click()")
                    page.wait_for_timeout(3000)
                    return True, f"Yandex SmartCaptcha ({sel})"
            except Exception:
                pass

        # C. Поиск текстовых чекбоксов и меток 'Я не робот' / 'Not a robot' / 'Я человек'
        robot_pattern = re.compile(
            r'(я\s+не\s+робот|не\s+робот|not\s+a\s+robot|i\'m\s+not\s+a\s+robot|подтвердите.*человек|я\s+человек|i\s+am\s+human)',
            re.IGNORECASE
        )

        all_contexts = [page] + [f for f in page.frames if f != page.main_frame]
        for ctx in all_contexts:
            try:
                candidates = ctx.query_selector_all(
                    'label, [role="checkbox"], div[class*="captcha" i], div[class*="robot" i], '
                    'span[class*="checkbox" i], div[class*="checkbox" i], p, span'
                )
                for cand in candidates:
                    try:
                        if not cand.is_visible():
                            continue
                        txt = cand.inner_text().strip()
                        aria = cand.get_attribute("aria-label") or ""
                        combined_txt = f"{txt} {aria}".strip()
                        if len(combined_txt) > 80:
                            continue

                        if robot_pattern.search(combined_txt):
                            # Проверяем, есть ли чекбокс внутри
                            inner_cb = cand.query_selector('input[type="checkbox"]')
                            if inner_cb:
                                if hasattr(inner_cb, "is_checked") and inner_cb.is_checked():
                                    continue
                                print(f"👉 [Робот-проверка] Нажимаем чекбокс внутри '{combined_txt[:40]}'...")
                                try:
                                    inner_cb.click(timeout=2500)
                                except Exception:
                                    inner_cb.evaluate("e => { e.checked = true; e.dispatchEvent(new Event('change', {bubbles: true})); }")
                                page.wait_for_timeout(2500)
                                return True, f"Чекбокс 'Я не робот' ({combined_txt[:30]})"

                            # Проверяем атрибут for у label
                            for_id = cand.get_attribute("for")
                            if for_id:
                                try:
                                    inp_target = ctx.query_selector(f'#{for_id}')
                                    if inp_target:
                                        print(f"👉 [Робот-проверка] Нажимаем связанный инпут for={for_id}...")
                                        try:
                                            inp_target.click(timeout=2500)
                                        except Exception:
                                            inp_target.evaluate("e => { e.checked = true; e.dispatchEvent(new Event('change', {bubbles: true})); }")
                                        page.wait_for_timeout(2500)
                                        return True, f"Чекбокс 'Я не робот' (for={for_id})"
                                except Exception:
                                    pass

                            # Кликаем сам элемент
                            print(f"👉 [Робот-проверка] Кликаем элемент подтверждения: '{combined_txt[:40]}'...")
                            try:
                                cand.click(timeout=2500)
                            except Exception:
                                cand.evaluate("e => e.click()")
                            page.wait_for_timeout(2500)
                            return True, f"Элемент 'Я не робот' ({combined_txt[:30]})"
                    except Exception:
                        pass

                # Также проверяем чекбоксы с атрибутами robot / captcha
                attr_cbs = ctx.query_selector_all('input[type="checkbox"], [role="checkbox"]')
                for cb in attr_cbs:
                    try:
                        if not cb.is_visible():
                            continue
                        aria = (cb.get_attribute("aria-label") or "").lower()
                        name = (cb.get_attribute("name") or "").lower()
                        cid = (cb.get_attribute("id") or "").lower()
                        comb = f"{aria} {name} {cid}"
                        if any(k in comb for k in ["robot", "робот", "captcha", "капч", "turnstile", "human"]):
                            if cb.get_attribute("aria-checked") == "true" or (hasattr(cb, "is_checked") and cb.is_checked()):
                                continue
                            print(f"👉 [Робот-проверка] Кликаем чекбокс по атрибутам '{comb[:40]}'...")
                            try:
                                cb.click(timeout=2500)
                            except Exception:
                                cb.evaluate("e => { e.click(); e.checked = true; e.dispatchEvent(new Event('change', {bubbles: true})); }")
                            page.wait_for_timeout(2500)
                            return True, f"Чекбокс робота ({comb[:30]})"
                    except Exception:
                        pass
            except Exception:
                pass

    except Exception as e_solve:
        print(f"⚠️ Ошибка проверки робот-виджетов: {e_solve}")

    return False, ""

def attempt_solve_smart_captcha(page, attempt_num: int = 1) -> bool:
    """
    Пытается автоматически пройти капчу / проверку 'Я не робот'.
    Возвращает True, только если капча действительно исчезла / решилась.
    Если клик по чекбоксу раскрыл текстовую капчу со словами, возвращает False.
    """
    print(f"🤖 [Капча/Проверка] Запуск попытки {attempt_num} автопрохождения чекбокса...")

    solved, desc = solve_robot_verification_or_captcha(page)
    if not solved:
        print(f"⚠️ [Капча/Проверка] Попытка {attempt_num}: не удалось найти или нажать чекбокс.")
        return False

    # Ждем реакцию страницы (2.5 сек)
    page.wait_for_timeout(2500)

    # Проверяем: не вылезла ли после клика по чекбоксу текстовая капча (два слова с картинки)?
    is_txt, _ = is_text_image_captcha_active(page)
    if is_txt:
        print(f"💡 [Капча/Проверка] Нажатие галочки раскрыло текстовую капчу (два слова с картинки).")
        return False

    # Проверяем, не открылись ли картинки
    is_img, _ = is_interactive_image_captcha_active(page)
    if is_img:
        print(f"💡 [Капча/Проверка] Нажатие галочки раскрыло интерактивные картинки.")
        return False

    # Проверяем, осталась ли капча
    has_cap, _ = is_any_captcha_on_page(page)
    if not has_cap:
        print(f"✅ [Капча/Проверка] Попытка {attempt_num} успешна! Капча решена нажатием галочки: {desc}")
        return True

    print(f"⚠️ [Капча/Проверка] После попытки {attempt_num} капча все еще активна.")
    return False

def find_text_captcha_elements(page):
    """
    Надежно находит контейнер капчи, поле ввода и кнопку подтверждения:
    - Проверяет frames (SmartCaptcha, reCAPTCHA, etc.)
    - Проверяет модальные оверлеи на странице (Magritte modal, Bloko modal, диалоги, SmartCaptcha)
    - Строго исключает форму отклика на вакансию (is_vacancy_response_container)
    - Возвращает кортеж (context, input_el, submit_btn_el) или (None, None, None)
    """
    if not page:
        return None, None, None

    # 1. Проверяем frames (SmartCaptcha, reCAPTCHA challenge, и т.д.)
    try:
        for frame in page.frames:
            try:
                furl = frame.url.lower()
                if any(w in furl for w in ["smartcaptcha", "checkboxcaptcha", "captcha", "recaptcha", "hcaptcha"]):
                    fe = frame.frame_element()
                    if not fe or not fe.is_visible():
                        continue
                    inp = (
                        frame.query_selector('input[data-qa*="captcha-input" i]') or
                        frame.query_selector('input[data-qa*="captcha" i]') or
                        frame.query_selector('input[name*="captcha" i]') or
                        frame.query_selector('.Textinput-Control') or
                        frame.query_selector('input[type="text"]') or
                        frame.query_selector('input:not([type])')
                    )
                    if inp and inp.is_visible():
                        btn = (
                            frame.query_selector('button[data-qa*="captcha" i]') or
                            frame.query_selector('button.CaptchaButton') or
                            frame.query_selector('button[type="submit"]') or
                            frame.query_selector('button:has-text("Подтвердить")') or
                            frame.query_selector('button:has-text("Отправить")') or
                            frame.query_selector('button:has-text("Готово")') or
                            frame.query_selector('button')
                        )
                        return frame, inp, btn
            except Exception:
                continue
    except Exception:
        pass

    # 2. Проверяем модальные оверлеи на основной странице
    try:
        overlays = page.query_selector_all(
            '[data-qa="modal-overlay"], [class*="magritte-modal"], .bloko-modal, [role="dialog"], div[class*="modal" i], div[class*="popup" i], .smart-captcha-popup, .AdvancedCaptcha, div[class*="AdvancedCaptcha" i]'
        )
        # Итерируем с конца (самые верхние/поздние оверлеи в DOM)
        for c in reversed(overlays):
            try:
                if not c.is_visible():
                    continue
                # СТРОГО исключаем модальное окно подачи резюме / форму отклика
                if is_vacancy_response_container(c):
                    continue

                txt = (c.inner_text() or "").lower()
                has_cap_hint = any(w in txt for w in [
                    "пройдите капчу", "текст с картинки", "символы с картинки", "код с картинки",
                    "введите текст", "не робот", "проверка", "smartcaptcha", "advancedcaptcha", "enter the characters"
                ])
                has_img = bool(
                    c.query_selector('img[src*="captcha" i]') or
                    c.query_selector('[data-qa*="captcha-image"]') or
                    c.query_selector('.AdvancedCaptcha-Image') or
                    c.query_selector('.Captcha-Image') or
                    c.query_selector('canvas') or
                    c.query_selector('img[alt*="капч" i]')
                )
                has_inp = bool(
                    c.query_selector('input[data-qa*="captcha-input" i]') or
                    c.query_selector('input[name*="captcha" i]') or
                    c.query_selector('.Textinput-Control') or
                    c.query_selector('input[placeholder*="картинк" i]') or
                    c.query_selector('input[placeholder*="текст" i]')
                )

                if has_cap_hint or has_img or has_inp:
                    inp = (
                        c.query_selector('input[data-qa*="captcha-input" i]') or
                        c.query_selector('input[data-qa*="captcha" i]') or
                        c.query_selector('input[name*="captcha" i]') or
                        c.query_selector('.Textinput-Control') or
                        c.query_selector('input[placeholder*="картинк" i]') or
                        c.query_selector('input[placeholder*="текст" i]') or
                        c.query_selector('input[placeholder*="символ" i]') or
                        c.query_selector('input[placeholder*="код" i]') or
                        c.query_selector('input[type="text"]') or
                        c.query_selector('input:not([type])')
                    )
                    if inp and inp.is_visible():
                        btn = (
                            c.query_selector('button[data-qa*="captcha" i]') or
                            c.query_selector('button.CaptchaButton') or
                            c.query_selector('button:has-text("Подтвердить")') or
                            c.query_selector('button:has-text("Готово")') or
                            c.query_selector('button:has-text("Продолжить")') or
                            c.query_selector('button:has-text("Отправить")') or
                            c.query_selector('button[type="submit"]') or
                            c.query_selector('button')
                        )
                        if btn:
                            btn_t = (btn.inner_text() or "").lower()
                            if "откликнуться" in btn_t or "другим резюме" in btn_t:
                                btn = None
                        return page, inp, btn
            except Exception:
                continue
    except Exception:
        pass

    # 3. Fallback: специфичные селекторы поля ввода капчи по атрибутам
    specific_selectors = [
        'input[data-qa*="captcha-input" i]',
        'input[data-qa*="captcha" i]',
        'input[name*="captcha" i]',
        'input[id*="captcha" i]',
        'input[placeholder*="картинк" i]',
        'input[placeholder*="символ с картинки" i]',
        'input[aria-label*="картинк" i]',
    ]
    for sel in specific_selectors:
        try:
            inp = page.query_selector(sel)
            if inp and inp.is_visible():
                is_vac = inp.evaluate("""el => {
                    const form = el.closest('[data-qa*="vacancy-response"], form[data-qa*="response"]');
                    return Boolean(form);
                }""")
                if is_vac:
                    continue
                btn = (
                    page.query_selector('button[data-qa*="captcha" i]') or
                    page.query_selector('button:has-text("Подтвердить")') or
                    page.query_selector('button:has-text("Готово")')
                )
                if btn:
                    btn_t = (btn.inner_text() or "").lower()
                    if "откликнуться" in btn_t or "другим резюме" in btn_t:
                        btn = None
                return page, inp, btn
        except Exception:
            pass

    return None, None, None

def fill_and_submit_text_captcha(page, captcha_text: str) -> bool:
    """
    Вводит текст капчи (например два слова) в найденное поле ввода на странице hh.ru / сайте
    и нажимает кнопку подтверждения или Enter на этом поле.
    Строго изолировано от формы отклика на вакансию.
    """
    if not page:
        return False
    try:
        if page.is_closed():
            return False
    except Exception:
        return False

    captcha_text = (captcha_text or "").strip()
    if not captcha_text:
        return False

    ctx, inp, btn = find_text_captcha_elements(page)
    if not inp:
        print("⚠️ [Капча] Поле ввода текста с картинки не найдено на странице или во фреймах.")
        return False

    try:
        print(f"⌨️ [Капча] Вводим текст '{captcha_text}' в поле капчи...")
        inp.click(timeout=1500)
        inp.fill("")
        inp.fill(captcha_text)
        inp.evaluate("""(el, val) => {
            el.focus();
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""", captcha_text)
        page.wait_for_timeout(250)

        clicked = False
        if btn and btn.is_visible():
            btn_txt = (btn.inner_text() or "").strip()
            print(f"👉 [Капча] Нажимаем кнопку подтверждения капчи: '{btn_txt}'...")
            try:
                btn.click(timeout=2000)
                clicked = True
            except Exception:
                try:
                    btn.evaluate("b => b.click()")
                    clicked = True
                except Exception:
                    pass

        # Дополнительно нажимаем Enter непосредственно в поле ввода капчи
        try:
            inp.press("Enter")
        except Exception:
            pass

        page.wait_for_timeout(1500)

        from browser_streamer import get_active_streamer
        s = get_active_streamer()
        if s:
            s.snap_and_send(page, f"Ввод капчи: {captcha_text}")
        return True
    except Exception as e:
        print(f"⚠️ [Капча] Ошибка при заполнении капчи: {e}")
        return False

def resolve_vision_model(client=None, cfg_model: str = "", lm_studio_url: str = "") -> str:
    """
    Динамически определяет активную Vision-модель:
    1. Переменная окружения VISION_MODEL (приоритет для тестирования/CLI).
    2. Значение из config.json ("vision_model").
    3. Если указано "auto" или пусто — опрашивает LM Studio (/v1/models) и автоматически
       находит первую загруженную мультимодальную Vision-модель.
    4. Fallback: "qwen2.5-vl-7b-instruct".
    """
    env_v = os.environ.get("VISION_MODEL", "").strip()
    if env_v:
        return env_v

    target = (cfg_model or "").strip()
    if target and target.lower() != "auto":
        return target

    # Если "auto" или не задано — пытаемся найти через API моделей LM Studio
    try:
        from llm import get_llm_client, is_vision_model
        c = client or get_llm_client(lm_studio_url or "http://127.0.0.1:1235/v1")
        models_resp = c.models.list()
        for m in getattr(models_resp, "data", []):
            mid = getattr(m, "id", "")
            if mid and is_vision_model(mid):
                return mid
    except Exception:
        pass

    return target if (target and target.lower() != "auto") else "qwen2.5-vl-7b-instruct"

def get_default_llm_and_vision(vision_model_override: Optional[str] = None):
    """Возвращает инициализированный LLM клиент, имя vision-модели и текстовой модели из config.json."""
    from llm import get_llm_client
    from pathlib import Path
    import json
    cfg = {}
    project_dir = Path(__file__).resolve().parent
    cfg_path = project_dir / "config.json"
    if not cfg_path.exists():
        cfg_path = Path("./config.json").resolve()
    if cfg_path.exists():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            pass
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    client = get_llm_client(lm_url)
    cfg_vision = vision_model_override or cfg.get("vision_model", "")
    vision_model = resolve_vision_model(client=client, cfg_model=cfg_vision, lm_studio_url=lm_url)
    text_model = cfg.get("model_name", "qwen/qwen3.5-9b")
    return client, vision_model, text_model

def clean_recognized_captcha_text(text: str) -> str:
    """Очищает распознанный текст капчи от артефактов CoT, кавычек, markdown и лишних вступлений."""
    if not text:
        return ""
    s = str(text).strip()
    # Убираем CoT / think блоки
    s = re.sub(r'<think>.*?</think>', '', s, flags=re.DOTALL)
    s = re.sub(r'<think>.*', '', s, flags=re.DOTALL)
    # Убираем markdown блоки кода
    s = re.sub(r'```(?:[a-zA-Z0-9_\-]+)?\s*(.*?)\s*```', r'\1', s, flags=re.DOTALL)
    s = re.sub(r'`(.*?)`', r'\1', s)
    # Убираем типичные вступления моделей
    s = re.sub(r'^(?:The\s+)?(?:two\s+)?(?:text|words|captcha|answer|image)(?:\s+(?:is|are|shows|contains|in\s+the\s+image\s+(?:is|are)|shown\s+(?:is|are)))?[:\s\-]*', '', s, flags=re.IGNORECASE).strip()
    s = re.sub(r'^(?:I\s+see|I\s+can\s+see|The\s+image\s+shows)[:\s\-]*', '', s, flags=re.IGNORECASE).strip()
    s = re.sub(r'^(?:(?:Слова|Текст)(?:\s+на\s+картинке|\s+в\s+капче|\s+капчи)?|Words|Text|Captcha|Ответ|Распознано|На\s+картинке(?:\s+(?:написано|изображено))?)[:\s\-]*', '', s, flags=re.IGNORECASE).strip()
    
    changed = True
    while changed:
        old_s = s
        s = s.strip().strip('"\'«»`.,:;!?*#')
        changed = (s != old_s)
        
    s = re.sub(r'\s+', ' ', s)
    return s.strip()

def verify_page_blocked_with_vision(page, client=None, vision_model=None) -> tuple[bool, str]:
    """
    Нейросетевой аудит страницы через компьютерное зрение Qwen2.5-VL:
    Определяет, действительно ли на экране блокирующий челлендж проверки робота/человека
    (Cloudflare Just a moment, SmartCaptcha, Turnstile, 403 Forbidden),
    или это обычная страница сайта (вакансия, резюме, поиск работы).
    Полностью исключает ложные срабатывания от подстрочного поиска слов в заголовках.
    """
    if not page:
        return False, ""
    try:
        if page.is_closed():
            return False, ""
    except Exception:
        return False, ""

    try:
        # Если виден заголовок или описание вакансии — это 100% не блокирующий экран
        is_job = page.query_selector('.vacancy-description, [data-qa="vacancy-description"], .vacancy-title, [data-qa="vacancy-title"]')
        if is_job and is_job.is_visible():
            return False, ""
    except Exception:
        pass

    if client is None or vision_model is None:
        c, v, _ = get_default_llm_and_vision()
        client = client or c
        vision_model = vision_model or v

    if not client or not vision_model:
        return False, ""

    try:
        from vision_inspector import prepare_high_quality_screenshot_b64
        from llm import safe_chat_completion, parse_general_json

        screenshot_bytes = page.screenshot(type="png")
        b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)

        v_prompt = """Ты — объективный эксперт по веб-безопасности и автоматизации.
Посмотри на скриншот этой веб-страницы.

ЗАДАЧА:
Определи, отображается ли сейчас на экране АКТИВНЫЙ БЛОКИРУЮЩИЙ ЭКРАН проверки робота / капчи / WAF:
- Cloudflare "Just a moment..." / Turnstile проверка
- Яндекс SmartCaptcha ("Я не робот")
- Google reCAPTCHA / hCaptcha челлендж
- Экран блокировки доступа 403 / WAF Access Denied

ВАЖНЕЙШИЕ ПРАВИЛА:
1. Если на странице отображается обычный контент сайта (вакансия, описание работы, резюме, список откликов, личный кабинет, форма входа) -> установи is_bot_blocked=false.
2. Только если доступ к целевой странице заблокирован антибот-проверкой -> установи is_bot_blocked=true.

Ответь строго в формате JSON:
{
  "is_bot_blocked": true | false,
  "challenge_type": "cloudflare" | "smartcaptcha" | "recaptcha" | "text_captcha" | "waf_block" | "none",
  "reason": "<краткое пояснение на русском языке>"
}"""

        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are a web security auditor. Output strictly valid JSON."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": v_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                    ]
                }
            ],
            temperature=0.0,
            max_tokens=150,
            retries=1,
            task_name="verify_page_blocked_vision"
        )
        content = resp.choices[0].message.content or ""
        data = parse_general_json(content)
        if data and isinstance(data, dict):
            if data.get("is_bot_blocked"):
                ctype = data.get("challenge_type", "капча")
                reason = data.get("reason", "")
                return True, f"Vision: {ctype} ({reason})"
        return False, ""
    except Exception:
        return False, ""

def solve_text_captcha_with_vision(page, attempt_num: int = 1, client=None, vision_model=None) -> tuple[bool, str]:
    """
    Автоматически распознает и решает текстовую капчу (ввод двух слов с картинки на hh.ru)
    с помощью локальной нейросети компьютерного зрения Qwen2.5-VL:
    1. Находит элемент картинки капчи на странице или в модальном окне.
    2. Делает высококачественный снимок капчи.
    3. Передает изображение в Qwen2.5-VL для OCR-распознавания слов.
    4. Вводит распознанный текст в форму капчи и нажимает кнопку подтверждения.
    5. Проверяет факт решения капчи.
    """
    if not page:
        return False, "Страница недоступна"

    if client is None or vision_model is None:
        c, v, _ = get_default_llm_and_vision()
        client = client or c
        vision_model = vision_model or v

    if not client or not vision_model:
        return False, "Vision модель не инициализирована"

    ctx, inp, btn = find_text_captcha_elements(page)
    if not inp:
        return False, "Поле ввода капчи не найдено"

    # Ищем картинку капчи
    img_el = None
    search_contexts = [ctx] if ctx else [page]
    for sc in search_contexts:
        try:
            candidates = [
                sc.query_selector('[data-qa*="captcha-image"]'),
                sc.query_selector('.AdvancedCaptcha-Image'),
                sc.query_selector('img.AdvancedCaptcha-Image'),
                sc.query_selector('[class*="AdvancedCaptcha-Image" i]'),
                sc.query_selector('.smart-captcha-image'),
                sc.query_selector('img[src*="captcha" i]'),
                sc.query_selector('img[src*="checkcaptcha" i]'),
                sc.query_selector('img[class*="captcha" i]'),
                sc.query_selector('img[alt*="капч" i]'),
                sc.query_selector('.Captcha-Image'),
                sc.query_selector('.CaptchaView-Image'),
                page.query_selector('[data-qa*="captcha-image"]'),
                page.query_selector('.AdvancedCaptcha-Image'),
                page.query_selector('img[src*="captcha" i]'),
                page.query_selector('img[src*="checkcaptcha" i]')
            ]
            for cand in candidates:
                if cand and cand.is_visible():
                    box = cand.bounding_box()
                    if box and box['width'] >= 40 and box['height'] >= 15:
                        img_el = cand
                        break
            if img_el:
                break
        except Exception:
            pass

    if not img_el and ctx:
        try:
            all_imgs = ctx.query_selector_all('img, canvas')
            for im in all_imgs:
                if im.is_visible():
                    box = im.bounding_box()
                    if box and box['width'] >= 50 and box['height'] >= 20:
                        img_el = im
                        break
        except Exception:
            pass

    img_bytes = None
    if img_el:
        try:
            img_bytes = img_el.screenshot(type="png")
        except Exception:
            try:
                box = img_el.bounding_box()
                if box:
                    img_bytes = page.screenshot(type="png", clip=box)
            except Exception:
                pass

    if not img_bytes and ctx:
        try:
            img_bytes = ctx.screenshot(type="png")
        except Exception:
            pass

    if not img_bytes:
        try:
            img_bytes = page.screenshot(type="png")
        except Exception:
            return False, "Не удалось сделать снимок капчи"

    from vision_inspector import prepare_high_quality_screenshot_b64
    from llm import safe_chat_completion

    b64_img = prepare_high_quality_screenshot_b64(img_bytes)

    prompt = """Это изображение защитной текстовой капчи (HeadHunter).
На картинке изображены слова (обычно два слова на русском или английском языке).

ЗАДАНИЕ:
1. Внимательно посмотри на изображение и прочитай слова.
2. Игнорируй шум, линии, точки и искажения.
3. Напиши ТОЛЬКО распознанные слова через один пробел (например: 'быстрый поиск' или 'apple tree').
КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО писать кавычки, точки, вступления или пояснения. Только слова через пробел.
Слова:"""

    try:
        print(f"👁️ [Vision AI] Отправляем изображение капчи в нейросеть ({vision_model})...")
        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are an expert OCR vision model reading text captchas. Output strictly the recognized words separated by a space without quotes or punctuation."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                    ]
                }
            ],
            temperature=0.0,
            max_tokens=60,
            retries=1,
            task_name="solve_captcha_ocr"
        )
        raw_words = resp.choices[0].message.content or ""
        recognized = clean_recognized_captcha_text(raw_words)
        if not recognized or len(recognized) < 2:
            return False, f"Vision модель вернула пустой результат ('{raw_words}')"

        print(f"🧠 [Vision AI] Нейросеть распознала слова капчи: \"{recognized}\"")

        filled = fill_and_submit_text_captcha(page, recognized)
        if not filled:
            return False, "Не удалось ввести текст в поле капчи"

        # Ждем реакции сервера (2.5 сек)
        page.wait_for_timeout(2500)

        # Проверяем, исчезла ли капча
        is_txt_now, _ = is_text_image_captcha_active(page)
        has_cap_now, _ = is_any_captcha_on_page(page)
        if not is_txt_now and not has_cap_now:
            return True, f"Капча успешно решена: {recognized}"

        return False, f"Введенный текст '{recognized}' не подошел"
    except Exception as e:
        return False, f"Ошибка Vision инференса: {e}"

def wait_for_user_captcha(page, reason_desc: str = "") -> bool:
    """
    Останавливает процесс и запрашивает ручную помощь пользователя для решения
    текстовой капчи (ввод слов с картинки), капчи с картинками (гидранты, светофоры)
    или чекбокса проверки человека:
    - Звуковой сигнал на macOS (beep 2)
    - Системное уведомление macOS
    - Детальная текстовая инструкция в консоли
    - Ожидание решения до 5 минут с автоматическим продолжением
    """
    alert_sound()
    is_txt, txt_desc = is_text_image_captcha_active(page)
    is_img, img_desc = is_interactive_image_captcha_active(page)

    if is_txt:
        title = "🚨 ВВЕДИТЕ ДВА СЛОВА С КАРТИНКИ (КАПЧА)!"
        subtext = "На сайте появилась капча с вводом текста/слов. Введите их в окне Chrome!"
    elif is_img:
        title = "🚨 ВЫБЕРИТЕ КАРТИНКИ В КАПЧЕ!"
        subtext = "На сайте появилась капча (гидранты/переходы/светофоры). Решите её в Chrome!"
    else:
        title = "👉 ПОДТВЕРДИТЕ ЧЕКБОКС ЧЕЛОВЕКА"
        subtext = "На сайте появилась проверка ('I am human / Я человек'). Нажмите чекбокс в окне Chrome!"

    notify_macos(title, subtext)

    try:
        page.bring_to_front()
    except Exception:
        pass

    from browser_streamer import get_active_streamer
    streamer = get_active_streamer()
    if streamer:
        try:
            streamer.lock_to_page(page)
        except Exception:
            pass

    print("\n" + "🛑 " * 32)
    if is_txt:
        print("🚨 ТРЕБУЕТСЯ ВВОД ТЕКСТА / ДВУХ СЛОВ С КАРТИНКИ (КАПЧА)!")
        print(f"📌 Тип проверки: {txt_desc or reason_desc or 'Ввод двух слов/символов с картинки'}")
        print("👉 Введите два слова с картинки прямо в строку ввода терминала внизу (или в окне Chrome) и нажмите [Enter].")
    elif is_img:
        print("🚨 ТРЕБУЕТСЯ ПОМОЩЬ ПОЛЬЗОВАТЕЛЯ: КАПЧА С ВЫБОРОМ КАРТИНОК!")
        print(f"📌 Тип проверки: {img_desc or reason_desc or 'Интерактивное задание с изображениями'}")
        print("👉 Пожалуйста, решите капчу кликами в окне Chrome или в трансляции экрана справа.")
    else:
        print("🚨 ТРЕБУЕТСЯ ПОДТВЕРЖДЕНИЕ ЧЕЛОВЕКА: ЧЕКБОКС 'I AM HUMAN' / 'Я НЕ РОБОТ'!")
        print(f"📌 Тип проверки: {reason_desc or 'Проверка человека (чекбокс)'}")
        print("👉 Нажмите чекбокс в окне Chrome или кликом в трансляции экрана.")
    print("⏳ Агент ожидает вашего решения (ввод в терминал или клик)...")
    print("🛑 " * 32 + "\n")

    start_wait = time.time()
    print("👉 Вы можете решить капчу прямо кликами в правом окне Studio или текстом в терминале внизу.")

    # Принудительно обновляем кадр в Studio перед ожиданием пользователя,
    # чтобы даже при статичном popup/iframe капча гарантированно отображалась на экране.
    try:
        import base64
        from browser_streamer import capture_page_screenshot
        streamer_init = get_active_streamer()
        if streamer_init:
            snap_bytes = capture_page_screenshot(page, type="jpeg", quality=65)
            if snap_bytes:
                b64_snap = base64.b64encode(snap_bytes).decode("ascii")
                with streamer_init.lock:
                    streamer_init.latest_frame = b64_snap
                    streamer_init.current_action = "🛑 Ожидание решения капчи пользователем"
                    streamer_init.has_new_data = True
    except Exception:
        pass

    last_snap_time = 0
    try:
        while True:
            streamer = get_active_streamer()
            if streamer:
                try:
                    # Обрабатываем клики и ввод текста от пользователя в реальном времени
                    streamer.process_interactions(page)
                    # Если CDP Screencast недоступен, делаем фолбэк-снимок
                    if not streamer.cdp_session:
                        now = time.time()
                        if now - last_snap_time > 1.2:
                            streamer.snap_and_send(page, "Ожидание решения капчи")
                            last_snap_time = now
                except Exception:
                    pass

            # Проверяем ввод из веб-терминала со стандартного ввода (stdin)
            try:
                if sys.stdin and not getattr(sys.stdin, "closed", True):
                    rlist, _, _ = select.select([sys.stdin], [], [], 0)
                    if rlist:
                        line = sys.stdin.readline()
                        if line is not None:
                            typed_text = line.strip()
                            if typed_text:
                                print(f"\n⌨️ [Терминал] Получен ввод капчи: '{typed_text}'. Вводим в форму на странице...")
                                filled = fill_and_submit_text_captcha(page, typed_text)
                                if filled:
                                    print("✅ Текст введен и отправлен. Ожидаем проверки страницы...")
                                    time.sleep(1.5)
                                else:
                                    print("⚠️ Поле ввода капчи не найдено на странице. Проверьте правое окно браузера.")
                            else:
                                # Нажатие Enter без текста: отправляем Enter только в поле капчи или кликаем кнопку капчи!
                                ctx, inp_cap, btn_cap = find_text_captcha_elements(page)
                                if inp_cap and inp_cap.is_visible():
                                    try:
                                        inp_cap.press("Enter")
                                    except Exception:
                                        pass
                                elif btn_cap and btn_cap.is_visible():
                                    try:
                                        btn_cap.click()
                                    except Exception:
                                        pass
            except Exception:
                pass

            is_txt_now, _ = is_text_image_captcha_active(page)
            is_img_now, _ = is_interactive_image_captcha_active(page)
            has_cap, _ = is_any_captcha_on_page(page)
            if not is_txt_now and not is_img_now and not has_cap:
                print("\n🎉 КАПЧА УСПЕШНО РЕШЕНА! Продолжаем процесс отклика...\n")
                alert_sound(min_interval_sec=0)
                notify_macos("✅ Капча решена", "Продолжаем отклик на вакансии...", min_interval_sec=5.0)
                if streamer:
                    try:
                        streamer.snap_and_send(page, "Капча успешно пройдена")
                    except Exception:
                        pass
                page.wait_for_timeout(1500)
                return True

            if time.time() - start_wait > 300:
                print("❌ Ожидание решения капчи пользователем превысило 5 минут. Прерываем отклик.")
                return False

            time.sleep(0.25)
    finally:
        if streamer:
            try:
                streamer.unlock_page()
            except Exception:
                pass

def check_and_solve_captcha(page, context_msg: str = "", client=None, vision_model: Optional[str] = None) -> bool:
    """
    Интеллектуальная проверка и авто-решение капчи:
    1. Проверяет наличие капчи (структурный DOM + фреймы). Если нет — сразу True.
    2. Различает типы капчи:
       - Текстовая капча (ввод двух слов с картинки, как на HeadHunter / Yandex SmartCaptcha):
         выполняет ровно 2 попытки авторешения через локальную нейросеть компьютерного зрения (Vision AI).
       - Чекбокс ('Я не робот' / 'I am human' / галочка):
         выполняет автоклик. Если после клика открывается ввод двух слов с картинки —
         автоматически переключается на 2 попытки решения через Vision AI!
       - Интерактивный выбор картинок (гидранты/светофоры в reCAPTCHA/hCaptcha) —
         сразу зовет пользователя.
    3. Если 2 попытки Vision AI не помогли (или чекбокс не сработал за 2 клика) —
       подает звуковой сигнал macOS, системное уведомление и ждет ручного решения пользователем (до 5 минут).
    """
    has_cap, reason = is_any_captcha_on_page(page)
    if not has_cap:
        return True

    print("\n" + "🛑 " * 28)
    print("🚨 ОБНАРУЖЕНА КАПЧА / ПРОВЕРКА РОБОТА!")
    print(f"📌 Причина: {reason}")
    if context_msg:
        print(f"ℹ️ Контекст: {context_msg}")
    print("🛑 " * 28 + "\n")

    def run_two_vision_attempts(trigger_reason: str = "") -> bool:
        """Вспомогательная функция: ровно 2 попытки ввода двух слов через Vision AI"""
        c, v, _ = get_default_llm_and_vision(vision_model_override=vision_model)
        active_client = client or c
        active_v_model = vision_model or v

        print("\n" + "🧠 " * 28)
        print("🤖 [Vision AI] Обнаружена текстовая капча (ввод двух слов с картинки на HeadHunter).")
        if trigger_reason:
            print(f"ℹ️ Причина вызова: {trigger_reason}")
        print(f"🤖 [Vision AI] Запускаем автоматическое распознавание через {active_v_model} (ровно 2 попытки)...")
        print("🧠 " * 28 + "\n")

        # Попытка 1
        print(f"🤖 [Vision AI] Запуск попытки 1 решения капчи нейросетью ({active_v_model})...")
        ok_v1, res_v1 = solve_text_captcha_with_vision(page, attempt_num=1, client=active_client, vision_model=active_v_model)
        if ok_v1:
            print(f"🎉 [Vision AI] УСПЕХ! Текстовая капча решена нейросетью с 1-й попытки: {res_v1}")
            page.wait_for_timeout(1500)
            return True

        print(f"⚠️ [Vision AI] Попытка 1 не подошла ({res_v1}). Ждем обновления картинки...")
        page.wait_for_timeout(2000)

        # Проверяем, осталась ли текстовая капча после 1-й попытки
        is_txt_after1, _ = is_text_image_captcha_active(page)
        has_cap_after1, _ = is_any_captcha_on_page(page)
        if not is_txt_after1 and not has_cap_after1:
            print("✅ Капча более не активна после 1-й попытки!")
            return True

        # Попытка 2
        print(f"🤖 [Vision AI] Запуск попытки 2 решения капчи нейросетью ({active_v_model})...")
        ok_v2, res_v2 = solve_text_captcha_with_vision(page, attempt_num=2, client=active_client, vision_model=active_v_model)
        if ok_v2:
            print(f"🎉 [Vision AI] УСПЕХ! Текстовая капча решена нейросетью со 2-й попытки: {res_v2}")
            page.wait_for_timeout(1500)
            return True

        print(f"⚠️ [Vision AI] Обе попытки авторешения капчи нейросетью не увенчались успехом ({res_v2}).")
        # Обе попытки Vision не сработали -> зовем человека
        return wait_for_user_captcha(page, f"Две попытки Vision AI ({active_v_model}) не подошли (требуется ручной ввод двух слов)")

    # 1. Текстовая капча (ввод двух слов с картинки) -> Решаем через мультимодальное зрение Vision AI!
    is_txt, txt_desc = is_text_image_captcha_active(page)
    if is_txt:
        return run_two_vision_attempts(txt_desc)

    # 2. Если уже открыто задание с картинками (гидранты, светофоры без поля ввода)
    is_img, img_desc = is_interactive_image_captcha_active(page)
    if is_img:
        return wait_for_user_captcha(page, img_desc)

    # 2.5 DataDome-слайдер (SmartRecruiters/Miratech и др.): фрейм geo.captcha-delivery.com.
    # Кликать «чекбокс» тут нечего — галочки нет, а клик по скрытому элементу внутри фрейма
    # даёт стена «Доступ временно ограничен». Решаем человек-подобным drag (реальные mouse-события).
    dd_frame = find_datadome_challenge_frame(page)
    if dd_frame is not None:
        dd_state, dd_desc = datadome_frame_state(dd_frame)
        print(f"🛡️ [DataDome] Обнаружен челлендж: {dd_desc}")
        if dd_state == "interstitial":
            print("⏳ [DataDome] Невидимая device-проверка — ждём авторезультат (до 6 сек)...")
            page.wait_for_timeout(6000)
            still_cap, _ = is_any_captcha_on_page(page)
            if not still_cap:
                print("✅ [DataDome] Device-проверка пройдена автоматически")
                return True
            return wait_for_user_captcha(page, "DataDome: проверка не прошла автоматически — требуется ручное решение")
        if dd_state == "restricted":
            return wait_for_user_captcha(page, "DataDome: доступ временно ограничен — требуется ручное решение")
        # slider / unknown: тянем ручку человек-подобным drag (до 3 попыток)
        if solve_datadome_slider(page, max_attempts=3):
            print("✅ [DataDome] Проверка принята — поток подачи продолжается!")
            return True
        return wait_for_user_captcha(page, "DataDome-слайдер: авто-drag не сработал за 3 попытки — требуется ручное решение")

    # 3. Чекбокс проверки человека (галочка «Я не робот» / SmartCaptcha / Turnstile / reCAPTCHA)
    print("🤖 [Чекбокс] На странице проверка 'Я не робот' (галочка). Выполняем автоклик...")

    # Структурная проверка: вдруг галочка уже отмечена (текстовый детектор модалки её не видит)
    cb_checked_pre, cb_desc_pre = is_robot_verification_checkbox_checked(page)
    if cb_checked_pre:
        print(f"✅ [Чекбокс] Проверка 'Я не робот' уже пройдена ({cb_desc_pre})!")
        page.wait_for_timeout(500)
        return True

    # Стратегия «поля сначала»: в форме рядом с капчей есть незаполненные поля — клик галочки
    # до заполнения формы не срабатывает. Агент заполнит поля и вернётся к чекбоксу.
    # Gotcha recruitgarden.com: чекбокс согласия 'I am not a robot' — часть формы, которую нужно заполнить.
    if has_unfilled_form_fields_near_captcha(page):
        print("📝 [Чекбокс] В форме рядом с капчей есть незаполненные поля — агент сначала заполнит поля, затем галочку")
        return False

    for cb_attempt in [1, 2]:
        print(f"👉 [Чекбокс] Попытка {cb_attempt} нажатия на галочку 'Я не робот'...")
        clicked, cb_desc = solve_robot_verification_or_captcha(page)
        if not clicked and cb_attempt == 1:
            page.wait_for_timeout(1000)
            continue

        # Ждем реакции страницы после клика по чекбоксу (2.5 сек)
        page.wait_for_timeout(2500)

        # Проверяем: не вылезла ли после нажатия на галочку текстовая капча (два слова с картинки)!
        is_txt_now, txt_now_desc = is_text_image_captcha_active(page)
        if is_txt_now:
            print("💡 [SmartCaptcha] Нажатие галочки раскрыло текстовую капчу (ввод двух слов с картинки).")
            return run_two_vision_attempts("Раскрылась после нажатия галочки")

        # Проверяем, не открылись ли интерактивные картинки (светофоры/гидранты)
        is_img_now, img_now_desc = is_interactive_image_captcha_active(page)
        if is_img_now:
            return wait_for_user_captcha(page, img_now_desc)

        # Структурная проверка состояния галочки (надёжнее текстового детектора модалки)
        cb_checked, cb_desc = is_robot_verification_checkbox_checked(page)
        if cb_checked:
            print(f"✅ [Чекбокс] Галочка принята ({cb_desc}) — проверка человека пройдена!")
            page.wait_for_timeout(1000)
            return True

        # Проверяем, исчезла ли капча полностью
        has_cap_now, _ = is_any_captcha_on_page(page)
        if not has_cap_now:
            print(f"✅ [Чекбокс] Капча успешно решена с попытки {cb_attempt} (галочка принята)!")
            page.wait_for_timeout(1000)
            return True

    # Финальная проверка: вдруг текстовая капча появилась с задержкой анимации
    is_txt_final, _ = is_text_image_captcha_active(page)
    if is_txt_final:
        return run_two_vision_attempts("Раскрылась с задержкой анимации")

    # Обе попытки клика по чекбоксу не увенчались успехом. Если в форме рядом с капчей есть
    # незаполненные поля — другая стратегия: агент заполнит поля и повторит клик по галочке
    # (пользователя не зовём prematurely — форма ещё не заполнена).
    if has_unfilled_form_fields_near_captcha(page):
        print("📝 [Чекбокс] Галочка не сработала, но в форме есть незаполненные поля — агент заполнит поля и повторит")
        return False

    # Обе попытки клика по чекбоксу не увенчались успехом — зовем пользователя
    return wait_for_user_captcha(page, "Чекбокс 'Я не робот' не сработал за 2 попытки (требуется ручное решение)")

if __name__ == "__main__":
    print("Скрипт captcha_solver готов к использованию.")
