import os
import sys
import re
import json
import time
import urllib.parse
from datetime import datetime
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from llm import get_llm_client, analyze_vacancy, answer_screening_question
from logger import log_application
from ats_handler import apply_to_external_site
from hh_chats_processor import process_all_unread_chats
from captcha_solver import check_and_solve_captcha, is_any_captcha_on_page

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
HISTORY_PATH = os.path.abspath("./applied_history.json")
USER_DATA_DIR = os.path.abspath("./browser_data")

def notify_user_macos(title, message):
    try:
        os.system(f'osascript -e \'display notification "{message}" with title "{title}"\'')
        os.system('osascript -e "beep 2"')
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
    except Exception:
        return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def detect_language(text):
    cyrillic = len(re.findall(r'[а-яА-ЯёЁ]', text))
    latin = len(re.findall(r'[a-zA-Z]', text))
    if latin > 0 and (cyrillic / (cyrillic + latin)) < 0.25:
        return "en"
    return "ru"

def build_search_url(query, cfg, page_num=0):
    params = {
        "text": query,
        "search_field": "name",
        "order_by": "publication_time",
        "page": page_num
    }
    if cfg.get("only_remote", False):
        params["schedule"] = "remote"
    if cfg.get("min_salary"):
        params["salary"] = cfg.get("min_salary")
        params["only_with_salary"] = "true"
        
    return f"https://hh.ru/search/vacancy?{urllib.parse.urlencode(params)}"

def attach_resume_file(page, lang="ru"):
    """Автоматически прикрепляет файл резюме, если в форме есть поле загрузки."""
    try:
        file_input = page.query_selector('input[type="file"]')
        if file_input:
            pdf_path = f"/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_{lang}.pdf"
            if os.path.exists(pdf_path):
                file_input.set_input_files(pdf_path)
                print(f"📎 Успешно прикреплен файл резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(1000)
    except Exception as e:
        print(f"⚠️ Ошибка прикрепления файла резюме: {e}")

def handle_employer_questions(page, llm_client, model_name, resume_text, qa_cfg):
    try:
        inputs = page.query_selector_all('textarea[name*="question"], input[name*="question"], [data-qa*="question-input"]')
        if not inputs:
            return

        print(f"📋 Обнаружены вопросы работодателя ({len(inputs)} шт.). Заполняем автоматически...")
        for inp in inputs:
            parent = inp.evaluate_handle('el => el.closest("label") || el.closest(".bloko-form-item") || el.parentElement')
            q_text = parent.as_element().inner_text() if parent and parent.as_element() else "Вопрос работодателя"
            
            print(f"❓ Вопрос: {q_text[:70]}...")
            answer = answer_screening_question(llm_client, model_name, q_text, resume_text, qa_cfg)
            print(f"💡 Ответ: {answer}")
            
            inp.fill(answer)
            page.wait_for_timeout(400)
    except Exception as e:
        print(f"⚠️ Ошибка автозаполнения вопросов: {e}")

def inspect_hh_vacancy_status(page):
    """
    Тщательно анализирует статус вакансии и точную причину наличия/отсутствия кнопки отклика на HH.ru:
    - 'Отклик другим резюме' (vacancy-response-link-top-again)
    - 'Чат' с работодателем (vacancy-response-link-view-topic)
    - Бейдж 'Вы откликнулись' ([data-qa="vacancy-response-already-applied"])
    - 'Вам отказали' / отказ ([data-qa*="discard"])
    - Вакансия в архиве / закрыта ('Вакансия в архиве')
    - Прямая кнопка 'Откликнуться' ([data-qa="vacancy-response-link-top"])
    - Кнопка отклика на внешнем сайте работодателя ([data-qa="vacancy-response-link-employer"])
    """
    try:
        # 1. Проверяем, откликались ли мы уже ранее
        already_applied_el = (
            page.query_selector('[data-qa="vacancy-response-link-top-again"]') or
            page.query_selector('[data-qa="vacancy-response-link-view-topic"]') or
            page.query_selector('[data-qa="vacancy-response-already-applied"]') or
            page.query_selector('button:has-text("Отклик другим резюме")') or
            page.query_selector('a:has-text("Отклик другим резюме")') or
            page.query_selector('a:has-text("Посмотреть отклик")') or
            page.query_selector('button:has-text("Посмотреть отклик")') or
            page.query_selector('a:has-text("Смотреть отклик")')
        )
        if already_applied_el:
            txt = already_applied_el.inner_text().strip().replace('\n', ' ')
            detail = f"Вы уже откликались ранее ({txt})"
            return False, "Уже откликнулись", detail, None

        # 2. Проверяем отказ работодателя
        discard_el = (
            page.query_selector('[data-qa*="discard"]') or
            page.query_selector('.vacancy-response-status_discard') or
            page.query_selector('text="Вам отказали"') or
            page.query_selector('text="Отказ"')
        )
        if discard_el:
            txt = discard_el.inner_text().strip().replace('\n', ' ')
            return False, "Ранее отказ", f"Работодатель ранее ответил отказом ({txt})", None

        # 3. Проверяем приглашение
        invite_el = (
            page.query_selector('[data-qa*="invitation"]') or
            page.query_selector('text="Вас пригласили"') or
            page.query_selector('text="Приглашение на собеседование"')
        )
        if invite_el:
            txt = invite_el.inner_text().strip().replace('\n', ' ')
            return False, "Приглашение", f"Работодатель уже прислал приглашение ({txt})", None

        # 4. Проверяем архив / закрытую вакансию
        archived_el = (
            page.query_selector('[data-qa="vacancy-archived"]') or
            page.query_selector('text="Вакансия в архиве"') or
            page.query_selector('text="Вакансия закрыта"')
        )
        if archived_el:
            txt = archived_el.inner_text().strip().replace('\n', ' ')
            return False, "В архиве", f"Вакансия закрыта/в архиве ({txt})", None

        # 5. Проверяем отклик на внешнем сайте работодателя
        ext_btn = page.query_selector('a[data-qa="vacancy-response-link-employer"]')
        if ext_btn and ext_btn.is_visible():
            return True, "Внешний ATS", "Отклик через внешний сайт работодателя", ext_btn

        # 6. Проверяем стандартную прямую кнопку отклика
        apply_btn = (
            page.query_selector('[data-qa="vacancy-response-link-top"]') or
            page.query_selector('button:has-text("Откликнуться")') or
            page.query_selector('a:has-text("Откликнуться")')
        )
        if apply_btn and apply_btn.is_visible():
            return True, "Доступна", "Кнопка 'Откликнуться' активна", apply_btn

        # 7. Если кнопка не найдена через селекторы, проверяем текстовые блоки вокруг
        page_text = page.inner_text("body").lower()
        if "вы откликнулись" in page_text or "вы уже откликались" in page_text or "отклик другим резюме" in page_text:
            return False, "Уже откликнулись", "Ранее отправлен отклик (найдено в описании/статусе)", None

        if "вам отказали" in page_text or "отказ по вакансии" in page_text:
            return False, "Ранее отказ", "Работодатель ранее ответил отказом по этой вакансии", None

        if "вас пригласили" in page_text or "приглашение на собеседование" in page_text:
            return False, "Приглашение", "Работодатель уже прислал приглашение на интервью", None

        if "вакансия в архиве" in page_text or "вакансия закрыта" in page_text or "перемещена в архив" in page_text:
            return False, "В архиве", "Вакансия перенесена в архив или закрыта работодателем", None

        if "прием откликов приостановлен" in page_text:
            return False, "Приостановлена", "Работодатель временно приостановил прием откликов", None

        # 8. Исследуем блок действий над вакансией / сайдбар
        action_bar = page.query_selector('[data-qa="vacancy-response-actions"], .vacancy-actions, .vacancy-sidebar')
        if action_bar:
            bar_text = action_bar.inner_text().replace('\n', ' ').strip()
            if bar_text:
                return False, "Недоступна", f"Кнопка 'Откликнуться' отсутствует. Статус блока: '{bar_text}'", None

    except Exception as e:
        return False, "Ошибка проверки", f"Исключение при проверке статуса: {e}", None

    return False, "Не найдена", "Кнопка 'Откликнуться' не найдена на странице (причина не определена)", None

def apply_with_letter_in_modal(page, letter, llm_client, model_name, resume_text, qa_cfg, apply_btn=None):
    """
    Отправляет отклик на HH.ru с обязательным вводом сопроводительного письма и проверкой капчи.
    Возвращает (success: bool, reason: str)
    """
    try:
        # Проверяем капчу до клика
        if not check_and_solve_captcha(page, "Перед началом отклика"):
            return False, "Капча на странице не была решена"

        if not apply_btn or not apply_btn.is_visible():
            apply_btn = page.query_selector('[data-qa="vacancy-response-link-top"]') or \
                        page.query_selector('button:has-text("Откликнуться")') or \
                        page.query_selector('a:has-text("Откликнуться")')
        
        if not apply_btn:
            print("⚠️ Кнопка 'Откликнуться' не найдена.")
            return False, "Кнопка 'Откликнуться' не найдена"

        apply_btn.click()
        page.wait_for_timeout(2000)

        # Проверяем капчу СРАЗУ ПОСЛЕ клика "Откликнуться" (ловит модалку капчи)
        if not check_and_solve_captcha(page, "После нажатия 'Откликнуться'"):
            return False, "Капча в модальном окне не была решена"

        # 1. Раскрываем поле сопроводительного письма в модальном окне
        letter_inserted = False
        letter_toggle = page.query_selector('[data-qa="vacancy-response-letter-toggle"]') or \
                        page.query_selector('button:has-text("Написать сопроводительное")') or \
                        page.query_selector('button:has-text("Добавить сопроводительное")') or \
                        page.query_selector('a:has-text("Написать сопроводительное")') or \
                        page.query_selector('a:has-text("Добавить сопроводительное")') or \
                        page.query_selector('text="Написать сопроводительное"')
        
        if letter_toggle and letter_toggle.is_visible():
            print("🔘 Нажимаем кнопку 'Написать сопроводительное' в модальном окне...")
            try:
                letter_toggle.click()
                page.wait_for_timeout(800)
            except Exception:
                pass

        # Ищем textarea для письма
        textarea = page.query_selector('[data-qa="vacancy-response-popup-form-letter-input"]') or \
                   page.query_selector('.bloko-modal textarea') or \
                   page.query_selector('textarea[name*="letter"]') or \
                   page.query_selector('textarea')
        
        if textarea and textarea.is_visible():
            textarea.fill(letter)
            # Принудительно генерируем события React / Vue
            textarea.evaluate("""(el, val) => {
                el.value = val;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""", letter)
            page.wait_for_timeout(500)

            val = textarea.input_value()
            if len(val) >= 20:
                letter_inserted = True
                print(f"📝 Сопроводительное письмо подтверждено в поле ({len(val)} симв.): {val[:60]}...")
            else:
                print("⚠️ Предупреждение: поле письма пустое после заполнения")
        else:
            print("ℹ️ Поле сопроводительного письма не предусмотрено для этой вакансии")

        # Прикрепляем файл резюме, если есть поле загрузки
        attach_resume_file(page, lang=detect_language(letter))

        # Заполняем вопросы работодателя
        handle_employer_questions(page, llm_client, model_name, resume_text, qa_cfg)

        # 2. Ищем кнопку отправки формы
        # Сначала проверяем предупреждение о другом регионе/стране
        reloc_btn = page.query_selector(
            '[data-qa="relocation-warning-confirm"], button:has-text("Всё равно откликнуться"), button:has-text("Да, продолжить"), button:has-text("Продолжить")'
        )
        if reloc_btn and reloc_btn.is_visible():
            print("🌍 Обнаружено предупреждение о вакансии в другом регионе — подтверждаем согласие...")
            reloc_btn.click()
            page.wait_for_timeout(1500)

        submit_btn = page.query_selector('[data-qa="vacancy-response-submit-popup"]') or \
                     page.query_selector('.bloko-modal button:has-text("Отправить отклик")') or \
                     page.query_selector('.bloko-modal button:has-text("Откликнуться")') or \
                     page.query_selector('button[data-qa="vacancy-response-submit"]') or \
                     page.query_selector('button:has-text("Отправить отклик")')

        # Если кнопка не найдена сразу, логически анализируем модалку
        if not submit_btn or not submit_btn.is_visible():
            print("🔍 Кнопка отправки не найдена сразу. Проверяем модальное окно на чекбоксы и вопросы...")
            # Пробуем кликнуть все неотмеченные чекбоксы (согласие на релокацию, ПДн)
            modal_checkboxes = page.query_selector_all('.bloko-modal input[type="checkbox"]:not(:checked)')
            for cb in modal_checkboxes:
                try:
                    cb.click()
                    page.wait_for_timeout(500)
                except Exception:
                    pass

            # Повторный поиск кнопки отправки
            submit_btn = page.query_selector('[data-qa="vacancy-response-submit-popup"]') or \
                         page.query_selector('.bloko-modal button:has-text("Отправить отклик")') or \
                         page.query_selector('.bloko-modal button:has-text("Откликнуться")') or \
                         page.query_selector('.bloko-modal button:has-text("Далее")')

            # Если всё ещё не найдена — подключаем анализ через локальную нейросеть
            if not submit_btn or not submit_btn.is_visible():
                modal_el = page.query_selector('.bloko-modal')
                if modal_el and modal_el.is_visible():
                    modal_text = modal_el.inner_text().strip()
                    modal_btns = [b.inner_text().strip() for b in modal_el.query_selector_all('button, a') if b.inner_text().strip()]
                    print(f"🧠 Логический анализ модалки через LLM. Кнопки: {modal_btns}")
                    try:
                        prompt = f"""
В модальном окне отклика на HH.ru не найдена стандартная кнопка отправки.
Текст модалки:
{modal_text[:1200]}

Доступные кнопки: {modal_btns}

Какую кнопку нужно нажать, чтобы продолжить или подтвердить отклик?
ВЕРНИ ТОЛЬКО ТОЧНЫЙ ТЕКСТ КНОПКИ (1-3 слова) без кавычек и пояснений.
"""
                        resp = llm_client.chat.completions.create(
                            model=model_name,
                            messages=[{"role": "user", "content": prompt}],
                            max_tokens=30,
                            temperature=0.1
                        )
                        btn_to_click = (resp.choices[0].message.content or "").strip().strip('"').strip("'")
                        if btn_to_click:
                            print(f"👉 LLM рекомендует нажать: '{btn_to_click}'")
                            dynamic_btn = modal_el.query_selector(f'button:has-text("{btn_to_click}"), a:has-text("{btn_to_click}")')
                            if dynamic_btn and dynamic_btn.is_visible():
                                dynamic_btn.click()
                                page.wait_for_timeout(2000)
                                submit_btn = dynamic_btn
                    except Exception as err:
                        print(f"⚠️ Ошибка LLM-анализа модалки: {err}")
        
        if submit_btn and submit_btn.is_visible():
            submit_btn.click()
            page.wait_for_timeout(2500)

            # Проверяем предупреждение о другом регионе после отправки
            post_reloc_btn = page.query_selector(
                '[data-qa="relocation-warning-confirm"], button:has-text("Всё равно откликнуться"), button:has-text("Да, продолжить"), button:has-text("Продолжить")'
            )
            if post_reloc_btn and post_reloc_btn.is_visible():
                print("🌍 Подтверждаем согласие на отклик в другой регион...")
                post_reloc_btn.click()
                page.wait_for_timeout(2000)

            # ВАЖНО: Проверяем капчу СРАЗУ ПОСЛЕ отправки!
            if not check_and_solve_captcha(page, "После отправки отклика"):
                return False, "Капча появилась после отправки и не была решена"

            # Проверяем подтверждение отклика
            page_text = page.inner_text("body").lower()
            applied_badge = page.query_selector('[data-qa="vacancy-response-already-applied"]')
            modal_closed = not page.query_selector('.bloko-modal')

            if "вы откликнулись" in page_text or "отклик отправлен" in page_text or applied_badge or modal_closed:
                print("🎉 ОТКЛИК УСПЕШНО ОТПРАВЛЕН И ПОДТВЕРЖДЕН HH.RU!")
                return True, "Внутренний отклик HH.ru (с письмом)" if letter_inserted else "Внутренний отклик HH.ru"
            else:
                return False, "Форма отклика не подтвердилась (модальное окно не закрылось)"
        else:
            # Если кнопки submit нет в модалке, проверяем: не отправился ли отклик сразу в 1 клик
            page_text = page.inner_text("body").lower()
            if "вы откликнулись" in page_text or "отклик отправлен" in page_text or page.query_selector('[data-qa="vacancy-response-already-applied"]'):
                print("🎉 Отклик отправлен мгновенно (в 1 клик)!")
                return True, "Мгновенный отклик HH.ru"

            return False, "Кнопка подтверждения отклика не найдена в модальном окне"

    except Exception as e:
        print(f"⚠️ Ошибка при отклике: {e}")
        return False, f"Ошибка отклика: {str(e)[:80]}"

def clear_unread_notifications(page):
    """Сбрасывает горящие бейджи отказов в сообщениях"""
    try:
        print("🔍 Проверяем непрочитанные уведомления и отказы в меню...")
        page.goto("https://hh.ru/applicant/negotiations", wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        check_and_solve_captcha(page)
        discard_items = page.query_selector_all('[data-qa="negotiations-item-status_discard"], text="Отказ"')
        for item in discard_items[:5]:
            try:
                item.click()
                page.wait_for_timeout(500)
            except Exception:
                pass
    except Exception:
        pass

def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = load_json(HISTORY_PATH, default=[])
    applied_urls = set(item.get("url") for item in history)

    min_fit_score = cfg.get("min_fit_score", 7)
    max_apps = cfg.get("max_applications_per_run") or 999999
    queries = cfg.get("search_queries", [cfg.get("target_query", "Senior Java Developer")])
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    print("=" * 70)
    print("🤖 Запуск ПОЛНОСТЬЮ АВТОНОМНОГО агента поиска и откликов на hh.ru (Stealth)")
    print(f"👤 Соискатель: {candidate_cfg.get('name', 'Александр Линдеманн')}")
    print(f"🎯 Запросы: {', '.join(queries)}")
    print(f"⚡ Режим: Полный проход всех страниц поисковой выдачи")
    print("=" * 70)

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    applications_count = 0

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )
        
        page = context.new_page()
        Stealth().apply_stealth_sync(page)

        # 1. Проверяем и обрабатываем входящие сообщения и чаты перед поиском
        process_all_unread_chats(page, llm_client, cfg.get("model_name"), cfg.get("resume"), qa_cfg)

        for query in queries:
            print(f"\n🌐 Поиск вакансий по запросу: '{query}'")
            for page_idx in range(0, 30):
                search_url = build_search_url(query, cfg, page_num=page_idx)
                print(f"\n📄 [HH.ru | '{query}'] Страница {page_idx + 1}...")
                print(f"🔗 URL: {search_url}")

                try:
                    page.goto(search_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(2500)
                    check_and_solve_captcha(page)
                except Exception as e:
                    print(f"⚠️ Ошибка загрузки страницы поиска: {e}")
                    break

                vacancy_links = []
                links_elements = page.query_selector_all('a[data-qa="vacancy-serp__vacancy-title"], a[href*="/vacancy/"]')
                for el in links_elements:
                    href = el.get_attribute("href")
                    title = el.inner_text().strip()
                    if href and title:
                        match = re.search(r'/vacancy/(\d+)', href)
                        if match:
                            vacancy_id = match.group(1)
                            clean_url = f"https://hh.ru/vacancy/{vacancy_id}"
                            if clean_url not in applied_urls and clean_url not in [item["url"] for item in vacancy_links]:
                                vacancy_links.append({"title": title, "url": clean_url})

                print(f"📋 Новых вакансий на странице {page_idx + 1}: {len(vacancy_links)}")
                if len(vacancy_links) == 0:
                    print(f"🏁 Вакансии по запросу '{query}' подошли к концу.")
                    break

                for idx, item in enumerate(vacancy_links, start=1):
                    print("\n" + "-" * 70)
                    print(f"[{applications_count + 1}] 🎯 Вакансия: {item['title']}")
                    print(f"🔗 Ссылка: {item['url']}")

                    try:
                        page.goto(item["url"], wait_until="domcontentloaded")
                        page.wait_for_timeout(1500)
                        
                        if not check_and_solve_captcha(page):
                            print("⚠️ Пропускаем вакансию из-за нерешенной капчи.")
                            continue

                        company = "Не указана"
                        comp_el = page.query_selector('[data-qa="vacancy-company-name"], .vacancy-company-name')
                        if comp_el:
                            company = comp_el.inner_text().strip()

                        desc_el = page.query_selector('[data-qa="vacancy-description"], .g-user-content')
                        desc_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3000]

                        lang = detect_language(item["title"] + " " + desc_text)
                        chosen_letter = cover_letters.get(lang, cover_letters.get("ru", ""))
                        pdf_path = f"/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_{lang}.pdf"
                        print(f"🏢 Компания: {company} | Язык: {'🇬🇧 Английский' if lang == 'en' else '🇷🇺 Русский'}")

                        # Внимательно анализируем статус вакансии и точную причину наличия/отсутствия кнопки отклика
                        is_available, vac_status, vac_reason, apply_btn = inspect_hh_vacancy_status(page)

                        if not is_available:
                            print(f"⏭️  [HH.ru] Отклик невозможен ({vac_status}): {vac_reason}")
                            applied_urls.add(item["url"])
                            history.append({
                                "platform": "HeadHunter",
                                "title": item["title"],
                                "company": company,
                                "url": item["url"],
                                "score": 0,
                                "lang": lang,
                                "status": vac_status.upper(),
                                "reason": vac_reason,
                                "applied_at": datetime.now().isoformat()
                            })
                            save_json(HISTORY_PATH, history)
                            log_application(
                                platform="HeadHunter",
                                title=item["title"],
                                company=company,
                                url=item["url"],
                                score=0,
                                lang=lang,
                                status=vac_status.upper(),
                                reason=vac_reason
                            )
                            continue

                        print("⚡ Быстрая оценка соответствия через Qwen 27B...")
                        analysis = analyze_vacancy(
                            client=llm_client,
                            model_name=cfg.get("model_name"),
                            vacancy_title=item["title"],
                            company_name=company,
                            vacancy_text=desc_text,
                            resume_text=cfg.get("resume", "")
                        )

                        score = analysis.get("fit_score", 5)
                        verdict = analysis.get("verdict", "")
                        stats = analysis.get("llm_stats", {})
                        print(f"⭐ Оценка: {score}/10 | Вердикт: {verdict}")
                        if stats:
                            print(f"🧠 [Qwen 27B] Время: {stats.get('time_sec', 0)}с | Скорость: {stats.get('speed_tok_s', 0)} ток/сек | Токены: {stats.get('prompt_tokens', 0)} вх. / {stats.get('completion_tokens', 0)} вых.")

                        if score >= min_fit_score:
                            print(f"✅ Оценка {score} >= {min_fit_score}. Отправляем отклик с письмом...")
                            
                            # Проверяем кнопку отклика работодателя на внешнем сайте
                            ext_link = page.query_selector('a[data-qa="vacancy-response-link-employer"]')
                            if ext_link and ext_link.get_attribute("href"):
                                ext_url = ext_link.get_attribute("href")
                                print(f"🌐 Вакансия требует отклика на внешнем сайте: {ext_url}")
                                try:
                                    with context.expect_page(timeout=4000) as ext_page_info:
                                        ext_link.click()
                                    ext_p = ext_page_info.value
                                    ext_p.wait_for_load_state("domcontentloaded")
                                    ok, ext_reason = apply_to_external_site(ext_p, candidate_cfg, chosen_letter, pdf_path, qa_cfg)
                                    ext_p.close()
                                    if ok:
                                        log_application("HeadHunter (ATS)", item["title"], company, item["url"], score, lang, "УСПЕШНО ОТПРАВЛЕНО", ext_reason)
                                        applied_urls.add(item["url"])
                                        applications_count += 1
                                    else:
                                        log_application("HeadHunter (ATS)", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", ext_reason)
                                except Exception as e_ext:
                                    log_application("HeadHunter (ATS)", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", f"Ошибка открытия внешнего сайта: {str(e_ext)[:60]}")
                                continue

                            success, apply_reason = apply_with_letter_in_modal(
                                page=page,
                                letter=chosen_letter,
                                llm_client=llm_client,
                                model_name=cfg.get("model_name"),
                                resume_text=cfg.get("resume", ""),
                                qa_cfg=qa_cfg,
                                apply_btn=apply_btn
                            )
                            if success:
                                log_application(
                                    platform="HeadHunter",
                                    title=item["title"],
                                    company=company,
                                    url=item["url"],
                                    score=score,
                                    lang=lang,
                                    status="УСПЕШНО ОТПРАВЛЕНО",
                                    reason=apply_reason
                                )
                                history.append({
                                    "platform": "HeadHunter",
                                    "title": item["title"],
                                    "company": company,
                                    "url": item["url"],
                                    "score": score,
                                    "lang": lang,
                                    "verdict": verdict,
                                    "cover_letter": chosen_letter,
                                    "applied_at": datetime.now().isoformat()
                                })
                                save_json(HISTORY_PATH, history)
                                applied_urls.add(item["url"])
                                applications_count += 1
                                time.sleep(2)
                            else:
                                log_application(
                                    platform="HeadHunter",
                                    title=item["title"],
                                    company=company,
                                    url=item["url"],
                                    score=score,
                                    lang=lang,
                                    status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                    reason=apply_reason
                                )
                        else:
                            print(f"⏭️  Оценка {score} < {min_fit_score}. Пропускаем.")
                            log_application(
                                platform="HeadHunter",
                                title=item["title"],
                                company=company,
                                url=item["url"],
                                score=score,
                                lang=lang,
                                status="ПРОПУЩЕНО (не Java)",
                                reason=verdict
                            )

                    except Exception as e:
                        print(f"⚠️ Ошибка при обработке вакансии: {e}")
                        continue

        print("\n" + "=" * 70)
        print(f"🏁 Автопилот завершил работу! Всего отправлено откликов: {applications_count}")
        print(f"📁 Подробная история: {HISTORY_PATH}")
        print("=" * 70)
        context.close()

if __name__ == "__main__":
    main()
