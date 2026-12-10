import os
import sys
import re
import time
import json
from datetime import datetime
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

from email_sender import (
    _execute_gmail_flow_on_page,
    GMAIL_USER_DATA_DIR,
    send_email_application
)
from auth_verifier import (
    launch_auth_browser,
    inject_platform_cookies,
    cleanup_stale_singleton_lock
)
from hirify_agent import (
    HIRIFY_USER_DATA_DIR,
    log_application,
    load_json,
    save_json,
    QA_PATH,
    HISTORY_PATH,
    send_telegram_message
)
from ats_handler import (
    apply_to_external_site,
    extract_interactive_dom_elements,
    dismiss_cookie_banners
)
from captcha_solver import solve_robot_verification_or_captcha
from llm import get_llm_client, llm_analyze_modal_action
from browser_streamer import BrowserStreamer, get_active_streamer

CONFIG_PATH = os.path.abspath("./config.json")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

TARGET_EMAILS = [
    {
        "to_email": "info@top-selection.ru",
        "company": "Top Selection",
        "vacancy_title": "Android Developer (Kotlin)",
        "lang": "ru"
    },
    {
        "to_email": "aszamiatkina@spasibosb.ru",
        "company": "СберСпасибо",
        "vacancy_title": "Java Developer (AI / GenAI)",
        "lang": "ru"
    },
    {
        "to_email": "hr_bss@bssys.com",
        "company": "BSS",
        "vacancy_title": "Android-разработчик",
        "lang": "ru"
    }
]

def reapply_emails(cfg):
    print("\n" + "=" * 70)
    print("🚀 ТОЧЕЧНАЯ ОТПРАВКА ОТКЛИКОВ НА EMAIL ЧЕРЕЗ GMAIL WEB")
    print("=" * 70)

    cv_files = cfg.get("cv_files", {})
    default_pdf_ru = cv_files.get("ru", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf")
    default_pdf_en = cv_files.get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")

    cleanup_stale_singleton_lock(GMAIL_USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    if "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False
    elif "--headless" in sys.argv:
        is_headless = True

    with sync_playwright() as p:
        ctx = launch_auth_browser(
            p,
            user_data_dir=GMAIL_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920}
        )
        inject_platform_cookies(ctx, "https://mail.google.com")
        streamer = get_active_streamer() or BrowserStreamer(stage_name="Email Reapply")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            streamer.attach(page, ctx)
            for item in TARGET_EMAILS:
                to_email = item["to_email"]
                comp = item["company"]
                vac = item["vacancy_title"]
                lang = item["lang"]

                print("\n" + "-" * 60)
                print(f"🎯 Отправка: {comp} — {vac} -> {to_email}")
                print("-" * 60)

                letter = cfg.get("cover_letters", {}).get(lang, cfg.get("cover_letters", {}).get("ru", ""))
                pdf_path = default_pdf_en if lang == "en" else default_pdf_ru

                # Открываем вкладку Gmail
                gmail_page = ctx.new_page()
                stealth = Stealth()
                stealth.apply_stealth_sync(gmail_page)

                success, reason = _execute_gmail_flow_on_page(
                    page=gmail_page,
                    to_email=to_email,
                    vacancy_title=vac,
                    company=comp,
                    cover_letter=letter,
                    cv_pdf_path=pdf_path
                )

                try:
                    gmail_page.close()
                except Exception:
                    pass

                status_str = "Успешно" if success else "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ"
                log_application(
                    platform="Email (Gmail Web)",
                    title=vac,
                    company=comp,
                    url=f"mailto:{to_email}",
                    score=8,
                    lang=lang,
                    status=status_str,
                    reason=reason
                )

                history = load_json(HISTORY_PATH, default=[])
                history.append({
                    "platform": "Email (Gmail Web)",
                    "title": vac,
                    "company": comp,
                    "url": f"mailto:{to_email}",
                    "score": 8,
                    "lang": lang,
                    "status": status_str,
                    "reason": reason,
                    "applied_at": datetime.now().isoformat()
                })
                save_json(HISTORY_PATH, history)

                if success:
                    print(f"✅ УСПЕШНО: Письмо для {comp} ({to_email}) доставлено!")
                else:
                    print(f"⚠️ Не отправлено: {reason}")

                time.sleep(4)

        finally:
            if cfg.get("dry_run", False):
                print("\n" + "🛑 " * 25)
                print("👁️ [DRY RUN] Браузер и вкладки сохранены для проверки полей!")
                print("👉 Нажмите [Enter] для закрытия браузера...")
                print("🛑 " * 25 + "\n")
                try:
                    input("Нажмите [Enter] для закрытия браузера...")
                except (EOFError, KeyboardInterrupt):
                    pass
            try:
                ctx.close()
            except Exception:
                pass

def extract_all_contacts_from_page(page, dialog_el=None):
    """Извлекает Telegram, Email и внешние ссылки из модального окна или всей страницы через LLM"""
    from ats_handler import extract_contacts_from_page
    contacts = extract_contacts_from_page(page)
    return {
        "tg": contacts.get("telegrams", []),
        "email": contacts.get("emails", []),
        "links": contacts.get("external_urls", [])
    }

def reapply_andersen_lab(cfg):
    print("\n" + "=" * 70)
    print("🚀 ТОЧЕЧНАЯ ОБРАБОТКА ВАКАНСИИ ANDERSEN LAB НА HIRIFY.ME")
    print("=" * 70)

    vac_url = "https://hirify.me/jobs/1212609-java-developer-fintech"
    cleanup_stale_singleton_lock(HIRIFY_USER_DATA_DIR)

    cv_files = cfg.get("cv_files", {})
    default_pdf_en = cv_files.get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")
    chosen_letter = cfg.get("cover_letters", {}).get("en", cfg.get("cover_letters", {}).get("ru", ""))
    qa_cfg = load_json(QA_PATH, default={})

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    if "--headful" in sys.argv or "--no-headless" in sys.argv:
        is_headless = False
    elif "--headless" in sys.argv:
        is_headless = True

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=HIRIFY_USER_DATA_DIR,
            headless=is_headless,
            chromium_sandbox=True,
            viewport={"width": 1080, "height": 1920},
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            ignore_default_args=["--enable-automation"],
            args=["--test-type", "--disable-blink-features=AutomationControlled", "--start-maximized"]
        )
        streamer = get_active_streamer() or BrowserStreamer(stage_name="Hirify Reapply")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            stealth = Stealth()
            stealth.apply_stealth_sync(page)
            streamer.attach(page, ctx)

            print(f"🌐 Открываем страницу: {vac_url}")
            page.goto(vac_url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(3500)
            dismiss_cookie_banners(page)
            solve_robot_verification_or_captcha(page)

            # Ищем кнопку "Откликнуться" или "Контакты" (включая английскую локализацию и дата-атрибуты)
            contact_btn = (
                page.query_selector('button:has-text("Откликнуться"), a:has-text("Откликнуться"), button:has-text("Контакты"), a:has-text("Контакты")') or
                page.query_selector('button:has-text("Apply"), a:has-text("Apply"), button:has-text("Contacts"), a:has-text("Contacts"), button:has-text("Contact"), a:has-text("Contact")') or
                page.query_selector('[data-qa*="apply" i], [data-qa*="contact" i], [aria-label*="Откликнуться" i], [aria-label*="Apply" i], [aria-label*="Контакты" i]')
            )

            if not contact_btn:
                print("🧠 [LLM] Кнопка не найдена по тексту. Запрашиваем интерактивные элементы...")
                dom_items = extract_interactive_dom_elements(page)
                decision = llm_analyze_modal_action(
                    client=llm_client,
                    model_name=model_name,
                    page_title=page.title(),
                    dialog_text=page.inner_text("body")[:1200],
                    interactive_elements=dom_items
                )
                if decision and decision.get("click_target_id"):
                    tid = decision.get("click_target_id")
                    matched = next((it for it in dom_items if it.get("id") == tid), None)
                    if matched and matched.get("selector"):
                        contact_btn = page.query_selector(matched["selector"])
                        if contact_btn:
                            print(f"🧠 [LLM Навигатор] Найдена кнопка #{tid}: '{matched.get('text')}'")

            if not contact_btn:
                print("⚠️ Кнопка контактов не обнаружена.")
                return

            btn_txt = contact_btn.inner_text().strip()
            print(f"👉 Нажимаем кнопку '{btn_txt}'...")
            try:
                contact_btn.click(timeout=4000)
            except Exception:
                contact_btn.evaluate("el => el.click()")
            page.wait_for_timeout(3000)
            solve_robot_verification_or_captcha(page)

            dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal, div[class*="modal"]')
            contacts = extract_all_contacts_from_page(page, dialog_el)

            if not (contacts["tg"] or contacts["email"] or contacts["links"]):
                print(f"🧠 Контакты сразу не появились в окне. Подключаем {model_name} для анализа следующего действия...")
                dom_items = extract_interactive_dom_elements(page)
                d_snippet = dialog_el.inner_text() if (dialog_el and dialog_el.is_visible()) else page.inner_text("body")[:1200]
                decision = llm_analyze_modal_action(
                    client=llm_client,
                    model_name=model_name,
                    page_title=page.title(),
                    dialog_text=d_snippet,
                    interactive_elements=dom_items
                )
                if decision and decision.get("click_target_id"):
                    tid = decision.get("click_target_id")
                    matched = next((it for it in dom_items if it.get("id") == tid), None)
                    if matched and matched.get("selector"):
                        print(f"👉 [LLM Навигатор] Нажимаем кнопку #{tid}: '{matched.get('text')}' ({decision.get('reason')})...")
                        try:
                            page.evaluate(f"document.querySelector('{matched['selector']}').click()")
                        except Exception:
                            page.click(matched["selector"], timeout=4000)
                        page.wait_for_timeout(2500)
                        solve_robot_verification_or_captcha(page)

                        dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal, div[class*="modal"]')
                        contacts = extract_all_contacts_from_page(page, dialog_el)

            print(f"🎯 Извлеченные контакты: TG: {contacts['tg']} | Email: {contacts['email']} | Ссылки: {contacts['links']}")

            applied = False
            final_reason = ""

            # 1. Если есть форма внутри Hirify
            motivation_ta = page.query_selector('#vacancy-application-cover-letter, textarea.apply-textarea, [role="dialog"] textarea')
            hirify_submit = page.query_selector('button:has-text("Отправить отклик"), button:has-text("Submit application"), [role="dialog"] button:has-text("Отправить")')
            if motivation_ta and motivation_ta.is_visible() and hirify_submit and hirify_submit.is_visible():
                print("📝 Обнаружена внутренняя форма отклика Hirify. Заполняем сопроводительное...")
                motivation_ta.fill(chosen_letter)
                hirify_submit.click()
                page.wait_for_timeout(3000)
                applied = True
                final_reason = "Отклик отправлен через внутреннюю форму Hirify.me"

            # 2. Если есть внешние ссылки (ATS / сайт компании)
            if not applied and contacts["links"]:
                ext_url = contacts["links"][0]
                print(f"🌐 Открываем сайт компании: {ext_url}")
                ats_tab = ctx.new_page()
                try:
                    ats_tab.goto(ext_url, wait_until="domcontentloaded", timeout=30000)
                    ats_tab.wait_for_timeout(2500)
                    dismiss_cookie_banners(ats_tab)
                    solve_robot_verification_or_captcha(ats_tab)
                    suc, ats_msg = apply_to_external_site(
                        page=ats_tab,
                        candidate_cfg=cfg.get("candidate", {}),
                        cover_letter=chosen_letter,
                        pdf_path=default_pdf_en,
                        qa_cfg=qa_cfg,
                        vacancy_title=page.title(),
                        company="",
                        playwright_instance=p
                    )
                    if suc:
                        applied = True
                        final_reason = f"Отклик отправлен через карьерный сайт компании ({ats_msg})"
                    else:
                        final_reason = f"Сайт компании: {ats_msg}"
                finally:
                    is_dry = cfg.get("dry_run", False)
                    if not is_dry:
                        try:
                            ats_tab.close()
                        except Exception:
                            pass
                    else:
                        print(f"👁️ [DRY RUN] Вкладка {ats_tab.url} оставлена открытой для проверки.")
                        try:
                            ats_tab.bring_to_front()
                        except Exception:
                            pass

            # 3. Если есть Email
            if not applied and contacts["email"]:
                em = contacts["email"][0]
                print(f"📧 Отправляем отклик на почту: {em}")
                gmail_tab = ctx.new_page()
                try:
                    suc, g_msg = _execute_gmail_flow_on_page(
                        page=gmail_tab,
                        to_email=em,
                        vacancy_title="Java Developer",
                        company="Andersen Lab",
                        cover_letter=chosen_letter,
                        cv_pdf_path=default_pdf_en
                    )
                    if suc:
                        applied = True
                        final_reason = f"Email отправлен через Gmail Web ({em})"
                    else:
                        final_reason = f"Gmail: {g_msg}"
                finally:
                    try:
                        gmail_tab.close()
                    except Exception:
                        pass

            # 4. Если есть Telegram
            if not applied and contacts["tg"]:
                tg_u = contacts["tg"][0]
                print(f"💬 Отправляем отклик в Telegram: {tg_u}")
                suc, tg_msg = send_telegram_message(
                    contact_str=tg_u,
                    message_text=chosen_letter,
                    cv_file=default_pdf_en,
                    playwright_instance=p,
                    vacancy_title="Java Developer",
                    company="Andersen Lab",
                    llm_client=llm_client,
                    model_name=model_name
                )
                if suc:
                    applied = True
                    final_reason = f"Сообщение отправлено в Telegram ({tg_u})"
                else:
                    final_reason = f"Telegram: {tg_msg}"

            status_str = "Успешно" if applied else "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ"
            if not final_reason:
                final_reason = "Контакты не найдены или форма не распознана"

            log_application(
                platform="Hirify.me",
                title="Java Developer",
                company="Andersen Lab",
                url=vac_url,
                score=8,
                lang="en",
                status=status_str,
                reason=final_reason
            )

            history = load_json(HISTORY_PATH, default=[])
            history.append({
                "platform": "Hirify.me",
                "title": "Java Developer",
                "company": "Andersen Lab",
                "url": vac_url,
                "score": 8,
                "lang": "en",
                "status": status_str,
                "reason": final_reason,
                "applied_at": datetime.now().isoformat()
            })
            save_json(HISTORY_PATH, history)

            if applied:
                print(f"✅ УСПЕШНО: Отклик для Andersen Lab завершен ({final_reason})!")
            else:
                print(f"⚠️ Andersen Lab: {final_reason}")

        finally:
            if cfg.get("dry_run", False):
                print("\n" + "🛑 " * 25)
                print("👁️ [DRY RUN] Браузер и вкладки сохранены для проверки полей!")
                print("👉 Нажмите [Enter] для закрытия браузера...")
                print("🛑 " * 25 + "\n")
                try:
                    input("Нажмите [Enter] для закрытия браузера...")
                except (EOFError, KeyboardInterrupt):
                    pass
            try:
                ctx.close()
            except Exception:
                pass

if __name__ == "__main__":
    from stage_runner import stage_entry
    with stage_entry():
        cfg = load_config()
        reapply_emails(cfg)
        reapply_andersen_lab(cfg)
