

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import re
import sys
import time
import json
import urllib.parse
from typing import Optional, Tuple, Dict, Any, List

from core import db
from core.llm import ensure_vacancy_in_cover_letter
from core.logger import log_application
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

def ensure_active_page(context, page=None):
    """Гарантирует наличие открытой незаблокированной вкладки в браузере."""
    try:
        if page and not page.is_closed():
            return page
    except Exception:
        pass
    try:
        if context:
            for tab in context.pages:
                try:
                    if not tab.is_closed():
                        return tab
                except Exception:
                    pass
            new_p = context.new_page()
            Stealth(iframe_content_window=False).apply_stealth_sync(new_p)
            return new_p
    except Exception:
        pass
    return None
from ats.captcha_solver import (
    check_and_solve_captcha,
    solve_robot_verification_or_captcha,
    is_any_captcha_on_page,
    notify_macos as notify_user_macos
)
from agents.universal_agent import extract_semantic_state
from core.browser_streamer import BrowserStreamer, get_active_streamer, update_stream

CONFIG_PATH = os.path.abspath("./config.json")

def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def dismiss_cookie_banners(target):
    """
    Универсальное закрытие плашек cookies/GDPR через клик по кнопке согласия или закрытия.
    """
    try:
        cookie_selectors = [
            '#onetrust-accept-btn-handler',
            '#accept-recommended-btn-handler',
            '.save-preference-btn-handler',
            '.onetrust-close-btn-handler',
            'button[data-testid="uc-accept-all-button"]',
            '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll',
            '#didomi-notice-agree-button',
            '#st-cookie-accept',
            'button:has-text("Accept all cookies")',
            'button:has-text("Accept all")',
            'button:has-text("Accept All")',
            'button:has-text("Allow all cookies")',
            'button:has-text("Allow all")',
            'button:has-text("Accept")',
            'button:has-text("I agree")',
            'button:has-text("Alle akzeptieren")',
            'button:has-text("Auswahl bestätigen")',
            'button:has-text("Принять все")'
        ]
        for sel in cookie_selectors:
            loc = target.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=1000)
                break
    except Exception:
        pass

def find_visible_dialog(page):
    """Возвращает верхнее видимое модальное окно (игнорируя фоновые/скрытые оверлеи)."""
    try:
        for sel in (
            '.apply-modal:not([data-aria-hidden="true"]):not([aria-hidden="true"])',
            '[role="dialog"]:not([data-aria-hidden="true"]):not([aria-hidden="true"])',
            '[role="alertdialog"]:not([data-aria-hidden="true"]):not([aria-hidden="true"])',
            '.apply-modal',
            '[role="dialog"]',
            '[role="alertdialog"]',
            '.modal:not([aria-hidden="true"])',
        ):
            for el in page.query_selector_all(sel):
                try:
                    if el.is_visible():
                        return el
                except Exception:
                    pass
    except Exception:
        pass
    return None


def safe_click_element(el, timeout_ms: int = 4000) -> bool:
    """Нажимает элемент реальным Playwright-кликом с фолбэком на JS el.click()."""
    if not el:
        return False
    try:
        el.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    try:
        el.click(timeout=timeout_ms)
        return True
    except Exception:
        try:
            el.evaluate("el => el.click()")
            return True
        except Exception:
            return False


def dismiss_hirify_scam_warning(page, log_prefix: str = "") -> bool:
    """
    Находит в активном диалоге кнопку закрытия предупреждения о мошенниках Hirify,
    нажимает её реальным кликом и перепроверяет, снялось ли окно.
    """
    dialog_el = find_visible_dialog(page)
    roots = [dialog_el, page] if dialog_el else [page]
    selectors = (
        '.scam-alert-dismiss-btn',
        'button:has-text("Понятно, показать контакты")',
        'button:has-text("показать контакты")',
        'button:has-text("Я понимаю риски")',
        'button:has-text("Понятно")',
    )

    scam_btn = None
    for root in roots:
        for sel in selectors:
            try:
                for cand in root.query_selector_all(sel):
                    if cand.is_visible():
                        scam_btn = cand
                        break
            except Exception:
                pass
            if scam_btn:
                break
        if scam_btn:
            break

    if not scam_btn:
        return False

    try:
        btn_label = scam_btn.inner_text().strip().replace("\n", " ")
    except Exception:
        btn_label = "Показать контакты"

    print(f"{log_prefix} Обнаружено предупреждение о мошенниках Hirify — нажимаем '{btn_label}'...")
    safe_click_element(scam_btn, timeout_ms=4000)
    page.wait_for_timeout(1500)

    try:
        if scam_btn.is_visible():
            scam_btn.evaluate("el => el.click()")
            page.wait_for_timeout(1500)
            return True
    except Exception:
        pass

    page.wait_for_timeout(1000)
    return True


def extract_interactive_dom_elements(page, dialog_el=None, prioritize_dialog: bool = True) -> List[dict]:
    """
    Семантическое извлечение интерактивных элементов для агентов через Universal Agent.
    Добавляет CSS-селектор по data-agent-id и приоритизирует элементы активного модального окна.
    """
    items, _, _, _ = extract_semantic_state(page)
    for it in items:
        if isinstance(it, dict) and it.get("id") is not None and not it.get("selector"):
            it["selector"] = f"[data-agent-id='{it['id']}']"

    if prioritize_dialog and items:
        active_dlg = dialog_el or find_visible_dialog(page)
        if active_dlg:
            try:
                dlg_ids = set(
                    active_dlg.evaluate(
                        "el => Array.from(el.querySelectorAll('[data-agent-id]'))"
                        ".map(n => Number(n.getAttribute('data-agent-id')))"
                    ) or []
                )
                if dlg_ids:
                    in_dlg = [it for it in items if it.get("id") in dlg_ids]
                    outside = [it for it in items if it.get("id") not in dlg_ids]
                    items = in_dlg + outside
            except Exception:
                pass
    return items

def is_valid_recruiter_telegram(u: str) -> bool:
    if not u or len(u) < 4 or len(u) > 32:
        return False
    u_lower = u.lower().lstrip("@").strip()
    if not re.match(r'^[a-zA-Z0-9_]{4,32}$', u_lower):
        return False
    system_stops = {
        "share", "joinchat", "addstickers", "proxy", "socks", "login",
        "terms", "privacy", "support", "help", "contact", "about",
        "bot", "channel", "news", "group", "career", "careers", "jobs", "job",
        "hirify", "hirifyme", "hirify_support_bot"
    }
    if u_lower in system_stops:
        return False
    if u_lower.endswith("_bot") or u_lower.endswith("bot") or u_lower.startswith("bot_"):
        return False
    if any(stop in u_lower for stop in ["support", "help", "feedback", "admin", "moderator", "service", "notice", "alert", "hirify"]):
        return False
    return True

def extract_contacts_from_page(
    page,
    vacancy_title: str = "",
    company: str = "",
    candidate_cfg: dict = None,
    client = None,
    model_name: str = None
) -> dict:
    """
    Нейросетевой универсальный поиск контактов рекрутера:
    Собирает текст страницы и кликабельные ссылки DOM (с приоритетом модального окна),
    после чего передает их в LLM для классификации контактов.
    """
    cfg = load_config()
    if candidate_cfg is None:
        candidate_cfg = cfg.get("candidate", {})

    if client is None:
        try:
            from core.llm import get_llm_client
            client = get_llm_client(cfg.get("lm_studio_url"))
        except Exception:
            pass

    if model_name is None:
        model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    target_el = page
    content_text = ""
    try:
        content_text = target_el.inner_text("body")
    except Exception:
        pass

    dialog_el = find_visible_dialog(page)

    dialog_text = ""
    dialog_links = []
    if dialog_el:
        try:
            dialog_text = dialog_el.inner_text().strip()
        except Exception:
            pass

        try:
            channel_items = dialog_el.query_selector_all(".application-channel-item, .application-links a, a[href*='/go/']")
            for ci in channel_items:
                try:
                    href = (ci.get_attribute("href") or "").strip()
                    txt = ci.inner_text().strip().replace("\n", " ")
                    if href:
                        from urllib.parse import urljoin
                        full_href = urljoin(page.url, href)
                        dialog_links.append({"text": txt or full_href, "href": full_href})
                    elif txt:
                        dialog_links.append({"text": txt, "href": txt})
                except Exception:
                    pass

            for lk in dialog_el.query_selector_all("a[href]"):
                try:
                    href = (lk.get_attribute("href") or "").strip()
                    if not href or href.startswith("#") or href.startswith("javascript:"):
                        continue
                    h_low = href.lower()
                    if any(bad in h_low for bad in ["hirify_support_bot", "support-link", "t.me/support"]):
                        continue
                    from urllib.parse import urljoin
                    full_href = urljoin(page.url, href)
                    txt = lk.inner_text().strip().replace("\n", " ")
                    if not any(d["href"] == full_href for d in dialog_links):
                        dialog_links.append({"text": txt or full_href, "href": full_href})
                except Exception:
                    pass
        except Exception:
            pass

    if dialog_text:
        content_text = f"=== ДИАЛОГОВОЕ ОКНО КОНТАКТОВ ВАКАНСИИ ===\n{dialog_text}\n\n=== ТЕКСТ СТРАНИЦЫ ===\n{content_text[:4000]}"
    else:
        content_text = content_text[:6000]

    dom_links = list(dialog_links)
    try:
        link_nodes = target_el.query_selector_all("a[href]")
        for lk in link_nodes:
            try:
                href = (lk.get_attribute("href") or "").strip()
                if not href or href.startswith("#") or href.startswith("javascript:"):
                    continue
                h_low = href.lower()
                if any(bad in h_low for bad in ["hirify_support_bot", "support-link", "t.me/support"]):
                    continue
                if any(bad in h_low for bad in ["/jobs/", "/vacancies/", "/terms", "/privacy", "/pricing", "/auth", "/login"]):
                    continue
                from urllib.parse import urljoin
                full_href = urljoin(page.url, href)
                txt = lk.inner_text().strip().replace("\n", " ")
                if not any(d["href"] == full_href for d in dom_links):
                    dom_links.append({"text": txt or full_href, "href": full_href})
            except Exception:
                pass
    except Exception:
        pass

    contacts_list = []
    if client:
        try:
            from core.llm import llm_extract_recruiter_contacts
            contacts_list = llm_extract_recruiter_contacts(
                client=client,
                model_name=model_name,
                page_url=page.url if hasattr(page, "url") else "",
                page_title=page.title() if hasattr(page, "title") else "",
                content_text=content_text,
                links=dom_links,
                candidate_cfg=candidate_cfg,
                vacancy_title=vacancy_title,
                company=company
            )
        except Exception as e_llm:
            print(f"Ошибка LLM при поиске контактов: {e_llm}")

    from core.llm import organize_extracted_contacts
    organized = organize_extracted_contacts(contacts_list, candidate_cfg=candidate_cfg)

    if not organized["telegrams"] and not organized["emails"] and not organized["external_urls"]:
        from core.llm import get_candidate_own_identifiers
        candidate_emails = set(get_candidate_own_identifiers(candidate_cfg).get("emails") or set())

        for lk in dom_links:
            href = lk["href"]
            if href.lower().startswith("mailto:"):
                clean_em = href.split(":", 1)[1].split("?")[0].strip().lower()
                if clean_em and "@" in clean_em and clean_em not in candidate_emails:
                    if clean_em not in organized["emails"]:
                        organized["emails"].append(clean_em)
            elif any(w in href.lower() for w in ["t.me/", "telegram.me/"]):
                raw_path = href.split("t.me/")[-1].split("telegram.me/")[-1].split("?")[0].strip("/")
                if raw_path and "/" not in raw_path and not raw_path.startswith("+") and not raw_path.lower().startswith("joinchat"):
                    u = raw_path.lstrip("@")
                    if is_valid_recruiter_telegram(u):
                        tg_handle = "@" + u
                        if tg_handle not in organized["telegrams"]:
                            organized["telegrams"].append(tg_handle)

    return {
        "page_status": organized.get("page_status", "ready_to_apply"),
        "paywall_reason": organized.get("paywall_reason", ""),
        "has_internal_form": organized.get("has_internal_form", False),
        "emails": organized.get("emails", []),
        "telegrams": organized.get("telegrams", []),
        "external_urls": organized.get("external_urls", []),
        "raw": organized.get("contacts", [])
    }


def normalize_tg_candidate(raw_val: str) -> str:
    """
    Валидирует и нормализует Telegram-контакт рекрутера.
    Возвращает '@username' или пустую строку (отсекает посты, инвайты, ботов и поддержку).
    """
    if not raw_val:
        return ""
    val = raw_val.strip()
    if "t.me/" in val.lower() or "telegram.me/" in val.lower():
        raw_path = val.split("t.me/")[-1].split("telegram.me/")[-1].split("?")[0].strip("/")
        if not raw_path or "/" in raw_path or raw_path.startswith("+") or raw_path.lower().startswith("joinchat"):
            return ""
        u = raw_path.lstrip("@").strip()
    elif val.lower().startswith("tg://resolve?domain="):
        u = val.split("domain=", 1)[-1].split("&")[0].lstrip("@").strip()
    else:
        u = val.lstrip("@").strip()

    if not re.match(r'^[a-zA-Z0-9_]{4,32}$', u):
        return ""
    if not is_valid_recruiter_telegram(u):
        return ""
    return f"@{u}"


def collect_hirify_dialog_channels(page, tg_list: list, email_list: list, url_list: list) -> None:
    """Дополняет списки контактов структурированными элементами модального окна Hirify."""
    try:
        dialog_el = find_visible_dialog(page)
        if not dialog_el:
            return
        for ci in dialog_el.query_selector_all(".application-channel-item, .application-links a"):
            try:
                c_txt = ci.inner_text().strip().replace("\n", " ")
                c_href = (ci.get_attribute("href") or "").strip()
                c_txt_low = c_txt.lower()
                c_href_low = c_href.lower()

                if "email:" in c_txt_low or c_href_low.startswith("mailto:"):
                    target_em = c_txt.split("email:", 1)[-1].strip() if "email:" in c_txt_low else c_href.replace("mailto:", "").split("?")[0].strip()
                    if "@" in target_em and target_em.lower() not in [e.lower() for e in email_list]:
                        email_list.append(target_em)
                elif "telegram:" in c_txt_low or "t.me/" in c_href_low or "telegram.me/" in c_href_low:
                    raw_tg = c_txt.split("telegram:", 1)[-1].strip() if "telegram:" in c_txt_low else c_href
                    norm_tg = normalize_tg_candidate(raw_tg) or normalize_tg_candidate(c_href)
                    if norm_tg and norm_tg.lower() not in [t.lower() for t in tg_list]:
                        tg_list.append(norm_tg)
                elif "url:" in c_txt_low or "/go/" in c_href_low:
                    target_u = c_txt.split("url:", 1)[-1].strip() if "url:" in c_txt_low else c_href
                    if not target_u.startswith("http") and c_href.startswith("http"):
                        target_u = c_href
                    if target_u.startswith("http") and target_u not in url_list:
                        url_list.append(target_u)
            except Exception:
                pass
    except Exception:
        pass


def resolve_hirify_modal_with_llm(
    page,
    vacancy_title: str,
    llm_client,
    model_name: str,
    contacts_data: dict,
    company: str = "",
    candidate_cfg: dict = None,
) -> Tuple[Optional[dict], Optional[str]]:
    """
    Если контакты не получены (модальное предупреждение, кнопка 'Показать контакты' или
    предполагаемый пейволл при открытом диалоге), анализирует активное модальное окно через
    llm_analyze_modal_action(), кликает кнопку подтверждения и повторно извлекает контакты.
    Возвращает (contacts_data_retry_or_None, paywall_reason_or_None).
    """
    page_status = (contacts_data or {}).get("page_status", "")
    raw_paywall_reason = (contacts_data or {}).get("paywall_reason") or "Для отклика требуется платная подписка (Hirify Plus)"

    dialog_el = find_visible_dialog(page)
    if not dialog_el:
        if page_status == "paywall_required":
            return None, raw_paywall_reason
        return None, None

    if not llm_client:
        if page_status == "paywall_required":
            return None, raw_paywall_reason
        return None, None

    try:
        d_text = dialog_el.inner_text().strip()
        if page_status == "paywall_required":
            print("[Анализ модального окна] Проверяем через LLM, действительно ли открыт пейволл или кнопка показа контактов...")
        else:
            print("[Анализ модального окна] Контакты не найдены в DOM с первого раза. Анализируем диалог через LLM...")

        dom_items = extract_interactive_dom_elements(page, dialog_el=dialog_el)
        from core.llm import llm_analyze_modal_action
        modal_decision = llm_analyze_modal_action(
            client=llm_client,
            model_name=model_name,
            page_title=vacancy_title,
            dialog_text=d_text,
            interactive_elements=dom_items,
        )
        if not modal_decision:
            return None, (raw_paywall_reason if page_status == "paywall_required" else None)

        action = modal_decision.get("action")
        if action == "paywall":
            return None, (modal_decision.get("reason") or raw_paywall_reason)

        if action == "click" and modal_decision.get("click_target_id") is not None:
            tgt_id = modal_decision.get("click_target_id")
            tgt_reason = modal_decision.get("reason", "")
            print(f"[LLM Решение для модального окна] Нажимаем элемент [{tgt_id}]: {tgt_reason}")
            matched = next((di for di in dom_items if di.get("id") == tgt_id), None)
            sel = matched.get("selector") if matched else None
            clicked = False
            if sel:
                target_node = dialog_el.query_selector(sel) or page.query_selector(sel)
                if target_node and target_node.is_visible():
                    clicked = safe_click_element(target_node, timeout_ms=4000)
                else:
                    try:
                        loc = page.locator(sel).first
                        if loc.count() > 0 and loc.is_visible():
                            loc.scroll_into_view_if_needed(timeout=3000)
                            loc.click(timeout=4000)
                            clicked = True
                    except Exception:
                        pass

            if clicked:
                page.wait_for_timeout(2500)
                cur_dlg = find_visible_dialog(page)
                if cur_dlg:
                    for _ in range(8):
                        try:
                            if "загружаем контакт" not in (cur_dlg.inner_text() or "").lower():
                                break
                        except Exception:
                            break
                        page.wait_for_timeout(1000)

                print("Повторно извлекаем контакты после подтверждения модального окна...")
                contacts_retry = extract_contacts_from_page(
                    page=page,
                    vacancy_title=vacancy_title,
                    company=company,
                    candidate_cfg=candidate_cfg,
                    client=llm_client,
                    model_name=model_name,
                )
                has_retry_contacts = bool(
                    contacts_retry.get("telegrams")
                    or contacts_retry.get("emails")
                    or contacts_retry.get("external_urls")
                )
                if contacts_retry.get("page_status") == "paywall_required" and not has_retry_contacts:
                    return contacts_retry, (contacts_retry.get("paywall_reason") or raw_paywall_reason)
                return contacts_retry, None

        if page_status == "paywall_required":
            return None, raw_paywall_reason
    except Exception as e_modal:
        print(f"Ошибка при анализе модального окна: {e_modal}")
        if page_status == "paywall_required":
            return None, raw_paywall_reason
    return None, None

def detect_page_language(page, fallback: str = "en") -> str:
    """
    Определяет язык страницы на основе соотношения кириллицы и латиницы в видимом тексте.
    Возвращает 'ru' для русскоязычных сайтов и 'en' (международный профиль) для всех остальных языков.
    """
    try:
        text = (page.inner_text("body") or "")[:2500]
        cyrillic = len(re.findall(r'[а-яА-ЯёЁ]', text))
        latin = len(re.findall(r'[a-zA-Z]', text))
        if cyrillic + latin < 20:
            return fallback
        if cyrillic / (cyrillic + latin) >= 0.25:
            return "ru"
        return "en"
    except Exception:
        return fallback


def handle_linkedin_page_apply(
    page,
    candidate_cfg: dict,
    cover_letter: str,
    pdf_path: str,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    lang: str = "en",
    playwright_instance=None,
    defer_external_fn=None
) -> Tuple[bool, str, List[str]]:
    """
    Единый AI-First обработчик страницы LinkedIn (используется и в custom_url_agent, и в отложенных ATS):
    1. Определяет кнопку отклика через form_auditor.neural_select_job_apply_button (без хардкодов).
    2. Обрабатывает 'already_applied', 'easy_apply' (через linkedin_agent.handle_linkedin_easy_apply)
       и 'external_apply' (переход во внешнюю вкладку и запуск apply_to_external_site).
    """
    cfg = load_config()
    try:
        from auth.auth_verifier import inject_platform_cookies
        if page.context:
            inject_platform_cookies(page.context, page.url)
    except Exception:
        pass

    if "login" in (page.url or "").lower() or "authwall" in (page.url or "").lower() or page.query_selector('input[id="username"]'):
        update_stream(action="Требуется авторизация в LinkedIn", url=page.url, page=page)
        return False, "Требуется авторизация в аккаунте LinkedIn", []

    from ats.form_auditor import neural_select_job_apply_button
    from core.llm import get_llm_client

    llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    resume_text = cfg.get("resume", "")

    update_stream(action="LinkedIn: поиск кнопки отклика нейросетью...", url=page.url, page=page)
    apply_btn, apply_type, sel_reason = neural_select_job_apply_button(
        page=page,
        llm_client=llm_client,
        model_name=model_name
    )

    if apply_type == "already_applied":
        return True, f"Отклик уже был отправлен ранее ({sel_reason})", []

    if not apply_btn or not apply_btn.is_visible():
        return False, f"На странице LinkedIn не найдена активная кнопка отклика ({sel_reason})", []

    is_easy_apply = (apply_type == "easy_apply")
    if is_easy_apply:
        update_stream(action="LinkedIn: открытие формы Easy Apply...", url=page.url, page=page)
        try:
            apply_btn.click(timeout=3000)
        except Exception:
            apply_btn.evaluate("e => e.click()")
        page.wait_for_timeout(2000)

        modal_opened = page.query_selector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal')
        if modal_opened:
            from agents.linkedin_agent import handle_linkedin_easy_apply
            res = handle_linkedin_easy_apply(
                page=page,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                llm_client=llm_client,
                model_name=model_name,
                resume_text=resume_text,
                vacancy_title=vacancy_title,
                company=company,
                lang=lang
            )
            if isinstance(res, tuple) and len(res) == 3:
                return res[0], res[1], res[2]
            if isinstance(res, tuple) and len(res) == 2:
                return res[0], res[1], []
            return bool(res), str(res), []
        is_easy_apply = False

    if not is_easy_apply:
        update_stream(action="LinkedIn: переход на внешний сайт работодателя (ATS)...", url=page.url, page=page)
        target_page = page
        ctx = page.context
        if ctx:
            try:
                with ctx.expect_page(timeout=10000) as new_page_info:
                    apply_btn.click(timeout=4000)
                new_page = new_page_info.value
                new_page.wait_for_load_state("domcontentloaded", timeout=20000)
                target_page = new_page
            except Exception:
                page.wait_for_timeout(3000)
                if len(ctx.pages) > 1:
                    target_page = ctx.pages[-1]

        if defer_external_fn is not None:
            ext_url = target_page.url
            if target_page != page:
                try:
                    if not target_page.is_closed():
                        target_page.close()
                except Exception:
                    pass
            ok_def, def_reason = defer_external_fn(ext_url)
            return ok_def, def_reason, ["deferred_external"]

        streamer = get_active_streamer()
        if streamer and target_page != page:
            streamer.attach(target_page, ctx)

        dismiss_cookie_banners(target_page)
        check_and_solve_captcha(target_page, "При переходе на внешний сайт из LinkedIn")
        ext_meta: Dict[str, Any] = {}
        ok, reason = apply_to_external_site(
            page=target_page,
            candidate_cfg=candidate_cfg,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            playwright_instance=playwright_instance,
            lang=lang,
            outcome_meta=ext_meta,
        )
        return ok, reason, (["skipped_auth"] if not ok and ext_meta.get("status") == "skipped_auth" else [])

    return False, "Не удалось определить способ отклика на странице LinkedIn", []


def apply_to_external_site(
    page,
    candidate_cfg,
    cover_letter,
    pdf_path,
    qa_cfg=None,
    vacancy_title="",
    company="",
    playwright_instance=None,
    lang: Optional[str] = None,
    outcome_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Универсальный автономный отклик на открытой странице внешнего сайта / карьерного портала (ATS)
    через единый платформенный роутер (`platform_router.dispatch_on_open_page`).
    """
    cfg = load_config()
    streamer = get_active_streamer()
    if streamer and page and page.context:
        try:
            if streamer.active_page != page:
                streamer.attach(page, page.context)
        except Exception:
            pass

    try:
        from ats.platform_router import dispatch_on_open_page
        page.wait_for_timeout(1000)
        outcome = dispatch_on_open_page(
            page=page,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            score=0 if lang is None else 7,
            lang=lang,
            rescore=False,
            enforce_min_score=True,
            playwright_instance=playwright_instance,
            context_manager=None,
            hop_count=0,
        )
        if isinstance(outcome_meta, dict):
            outcome_meta["status"] = outcome.status
            outcome_meta["final_url"] = outcome.final_url
        return outcome.success, outcome.reason
    except Exception as e:
        print(f"[ATS] Критическая ошибка в apply_to_external_site: {e}")
        return False, f"Ошибка отклика на внешнем сайте: {e}"

ATS_USER_DATA_DIR = os.path.abspath("./ats_browser_data")

def _run_ats_queue_internal(
    streamer,
    playwright_instance,
    is_headless: bool,
    candidate_cfg: Optional[dict],
    qa_cfg: Optional[dict],
    source: Optional[str],
    period: Optional[str] = None,
    item_id: Optional[int] = None
) -> int:
    from ats.platform_router import (
        BrowserContextManager,
        detect_platform,
        get_platform_sort_priority,
        route_and_apply,
    )

    cfg = load_config()
    cand = candidate_cfg or cfg.get("candidate", {})
    if not qa_cfg:
        try:
            from core.llm import load_qa_answers
            qa_cfg = load_qa_answers()
        except Exception:
            qa_cfg = {}

    src_filter = None if (not source or source.lower() == "all") else source.lower()
    items = db.get_pending_queue_items(channel_type="ats", source=src_filter, period=period, item_id=item_id)
    if not items:
        label = f" (источник: {src_filter})" if src_filter else ""
        print(f"[Пакетный ATS] В очереди сторонних сайтов{label} нет ожидающих вакансий.")
        return 0

    items = sorted(
        items,
        key=lambda it: (get_platform_sort_priority(detect_platform(it.get("target") or "")), it.get("id") or 0)
    )

    label = f"источник: {src_filter}, " if src_filter else ""
    print(f"\n [Пакетный ATS] Подача резюме через платформенный роутер ({label}{len(items)} вакансий из очереди)...")

    active_streamer = streamer or get_active_streamer()
    created_local_streamer = False
    if active_streamer is None:
        active_streamer = BrowserStreamer(stage_name="ATS Portal")
        created_local_streamer = True

    ctx_mgr = BrowserContextManager(
        playwright_instance=playwright_instance,
        is_headless=is_headless,
        streamer=active_streamer
    )
    sent_count = 0

    try:
        for idx, item in enumerate(items, 1):
            v_title = item.get("title", "Software Engineer")
            v_comp = item.get("company", "Company")
            v_url = item.get("vac_url") or ""
            ext_url = item.get("target") or ""
            q_id = item.get("id")
            item_src = item.get("source", "hirify")
            item_lang = item.get("lang", "en" if item_src == "linkedin" else "ru")

            default_pdf = cfg.get("cv_files", {}).get(item_lang, cfg.get("cv_files", {}).get("ru", ""))
            p_path = item.get("pdf_path") or default_pdf
            default_letter = cfg.get("cover_letters", {}).get(item_lang, "")
            c_letter = ensure_vacancy_in_cover_letter(item.get("cover_letter") or default_letter, v_title, lang=item_lang)

            source_prefix = {
                "hirify": "Hirify.me",
                "telegram": "Telegram",
                "linkedin": "LinkedIn",
                "hh": "HeadHunter",
                "habr": "Хабр Карьера",
                "getmatch": "GetMatch",
                "custom_url": "Прямой URL",
            }.get(item_src, item_src.capitalize() if item_src else "Отложенные")

            try:
                print(f"\n [Router {idx}/{len(items)}] {v_comp} — {v_title} -> {ext_url}")
                outcome = route_and_apply(
                    url=ext_url,
                    context_manager=ctx_mgr,
                    cfg=cfg,
                    candidate_cfg=cand,
                    qa_cfg=qa_cfg,
                    vacancy_title=v_title,
                    company=v_comp,
                    cover_letter=c_letter,
                    pdf_path=p_path,
                    score=int(item.get("score") or 0),
                    lang=item_lang,
                    rescore=True,
                    enforce_min_score=True,
                    skip_if_settled=(item_id is None),
                    playwright_instance=playwright_instance,
                    defer_nested_external=True,
                    queue_source=item_src or "deferred",
                )

                final_title = outcome.title or v_title
                final_comp = outcome.company or v_comp
                final_score = outcome.score or int(item.get("score") or 7)
                final_lang = outcome.lang or item_lang
                final_letter = outcome.cover_letter or c_letter
                log_url = outcome.final_url or ext_url or v_url

                if outcome.platform_key in ("hh", "habr", "getmatch", "linkedin", "telegram", "email", "hirify"):
                    platform_label = f"{source_prefix} -> {outcome.platform_label}"
                else:
                    platform_label = f"{source_prefix} (ATS)" if item_src else "External ATS"

                if outcome.status == "applied":
                    sent_count += 1
                    db.mark_queue_item_status(q_id, "sent")
                    update_stream(action=f"Отклик отправлен: {final_comp} - {final_title[:35]}", url=log_url, page=ctx_mgr.page)
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="Успешно",
                        reason=f"{outcome.platform_label} ({ext_url}): {outcome.reason}",
                        verdict=outcome.verdict or None,
                        cover_letter=final_letter,
                        details=f"{outcome.platform_label} ({ext_url}): {outcome.reason}",
                    )
                    notify_user_macos("ATS Отклик отправлен!", f"{final_title} в {final_comp}")

                elif outcome.status == "already_applied":
                    print(f"[Router] Уже откликнулись ранее: {final_comp} — {final_title} ({outcome.reason}). Убрано из очереди и сохранено в истории (УЖЕ_ОТКЛИКНУЛИСЬ).")
                    update_stream(action=f"Уже откликнулись ранее: {final_comp} - {final_title[:35]}", url=log_url, page=ctx_mgr.page)
                    db.mark_queue_item_status(q_id, "sent")
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="УЖЕ_ОТКЛИКНУЛИСЬ",
                        reason=outcome.reason,
                    )

                elif outcome.status == "routed_to_contacts":
                    db.mark_queue_item_status(q_id, "sent")
                    print(f"[Router] {outcome.reason} (исходная ссылка убрана из текущей очереди)")
                    update_stream(action=f"Ссылка перенесена в Отложенные: {final_comp}", url=log_url, page=ctx_mgr.page)

                elif outcome.status == "llm_error":
                    print(f"[Router] Сбой LLM для {ext_url}: {outcome.reason}. Оставляем в очереди pending.")

                elif outcome.status == "skipped_low_score":
                    print(f"[Router] Пропущено по скорингу: {outcome.reason}")
                    db.mark_queue_item_status(q_id, "dismissed", outcome.reason)
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="ПРОПУЩЕНО",
                        reason=outcome.reason,
                        verdict=outcome.verdict or None,
                    )

                elif outcome.status == "skipped_closed":
                    print(f"[Router] Вакансия в архиве / закрыта: {final_comp} — {final_title} ({outcome.reason}). Удаляем из очереди «Отложенные сообщения».")
                    update_stream(action=f"Вакансия в архиве — удалена из очереди: {final_comp}", url=log_url, page=ctx_mgr.page)
                    db.mark_queue_item_status(q_id, "dismissed", outcome.reason)
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="В АРХИВЕ",
                        reason=outcome.reason,
                    )

                elif outcome.status == "skipped_auth":
                    print(f"[Router] Требуется авторизация/регистрация — пропущено для ручного отклика: {final_comp} — {final_title} ({outcome.reason})")
                    update_stream(action=f"Пропущено (нужна регистрация): {final_comp} - {final_title[:35]}", url=log_url, page=ctx_mgr.page)
                    db.mark_queue_item_status(q_id, "skipped_auth", outcome.reason)
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="ПРОПУЩЕНО (Регистрация)",
                        reason=outcome.reason,
                        verdict=outcome.verdict or None,
                        cover_letter=final_letter,
                        details=f"{outcome.platform_label} ({ext_url}): {outcome.reason}",
                    )

                elif outcome.status in ("skipped_telegram", "unsupported_max"):
                    print(f"[Router] Недоступный канал отклика ({outcome.status}): {final_comp} — {final_title} ({outcome.reason}). Убрано из очереди.")
                    update_stream(action=f"Канал недоступен — убрано из очереди: {final_comp}", url=log_url, page=ctx_mgr.page)
                    db.mark_queue_item_status(q_id, "dismissed", outcome.reason)
                    log_application(
                        platform=platform_label,
                        title=final_title,
                        company=final_comp,
                        url=log_url,
                        score=final_score,
                        lang=final_lang,
                        status="ПРОПУЩЕНО",
                        reason=outcome.reason,
                    )

                elif outcome.status == "blocked_antibot":
                    print(f"[Router] Антибот-защита (HTTP 403): {final_comp} — {final_title}. Переносим в «Неуспешные отклики» для ручного отклика.")
                    update_stream(action=f"Антибот (HTTP 403) — в Неуспешные: {final_comp}", url=log_url, page=ctx_mgr.page)
                    db.mark_queue_item_status(q_id, "failed", outcome.reason, report_incident=False)
                    db.enqueue_failed_application(
                        source=item_src or "external",
                        url=log_url,
                        title=final_title,
                        company=final_comp,
                        cover_letter=final_letter,
                        score=final_score,
                        lang=final_lang,
                        reason=outcome.reason,
                    )

                else:
                    fail_count = db.bump_queue_item_fail_count(q_id)
                    if fail_count < 2:
                        print(f"[Router] Отклик не выполнен ({outcome.status}, сбой {fail_count}): {outcome.reason}. Первый сбой — оставляем в очереди pending.")
                        update_stream(action=f"Сбой ({final_comp}): попытка {fail_count} — элемент остаётся в очереди", url=log_url, page=ctx_mgr.page)
                        db.mark_queue_item_status(q_id, "pending", outcome.reason)
                    else:
                        print(f"[Router] Отклик не выполнен повторно ({outcome.status}, сбой {fail_count}): {outcome.reason}. Переносим в «Неуспешные отклики».")
                        update_stream(action=f"Отклик не завершен ({final_comp}) — перенесён в Неуспешные", url=log_url, page=ctx_mgr.page)
                        db.mark_queue_item_status(q_id, "failed", outcome.reason)
                        db.enqueue_failed_application(
                            source=item_src or "external",
                            url=log_url,
                            title=final_title,
                            company=final_comp,
                            cover_letter=final_letter,
                            score=final_score,
                            lang=final_lang,
                            reason=outcome.reason,
                        )

            except Exception as e_ats:
                fail_count = db.bump_queue_item_fail_count(q_id)
                if fail_count < 2:
                    print(f"Ошибка отклика ATS {ext_url} (сбой {fail_count}): {e_ats}. Первый сбой — оставляем в очереди pending.")
                    db.mark_queue_item_status(q_id, "pending", str(e_ats))
                else:
                    print(f"Ошибка отклика ATS {ext_url} (повторно, сбой {fail_count}): {e_ats}. Переносим в «Неуспешные отклики».")
                    db.mark_queue_item_status(q_id, "failed", str(e_ats))
                    db.enqueue_failed_application(
                        source=item_src or "external",
                        url=ext_url or v_url,
                        title=v_title,
                        company=v_comp,
                        cover_letter=c_letter,
                        score=int(item.get("score") or 7),
                        lang=item_lang,
                        reason=str(e_ats),
                    )

            ctx_mgr.close_extra_tabs()
    finally:
        ctx_mgr.close()
        if created_local_streamer and active_streamer:
            try:
                active_streamer.stop()
            except Exception:
                pass
    return sent_count

def process_ats_queue(
    streamer=None,
    playwright_instance=None,
    is_headless=True,
    candidate_cfg=None,
    qa_cfg=None,
    source: Optional[str] = None,
    period: Optional[str] = None,
    item_id: Optional[int] = None
) -> int:
    """Универсальная обработка очереди сторонних сайтов (ATS) для всей очереди (Hirify, Telegram, LinkedIn и др.)."""
    if playwright_instance is None:
        with sync_playwright() as p:
            return _run_ats_queue_internal(streamer, p, is_headless, candidate_cfg, qa_cfg, source, period, item_id=item_id)
    return _run_ats_queue_internal(streamer, playwright_instance, is_headless, candidate_cfg, qa_cfg, source, period, item_id=item_id)

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Универсальный автономный ATS-агент для откликов на сторонних сайтах компаний")
    parser.add_argument("--headless", action="store_true", default=None, help="Запуск в headless режиме")
    parser.add_argument("--headful", action="store_true", help="Запуск в видимом окне")
    parser.add_argument("--source", type=str, default=None, help="Фильтр источника вакансий (hirify, telegram, linkedin, all)")
    parser.add_argument("--period", type=str, default=None, help="Период (для совместимости с оркестратором)")
    parser.add_argument("--item-id", type=int, default=None, help="Запуск отклика только для конкретной записи очереди по ID")
    args, _ = parser.parse_known_args()

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("ATS Engine")

    cfg = load_config()
    is_headless = True
    if args.headful:
        is_headless = False
    elif args.headless:
        is_headless = True
    elif os.environ.get("AGENT_HEADLESS") == "0":
        is_headless = False
    elif cfg.get("headless") is not None:
        is_headless = bool(cfg.get("headless"))

    from core.browser_streamer import BrowserStreamer
    streamer = BrowserStreamer(stage_name="ATS Engine")

    with sync_playwright() as p:
        sent = process_ats_queue(
            streamer=streamer,
            playwright_instance=p,
            is_headless=is_headless,
            candidate_cfg=cfg.get("candidate", {}),
            qa_cfg=cfg.get("qa", {}),
            source=args.source,
            period=args.period,
            item_id=args.item_id
        )
        print(f"\n [ATS Engine] Обработка завершена. Успешно отправлено откликов: {sent}")

if __name__ == "__main__":
    main()
