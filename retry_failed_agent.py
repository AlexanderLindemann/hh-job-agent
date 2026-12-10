#!/Users/aleksandrlindemann/Desktop/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import re
import json
import time
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from llm import get_llm_client, llm_diagnose_application_failure, clean_screening_answer, llm_analyze_modal_action, llm_analyze_next_step
from logger import update_application_log, log_application
from ats_handler import apply_to_external_site, extract_interactive_dom_elements, dismiss_cookie_banners
from captcha_solver import check_and_solve_captcha, solve_robot_verification_or_captcha
from telegram_sender import send_telegram_message
from email_sender import send_email_application
from browser_streamer import BrowserStreamer
import browser_resilience
import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
USER_DATA_DIR = os.path.abspath("./browser_data")
HIRIFY_USER_DATA_DIR = os.path.abspath("./hirify_browser_data")
GETMATCH_USER_DATA_DIR = os.path.abspath("./getmatch_browser_data")
HABR_USER_DATA_DIR = os.path.abspath("./habr_browser_data")
LINKEDIN_USER_DATA_DIR = os.path.abspath("./linkedin_browser_data")

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.exists(lock_file) or os.path.islink(lock_file):
        try:
            os.remove(lock_file)
        except Exception:
            pass

def notify_user_macos(title, message):
    try:
        from captcha_solver import notify_macos, alert_sound
        notify_macos(title, message, min_interval_sec=0.0)
        alert_sound(min_interval_sec=0.0)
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

def detect_item_platform(item):
    """Определяет платформу вакансии по URL или сохраненным метаданным."""
    p = str(item.get("platform", "")).lower()
    u = str(item.get("url", "")).lower()
    if u.startswith("tg://") or "telegram" in p:
        return "Telegram"
    if u.startswith("mailto:") or "email" in p:
        return "Email"
    if "hh.ru" in u or "headhunter" in p:
        return "HeadHunter"
    if "career.habr.com" in u or "хабр" in p or "habr" in p:
        return "Хабр Карьера"
    if "getmatch" in u or "getmatch" in p:
        return "GetMatch"
    if "hirify" in u or "hirify" in p:
        return "Hirify.me"
    if "linkedin" in u or "linkedin" in p:
        return "LinkedIn"
    return "External"

def is_failed_application(item, min_score=7, hours_limit=24):
    """
    Определяет, является ли запись неудачной попыткой отклика за последние 24 часа,
    требующей повторного анализа.

    НЕ берем в повторную обработку:
    1. Успешно отправленные отклики.
    2. Пропущенные по низкому скору вакансии.
    3. Ссылки Telegram (tg://) и Email (mailto:) — они не являются веб-сайтами для браузера.
    4. Вакансии, которые уже были окончательно диагностированы (diagnosed=True).
    5. Вакансии с окончательными, подтверждёнными причинами (404, архив, закрыта,
       таймаут портала компании, закрыта в ATS, требует ручной регистрации, уже было общение).
    
    Берем ТОЛЬКО те, где причина поверхностная или не установлена:
    'кнопка не найдена', 'опросник не подтвердился', 'форма не распознана' и т.д.
    """
    if not isinstance(item, dict):
        return False
    status = str(item.get("status", "")).upper()
    score = item.get("score", 0)

    # Пропускаем успешные
    if "УСПЕШ" in status:
        return False
    # Пропускаем отфильтрованные / нерелевантные
    if "ПРОПУЩЕНО" in status:
        return False

    url_str = str(item.get("url", "")).strip().lower()
    # Ссылки на телеграм-посты и mailto не предназначены для прямого перехода браузером Playwright
    if url_str.startswith("tg://") or "tg://" in url_str or url_str.startswith("mailto:"):
        return False

    # Запись должна иметь явный признак ошибки или неудавшегося отклика
    is_failed = ("НЕ УДАЛОСЬ" in status or "ОШИБКА" in status or "FAILED" in status)
    if not is_failed or score < min_score:
        return False

    # Если вакансия уже была окончательно диагностирована
    if item.get("diagnosed") is True:
        return False

    # Проверяем причину отказа: если причина уже окончательная и подтверждённая,
    # повторно пытаться отправлять резюме не нужно
    reason_lower = str(item.get("reason", "")).lower()
    definitive_reasons = [
        "404", "not found", "в архиве", "архив", "закрыта", "закрыто",
        "снята с публикации", "удалена", "таймаут", "timeout",
        "портал компании недоступен", "недоступен", "не доступен",
        "net::err_aborted", "net::err_connection", "connection refused", "cannot navigate to invalid",
        "кнопка подачи заявки не обнаружен", "кнопка отклика или форма не обнаружены",
        "форма заявки или кнопка отклика отсутствует", "вакансия закрыта в ats",
        "нет возможности оставить резюме", "форма отклика отсутствует", "отсутствует форма", "форма отсутствует",
        "не найдены контакты", "контакты не найдены", "не является формой отклика", "нет кнопки отклика",
        "требуется предварительная авторизация", "требуется регистрация",
        "требуется ручная авторизация", "уже отправлен", "уже откликались",
        "отклик уже отправлен", "резюме доставлено", "заявка отправлена",
        "уже было общение", "в gmail обнаружены", "письмо уже отправлено",
        "к списку", "пост в linkedin"
    ]
    if any(sig in reason_lower for sig in definitive_reasons):
        return False

    # Проверка времени (по умолчанию за 24 часа)
    if hours_limit:
        app_time_str = item.get("applied_at") or item.get("timestamp") or ""
        if app_time_str:
            try:
                app_dt = datetime.fromisoformat(app_time_str)
                if datetime.now() - app_dt > timedelta(hours=hours_limit):
                    return False
            except Exception:
                pass

    return True

def get_browser_dir_for_platform(platform, url):
    """Подбирает соответствующий профиль браузера под платформу вакансии."""
    url_l = (url or "").lower()
    plat_l = (platform or "").lower()

    if "linkedin" in url_l or "linkedin" in plat_l:
        return LINKEDIN_USER_DATA_DIR
    if "habr" in url_l or "habr" in plat_l or "хабр" in plat_l:
        return HABR_USER_DATA_DIR
    if "hirify" in url_l or "hirify" in plat_l:
        return HIRIFY_USER_DATA_DIR
    if "getmatch" in url_l or "getmatch" in plat_l:
        return GETMATCH_USER_DATA_DIR
    return USER_DATA_DIR

def run_retry_failed_vacancies(only_platform=None, hours_limit=24):
    print("\n" + "=" * 70)
    print("🔄 АНАЛИЗ ПРОШЕДШЕЙ РАБОТЫ ЗА 24 ЧАСА: ПОВТОРНАЯ ОБРАБОТКА НЕУСПЕШНЫХ ОТКЛИКОВ")
    print("=" * 70)

    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = db.get_all_vacancies()

    min_score = cfg.get("min_fit_score", 7)
    candidate_cfg = cfg.get("candidate", {})
    cover_letters = cfg.get("cover_letters", {})
    default_letter_ru = cover_letters.get("ru", "")
    default_letter_en = cover_letters.get("en", "")
    cv_files = cfg.get("cv_files", {})
    default_pdf_ru = cv_files.get("ru", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf")
    default_pdf_en = cv_files.get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")

    from check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Повтор неуспешных откликов")

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    # Отбираем неуспешные попытки за 24 часа
    candidates_to_retry = []
    for item in history:
        if is_failed_application(item, min_score=min_score, hours_limit=hours_limit):
            plat = detect_item_platform(item)
            if only_platform and only_platform.lower() not in plat.lower():
                continue
            candidates_to_retry.append(item)

    if not candidates_to_retry:
        print("✅ Все отклики за последние 24 часа либо успешно отправлены, либо уже имеют подтверждённую окончательную причину отказа. Повторная обработка не требуется.")
        return 0, 0

    print(f"📋 Найдено {len(candidates_to_retry)} неуспешных откликов за прошедшие {hours_limit}ч:")
    for idx, c in enumerate(candidates_to_retry, 1):
        plat = detect_item_platform(c)
        print(f"  [{idx}] {plat} | {c.get('company')} — {c.get('title')} ({c.get('score')}/10)")
        print(f"      🔗 {c.get('url')}")
        print(f"      Предыдущая причина: {c.get('reason')}")

    successful_retries = 0
    diagnosed_count = 0

    # Группируем по браузерному профилю для эффективного использования контекста
    items_by_profile = {}
    for item in candidates_to_retry:
        plat = detect_item_platform(item)
        p_dir = get_browser_dir_for_platform(plat, item.get("url"))
        items_by_profile.setdefault(p_dir, []).append(item)

    with sync_playwright() as p:
        for p_dir, items in items_by_profile.items():
            print(f"\n🌐 Запуск браузера с профилем: {os.path.basename(p_dir)} (вакансий: {len(items)})...")
            cleanup_stale_singleton_lock(p_dir)
            try:
                is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
                context = p.chromium.launch_persistent_context(
                    user_data_dir=p_dir,
                    headless=is_headless,
                    chromium_sandbox=True,
                    user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled", "--start-maximized", "--test-type"]
                )
                context.add_init_script("""
                    // Prevent websites from opening separate popup windows with custom dimensions
                    const _origOpen = window.open;
                    window.open = function(url, target, features) {
                        return _origOpen.call(this, url, target || '_blank');
                    };
                """)
            except Exception as e_launch:
                print(f"⚠️ Не удалось открыть профиль {p_dir}: {e_launch}")
                continue

            base_page = context.pages[0] if context.pages else context.new_page()
            streamer = BrowserStreamer(stage_name="Smart Retry")
            streamer.attach(base_page, context)
            try:
                if base_page.url == "about:blank" or not base_page.url:
                    base_page.goto("about:blank")
            except Exception:
                pass

            for item in items:
                page = context.new_page()
                Stealth().apply_stealth_sync(page)
                vac_url = item.get("url", "")
                title = item.get("title", "")
                company = item.get("company", "")
                platform = detect_item_platform(item)
                score = item.get("score", 8)
                lang = item.get("lang", "ru")

                print("\n" + "-" * 65)
                print(f"🎯 [Повторная попытка] {platform} | {company} — {title} ({score}/10)")
                print(f"🔗 URL: {vac_url}")

                # Подготавливаем письмо и PDF
                if platform == "LinkedIn" or "linkedin.com" in vac_url.lower():
                    lang = "en"
                    base_letter = default_letter_en
                    clean_base = re.sub(r'^(добрый день!|hello!|здравствуйте!)\s*', '', base_letter, flags=re.IGNORECASE).strip()
                    chosen_letter = f"Hello!\nApplying for the {title} position at {company}.\n\n" + clean_base
                    pdf_path = default_pdf_en
                else:
                    base_letter = default_letter_en if lang == "en" else default_letter_ru
                    clean_base = re.sub(r'^(добрый день!|hello!|здравствуйте!)\s*', '', base_letter, flags=re.IGNORECASE).strip()
                    if lang == "en":
                        chosen_letter = f"Hello!\nApplying for the {title} position at {company}.\n\n" + clean_base
                    else:
                        chosen_letter = f"Добрый день!\nОткликаюсь на вакансию: {title} в {company}.\n\n" + clean_base
                    pdf_path = default_pdf_en if lang == "en" else default_pdf_ru

                applied_successfully = False
                retry_skipped_auth = False
                apply_details = ""
                final_diagnosed_reason = ""

                try:
                    page.goto(vac_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2500)
                    check_and_solve_captcha(page)
                    dismiss_cookie_banners(page)
                except Exception as e_nav:
                    final_diagnosed_reason = f"Не удалось загрузить страницу вакансии: {str(e_nav)[:70]}"

                if not final_diagnosed_reason:
                    try:
                        body_text = page.inner_text("body", timeout=5000).lower()
                    except Exception:
                        body_text = ""

                    # =========================================================
                    # 1. Проверяем, не был ли отклик уже отправлен соискателем
                    # =========================================================
                    already_applied_signals = [
                        "отклик уйдёт рекрутёру", "открыть отклик", "вы откликнулись",
                        "отклик отправлен", "вы уже откликались", "резюме доставлено",
                        "заявка отправлена"
                    ]
                    if any(sig in body_text for sig in already_applied_signals) or \
                       page.query_selector('button:has-text("Вы откликнулись"), button:has-text("Отклик отправлен"), a:has-text("Открыть отклик")'):
                        applied_successfully = True
                        apply_details = "Отклик уже отправлен соискателем ранее (подтверждено на странице)"
                        print(f"🎉 ОБНАРУЖЕНО: {apply_details}")

                    # =========================================================
                    # 2. Проверяем статус архива / 404
                    # =========================================================
                    if not applied_successfully:
                        archive_signals = [
                            "страница не найдена", "404", "вакансия в архиве",
                            "вакансия закрыта", "снята с публикации", "прием откликов завершен"
                        ]
                        if any(sig in body_text for sig in archive_signals):
                            final_diagnosed_reason = "Вакансия закрыта работодателем или удалена с сайта (404 / Архив)"
                            print(f"🛑 ОБНАРУЖЕНО: {final_diagnosed_reason}")

                    # =========================================================
                    # 3. Обработка HIRIFY.ME
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason and platform == "Hirify.me":
                        apply_btn = page.query_selector('button:has-text("Откликнуться"), button:has-text("Контакты"), a:has-text("Откликнуться")')
                        if apply_btn:
                            print(f"👉 Нажимаем кнопку '{apply_btn.inner_text().strip()}'...")
                            try:
                                apply_btn.click(timeout=4000)
                            except Exception:
                                apply_btn.evaluate("el => el.click()")
                            page.wait_for_timeout(2000)

                        # 0. Быстрое закрытие известного окна предупреждения о мошенниках Hirify
                        from ats_handler import dismiss_hirify_scam_warning
                        dismiss_hirify_scam_warning(page)

                        d_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal')
                        d_txt_check = d_el.inner_text().lower() if d_el and d_el.is_visible() else ""
                        is_contacts_modal = any(w in d_txt_check for w in ["ссылки для отклика", "скопировать", "загружаем контакт", "email:", "telegram:", "url:"])

                        # Проверяем внутреннюю форму отклика Hirify
                        ta = page.query_selector('#vacancy-application-cover-letter, textarea.apply-textarea, textarea[placeholder*="Почему вы откликаетесь" i]')
                        sub_btn = page.query_selector('button:has-text("Отправить отклик"), button:has-text("Отправить заявку")')

                        has_internal_form = False
                        if ta and ta.is_visible():
                            has_internal_form = True
                        elif sub_btn and sub_btn.is_visible() and not is_contacts_modal:
                            has_internal_form = True

                        if has_internal_form:
                            print("📝 Заполняем встроенную форму Hirify.me...")
                            if ta:
                                ta.fill(chosen_letter)
                                ta.dispatch_event("input")
                                ta.dispatch_event("change")
                                page.wait_for_timeout(500)
                            if sub_btn:
                                sub_btn.click()
                                page.wait_for_timeout(3000)
                                if "отклик отправлен" in page.inner_text("body").lower() or not (d_el and d_el.is_visible()):
                                    applied_successfully = True
                                    apply_details = "Внутренняя форма отклика Hirify.me (профиль + мотивация)"
                                    print("🎉 Успешно отправлен отклик через форму Hirify.me!")

                        # Сбор всех контактов и мультиканальный отклик
                        if not applied_successfully:
                            dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal, div[class*="modal"]')
                            d_text = dialog_el.inner_text() if (dialog_el and dialog_el.is_visible()) else ""
                            d_links = dialog_el.query_selector_all('a') if (dialog_el and dialog_el.is_visible()) else page.query_selector_all('a[href*="t.me/"], a[href*="telegram.me/"], [href^="tg://"], a[href^="mailto:"]')

                            all_tg_contacts = []
                            all_email_contacts = []
                            all_external_urls = []

                            # Telegram
                            for lk in d_links:
                                href = lk.get_attribute("href") or ""
                                txt = lk.inner_text().strip()
                                if any(w in href.lower() for w in ["hirify_support", "support", "channel", "group", "bot_father", "scam-alert"]):
                                    continue
                                if re.search(r't\.me/[^/]+/\d+', href):
                                    continue
                                if any(w in href.lower() for w in ["t.me/", "telegram.me/", "tg://"]):
                                    if href not in all_tg_contacts:
                                        all_tg_contacts.append(href)
                                m_lk = re.search(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', txt, re.IGNORECASE)
                                if m_lk and "hirify" not in m_lk.group(1).lower():
                                    tg_u = f"@{m_lk.group(1)}"
                                    if tg_u not in all_tg_contacts:
                                        all_tg_contacts.append(tg_u)

                            if d_text:
                                for m_tg in re.finditer(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', d_text, re.IGNORECASE):
                                    u = m_tg.group(1)
                                    if "hirify" not in u.lower():
                                        tg_u = f"@{u}"
                                        if tg_u not in all_tg_contacts:
                                            all_tg_contacts.append(tg_u)
                            # Email
                            for lk in d_links:
                                href = lk.get_attribute("href") or ""
                                if href.startswith("mailto:"):
                                    clean_em = href.replace("mailto:", "").split("?")[0].strip()
                                    if clean_em and "@" in clean_em and clean_em not in all_email_contacts:
                                        all_email_contacts.append(clean_em)

                            if d_text:
                                for m_em in re.finditer(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', d_text):
                                    em = m_em.group(0).strip()
                                    if not any(w in em.lower() for w in ["hirify", "support", "example"]):
                                        if em not in all_email_contacts:
                                            all_email_contacts.append(em)

                                text_without_emails = re.sub(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', ' ', d_text)
                                for m_at in re.finditer(r'(?<![a-zA-Z0-9_.+-])@([a-zA-Z0-9_]{4,})\b(?!\.[a-zA-Z])', text_without_emails):
                                    u = m_at.group(0)
                                    u_clean = u.lstrip("@").lower()
                                    if not any(u_clean in em.lower() for em in all_email_contacts) and not any(w in u.lower() for w in ["hirify", "devs_it", "support", "gmail", "mail", "yandex"]):
                                        if u not in all_tg_contacts:
                                            all_tg_contacts.append(u)

                            # External URLs
                            for lk in d_links:
                                href = lk.get_attribute("href") or ""
                                txt = lk.inner_text().strip()
                                if any(w in href.lower() for w in ["support", "blog", "faq", "scam-alert", "t.me", "telegram"]):
                                    continue
                                m_url = re.search(r'https?://[^\s"\'<>]+', txt)
                                if m_url:
                                    url_cand = m_url.group(0)
                                    if not any(w in url_cand.lower() for w in ["hirify", "t.me", "telegram", "support"]):
                                        if url_cand not in all_external_urls:
                                            all_external_urls.append(url_cand)
                                if "/go/" in href or (href.startswith("http") and "hirify.me" not in href):
                                    if not any(w in href.lower() for w in ["t.me", "telegram"]):
                                        if href not in all_external_urls:
                                            all_external_urls.append(href)

                            if d_text:
                                for found_url in re.findall(r'https?://[^\s"\'<>]+', d_text):
                                    if not any(w in found_url.lower() for w in ["hirify", "support", "blog", "t.me", "telegram", "faq"]):
                                        if found_url not in all_external_urls:
                                            all_external_urls.append(found_url)

                            # Если контакты все еще не найдены:
                            if not (all_tg_contacts or all_email_contacts or all_external_urls):
                                dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal, div[class*="modal"]')
                                d_snippet = (dialog_el.inner_text().lower() if (dialog_el and dialog_el.is_visible()) else page.inner_text("body")[:1000].lower())
                                plus_signals = ["подробнее о plus", "подписка plus", "доступно только в plus", "требуется подписка plus", "оформить plus", "купить plus", "hirify plus"]
                                if any(ps in d_snippet for ps in plus_signals) or page.query_selector('button:has-text("Подробнее о Plus"), a:has-text("Подробнее о Plus")'):
                                    print("🔒 [Hirify Plus] Для отклика на данную вакансию требуется подписка Plus. Пропускаем клик.")
                                    final_diagnosed_reason = "Для отклика на вакансию требуется подписка Plus"
                                else:
                                    print(f"🧠 Контакты в модальном окне не обнаружены (возможно предупреждение или запрос подтверждения). Запрашиваем анализ через {model_name}...")
                                    try:
                                        dom_items = extract_interactive_dom_elements(page)
                                        filtered_dom_items = [
                                            it for it in dom_items
                                            if not any(w in it.get("text", "").lower() for w in ["plus", "подписк", "купить", "тариф", "оформить"])
                                        ]
                                        decision = llm_analyze_modal_action(
                                            client=llm_client,
                                            model_name=model_name,
                                            page_title=page.title(),
                                            dialog_text=d_snippet,
                                            interactive_elements=filtered_dom_items
                                        )
                                        if decision and decision.get("click_target_id"):
                                            target_id = decision.get("click_target_id")
                                            matched_el = next((it for it in filtered_dom_items if it.get("id") == target_id), None)
                                            if matched_el and matched_el.get("selector"):
                                                print(f"👉 [LLM Навигатор] Нажимаем кнопку #{target_id}: '{matched_el.get('text')}' ({decision.get('reason')})...")
                                                try:
                                                    page.evaluate(f"document.querySelector('{matched_el['selector']}').click()")
                                                except Exception:
                                                    page.click(matched_el["selector"], timeout=4000)
                                                page.wait_for_timeout(2500)

                                            # Повторно сканируем контакты
                                            dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal, div[class*="modal"]')
                                            d_text = dialog_el.inner_text() if (dialog_el and dialog_el.is_visible()) else ""
                                            d_links = dialog_el.query_selector_all('a') if (dialog_el and dialog_el.is_visible()) else page.query_selector_all('a[href*="t.me/"], a[href*="telegram.me/"], [href^="tg://"], a[href^="mailto:"]')

                                            for lk in d_links:
                                                href = lk.get_attribute("href") or ""
                                                txt = lk.inner_text().strip()
                                                if any(w in href.lower() for w in ["hirify_support", "support", "bot_father", "scam-alert"]):
                                                    continue
                                                if re.search(r't\.me/[^/]+/\d+', href):
                                                    continue
                                                if any(w in href.lower() for w in ["t.me/", "telegram.me/", "tg://"]):
                                                    if href not in all_tg_contacts:
                                                        all_tg_contacts.append(href)
                                                m_lk = re.search(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', txt, re.IGNORECASE)
                                                if m_lk and "hirify" not in m_lk.group(1).lower():
                                                    tg_u = f"@{m_lk.group(1)}"
                                                    if tg_u not in all_tg_contacts:
                                                        all_tg_contacts.append(tg_u)

                                            if d_text:
                                                for m_tg in re.finditer(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', d_text, re.IGNORECASE):
                                                    u = m_tg.group(1)
                                                    if "hirify" not in u.lower():
                                                        tg_u = f"@{u}"
                                                        if tg_u not in all_tg_contacts:
                                                            all_tg_contacts.append(tg_u)
                                            for lk in d_links:
                                                href = lk.get_attribute("href") or ""
                                                if href.startswith("mailto:"):
                                                    clean_em = href.replace("mailto:", "").split("?")[0].strip()
                                                    if clean_em and "@" in clean_em and clean_em not in all_email_contacts:
                                                        all_email_contacts.append(clean_em)

                                            if d_text:
                                                for m_em in re.finditer(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', d_text):
                                                    em = m_em.group(0).strip()
                                                    if not any(w in em.lower() for w in ["hirify", "support", "example"]):
                                                        if em not in all_email_contacts:
                                                            all_email_contacts.append(em)

                                                text_without_emails = re.sub(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', ' ', d_text)
                                                for m_at in re.finditer(r'(?<![a-zA-Z0-9_.+-])@([a-zA-Z0-9_]{4,})\b(?!\.[a-zA-Z])', text_without_emails):
                                                    u = m_at.group(0)
                                                    u_clean = u.lstrip("@").lower()
                                                    if not any(u_clean in em.lower() for em in all_email_contacts) and not any(w in u.lower() for w in ["hirify", "devs_it", "support", "gmail", "mail", "yandex"]):
                                                        if u not in all_tg_contacts:
                                                            all_tg_contacts.append(u)

                                            for lk in d_links:
                                                href = lk.get_attribute("href") or ""
                                                txt = lk.inner_text().strip()
                                                if any(w in href.lower() for w in ["support", "blog", "faq", "scam-alert", "t.me", "telegram"]):
                                                    continue
                                                m_url = re.search(r'https?://[^\s"\'<>]+', txt)
                                                if m_url:
                                                    url_cand = m_url.group(0)
                                                    if not any(w in url_cand.lower() for w in ["hirify", "t.me", "telegram", "support"]):
                                                        if url_cand not in all_external_urls:
                                                            all_external_urls.append(url_cand)
                                                if "/go/" in href or (href.startswith("http") and "hirify.me" not in href):
                                                    if not any(w in href.lower() for w in ["t.me", "telegram"]):
                                                        if href not in all_external_urls:
                                                            all_external_urls.append(href)
                                    except Exception as e_llm:
                                        print(f"ℹ️ Ошибка LLM анализа модального окна: {e_llm}")

                            # Мультиканальная отправка по всем собранным каналам
                            successful_channels = []
                            failed_channels = []

                            print(f"📋 Извлечены контакты для отклика: Telegram={all_tg_contacts}, Email={all_email_contacts}, Ссылки={all_external_urls}")

                            # 1) Telegram каналы
                            for tg_cand in all_tg_contacts:
                                print(f"🤖 [Telegram] Подготовка к отправке отклика для: {tg_cand}")
                                ok_tg, r_tg = send_telegram_message(
                                    contact_str=tg_cand,
                                    message_text=chosen_letter,
                                    cv_file=pdf_path,
                                    playwright_instance=p,
                                    vacancy_title=title,
                                    company=company,
                                    llm_client=llm_client,
                                    model_name=model_name
                                )
                                if ok_tg:
                                    successful_channels.append(f"Telegram ({tg_cand})")
                                else:
                                    failed_channels.append(f"Telegram {tg_cand}: {r_tg}")

                            # 2) Email каналы
                            for em_cand in all_email_contacts:
                                print(f"📧 [Email] Подготовка к отправке резюме на: {em_cand}")
                                ok_em, r_em = send_email_application(
                                    to_email=em_cand,
                                    vacancy_title=title,
                                    company=company,
                                    cover_letter=chosen_letter,
                                    cv_pdf_path=pdf_path,
                                    context=context,
                                    playwright_instance=p
                                )
                                if ok_em:
                                    successful_channels.append(f"Email ({em_cand})")
                                else:
                                    failed_channels.append(f"Email {em_cand}: {r_em}")

                            # 3) Внешние ссылки / ATS
                            for ext_cand in all_external_urls:
                                print(f"🌐 [Hirify] Переходим по внешней ссылке вакансии: {ext_cand}")
                                ats_tab = context.new_page()
                                try:
                                    ats_tab.goto(ext_cand, wait_until="domcontentloaded", timeout=25000)
                                    ats_tab.wait_for_timeout(2500)
                                    if any(w in ats_tab.url.lower() for w in ["t.me/", "telegram.me/"]):
                                        tg_redir_url = ats_tab.url
                                        print(f"💬 Редирект в Telegram: {tg_redir_url}")
                                        ok_tg, r_tg = send_telegram_message(
                                            contact_str=tg_redir_url,
                                            message_text=chosen_letter,
                                            cv_file=pdf_path,
                                            playwright_instance=p,
                                            vacancy_title=title,
                                            company=company,
                                            llm_client=llm_client,
                                            model_name=model_name
                                        )
                                        if ok_tg:
                                            successful_channels.append(f"Telegram-редирект ({tg_redir_url})")
                                        else:
                                            failed_channels.append(f"Telegram-редирект {tg_redir_url}: {r_tg}")
                                    else:
                                        dismiss_cookie_banners(ats_tab)
                                        solve_robot_verification_or_captcha(ats_tab)
                                        ext_meta = {}
                                        ok_ats, r_ats = apply_to_external_site(
                                            page=ats_tab,
                                            candidate_cfg=candidate_cfg,
                                            cover_letter=chosen_letter,
                                            pdf_path=pdf_path,
                                            qa_cfg=qa_cfg,
                                            vacancy_title=title,
                                            company=company,
                                            playwright_instance=p,
                                            outcome_meta=ext_meta,
                                        )
                                        if ok_ats:
                                            successful_channels.append(f"Внешний сайт / ATS ({ats_tab.url})")
                                            print(f"✅ Успех по внешней ссылке: {ats_tab.url} ({r_ats})")
                                        else:
                                            if ext_meta.get("status") == "skipped_auth":
                                                retry_skipped_auth = True
                                            failed_channels.append(f"Внешний сайт {ext_cand}: {r_ats}")
                                except Exception as e_ats_nav:
                                    print(f"⚠️ Ошибка навигации по внешней ссылке: {e_ats_nav}")
                                    failed_channels.append(f"Внешний сайт {ext_cand}: {str(e_ats_nav)[:80]}")
                                finally:
                                    if not ats_tab.is_closed():
                                        try:
                                            ats_tab.close()
                                        except Exception:
                                            pass

                            if successful_channels:
                                applied_successfully = True
                                apply_details = "Успешно отправлено через каналы: " + ", ".join(successful_channels)
                            elif failed_channels:
                                final_diagnosed_reason = "; ".join(failed_channels[:2])

                    # =========================================================
                    # 4. Обработка ХАБР КАРЬЕРА / ВНЕШНИЙ ATS
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason and platform == "Хабр Карьера":
                        ext_btn = page.query_selector('a:has-text("Откликнуться у компании"), a[href*="/external_response"], button:has-text("Откликнуться")')
                        if ext_btn:
                            href = ext_btn.get_attribute("href") or ""
                            ext_url = ("https://career.habr.com" + href) if href.startswith("/") else href
                            print(f"🌐 Переходим на внешний портал компании: {ext_url}")
                            ext_nav_ok = False
                            try:
                                page.goto(ext_url, wait_until="domcontentloaded", timeout=20000)
                                page.wait_for_timeout(2500)
                                dismiss_cookie_banners(page)
                                ext_nav_ok = True
                            except Exception as e_ext_nav:
                                print(f"⚠️ Ошибка перехода на внешний сайт: {e_ext_nav}")
                                final_diagnosed_reason = "Внешний портал компании недоступен (таймаут ответа сервера)"

                            if ext_nav_ok:
                                ext_body = ""
                                try:
                                    ext_body = page.inner_text("body", timeout=5000).lower()
                                except Exception:
                                    pass
                                if "404" in ext_body or "страница не найдена" in ext_body or "неверно указали адрес" in ext_body:
                                    final_diagnosed_reason = "Вакансия удалена или перемещена в архив на сайте работодателя (404 Not Found)"
                                else:
                                    # Заполняем внешнюю ATS форму через универсальный ATS handler
                                    print("📋 Запускаем интеллектуальный обработчик ATS...")
                                    ext_meta = {}
                                    ok_ats, r_ats = apply_to_external_site(
                                        page=page,
                                        candidate_cfg=candidate_cfg,
                                        cover_letter=chosen_letter,
                                        pdf_path=pdf_path,
                                        qa_cfg=qa_cfg,
                                        vacancy_title=title,
                                        company=company,
                                        playwright_instance=p,
                                        outcome_meta=ext_meta,
                                    )
                                    if ok_ats:
                                        applied_successfully = True
                                        apply_details = f"Внешний ATS работодателя ({r_ats})"
                                        print(f"🎉 Успешно отправлен отклик на внешнем сайте: {apply_details}")
                                    else:
                                        if ext_meta.get("status") == "skipped_auth":
                                            retry_skipped_auth = True
                                        final_diagnosed_reason = r_ats

                    # =========================================================
                    # 5. Обработка HEADHUNTER (hh.ru)
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason and platform == "HeadHunter":
                        try:
                            from search_and_apply import apply_with_letter_in_modal
                            ru_title = cfg.get("resume_titles", {}).get("ru", "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик")
                            en_title = cfg.get("resume_titles", {}).get("en", "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Engineer")
                            target_res_title = ru_title if lang == "ru" else en_title
                            ok_hh, r_hh = apply_with_letter_in_modal(
                                page=page,
                                letter=chosen_letter,
                                llm_client=llm_client,
                                model_name=model_name,
                                resume_text=cfg.get("resume", ""),
                                qa_cfg=qa_cfg,
                                candidate_cfg=candidate_cfg,
                                lang=lang,
                                target_resume_title=target_res_title
                            )
                            if ok_hh:
                                applied_successfully = True
                                apply_details = r_hh
                            else:
                                final_diagnosed_reason = r_hh
                        except Exception as e_hh_apply:
                            print(f"⚠️ Ошибка при отклике на HeadHunter: {e_hh_apply}")

                    # =========================================================
                    # 5.1 Обработка LINKEDIN (Easy Apply & External ATS)
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason and (platform == "LinkedIn" or "linkedin.com" in vac_url.lower()):
                        print("💼 [LinkedIn] Проверка возможности отклика через LinkedIn...")
                        dismiss_cookie_banners(page)
                        solve_robot_verification_or_captcha(page)

                        # Разворачиваем полное описание, если свернуто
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
                                page.wait_for_timeout(500)
                        except Exception:
                            pass

                        # Проверяем статус "Уже откликнулись"
                        is_li_applied = page.evaluate("""() => {
                            const b = document.body ? document.body.innerText : '';
                            return b.includes('Application submitted') || b.includes('Applied') ||
                                   !!document.querySelector('.jobs-s-apply__status, [aria-label*="Applied"]');
                        }""")
                        if is_li_applied:
                            applied_successfully = True
                            apply_details = "Отклик уже был отправлен на LinkedIn ранее"
                            print(f"🎉 ОБНАРУЖЕНО: {apply_details}")

                        if not applied_successfully:
                            # Ищем кнопки Easy Apply и External Apply
                            buttons_info = page.evaluate("""() => {
                                const allBtns = Array.from(document.querySelectorAll('button, a'));
                                const eaBtn = allBtns.find(b => {
                                    const txt = (b.innerText || '').trim();
                                    const aria = (b.getAttribute('aria-label') || '').trim();
                                    return (txt === 'Easy Apply' || aria.includes('Easy Apply')) && !aria.includes('Filter');
                                });
                                const extBtn = allBtns.find(b => {
                                    const txt = (b.innerText || '').trim();
                                    const aria = (b.getAttribute('aria-label') || '').trim();
                                    return (aria.includes('Apply on company website') || (txt === 'Apply' && b.tagName === 'A') || (aria.includes('Apply') && !aria.includes('Easy Apply') && !aria.includes('Filter')));
                                });
                                if (eaBtn) eaBtn.setAttribute('data-retry-apply', 'easy');
                                if (extBtn) extBtn.setAttribute('data-retry-apply', 'external');
                                return {
                                    has_ea: !!eaBtn,
                                    has_ext: !!extBtn
                                };
                            }""")

                            if buttons_info.get("has_ea"):
                                print("⚡ Найдена кнопка 'Easy Apply'. Запускаем LinkedIn Easy Apply...")
                                ea_el = page.query_selector('[data-retry-apply="easy"]')
                                if ea_el:
                                    try:
                                        ea_el.click()
                                    except Exception:
                                        ea_el.evaluate("e => e.click()")
                                    page.wait_for_timeout(1500)
                                    from linkedin_agent import handle_linkedin_easy_apply
                                    res_ea = handle_linkedin_easy_apply(
                                        page=page,
                                        candidate_cfg=candidate_cfg,
                                        qa_cfg=qa_cfg,
                                        llm_client=llm_client,
                                        model_name=model_name,
                                        resume_text=cfg.get("resume", ""),
                                        vacancy_title=title,
                                        company=company,
                                        lang=lang
                                    )
                                    ok_ea = res_ea[0] if isinstance(res_ea, tuple) else False
                                    r_ea = res_ea[1] if isinstance(res_ea, tuple) and len(res_ea) > 1 else str(res_ea)
                                    if ok_ea:
                                        applied_successfully = True
                                        apply_details = f"LinkedIn Easy Apply ({r_ea})"
                                        print(f"🎉 Успешно отправлен Easy Apply: {apply_details}")
                                    else:
                                        final_diagnosed_reason = r_ea

                            elif buttons_info.get("has_ext"):
                                print("🌐 Найдена кнопка внешнего отклика на сайте компании. Переходим на сайт...")
                                ext_btn = page.query_selector('[data-retry-apply="external"]')
                                ats_page = None
                                try:
                                    try:
                                        with context.expect_page(timeout=15000) as new_p_info:
                                            ext_btn.click()
                                        ats_page = new_p_info.value
                                    except Exception:
                                        ext_href = ext_btn.get_attribute("href") if ext_btn else ""
                                        if ext_href and ("http" in ext_href or "linkedin.com/safety" in ext_href):
                                            ats_page = context.new_page()
                                            ats_page.goto(ext_href, wait_until="domcontentloaded", timeout=25000)
                                        else:
                                            if ext_btn:
                                                ext_btn.evaluate("e => e.click()")
                                            page.wait_for_timeout(2000)
                                            if len(context.pages) > 1:
                                                ats_page = context.pages[-1]

                                    if ats_page:
                                        ats_page.wait_for_load_state("domcontentloaded", timeout=25000)
                                        print(f"🌐 Открылась страница внешнего ATS: {ats_page.url}")
                                        dismiss_cookie_banners(ats_page)
                                        solve_robot_verification_or_captcha(ats_page)
                                        ext_meta = {}
                                        ok_ats, r_ats = apply_to_external_site(
                                            page=ats_page,
                                            candidate_cfg=candidate_cfg,
                                            cover_letter=chosen_letter,
                                            pdf_path=pdf_path,
                                            qa_cfg=qa_cfg,
                                            vacancy_title=title,
                                            company=company,
                                            playwright_instance=p,
                                            outcome_meta=ext_meta,
                                        )
                                        if ok_ats:
                                            applied_successfully = True
                                            apply_details = f"Внешний ATS работодателя ({r_ats})"
                                            print(f"🎉 Успешно отправлен отклик на внешнем сайте: {apply_details}")
                                        else:
                                            if ext_meta.get("status") == "skipped_auth":
                                                retry_skipped_auth = True
                                            final_diagnosed_reason = r_ats
                                        is_dry = cfg.get("dry_run", False)
                                        if not is_dry:
                                            if not ats_page.is_closed():
                                                ats_page.close()
                                        else:
                                            print(f"👁️ [DRY RUN] Вкладка {ats_page.url} сохранена открытой для вашего анализа.")
                                            try:
                                                ats_page.bring_to_front()
                                            except Exception:
                                                pass
                                    else:
                                        final_diagnosed_reason = "Не удалось открыть внешнюю вкладку отклика"
                                except Exception as e_li_ext:
                                    print(f"⚠️ Ошибка внешнего перехода с LinkedIn: {e_li_ext}")
                                    final_diagnosed_reason = f"Ошибка внешнего перехода: {str(e_li_ext)[:60]}"
                            else:
                                print("⚠️ На странице LinkedIn не найдены активные кнопки Easy Apply или Apply.")

                    # =========================================================
                    # 5.2 Обработка ПРЯМЫХ ВНЕШНИХ САЙТОВ ATS (Ashby, Lever, Greenhouse, Sumsub, etc.)
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason and platform == "External":
                        print("📋 [External ATS] Запуск универсального обработчика внешнего карьерного сайта...")
                        dismiss_cookie_banners(page)
                        solve_robot_verification_or_captcha(page)
                        ext_meta = {}
                        ok_ats, r_ats = apply_to_external_site(
                            page=page,
                            candidate_cfg=candidate_cfg,
                            cover_letter=chosen_letter,
                            pdf_path=pdf_path,
                            qa_cfg=qa_cfg,
                            vacancy_title=title,
                            company=company,
                            playwright_instance=p,
                            outcome_meta=ext_meta,
                        )
                        if ok_ats:
                            applied_successfully = True
                            apply_details = f"Внешний ATS работодателя ({r_ats})"
                            print(f"🎉 Успешно отправлен отклик на внешнем сайте: {apply_details}")
                        else:
                            if ext_meta.get("status") == "skipped_auth":
                                retry_skipped_auth = True
                            final_diagnosed_reason = r_ats

                    # =========================================================
                    # 6. НЕЙРОСЕТЬ ПЕРЕХВАТЫВАЕТ УПРАВЛЕНИЕ (LLM ДИАГНОСТИКА)
                    # =========================================================
                    if not applied_successfully and not final_diagnosed_reason:
                        print(f"🧠 [LLM {model_name}] Стандартные действия не завершили отклик. Нейросеть анализирует страницу...")
                        dom_elements = extract_interactive_dom_elements(page)
                        snippet = page.inner_text("body")[:1500].replace('\n', ' ')
                        decision = llm_diagnose_application_failure(
                            client=llm_client,
                            model_name=model_name,
                            vacancy_title=title,
                            company_name=company,
                            page_url=page.url,
                            page_snippet=snippet,
                            interactive_elements=dom_elements
                        )

                        if decision:
                            print(f"🧠 [Вердикт нейросети]: {decision}")
                            if decision.get("is_already_applied"):
                                applied_successfully = True
                                apply_details = decision.get("exact_failure_reason") or "Отклик уже отправлен кандидатом ранее"
                            elif decision.get("can_apply") and decision.get("action") == "click" and decision.get("target_selector"):
                                sel = decision.get("target_selector")
                                print(f"👉 [LLM Рекомендация] Кликаем элемент: {sel}...")
                                try:
                                    try:
                                        page.click(sel, timeout=4000)
                                    except Exception:
                                        page.locator(sel).first.evaluate("el => el.click()")
                                    page.wait_for_timeout(3000)

                                    if any(s in page.inner_text("body").lower() for s in ["успешно", "отправлен", "спасибо", "принят"]):
                                        applied_successfully = True
                                        apply_details = "Отклик отправлен по рекомендации LLM"
                                    elif platform == "Hirify.me":
                                        # Если клик раскрыл контакты на Hirify — немедленно извлекаем и отправляем резюме!
                                        d_dialog = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal')
                                        d_body = d_dialog.inner_text() if (d_dialog and d_dialog.is_visible()) else page.inner_text("body")
                                        d_links = d_dialog.query_selector_all('a') if (d_dialog and d_dialog.is_visible()) else page.query_selector_all('a')

                                        # Telegram
                                        found_tg = None
                                        for dl in d_links:
                                            href_l = dl.get_attribute("href") or ""
                                            txt_l = dl.inner_text().strip()
                                            if any(w in href_l.lower() for w in ["support", "bot_father"]):
                                                continue
                                            m_t = re.search(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', txt_l, re.IGNORECASE)
                                            if m_t and "hirify" not in m_t.group(1).lower():
                                                found_tg = f"@{m_t.group(1)}"
                                                break
                                            if any(w in href_l.lower() for w in ["t.me/", "telegram.me/"]):
                                                found_tg = href_l
                                                break
                                        if not found_tg:
                                            m_body_tg = re.search(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]{3,})', d_body, re.IGNORECASE) or re.search(r'@[a-zA-Z0-9_]{4,}', d_body)
                                            if m_body_tg:
                                                cand_t = m_body_tg.group(1) if m_body_tg.lastindex else m_body_tg.group(0)
                                                if "hirify" not in cand_t.lower() and "support" not in cand_t.lower():
                                                    found_tg = cand_t if cand_t.startswith("@") else f"@{cand_t}"

                                        if found_tg:
                                            print(f"🤖 [Telegram] Раскрыт контакт работодателя: {found_tg}. Отправляем резюме...")
                                            ok_t, r_t = send_telegram_message(
                                                contact_str=found_tg,
                                                message_text=chosen_letter,
                                                cv_file=pdf_path,
                                                playwright_instance=p,
                                                vacancy_title=title,
                                                company=company,
                                                llm_client=llm_client,
                                                model_name=model_name
                                            )
                                            if ok_t:
                                                applied_successfully = True
                                                apply_details = f"Telegram ({found_tg}): {r_t}"

                                        # Email
                                        if not applied_successfully:
                                            m_em = re.search(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', d_body)
                                            if m_em and "support" not in m_em.group(0).lower():
                                                em_cand = m_em.group(0).strip()
                                                print(f"📧 [Email] Раскрыт email: {em_cand}. Отправляем...")
                                                ok_e, r_e = send_email_application(
                                                    to_email=em_cand,
                                                    vacancy_title=title,
                                                    company=company,
                                                    cover_letter=chosen_letter,
                                                    cv_pdf_path=pdf_path,
                                                    context=context,
                                                    playwright_instance=p
                                                )
                                                if ok_e:
                                                    applied_successfully = True
                                                    apply_details = f"Email ({em_cand}): {r_e}"

                                        # External ATS
                                        if not applied_successfully:
                                            ext_cands = [a.get_attribute("href") for a in d_links if "/go/" in (a.get_attribute("href") or "") or ((a.get_attribute("href") or "").startswith("http") and "hirify" not in (a.get_attribute("href") or ""))]
                                            if ext_cands:
                                                ext_target = ext_cands[0]
                                                print(f"🌐 [ATS] Раскрыта внешняя ссылка: {ext_target}...")
                                                sub_t = context.new_page()
                                                try:
                                                    sub_t.goto(ext_target, wait_until="domcontentloaded", timeout=25000)
                                                    sub_t.wait_for_timeout(2500)
                                                    dismiss_cookie_banners(sub_t)
                                                    solve_robot_verification_or_captcha(sub_t)
                                                    ext_meta = {}
                                                    ok_a, r_a = apply_to_external_site(
                                                        page=sub_t,
                                                        candidate_cfg=candidate_cfg,
                                                        cover_letter=chosen_letter,
                                                        pdf_path=pdf_path,
                                                        qa_cfg=qa_cfg,
                                                        vacancy_title=title,
                                                        company=company,
                                                        playwright_instance=p,
                                                        outcome_meta=ext_meta,
                                                    )
                                                    if ok_a:
                                                        applied_successfully = True
                                                        apply_details = f"Внешний ATS ({sub_t.url}): {r_a}"
                                                    elif ext_meta.get("status") == "skipped_auth":
                                                        retry_skipped_auth = True
                                                        final_diagnosed_reason = r_a
                                                except Exception as e_sub:
                                                    print(f"⚠️ Ошибка внешнего отклика: {e_sub}")
                                                finally:
                                                    if not sub_t.is_closed():
                                                        sub_t.close()

                                except Exception as e_llm_clk:
                                    print(f"⚠️ Ошибка клика по рекомендации LLM: {e_llm_clk}")
                            
                            if not applied_successfully:
                                final_diagnosed_reason = decision.get("exact_failure_reason", "")

                # Если причина все еще пуста — формируем четкий вердикт
                if not applied_successfully and not final_diagnosed_reason:
                    final_diagnosed_reason = "Форма отклика требует нестандартных полей или ручной авторизации"

                # =========================================================
                # 7. ОБНОВЛЕНИЕ ЛОГА И ИСТОРИИ
                # =========================================================
                if applied_successfully:
                    successful_retries += 1
                    new_status = "УСПЕШНО ОТПРАВЛЕНО" if platform == "HeadHunter" else "Успешно"
                    new_reason = apply_details
                    print(f"✅ [УСПЕХ] Запись обновлена: {new_status} | {new_reason}")
                    notify_user_macos("Повторный отклик успешен! 🎉", f"{title} в {company}")
                elif retry_skipped_auth:
                    diagnosed_count += 1
                    new_status = "ПРОПУЩЕНО (Регистрация)"
                    new_reason = clean_screening_answer(final_diagnosed_reason)
                    print(f"⏭️ [ПРОПУЩЕНО] Требуется авторизация/регистрация: {new_reason}")
                else:
                    diagnosed_count += 1
                    new_status = "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ"
                    new_reason = clean_screening_answer(final_diagnosed_reason)
                    print(f"⚠️ [ДИАГНОСТИРОВАНО] Точная причина отказа: {new_reason}")

                # Обновляем статус и диагностику в SQLite
                item["status"] = new_status
                item["reason"] = new_reason
                item["platform"] = platform
                item["applied_at"] = datetime.now().isoformat()
                item["diagnosed"] = True
                item["diagnosed_at"] = datetime.now().isoformat()

                update_application_log(
                    url=vac_url,
                    status=new_status,
                    reason=new_reason,
                    platform=platform,
                    company=company,
                    title=title,
                    score=score,
                    lang=lang
                )

                # Закрываем отработанную вкладку вакансии только в боевом режиме
                is_dry = cfg.get("dry_run", False)
                if not is_dry:
                    try:
                        for extra_p in context.pages:
                            if extra_p != base_page and not extra_p.is_closed():
                                extra_p.close()
                        if not base_page.is_closed():
                            base_page.bring_to_front()
                    except Exception:
                        pass
                else:
                    print("👁️ [DRY RUN] Вкладки сохранены открытыми для ручной проверки.")

            if cfg.get("dry_run", False) and "--headless" not in sys.argv:
                print("\n" + "🛑 " * 25)
                print("👁️ [DRY RUN] Все вкладки и браузер сохранены открытыми для проверки полей!")
                print("👉 Нажмите [Enter] в этом терминале, когда закончите осмотр, чтобы закрыть браузер...")
                print("🛑 " * 25 + "\n")
                try:
                    input("Нажмите [Enter] для закрытия браузера...")
                except (EOFError, KeyboardInterrupt):
                    pass
            context.close()

    print("\n" + "=" * 70)
    print(f"🏁 ПОВТОРНАЯ ОБРАБОТКА ЗА 24 ЧАСА ЗАВЕРШЕНА!")
    print(f"📊 Успешно отправлено / подтверждено откликов: {successful_retries}")
    print(f"🔍 Диагностировано и уточнено причин сбоя: {diagnosed_count}")
    print("=" * 70 + "\n")
    return successful_retries, diagnosed_count

if __name__ == "__main__":
    from stage_runner import stage_entry
    with stage_entry():
        h_lim = 24
        if "--period" in sys.argv:
            try:
                p_idx = sys.argv.index("--period")
                p_val = sys.argv[p_idx + 1].lower().strip()
                if p_val in ["all", "inf", "infinite", "none"]:
                    h_lim = None
                else:
                    h_lim = int(float(p_val) * 24)
            except Exception:
                pass
        run_retry_failed_vacancies(hours_limit=h_lim)
