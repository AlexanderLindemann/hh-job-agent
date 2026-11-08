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
from captcha_solver import check_and_solve_captcha
from telegram_sender import send_telegram_message
from email_sender import send_email_application

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
HISTORY_PATH = os.path.abspath("./applied_history.json")
HIRIFY_USER_DATA_DIR = os.path.abspath("./hirify_browser_data")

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

def is_within_24_hours(time_str: str) -> tuple[bool, str]:
    """
    Проверяет, опубликована ли вакансия не более 24 часов назад.
    Возвращает (is_valid, reason).
    """
    t = time_str.lower().strip()
    if any(w in t for w in ["минут", "минуту", "минуты", "только что", "сегодня", "сейчас"]):
        return True, "менее часа назад"

    m_hour = re.search(r'(\d+)\s+час', t)
    if m_hour:
        hours = int(m_hour.group(1))
        if hours <= 24:
            return True, f"{hours} ч назад (<= 24ч)"
        else:
            return False, f"{hours} ч назад (> 24ч)"

    if any(w in t for w in ["день", "дня", "дней", "вчера", "нед", "месяц", "год"]):
        return False, "более 24 часов назад"

    return True, "время публикации допустимо"

def is_paid_or_blurred(card_element) -> bool:
    """
    Проверяет, является ли вакансия платной (заблюренная компания / Company hidden).
    """
    try:
        # Проверяем наличие блюр-элементов
        blur_el = card_element.query_selector('.blurred-company, [class*="blurred"], [style*="blur"]')
        if blur_el:
            return True

        text = card_element.inner_text().lower()
        if "company hidden" in text or "компания скрыта" in text:
            return True

    except Exception:
        pass
    return False

def extract_time_str(card_element) -> str:
    """Извлекает строку времени публикации из карточки вакансии."""
    try:
        text = card_element.inner_text().replace('\n', ' | ')
        m = re.search(r'(\d+\s+(?:час|минут|день|дней|дня|нед|месяц)\w*\s+назад|вчера|сегодня|только что|обновлено [^|]+)', text, re.IGNORECASE)
        if m:
            return m.group(0).strip()
    except Exception:
        pass
    return ""

def run_hirify_agent():
    print("=" * 70)
    print("🚀 ЗАПУСК АГЕНТА ОТКЛИКОВ HIRIFY.ME (Java Developer, <= 24ч, Бесплатные)")
    print("=" * 70)

    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = load_json(HISTORY_PATH, default=[])
    applied_urls = set(item.get("url") for item in history if isinstance(item, dict))

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.8-27b")
    resume_text = cfg.get("resume", "")
    candidate_cfg = cfg.get("candidate", {})

    cv_files = cfg.get("cv_files", {})
    default_pdf_ru = cv_files.get("ru", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf")
    default_pdf_en = cv_files.get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")

    processed_count = 0
    applied_count = 0
    skipped_count = 0

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=HIRIFY_USER_DATA_DIR,
            headless=False,
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )
        page = context.new_page()
        stealth = Stealth()
        stealth.apply_stealth_sync(page)

        page_num = 1
        stop_all_pages = False

        while not stop_all_pages:
            search_url = f"https://hirify.me/?params=title,company&search=Java&page={page_num}"
            print(f"\n📄 [Hirify.me] Загрузка страницы {page_num}: {search_url}")

            try:
                page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                print(f"⚠️ Ошибка загрузки страницы {search_url}: {e}")
                break

            check_and_solve_captcha(page, context_msg=f"Страница поиска Hirify {page_num}")
            
            try:
                page.wait_for_selector('a[href^="/jobs/"]', timeout=12000)
            except Exception:
                pass

            # Собираем карточки вакансий
            cards = page.query_selector_all('a[href^="/jobs/"]')
            if not cards:
                print("🏁 Вакансии больше не найдены на текущей странице.")
                break

            print(f"🔎 Найдено {len(cards)} карточек вакансий на странице {page_num}.")

            # Извлекаем ссылки и метаинформацию с проверкой даты и блюра
            valid_vacancies = []
            for card in cards:
                href = card.get_attribute("href")
                if not href or href in [v["href"] for v in valid_vacancies]:
                    continue

                full_url = f"https://hirify.me{href}" if href.startswith("/") else href

                # 1. Проверяем историю откликов
                if full_url in applied_urls or href in applied_urls:
                    print(f"⏩ Уже откликались ранее: {href}")
                    skipped_count += 1
                    continue

                # 2. Проверяем блюр компании (платная вакансия)
                if is_paid_or_blurred(card):
                    print(f"🔒 [Hirify] Платная вакансия (заблюрена компания): {href} — пропускаем")
                    skipped_count += 1
                    continue

                # 3. Проверяем время публикации (<= 24 часов)
                time_str = extract_time_str(card)
                is_fresh, time_reason = is_within_24_hours(time_str)
                if not is_fresh:
                    print(f"⏳ Вакансия опубликована {time_reason} ({time_str}): {href}. Завершаем сбор по 24-часовому фильтру.")
                    stop_all_pages = True
                    break

                valid_vacancies.append({
                    "href": href,
                    "url": full_url,
                    "time_str": time_str
                })

            print(f"📋 Отобрано подходящих свежих бесплатных вакансий: {len(valid_vacancies)}")

            for item in valid_vacancies:
                vac_url = item["url"]
                processed_count += 1

                print("\n" + "-" * 60)
                print(f"[{processed_count}] 🎯 Обработка вакансии: {vac_url}")
                print(f"⏰ Опубликовано: {item['time_str']}")

                try:
                    page.goto(vac_url, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:
                    print(f"⚠️ Ошибка загрузки страницы вакансии: {e}")
                    continue

                check_and_solve_captcha(page, context_msg="Страница вакансии Hirify")
                page.wait_for_timeout(2000)

                # Извлекаем данные о вакансии
                title_el = page.query_selector('h1, [class*="title"], [class*="Title"]')
                title = title_el.inner_text().strip() if title_el else "Java Developer"

                company_el = page.query_selector('a[href*="/companies/"], [class*="company"], [class*="Company"]')
                company_raw = company_el.inner_text().strip() if company_el else "Компания с Hirify.me"
                comp_lines = [l.strip() for l in company_raw.split('\n') if len(l.strip()) > 1 and "ваканси" not in l.lower() and "открытых" not in l.lower()]
                company = comp_lines[0] if comp_lines else company_raw.split('\n')[0].strip()

                desc_el = page.query_selector('[class*="description"], [class*="content"], main, article')
                body_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3000]
                lang = detect_language(body_text)

                print(f"🏢 Компания: {company} | Вакансия: {title} | Язык: {lang}")

                # Оценка соответствия через локальную LLM
                print("⚡ Оценка соответствия через локальную Qwen 27B...")
                analysis = analyze_vacancy(llm_client, model_name, title, company, body_text, resume_text)
                score = analysis.get("fit_score", 5)
                match_reason = analysis.get("verdict", "")
                stats = analysis.get("llm_stats", {})
                print(f"⭐ Оценка: {score}/10 | Вердикт: {match_reason}")
                if stats:
                    print(f"📊 Метрики LLM: {stats.get('completion_tokens', 0)} токенов за {stats.get('time_sec', 0)}с ({stats.get('speed_tok_s', 0)} т/с)")

                min_score = cfg.get("min_fit_score", 7)

                if score < min_score:
                    print(f"⏭️ Пропуск: оценка {score} < {min_score}. Причина: {match_reason}")
                    log_application(
                        platform="Hirify.me",
                        title=title,
                        company=company,
                        url=vac_url,
                        score=score,
                        lang=lang,
                        status="Пропущено",
                        reason=f"Низкий скор ({score}/{min_score}): {match_reason}"
                    )
                    skipped_count += 1
                    continue

                print(f"✅ Оценка {score} >= {min_score}! Переходим к отклику...")

                # Формируем сопроводительное письмо
                base_letter = cfg.get("cover_letters", {}).get(lang, cfg.get("cover_letters", {}).get("ru", ""))
                # Добавляем прямое указание на отклик с Hirify.me
                if "hirify" not in base_letter.lower():
                    if lang == "en":
                        chosen_letter = f"Hello!\nApplying via Hirify.me for the {title} position at {company}.\n\n" + base_letter
                    else:
                        chosen_letter = f"Добрый день!\nОткликаюсь с сайта Hirify.me на вакансию: {title} в {company}.\n\n" + base_letter
                else:
                    chosen_letter = base_letter

                pdf_path = default_pdf_en if lang == "en" else default_pdf_ru

                # Ищем кнопку "Контакты" или "Откликнуться"
                contact_btn = page.query_selector('button:has-text("Контакты"), a:has-text("Контакты"), button:has-text("Откликнуться"), a:has-text("Откликнуться")')
                if not contact_btn:
                    print("⚠️ Кнопка 'Контакты' / 'Откликнуться' не найдена на странице.")
                    log_application(
                        platform="Hirify.me",
                        title=title,
                        company=company,
                        url=vac_url,
                        score=score,
                        lang=lang,
                        status="Ошибка",
                        reason="Кнопка Контакты/Откликнуться не найдена"
                    )
                    continue

                print(f"👉 Нажимаем кнопку '{contact_btn.inner_text().strip()}'...")
                target_page = page
                is_external_tab = False

                try:
                    with page.expect_popup(timeout=3000) as popup_info:
                        contact_btn.click()
                    target_page = popup_info.value
                    target_page.wait_for_load_state("networkidle")
                    is_external_tab = True
                    print(f"🌐 Открылась внешняя вкладка: {target_page.url}")
                except Exception:
                    page.wait_for_timeout(2000)

                # Проверяем, не открылось ли окно требования входа ("Для просмотра контактов нужен аккаунт")
                auth_modal = page.query_selector('div:has-text("нужен аккаунт"), div:has-text("Вход"), [role="dialog"]:has-text("Google")')
                if auth_modal and auth_modal.is_visible() and "пароль" in auth_modal.inner_text().lower():
                    print("\n" + "⚠️ " * 25)
                    print("🚨 ДЛЯ ПРОСМОТРА КОНТАКТОВ ТРЕБУЕТСЯ БЕСПЛАТНЫЙ ВХОД НА HIRIFY.ME!")
                    print("👉 Пожалуйста, войдите в аккаунт через Google или email в открытом браузере!")
                    print("⏳ Агент ожидает авторизации (до 3 минут)...")
                    print("⚠️ " * 25 + "\n")
                    notify_user_macos("Hirify.me 🚨 Вход", "Выполните бесплатный вход в открытом окне Chrome!")

                    start_auth_wait = time.time()
                    while time.time() - start_auth_wait < 180:
                        # Проверяем исчезновение модального окна входа
                        modal_active = page.query_selector('div:has-text("Введите email и пароль для входа")')
                        if not modal_active or not modal_active.is_visible():
                            print("🎉 Авторизация на Hirify обнаружена! Повторно кликаем Контакты...")
                            cb = page.query_selector('button:has-text("Контакты"), a:has-text("Контакты")')
                            if cb:
                                cb.click()
                                page.wait_for_timeout(2000)
                            break
                        time.sleep(2)

                # Анализируем модальное окно или страницу с контактами
                applied_successfully = False
                apply_details = ""

                # 1. Проверяем Telegram
                tg_links = page.query_selector_all('a[href*="t.me/"], a[href*="telegram.me/"], [href^="tg://"]')
                tg_contact = None
                if tg_links:
                    for tgl in tg_links:
                        href = tgl.get_attribute("href")
                        if href and not any(w in href.lower() for w in ["hirify", "support", "channel", "group", "bot_father"]):
                            tg_contact = href
                            break

                # Если нет ссылки, проверяем текст контактов на наличие @юзернейма
                if not tg_contact:
                    dialog_el = page.query_selector('[role="dialog"], .modal, div[class*="modal"], div[class*="contact"]')
                    if dialog_el:
                        dialog_text = dialog_el.inner_text()
                        m_tg = re.search(r'@[a-zA-Z0-9_]{4,}', dialog_text)
                        if m_tg and "hirify" not in m_tg.group(0).lower():
                            tg_contact = m_tg.group(0)

                if tg_contact:
                    print(f"💬 Обнаружен контакт Telegram рекрутера: {tg_contact}")
                    success, tg_reason = send_telegram_message(tg_contact, chosen_letter, cv_file=pdf_path)
                    if success:
                        applied_successfully = True
                        apply_details = f"Telegram ({tg_contact}): {tg_reason}"
                        print(f"✅ Успех по Telegram: {apply_details}")

                # 2. Проверяем Email, если через Telegram не откликнулись
                if not applied_successfully:
                    email_links = page.query_selector_all('a[href^="mailto:"]')
                    target_email = None
                    if email_links:
                        href = email_links[0].get_attribute("href")
                        target_email = href.replace("mailto:", "").split("?")[0].strip()

                    if not target_email:
                        dialog_el = page.query_selector('[role="dialog"], .modal, div[class*="modal"]')
                        if dialog_el:
                            m_em = re.search(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', dialog_el.inner_text())
                            if m_em and "hirify" not in m_em.group(0).lower():
                                target_email = m_em.group(0)

                    if target_email:
                        print(f"📧 Обнаружен Email для отклика: {target_email}")
                        success, email_reason = send_email_application(
                            to_email=target_email,
                            vacancy_title=title,
                            company=company,
                            cover_letter=chosen_letter,
                            cv_pdf_path=pdf_path
                        )
                        if success:
                            applied_successfully = True
                            apply_details = f"Email ({target_email}): {email_reason}"
                            print(f"✅ Успех по Email: {apply_details}")

                # 3. Проверяем сторонний сайт работодателя / ATS форму
                if not applied_successfully:
                    # Проверяем ссылки на внешние порталы вакансий (исключаем Telegram и сервисные ссылки)
                    ext_candidates = page.query_selector_all('a[target="_blank"], a[href^="http"], button:has-text("Перейти"), button:has-text("Откликнуться")')
                    external_url = None
                    for ec in ext_candidates:
                        href = ec.get_attribute("href")
                        if href and href.startswith("http"):
                            if any(w in href.lower() for w in ["hirify", "t.me", "telegram", "google.com", "yandex", "support"]):
                                continue
                            external_url = href
                            break

                    if is_external_tab and "hirify.me" not in target_page.url:
                        if not any(w in target_page.url.lower() for w in ["t.me", "telegram"]):
                            external_url = target_page.url

                    if external_url:
                        print(f"🌐 Обнаружен сторонний сайт работодателя: {external_url}")
                        ats_page = target_page if is_external_tab else page
                        if not is_external_tab:
                            ats_page.goto(external_url, wait_until="networkidle", timeout=20000)

                        success, ats_reason = apply_to_external_site(
                            page=ats_page,
                            candidate_cfg=candidate_cfg,
                            cover_letter=chosen_letter,
                            pdf_path=pdf_path,
                            qa_cfg=qa_cfg
                        )
                        if is_external_tab:
                            ats_page.close()

                        if success:
                            applied_successfully = True
                            apply_details = f"Внешний ATS: {ats_reason}"
                        else:
                            apply_details = f"Внешний ATS не завершен: {ats_reason}"

                # Фиксация результатов
                if applied_successfully:
                    applied_count += 1
                    history.append({
                        "title": title,
                        "company": company,
                        "url": vac_url,
                        "score": score,
                        "lang": lang,
                        "platform": "Hirify.me",
                        "verdict": match_reason,
                        "cover_letter": chosen_letter,
                        "applied_at": datetime.now().isoformat()
                    })
                    save_json(HISTORY_PATH, history)
                    applied_urls.add(vac_url)
                    log_application(
                        platform="Hirify.me",
                        title=title,
                        company=company,
                        url=vac_url,
                        score=score,
                        lang=lang,
                        status="Успешно",
                        reason=apply_details
                    )
                    notify_user_macos("Hirify.me ✅ Отклик отправлен!", f"{title} в {company}")
                else:
                    fail_reason = apply_details or "Контакты не найдены или форма не распознана"
                    log_application(
                        platform="Hirify.me",
                        title=title,
                        company=company,
                        url=vac_url,
                        score=score,
                        lang=lang,
                        status="Ошибка",
                        reason=fail_reason
                    )
                    print(f"❌ Не удалось отправить отклик: {fail_reason}")

                # Пауза между откликами
                time.sleep(5)

            page_num += 1
            if page_num > 10:  # Защита от бесконечного цикла
                break

        context.close()

    print("\n" + "=" * 70)
    print(f"🏁 ЗАВЕРШЕН ПОИСК НА HIRIFY.ME")
    print(f"📊 Всего проверено: {processed_count} | Отправлено откликов: {applied_count} | Пропущено: {skipped_count}")
    print("=" * 70)

if __name__ == "__main__":
    run_hirify_agent()
