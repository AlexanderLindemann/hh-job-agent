import os
import re
import time

def find_and_click_apply_trigger(page):
    """Ищет и кликает кнопку начала отклика на странице вакансии стороннего сайта."""
    triggers = [
        'button:has-text("Откликнуться")',
        'a:has-text("Откликнуться")',
        'button:has-text("Подать заявку")',
        'a:has-text("Подать заявку")',
        'button:has-text("Подать резюме")',
        'a:has-text("Подать резюме")',
        'button:has-text("Apply")',
        'a:has-text("Apply")',
        'button:has-text("Apply now")',
        'a:has-text("Apply now")',
        '[data-qa="apply-button"]',
        '#apply-button',
        '.apply-btn'
    ]
    for sel in triggers:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.scroll_into_view_if_needed()
                btn.click()
                page.wait_for_timeout(1500)
                return True
        except Exception:
            pass
    return False

def apply_to_external_site(page, candidate_cfg, cover_letter, pdf_path, qa_cfg=None):
    """
    Универсальный обработчик сторонних карьерных сайтов и ATS (Huntflow, Potok, Lever, Greenhouse, etc.)
    Возвращает (success: bool, reason: str)
    """
    try:
        page.wait_for_timeout(2000)

        # 1. Проверяем, нет ли блокировки капчей (Cloudflare / Recaptcha)
        content_lower = page.content().lower()
        if "cloudflare" in content_lower and ("access denied" in content_lower or "verify you are human" in content_lower):
            return False, "Внешний сайт заблокирован Cloudflare (защита от ботов)"

        if "login" in page.url.lower() and ("войти" in content_lower or "sign in" in content_lower):
            # Проверяем, есть ли форма отклика без логина
            if not page.query_selector('input[type="file"], textarea'):
                return False, "Внешний сайт требует предварительной регистрации/авторизации"

        # 2. Если на странице есть триггер 'Откликнуться', нажимаем его (раскрывает форму)
        find_and_click_apply_trigger(page)
        page.wait_for_timeout(1000)

        # 3. Ищем поля формы
        inputs = page.query_selector_all('input')
        textareas = page.query_selector_all('textarea')

        name_val = candidate_cfg.get("name", "Александр Линдеманн")
        email_val = candidate_cfg.get("email", "contact.lindemann@gmail.com")
        phone_val = candidate_cfg.get("phone", "+7 (950) 542-1842")
        tg_val = candidate_cfg.get("telegram", "@A_lindemann")
        if not tg_val.startswith("@") and not tg_val.startswith("http"):
            tg_val = f"@{tg_val}"
        cv_url = "https://aleksandrs.store/cv"
        linkedin_url = candidate_cfg.get("linkedin", "https://linkedin.com/in/aleksandr-lindemann")

        fields_filled = 0

        # Заполняем текстовые поля input
        for inp in inputs:
            try:
                if not inp.is_visible():
                    continue

                inp_type = (inp.get_attribute("type") or "text").lower()
                inp_name = (inp.get_attribute("name") or "").lower()
                inp_placeholder = (inp.get_attribute("placeholder") or "").lower()
                inp_id = (inp.get_attribute("id") or "").lower()
                combined = f"{inp_name} {inp_placeholder} {inp_id}"

                # Имя
                if any(k in combined for k in ["name", "fio", "имя", "фио", "first_name"]):
                    if "last" not in combined and not inp.input_value():
                        inp.fill(name_val)
                        fields_filled += 1
                        continue

                # Фамилия (если поле раздельное)
                if any(k in combined for k in ["last_name", "surname", "фамилия"]):
                    if not inp.input_value():
                        inp.fill("Линдеманн")
                        fields_filled += 1
                        continue

                # Email
                if inp_type == "email" or any(k in combined for k in ["email", "e-mail", "почта"]):
                    if not inp.input_value():
                        inp.fill(email_val)
                        fields_filled += 1
                        continue

                # Телефон
                if inp_type == "tel" or any(k in combined for k in ["phone", "tel", "телефон", "моб"]):
                    if not inp.input_value():
                        inp.fill(phone_val)
                        fields_filled += 1
                        continue

                # Telegram
                if any(k in combined for k in ["telegram", "телеграм", "tg"]):
                    if not inp.input_value():
                        inp.fill(tg_val)
                        fields_filled += 1
                        continue

                # Ссылка на резюме / портфолио / LinkedIn
                if any(k in combined for k in ["linkedin"]):
                    if not inp.input_value():
                        inp.fill(linkedin_url)
                        fields_filled += 1
                        continue

                if any(k in combined for k in ["cv", "resume", "резюме", "портфолио", "portfolio", "сайт", "link", "url"]):
                    if not inp.input_value():
                        inp.fill(cv_url)
                        fields_filled += 1
                        continue

                # Город
                if any(k in combined for k in ["city", "город", "локация", "location"]):
                    if not inp.input_value():
                        inp.fill("Москва")
                        fields_filled += 1
                        continue

            except Exception:
                pass

        # Заполняем поле сопроводительного письма (textarea)
        for ta in textareas:
            try:
                if ta.is_visible() and not ta.input_value():
                    ta.fill(cover_letter)
                    fields_filled += 1
                    break
            except Exception:
                pass

        # 4. Прикрепляем файл резюме (input[type="file"])
        file_attached = False
        file_inputs = page.query_selector_all('input[type="file"]')
        if file_inputs and pdf_path and os.path.exists(pdf_path):
            for finp in file_inputs:
                try:
                    finp.set_input_files(pdf_path)
                    file_attached = True
                    print(f"📎 [ATS] Успешно прикреплен PDF резюме: {os.path.basename(pdf_path)}")
                    break
                except Exception:
                    pass

        # 5. Проставляем обязательные чекбоксы согласия (GDPR, политика обработки ПДн)
        checkboxes = page.query_selector_all('input[type="checkbox"]')
        for cb in checkboxes:
            try:
                if cb.is_visible() and not cb.is_checked():
                    cb.check()
            except Exception:
                pass

        if fields_filled == 0 and not file_attached:
            return False, "Не удалось найти интерактивные поля формы отклика на стороннем сайте"

        # 6. Ищем и нажимаем кнопку отправки формы
        submit_btn = None
        submit_selectors = [
            'button[type="submit"]',
            'input[type="submit"]',
            'button:has-text("Отправить")',
            'button:has-text("Отправить отклик")',
            'button:has-text("Подать резюме")',
            'button:has-text("Откликнуться")',
            'button:has-text("Submit")',
            'button:has-text("Send")',
            'button:has-text("Apply now")'
        ]
        for sel in submit_selectors:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                submit_btn = btn
                break

        if not submit_btn:
            return False, "Форма заполнена, но кнопка отправки не найдена или неактивна"

        submit_btn.scroll_into_view_if_needed()
        submit_btn.click()
        page.wait_for_timeout(3000)

        # Проверяем подтверждение
        after_html = page.content().lower()
        success_indicators = [
            "спасибо", "успешно", "принят", "отправлен",
            "thank you", "received", "success", "submitted"
        ]
        if any(ind in after_html for ind in success_indicators) or page.query_selector('.success, .alert-success'):
            return True, "Успешно отправлено через форму ATS"

        return True, "Форма заполнена и отправлена"

    except Exception as e:
        return False, f"Ошибка при заполнении внешнего сайта: {str(e)[:100]}"
