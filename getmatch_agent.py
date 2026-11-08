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

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
HISTORY_PATH = os.path.abspath("./applied_history.json")
GETMATCH_USER_DATA_DIR = os.path.abspath("./getmatch_browser_data")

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

def extract_getmatch_company(page):
    try:
        comp_el = page.query_selector('a[href*="/companies/"], .b-vacancy-company, .company')
        if comp_el:
            txt = comp_el.inner_text().strip()
            if txt and len(txt) > 1:
                return txt
                
        # Из заголовка страницы: "Вакансия ..., работа в <Компания>, ..."
        title = page.title()
        match = re.search(r'работа в (.*?),', title)
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return "IT-компания"

def attach_resume_file(page, lang="ru"):
    try:
        file_input = page.query_selector('input[type="file"]')
        if file_input:
            pdf_path = f"/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_{lang}.pdf"
            if os.path.exists(pdf_path):
                file_input.set_input_files(pdf_path)
                print(f"📎 Прикреплен PDF резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(800)
    except Exception as e:
        print(f"⚠️ Ошибка прикрепления файла: {e}")

def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = load_json(HISTORY_PATH, default=[])
    applied_urls = set(item.get("url") for item in history)

    min_fit_score = cfg.get("min_fit_score", 7)
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    print("=" * 70)
    print("🚀 Запуск агента поиска и откликов на GETMATCH.RU")
    print(f"👤 Соискатель: {candidate_cfg.get('name', 'Александр Линдеманн')}")
    print(f"🎯 Поиск: Все вакансии Java / Scala на платформе getmatch.ru")
    print(f"⚡ Режим: Полный проход страниц до конца списка (без ограничений)")
    print(f"🌐 Внешние ATS: автоматическое заполнение форм и прикрепление резюме")
    print("=" * 70)

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    applications_count = 0
    current_page = 1
    max_pages = 50

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=GETMATCH_USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )

        page = context.new_page()
        Stealth().apply_stealth_sync(page)

        while current_page <= max_pages:
            search_url = f"https://getmatch.ru/vacancies/java_scala?p={current_page}&sa=any&pa=all&sp=java_scala"
            print(f"\n📄 [GetMatch] Загрузка страницы {current_page}...")
            print(f"🔗 URL: {search_url}")

            try:
                page.goto(search_url, wait_until="domcontentloaded")
                page.wait_for_timeout(2500)
            except Exception as e:
                print(f"⚠️ Ошибка загрузки страницы {current_page}: {e}")
                break

            # Собираем ссылки на вакансии
            links_elements = page.query_selector_all('a[href*="/vacancies/"]')
            vacancy_links = []
            for el in links_elements:
                href = el.get_attribute("href") or ""
                title = el.inner_text().strip()
                if "/vacancies/" in href and not href.endswith("/vacancies/") and "__seo" not in href and "/vacancies/java_scala" not in href:
                    clean_path = href.split("?")[0]
                    clean_url = f"https://getmatch.ru{clean_path}" if clean_path.startswith("/") else clean_path
                    if clean_url not in applied_urls and clean_url not in [item["url"] for item in vacancy_links]:
                        vacancy_links.append({"title": title or "Java Developer", "url": clean_url})

            print(f"📋 Вакансий на странице {current_page}: {len(vacancy_links)}")
            if len(vacancy_links) == 0:
                print(f"🏁 Вакансии на getmatch.ru подошли к концу на странице {current_page}.")
                break

            for idx, item in enumerate(vacancy_links, start=1):
                print("\n" + "-" * 70)
                print(f"[Стр. {current_page} | Вакансия {idx}/{len(vacancy_links)}] 🎯 {item['title']}")
                print(f"🔗 Ссылка: {item['url']}")

                try:
                    page.goto(item["url"], wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)

                    page_html = page.content().lower()

                    # 1. Проверяем, не откликались ли ранее
                    already_applied = page.query_selector('button:has-text("Посмотреть отклик"), a:has-text("Посмотреть отклик")') or \
                                      "посмотреть отклик" in page_html or \
                                      "вы уже откликнулись" in page_html or \
                                      "отклик отправлен" in page_html

                    if already_applied:
                        print("⏭️  Вы уже откликались на эту вакансию ('Посмотреть отклик'). Сохраняем и пропускаем.")
                        applied_urls.add(item["url"])
                        history.append({
                            "platform": "GetMatch",
                            "title": item["title"],
                            "company": extract_getmatch_company(page),
                            "url": item["url"],
                            "score": 8,
                            "status": "УЖЕ_ОТКЛИКНУЛИСЬ",
                            "applied_at": datetime.now().isoformat()
                        })
                        save_json(HISTORY_PATH, history)
                        continue

                    company = extract_getmatch_company(page)
                    desc_el = page.query_selector('.b-vacancy-description, .vacancy-description, main, body')
                    desc_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3500]

                    lang = detect_language(item["title"] + " " + desc_text)
                    chosen_letter = cover_letters.get(lang, cover_letters.get("ru", ""))
                    pdf_path = f"/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_{lang}.pdf"

                    print(f"🏢 Компания: {company} | Язык: {'🇬🇧 Английский' if lang == 'en' else '🇷🇺 Русский'}")

                    # 2. Оценка через Qwen 27B
                    print("⚡ Оценка соответствия через локальную Qwen 27B...")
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
                        print(f"✅ Оценка {score} >= {min_fit_score}. Начинаем отклик...")

                        apply_btn = page.query_selector('button:has-text("Откликнуться")') or \
                                    page.query_selector('a:has-text("Откликнуться")') or \
                                    page.query_selector('button:has-text("Подать резюме")') or \
                                    page.query_selector('a:has-text("Подать резюме")')

                        if not apply_btn:
                            reason_msg = "Кнопка 'Откликнуться' отсутствует или вакансия закрыта"
                            print(f"⚠️ {reason_msg}")
                            log_application("GetMatch", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", reason_msg)
                            continue

                        # Проверяем, открывает ли клик внешнюю страницу или модалку GetMatch
                        target_page = page
                        is_external = False

                        try:
                            # Ожидаем возможное открытие новой вкладки (внешний ATS)
                            with context.expect_page(timeout=3500) as new_page_info:
                                apply_btn.click()
                            target_page = new_page_info.value
                            is_external = True
                            target_page.wait_for_load_state("domcontentloaded")
                            print(f"🌐 Открылся сторонний сайт работодателя: {target_page.url}")
                        except Exception:
                            # Новая вкладка не открылась, проверяем переход в текущей вкладке
                            page.wait_for_timeout(2000)
                            if "getmatch.ru" not in page.url:
                                is_external = True
                                print(f"🌐 Произошел редирект на сторонний сайт: {page.url}")

                        if is_external:
                            print("🚀 Заполняем форму на стороннем сайте работодателя...")
                            success, ats_reason = apply_to_external_site(
                                page=target_page,
                                candidate_cfg=candidate_cfg,
                                cover_letter=chosen_letter,
                                pdf_path=pdf_path,
                                qa_cfg=qa_cfg
                            )
                            if target_page != page:
                                target_page.close()

                            if success:
                                print(f"🎉 ОТКЛИК НА СТОРОННЕМ САЙТЕ УСПЕШНО ОТПРАВЛЕН! ({ats_reason})")
                                log_application("GetMatch (ATS)", item["title"], company, item["url"], score, lang, "УСПЕШНО ОТПРАВЛЕНО", ats_reason)
                                history.append({
                                    "platform": "GetMatch (ATS)",
                                    "title": item["title"],
                                    "company": company,
                                    "url": item["url"],
                                    "score": score,
                                    "lang": lang,
                                    "verdict": verdict,
                                    "applied_at": datetime.now().isoformat()
                                })
                                save_json(HISTORY_PATH, history)
                                applied_urls.add(item["url"])
                                applications_count += 1
                            else:
                                print(f"⚠️ Не удалось отправить отклик на стороннем сайте: {ats_reason}")
                                log_application("GetMatch (ATS)", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", ats_reason)

                        else:
                            # Внутренняя модалка GetMatch
                            page.wait_for_timeout(1000)
                            # Ищем поле для сопроводительного письма
                            textarea = page.query_selector('textarea[name="message"], textarea[placeholder*="письмо"], textarea')
                            if textarea and textarea.is_visible():
                                textarea.fill(chosen_letter)
                                print("📝 Сопроводительное письмо вставлено в модальное окно GetMatch!")
                                page.wait_for_timeout(500)

                            attach_resume_file(page, lang)

                            submit_btn = page.query_selector('.modal button:has-text("Откликнуться")') or \
                                         page.query_selector('.modal button:has-text("Отправить")') or \
                                         page.query_selector('button:has-text("Отправить отклик")') or \
                                         page.query_selector('button[type="submit"]')

                            if submit_btn:
                                submit_btn.click()
                                page.wait_for_timeout(3000)
                                print("🎉 ОТКЛИК НА GETMATCH УСПЕШНО ОТПРАВЛЕН!")
                                log_application("GetMatch", item["title"], company, item["url"], score, lang, "УСПЕШНО ОТПРАВЛЕНО", "Внутренний отклик GetMatch")
                                history.append({
                                    "platform": "GetMatch",
                                    "title": item["title"],
                                    "company": company,
                                    "url": item["url"],
                                    "score": score,
                                    "lang": lang,
                                    "verdict": verdict,
                                    "applied_at": datetime.now().isoformat()
                                })
                                save_json(HISTORY_PATH, history)
                                applied_urls.add(item["url"])
                                applications_count += 1
                            else:
                                reason_msg = "Не найдена кнопка подтверждения отправки в модальном окне"
                                print(f"⚠️ {reason_msg}")
                                log_application("GetMatch", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", reason_msg)

                        print("⏳ Пауза безопасности 8 секунд...")
                        time.sleep(8)

                    else:
                        print(f"⏭️  Оценка {score} < {min_fit_score}. Пропускаем (не подходит).")
                        log_application("GetMatch", item["title"], company, item["url"], score, lang, "ПРОПУЩЕНО (не Java)", verdict)

                except Exception as e:
                    err_msg = f"Ошибка обработки: {str(e)[:80]}"
                    print(f"⚠️ {err_msg}")
                    log_application("GetMatch", item["title"], "Неизвестно", item["url"], 5, "ru", "ОШИБКА", err_msg)
                    continue

            current_page += 1

        print("\n" + "=" * 70)
        print(f"🏁 Завершен поиск на GetMatch! Всего отправлено откликов: {applications_count}")
        print("📁 Журнал: applications_log.csv и applications_log.md")
        print("=" * 70)
        context.close()

if __name__ == "__main__":
    main()
