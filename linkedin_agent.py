#!/usr/bin/env python3
import os
import sys
import time
import json
import re
import random
import urllib.parse
import argparse
from datetime import datetime
from playwright.sync_api import sync_playwright

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from linkedin_login import is_linkedin_logged_in, LINKEDIN_USER_DATA_DIR
from ats_handler import apply_to_external_site, dismiss_cookie_banners
from captcha_solver import check_and_solve_captcha, notify_macos
from logger import log_application
from vision_inspector import audit_submission_visual_proof, diagnose_and_unblock_overlay
from browser_streamer import BrowserStreamer
import browser_resilience
from llm import (
    get_llm_client,
    analyze_linkedin_vacancy,
    answer_screening_question,
    is_technical_question
)
import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.islink(lock_file):
        try:
            target = os.readlink(lock_file)
            parts = target.split("-")
            if len(parts) >= 2 and parts[-1].isdigit():
                pid = int(parts[-1])
                os.kill(pid, 0)
                # Процесс еще активен, не трогаем блокировку
                return
        except OSError:
            pass
    for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lock_file = os.path.join(data_dir, fname)
        if os.path.exists(lock_file) or os.path.islink(lock_file):
            try:
                os.remove(lock_file)
            except Exception:
                pass

def load_json(path, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"⚠️ Ошибка чтения {path}: {e}")
        return default

def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Ошибка сохранения {path}: {e}")

def notify_user_macos(title, message):
    try:
        notify_macos(title, message)
    except Exception:
        try:
            os.system(f'osascript -e \'display notification "{message}" with title "{title}"\' 2>/dev/null')
        except Exception:
            pass

def human_scroll(page, target_selector=None, total_pixels=1200, step_min=180, step_max=320):
    """
    Плавная, реалистичная прокрутка страницы, левой панели поисковой выдачи или правого блока описания.
    Автоматически находит реальный прокручиваемый контейнер (scrollable container) в DOM.
    """
    scrolled = 0
    safe_sel = (target_selector or "").replace("'", "\\'")
    while scrolled < total_pixels:
        step = random.randint(step_min, step_max)
        try:
            page.evaluate(f"""() => {{
                let target = null;
                const sel = '{safe_sel}'.toLowerCase();
                const isList = sel.includes('list') || sel.includes('search');
                const isDesc = sel.includes('job-details') || sel.includes('description') || sel.includes('about') || sel.includes('details');

                if (isList) {{
                    target = Array.from(document.querySelectorAll('*')).find(el => 
                        el.clientHeight > 200 && el.scrollHeight > el.clientHeight + 100 && el.querySelectorAll('[role="button"]').length > 5
                    );
                }} else if (isDesc) {{
                    target = Array.from(document.querySelectorAll('*')).find(el => 
                        el.clientHeight > 200 && el.scrollHeight > el.clientHeight + 100 && el.innerText.includes('About the job')
                    );
                }}

                if (!target && '{safe_sel}') {{
                    target = document.querySelector('{safe_sel}');
                }}

                if (!target || target.scrollHeight <= target.clientHeight) {{
                    const scrollables = Array.from(document.querySelectorAll('div, main, section, ul, article')).filter(e => {{
                        const style = window.getComputedStyle(e);
                        const overflowY = style.overflowY;
                        return (overflowY === 'auto' || overflowY === 'scroll' || e.scrollHeight > e.clientHeight + 100) && e.clientHeight > 200;
                    }});
                    scrollables.sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
                    if (scrollables.length > 0) target = scrollables[0];
                }}

                if (target && target.scrollHeight > target.clientHeight) {{
                    target.scrollBy({{ top: {step}, behavior: 'smooth' }});
                }} else {{
                    window.scrollBy({{ top: {step}, behavior: 'smooth' }});
                }}
            }}""")
        except Exception:
            page.mouse.wheel(0, step)
        scrolled += step
        time.sleep(random.uniform(0.2, 0.4))

    # Небольшой обратный откат для естественности чтения
    time.sleep(random.uniform(0.2, 0.4))
    back_step = random.randint(100, 200)
    try:
        page.evaluate(f"""() => {{
            let target = null;
            const sel = '{safe_sel}'.toLowerCase();
            const isList = sel.includes('list') || sel.includes('search');
            const isDesc = sel.includes('job-details') || sel.includes('description') || sel.includes('about') || sel.includes('details');

            if (isList) {{
                target = Array.from(document.querySelectorAll('*')).find(el => 
                    el.clientHeight > 200 && el.scrollHeight > el.clientHeight + 100 && el.querySelectorAll('[role="button"]').length > 5
                );
            }} else if (isDesc) {{
                target = Array.from(document.querySelectorAll('*')).find(el => 
                    el.clientHeight > 200 && el.scrollHeight > el.clientHeight + 100 && el.innerText.includes('About the job')
                );
            }}
            if (!target && '{safe_sel}') target = document.querySelector('{safe_sel}');
            if (target && target.scrollHeight > target.clientHeight) {{
                target.scrollBy({{ top: -{back_step}, behavior: 'smooth' }});
            }} else {{
                window.scrollBy({{ top: -{back_step}, behavior: 'smooth' }});
            }}
        }}""")
    except Exception:
        page.mouse.wheel(0, -back_step)
    time.sleep(random.uniform(0.2, 0.4))

def human_type(input_element, text):
    """
    Быстрое и надежное заполнение поля ввода
    """
    try:
        input_element.fill(str(text), timeout=2000)
    except Exception:
        try:
            input_element.type(str(text), delay=25, timeout=2000)
        except Exception:
            try:
                val = str(text).replace("'", "\\'")
                input_element.evaluate(f"e => e.value = '{val}'")
            except Exception:
                pass

def build_linkedin_search_url(query, location="Worldwide", remote_only=False, easy_apply_only=False, time_filter="r86400", start=0):
    """
    Формирует корректный URL поисковой выдачи LinkedIn Jobs
    """
    params = [
        f"keywords={urllib.parse.quote_plus(query)}",
        f"location={urllib.parse.quote_plus(location)}",
        "sortBy=DD"
    ]
    if time_filter:
        params.append(f"f_TPR={time_filter}")
    if remote_only:
        params.append("f_WT=2")
    if easy_apply_only:
        params.append("f_AL=true")
    if start > 0:
        params.append(f"start={start}")
    return f"https://www.linkedin.com/jobs/search/?{'&'.join(params)}"

def extract_job_id_from_url(url: str) -> str:
    """Извлекает числовой ID вакансии из URL LinkedIn"""
    m = re.search(r'/view/(\d+)', url) or re.search(r'currentJobId=(\d+)', url) or re.search(r'jobId=(\d+)', url)
    return m.group(1) if m else url

def discard_easy_apply_modal(page):
    """
    Корректно закрывает и сбрасывает незавершенное модальное окно Easy Apply
    """
    try:
        dismiss_btns = [
            'dialog button[aria-label="Dismiss"]',
            'button[aria-label="Dismiss"]',
            '.jobs-easy-apply-modal button[aria-label="Dismiss"]',
            'div[role="dialog"] button[aria-label="Dismiss"]',
            'button[data-test-modal-close-btn]'
        ]
        for sel in dismiss_btns:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click()
                time.sleep(1)
                break

        # Подтверждение отмены
        discard_btns = [
            'button[data-control-name="discard_application"]',
            'button:has-text("Discard")',
            'button:has-text("Сбросить")',
            '[data-test-dialog-primary-btn]'
        ]
        for sel in discard_btns:
            d_btn = page.query_selector(sel)
            if d_btn and d_btn.is_visible():
                d_btn.click()
                time.sleep(1)
                break
    except Exception:
        pass

def ensure_linkedin_contact_phone(page, modal, lang="en", candidate_cfg=None):
    """
    Гарантирует строгое соблюдение единого правила для LinkedIn Easy Apply:
    - Зарубежные / Англоязычные вакансии (lang='en'):
        Код страны: Vietnam (+84)
        Номер телефона: 833018523 (или 83 3018523)
    - Российские компании (lang='ru'):
        Код страны: Russia (+7)
        Номер телефона: 9505421842
    Применяется ДО и ПОСЛЕ заполнения полей шага, исключая любые сбросы или несоответствия.
    """
    is_en = (lang == "en")
    target_country_code = "+84" if is_en else "+7"
    target_country_name = "vietnam" if is_en else "russia"
    target_number = "833018523" if is_en else "9505421842"
    forbidden_prefixes = ["+7", "950", "7950"] if is_en else ["+84", "83", "8483"]

    try:
        # 1. Поиск и настройка выпадающего списка кода страны
        country_select = (
            modal.query_selector('select[id*="phoneNumber-country" i]') or
            modal.query_selector('select[name*="country" i]') or
            modal.query_selector('select[aria-label*="country code" i]')
        )
        if not country_select:
            selects = modal.query_selector_all('select')
            for sel in selects:
                if not sel.is_visible():
                    continue
                sel_lbl = page.evaluate("""(el) => {
                    const id = el.id;
                    if (id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        } catch(e) {}
                    }
                    const p = el.closest('.fb-dash-form-element, div');
                    return p ? (p.querySelector('label')?.innerText || '') : '';
                }""", sel)
                if any(k in sel_lbl.lower() for k in ["country code", "phone country", "код страны"]):
                    country_select = sel
                    break

        if country_select and country_select.is_visible():
            curr_selected = page.evaluate("el => el.options[el.selectedIndex]?.text || ''", country_select)
            needs_change = (target_country_code not in curr_selected) and (target_country_name not in curr_selected.lower())
            if needs_change:
                options = country_select.query_selector_all('option')
                chosen_val = None
                chosen_lbl = None
                for opt in options:
                    t = opt.inner_text().strip()
                    val = opt.get_attribute("value") or t
                    if target_country_code in t or target_country_name in t.lower():
                        chosen_val = val
                        chosen_lbl = t
                        break
                if chosen_lbl:
                    try:
                        country_select.select_option(label=chosen_lbl)
                    except Exception:
                        country_select.select_option(value=chosen_val)
                    page.wait_for_timeout(300)
                    print(f"  📞 [LinkedIn Phone] Установлен код страны ({lang.upper()}): '{chosen_lbl}'")

        # 2. Поиск и настройка поля ввода номера телефона
        phone_input = (
            modal.query_selector('input[id*="phoneNumber-nationalNumber" i]') or
            modal.query_selector('input[type="tel"]')
        )
        if not phone_input:
            inputs = modal.query_selector_all('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"])')
            for inp in inputs:
                if not inp.is_visible():
                    continue
                inp_lbl = page.evaluate("""(el) => {
                    const id = el.id;
                    if (id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        } catch(e) {}
                    }
                    const p = el.closest('.fb-dash-form-element, .jobs-easy-apply-form-section__grouping, div');
                    return p ? (p.querySelector('label')?.innerText || '') : '';
                }""", inp)
                if any(k in inp_lbl.lower() for k in ["phone number", "mobile", "телефон", "phone"]):
                    phone_input = inp
                    break

        if phone_input and phone_input.is_visible():
            curr_val = (phone_input.input_value() or "").strip()
            clean_digits = re.sub(r'\D', '', curr_val)
            has_forbidden = any(curr_val.replace(" ", "").replace("-", "").startswith(pfx) for pfx in forbidden_prefixes)
            is_empty = not curr_val
            is_valid_en = is_en and ("833018523" in clean_digits or (clean_digits.startswith("83") and len(clean_digits) >= 9))
            is_valid_ru = (not is_en) and ("9505421842" in clean_digits or (clean_digits.startswith("950") and len(clean_digits) >= 10))

            if is_empty or has_forbidden or (is_en and not is_valid_en) or ((not is_en) and not is_valid_ru):
                phone_input.click()
                phone_input.fill("")
                phone_input.fill(target_number)
                page.wait_for_timeout(200)
                print(f"  📞 [LinkedIn Phone] Заполнен номер телефона ({lang.upper()}): '{target_number}'")
    except Exception as e:
        print(f"⚠️ [LinkedIn Phone] Ошибка проверки телефона: {e}")

def solve_field_answer(question_text: str, qa_cfg: dict, candidate_cfg: dict, llm_client, model_name: str, resume_text: str, options: list = None, input_type: str = "text", lang: str = "en") -> str:
    """
    Интеллектуальный ответ на вопросы анкеты LinkedIn Easy Apply:
    100% нейросетевой подход (AI-First) без спагетти-регулярок и без поиска по ключевым словам.
    Локальная нейросеть (Qwen3.5-9B) анализирует семантику вопроса и формирует точный ответ
    на основе базы проверенных знаний qa_answers.json и досье соискателя.
    """
    return answer_screening_question(
        client=llm_client,
        model_name=model_name,
        question_text=question_text,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        options=options,
        input_type=input_type,
        lang=lang
    )

def handle_linkedin_easy_apply(page, candidate_cfg, qa_cfg, llm_client, model_name, resume_text, vacancy_title="", company="", lang="en"):
    """
    Интеллектуальный пошаговый обработчик модального окна LinkedIn Easy Apply:
    - Проходит все шаги анкеты (контакты, резюме, вопросы скрининга, Review)
    - Заполняет текстовые поля, числа, радиокнопки, дропдауны и прикрепляет резюме
    - Проверяет отсутствие ошибок валидации перед нажатием 'Next' / 'Submit'
    - Подтверждает отправку и закрывает модальное окно
    """
    if not lang or lang not in ["ru", "en"]:
        has_cyrillic = bool(re.search(r'[а-яА-ЯёЁ]', vacancy_title + " " + company))
        lang = "ru" if has_cyrillic else "en"

    max_steps = 10
    pdf_path = candidate_cfg.get("cv_files", {}).get(lang, candidate_cfg.get("cv_files", {}).get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf"))
    step_logs = []

    print(f"🚀 [Easy Apply] Начинаем пошаговое прохождение формы для {company} - {vacancy_title} (Язык: {lang.upper()})...")

    for step_num in range(1, max_steps + 1):
        time.sleep(1.2)

        # Проверяем, открыто ли модальное окно (HTML5 <dialog>, [role="dialog"], или класс modal)
        modal = (
            page.query_selector('dialog[open]') or
            page.query_selector('dialog') or
            page.query_selector('[role="dialog"]') or
            page.query_selector('[role="alertdialog"]') or
            page.query_selector('.jobs-easy-apply-modal') or
            page.query_selector('div[class*="modal" i]')
        )
        if not modal or not modal.is_visible():
            # Возможно, форма уже отправлена
            success_text = page.query_selector('*:has-text("Application submitted"), *:has-text("Your application was sent")')
            if success_text and success_text.is_visible():
                print("🎉 [Easy Apply] Обнаружено сообщение об успешной отправке отклика!")
                discard_easy_apply_modal(page)
                step_logs.append("🎉 Обнаружено сообщение об успешной отправке отклика.")
                return True, "Отклик успешно отправлен через LinkedIn Easy Apply", step_logs
            step_logs.append("⚠️ Модальное окно Easy Apply закрылось неожиданно.")
            return False, "Модальное окно Easy Apply закрылось неожиданно", step_logs

        print(f"📋 [Easy Apply] Шаг {step_num}...")
        step_logs.append(f"• Шаг {step_num}: открыта страница формы Easy Apply")

        # 1. Интеллектуальная верификация шага резюме (Resume Step)
        resume_check = page.evaluate("""(root) => {
            const radios = Array.from(root.querySelectorAll('input[type="radio"]'));
            const cards = Array.from(root.querySelectorAll('[data-test-document-upload-card], .jobs-document-upload-redesign, .jobs-document-upload'));
            const checkedRadio = root.querySelector('input[type="radio"]:checked');
            const selectedCard = root.querySelector('.jobs-document-upload-redesign--selected, [data-test-document-upload-card][aria-checked="true"], [data-test-document-upload-card].is-selected');
            
            const hasExisting = radios.length > 0 || cards.length > 0;
            const isSelected = !!checkedRadio || !!selectedCard;
            return {
                has_existing: hasExisting,
                is_selected: isSelected,
                count: radios.length || cards.length
            };
        }""", modal)

        if resume_check.get("has_existing"):
            if resume_check.get("is_selected"):
                print(f"  📎 [Easy Apply] В аккаунте доступно {resume_check.get('count')} резюме. Резюме уже выбрано по умолчанию.")
            else:
                print(f"  📎 [Easy Apply] Выбираем верхнее резюме из {resume_check.get('count')} доступных...")
                page.evaluate("""(root) => {
                    const firstRadio = root.querySelector('input[type="radio"]');
                    if (firstRadio) {
                        firstRadio.click();
                        firstRadio.checked = true;
                        firstRadio.dispatchEvent(new Event('change', { bubbles: true }));
                        return;
                    }
                    const firstCard = root.querySelector('[data-test-document-upload-card], .jobs-document-upload-redesign, .jobs-document-upload');
                    if (firstCard) firstCard.click();
                }""", modal)
                page.wait_for_timeout(300)
        else:
            # Только если в профиле нет ни одного резюме — загружаем файл
            file_inputs = modal.query_selector_all('input[type="file"]')
            for finp in file_inputs:
                if os.path.exists(pdf_path):
                    try:
                        finp.set_input_files(pdf_path)
                        print(f"  📎 [Easy Apply] Загружен файл резюме: {pdf_path}")
                        page.wait_for_timeout(1000)
                    except Exception as e_file:
                        print(f"  ⚠️ [Easy Apply] Ошибка прикрепления резюме: {e_file}")

        # 3. ЕДИНЫЙ НЕЙРОСЕТЕВОЙ ШАГОВЫЙ ПРОЦЕССОР (100% AI-First: Semantic LLM + Playwright + Computer Vision)
        # 0% эвристик, 0% ключевых слов:
        # Нейросеть (Qwen 3.5 9B) оценивает весь экран целиком в контексте резюме и базы Q&A,
        # Playwright применяет решения в строгом порядке зависимостей (Select -> Radio -> Input -> Textarea -> Checkbox),
        # а Компьютерное зрение (Qwen2.5-VL) подтверждает отсутствие ошибок перед переходом.
        cfg_local = load_json(CONFIG_PATH, {})
        v_model = cfg_local.get("vision_model", "qwen2.5-vl-7b-instruct")
        from form_auditor import process_and_fill_step_neural

        is_step_valid, audit_msg, audit_step_logs = process_and_fill_step_neural(
            page=page,
            container=modal,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            step_num=step_num,
            vision_model=v_model,
            lang=lang
        )
        step_logs.extend(audit_step_logs)

        if not is_step_valid:
            print(f"⛔ [Easy Apply] Переход заблокирован! На шаге {step_num} остались нерешенные противоречия или ошибки: {audit_msg}")
            step_logs.append(f"⛔ Переход заблокирован аудитором: {audit_msg}")
            discard_easy_apply_modal(page)
            return False, f"Шаг {step_num} заблокирован аудитором: {audit_msg}", step_logs

        if page.is_closed():
            step_logs.append("⚠️ Страница была закрыта.")
            return False, "Страница была закрыта во время обработки формы", step_logs

        # Обновляем активный диалог перед выбором действия
        modal = (
            page.query_selector('dialog[open]') or
            page.query_selector('dialog') or
            page.query_selector('[role="dialog"]') or
            page.query_selector('.jobs-easy-apply-modal') or
            modal
        )

        from form_auditor import neural_select_modal_action_button
        action_btn, action_type, act_reason = neural_select_modal_action_button(
            page=page,
            modal=modal,
            llm_client=llm_client,
            model_name=model_name,
            step_num=step_num
        )

        if not action_btn:
            print(f"⚠️ [Easy Apply] Не найдена кнопка перехода на шаге {step_num}: {act_reason}")
            discard_easy_apply_modal(page)
            step_logs.append(f"⚠️ Не найдена кнопка перехода: {act_reason}")
            return False, f"Не удалось найти кнопку перехода: {act_reason}", step_logs

        btn_txt = action_btn.inner_text().strip() or action_btn.get_attribute("aria-label") or action_type
        print(f"🎯 [Easy Apply] Нейросеть выбрала действие: '{btn_txt}' -> {action_type} ({act_reason})")

        # 4. Если достигнут финальный шаг отправки (Submit)
        if action_type == "submit":
            print("📝 [Easy Apply] Достигнут финальный шаг Submit. Отправляем заявку...")
            step_logs.append(f"📝 Нажимаем '{btn_txt}' (финальная отправка заявки)...")
            try:
                action_btn.click(timeout=3000)
            except Exception:
                action_btn.evaluate("e => e.click()")
            time.sleep(2.5)

            # Проверяем подтверждение через DOM и мультимодальный Vision аудит
            success_text = page.query_selector('*:has-text("Application submitted"), *:has-text("Your application was sent")')
            if success_text and success_text.is_visible():
                print("🎉 [Easy Apply] Вакансия успешно отправлена (подтверждено текстом на странице)!")
                discard_easy_apply_modal(page)
                step_logs.append("🎉 Вакансия успешно отправлена (Application submitted).")
                return True, "Отклик успешно отправлен через LinkedIn Easy Apply", step_logs

            # Визуальный аудит с защитой от ложных срабатываний
            cfg_local = load_json(CONFIG_PATH, {})
            v_model = cfg_local.get("vision_model", "qwen2.5-vl-7b-instruct")
            is_sub, proof, reason = audit_submission_visual_proof(page, llm_client, vision_model=v_model, text_model=model_name)
            if is_sub and proof.lower() != "none":
                print(f"🎉 [Easy Apply] Вакансия успешно отправлена (подтверждено Vision: '{proof}')!")
                discard_easy_apply_modal(page)
                step_logs.append(f"🎉 Вакансия успешно отправлена (Vision proof: {proof}).")
                return True, f"Отклик успешно отправлен через LinkedIn Easy Apply ({proof})", step_logs

            if "validation error" in reason.lower() or "ошибк" in reason.lower():
                print(f"⚠️ [Easy Apply] Ошибка отправки: {reason}")
                step_logs.append(f"⚠️ Ошибка отправки: {reason}")
                return False, f"Ошибка валидации при отправке в LinkedIn: {reason}", step_logs

            done_btn = page.query_selector('button:has-text("Done"), button[aria-label="Dismiss"]')
            if done_btn and done_btn.is_visible():
                done_btn.click()
                time.sleep(1)
                step_logs.append("🎉 Кнопка Done подтверждена.")
                return True, "Отклик отправлен (кнопка Done подтверждена)", step_logs

            step_logs.append(f"⚠️ Отправка не подтверждена аудитором ({reason}).")
            return False, f"Отправка не подтверждена аудитором ({reason})", step_logs

        # 5. Переход к следующему шагу (Next / Review)
        print(f"  ➡️ Нажимаем кнопку '{btn_txt}' (переход к шагу {step_num + 1})...")
        step_logs.append(f"  ➡️ Нажата кнопка '{btn_txt}' ({action_type})")
        try:
            action_btn.click(timeout=3000)
        except Exception:
            try:
                action_btn.evaluate("e => e.click()")
            except Exception:
                pass
        time.sleep(2.0)

    discard_easy_apply_modal(page)
    step_logs.append(f"🛑 Превышено максимальное число шагов ({max_steps}). Форма не перешла к шагу отправки.")
    return False, f"Превышено максимальное число шагов ({max_steps}) в Easy Apply", step_logs

def run_linkedin_agent():
    parser = argparse.ArgumentParser(description="Автопилот поиска и отклика на вакансии в LinkedIn")
    parser.add_argument("--query", type=str, default=None, help="Поисковый запрос (например: 'Java Developer')")
    parser.add_argument("--location", type=str, default=None, help="Локация поиска (например: 'Worldwide', 'Cyprus')")
    parser.add_argument("--remote-only", action="store_true", default=None, help="Искать только Full Remote вакансии")
    parser.add_argument("--easy-apply-only", action="store_true", default=None, help="Откликаться только на вакансии с Easy Apply")
    parser.add_argument("--headless", action="store_true", default=None, help="Запуск в фоновом headless режиме")
    parser.add_argument("--headful", "--no-headless", action="store_true", default=False, help="Запуск с видимым окном браузера")
    parser.add_argument("--max-apps", type=int, default=None, help="Максимум откликов за один прогон")
    parser.add_argument("--job-url", type=str, default=None, help="Целевой URL конкретной вакансии для точечного отклика (например: https://www.linkedin.com/jobs/view/4488382735/)")
    parser.add_argument("--period", type=str, default=None, help="Период поиска вакансий (1, 2, 3, 7, 14, 21, 30 или all)")
    parser.add_argument("--substage", choices=["easy", "ats", "all"], default=None, help="Выбор подэтапа: easy (только Easy Apply), ats (только сторонние сайты ATS), all")
    args = parser.parse_args()

    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    if args.headful:
        is_headless = False
    elif args.headless is not None:
        is_headless = args.headless

    cfg = load_json(CONFIG_PATH, {})
    qa_cfg = load_json(QA_PATH, {})

    if args.substage == "ats":
        print("\n" + "=" * 80)
        print("🌐 [LinkedIn Substage] Запуск пакетных откликов на сторонних сайтах компании (ATS)...")
        print("=" * 80)
        from ats_handler import process_ats_queue
        from browser_streamer import BrowserStreamer
        streamer = BrowserStreamer(stage_name="LinkedIn ATS")
        with sync_playwright() as p:
            sent = process_ats_queue(
                streamer=streamer,
                playwright_instance=p,
                is_headless=is_headless,
                candidate_cfg=cfg.get("candidate", {}),
                qa_cfg=qa_cfg,
                source="linkedin"
            )
        print(f"🏁 [LinkedIn ATS] Обработка завершена. Успешно отправлено: {sent}")
        return

    history = db.get_all_vacancies()
    applied_urls = set()
    seen_session_job_ids = set()
    for h in history:
        status_l = (h.get("status", "") or "").lower()
        # Учитываем ранее обработанные, только если они действительно успешно отправлены или пропущены по скору
        is_success = ("успешн" in status_l or "отправлен" in status_l) and ("не отправлен" not in status_l) and ("ошибк" not in status_l)
        is_skipped = "пропущен" in status_l
        if is_success or is_skipped:
            u = h.get("url", "")
            if u:
                applied_urls.add(u)
                applied_urls.add(extract_job_id_from_url(u))

    linkedin_cfg = cfg.get("linkedin", {})
    search_queries = [args.query] if args.query else linkedin_cfg.get("search_queries", ["Java Developer", "Kotlin Developer"])
    locations = [args.location] if args.location else linkedin_cfg.get("locations", ["Worldwide", "Cyprus", "Serbia", "Georgia", "Armenia", "United Arab Emirates"])
    remote_only = args.remote_only if args.remote_only is not None else linkedin_cfg.get("remote_only", False)
    easy_apply_only = True if args.substage == "easy" else (args.easy_apply_only if args.easy_apply_only is not None else linkedin_cfg.get("easy_apply_only", False))
    max_apps = args.max_apps or linkedin_cfg.get("max_applications_per_run", 25)
    if args.period:
        p_str = str(args.period).lower().strip()
        if p_str in ["1", "2", "3"]:
            time_filter = "r86400"
        elif p_str in ["7", "14"]:
            time_filter = "r604800"
        elif p_str in ["21", "30"]:
            time_filter = "r2592000"
        elif p_str in ["all", "inf", "infinite", "0", "none"]:
            time_filter = None
        else:
            time_filter = "r86400"
    else:
        time_filter = linkedin_cfg.get("time_filter", "r86400")
    min_score = cfg.get("min_fit_score", 7)

    candidate_cfg = cfg.get("candidate", {})
    resume_text = cfg.get("resume", "")
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    lm_studio_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    llm_client = get_llm_client(lm_studio_url)

    cover_letters = cfg.get("cover_letters", {})
    default_letter_en = cover_letters.get("en", "")
    pdf_path_en = cfg.get("cv_files", {}).get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")

    print("\n" + "=" * 80)
    print("🚀 ЗАПУСК ИНТЕЛЛЕКТУАЛЬНОГО АГЕНТА LINKEDIN ДЛЯ JAVA / KOTLIN РАЗРАБОТЧИКА")
    print(f"👤 Кандидат: {candidate_cfg.get('name_en', 'Aleksandr Lindemann')}")
    print(f"🎯 Запросы: {search_queries}")
    print(f"🌍 Локации: {locations}")
    print(f"🏠 Только удаленка: {'Да' if remote_only else 'Нет (Удаленка + Релокация)'}")
    print(f"⚡ Только Easy Apply: {'Да' if easy_apply_only else 'Нет (Easy Apply + ATS Handler)'}")
    print(f"📊 Минимальный скор: {min_score}/10 | Лимит откликов: {max_apps}")
    print("=" * 80 + "\n")

    cleanup_stale_singleton_lock(LINKEDIN_USER_DATA_DIR)

    applied_count = 0
    skipped_count = 0

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=LINKEDIN_USER_DATA_DIR,
            channel="chrome",
            headless=is_headless,
            chromium_sandbox=True,
            viewport={"width": 1080, "height": 1920},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            locale="en-US",
            timezone_id="Europe/Moscow",
            ignore_default_args=["--enable-automation"],
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized",
                "--test-type"
            ]
        )

        context.add_init_script("""
            const _origOpen = window.open;
            window.open = function(url, target, features) {
                return _origOpen.call(this, url, target || '_blank');
            };
            window.close = function() {
                console.log('[Autopilot] Intercepted window.close() call');
            };
        """)

        page = context.pages[0] if context.pages else context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

        # Восстановление сохраненной сессии LinkedIn из auth_state
        auth_file = os.path.abspath("./linkedin_auth_state.json")
        if os.path.exists(auth_file):
            try:
                with open(auth_file, "r", encoding="utf-8") as f_st:
                    saved_st = json.load(f_st)
                    if "cookies" in saved_st and saved_st["cookies"]:
                        context.add_cookies(saved_st["cookies"])
                        print(f"🔑 [LINKEDIN] Авторизационные куки LinkedIn загружены ({len(saved_st['cookies'])} шт.)")
            except Exception as e_cook:
                print(f"⚠️ [LINKEDIN] Ошибка загрузки cookies LinkedIn: {e_cook}")

        streamer = BrowserStreamer(stage_name="LinkedIn")
        streamer.attach(page, context)

        # 1. Проверяем авторизацию
        print("🌐 Открываем LinkedIn Jobs для проверки сессии...")
        try:
            page.goto("https://www.linkedin.com/jobs", wait_until="domcontentloaded", timeout=45000)
            time.sleep(2)
        except Exception as e:
            print(f"⚠️ Ошибка загрузки LinkedIn: {e}")

        if not is_linkedin_logged_in(page):
            print("\n" + "❌ " * 20)
            print("⚠️ ВЫ НЕ АВТОРИЗОВАНЫ В LINKEDIN!")
            print("👉 Пожалуйста, запустите сначала скрипт авторизации:")
            print("   ./run_linkedin_login.sh")
            print("❌ " * 20 + "\n")
            context.close()
            return

        print("✅ Сессия LinkedIn активна. Начинаем поиск вакансий...\n")

        search_targets = []
        if args.job_url:
            print(f"🎯 Точечный режим: отклик на конкретную вакансию: {args.job_url}")
            t_id = extract_job_id_from_url(args.job_url)
            applied_urls.discard(args.job_url)
            if t_id:
                applied_urls.discard(t_id)
            search_targets.append(("Target Vacancy", "Direct", None, [{
                "idx": 0,
                "job_id": t_id,
                "component_key": "",
                "url": args.job_url,
                "title": "Senior Backend Developer",
                "company": "Employer",
                "has_easy_apply": False,
                "mode": "direct"
            }]))
        else:
            for query in search_queries:
                for loc in locations:
                    search_url = build_linkedin_search_url(
                        query=query,
                        location=loc,
                        remote_only=remote_only,
                        easy_apply_only=easy_apply_only,
                        time_filter=time_filter
                    )
                    search_targets.append((query, loc, search_url, None))

        for query, loc, search_url, static_cards in search_targets:
            if applied_count >= max_apps:
                break

            if static_cards is not None:
                job_cards_data = static_cards
            else:
                print("\n" + "=" * 70)
                print(f"🔍 Поиск: '{query}' | Локация: '{loc}'")
                print(f"🔗 URL: {search_url}")
                print("=" * 70)

                try:
                    page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
                    time.sleep(random.uniform(2.0, 3.5))
                except Exception as e:
                    print(f"⚠️ Ошибка открытия поискового URL: {e}")
                    continue

                check_and_solve_captcha(page, "Страница поиска LinkedIn")
                dismiss_cookie_banners(page)

                # Прокручиваем левую панель со списком вакансий для подгрузки карточек
                print("📜 Плавный скролл поисковой выдачи для ленивой подгрузки вакансий...")
                human_scroll(page, target_selector="list", total_pixels=1500)

                # Собираем карточки вакансий
                job_cards_data = page.evaluate("""() => {
                    const items = [];
                    // 1. Поиск современных SDUI карточек LinkedIn
                    const allButtons = Array.from(document.querySelectorAll('[role="button"]')).filter(el => {
                        const compKey = el.getAttribute('componentkey') || '';
                        return compKey.includes('job-card-component-ref-');
                    });

                    if (allButtons.length > 0) {
                        allButtons.forEach((b, idx) => {
                            b.setAttribute('data-agent-card-idx', String(idx));
                            const compKey = b.getAttribute('componentkey') || '';
                            const m = compKey.match(/job-card-component-ref-(\\d+)/) || compKey.match(/(\\d+)/);
                            const jobId = m ? m[1] : '';

                            const lines = b.innerText.split('\\n').map(l => l.trim()).filter(Boolean);
                            let title = lines[0] || '';
                            let company = lines[1] || '';
                            if (title.startsWith('Selected,') && lines.length > 2) {
                                title = lines[1];
                                company = lines[2];
                            }
                            const hasEasyApply = b.innerText.includes('Easy Apply');
                            items.push({
                                idx: idx,
                                job_id: jobId,
                                component_key: compKey,
                                url: jobId ? `https://www.linkedin.com/jobs/view/${jobId}/` : '',
                                title: title,
                                company: company,
                                has_easy_apply: hasEasyApply,
                                mode: 'sdui_button'
                            });
                        });
                        return items;
                    }

                    // 2. Фолбэк для классической разметки ссылок
                    const seen = new Set();
                    const links = document.querySelectorAll('a[href*="/jobs/view/"], a[data-control-id]');
                    for (const a of links) {
                        let href = a.getAttribute('href') || '';
                        if (!href.includes('/jobs/view/')) continue;
                        href = href.split('?')[0];
                        if (seen.has(href)) continue;
                        seen.add(href);

                        const card = a.closest('.job-card-container, li');
                        let title = (a.innerText || '').trim().replace(/\\s+/g, ' ');
                        let company = '';
                        let hasEasyApply = false;
                        if (card) {
                            const compEl = card.querySelector('.job-card-container__primary-description, .artdeco-entity-lockup__subtitle, a[href*="/company/"]');
                            if (compEl) company = compEl.innerText.trim();
                            const ea = card.querySelector('.job-card-container__apply-method, [aria-label*="Easy Apply"], span:has-text("Easy Apply")');
                            if (ea || card.innerText.includes('Easy Apply')) hasEasyApply = true;
                        }
                        const m = href.match(/view\\/(\\d+)/);
                        const jId = m ? m[1] : '';
                        items.push({
                            idx: items.length,
                            job_id: jId,
                            component_key: '',
                            url: href,
                            title: title,
                            company: company,
                            has_easy_apply: hasEasyApply,
                            mode: 'classic_link'
                        });
                    }
                    return items;
                }""")

                print(f"📋 Найдено вакансий в выдаче: {len(job_cards_data)}")

            for j_item in job_cards_data:
                if applied_count >= max_apps:
                    print(f"🛑 Достигнут лимит откликов за сессию ({max_apps}). Завершаем.")
                    break

                mode = j_item.get("mode", "sdui_button")
                card_idx = j_item.get("idx")
                job_id = j_item.get("job_id", "")
                comp_key = j_item.get("component_key", "")
                vac_url = j_item.get("url") or (f"https://www.linkedin.com/jobs/view/{job_id}/" if job_id else page.url)
                fallback_title = j_item.get("title", "Java Developer")
                fallback_company = j_item.get("company", "LinkedIn Employer")
                fallback_ea = j_item.get("has_easy_apply", False)

                # 1. Быстрая проверка истории откликов ДО клика
                if mode != "direct" and ((vac_url and vac_url in applied_urls) or (job_id and job_id in applied_urls) or (job_id and job_id in seen_session_job_ids)):
                    print(f"⏩ Уже откликались ранее или рассматривали в этой сессии: {vac_url}")
                    continue

                if job_id:
                    seen_session_job_ids.add(job_id)

                # Если включен режим только Easy Apply, а на карточке его нет - быстрый пропуск
                if easy_apply_only and not fallback_ea:
                    continue

                print("\n" + "-" * 65)
                print(f"🎯 Анализируем вакансию: {vac_url}")

                # Выбираем карточку в левом списке: прокручиваем к ней и кликаем
                if mode == "sdui_button":
                    clicked = page.evaluate("""(data) => {
                        let el = null;
                        if (data.component_key) {
                            el = document.querySelector(`[componentkey="${CSS.escape(data.component_key)}"]`);
                        }
                        if (!el) {
                            el = document.querySelector(`[data-agent-card-idx="${data.idx}"]`);
                        }
                        if (el) {
                            el.scrollIntoView({ behavior: 'instant', block: 'center' });
                            el.click();
                            return true;
                        }
                        return false;
                    }""", {"component_key": comp_key, "idx": card_idx})

                    if not clicked:
                        print(f"⚠️ Не удалось найти элемент карточки {card_idx} ({comp_key})")
                        continue
                    time.sleep(random.uniform(1.8, 2.5))
                else:
                    try:
                        page.goto(vac_url, wait_until="domcontentloaded", timeout=35000)
                        time.sleep(random.uniform(1.5, 2.5))
                    except Exception as e:
                        print(f"⚠️ Ошибка загрузки вакансии: {e}")
                        continue

                # 2. Разворачиваем полное описание перед чтением и скроллом
                try:
                    show_more_btn = page.query_selector(
                        'button.jobs-description__footer-button, '
                        'button[aria-label*="Show more" i], '
                        'button[aria-label*="See more" i], '
                        'button:has-text("Show more"), '
                        'button:has-text("See more"), '
                        'button:has-text("Показать больше"), '
                        '.jobs-description button[aria-expanded="false"]'
                    )
                    if show_more_btn and show_more_btn.is_visible():
                        try:
                            show_more_btn.click()
                        except Exception:
                            show_more_btn.evaluate("el => el.click()")
                        time.sleep(0.5)
                except Exception:
                    pass

                # 3. Плавный скролл правого блока описания для эмуляции чтения
                print("👁️ Имитация чтения вакансии (плавный скролл вниз)...")
                human_scroll(page, target_selector="job-details description", total_pixels=1000)

                # 3. Извлекаем данные вакансии и кнопки отклика СТРОГО ИЗ ПРАВОГО БЛОКА
                pane_data = page.evaluate("""() => {
                    const rightPane = Array.from(document.querySelectorAll('*')).find(el => {
                        const h = el.clientHeight;
                        return h > 200 && el.scrollHeight > h + 100 && el.innerText.includes('About the job');
                    }) || document.body;

                    const isApplied = (
                        rightPane.innerText.includes('Application submitted') ||
                        rightPane.innerText.includes('Applied') ||
                        !!rightPane.querySelector('.jobs-s-apply__status, [aria-label*="Applied"]')
                    );

                    let company = '';
                    let title = '';
                    const compEl = rightPane.querySelector('a[href*="/company/"], .job-details-jobs-unified-top-card__company-name');
                    if (compEl) company = compEl.innerText.trim();

                    const titleEl = rightPane.querySelector('.job-details-jobs-unified-top-card__job-title, h1');
                    if (titleEl && !titleEl.innerText.includes('notification')) {
                        title = titleEl.innerText.trim();
                    }

                    const descEl = rightPane.querySelector('div[id*="JobDetails_AboutTheJob"], article, #job-details') || rightPane;
                    const desc = descEl ? descEl.innerText.trim() : rightPane.innerText.slice(0, 4000);

                    // Ищем кнопки отклика СТРОГО ВНУТРИ rightPane
                    // 1. Easy Apply
                    const eaBtn = Array.from(rightPane.querySelectorAll('button, a')).find(b => {
                        const txt = (b.innerText || '').trim();
                        const aria = (b.getAttribute('aria-label') || '').trim();
                        return (txt === 'Easy Apply' || aria === 'Easy Apply to this job' || aria.startsWith('Easy Apply to')) &&
                               !aria.includes('Filter');
                    });

                    // 2. External Apply
                    const extBtn = Array.from(rightPane.querySelectorAll('a, button')).find(b => {
                        const txt = (b.innerText || '').trim();
                        const aria = (b.getAttribute('aria-label') || '').trim();
                        return (
                            aria.includes('Apply on company website') ||
                            (txt === 'Apply' && b.tagName === 'A') ||
                            (aria.includes('Apply') && !aria.includes('Easy Apply') && !aria.includes('Filter'))
                        );
                    });

                    // Помечаем найденные кнопки уникальными атрибутами для точного клика
                    if (eaBtn) eaBtn.setAttribute('data-agent-apply-type', 'easy');
                    if (extBtn) extBtn.setAttribute('data-agent-apply-type', 'external');

                    return {
                        isApplied: isApplied,
                        company: company,
                        title: title,
                        description: desc,
                        hasEasyApply: !!eaBtn,
                        hasExternalApply: !!extBtn
                    };
                }""")

                # Проверяем статус "Уже откликнулись"
                if mode != "direct" and pane_data.get("isApplied"):
                    print("ℹ️ На LinkedIn уже стоит статус 'Applied' (уже откликались ранее).")
                    applied_urls.add(vac_url)
                    if job_id:
                        applied_urls.add(job_id)
                    continue

                title = pane_data.get("title") or fallback_title
                company = pane_data.get("company") or fallback_company
                if not title or len(title) > 90 or "notification" in title.lower():
                    title = fallback_title
                if not company:
                    company = fallback_company

                desc_el = page.query_selector('#job-details, .jobs-description__content, article.jobs-description__container')
                description = pane_data.get("description") or (desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3500])

                print(f"🏢 Компания: {company} | Вакансия: {title}")

                # 4. Интеллектуальная оценка вакансии через LLM
                print(f"⚡ Оценка соответствия через локальную {model_name} (стек, удаленка/релокация, язык B2, шансы русскоязычного кандидата)...")
                analysis = analyze_linkedin_vacancy(
                    client=llm_client,
                    model_name=model_name,
                    vacancy_title=title,
                    company_name=company,
                    vacancy_text=description,
                    resume_text=resume_text,
                    candidate_cfg=candidate_cfg
                )
                score = analysis.get("fit_score")
                verdict = analysis.get("verdict", "")
                stats = analysis.get("llm_stats", {})
                vac_lang = analysis.get("language", "en")
                if vac_lang not in ("ru", "en"):
                    vac_lang = "en"

                if analysis.get("is_error") or score is None:
                    print(f"🛑 [Сбой нейросети] Вакансия '{title}' не была проанализирована моделью: {verdict}")
                    print("ℹ️ Согласно правилам проекта, автоматическая отбраковка без участия LLM запрещена. Вакансия пропускается без записи в историю.")
                    continue

                match_lvl = analysis.get("match_level") or (
                    "🟢 ИДЕАЛЬНО (9-10/10)" if score >= 9 else (
                        "🟡 ХОРОШО (7-8/10)" if score >= 7 else (
                            "🟠 СОМНИТЕЛЬНО (5-6/10)" if score >= 5 else "🔴 НЕ ПОДХОДИТ (1-4/10)"
                        )
                    )
                )
                is_target = analysis.get("is_target_stack", analysis.get("is_primary_stack", True))
                st_verdict = analysis.get("stack_verdict") or ("Java / Kotlin / AI Backend (целевой стек)" if is_target else "Стек не совпадает")
                wf = analysis.get("work_format", "")
                wf_desc = analysis.get("work_format_desc") or wf or "н/д"
                rel_desc = analysis.get("relocation_desc") or (
                    "Удаленка без релокации"
                    if wf in ("global_remote", "b2b_contractor", "remote")
                    else "Требуется релокация / проверка визовых условий"
                )
                lang_ok = analysis.get("english_and_local_lang_ok", True)
                lang_desc = "Подходит (B2 English достаточен)" if lang_ok else "Барьер (требуется Native/C2 или локальный язык)"
                ru_desc = "Да" if analysis.get("is_russian_friendly") else "Международная англоязычная среда"
                if analysis.get("russian_bonus_desc"):
                    ru_desc += f" ({analysis.get('russian_bonus_desc')})"

                print("─" * 70)
                print(f"🎯 СТЕПЕНЬ СООТВЕТСТВИЯ: {match_lvl} (Оценка: {score}/10)")
                print(f"🛠️ Стек технологий:     {st_verdict}")
                print(f"🏠 Формат работы:       {wf_desc}")
                print(f"✈️ Релокация и виза:    {rel_desc}")
                print(f"🗣️ Языковой барьер:     {lang_desc}")
                print(f"🇷🇺 Шансы соискателя:    {ru_desc}")
                print(f"💡 Вердикт рекрутера:   {verdict}")
                print("─" * 70)
                if stats and stats.get("speed_tok_s"):
                    print(f"📊 Метрики LLM: {stats.get('completion_tokens', 0)} токенов за {stats.get('time_sec', 0)}с ({stats.get('speed_tok_s', 0)} т/с)")

                if score < min_score:
                    print(f"⏭️ Пропуск: оценка {score} < {min_score}. Причина: {verdict}")
                    applied_urls.add(vac_url)
                    if job_id:
                        applied_urls.add(job_id)
                    log_application(
                        platform="LinkedIn",
                        title=title,
                        company=company,
                        url=vac_url,
                        score=score,
                        lang=vac_lang,
                        status="Пропущено",
                        reason=f"Низкий скор ({score}/{min_score}): {verdict}",
                        verdict=verdict
                    )
                    skipped_count += 1
                    continue

                print(f"✅ Оценка {score} >= {min_score}! Переходим к отклику...")

                # 5. Определяем метод отклика: Easy Apply или внешний ATS (строго из правого блока)
                easy_apply_btn = page.query_selector('[data-agent-apply-type="easy"]')
                external_apply_btn = page.query_selector('[data-agent-apply-type="external"]')

                success = False
                apply_reason = ""
                apply_type = ""
                step_logs = []

                if easy_apply_btn and easy_apply_btn.is_visible():
                    apply_type = "Easy Apply"
                    print("⚡ Обнаружена кнопка 'Easy Apply'. Открываем модальное окно...")
                    try:
                        easy_apply_btn.click()
                    except Exception:
                        easy_apply_btn.evaluate("e => e.click()")
                    time.sleep(1.5)

                    easy_res = handle_linkedin_easy_apply(
                        page=page,
                        candidate_cfg=candidate_cfg,
                        qa_cfg=qa_cfg,
                        llm_client=llm_client,
                        model_name=model_name,
                        resume_text=resume_text,
                        vacancy_title=title,
                        company=company,
                        lang=vac_lang
                    )
                    if isinstance(easy_res, tuple) and len(easy_res) == 3:
                        success, apply_reason, step_logs = easy_res
                    else:
                        success, apply_reason = easy_res
                        step_logs = []

                elif external_apply_btn and external_apply_btn.is_visible() and not easy_apply_only:
                    apply_type = "External ATS"
                    print("🌐 Кнопки Easy Apply нет. Обнаружена кнопка внешнего перехода 'Apply'...")
                    ext_href = external_apply_btn.get_attribute("href")

                    # Если ссылка спрятана за модальным окном перехода LinkedIn
                    if not ext_href or "http" not in ext_href:
                        try:
                            dialog_link = page.locator('div[role="dialog"] a[href*="http"], .artdeco-modal a[href*="http"]').first
                            if dialog_link.count() > 0:
                                ext_href = dialog_link.get_attribute("href")
                        except Exception:
                            pass

                    if not ext_href or "http" not in ext_href:
                        try:
                            with context.expect_page(timeout=5000) as new_page_info:
                                external_apply_btn.click()
                            temp_tab = new_page_info.value
                            temp_tab.wait_for_load_state("domcontentloaded", timeout=10000)
                            ext_href = temp_tab.url
                            temp_tab.close()
                        except Exception:
                            pass

                    if ext_href and "http" in ext_href:
                        if "linkedin.com/jobs/view/externalApply" in ext_href or "url=" in ext_href:
                            try:
                                import urllib.parse
                                parsed_u = urllib.parse.urlparse(ext_href)
                                qs = urllib.parse.parse_qs(parsed_u.query)
                                if "url" in qs:
                                    ext_href = qs["url"][0]
                            except Exception:
                                pass

                        ai_letter = analysis.get("cover_letter", "").strip()
                        fallback_letter = cover_letters.get(vac_lang, default_letter_en)
                        chosen_letter = ai_letter if (ai_letter and len(ai_letter) > 20) else fallback_letter
                        chosen_pdf = cfg.get("cv_files", {}).get(vac_lang, pdf_path_en)

                        db.add_to_multichannel_queue(
                            source="linkedin",
                            channel_type="ats",
                            target=ext_href,
                            title=title,
                            company=company,
                            cover_letter=chosen_letter,
                            pdf_path=chosen_pdf,
                            score=score,
                            lang=vac_lang,
                            vac_url=vac_url
                        )
                        applied_urls.add(vac_url)
                        if job_id:
                            applied_urls.add(job_id)
                        success = True
                        apply_reason = f"Добавлено в очередь сторонних сайтов ATS ({ext_href})"
                        print(f"📥 [LinkedIn -> Очередь ATS] Вакансия '{title}' ({company}) добавлена в очередь: {ext_href}")
                    else:
                        success = False
                        apply_reason = "Не удалось извлечь адрес стороннего сайта"

                else:
                    print("⚠️ Не найдена активная кнопка отклика (Easy Apply или Apply).")
                    success = False
                    apply_reason = "Кнопка отклика отсутствует или неактивна"

                # 6. Фиксация результатов: добавляем в список обработанных только при успехе
                if success:
                    applied_urls.add(vac_url)
                    if job_id:
                        applied_urls.add(job_id)
                else:
                    # Если модалка осталась открытой при ошибке, принудительно закрываем её
                    discard_easy_apply_modal(page)

                status_str = "Успешно" if success else "Ошибка / Не отправлено"
                status_log = "ОТПРАВЛЕНО" if success else "Ошибка"

                log_application(
                    platform="LinkedIn",
                    title=title,
                    company=company,
                    url=vac_url,
                    score=score,
                    lang=vac_lang,
                    status=status_log,
                    reason=f"[{apply_type}] {apply_reason}",
                    verdict=verdict,
                    details="\n".join(step_logs) if step_logs else ""
                )

                if success:
                    applied_count += 1
                    notify_user_macos("LinkedIn Отклик отправлен!", f"{company} - {title} ({score}/10)")
                    print(f"🎉 УСПЕШНО ОТПРАВЛЕНО ({applied_count}/{max_apps}): {company} - {title}!")
                else:
                    print(f"⚠️ Отклик не завершен: {apply_reason}")

                # Человеческая пауза между откликами (от 3 до 7 секунд)
                pause_sec = random.uniform(3.5, 7.0)
                print(f"⏳ Пауза перед следующей вакансией: {pause_sec:.1f} сек...")
                time.sleep(pause_sec)

        # Внешние вакансии ATS сохранены в очередь 'Отложенные сообщения' (multichannel_queue)
        # Обработка сторонних сайтов ATS запускается пользователем отдельно из статистики
        pending_li = db.get_pending_queue_items(channel_type="ats", source="linkedin")
        if pending_li:
            print(f"\n🌐 [LinkedIn ATS] Найдено {len(pending_li)} внешних вакансий ATS, сохраненных в очередь 'Отложенные сообщения'.")

        if cfg.get("dry_run", False) and not args.headless:
            print("\n" + "🛑 " * 25)
            print("👁️ [DRY RUN РЕЖИМ] ВСЕ ВКЛАДКИ И БРАУЗЕР ОСТАВЛЕНЫ ОТКРЫТЫМИ!")
            print("👉 Вы можете спокойно просмотреть в браузере, какие поля были заполнены.")
            print("👉 Браузер НЕ закроется автоматически.")
            print("👉 Когда закончите проверку, нажмите [Enter] в этом терминале:")
            print("🛑 " * 25 + "\n")
            try:
                input("Нажмите [Enter] для закрытия браузера...")
            except (EOFError, KeyboardInterrupt):
                pass
        context.close()

    print("\n" + "=" * 80)
    print("🏁 РАБОТА АГЕНТА LINKEDIN ЗАВЕРШЕНА")
    print(f"📊 Отправлено успешных откликов: {applied_count}")
    print(f"⏭️ Пропущено вакансий: {skipped_count}")
    print("=" * 80 + "\n")

if __name__ == "__main__":
    run_linkedin_agent()
