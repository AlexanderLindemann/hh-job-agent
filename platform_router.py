"""
Unified Platform Router & Dispatcher for HH Job Agent.

Единая прослойка маршрутизации для отложенных откликов (multichannel_queue)
и прямых ссылок (custom_url_agent.py).

Принцип работы:
1. Детерминированно определяет платформу по URL (и по финальному URL после редиректов):
   hh, habr, getmatch, linkedin, hirify, telegram, email, max, external.
2. Переключает браузерный контекст на нативный профиль соответствующей платформы
   (Вариант А: browser_data, habr_browser_data, getmatch_browser_data,
   linkedin_browser_data, hirify_browser_data, ats_browser_data).
3. Проверяет дедупликацию по истории вакансий (db.get_settled_and_failed_urls),
   актуальную авторизацию и статус "Уже откликнулись / В архиве".
4. Проводит обязательный перескоринг полной страницы вакансии через LLM
   (даже если у отложенной записи уже был score >= 7), адаптирует язык CV/письма.
5. Вызывает специализированный адаптер площадки без фолбэка в Universal ReAct Agent
   при сбое авторизации на известной платформе, с защитой от редирект-циклов.
"""

from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass
from typing import Optional, Dict, Any, Tuple, Set, List
from urllib.parse import urlparse

import db
import browser_resilience
from playwright_stealth import Stealth
from auth_verifier import (
    AuthState,
    launch_auth_browser,
    inject_platform_cookies,
    cleanup_stale_singleton_lock,
    check_hh_structure,
    check_habr_structure,
    check_getmatch_structure,
    check_linkedin_structure,
    check_hirify_structure,
)
from browser_streamer import BrowserStreamer, get_active_streamer, update_stream
from captcha_solver import check_and_solve_captcha

PROJECT_DIR = os.path.abspath(os.path.dirname(__file__))
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
QA_PATH = os.path.join(PROJECT_DIR, "qa_answers.json")

PLATFORM_PROFILE_DIRS: Dict[str, str] = {
    "hh": os.path.join(PROJECT_DIR, "browser_data"),
    "habr": os.path.join(PROJECT_DIR, "habr_browser_data"),
    "getmatch": os.path.join(PROJECT_DIR, "getmatch_browser_data"),
    "linkedin": os.path.join(PROJECT_DIR, "linkedin_browser_data"),
    "hirify": os.path.join(PROJECT_DIR, "hirify_browser_data"),
    "external": os.path.join(PROJECT_DIR, "ats_browser_data"),
}

PLATFORM_STAGE_NAMES: Dict[str, str] = {
    "hh": "HeadHunter",
    "habr": "Хабр Карьера",
    "getmatch": "GetMatch",
    "linkedin": "LinkedIn",
    "hirify": "Hirify.me",
    "telegram": "Telegram Web",
    "email": "Gmail Web",
    "external": "ATS Portal",
}

PLATFORM_LOGIN_HINTS: Dict[str, str] = {
    "hh": "Выполните вход в аккаунт HeadHunter через hh_login.py",
    "habr": "Выполните вход в аккаунт Хабр Карьеры через habr_login.py",
    "getmatch": "Выполните вход в аккаунт GetMatch через getmatch_login.py",
    "linkedin": "Выполните вход в аккаунт LinkedIn через linkedin_login.py",
    "hirify": "Выполните вход в аккаунт Hirify.me через hirify_login.py",
}

KNOWN_APPLY_PLATFORMS = {"hh", "habr", "getmatch", "linkedin"}
MAX_REDIRECT_HOPS = 2


@dataclass
class RouteOutcome:
    """Единый структурированный результат маршрутизации и отклика."""

    success: bool
    status: str  # applied | already_applied | skipped_low_score | skipped_closed | skipped_auth | skipped_telegram | llm_error | auth_required | unsupported_max | routed_to_contacts | failed
    platform_key: str
    platform_label: str
    reason: str
    title: str = ""
    company: str = ""
    final_url: str = ""
    score: int = 0
    lang: str = "ru"
    cover_letter: str = ""
    verdict: str = ""


def _load_json(path: str, default: Any = None) -> Any:
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def load_config() -> dict:
    return _load_json(CONFIG_PATH, {})


def load_qa() -> dict:
    return _load_json(QA_PATH, {})


def _host_matches(host: str, base_domain: str) -> bool:
    return host == base_domain or host.endswith("." + base_domain)


def detect_platform(url: Optional[str]) -> str:
    """Детерминированно классифицирует URL по известным площадкам."""
    if not url:
        return "external"
    raw = str(url).strip()
    low = raw.lower()

    if low.startswith("mailto:"):
        return "email"
    if low.startswith("tg://"):
        return "telegram"

    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()

    if _host_matches(host, "max.ru"):
        return "max"
    if _host_matches(host, "t.me") or _host_matches(host, "telegram.me") or _host_matches(host, "telegram.dog"):
        return "telegram"
    if _host_matches(host, "hh.ru") or _host_matches(host, "hh.kz") or _host_matches(host, "rabota.by") or "headhunter" in host:
        return "hh"
    if host == "career.habr.com" or (_host_matches(host, "habr.com") and "/vacancies" in path):
        return "habr"
    if _host_matches(host, "getmatch.ru"):
        return "getmatch"
    if _host_matches(host, "linkedin.com"):
        return "linkedin"
    if _host_matches(host, "hirify.me"):
        return "hirify"

    return "external"


def get_profile_dir_for_platform(platform_key: str) -> str:
    return PLATFORM_PROFILE_DIRS.get(platform_key, PLATFORM_PROFILE_DIRS["external"])


def get_platform_sort_priority(platform_key: str) -> int:
    """Группирует очередь по платформам, чтобы минимизировать переключения профилей Chromium."""
    order = {
        "external": 0,
        "hh": 1,
        "habr": 2,
        "getmatch": 3,
        "linkedin": 4,
        "hirify": 5,
        "telegram": 6,
        "email": 7,
        "max": 8,
    }
    return order.get(platform_key, 99)


def detect_page_language(page, fallback: str = "en") -> str:
    """Определяет язык страницы ('ru' или 'en') по доле кириллицы и латиницы."""
    try:
        text = (page.inner_text("body") or "")[:2500]
        cyrillic = len(re.findall(r"[а-яА-ЯёЁ]", text))
        latin = len(re.findall(r"[a-zA-Z]", text))
        if cyrillic + latin < 20:
            return fallback
        if cyrillic / (cyrillic + latin) >= 0.25:
            return "ru"
        return "en"
    except Exception:
        return fallback


def is_context_alive(context) -> bool:
    if not context:
        return False
    try:
        context.cookies()
        return True
    except Exception:
        return False


def ensure_active_page(context, page=None):
    """Гарантирует наличие открытой незаблокированной вкладки в текущем контексте."""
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
            Stealth().apply_stealth_sync(new_p)
            return new_p
    except Exception:
        pass
    return None


class BrowserContextManager:
    """
    Управляет единым активным persistent-контекстом Playwright с переключением
    нативного профиля браузера при смене известной площадки (Вариант А).
    """

    def __init__(self, playwright_instance, is_headless: bool = True, streamer: Optional[BrowserStreamer] = None):
        self.p = playwright_instance
        self.is_headless = is_headless
        self.streamer = streamer or get_active_streamer()
        self.current_platform: Optional[str] = None
        self.current_dir: Optional[str] = None
        self.context = None
        self.page = None

    def get_page_for(self, platform_key: str):
        target_key = platform_key if platform_key in PLATFORM_PROFILE_DIRS else "external"
        target_dir = get_profile_dir_for_platform(target_key)

        if self.context and self.current_dir == target_dir and is_context_alive(self.context):
            self.page = ensure_active_page(self.context, self.page)
            if self.page:
                if self.streamer:
                    self.streamer.stage_name = PLATFORM_STAGE_NAMES.get(target_key, "ATS Portal")
                    if self.streamer.active_page != self.page:
                        self.streamer.attach(self.page, self.context)
                self.current_platform = target_key
                return self.context, self.page

        self.close_current()
        cleanup_stale_singleton_lock(target_dir)

        stage_label = PLATFORM_STAGE_NAMES.get(target_key, "ATS Portal")
        print(f"🌐 [Router] Запуск нативного профиля браузера для {stage_label}: {os.path.basename(target_dir)}")
        ctx = launch_auth_browser(
            self.p,
            user_data_dir=target_dir,
            headless=self.is_headless,
            offscreen_mode=False,
            prefer_system_chrome=False,
        )

        if target_key == "habr":
            try:
                from habr_agent import install_habr_ad_blocker
                install_habr_ad_blocker(ctx)
            except Exception:
                pass

        # Подгружаем сохранённые cookies из *_auth_state.json для известных площадок
        platform_cookie_urls = {
            "hh": "https://hh.ru",
            "habr": "https://career.habr.com",
            "getmatch": "https://getmatch.ru",
            "linkedin": "https://www.linkedin.com",
            "hirify": "https://hirify.me",
        }
        cookie_hint_url = platform_cookie_urls.get(target_key)
        if cookie_hint_url:
            try:
                inject_platform_cookies(ctx, cookie_hint_url)
            except Exception:
                pass

        # Закрываем лишние восстановленные вкладки профиля (например, старые окна Studio)
        try:
            if len(ctx.pages) > 1:
                for extra in list(ctx.pages[1:]):
                    try:
                        extra.close()
                    except Exception:
                        pass
        except Exception:
            pass

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            Stealth().apply_stealth_sync(page)
        except Exception:
            pass

        if self.streamer:
            self.streamer.stage_name = stage_label
            self.streamer.attach(page, ctx)

        self.current_platform = target_key
        self.current_dir = target_dir
        self.context = ctx
        self.page = page
        return self.context, self.page

    def close_extra_tabs(self):
        if not self.context:
            return
        try:
            for extra_p in list(self.context.pages):
                if extra_p != self.page and not extra_p.is_closed():
                    extra_p.close()
        except Exception:
            pass

    def close_current(self):
        if self.context:
            try:
                self.context.close()
            except Exception:
                pass
        self.context = None
        self.page = None
        self.current_platform = None
        self.current_dir = None

    def close(self):
        self.close_current()


def _check_settled_history(url: str) -> Optional[Tuple[str, str]]:
    """
    Проверяет, обработана ли уже вакансия в таблице vacancies или в multichannel_queue.
    Возвращает (outcome_status, detail_reason) или None.
    """
    if not url:
        return None
    try:
        settled, _ = db.get_settled_and_failed_urls()
        canon = db.canonical_url(url)
        if url in settled or canon in settled:
            rec = db.get_vacancy_by_url(url) or (db.get_vacancy_by_url(canon) if canon else None)
            stat = str((rec or {}).get("status") or "").strip()
            stat_up = stat.upper()
            if any(kw in stat_up for kw in ("УСПЕШ", "УЖЕ", "ПРИГЛАШЕНИЕ")) or (not stat and (rec or {}).get("cover_letter")):
                return "already_applied", f"Вакансия уже была успешно откликнута ранее в истории ({stat or 'applied'})"
            return "skipped_closed", f"Вакансия уже закрыта/пропущена ранее в истории ({stat})"
    except Exception:
        pass

    try:
        q_info = db.get_settled_queue_target_info(url)
        if q_info:
            return "already_applied", f"Ссылка уже была обработана ранее в очереди ({q_info.get('status')})"
    except Exception:
        pass
    return None


def _run_auth_check(platform_key: str, page):
    if platform_key == "hh":
        return check_hh_structure(page)
    if platform_key == "habr":
        return check_habr_structure(page)
    if platform_key == "getmatch":
        return check_getmatch_structure(page)
    if platform_key == "linkedin":
        return check_linkedin_structure(page)
    if platform_key == "hirify":
        return check_hirify_structure(page)
    return None


def _ensure_platform_auth(platform_key: str, page, context) -> Tuple[bool, str]:
    """
    Проверяет авторизацию для известной площадки.
    Если сессия не найдена — делает 1 попытку подлить cookies и перезагрузить,
    после чего при LOGIN_REQUIRED жёстко останавливается (без фолбэка в ReAct).
    """
    if platform_key not in KNOWN_APPLY_PLATFORMS and platform_key != "hirify":
        return True, ""

    cur_url = (page.url or "").lower()
    if platform_key == "linkedin" and ("login" in cur_url or "authwall" in cur_url or page.query_selector('input[id="username"]')):
        return False, f"Требуется авторизация в аккаунте LinkedIn. {PLATFORM_LOGIN_HINTS['linkedin']}"

    auth_res = _check_settled_auth_state(platform_key, page, context)
    if auth_res and auth_res.status == AuthState.LOGIN_REQUIRED:
        hint = PLATFORM_LOGIN_HINTS.get(platform_key, "Выполните вход в профиль платформы.")
        return False, f"{auth_res.details} ({hint})"
    if auth_res and auth_res.status == AuthState.CONSENT_REQUIRED:
        return False, f"{auth_res.details} (требуется подтверждение входа в профиле)"
    return True, ""


def _check_settled_auth_state(platform_key: str, page, context):
    auth_res = _run_auth_check(platform_key, page)
    if auth_res and auth_res.status in (AuthState.LOGIN_REQUIRED, AuthState.CONSENT_REQUIRED):
        try:
            inject_platform_cookies(context, page.url)
            page.reload(wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1500)
            auth_res = _run_auth_check(platform_key, page)
        except Exception:
            pass
    return auth_res


def _extract_vacancy_details_from_page(platform_key: str, page, fallback_title: str = "", fallback_company: str = "") -> Tuple[str, str, str]:
    """Извлекает заголовок, компанию и текст описания со страницы известной площадки или внешнего сайта."""
    title = (fallback_title or "").strip()
    company = (fallback_company or "").strip()
    desc_text = ""

    try:
        h1 = page.query_selector("h1")
        if h1:
            h1_txt = (h1.inner_text() or "").strip()
            if h1_txt and len(h1_txt) < 150:
                title = h1_txt
    except Exception:
        pass

    try:
        if platform_key == "hh":
            comp_el = page.query_selector('[data-qa="vacancy-company-name"], .vacancy-company-name')
            if comp_el:
                company = comp_el.inner_text().strip() or company
            desc_el = page.query_selector('[data-qa="vacancy-description"], .g-user-content')
            desc_text = desc_el.inner_text().strip() if desc_el else ""
        elif platform_key == "habr":
            from habr_agent import extract_habr_company
            habr_comp = extract_habr_company(page)
            if habr_comp and habr_comp != "IT-компания":
                company = habr_comp
            desc_el = page.query_selector(".style-ugc, .vacancy-description")
            desc_text = desc_el.inner_text().strip() if desc_el else ""
        elif platform_key == "getmatch":
            from getmatch_agent import extract_getmatch_company
            gm_comp = extract_getmatch_company(page)
            if gm_comp and gm_comp != "IT-компания":
                company = gm_comp
            desc_el = page.query_selector(".b-vacancy-description, .vacancy-description, main")
            desc_text = desc_el.inner_text().strip() if desc_el else ""
        elif platform_key == "linkedin":
            if _is_linkedin_post_page(page, getattr(page, "url", "") or ""):
                desc_text, _ = _extract_linkedin_post_dom(page, scope_mode="post")
            else:
                comp_el = page.query_selector(".job-details-jobs-unified-top-card__company-name, .topcard__org-name-link")
                if comp_el:
                    company = comp_el.inner_text().strip() or company
                desc_el = page.query_selector(".jobs-description__content, .description__text, main")
                desc_text = desc_el.inner_text().strip() if desc_el else ""
    except Exception:
        pass

    if not desc_text:
        try:
            body_el = page.query_selector("body")
            desc_text = body_el.inner_text()[:5000] if body_el else ""
        except Exception:
            desc_text = ""

    if not title:
        try:
            pt = (page.title() or "").strip()
            if pt:
                title = pt.split(" — ")[0].split(" | ")[0][:100]
        except Exception:
            pass

    return title or "Software Engineer", company or "Company", desc_text


def _rescore_vacancy_on_page(
    platform_key: str,
    page,
    cfg: dict,
    candidate_cfg: dict,
    fallback_title: str,
    fallback_company: str,
    fallback_letter: str,
    fallback_pdf: str,
    fallback_lang: str,
    enforce_min_score: bool = True,
) -> Dict[str, Any]:
    """
    Выполняет обязательный семантический скоринг полной страницы вакансии через LLM
    и подбирает корректные язык, резюме и сопроводительное письмо.
    """
    from llm import get_llm_client, analyze_vacancy, analyze_linkedin_vacancy, format_custom_cover_letter

    title, company, desc_text = _extract_vacancy_details_from_page(
        platform_key, page, fallback_title=fallback_title, fallback_company=fallback_company
    )

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    resume_text = cfg.get("resume", "")
    min_score = int(cfg.get("min_fit_score", 7))

    print(f"🧠 [Router Скоринг] Перепроверка '{title}' ({company}) [{platform_key}] через {model_name}...")
    update_stream(action=f"🧠 Перепроверка вакансии: {title[:35]}...", url=page.url, title=f"{title} - {company}", page=page)

    if platform_key == "linkedin":
        eval_res = analyze_linkedin_vacancy(llm_client, model_name, title, company, desc_text, resume_text, candidate_cfg)
    else:
        eval_res = analyze_vacancy(llm_client, model_name, title, company, desc_text, resume_text)

    eval_score = eval_res.get("fit_score")
    eval_verdict = eval_res.get("verdict", "")

    if eval_res.get("is_error") or eval_score is None:
        return {
            "ok": False,
            "is_llm_error": True,
            "title": title,
            "company": company,
            "score": 0,
            "verdict": eval_verdict or "Сбой LLM при анализе вакансии",
            "lang": fallback_lang,
            "pdf_path": fallback_pdf,
            "cover_letter": fallback_letter,
        }

    print(f"⭐ [Router Скоринг] Оценка: {eval_score}/10 | Вердикт: {eval_verdict}")
    update_stream(action=f"⭐ Скор {eval_score}/10: {title[:35]}", url=page.url, title=f"{title} - {company}", score=eval_score, page=page)

    llm_lang = eval_res.get("language")
    effective_lang = llm_lang if llm_lang in ("ru", "en") else detect_page_language(page, fallback=fallback_lang)

    cv_files = cfg.get("cv_files", {})
    pdf_path = cv_files.get(effective_lang) or fallback_pdf or cv_files.get("ru", "")

    cover_letters = cfg.get("cover_letters", {})
    ai_letter = (eval_res.get("cover_letter") or "").strip()
    if ai_letter and len(ai_letter) > 25:
        chosen_letter = ai_letter
    else:
        raw_default = cover_letters.get(effective_lang) or fallback_letter or cover_letters.get("ru", "")
        chosen_letter = format_custom_cover_letter(raw_default, lang=effective_lang)

    if enforce_min_score and int(eval_score) < min_score:
        return {
            "ok": False,
            "is_llm_error": False,
            "low_score": True,
            "title": title,
            "company": company,
            "score": int(eval_score),
            "verdict": eval_verdict,
            "lang": effective_lang,
            "pdf_path": pdf_path,
            "cover_letter": chosen_letter,
        }

    return {
        "ok": True,
        "is_llm_error": False,
        "low_score": False,
        "title": title,
        "company": company,
        "score": int(eval_score),
        "verdict": eval_verdict,
        "lang": effective_lang,
        "pdf_path": pdf_path,
        "cover_letter": chosen_letter,
    }


def _route_telegram_url(
    tg_url: str,
    cover_letter: str,
    pdf_path: str,
    vacancy_title: str,
    company: str,
    score: int,
    lang: str,
    playwright_instance=None,
) -> RouteOutcome:
    from ats_handler import is_valid_recruiter_telegram
    from telegram_sender import extract_tg_username, send_telegram_message, load_telegram_contacts_cache

    tg_user = extract_tg_username(tg_url)
    if not tg_user or not is_valid_recruiter_telegram(tg_user):
        return RouteOutcome(
            success=False,
            status="skipped_telegram",
            platform_key="telegram",
            platform_label="Telegram",
            reason=f"Ссылка ведет на канал/пост или невалидный Telegram ({tg_url})",
            title=vacancy_title,
            company=company,
            final_url=tg_url,
            score=score,
            lang=lang,
            cover_letter=cover_letter,
        )

    cached_tg = load_telegram_contacts_cache().get(tg_user.lower())
    if cached_tg:
        c_status = (cached_tg.get("status") or "").strip().lower()
        c_reason = (cached_tg.get("reason") or "").strip()
        if c_status in ("applied", "dialogue_exists"):
            return RouteOutcome(
                success=True,
                status="already_applied",
                platform_key="telegram",
                platform_label="Telegram",
                reason=f"Контакт @{tg_user} уже обработан ранее в Telegram ({c_status})",
                title=vacancy_title,
                company=company,
                final_url=tg_url,
                score=score,
                lang=lang,
                cover_letter=cover_letter,
            )
        if c_status in ("bot", "channel_or_group", "restricted"):
            return RouteOutcome(
                success=False,
                status="skipped_telegram",
                platform_key="telegram",
                platform_label="Telegram",
                reason=f"Telegram (@{tg_user}): @{tg_user} является {c_status}" + (f" ({c_reason})" if c_reason else ""),
                title=vacancy_title,
                company=company,
                final_url=tg_url,
                score=score,
                lang=lang,
                cover_letter=cover_letter,
            )

    tg_meta: Dict[str, Any] = {}
    ok_tg, tg_reason = send_telegram_message(
        contact_str=tg_url,
        message_text=cover_letter,
        cv_file=pdf_path,
        playwright_instance=playwright_instance,
        vacancy_title=vacancy_title,
        company=company,
        outcome_meta=tg_meta,
    )
    if ok_tg:
        tg_status = "applied"
        tg_success = True
    elif tg_meta.get("skipped"):
        skip_reason = str(tg_meta.get("skip_reason") or "").strip().lower()
        if skip_reason in ("already_applied", "dialogue_exists"):
            tg_status = "already_applied"
            tg_success = True
        else:
            tg_status = "skipped_telegram"
            tg_success = False
    else:
        tg_status = "failed"
        tg_success = False

    return RouteOutcome(
        success=tg_success,
        status=tg_status,
        platform_key="telegram",
        platform_label="Telegram",
        reason=f"Telegram (@{tg_user}): {tg_reason}",
        title=vacancy_title,
        company=company,
        final_url=tg_url,
        score=score,
        lang=lang,
        cover_letter=cover_letter,
    )


def _route_mailto_url(
    mailto_url: str,
    cover_letter: str,
    pdf_path: str,
    vacancy_title: str,
    company: str,
    score: int,
    lang: str,
    playwright_instance=None,
) -> RouteOutcome:
    to_email = mailto_url.split(":", 1)[1].split("?")[0].strip().lower()
    if not to_email or "@" not in to_email:
        return RouteOutcome(
            success=False,
            status="failed",
            platform_key="email",
            platform_label="Email",
            reason=f"Некорректный mailto-адрес: {mailto_url}",
            title=vacancy_title,
            company=company,
            final_url=mailto_url,
            score=score,
            lang=lang,
            cover_letter=cover_letter,
        )

    if db.check_applied_by_email(to_email):
        return RouteOutcome(
            success=True,
            status="already_applied",
            platform_key="email",
            platform_label="Email",
            reason=f"На адрес {to_email} уже отправлялось письмо ранее",
            title=vacancy_title,
            company=company,
            final_url=mailto_url,
            score=score,
            lang=lang,
            cover_letter=cover_letter,
        )

    from email_sender import send_email_application
    ok_em, em_reason = send_email_application(
        to_email=to_email,
        vacancy_title=vacancy_title,
        company=company,
        cover_letter=cover_letter,
        cv_pdf_path=pdf_path,
        playwright_instance=playwright_instance,
    )
    return RouteOutcome(
        success=ok_em,
        status="applied" if ok_em else "failed",
        platform_key="email",
        platform_label="Email",
        reason=f"Email ({to_email}): {em_reason}",
        title=vacancy_title,
        company=company,
        final_url=mailto_url,
        score=score,
        lang=lang,
        cover_letter=cover_letter,
    )


def _click_hirify_contacts_and_handle_modal(page, context, llm_client, model_name: str, vacancy_title: str):
    """
    Открывает контакты/форму отклика на странице hirify.me/jobs/...:
    нажимает кнопку 'Контакты'/'Откликнуться'/'Показать контакты',
    закрывает дисклеймер о мошенниках и дожидается подгрузки диалогового окна.
    Возвращает (external_popup_page_or_None, error_status_or_None, error_reason_or_None).
    """
    # 1. Проверяем, не был ли отклик уже отправлен ранее на Hirify
    already_el = (
        page.query_selector('button:has-text("Отклик отправлен"), button:has-text("Вы откликнулись"), span:has-text("Вы откликнулись")')
        or page.query_selector('*:has-text("Вы уже откликнулись на эту вакансию")')
        or page.query_selector('a[href*="/applications/"]')
    )
    if already_el and already_el.is_visible():
        return None, "already_applied", f"Отклик уже был отправлен ранее на Hirify ({already_el.inner_text().strip()})"

    dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal')
    form_already_open = page.query_selector('.apply-modal, #vacancy-application-cover-letter, textarea.apply-textarea')

    if not (dialog_el and dialog_el.is_visible()) and not form_already_open:
        contact_btn = (
            page.query_selector('button:has-text("Показать контакты"), a:has-text("Показать контакты")')
            or page.query_selector('button:has-text("Контакты"), a:has-text("Контакты")')
            or page.query_selector('button:has-text("Откликнуться"), a:has-text("Откликнуться")')
            or page.query_selector('button:has-text("Apply"), a:has-text("Apply"), button:has-text("Contacts"), a:has-text("Contacts"), button:has-text("Contact"), a:has-text("Contact")')
            or page.query_selector('[data-qa*="contact" i], [data-qa*="apply" i], [aria-label*="Контакты" i], [aria-label*="Откликнуться" i], [aria-label*="Apply" i]')
        )
        if not contact_btn and llm_client:
            try:
                from ats_handler import extract_interactive_dom_elements
                from hirify_agent import llm_analyze_modal_action
                dom_items = extract_interactive_dom_elements(page)
                decision = llm_analyze_modal_action(
                    client=llm_client,
                    model_name=model_name,
                    page_title=page.title(),
                    dialog_text=(page.inner_text("body") or "")[:1200],
                    interactive_elements=dom_items,
                )
                if decision and decision.get("click_target_id"):
                    tid = decision.get("click_target_id")
                    matched = next((it for it in dom_items if it.get("id") == tid), None)
                    if matched and matched.get("selector"):
                        contact_btn = page.query_selector(matched["selector"])
            except Exception as e_btn:
                print(f"ℹ️ [Hirify] Ошибка LLM поиска кнопки контактов: {e_btn}")

        if not contact_btn or not contact_btn.is_visible():
            return None, "failed", "На странице Hirify не найдена кнопка 'Контакты' / 'Откликнуться'"

        btn_label = ""
        try:
            btn_label = contact_btn.inner_text().strip()
        except Exception:
            pass
        print(f"👉 [Hirify] Нажимаем кнопку '{btn_label or 'Контакты'}'...")
        update_stream(action=f"👉 Hirify: нажимаем '{btn_label or 'Контакты'}'...", url=page.url, page=page)

        initial_pages = set(context.pages)
        try:
            with page.expect_popup(timeout=2500) as popup_info:
                contact_btn.click(timeout=4000)
            ext_tab = popup_info.value
            ext_tab.wait_for_load_state("domcontentloaded", timeout=15000)
            return ext_tab, None, None
        except Exception:
            try:
                contact_btn.click(timeout=4000)
            except Exception:
                try:
                    contact_btn.evaluate("el => el.click()")
                except Exception:
                    pass
            page.wait_for_timeout(2000)
            new_pages = [tab for tab in context.pages if tab not in initial_pages and not tab.is_closed()]
            if new_pages:
                ext_tab = new_pages[-1]
                try:
                    ext_tab.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
                return ext_tab, None, None

    # Ожидаем появления модального окна контактов
    from ats_handler import find_visible_dialog, dismiss_hirify_scam_warning
    dialog_el = None
    for _ in range(6):
        dialog_el = find_visible_dialog(page)
        if dialog_el:
            break
        page.wait_for_timeout(500)

    # Закрываем предупреждение о мошенниках, если оно перекрывает контакты
    dismiss_hirify_scam_warning(page, log_prefix="🛡️ [Hirify]")

    # Ждём завершения асинхронной загрузки контактов ("Загружаем контакты...")
    dialog_el = find_visible_dialog(page)
    if dialog_el:
        for _ in range(8):
            try:
                if "загружаем контакт" not in (dialog_el.inner_text() or "").lower():
                    break
            except Exception:
                break
            page.wait_for_timeout(1000)

    # Проверяем, не потребовался ли вход для показа контактов
    d_txt_check = ""
    try:
        if dialog_el:
            d_txt_check = (dialog_el.inner_text() or "").lower()
    except Exception:
        pass
    is_contacts_modal = any(w in d_txt_check for w in ["ссылки для отклика", "скопировать", "загружаем контакт", "email:", "telegram:", "url:"])
    if not is_contacts_modal:
        auth_dialog = page.query_selector('[role="dialog"]:has-text("нужен аккаунт"), [role="dialog"]:has-text("Введите email и пароль"), .modal:has-text("Введите email и пароль")')
        if auth_dialog and auth_dialog.is_visible():
            return None, "auth_required", f"Для просмотра контактов на Hirify.me требуется авторизация. {PLATFORM_LOGIN_HINTS['hirify']}"

    return None, None, None


def _try_submit_hirify_internal_form(page, cover_letter: str, pdf_path: str, cfg: dict, llm_client, model_name: str) -> Optional[Tuple[bool, str]]:
    """Если в модалке Hirify открылась внутренняя форма отклика, заполняет и отправляет её."""
    hirify_modal = page.query_selector('.apply-modal, [role="dialog"]')
    d_txt = ""
    try:
        if hirify_modal and hirify_modal.is_visible():
            d_txt = (hirify_modal.inner_text() or "").lower()
    except Exception:
        pass
    is_contacts_modal = any(w in d_txt for w in ["ссылки для отклика", "скопировать", "email:", "telegram:", "url:"])

    motivation_ta = (
        page.query_selector('#vacancy-application-cover-letter')
        or page.query_selector('textarea.apply-textarea')
        or (hirify_modal and hirify_modal.query_selector('textarea'))
        or page.query_selector('textarea[placeholder*="Почему вы откликаетесь" i]')
        or page.query_selector('textarea[placeholder*="мотивац" i]')
    )
    sub_btn = (
        page.query_selector('button:has-text("Отправить отклик")')
        or page.query_selector('button:has-text("Отправить заявку")')
        or (hirify_modal and hirify_modal.query_selector('button:has-text("Отправить")'))
    )

    has_internal_form = bool(
        (motivation_ta and motivation_ta.is_visible())
        or (sub_btn and sub_btn.is_visible() and not is_contacts_modal)
    )
    if not has_internal_form:
        return None

    print("📋 [Hirify] Обнаружена внутренняя форма отклика Hirify.me!")
    if motivation_ta and motivation_ta.is_visible() and cover_letter:
        try:
            motivation_ta.scroll_into_view_if_needed()
            motivation_ta.click()
            motivation_ta.fill(cover_letter)
            motivation_ta.dispatch_event("input")
            motivation_ta.dispatch_event("change")
            page.wait_for_timeout(600)
        except Exception as e_ta:
            print(f"⚠️ [Hirify] Ошибка заполнения мотивации: {e_ta}")

    file_input = page.query_selector('input[type="file"]')
    if file_input and pdf_path and os.path.exists(pdf_path):
        try:
            file_input.set_input_files(pdf_path)
            page.wait_for_timeout(1000)
        except Exception:
            pass

    if sub_btn and sub_btn.is_visible():
        sub_btn.scroll_into_view_if_needed()
        sub_btn.click()
        page.wait_for_timeout(3000)

        from vision_inspector import audit_submission_visual_proof
        is_sub, proof_quote, audit_reason = audit_submission_visual_proof(
            page=page,
            client=llm_client,
            vision_model=cfg.get("vision_model", "qwen2.5-vl-7b-instruct"),
            text_model=model_name,
        )
        if is_sub:
            return True, f"Подтверждено нейросетью: {proof_quote}"
        return False, f"Внутренняя форма Hirify не подтверждена: {audit_reason}"

    return False, "Не найдена кнопка отправки во внутренней форме Hirify"


def _enqueue_external_target_to_queue(
    target_url: str,
    vac_url: str,
    source: str,
    title: str,
    company: str,
    cover_letter: str,
    pdf_path: str,
    score: int,
    lang: str,
) -> Tuple[bool, str]:
    """
    Сохраняет найденную на известной площадке внешнюю ссылку / контакт обратно
    в очередь отложенных сообщений (multichannel_queue) для отдельного запуска на следующем шаге.
    """
    clean_target = (target_url or "").strip()
    if not clean_target:
        return False, "Пустая внешняя ссылка"

    plat = detect_platform(clean_target)
    if plat == "max":
        return False, f"Мессенджер MAX не поддерживается ({clean_target})"

    src = (source or "deferred").strip().lower()
    if plat == "telegram":
        from ats_handler import is_valid_recruiter_telegram
        from telegram_sender import extract_tg_username, load_telegram_contacts_cache
        tg_user = extract_tg_username(clean_target)
        if not tg_user or not is_valid_recruiter_telegram(tg_user):
            return False, f"Невалидный Telegram-контакт: {clean_target}"
        cached_tg = load_telegram_contacts_cache().get(tg_user.lower())
        if cached_tg and (cached_tg.get("status") or "").strip().lower() in ("bot", "channel_or_group", "restricted"):
            c_st = cached_tg.get("status")
            c_rsn = (cached_tg.get("reason") or "").strip()
            return False, f"Telegram (@{tg_user}): @{tg_user} уже известен как {c_st}" + (f" ({c_rsn})" if c_rsn else "")
        tg_handle = f"@{tg_user}"
        db.add_to_multichannel_queue(
            source=src,
            channel_type="telegram",
            target=tg_handle,
            title=title,
            company=company,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            score=score,
            lang=lang,
            vac_url=vac_url or clean_target,
        )
        print(f"📥 [Router -> Отложенные Telegram] Контакт {tg_handle} сохранён в отложенные сообщения (источник: {src})")
        return True, f"Контакт Telegram сохранён в отложенные сообщения: {tg_handle}"

    if plat == "email":
        em = clean_target.split(":", 1)[1].split("?")[0].strip().lower() if clean_target.lower().startswith("mailto:") else clean_target.lower()
        if "@" not in em:
            return False, f"Некорректный email: {clean_target}"
        db.add_to_multichannel_queue(
            source=src,
            channel_type="email",
            target=em,
            title=title,
            company=company,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            score=score,
            lang=lang,
            vac_url=vac_url or clean_target,
        )
        print(f"📥 [Router -> Отложенные Email] Адрес {em} сохранён в отложенные сообщения (источник: {src})")
        return True, f"Email сохранён в отложенные сообщения: {em}"

    db.add_to_multichannel_queue(
        source=src,
        channel_type="ats",
        target=clean_target,
        title=title,
        company=company,
        cover_letter=cover_letter,
        pdf_path=pdf_path,
        score=score,
        lang=lang,
        vac_url=vac_url or clean_target,
    )
    print(f"📥 [Router -> Отложенные ATS] Сторонняя ссылка сохранена в отложенные сообщения (источник: {src}): {clean_target}")
    return True, f"Внешняя ссылка сохранена в отложенные сообщения: {clean_target}"


def _resolve_hh_external_button_url(page, hh_btn) -> str:
    """Извлекает реальный внешний URL с кнопки 'Откликнуться на сайте работодателя' на HH без запуска ReAct."""
    from urllib.parse import urljoin
    raw_href = ""
    try:
        raw_href = (hh_btn.get_attribute("href") or "").strip()
    except Exception:
        pass
    if raw_href and not raw_href.startswith("#") and not raw_href.lower().startswith("javascript:"):
        full_href = urljoin(page.url, raw_href)
        if detect_platform(full_href) != "hh":
            return full_href

    # Если кнопка ведет через HH-редирект (/employer_vacancy_redirect) — быстро ловим новую вкладку/URL и сразу закрываем
    ctx = page.context
    initial_pages = set(ctx.pages) if ctx else set()
    try:
        if ctx:
            with ctx.expect_page(timeout=6000) as new_p_info:
                hh_btn.click(timeout=4000)
            ext_tab = new_p_info.value
            try:
                ext_tab.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            resolved = (ext_tab.url or "").strip()
            try:
                if not ext_tab.is_closed():
                    ext_tab.close()
            except Exception:
                pass
            if resolved:
                return resolved
    except Exception:
        if ctx:
            new_tabs = [t for t in ctx.pages if t not in initial_pages and not t.is_closed()]
            if new_tabs:
                resolved = (new_tabs[-1].url or "").strip()
                try:
                    new_tabs[-1].close()
                except Exception:
                    pass
                if resolved:
                    return resolved
    return urljoin(page.url, raw_href) if raw_href else ""


def _handle_hirify_page(
    page,
    context,
    vacancy_title: str,
    company: str,
    cover_letter: str,
    pdf_path: str,
    score: int,
    lang: str,
    context_manager: Optional[BrowserContextManager],
    cfg: dict,
    qa_cfg: dict,
    candidate_cfg: dict,
    playwright_instance,
    rescore: bool,
    enforce_min_score: bool,
    hop_count: int,
    visited_platforms: Set[str],
    defer_nested_external: bool = False,
    queue_source: str = "hirify",
) -> RouteOutcome:
    """
    Обрабатывает страницу Hirify.me:
    1. Раскрывает /go/ редиректы;
    2. При необходимости перепроверяет скор вакансии через LLM;
    3. Нажимает 'Контакты'/'Откликнуться', закрывает дисклеймер и ждёт загрузки модалки;
    4. Либо отправляет внутреннюю форму Hirify, либо извлекает контакты/ссылки и доводит до отклика.
    """
    from ats_handler import extract_contacts_from_page
    from hirify_agent import (
        resolve_hirify_redirect_url,
        route_and_dedupe_contacts,
    )
    from llm import get_llm_client

    if "/go/" in (page.url or "").lower() or "api.hirify.me" in (page.url or "").lower():
        resolved = resolve_hirify_redirect_url(context, page.url)
        if resolved and detect_platform(resolved) != "hirify":
            return route_and_apply(
                url=resolved,
                context_manager=context_manager,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=vacancy_title,
                company=company,
                cover_letter=cover_letter,
                pdf_path=pdf_path,
                score=score,
                lang=lang,
                rescore=rescore,
                enforce_min_score=enforce_min_score,
                skip_if_settled=True,
                playwright_instance=playwright_instance,
                hop_count=hop_count + 1,
                visited_platforms=visited_platforms,
            )

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    eff_title = vacancy_title
    eff_company = company
    eff_letter = cover_letter
    eff_pdf = pdf_path
    eff_score = int(score or 0)
    eff_lang = lang
    eff_verdict = ""

    # Обязательный перескоринг страницы Hirify до нажатия кнопки контактов
    if rescore or eff_score <= 0:
        eval_info = _rescore_vacancy_on_page(
            platform_key="hirify",
            page=page,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            fallback_title=eff_title,
            fallback_company=eff_company,
            fallback_letter=eff_letter,
            fallback_pdf=eff_pdf,
            fallback_lang=eff_lang,
            enforce_min_score=enforce_min_score,
        )
        eff_title = eval_info["title"]
        eff_company = eval_info["company"]
        eff_score = eval_info["score"]
        eff_verdict = eval_info["verdict"]
        eff_lang = eval_info["lang"]
        eff_pdf = eval_info["pdf_path"]
        eff_letter = eval_info["cover_letter"]

        if eval_info.get("is_llm_error"):
            return RouteOutcome(
                False, "llm_error", "hirify", "Hirify.me",
                f"Сбой LLM при перепроверке вакансии Hirify: {eff_verdict}",
                title=eff_title, company=eff_company, final_url=page.url,
                score=eff_score, lang=eff_lang, verdict=eff_verdict,
            )
        if eval_info.get("low_score"):
            return RouteOutcome(
                False, "skipped_low_score", "hirify", "Hirify.me",
                f"Низкий скор после перепроверки ({eff_score}/{cfg.get('min_fit_score', 7)}): {eff_verdict}",
                title=eff_title, company=eff_company, final_url=page.url,
                score=eff_score, lang=eff_lang, verdict=eff_verdict,
            )

    # Нажимаем на кнопку "Контакты" / "Откликнуться" и ждём раскрытия модального окна
    ext_tab, err_status, err_reason = _click_hirify_contacts_and_handle_modal(
        page=page,
        context=context,
        llm_client=llm_client,
        model_name=model_name,
        vacancy_title=eff_title,
    )
    if err_status:
        return RouteOutcome(
            success=(err_status == "already_applied"),
            status=err_status,
            platform_key="hirify",
            platform_label="Hirify.me",
            reason=err_reason or "",
            title=eff_title,
            company=eff_company,
            final_url=page.url,
            score=eff_score,
            lang=eff_lang,
            cover_letter=eff_letter,
            verdict=eff_verdict,
        )

    if ext_tab is not None:
        print(f"🌐 [Hirify] Кнопка контактов открыла внешнюю вкладку: {ext_tab.url}")
        ext_url = (ext_tab.url or "").strip()
        if defer_nested_external:
            try:
                if not ext_tab.is_closed():
                    ext_tab.close()
            except Exception:
                pass
            ok_def, def_reason = _enqueue_external_target_to_queue(
                target_url=ext_url,
                vac_url=page.url,
                source=queue_source or "hirify",
                title=eff_title,
                company=eff_company,
                cover_letter=eff_letter,
                pdf_path=eff_pdf,
                score=eff_score,
                lang=eff_lang,
            )
            return RouteOutcome(
                success=ok_def,
                status="routed_to_contacts" if ok_def else "failed",
                platform_key="hirify",
                platform_label="Hirify.me",
                reason=def_reason,
                title=eff_title,
                company=eff_company,
                final_url=page.url,
                score=eff_score,
                lang=eff_lang,
                cover_letter=eff_letter,
                verdict=eff_verdict,
            )

        next_visited = set(visited_platforms)
        next_visited.add("hirify")
        if context_manager is not None or playwright_instance is not None:
            try:
                if not ext_tab.is_closed():
                    ext_tab.close()
            except Exception:
                pass
            return route_and_apply(
                url=ext_url,
                context_manager=context_manager,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=eff_title,
                company=eff_company,
                cover_letter=eff_letter,
                pdf_path=eff_pdf,
                score=eff_score,
                lang=eff_lang,
                rescore=False,
                enforce_min_score=enforce_min_score,
                skip_if_settled=True,
                playwright_instance=playwright_instance,
                hop_count=hop_count + 1,
                visited_platforms=next_visited,
            )
        return dispatch_on_open_page(
            page=ext_tab,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            vacancy_title=eff_title,
            company=eff_company,
            cover_letter=eff_letter,
            pdf_path=eff_pdf,
            score=eff_score,
            lang=eff_lang,
            rescore=False,
            enforce_min_score=enforce_min_score,
            playwright_instance=playwright_instance,
            context_manager=context_manager,
            hop_count=hop_count + 1,
            visited_platforms=next_visited,
        )

    # Проверяем внутреннюю форму отклика Hirify
    internal_res = _try_submit_hirify_internal_form(
        page=page,
        cover_letter=eff_letter,
        pdf_path=eff_pdf,
        cfg=cfg,
        llm_client=llm_client,
        model_name=model_name,
    )
    if internal_res is not None:
        ok_int, reason_int = internal_res
        return RouteOutcome(
            success=ok_int,
            status="applied" if ok_int else "failed",
            platform_key="hirify",
            platform_label="Hirify.me",
            reason=reason_int,
            title=eff_title,
            company=eff_company,
            final_url=page.url,
            score=eff_score,
            lang=eff_lang,
            cover_letter=eff_letter,
            verdict=eff_verdict,
        )

    # Извлекаем контакты из открытого модального окна и страницы
    from ats_handler import collect_hirify_dialog_channels, resolve_hirify_modal_with_llm
    extracted = extract_contacts_from_page(
        page=page,
        vacancy_title=eff_title,
        company=eff_company,
        candidate_cfg=candidate_cfg,
        client=llm_client,
        model_name=model_name,
    )

    all_tg = list(extracted.get("telegrams") or [])
    all_em = list(extracted.get("emails") or [])
    all_ext = list(extracted.get("external_urls") or [])
    collect_hirify_dialog_channels(page, all_tg, all_em, all_ext)

    tgs, emails, resolved_urls = route_and_dedupe_contacts(
        context, all_tg, all_em, all_ext, candidate_cfg=candidate_cfg
    )
    resolved_urls = [u for u in resolved_urls if detect_platform(u) != "hirify"]

    # Если контакты ещё скрыты за модалкой (или LLM ошибочно принял её за пейволл) — проверяем через LLM и кликаем
    if not (tgs or emails or resolved_urls):
        retry_ex, confirmed_paywall = resolve_hirify_modal_with_llm(
            page=page,
            vacancy_title=eff_title,
            llm_client=llm_client,
            model_name=model_name,
            contacts_data=extracted,
            company=eff_company,
            candidate_cfg=candidate_cfg,
        )
        if retry_ex is not None:
            r_tg = list(retry_ex.get("telegrams") or [])
            r_em = list(retry_ex.get("emails") or [])
            r_ext = list(retry_ex.get("external_urls") or [])
            collect_hirify_dialog_channels(page, r_tg, r_em, r_ext)
            tgs, emails, resolved_urls = route_and_dedupe_contacts(
                context, r_tg, r_em, r_ext, candidate_cfg=candidate_cfg
            )
            resolved_urls = [u for u in resolved_urls if detect_platform(u) != "hirify"]
        if not (tgs or emails or resolved_urls) and confirmed_paywall:
            return RouteOutcome(
                False, "skipped_closed", "hirify", "Hirify.me",
                confirmed_paywall,
                title=eff_title, company=eff_company, final_url=page.url,
                score=eff_score, lang=eff_lang, verdict=eff_verdict,
            )

    print(f"📋 [Hirify] Извлечены каналы: Telegram={tgs}, Email={emails}, Ссылки={resolved_urls}")

    # В режиме отложенных сообщений не проваливаемся сразу в извлечённые ссылки/контакты,
    # а сохраняем их в multichannel_queue для выбора и запуска на следующем шаге.
    if defer_nested_external and (tgs or emails or resolved_urls):
        queued_payload = {
            "vac_url": page.url,
            "title": eff_title,
            "company": eff_company,
            "score": eff_score,
            "lang": eff_lang,
            "cover_letter": eff_letter,
            "pdf_path": eff_pdf,
            "telegrams": tgs,
            "emails": emails,
            "external_urls": resolved_urls,
        }
        added = db.enqueue_multichannel_items([queued_payload], source=queue_source or "hirify")
        return RouteOutcome(
            success=True,
            status="routed_to_contacts",
            platform_key="hirify",
            platform_label="Hirify.me",
            reason=f"Контакты/ссылки Hirify сохранены в отложенные сообщения (добавлено: {added}): ATS={len(resolved_urls)}, Email={len(emails)}, TG={len(tgs)}",
            title=eff_title,
            company=eff_company,
            final_url=page.url,
            score=eff_score,
            lang=eff_lang,
            cover_letter=eff_letter,
            verdict=eff_verdict,
        )

    # При наличии внешней ссылки (в прямом режиме) — сразу доводим до отклика, а дополнительные контакты ставим в очередь
    if resolved_urls and hop_count < MAX_REDIRECT_HOPS and (context_manager is not None or playwright_instance is not None):
        if tgs or emails or resolved_urls[1:]:
            db.enqueue_multichannel_items([{
                "vac_url": page.url,
                "title": eff_title,
                "company": eff_company,
                "score": eff_score,
                "lang": eff_lang,
                "cover_letter": eff_letter,
                "pdf_path": eff_pdf,
                "telegrams": tgs,
                "emails": emails,
                "external_urls": resolved_urls[1:],
            }], source=queue_source or "hirify")
        return route_and_apply(
            url=resolved_urls[0],
            context_manager=context_manager,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            vacancy_title=eff_title,
            company=eff_company,
            cover_letter=eff_letter,
            pdf_path=eff_pdf,
            score=eff_score,
            lang=eff_lang,
            rescore=False,
            enforce_min_score=enforce_min_score,
            skip_if_settled=True,
            playwright_instance=playwright_instance,
            hop_count=hop_count + 1,
            visited_platforms=visited_platforms,
        )

    # Если найдены прямые контакты (Telegram или Email) без внешней ATS-ссылки — отправляем первый сразу
    if tgs and not resolved_urls:
        if tgs[1:] or emails:
            db.enqueue_multichannel_items([{
                "vac_url": page.url,
                "title": eff_title,
                "company": eff_company,
                "score": eff_score,
                "lang": eff_lang,
                "cover_letter": eff_letter,
                "pdf_path": eff_pdf,
                "telegrams": tgs[1:],
                "emails": emails,
                "external_urls": [],
            }], source=queue_source or "hirify")
        return _route_telegram_url(
            tg_url=f"https://t.me/{tgs[0].lstrip('@')}",
            cover_letter=eff_letter,
            pdf_path=eff_pdf,
            vacancy_title=eff_title,
            company=eff_company,
            score=eff_score,
            lang=eff_lang,
            playwright_instance=playwright_instance,
        )

    if emails and not resolved_urls:
        if emails[1:]:
            db.enqueue_multichannel_items([{
                "vac_url": page.url,
                "title": eff_title,
                "company": eff_company,
                "score": eff_score,
                "lang": eff_lang,
                "cover_letter": eff_letter,
                "pdf_path": eff_pdf,
                "telegrams": [],
                "emails": emails[1:],
                "external_urls": [],
            }], source=queue_source or "hirify")
        return _route_mailto_url(
            mailto_url=f"mailto:{emails[0]}",
            cover_letter=eff_letter,
            pdf_path=eff_pdf,
            vacancy_title=eff_title,
            company=eff_company,
            score=eff_score,
            lang=eff_lang,
            playwright_instance=playwright_instance,
        )

    return RouteOutcome(
        success=False,
        status="failed",
        platform_key="hirify",
        platform_label="Hirify.me",
        reason="На странице Hirify не найдены доступные контакты или внешние ссылки после раскрытия модалки",
        title=eff_title,
        company=eff_company,
        final_url=page.url,
        score=eff_score,
        lang=eff_lang,
        cover_letter=eff_letter,
        verdict=eff_verdict,
    )


def _report_failed_outcome(
    outcome: Optional[RouteOutcome],
    page=None,
    function_name: str = "dispatch_on_open_page",
) -> Optional[RouteOutcome]:
    """Единая точка фиксации любых сбоев маршрутизатора и адаптеров в error_reporter."""
    if outcome and outcome.status == "failed":
        try:
            import error_reporter
            is_external_dispatch = (
                outcome.platform_key == "external" and function_name == "dispatch_on_open_page"
            )
            src_file = "universal_agent.py" if is_external_dispatch else "platform_router.py"
            fn_name = "run_universal_react_agent" if is_external_dispatch else function_name
            error_reporter.report_failure_incident(
                platform=outcome.platform_key or "external",
                source_file=src_file,
                function_name=fn_name,
                error_message=outcome.reason or "Сбой маршрутизации отклика",
                url=outcome.final_url or "",
                page=page,
                extra={
                    "vacancy_title": outcome.title,
                    "company": outcome.company,
                    "platform_label": outcome.platform_label,
                },
            )
        except Exception:
            pass
    return outcome


def rescue_with_universal_react(
    page,
    platform_key: str,
    target_url: str,
    failure_reason: str,
    cfg: Optional[dict] = None,
    candidate_cfg: Optional[dict] = None,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    cover_letter: str = "",
    pdf_path: str = "",
    lang: str = "ru",
    on_known_platform_redirect=None,
    on_external_site_handoff=None,
    outcome_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Аварийное восстановление через Universal ReAct Agent для любой площадки,
    если специализированный быстрый адаптер не смог завершить отклик из-за изменений вёрстки.
    """
    cfg = cfg or load_config()
    if not cfg.get("use_universal_agent", True):
        return False, failure_reason
    if not page or (hasattr(page, "is_closed") and page.is_closed()):
        return False, failure_reason

    low_r = (failure_reason or "").lower()
    if any(tok in low_r for tok in ("капча", "captcha", "авторизац", "login", "закрыта", "архив")):
        return False, failure_reason

    # Фиксируем поломку быстрого скрипта на площадке (чтобы разработчик/LLM узнали, даже если ReAct спасёт отклик)
    try:
        import error_reporter
        error_reporter.report_failure_incident(
            platform=platform_key or "external",
            source_file="platform_router.py",
            function_name=f"fast_path_{platform_key}",
            error_code="fast_path_failed_react_rescue",
            error_message=f"Быстрый скрипт {platform_key} не справился ({failure_reason}); передано в Universal ReAct",
            url=target_url or getattr(page, "url", "") or "",
            page=page,
            extra={"vacancy_title": vacancy_title, "company": company},
        )
    except Exception:
        pass

    try:
        if target_url and target_url.startswith(("http://", "https://")):
            print(f"🔄 [ReAct Rescue] Перезагружаем чистую страницу {target_url} для универсального агента...")
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                browser_resilience.wait_for_page_stability(page, timeout_ms=4000)
            except Exception:
                pass

        from universal_agent import run_universal_react_agent
        candidate_cfg = candidate_cfg or cfg.get("candidate", {})
        qa_cfg = qa_cfg if qa_cfg is not None else load_qa()
        cv_files = cfg.get("cv_files", {}) if isinstance(cfg, dict) else {}
        eff_pdf = pdf_path or cv_files.get(lang) or cv_files.get("ru", "")
        dry_run = bool(cfg.get("dry_run", False))

        print(f"🤖 [ReAct Rescue] Запуск Universal ReAct Agent для спасения отклика на {platform_key}...")
        react_meta: Dict[str, Any] = outcome_meta if isinstance(outcome_meta, dict) else {}
        ok_r, reason_r = run_universal_react_agent(
            page=page,
            candidate_cfg=candidate_cfg,
            cover_letter=cover_letter,
            pdf_path=eff_pdf,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            max_steps=20,
            dry_run=dry_run,
            lang=lang,
            on_known_platform_redirect=on_known_platform_redirect,
            on_external_site_handoff=on_external_site_handoff,
            outcome_meta=react_meta,
        )
        if ok_r:
            if react_meta.get("status") == "already_applied" and isinstance(outcome_meta, dict):
                outcome_meta["status"] = "already_applied"
                outcome_meta["final_url"] = react_meta.get("final_url") or page.url
            return True, f"[ReAct Rescue] {reason_r}"
        if react_meta.get("status") in ("skipped_auth", "skipped_low_score"):
            return False, reason_r
        return False, f"{failure_reason} | ReAct: {reason_r}"
    except Exception as e_res:
        return False, f"{failure_reason} | ReAct error: {str(e_res)[:80]}"


def _is_linkedin_post_url(url: Optional[str]) -> bool:
    """Проверяет по URL, является ли ссылка постом/публикацией LinkedIn (не страницей вакансии /jobs/)."""
    if detect_platform(url) != "linkedin":
        return False
    raw = str(url or "").strip()
    candidate = raw if "://" in raw else f"https://{raw}"
    path = (urlparse(candidate).path or "").lower()
    return any(seg in path for seg in ("/posts/", "/feed/update/", "/pulse/"))


def _is_linkedin_post_page(page, url: str) -> bool:
    """Определяет, открыт ли в браузере пост LinkedIn (по URL или DOM-структуре страницы)."""
    if _is_linkedin_post_url(url):
        return True
    if detect_platform(url) != "linkedin":
        return False
    candidate = url if "://" in url else f"https://{url}"
    path = (urlparse(candidate).path or "").lower()
    if "/jobs/" in path:
        return False
    try:
        has_job_card = bool(
            page.query_selector(".jobs-unified-top-card, .jobs-apply-button, .job-details-jobs-unified-top-card__container")
        )
        if has_job_card:
            return False
        has_post_dom = bool(
            page.query_selector(
                '.feed-shared-update-v2, .comments-comment-box, [data-urn*="urn:li:activity"], '
                '[data-testid*="commentList"], [componentkey^="commentBox-"], '
                '[data-testid="ui-core-tiptap-text-editor-wrapper"], '
                '[data-testid^="ReactionFacepileCollection-urn:li:activity:"]'
            )
        )
        return has_post_dom
    except Exception:
        return False


def _unwrap_linkedin_redirect_url(raw_url: str) -> str:
    """Раскрывает обёртку linkedin.com/redir/redirect?url=... в чистый целевой URL."""
    u = (raw_url or "").strip()
    if not u:
        return ""
    try:
        from urllib.parse import parse_qs, unquote
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if "linkedin.com" in host and ("/redir/" in path or "/safety/go" in path):
            qs = parse_qs(parsed.query or "")
            for key in ("url", "u", "target"):
                vals = qs.get(key)
                if vals and vals[0]:
                    return unquote(vals[0]).strip()
    except Exception:
        pass
    return u


def _extract_linkedin_post_dom(page, scope_mode: str = "post") -> Tuple[str, List[Dict[str, str]]]:
    """Извлекает текст и ссылки из области поста LinkedIn (поддерживает legacy Ember и новый SDUI DOM)."""
    if scope_mode == "post":
        expanded = False
        for expand_sel in (
            ".feed-shared-inline-show-more-text__see-more-less-toggle",
            '.update-components-text button[aria-expanded="false"]',
            "button.see-more",
        ):
            try:
                btn = page.query_selector(expand_sel)
                if btn and btn.is_visible():
                    btn.click(timeout=1500)
                    page.wait_for_timeout(400)
                    expanded = True
                    break
            except Exception:
                pass
        if not expanded:
            try:
                for btn in page.query_selector_all('button[data-testid="expandable-text-button"]') or []:
                    try:
                        if not btn.is_visible():
                            continue
                        is_in_comment = bool(
                            btn.evaluate("el => Boolean(el.closest('[componentkey^=\"CommentComponentReference_\"]'))")
                        )
                        if not is_in_comment:
                            btn.click(timeout=1500)
                            page.wait_for_timeout(400)
                            break
                    except Exception:
                        pass
            except Exception:
                pass

    extracted_dom = None
    try:
        js_extract = """(mode) => {
            const COMMENT_EXCLUDE_SEL = '.comments-comments-list, .comments-comment-box, nav, aside, [componentkey^="CommentComponentReference_"], [componentkey^="commentBox-"], [data-testid="ui-core-tiptap-text-editor-wrapper"], [data-testid^="ReactionFacepileCollection-"]';
            const isInsideExcluded = (el) => Boolean(
                el.closest('.comments-comments-list')
                || el.closest('.comments-comment-box')
                || el.closest('aside')
                || el.closest('nav')
                || el.closest('[componentkey^="CommentComponentReference_"]')
                || el.closest('[componentkey^="commentBox-"]')
                || el.closest('[data-testid="ui-core-tiptap-text-editor-wrapper"]')
                || el.closest('[data-testid^="ReactionFacepileCollection-"]')
            );
            let root = null;
            if (mode === 'job_desc') {
                root = document.querySelector('.jobs-description__content, .description__text, #job-details, main');
            } else {
                root = document.querySelector('main .feed-shared-update-v2, .scaffold-layout__main .feed-shared-update-v2, [data-urn*="urn:li:activity"], [data-urn*="urn:li:share"], [data-testid*="commentList"], main');
            }
            if (!root) root = document.body;
            if (!root) return { text: '', links: [] };

            let text = '';
            let linkRoots = [];
            if (mode === 'post') {
                const bodyBlocks = root.querySelectorAll(
                    '.update-components-text, .feed-shared-update-v2__description, .feed-shared-text, .update-components-article, .feed-shared-article, .update-components-entity, [data-testid="expandable-text-box"]'
                );
                if (bodyBlocks.length > 0) {
                    const parts = [];
                    bodyBlocks.forEach(el => {
                        if (!isInsideExcluded(el)) {
                            const t = (el.innerText || '').trim();
                            if (t) parts.push(t);
                            linkRoots.push(el);
                        }
                    });
                    text = parts.join('\\n\\n');
                }
                if (linkRoots.length > 0) {
                    linkRoots.push(root);
                }
            }
            if (!text) {
                const clone = root.cloneNode(true);
                clone.querySelectorAll(COMMENT_EXCLUDE_SEL).forEach(n => n.remove());
                text = (clone.innerText || '').trim();
                linkRoots = [root];
            }

            const links = [];
            const seen = new Set();
            for (const lr of linkRoots) {
                lr.querySelectorAll('a[href]').forEach(a => {
                    if (isInsideExcluded(a) || a.closest('.feed-shared-actor')) {
                        return;
                    }
                    const href = (a.getAttribute('href') || '').trim();
                    if (!href || href.startsWith('#') || href.startsWith('javascript:')) return;
                    if (!seen.has(href)) {
                        seen.add(href);
                        links.push({ href, text: (a.innerText || '').trim().replace(/\\s+/g, ' ') });
                    }
                });
            }
            return { text: text.slice(0, 6000), links };
        }"""
        res = page.evaluate(js_extract, scope_mode)
        if isinstance(res, dict):
            extracted_dom = res
    except Exception:
        extracted_dom = None

    post_text = ""
    raw_links: List[Dict[str, str]] = []
    if isinstance(extracted_dom, dict):
        post_text = (extracted_dom.get("text") or "").strip()
        raw_links = extracted_dom.get("links") or []

    if not post_text:
        try:
            body_el = page.query_selector("body")
            post_text = (body_el.inner_text() if body_el else page.inner_text("body") or "")[:6000].strip()
        except Exception:
            post_text = ""

    if not raw_links:
        try:
            for lk in page.query_selector_all("a[href]") or []:
                href = (lk.get_attribute("href") or "").strip()
                if href:
                    raw_links.append({"href": href, "text": (lk.inner_text() or "").strip()})
        except Exception:
            pass

    return post_text, raw_links


def _extract_linkedin_post_content_and_contacts(
    page,
    curr_url: str,
    candidate_cfg: dict,
    cfg: dict,
    vacancy_title: str = "",
    company: str = "",
    scope_mode: str = "post",
) -> Dict[str, Any]:
    """
    Извлекает текст и ссылки строго из области поста LinkedIn (или описания /jobs/view/)
    и классифицирует контакты рекрутера и внешние ссылки через LLM (`llm_extract_recruiter_contacts`).
    """
    from urllib.parse import urljoin
    from ats_handler import is_valid_recruiter_telegram
    from hirify_agent import route_and_dedupe_contacts
    from llm import get_llm_client, llm_extract_recruiter_contacts, organize_extracted_contacts

    post_text, raw_links = _extract_linkedin_post_dom(page, scope_mode=scope_mode)

    curr_canon = db.canonical_url(curr_url)
    dom_links: List[Dict[str, str]] = []
    seen_hrefs: Set[str] = set()
    noise_fragments = ("/feed/hashtag/", "/signup", "/login", "/uas/", "/legal/", "/help/", "/my-items/")
    for item in raw_links:
        if not isinstance(item, dict):
            continue
        href = (item.get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        full_href = urljoin(curr_url, href) if not href.startswith(("http://", "https://", "mailto:", "tg://")) else href
        unwrapped = _unwrap_linkedin_redirect_url(full_href)
        low_u = unwrapped.lower()
        if any(nf in low_u for nf in noise_fragments):
            continue
        if curr_canon and db.canonical_url(unwrapped) == curr_canon:
            continue
        if unwrapped not in seen_hrefs:
            seen_hrefs.add(unwrapped)
            dom_links.append({"href": unwrapped, "text": (item.get("text") or unwrapped).strip()})

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    page_title = ""
    try:
        page_title = page.title() or ""
    except Exception:
        pass

    contacts_raw = []
    if llm_client:
        try:
            contacts_raw = llm_extract_recruiter_contacts(
                client=llm_client,
                model_name=model_name,
                page_url=curr_url,
                page_title=page_title,
                content_text=post_text,
                links=dom_links,
                candidate_cfg=candidate_cfg,
                vacancy_title=vacancy_title,
                company=company,
            )
        except Exception as e_ex:
            print(f"⚠️ [LinkedIn Post] Ошибка LLM при извлечении контактов/ссылок: {e_ex}")

    organized = organize_extracted_contacts(contacts_raw, candidate_cfg=candidate_cfg)
    tgs = list(organized.get("telegrams") or [])
    emails = list(organized.get("emails") or [])
    ext_urls = list(organized.get("external_urls") or [])

    # Если LLM классифицировал ссылку на вакансию/сокращатель LinkedIn (linkedin.com/jobs/ или lnkd.in) как 'linkedin'/'other',
    # сохраняем её как внешнюю цель для очереди ATS (исключая профили /in/ и сам текущий пост).
    for other_item in (organized.get("other") or []):
        if not isinstance(other_item, dict):
            continue
        acc = _unwrap_linkedin_redirect_url((other_item.get("account") or "").strip())
        acc_low = acc.lower()
        if not acc.startswith(("http://", "https://")):
            continue
        if ("linkedin.com/jobs/" in acc_low or "lnkd.in/" in acc_low) and acc not in ext_urls:
            if not curr_canon or db.canonical_url(acc) != curr_canon:
                ext_urls.append(acc)

    # Прямые mailto:/t.me ссылки из DOM поста, если LLM ничего не вернул
    if not tgs and not emails and not ext_urls:
        cand_em = (candidate_cfg.get("email") or "").strip().lower()
        for lk in dom_links:
            u = lk["href"]
            u_low = u.lower()
            if u_low.startswith("mailto:"):
                em = u.split(":", 1)[1].split("?")[0].strip().lower()
                if em and "@" in em and em != cand_em and em not in emails:
                    emails.append(em)
            elif "t.me/" in u_low or "telegram.me/" in u_low:
                raw_path = u.split("t.me/")[-1].split("telegram.me/")[-1].split("?")[0].strip("/")
                if raw_path and "/" not in raw_path and not raw_path.startswith("+") and not raw_path.lower().startswith("joinchat"):
                    uname = raw_path.lstrip("@")
                    if is_valid_recruiter_telegram(uname) and f"@{uname}" not in tgs:
                        tgs.append(f"@{uname}")

    ctx = getattr(page, "context", None)
    clean_tgs, clean_emails, clean_urls = route_and_dedupe_contacts(
        ctx, tgs, emails, ext_urls, candidate_cfg=candidate_cfg
    )
    clean_urls = [u for u in clean_urls if not curr_canon or db.canonical_url(u) != curr_canon]

    return {
        "post_text": post_text,
        "telegrams": clean_tgs,
        "emails": clean_emails,
        "external_urls": clean_urls,
    }


def _enqueue_extracted_contacts_for_post(
    curr_url: str,
    contacts: Dict[str, Any],
    queue_source: str,
    title: str,
    company: str,
    cover_letter: str,
    pdf_path: str,
    score: int,
    lang: str,
) -> Tuple[int, str]:
    """Сохраняет извлечённые из поста/описания LinkedIn ссылки и контакты в multichannel_queue с исходным письмом."""
    tgs = list(contacts.get("telegrams") or [])
    emails = list(contacts.get("emails") or [])
    ext_urls = list(contacts.get("external_urls") or [])
    if not (tgs or emails or ext_urls):
        return 0, ""

    payload = {
        "vac_url": curr_url,
        "title": title,
        "company": company,
        "score": score,
        "lang": lang,
        "cover_letter": cover_letter,
        "pdf_path": pdf_path,
        "telegrams": tgs,
        "emails": emails,
        "external_urls": ext_urls,
    }
    added = db.enqueue_multichannel_items([payload], source=queue_source or "linkedin")
    summary = f"ATS={len(ext_urls)}, Email={len(emails)}, TG={len(tgs)}"
    print(f"📥 [LinkedIn Post -> Отложенные] Сохранено контактов/ссылок ({added}): {summary}")
    return added, summary


def _check_already_commented_on_linkedin_post(
    page,
    cover_letter: str,
    candidate_cfg: dict,
) -> Tuple[bool, str]:
    """Проверяет прямо на странице поста LinkedIn, не оставлял ли наш аккаунт уже комментарий."""
    try:
        js_check = """() => {
            const getSlug = (href) => {
                const m = String(href || '').match(/\\/in\\/([^/?#]+)/i);
                return m ? m[1].toLowerCase() : '';
            };
            let mySlug = '';
            const myLinks = document.querySelectorAll(
                '.feed-identity-module a[href*="/in/"], .global-nav__me a[href*="/in/"], .comments-comment-box a[href*="/in/"]'
            );
            for (const el of myLinks) {
                const s = getSlug(el.getAttribute('href'));
                if (s) { mySlug = s; break; }
            }
            if (!mySlug) {
                const fallbackLinks = document.querySelectorAll(
                    'aside a[href*="/in/"], header a[href*="/in/"], nav a[href*="/in/"]'
                );
                for (const el of fallbackLinks) {
                    const s = getSlug(el.getAttribute('href'));
                    if (s) { mySlug = s; break; }
                }
            }
            let myName = '';
            const meImg = document.querySelector('img.global-nav__me-photo, .comments-comment-box img[alt]');
            if (meImg && meImg.getAttribute('alt')) {
                myName = meImg.getAttribute('alt').trim().toLowerCase();
            }
            if (!myName && mySlug) {
                const myCardLink = document.querySelector(`aside a[href*="/in/${mySlug}"], header a[href*="/in/${mySlug}"]`);
                if (myCardLink) {
                    const firstLine = (myCardLink.innerText || '').split('\\n')[0].trim().toLowerCase();
                    if (firstLine && firstLine.length < 80) myName = firstLine;
                }
            }
            const comments = [];
            document.querySelectorAll(
                '.comments-comment-item, .comments-comment-entity, [componentkey^="CommentComponentReference_"]'
            ).forEach(node => {
                const aEl = node.querySelector('a[href*="/in/"]');
                const slug = aEl ? getSlug(aEl.getAttribute('href')) : '';
                const nameEl = node.querySelector('.comments-post-meta__name-text, .comments-comment-meta__description-title');
                let authorName = nameEl ? (nameEl.innerText || '').trim().toLowerCase() : '';
                if (!authorName && aEl) {
                    authorName = (aEl.innerText || '').split('\\n')[0].trim().toLowerCase();
                }
                const txtEl = node.querySelector(
                    '.comments-comment-item__main-content, .comments-comment-entity__content, .update-components-text, [data-testid="expandable-text-box"]'
                );
                const text = txtEl ? (txtEl.innerText || '').trim() : (node.innerText || '').trim();
                comments.push({ slug, authorName, text: text.slice(0, 500) });
            });
            return { mySlug, myName, comments };
        }"""
        info = page.evaluate(js_check)
    except Exception:
        info = None

    if not isinstance(info, dict):
        return False, ""

    my_slug = (info.get("mySlug") or "").strip().lower()
    my_name = (info.get("myName") or "").strip().lower()
    cand_name = (candidate_cfg.get("name") or "").strip().lower()
    norm_letter = re.sub(r"\s+", " ", (cover_letter or "").strip()).lower()
    letter_prefix = norm_letter[:80] if len(norm_letter) >= 25 else ""

    for c in (info.get("comments") or []):
        if not isinstance(c, dict):
            continue
        c_slug = (c.get("slug") or "").strip().lower()
        c_name = (c.get("authorName") or "").strip().lower()
        c_text = re.sub(r"\s+", " ", (c.get("text") or "").strip()).lower()

        if my_slug and c_slug and c_slug == my_slug:
            return True, f"Комментарий от нашего профиля ({my_slug}) уже присутствует под постом"
        if letter_prefix and letter_prefix in c_text:
            return True, "Текст нашего сопроводительного письма уже найден в комментариях под постом"
        if (my_name and c_name and my_name == c_name) or (cand_name and c_name and cand_name == c_name):
            return True, f"Комментарий от имени {c_name} уже присутствует под постом"

    return False, ""


def _post_comment_on_linkedin_post(
    page,
    comment_text: str,
    dry_run: bool = False,
) -> Tuple[bool, str, bool]:
    """
    Публикует сопроводительное письмо в комментарии к посту LinkedIn.
    Возвращает (success, reason, comments_closed).
    """
    clean_text = (comment_text or "").strip()
    if not clean_text:
        return False, "Пустой текст сопроводительного письма для комментария", False

    try:
        disabled_el = page.query_selector(".comments-disabled-message, .feed-shared-social-action-bar--comments-disabled")
        if disabled_el and disabled_el.is_visible():
            return False, "Комментарии к посту LinkedIn отключены автором", True
    except Exception:
        pass

    editor_selectors = (
        '[componentkey^="commentBox-"][contenteditable="true"]',
        '[data-testid="ui-core-tiptap-text-editor-wrapper"] [contenteditable="true"][role="textbox"]',
        '[data-testid*="commentList"] [role="textbox"][contenteditable="true"]',
        'div.tiptap.ProseMirror[role="textbox"][contenteditable="true"]',
        'div[role="textbox"][contenteditable="true"][aria-label*="comment" i]',
        'div[role="textbox"][contenteditable="true"][aria-placeholder*="comment" i]',
        'div[role="textbox"][contenteditable="true"][aria-label*="комментар" i]',
        'div[role="textbox"][contenteditable="true"][aria-placeholder*="комментар" i]',
        '.comments-comment-box--cr .ql-editor[contenteditable="true"]',
        '.comments-comment-box__form .ql-editor[contenteditable="true"]',
        '.comments-comment-texteditor .ql-editor[contenteditable="true"]',
        '.comments-comment-box [role="textbox"][contenteditable="true"]',
        '.ql-editor[contenteditable="true"]',
        'main [role="textbox"][contenteditable="true"]',
    )

    def _find_visible_editor():
        for sel in editor_selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    return el
            except Exception:
                pass
        return None

    editor = _find_visible_editor()
    if not editor:
        # После загрузки по commit SDUI-редактор TipTap может гидрироваться с задержкой
        for _ in range(4):
            page.wait_for_timeout(600)
            editor = _find_visible_editor()
            if editor:
                break

    if not editor:
        toggle_selectors = (
            'button[aria-label="Comment" i]',
            'button[aria-label="Комментировать" i]',
            'button[aria-label^="Add a comment" i]',
            'button[aria-label^="Оставить комментарий" i]',
            'button.comment-button',
            'button.social-actions-button[data-control-name*="comment"]',
        )
        for sel in toggle_selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=3000)
                    for _ in range(3):
                        page.wait_for_timeout(600)
                        editor = _find_visible_editor()
                        if editor:
                            break
                    if editor:
                        break
            except Exception:
                pass

    if not editor:
        try:
            disabled_el = page.query_selector(".comments-disabled-message")
            if disabled_el and disabled_el.is_visible():
                return False, "Комментарии к посту LinkedIn отключены автором", True
        except Exception:
            pass
        return False, "Не найдено поле ввода комментария на странице поста LinkedIn", False

    try:
        editor.scroll_into_view_if_needed()
    except Exception:
        pass
    try:
        editor.click(timeout=3000)
    except Exception:
        editor.evaluate("e => e.focus()")

    inserted = False
    try:
        if hasattr(page, "keyboard") and page.keyboard is not None:
            page.keyboard.insert_text(clean_text)
            inserted = True
    except Exception:
        inserted = False

    if not inserted:
        try:
            editor.fill(clean_text)
            inserted = True
        except Exception:
            pass

    if not inserted:
        try:
            editor.evaluate(
                """(el, txt) => {
                    el.innerText = txt;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                }""",
                clean_text,
            )
            inserted = True
        except Exception as e_ins:
            return False, f"Не удалось ввести текст комментария: {e_ins}", False

    page.wait_for_timeout(600)

    if dry_run:
        return True, "[DRY RUN] Комментарий с сопроводительным подготовлен к отправке", False

    submit_selectors = (
        "button.comments-comment-box__submit-button--cr",
        "button.comments-comment-box__submit-button",
        'form.comments-comment-box__form button[type="submit"]',
        '.comments-comment-box button[type="submit"]',
        '.comments-comment-box button:has-text("Comment")',
        '.comments-comment-box button:has-text("Post")',
        '.comments-comment-box button:has-text("Комментировать")',
        '.comments-comment-box button:has-text("Отправить")',
        '.comments-comment-box button:has-text("Опубликовать")',
    )

    def _find_sdui_submit_button():
        if not hasattr(editor, "evaluate_handle"):
            return None
        try:
            handle = editor.evaluate_handle(
                """(ed) => {
                    const SUBMIT_RE = /^(comment|post|reply|send|комментировать|отправить|опубликовать|ответить)$/i;
                    const SKIP_RE = /(emoji|gif|photo|image|sticker|эмодзи|фото|картинк|options|параметр)/i;
                    let cur = ed ? ed.parentElement : null;
                    for (let level = 0; level < 8 && cur; level++) {
                        const tag = (cur.tagName || '').toUpperCase();
                        if (tag === 'MAIN' || tag === 'BODY' || tag === 'HTML') break;
                        const btns = cur.querySelectorAll('button');
                        for (const b of btns) {
                            const rect = b.getBoundingClientRect();
                            if (rect.width <= 0 || rect.height <= 0) continue;
                            const st = window.getComputedStyle(b);
                            if (st.display === 'none' || st.visibility === 'hidden') continue;
                            if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
                            const aria = (b.getAttribute('aria-label') || '').trim();
                            if (SKIP_RE.test(aria)) continue;
                            const txt = (b.innerText || '').trim();
                            if (SUBMIT_RE.test(txt) || SUBMIT_RE.test(aria) || (b.type === 'submit' && !txt)) {
                                return b;
                            }
                        }
                        cur = cur.parentElement;
                    }
                    return null;
                }"""
            )
            btn_el = handle.as_element() if hasattr(handle, "as_element") else None
            if btn_el and (btn_el.is_visible() is True) and (btn_el.is_enabled() is True):
                return btn_el
        except Exception:
            pass
        return None

    submit_btn = None
    for attempt_sub in range(6):
        for sel in submit_selectors:
            try:
                cand = page.query_selector(sel)
                if cand and cand.is_visible() and cand.is_enabled():
                    submit_btn = cand
                    break
            except Exception:
                pass
        if not submit_btn:
            submit_btn = _find_sdui_submit_button()
        if submit_btn:
            break
        if attempt_sub == 2:
            try:
                editor.evaluate("el => el.dispatchEvent(new Event('input', { bubbles: true }))")
            except Exception:
                pass
        page.wait_for_timeout(400)

    if not submit_btn:
        return False, "Кнопка отправки комментария на LinkedIn не активна или не найдена", False

    try:
        submit_btn.click(timeout=4000)
    except Exception:
        submit_btn.evaluate("e => e.click()")

    # Верифицируем публикацию по очистке редактора или появлению текста в списке комментариев
    verified = False
    prefix = re.sub(r"\s+", " ", clean_text).lower()[:40]
    for _ in range(8):
        page.wait_for_timeout(500)
        try:
            cur_editor_txt = (editor.inner_text() or "").strip()
            if not cur_editor_txt:
                verified = True
                break
        except Exception:
            verified = True
            break

        try:
            comment_nodes = page.query_selector_all(
                '.comments-comment-item, .comments-comment-entity, [componentkey^="CommentComponentReference_"]'
            ) or []
            for c_el in comment_nodes:
                c_txt = re.sub(r"\s+", " ", (c_el.inner_text() or "")).lower()
                if prefix and prefix in c_txt:
                    verified = True
                    break
        except Exception:
            pass
        if verified:
            break

    if not verified:
        return False, "После нажатия кнопки отправки комментарий не появился и поле ввода не очистилось", False

    return True, "Сопроводительное письмо опубликовано в комментарии под постом LinkedIn", False


def _handle_linkedin_post_page(
    page,
    curr_url: str,
    cfg: dict,
    candidate_cfg: dict,
    vacancy_title: str,
    company: str,
    cover_letter: str,
    pdf_path: str,
    score: int,
    lang: str,
    verdict: str = "",
    queue_source: str = "linkedin",
) -> RouteOutcome:
    """
    Обрабатывает пост LinkedIn:
    1. Извлекает контакты и ссылки из текста поста и сохраняет их в очередь 'Отложенные сообщения'
       с исходным сопроводительным письмом и скором.
    2. Проверяет на странице поста, не оставляли ли мы уже комментарий.
    3. Публикует ранее сгенерированное сопроводительное письмо в комментарии к посту.
    """
    from llm import format_custom_cover_letter

    eff_letter = (cover_letter or "").strip()
    if not eff_letter:
        raw_def = cfg.get("cover_letters", {}).get(lang) or cfg.get("cover_letters", {}).get("ru", "")
        eff_letter = format_custom_cover_letter(raw_def, lang=lang)

    update_stream(action="🔎 LinkedIn Post: извлечение ссылок и контактов...", url=curr_url, page=page)
    contacts = _extract_linkedin_post_content_and_contacts(
        page=page,
        curr_url=curr_url,
        candidate_cfg=candidate_cfg,
        cfg=cfg,
        vacancy_title=vacancy_title,
        company=company,
        scope_mode="post",
    )
    added_cnt, contacts_summary = _enqueue_extracted_contacts_for_post(
        curr_url=curr_url,
        contacts=contacts,
        queue_source=queue_source or "linkedin",
        title=vacancy_title,
        company=company,
        cover_letter=eff_letter,
        pdf_path=pdf_path,
        score=score,
        lang=lang,
    )

    already_commented, already_reason = _check_already_commented_on_linkedin_post(
        page=page,
        cover_letter=eff_letter,
        candidate_cfg=candidate_cfg,
    )
    if already_commented:
        extra = f" | В Отложенные добавлено: {contacts_summary}" if contacts_summary else ""
        return RouteOutcome(
            success=True,
            status="already_applied",
            platform_key="linkedin",
            platform_label="LinkedIn (Post)",
            reason=f"{already_reason}{extra}",
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang,
            cover_letter=eff_letter,
            verdict=verdict,
        )

    update_stream(action="💬 LinkedIn Post: отправка сопроводительного в комментарий...", url=curr_url, page=page)
    ok_cmt, cmt_reason, comments_closed = _post_comment_on_linkedin_post(
        page=page,
        comment_text=eff_letter,
        dry_run=bool(cfg.get("dry_run", False)),
    )

    if ok_cmt:
        extra = f" | В Отложенные сохранено: {contacts_summary} ({added_cnt})" if contacts_summary else ""
        return RouteOutcome(
            success=True,
            status="applied",
            platform_key="linkedin",
            platform_label="LinkedIn (Post)",
            reason=f"{cmt_reason}{extra}",
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang,
            cover_letter=eff_letter,
            verdict=verdict,
        )

    if comments_closed:
        if contacts_summary:
            return RouteOutcome(
                success=True,
                status="routed_to_contacts",
                platform_key="linkedin",
                platform_label="LinkedIn (Post)",
                reason=f"{cmt_reason}; контакты/ссылки сохранены в Отложенные: {contacts_summary}",
                title=vacancy_title,
                company=company,
                final_url=curr_url,
                score=score,
                lang=lang,
                cover_letter=eff_letter,
                verdict=verdict,
            )
        return RouteOutcome(
            success=False,
            status="skipped_closed",
            platform_key="linkedin",
            platform_label="LinkedIn (Post)",
            reason=cmt_reason,
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang,
            cover_letter=eff_letter,
            verdict=verdict,
        )

    extra = f" (найденные контакты сохранены в Отложенные: {contacts_summary})" if contacts_summary else ""
    return RouteOutcome(
        success=False,
        status="failed",
        platform_key="linkedin",
        platform_label="LinkedIn (Post)",
        reason=f"{cmt_reason}{extra}",
        title=vacancy_title,
        company=company,
        final_url=curr_url,
        score=score,
        lang=lang,
        cover_letter=eff_letter,
        verdict=verdict,
    )


def dispatch_on_open_page(
    page,
    cfg: Optional[dict] = None,
    candidate_cfg: Optional[dict] = None,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    cover_letter: str = "",
    pdf_path: str = "",
    score: int = 0,
    lang: Optional[str] = None,
    rescore: bool = False,
    enforce_min_score: bool = True,
    playwright_instance=None,
    context_manager: Optional[BrowserContextManager] = None,
    hop_count: int = 0,
    visited_platforms: Optional[Set[str]] = None,
    allow_react_for_known: bool = False,
    defer_nested_external: bool = False,
    queue_source: str = "deferred",
) -> RouteOutcome:
    """
    Маршрутизирует и выполняет отклик на УЖЕ открытой в браузере странице `page`.
    Фиксирует любые итоговые сбои (status=='failed') в error_reporter.
    """
    outcome = _dispatch_on_open_page_impl(
        page=page,
        cfg=cfg,
        candidate_cfg=candidate_cfg,
        qa_cfg=qa_cfg,
        vacancy_title=vacancy_title,
        company=company,
        cover_letter=cover_letter,
        pdf_path=pdf_path,
        score=score,
        lang=lang,
        rescore=rescore,
        enforce_min_score=enforce_min_score,
        playwright_instance=playwright_instance,
        context_manager=context_manager,
        hop_count=hop_count,
        visited_platforms=visited_platforms,
        allow_react_for_known=allow_react_for_known,
        defer_nested_external=defer_nested_external,
        queue_source=queue_source,
    )
    return _report_failed_outcome(outcome, page=page, function_name="dispatch_on_open_page")


def _dispatch_on_open_page_impl(
    page,
    cfg: Optional[dict] = None,
    candidate_cfg: Optional[dict] = None,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    cover_letter: str = "",
    pdf_path: str = "",
    score: int = 0,
    lang: Optional[str] = None,
    rescore: bool = False,
    enforce_min_score: bool = True,
    playwright_instance=None,
    context_manager: Optional[BrowserContextManager] = None,
    hop_count: int = 0,
    visited_platforms: Optional[Set[str]] = None,
    allow_react_for_known: bool = False,
    defer_nested_external: bool = False,
    queue_source: str = "deferred",
) -> RouteOutcome:
    """
    Маршрутизирует и выполняет отклик на УЖЕ открытой в браузере странице `page`.
    Используется как единый диспетчер и из route_and_apply, и из ats_handler.apply_to_external_site().
    """
    cfg = cfg or load_config()
    candidate_cfg = candidate_cfg or cfg.get("candidate", {})
    if qa_cfg is None:
        qa_cfg = load_qa()
    visited = set(visited_platforms or set())

    from ats_handler import dismiss_cookie_banners, handle_linkedin_page_apply
    from universal_agent import run_universal_react_agent

    curr_url = (page.url or "").strip()
    platform_key = detect_platform(curr_url)

    # Защита от бесконечной рекурсии при переходах между сайтами
    if hop_count > MAX_REDIRECT_HOPS:
        return RouteOutcome(
            success=False,
            status="failed",
            platform_key=platform_key,
            platform_label=PLATFORM_STAGE_NAMES.get(platform_key, "External ATS"),
            reason=f"Превышен лимит переходов между площадками ({MAX_REDIRECT_HOPS}) на {curr_url}",
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang or "ru",
            cover_letter=cover_letter,
        )

    # 1. Быстрая отсечка неподдерживаемых мессенджеров и каналов
    page_title_l = ""
    content_lower = ""
    try:
        page_title_l = (page.title() or "").lower()
        content_lower = (page.content() or "").lower()
    except Exception:
        pass

    if platform_key == "max" or "мессенджер max" in page_title_l or "мессенджер max" in content_lower or "приложение max" in content_lower:
        return RouteOutcome(
            success=False,
            status="unsupported_max",
            platform_key="max",
            platform_label="MAX",
            reason="Сайт требует использования мессенджера MAX, который недоступен у соискателя.",
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang or "ru",
        )

    if platform_key == "telegram":
        return _route_telegram_url(
            tg_url=curr_url,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            vacancy_title=vacancy_title,
            company=company,
            score=score,
            lang=lang or "ru",
            playwright_instance=playwright_instance,
        )

    if platform_key == "email":
        return _route_mailto_url(
            mailto_url=curr_url,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            vacancy_title=vacancy_title,
            company=company,
            score=score,
            lang=lang or "ru",
            playwright_instance=playwright_instance,
        )

    dismiss_cookie_banners(page)
    check_and_solve_captcha(page, f"При проверке страницы ({platform_key})")

    is_ok_loaded, load_err = browser_resilience.is_page_loaded(page, min_text_len=0, check_spinners=False)
    if not is_ok_loaded:
        return RouteOutcome(
            success=False,
            status="failed",
            platform_key=platform_key,
            platform_label=PLATFORM_STAGE_NAMES.get(platform_key, "External ATS"),
            reason=f"Страница недоступна или не загрузилась ({load_err})",
            title=vacancy_title,
            company=company,
            final_url=curr_url,
            score=score,
            lang=lang or "ru",
        )

    effective_lang = lang or detect_page_language(page, fallback="en")
    effective_title = vacancy_title
    effective_company = company
    effective_letter = cover_letter
    effective_pdf = pdf_path
    effective_score = int(score or 0)
    effective_verdict = ""

    # 2. Специальная обработка агрегатора Hirify
    if platform_key == "hirify":
        auth_ok, auth_err = _ensure_platform_auth("hirify", page, page.context)
        if not auth_ok:
            return RouteOutcome(
                success=False,
                status="auth_required",
                platform_key="hirify",
                platform_label="Hirify.me",
                reason=auth_err,
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
            )
        return _handle_hirify_page(
            page=page,
            context=page.context,
            vacancy_title=effective_title,
            company=effective_company,
            cover_letter=effective_letter,
            pdf_path=effective_pdf,
            score=effective_score,
            lang=effective_lang,
            context_manager=context_manager,
            cfg=cfg,
            qa_cfg=qa_cfg,
            candidate_cfg=candidate_cfg,
            playwright_instance=playwright_instance,
            rescore=rescore,
            enforce_min_score=enforce_min_score,
            hop_count=hop_count,
            visited_platforms=visited,
            defer_nested_external=defer_nested_external,
            queue_source=queue_source or "hirify",
        )

    # 3. Для известных платформ — сначала проверяем авторизацию и статус вакансии ДО скоринга
    if platform_key in KNOWN_APPLY_PLATFORMS:
        auth_ok, auth_err = _ensure_platform_auth(platform_key, page, page.context)
        if not auth_ok:
            return RouteOutcome(
                success=False,
                status="auth_required",
                platform_key=platform_key,
                platform_label=PLATFORM_STAGE_NAMES[platform_key],
                reason=auth_err,
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
            )

        # Ранняя проверка "Уже откликнулись / В архиве / Закрыта" на HH, Habr, GetMatch до вызова скоринга LLM
        preselected_btn = None
        if platform_key == "hh":
            from search_and_apply import inspect_hh_vacancy_status
            is_avail, vac_stat, vac_reason, preselected_btn = inspect_hh_vacancy_status(page)
            if not is_avail:
                already = (vac_stat == "Уже откликнулись" or vac_stat == "Приглашение")
                return RouteOutcome(
                    success=already,
                    status="already_applied" if already else "skipped_closed",
                    platform_key="hh",
                    platform_label="HeadHunter",
                    reason=vac_reason,
                    title=effective_title,
                    company=effective_company,
                    final_url=curr_url,
                    score=effective_score,
                    lang=effective_lang,
                )
        elif platform_key in ("habr", "getmatch"):
            # На Хабре и GetMatch сначала проверяем, не в архиве ли вакансия и нет ли уже отклика
            if platform_key == "habr":
                habr_arch = (
                    page.query_selector('.vacancy-archived, [class*="archived" i]')
                    or page.query_selector('text="Вакансия в архиве"')
                    or page.query_selector('text="Вакансия закрыта"')
                )
                if habr_arch and habr_arch.is_visible():
                    return RouteOutcome(
                        success=False,
                        status="skipped_closed",
                        platform_key="habr",
                        platform_label="Хабр Карьера",
                        reason=f"Вакансия в архиве на Хабр Карьере ({habr_arch.inner_text().strip()[:60]})",
                        title=effective_title,
                        company=effective_company,
                        final_url=curr_url,
                        score=effective_score,
                        lang=effective_lang,
                    )

            from form_auditor import neural_select_job_apply_button
            from llm import get_llm_client
            sel_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
            sel_btn, sel_type, sel_reason = neural_select_job_apply_button(
                page=page,
                llm_client=sel_client,
                model_name=cfg.get("model_name", "qwen/qwen3.5-9b"),
            )
            if sel_type == "already_applied":
                return RouteOutcome(
                    success=True,
                    status="already_applied",
                    platform_key=platform_key,
                    platform_label=PLATFORM_STAGE_NAMES[platform_key],
                    reason=f"Вы уже откликались ранее ({sel_reason})",
                    title=effective_title,
                    company=effective_company,
                    final_url=curr_url,
                    score=effective_score,
                    lang=effective_lang,
                )
            if sel_type == "none" or not sel_btn:
                return RouteOutcome(
                    success=False,
                    status="skipped_closed",
                    platform_key=platform_key,
                    platform_label=PLATFORM_STAGE_NAMES[platform_key],
                    reason=f"Вакансия закрыта или в архиве ({sel_reason})",
                    title=effective_title,
                    company=effective_company,
                    final_url=curr_url,
                    score=effective_score,
                    lang=effective_lang,
                )
            preselected_btn = sel_btn

    is_li_post = (platform_key == "linkedin") and _is_linkedin_post_page(page, curr_url)
    prior_score = effective_score
    prior_letter = effective_letter
    min_score = int(cfg.get("min_fit_score", 7))

    # 4. Перескоринг полной страницы вакансии:
    # - Для сторонних сайтов/форм (external) доверяем уже полученной оценке (score > 0), перепроверяем только score <= 0.
    # - Для постов LinkedIn, уже получивших проходной скор (>= min_fit_score) ранее, перескоринг не отбрасывает пост:
    #   сохраняем исходное сопроводительное для комментария и для ссылок/контактов внутри поста.
    # - Для прочих известных площадок (hh, habr, getmatch, linkedin /jobs/) перепроверяем, но если на LinkedIn
    #   при исходном score >= min_fit_score перепроверка не дала совпадения — проверяем ссылки/контакты в тексте.
    if platform_key == "external":
        should_score = (effective_score <= 0)
    elif is_li_post and effective_score >= min_score:
        should_score = False
    else:
        should_score = rescore or (effective_score <= 0)

    if should_score:
        eval_info = _rescore_vacancy_on_page(
            platform_key=platform_key,
            page=page,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            fallback_title=effective_title,
            fallback_company=effective_company,
            fallback_letter=effective_letter,
            fallback_pdf=effective_pdf,
            fallback_lang=effective_lang,
            enforce_min_score=enforce_min_score,
        )
        effective_title = eval_info["title"]
        effective_company = eval_info["company"]
        effective_score = eval_info["score"]
        effective_verdict = eval_info["verdict"]
        effective_lang = eval_info["lang"]
        effective_pdf = eval_info["pdf_path"]
        effective_letter = eval_info["cover_letter"]

        if eval_info.get("is_llm_error"):
            return RouteOutcome(
                success=False,
                status="llm_error",
                platform_key=platform_key,
                platform_label=PLATFORM_STAGE_NAMES.get(platform_key, "External ATS"),
                reason=f"Сбой LLM при перепроверке вакансии: {effective_verdict}",
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
                verdict=effective_verdict,
            )

        if eval_info.get("low_score"):
            if platform_key == "linkedin" and (is_li_post or prior_score >= min_score):
                fallback_contacts = _extract_linkedin_post_content_and_contacts(
                    page=page,
                    curr_url=curr_url,
                    candidate_cfg=candidate_cfg,
                    cfg=cfg,
                    vacancy_title=effective_title,
                    company=effective_company,
                    scope_mode="post" if is_li_post else "job_desc",
                )
                kept_score = prior_score if prior_score >= min_score else 0
                kept_letter = prior_letter or effective_letter
                added_cnt, contacts_summary = _enqueue_extracted_contacts_for_post(
                    curr_url=curr_url,
                    contacts=fallback_contacts,
                    queue_source=queue_source or "linkedin",
                    title=effective_title,
                    company=effective_company,
                    cover_letter=kept_letter,
                    pdf_path=effective_pdf,
                    score=kept_score,
                    lang=effective_lang,
                )
                if contacts_summary:
                    return RouteOutcome(
                        success=True,
                        status="routed_to_contacts",
                        platform_key="linkedin",
                        platform_label="LinkedIn",
                        reason=f"Нет прямого совпадения на LinkedIn ({effective_score}/{min_score}), но извлечены и сохранены в Отложенные ссылки/контакты: {contacts_summary} ({added_cnt})",
                        title=effective_title,
                        company=effective_company,
                        final_url=curr_url,
                        score=kept_score,
                        lang=effective_lang,
                        cover_letter=kept_letter,
                        verdict=effective_verdict,
                    )
            return RouteOutcome(
                success=False,
                status="skipped_low_score",
                platform_key=platform_key,
                platform_label=PLATFORM_STAGE_NAMES.get(platform_key, "External ATS"),
                reason=f"Низкий скор после перепроверки ({effective_score}/{cfg.get('min_fit_score', 7)}): {effective_verdict}",
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
                verdict=effective_verdict,
            )
    elif is_li_post and effective_score >= min_score:
        print(f"✅ [Router] Пост LinkedIn уже имеет проходной скор ({effective_score}/{min_score}), используем сохранённое сопроводительное для комментария и ссылок.")
    elif platform_key == "external" and effective_score > 0:
        # Доверяем ранее выставленной оценке, но синхронизируем язык CV/письма с языком самой формы
        min_score = int(cfg.get("min_fit_score", 7))
        if enforce_min_score and effective_score < min_score:
            return RouteOutcome(
                success=False,
                status="skipped_low_score",
                platform_key="external",
                platform_label="External ATS",
                reason=f"Низкий исходный скор ({effective_score}/{min_score})",
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
            )
        detected_form_lang = detect_page_language(page, fallback=effective_lang)
        if detected_form_lang != effective_lang:
            effective_lang = detected_form_lang
            effective_pdf = cfg.get("cv_files", {}).get(effective_lang, effective_pdf)
            letter_has_cyr = bool(re.search(r"[а-яА-ЯёЁ]", effective_letter or ""))
            if effective_lang == "en" and letter_has_cyr:
                effective_letter = cfg.get("cover_letters", {}).get("en", effective_letter)
            elif effective_lang == "ru" and not letter_has_cyr:
                effective_letter = cfg.get("cover_letters", {}).get("ru", effective_letter)
        print(f"✅ [Router] Сторонняя форма уже оценена ({effective_score}/10), перескоринг пропущен (язык формы: {effective_lang.upper()}).")

    # Callback для внешних переходов, открытых кнопкой внутри HH/Habr/GetMatch/LinkedIn
    def _external_callback(page, candidate_cfg, cover_letter, pdf_path, qa_cfg=None, vacancy_title="", company="", playwright_instance=None, lang=None, outcome_meta=None):
        next_visited = set(visited)
        next_visited.add(platform_key)
        res = dispatch_on_open_page(
            page=page,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title or effective_title,
            company=company or effective_company,
            cover_letter=cover_letter,
            pdf_path=pdf_path,
            score=effective_score,
            lang=lang or effective_lang,
            rescore=False,
            enforce_min_score=enforce_min_score,
            playwright_instance=playwright_instance,
            context_manager=context_manager,
            hop_count=hop_count + 1,
            visited_platforms=next_visited,
            allow_react_for_known=allow_react_for_known,
        )
        if isinstance(outcome_meta, dict):
            outcome_meta["status"] = res.status
            outcome_meta["final_url"] = res.final_url
        return res.success, res.reason

    # Callback для сохранения вложенной внешней ссылки в очередь 'Отложенные сообщения'
    # вместо немедленного запуска ReAct по стороннему сайту
    def _defer_external_callback(ext_target_url: str) -> Tuple[bool, str]:
        return _enqueue_external_target_to_queue(
            target_url=ext_target_url,
            vac_url=curr_url,
            source=queue_source or platform_key,
            title=effective_title,
            company=effective_company,
            cover_letter=effective_letter,
            pdf_path=effective_pdf,
            score=effective_score,
            lang=effective_lang,
        )

    defer_cb = _defer_external_callback if defer_nested_external else None

    # 5. Вызов специализированного адаптера площадки (БЕЗ фолбэка в ReAct при сбое!)
    if platform_key == "hh" and "hh" not in visited:
        print(f"💼 [Router] Запуск специализированного адаптера HeadHunter для {curr_url}")
        from search_and_apply import (
            apply_with_letter_in_modal,
            inspect_hh_vacancy_status,
            format_custom_cover_letter,
        )
        from llm import get_llm_client

        llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
        m_name = cfg.get("model_name", "qwen/qwen3.5-9b")
        r_text = cfg.get("resume", "")
        hh_lang = "en" if "Aleksandr_Lindemann_CV_en" in (effective_pdf or "") else effective_lang
        resume_titles = cfg.get("resume_titles", {})
        if hh_lang == "en":
            target_resume = resume_titles.get("en", "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Engineer")
        else:
            target_resume = resume_titles.get("ru", "Senior AI-Native & LLM-Powered Highload Cloud Backend, Multi-Agent Solutions Java/Kotlin Разработчик")

        hh_letter = format_custom_cover_letter(effective_letter, lang=hh_lang) if effective_letter else ""
        is_avail, vac_stat, vac_reason, hh_btn = inspect_hh_vacancy_status(page)
        if not is_avail:
            already = (vac_stat == "Уже откликнулись" or vac_stat == "Приглашение")
            return RouteOutcome(
                success=already,
                status="already_applied" if already else "skipped_closed",
                platform_key="hh",
                platform_label="HeadHunter",
                reason=vac_reason,
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=hh_lang,
                cover_letter=hh_letter,
                verdict=effective_verdict,
            )

        if vac_stat == "Внешний ATS" and defer_cb is not None and hh_btn is not None:
            ext_hh_url = _resolve_hh_external_button_url(page, hh_btn)
            if ext_hh_url:
                ok_def, def_reason = defer_cb(ext_hh_url)
                return RouteOutcome(
                    success=ok_def,
                    status="routed_to_contacts" if ok_def else "failed",
                    platform_key="hh",
                    platform_label="HeadHunter (ATS)",
                    reason=def_reason,
                    title=effective_title,
                    company=effective_company,
                    final_url=curr_url,
                    score=effective_score,
                    lang=hh_lang,
                    cover_letter=hh_letter,
                    verdict=effective_verdict,
                )

        hh_meta: Dict[str, Any] = {}
        ok_hh, reason_hh = apply_with_letter_in_modal(
            page=page,
            letter=hh_letter,
            llm_client=llm_client,
            model_name=m_name,
            resume_text=r_text,
            qa_cfg=qa_cfg,
            apply_btn=hh_btn,
            candidate_cfg=candidate_cfg,
            vacancy_title=effective_title,
            company=effective_company,
            playwright_instance=playwright_instance,
            lang=hh_lang,
            target_resume_title=target_resume,
            vision_model=cfg.get("vision_model"),
            outcome_meta=hh_meta,
            defer_external_fn=defer_cb,
        )
        if hh_meta.get("status") == "routed_to_contacts":
            return RouteOutcome(
                success=ok_hh,
                status="routed_to_contacts" if ok_hh else "failed",
                platform_key="hh",
                platform_label="HeadHunter (ATS)",
                reason=reason_hh,
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=hh_lang,
                cover_letter=hh_letter,
                verdict=effective_verdict,
            )
        if ok_hh:
            status_hh = "already_applied" if hh_meta.get("status") == "already_applied" else "applied"
        else:
            status_hh = "skipped_auth" if hh_meta.get("status") == "skipped_auth" else "failed"
        if status_hh == "failed":
            rescue_meta: Dict[str, Any] = {}
            ok_hh, reason_hh = rescue_with_universal_react(
                page=page,
                platform_key="hh",
                target_url=curr_url,
                failure_reason=reason_hh,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=effective_title,
                company=effective_company,
                cover_letter=hh_letter,
                pdf_path=effective_pdf,
                lang=hh_lang,
                outcome_meta=rescue_meta,
            )
            if ok_hh:
                status_hh = "already_applied" if rescue_meta.get("status") == "already_applied" else "applied"
            elif rescue_meta.get("status") == "skipped_auth":
                status_hh = "skipped_auth"
        return RouteOutcome(
            success=ok_hh,
            status=status_hh,
            platform_key="hh",
            platform_label="HeadHunter (ATS)" if (vac_stat == "Внешний ATS" or status_hh == "skipped_auth") else "HeadHunter",
            reason=reason_hh,
            title=effective_title,
            company=effective_company,
            final_url=curr_url,
            score=effective_score,
            lang=hh_lang,
            cover_letter=hh_letter,
            verdict=effective_verdict,
        )

    if platform_key == "habr" and "habr" not in visited:
        print(f"💼 [Router] Запуск специализированного адаптера Хабр Карьеры для {curr_url}")
        from habr_agent import submit_habr_application_on_page
        from llm import get_llm_client

        llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
        habr_lang = "en" if "Aleksandr_Lindemann_CV_en" in (effective_pdf or "") else effective_lang
        ok_h, reason_h, tag_h = submit_habr_application_on_page(
            page=page,
            vacancy_title=effective_title,
            company=effective_company,
            chosen_letter=effective_letter,
            pdf_path=effective_pdf,
            lang=habr_lang,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            cfg=cfg,
            llm_client=llm_client,
            playwright_instance=playwright_instance,
            external_apply_fn=_external_callback,
            check_button_state=False,
            defer_external_fn=defer_cb,
        )
        status_h = "applied" if ok_h else "failed"
        if tag_h == "already_applied":
            status_h = "already_applied"
            tag_h = "Хабр Карьера"
        elif tag_h == "closed":
            status_h = "skipped_closed"
            tag_h = "Хабр Карьера"
        elif tag_h == "deferred_external":
            status_h = "routed_to_contacts" if ok_h else "failed"
            tag_h = "Хабр Карьера (ATS)"
        elif tag_h == "skipped_auth":
            status_h = "skipped_auth"
            tag_h = "Хабр Карьера (ATS)"
        if status_h == "failed":
            rescue_h_meta: Dict[str, Any] = {}
            ok_h, reason_h = rescue_with_universal_react(
                page=page,
                platform_key="habr",
                target_url=curr_url,
                failure_reason=reason_h,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=effective_title,
                company=effective_company,
                cover_letter=effective_letter,
                pdf_path=effective_pdf,
                lang=habr_lang,
                outcome_meta=rescue_h_meta,
            )
            if ok_h:
                status_h = "applied"
            elif rescue_h_meta.get("status") == "skipped_auth":
                status_h = "skipped_auth"
        return RouteOutcome(
            success=ok_h,
            status=status_h,
            platform_key="habr",
            platform_label=tag_h,
            reason=reason_h,
            title=effective_title,
            company=effective_company,
            final_url=curr_url,
            score=effective_score,
            lang=habr_lang,
            cover_letter=effective_letter,
            verdict=effective_verdict,
        )

    if platform_key == "getmatch" and "getmatch" not in visited:
        print(f"💼 [Router] Запуск специализированного адаптера GetMatch для {curr_url}")
        from getmatch_agent import submit_getmatch_application_on_page
        from llm import get_llm_client

        llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
        gm_lang = "en" if "Aleksandr_Lindemann_CV_en" in (effective_pdf or "") else effective_lang
        ok_gm, reason_gm, tag_gm = submit_getmatch_application_on_page(
            page=page,
            vacancy_title=effective_title,
            company=effective_company,
            chosen_letter=effective_letter,
            pdf_path=effective_pdf,
            lang=gm_lang,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            cfg=cfg,
            llm_client=llm_client,
            playwright_instance=playwright_instance,
            apply_btn=preselected_btn,
            external_apply_fn=_external_callback,
            defer_external_fn=defer_cb,
        )
        status_gm = "applied" if ok_gm else "failed"
        if tag_gm == "already_applied":
            status_gm = "already_applied"
            tag_gm = "GetMatch"
        elif tag_gm == "closed":
            status_gm = "skipped_closed"
            tag_gm = "GetMatch"
        elif tag_gm == "deferred_external":
            status_gm = "routed_to_contacts" if ok_gm else "failed"
            tag_gm = "GetMatch (ATS)"
        elif tag_gm == "skipped_auth":
            status_gm = "skipped_auth"
            tag_gm = "GetMatch (ATS)"
        if status_gm == "failed":
            rescue_gm_meta: Dict[str, Any] = {}
            ok_gm, reason_gm = rescue_with_universal_react(
                page=page,
                platform_key="getmatch",
                target_url=curr_url,
                failure_reason=reason_gm,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=effective_title,
                company=effective_company,
                cover_letter=effective_letter,
                pdf_path=effective_pdf,
                lang=gm_lang,
                outcome_meta=rescue_gm_meta,
            )
            if ok_gm:
                status_gm = "applied"
            elif rescue_gm_meta.get("status") == "skipped_auth":
                status_gm = "skipped_auth"
        return RouteOutcome(
            success=ok_gm,
            status=status_gm,
            platform_key="getmatch",
            platform_label=tag_gm,
            reason=reason_gm,
            title=effective_title,
            company=effective_company,
            final_url=curr_url,
            score=effective_score,
            lang=gm_lang,
            cover_letter=effective_letter,
            verdict=effective_verdict,
        )

    if platform_key == "linkedin" and "linkedin" not in visited:
        if is_li_post:
            print(f"📝 [Router] Обнаружен пост LinkedIn — сохраняем контакты/ссылки и оставляем комментарий: {curr_url}")
            return _handle_linkedin_post_page(
                page=page,
                curr_url=curr_url,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                vacancy_title=effective_title,
                company=effective_company,
                cover_letter=effective_letter,
                pdf_path=effective_pdf,
                score=effective_score,
                lang=effective_lang,
                verdict=effective_verdict,
                queue_source=queue_source or "linkedin",
            )
        print(f"💼 [Router] Запуск специализированного адаптера LinkedIn для {curr_url}")
        li_lang = "en" if "Aleksandr_Lindemann_CV_en" in (effective_pdf or "") else effective_lang
        ok_li, reason_li, li_logs = handle_linkedin_page_apply(
            page=page,
            candidate_cfg=candidate_cfg,
            cover_letter=effective_letter,
            pdf_path=effective_pdf,
            qa_cfg=qa_cfg,
            vacancy_title=effective_title,
            company=effective_company,
            lang=li_lang,
            playwright_instance=playwright_instance,
            defer_external_fn=defer_cb,
        )
        already_li = "уже был отправлен ранее" in (reason_li or "").lower()
        deferred_li = "deferred_external" in (li_logs or [])
        skipped_auth_li = "skipped_auth" in (li_logs or [])
        status_li = (
            "routed_to_contacts" if (deferred_li and ok_li)
            else ("skipped_auth" if skipped_auth_li
            else ("already_applied" if already_li else ("applied" if ok_li else "failed")))
        )
        if status_li == "failed":
            rescue_li_meta: Dict[str, Any] = {}
            ok_li, reason_li = rescue_with_universal_react(
                page=page,
                platform_key="linkedin",
                target_url=curr_url,
                failure_reason=reason_li,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=effective_title,
                company=effective_company,
                cover_letter=effective_letter,
                pdf_path=effective_pdf,
                lang=li_lang,
                outcome_meta=rescue_li_meta,
            )
            if ok_li:
                status_li = "applied"
            elif rescue_li_meta.get("status") == "skipped_auth":
                status_li = "skipped_auth"
        return RouteOutcome(
            success=ok_li,
            status=status_li,
            platform_key="linkedin",
            platform_label="LinkedIn (ATS)" if (deferred_li or skipped_auth_li) else "LinkedIn",
            reason=reason_li,
            title=effective_title,
            company=effective_company,
            final_url=curr_url,
            score=effective_score,
            lang=li_lang,
            cover_letter=effective_letter,
            verdict=effective_verdict,
        )

    if platform_key in KNOWN_APPLY_PLATFORMS and not allow_react_for_known:
        return RouteOutcome(
            success=False,
            status="failed",
            platform_key=platform_key,
            platform_label=PLATFORM_STAGE_NAMES.get(platform_key, platform_key),
            reason=f"Цикл/повторный вход на известную платформу {platform_key} остановлен без ReAct-фолбэка",
            title=effective_title,
            company=effective_company,
            final_url=curr_url,
            score=effective_score,
            lang=effective_lang,
        )

    # 6. Универсальный ReAct Agent для любых незнакомых внешних сайтов
    dry_run = bool(cfg.get("dry_run", False))
    redirect_holder: Dict[str, RouteOutcome] = {}

    def _mid_react_redirect_cb(redirected_url: str) -> Tuple[bool, str]:
        redir_plat = detect_platform(redirected_url)
        if defer_nested_external:
            if redir_plat == "max":
                fail_rsn = f"Мессенджер MAX не поддерживается ({redirected_url})"
                redirect_holder["outcome"] = RouteOutcome(
                    success=False,
                    status="unsupported_max",
                    platform_key="max",
                    platform_label="MAX",
                    reason=fail_rsn,
                    title=effective_title,
                    company=effective_company,
                    final_url=curr_url,
                    score=effective_score,
                    lang=effective_lang,
                )
                return False, fail_rsn
            ok_def, def_reason = _enqueue_external_target_to_queue(
                target_url=redirected_url,
                vac_url=curr_url,
                source=queue_source or "deferred",
                title=effective_title,
                company=effective_company,
                cover_letter=effective_letter,
                pdf_path=effective_pdf,
                score=effective_score,
                lang=effective_lang,
            )
            fail_st = "skipped_telegram" if redir_plat == "telegram" else "failed"
            redirect_holder["outcome"] = RouteOutcome(
                success=ok_def,
                status="routed_to_contacts" if ok_def else fail_st,
                platform_key=redir_plat,
                platform_label=PLATFORM_STAGE_NAMES.get(redir_plat, "External ATS"),
                reason=def_reason,
                title=effective_title,
                company=effective_company,
                final_url=curr_url,
                score=effective_score,
                lang=effective_lang,
                cover_letter=effective_letter,
                verdict=effective_verdict,
            )
            return ok_def, def_reason

        if hop_count >= MAX_REDIRECT_HOPS or (context_manager is None and playwright_instance is None):
            return False, f"Редирект на {redirected_url} превысил лимит переходов"
        next_visited = set(visited)
        next_visited.add(platform_key)
        out_r = route_and_apply(
            url=redirected_url,
            context_manager=context_manager,
            cfg=cfg,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            vacancy_title=effective_title,
            company=effective_company,
            cover_letter=effective_letter,
            pdf_path=effective_pdf,
            score=effective_score,
            lang=effective_lang,
            rescore=rescore,
            enforce_min_score=enforce_min_score,
            skip_if_settled=True,
            playwright_instance=playwright_instance,
            hop_count=hop_count + 1,
            visited_platforms=next_visited,
            defer_nested_external=defer_nested_external,
            queue_source=queue_source,
        )
        redirect_holder["outcome"] = out_r
        return out_r.success, out_r.reason

    print(f"🤖 [Router -> Universal ReAct] Запуск универсального агента (язык: {effective_lang.upper()}) на {curr_url}")
    react_meta: Dict[str, Any] = {}
    ok_ext, reason_ext = run_universal_react_agent(
        page=page,
        candidate_cfg=candidate_cfg,
        cover_letter=effective_letter,
        pdf_path=effective_pdf,
        qa_cfg=qa_cfg,
        vacancy_title=effective_title,
        company=effective_company,
        max_steps=20,
        dry_run=dry_run,
        lang=effective_lang,
        on_known_platform_redirect=_mid_react_redirect_cb,
        on_external_site_handoff=(_mid_react_redirect_cb if defer_nested_external else None),
        outcome_meta=react_meta,
        min_fit_score=int(cfg.get("min_fit_score", 7)),
        enforce_discovered_vacancy_fit=bool(enforce_min_score),
    )
    if "outcome" in redirect_holder:
        return redirect_holder["outcome"]

    if react_meta.get("status") == "already_applied":
        ext_status = "already_applied"
    elif ok_ext:
        ext_status = "applied"
    elif react_meta.get("status") == "skipped_auth":
        ext_status = "skipped_auth"
    elif react_meta.get("status") == "skipped_low_score":
        ext_status = "skipped_low_score"
    else:
        ext_status = "failed"
    ext_final_url = react_meta.get("final_url") or curr_url
    return RouteOutcome(
        success=ok_ext,
        status=ext_status,
        platform_key="external",
        platform_label="External ATS",
        reason=reason_ext,
        title=react_meta.get("title") or effective_title,
        company=effective_company,
        final_url=ext_final_url,
        score=int(react_meta.get("score") if react_meta.get("score") is not None else effective_score),
        lang=effective_lang,
        cover_letter=effective_letter,
        verdict=react_meta.get("verdict") or effective_verdict,
    )


def _stabilize_and_get_final_url(page, fallback_url: str) -> str:
    """Дожидается возможных клиентских JS/meta-редиректов и возвращает фактический URL страницы."""
    cur_url = (getattr(page, "url", "") or fallback_url).strip()
    try:
        # Если страница выглядит как прокладка-редирект или содержит meta refresh — даём до 2 сек на переход
        has_meta_refresh = bool(page.evaluate("""() => {
            return Boolean(document.querySelector('meta[http-equiv="refresh" i]'));
        }"""))
        body_len = int(page.evaluate("() => (document.body ? (document.body.innerText || '').trim().length : 0)") or 0)
        if has_meta_refresh or body_len < 400:
            for _ in range(4):
                page.wait_for_timeout(500)
                new_u = (page.url or "").strip()
                if new_u and new_u != cur_url and new_u != "about:blank":
                    cur_url = new_u
                    break
    except Exception:
        pass
    return (getattr(page, "url", "") or cur_url or fallback_url).strip()


def route_and_apply(
    url: str,
    context_manager: Optional[BrowserContextManager],
    cfg: Optional[dict] = None,
    candidate_cfg: Optional[dict] = None,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    cover_letter: str = "",
    pdf_path: str = "",
    score: int = 0,
    lang: str = "ru",
    rescore: bool = True,
    enforce_min_score: bool = True,
    skip_if_settled: bool = True,
    playwright_instance=None,
    hop_count: int = 0,
    visited_platforms: Optional[Set[str]] = None,
    defer_nested_external: bool = False,
    queue_source: str = "deferred",
) -> RouteOutcome:
    """
    Полный цикл маршрутизации URL с поддержкой цепочек редиректов:
    1. Отсекает MAX / Telegram / mailto / уже обработанные в истории вакансии.
    2. Открывает страницу в нативном профиле (или ats_browser_data для неизвестных/редиректов).
    3. После КАЖДОГО перехода проверяет фактический `page.url` (даже если прокси/целевой
       сайт ответил 403/401 в чужом профиле!) и при попадании на известную площадку
       переключается в её нативный профиль и повторяет загрузку.
    4. Передаёт итоговую страницу в `dispatch_on_open_page(...)`.
    """
    cfg = cfg or load_config()
    candidate_cfg = candidate_cfg or cfg.get("candidate", {})
    if qa_cfg is None:
        qa_cfg = load_qa()

    clean_url = (url or "").strip()
    if not clean_url:
        return RouteOutcome(False, "failed", "external", "External ATS", "Пустой URL вакансии")

    if not clean_url.startswith(("http://", "https://", "mailto:", "tg://")):
        clean_url = "https://" + clean_url

    # Исправляем битые ссылки агрегаторов с дублирующимся '?'
    if clean_url.count("?") > 1:
        clean_url = re.sub(r"(\?[^?]*)\?", r"\1&", clean_url)

    owns_ctx_mgr = False
    if context_manager is None:
        if playwright_instance is None:
            raise RuntimeError("BrowserContextManager или playwright_instance обязательны для route_and_apply()")
        context_manager = BrowserContextManager(
            playwright_instance,
            is_headless=os.environ.get("AGENT_HEADLESS", "1") == "1",
        )
        owns_ctx_mgr = True

    try:
        current_url = clean_url
        seen_urls: Set[str] = set()
        max_chain_steps = MAX_REDIRECT_HOPS + 3

        for step_idx in range(max_chain_steps):
            try:
                from hirify_agent import is_hirify_redirect_url, resolve_hirify_redirect_url
                if is_hirify_redirect_url(current_url):
                    pre_resolved = resolve_hirify_redirect_url(None, current_url)
                    if pre_resolved and pre_resolved != current_url:
                        print(f"🔀 [Router] Раскрыт Hirify-редирект до запуска браузера: {current_url} -> {pre_resolved}")
                        current_url = pre_resolved
            except Exception:
                pass

            current_platform = detect_platform(current_url)

            if current_platform == "max":
                return RouteOutcome(
                    False, "unsupported_max", "max", "MAX",
                    f"Мессенджер MAX не поддерживается ({current_url})",
                    title=vacancy_title, company=company, final_url=current_url, score=score, lang=lang
                )

            if current_platform == "telegram":
                if defer_nested_external and (step_idx > 0 or hop_count > 0):
                    ok_def, def_reason = _enqueue_external_target_to_queue(
                        target_url=current_url,
                        vac_url=clean_url,
                        source=queue_source or "deferred",
                        title=vacancy_title,
                        company=company,
                        cover_letter=cover_letter,
                        pdf_path=pdf_path,
                        score=score,
                        lang=lang,
                    )
                    return RouteOutcome(
                        success=ok_def,
                        status="routed_to_contacts" if ok_def else "failed",
                        platform_key="telegram",
                        platform_label="Telegram",
                        reason=def_reason,
                        title=vacancy_title,
                        company=company,
                        final_url=clean_url,
                        score=score,
                        lang=lang,
                        cover_letter=cover_letter,
                    )
                return _route_telegram_url(
                    tg_url=current_url,
                    cover_letter=cover_letter,
                    pdf_path=pdf_path,
                    vacancy_title=vacancy_title,
                    company=company,
                    score=score,
                    lang=lang,
                    playwright_instance=playwright_instance,
                )

            if current_platform == "email":
                if defer_nested_external and (step_idx > 0 or hop_count > 0):
                    ok_def, def_reason = _enqueue_external_target_to_queue(
                        target_url=current_url,
                        vac_url=clean_url,
                        source=queue_source or "deferred",
                        title=vacancy_title,
                        company=company,
                        cover_letter=cover_letter,
                        pdf_path=pdf_path,
                        score=score,
                        lang=lang,
                    )
                    return RouteOutcome(
                        success=ok_def,
                        status="routed_to_contacts" if ok_def else "failed",
                        platform_key="email",
                        platform_label="Gmail Web",
                        reason=def_reason,
                        title=vacancy_title,
                        company=company,
                        final_url=clean_url,
                        score=score,
                        lang=lang,
                        cover_letter=cover_letter,
                    )
                return _route_mailto_url(
                    mailto_url=current_url,
                    cover_letter=cover_letter,
                    pdf_path=pdf_path,
                    vacancy_title=vacancy_title,
                    company=company,
                    score=score,
                    lang=lang,
                    playwright_instance=playwright_instance,
                )

            if skip_if_settled:
                settled_hit = _check_settled_history(current_url)
                if settled_hit:
                    st, rsn = settled_hit
                    return RouteOutcome(
                        success=(st == "already_applied"),
                        status=st,
                        platform_key=current_platform,
                        platform_label=PLATFORM_STAGE_NAMES.get(current_platform, "External ATS"),
                        reason=rsn,
                        title=vacancy_title,
                        company=company,
                        final_url=current_url,
                        score=score,
                        lang=lang,
                        cover_letter=cover_letter,
                    )

            seen_urls.add(current_url)
            ctx, page = context_manager.get_page_for(current_platform)
            update_stream(
                action=f"🌐 Переход ({PLATFORM_STAGE_NAMES.get(current_platform, 'ATS')}): {company or current_url[:40]}...",
                url=current_url,
                title=f"{vacancy_title} - {company}" if vacancy_title else current_url,
                score=score if score > 0 else None,
                page=page,
            )

            nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
                lambda: ensure_active_page(ctx, page),
                current_url,
                max_attempts=2,
                timeout_ms=30000,
                label=f"страницы ({current_platform})",
            )
            context_manager.page = page

            # ВАЖНО: даже если navigate_and_verify вернул ошибку (например, HTTP 403 при редиректе на hh.ru
            # из неавторизованного ats_browser_data), проверяем фактический URL после редиректов!
            landed_url = ""
            if page is not None:
                try:
                    if nav_ok:
                        if context_manager.streamer and context_manager.streamer.active_page != page:
                            context_manager.streamer.attach(page, ctx)
                        page.wait_for_timeout(1200)
                        landed_url = _stabilize_and_get_final_url(page, current_url)
                    else:
                        landed_url = (getattr(page, "url", "") or "").strip()
                except Exception:
                    landed_url = ""

            if landed_url and landed_url not in ("about:blank",) and not landed_url.startswith("chrome-error://"):
                landed_platform = detect_platform(landed_url)
                switched_platform = (
                    landed_platform != current_platform
                    and (
                        landed_platform in ("max", "telegram", "email")
                        or get_profile_dir_for_platform(landed_platform) != get_profile_dir_for_platform(current_platform)
                    )
                )
                if switched_platform and landed_url not in seen_urls and step_idx + 1 < max_chain_steps:
                    print(
                        f"🔀 [Router] Редирект (шаг {step_idx + 1}): {current_url} -> {landed_url} "
                        f"({PLATFORM_STAGE_NAMES.get(landed_platform, landed_platform)}). Переключаем профиль..."
                    )
                    current_url = landed_url
                    continue

            if not nav_ok or not page:
                is_real_landed = bool(
                    landed_url
                    and landed_url != "about:blank"
                    and not landed_url.startswith("chrome-error://")
                )
                fail_url = landed_url if is_real_landed else current_url
                return _report_failed_outcome(
                    RouteOutcome(
                        False, "failed", current_platform,
                        PLATFORM_STAGE_NAMES.get(current_platform, "External ATS"),
                        f"Не удалось загрузить сайт ({fail_url}): {nav_reason}",
                        title=vacancy_title, company=company, final_url=fail_url, score=score, lang=lang
                    ),
                    page=page,
                    function_name="route_and_apply",
                )

            final_url = landed_url or (page.url or current_url).strip()
            final_platform = detect_platform(final_url)

            update_stream(
                action=f"📄 Открыта страница: {company or PLATFORM_STAGE_NAMES.get(final_platform, 'ATS')}",
                url=page.url,
                title=f"{vacancy_title} - {company}" if vacancy_title else page.url,
                page=page,
            )

            return dispatch_on_open_page(
                page=page,
                cfg=cfg,
                candidate_cfg=candidate_cfg,
                qa_cfg=qa_cfg,
                vacancy_title=vacancy_title,
                company=company,
                cover_letter=cover_letter,
                pdf_path=pdf_path,
                score=score,
                lang=lang,
                rescore=rescore,
                enforce_min_score=enforce_min_score,
                playwright_instance=playwright_instance,
                context_manager=context_manager,
                hop_count=hop_count,
                visited_platforms=visited_platforms,
                defer_nested_external=defer_nested_external,
                queue_source=queue_source,
            )

        return _report_failed_outcome(
            RouteOutcome(
                False, "failed", detect_platform(current_url),
                PLATFORM_STAGE_NAMES.get(detect_platform(current_url), "External ATS"),
                f"Превышен лимит цепочки редиректов на {current_url}",
                title=vacancy_title, company=company, final_url=current_url, score=score, lang=lang,
            ),
            function_name="route_and_apply",
        )
    finally:
        if owns_ctx_mgr:
            context_manager.close()
