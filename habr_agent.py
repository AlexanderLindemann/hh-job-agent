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
HABR_USER_DATA_DIR = os.path.abspath("./habr_browser_data")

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

def extract_habr_company(page):
    try:
        title = page.title()
        match = re.search(r'в компании «(.*?)»', title)
        if match:
            return match.group(1).strip()
            
        comp_el = page.query_selector('.company_name a, .vacancy-header__company-title, .basic-section a[href^="/companies/"]')
        if comp_el:
            name = comp_el.inner_text().strip()
            if "можно здесь" not in name.lower() and len(name) > 1:
                return name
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
                print(f"📎 Прикреплен файл резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(800)
    except Exception as e:
        print(f"⚠️ Ошибка прикрепления файла: {e}")

def fill_habr_response(page, letter, candidate_cfg, lang="ru"):
    # 1. Прикрепляем файл резюме, если есть поле загрузки
    attach_resume_file(page, lang)

    # 2. Ищем поле для текста сопроводительного письма (на Хабре это textarea[name='body'] или textarea)
    textarea = page.query_selector('textarea[name="body"]') or \
               page.query_selector('textarea#response_letter') or \
               page.query_selector('textarea')
    
    if textarea:
        textarea.fill(letter)
        print("📝 Сопроводительное письмо успешно вставлено в форму!")
        page.wait_for_timeout(600)
    else:
        print("ℹ️ Текстовое поле для письма не потребовалось.")

    # 3. Ищем и нажимаем кнопку отправки формы
    submit_btn = page.query_selector('button:has-text("Дополнить отклик")') or \
                 page.query_selector('button:has-text("Отправить отклик")') or \
                 page.query_selector('button:has-text("Отправить")') or \
                 page.query_selector('button:has-text("Откликнуться")') or \
                 page.query_selector('button[type="submit"]') or \
                 page.query_selector('input[type="submit"]')

    if submit_btn:
        submit_btn.click()
        page.wait_for_timeout(3000)
        
        # Проверяем лимит 10 секунд
        if "не чаще" in page.content().lower():
            print("⏳ Хабр попросил подождать (лимит 10 сек): ждем 12 сек и повторяем клик...")
            time.sleep(12)
            submit_btn.click()
            page.wait_for_timeout(3000)

        print("🎉 ОТКЛИК НА ХАБР КАРЬЕРЕ УСПЕШНО ОТПРАВЛЕН!")
        print("⏳ Пауза безопасности 12 секунд перед следующим действием...")
        time.sleep(12)
        return True
    return False

def build_habr_search_url(query, page_num=1):
    params = {
        "q": query,
        "type": "all",
        "page": page_num
    }
    return f"https://career.habr.com/vacancies?{urllib.parse.urlencode(params)}"

def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = load_json(HISTORY_PATH, default=[])
    applied_urls = set(item.get("url") for item in history)

    min_fit_score = cfg.get("min_fit_score", 7)
    queries = cfg.get("search_queries", ["Java Developer", "Java разработчик", "Java"])
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    print("=" * 70)
    print("🚀 Запуск агента поиска и откликов на ХАБР КАРЬЕРЕ (career.habr.com)")
    print(f"👤 Соискатель: {candidate_cfg.get('name', 'Александр Линдеманн')}")
    print(f"🎯 Поисковые запросы: {', '.join(queries)}")
    print(f"⚡ Режим: Полный проход страниц поисковой выдачи")
    print(f"📎 Файлы резюме: PDF готовы к прикреплению")
    print(f"⏱️  Интервал между откликами: >= 12 секунд (соблюдение лимитов Хабра)")
    print("=" * 70)

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    applications_count = 0

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=HABR_USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        )
        
        page = context.new_page()
        Stealth().apply_stealth_sync(page)

        for query in queries:
            print(f"\n🌐 Поиск вакансий на Хабре по запросу: '{query}'")
            for page_idx in range(1, 30):
                search_url = build_habr_search_url(query, page_num=page_idx)
                print(f"\n📄 [Хабр | '{query}'] Страница {page_idx}...")
                print(f"🔗 URL: {search_url}")

                try:
                    page.goto(search_url, wait_until="domcontentloaded")
                    page.wait_for_timeout(2500)
                except Exception as e:
                    print(f"⚠️ Ошибка загрузки страницы: {e}")
                    break

                vacancy_links = []
                links_elements = page.query_selector_all('a[href*="/vacancies/"]')
                for el in links_elements:
                    href = el.get_attribute("href")
                    title = el.inner_text().strip()
                    if href and title:
                        match = re.search(r'/vacancies/(\d+)', href)
                        if match:
                            vacancy_id = match.group(1)
                            clean_url = f"https://career.habr.com/vacancies/{vacancy_id}"
                            if clean_url not in applied_urls and clean_url not in [item["url"] for item in vacancy_links]:
                                vacancy_links.append({"title": title, "url": clean_url})

                print(f"📋 Найдено вакансий на странице {page_idx}: {len(vacancy_links)}")
                if len(vacancy_links) == 0:
                    print(f"🏁 Вакансии по запросу '{query}' на Хабре подошли к концу.")
                    break

                for idx, item in enumerate(vacancy_links, start=1):
                    print("\n" + "-" * 70)
                    print(f"[{applications_count + 1}] 🎯 Вакансия: {item['title']}")
                    print(f"🔗 Ссылка: {item['url']}")

                    try:
                        page.goto(item["url"], wait_until="domcontentloaded")
                        page.wait_for_timeout(1500)

                        # 1. Проверяем, не откликались ли ранее
                        page_html = page.content().lower()
                        already_applied = page.query_selector('a:has-text("Посмотреть отклик")') or \
                                          page.query_selector('button:has-text("Посмотреть отклик")') or \
                                          "посмотреть отклик" in page_html or \
                                          "вы откликнулись" in page_html or \
                                          "отклик отправлен" in page_html

                        if already_applied:
                            print("⏭️  Вы уже откликались на эту вакансию ('Посмотреть отклик'). Сохраняем в историю и пропускаем.")
                            applied_urls.add(item["url"])
                            history.append({
                                "platform": "Хабр Карьера",
                                "title": item["title"],
                                "company": extract_habr_company(page),
                                "url": item["url"],
                                "score": 8,
                                "status": "УЖЕ_ОТКЛИКНУЛИСЬ",
                                "applied_at": datetime.now().isoformat()
                            })
                            save_json(HISTORY_PATH, history)
                            continue

                        company = extract_habr_company(page)
                        desc_el = page.query_selector('.style-ugc, .vacancy-description')
                        desc_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3500]

                        lang = detect_language(item["title"] + " " + desc_text)
                        chosen_letter = cover_letters.get(lang, cover_letters.get("ru", ""))
                        pdf_path = f"/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_{lang}.pdf"
                        print(f"🏢 Компания: {company} | Язык: {'🇬🇧 Английский' if lang == 'en' else '🇷🇺 Русский'}")

                        # 2. Оценка соответствия через Qwen 27B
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
                            print(f"✅ Оценка {score} >= {min_fit_score}. Отправляем отклик...")
                            
                            apply_btn = page.query_selector('button:has-text("Откликнуться")') or \
                                        page.query_selector('a:has-text("Откликнуться")') or \
                                        page.query_selector('a[href*="/responses/new"]')

                            if apply_btn:
                                target_page = page
                                is_external = False

                                try:
                                    with context.expect_page(timeout=3000) as ext_page_info:
                                        apply_btn.click()
                                    target_page = ext_page_info.value
                                    is_external = True
                                    target_page.wait_for_load_state("domcontentloaded")
                                    print(f"🌐 Вакансия открыла сторонний сайт работодателя: {target_page.url}")
                                except Exception:
                                    page.wait_for_timeout(2000)
                                    if "career.habr.com" not in page.url:
                                        is_external = True
                                        print(f"🌐 Произошел переход на сторонний сайт: {page.url}")

                                if is_external:
                                    print("🚀 Заполняем форму на внешнем сайте ATS компании...")
                                    ok, ats_reason = apply_to_external_site(target_page, candidate_cfg, chosen_letter, pdf_path, qa_cfg)
                                    if target_page != page:
                                        target_page.close()

                                    if ok:
                                        print(f"🎉 ОТКЛИК НА ВНЕШНЕМ САЙТЕ УСПЕШНО ОТПРАВЛЕН! ({ats_reason})")
                                        log_application("Хабр Карьера (ATS)", item["title"], company, item["url"], score, lang, "УСПЕШНО ОТПРАВЛЕНО", ats_reason)
                                        history.append({
                                            "platform": "Хабр Карьера (ATS)",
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
                                        print(f"⚠️ Не удалось откликнуться на стороннем сайте: {ats_reason}")
                                        log_application("Хабр Карьера (ATS)", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", ats_reason)

                                else:
                                    # Заполняем форму Хабра
                                    success = fill_habr_response(page, chosen_letter, candidate_cfg, lang)
                                    if success:
                                        log_application(
                                            platform="Хабр Карьера",
                                            title=item["title"],
                                            company=company,
                                            url=item["url"],
                                            score=score,
                                            lang=lang,
                                            status="УСПЕШНО ОТПРАВЛЕНО",
                                            reason="Внутренний отклик Хабр Карьеры"
                                        )
                                        history.append({
                                            "platform": "Хабр Карьера",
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
                                    else:
                                        log_application(
                                            platform="Хабр Карьера",
                                            title=item["title"],
                                            company=company,
                                            url=item["url"],
                                            score=score,
                                            lang=lang,
                                            status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                            reason="Форма отклика не отправилась или требует капчу"
                                        )

                            else:
                                reason_msg = "Кнопка прямого отклика не найдена"
                                print(f"⚠️ {reason_msg}")
                                log_application("Хабр Карьера", item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", reason_msg)

                        else:
                            print(f"⏭️  Оценка {score} < {min_fit_score}. Пропускаем (не Java-стек).")
                            log_application(
                                platform="Хабр Карьера",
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
        print(f"🏁 Завершено! Отправлено новых откликов на Хабре: {applications_count}")
        print("📁 Журнал: applications_log.csv и applications_log.md")
        print("=" * 70)
        context.close()

if __name__ == "__main__":
    main()
