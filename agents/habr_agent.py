#!/Users/aleksandrlindemann/Projects/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import re
import json
import time
import urllib.parse
from datetime import datetime
from typing import Optional
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from core.llm import get_llm_client, analyze_vacancy, answer_screening_question, format_custom_cover_letter, ensure_vacancy_in_cover_letter
from core.logger import log_application
from ats.ats_handler import apply_to_external_site
from ats.captcha_solver import check_and_solve_captcha, is_any_captcha_on_page
from ats.vision_inspector import audit_submission_visual_proof
from ats.form_auditor import neural_select_job_apply_button
from core.browser_streamer import BrowserStreamer, update_stream
from core import browser_resilience
from core.browser_resilience import launch_persistent_context_prefer_system_chrome, hard_reset_browser_session
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
HABR_USER_DATA_DIR = os.path.abspath("./habr_browser_data")

# CDN assets.habr.com для части сетей (в т.ч. SEA) отдаёт чанки 30-60с, а синхронные скрипты
# в <head> блокируют парсер HTML: document.readyState навсегда остаётся 'loading', поэтому DCL
# недостижим и goto(wait_until='domcontentloaded') таймаутит даже при готовом SSR-контенте.
# Решение: навигация по commit + явный селектор готовности контента (см. navigate_and_verify).
HABR_NAV_TIMEOUT_MS = 90000
# Селектор готовности поисковой выдачи: карточки вакансий ИЛИ блок пустой выдачи ("Поиск не дал результатов")
HABR_SEARCH_READY_SELECTOR = ".vacancy-card, .no-content"
# Селектор готовности страницы вакансии
HABR_VACANCY_READY_SELECTOR = "h1"
# Запас на медленный CDN assets.habr.com: SSR-контент готов за ~4-9с, но синхронные чанки могут тянуть до ~45с
HABR_HYDRATION_TIMEOUT_SEC = 60.0

HABR_BLOCKED_AD_URL_RE = re.compile(
    r"^https?://(?:[^/]+\.)?(?:"
    # реклама Adfox/Yandex (битый async-тег на Хабре блокирует DOMContentLoaded)
    r"yandex\.ru/ads|an\.yandex\.ru|ads\.adfox\.ru|adfox\.yandex\.ru|yastatic\.net/pcode/adfox"
    # сторонние трекеры-виджеты, которые висят на медленных сетях и тянут за собой загрузку
    r"|vk\.com/js/api|browser\.sentry-cdn\.com|cdn\.mxpnl\.com|code\.jivosite\.com|googletagmanager\.com"
    r")/",
    re.IGNORECASE,
)


def wait_for_habr_vue_hydration(page, timeout_sec: float = 20.0, poll_ms: int = 250) -> bool:
    """Дожидается гидратации Vue-приложения на странице career.habr.com перед кликом по кнопкам.
    При навигации по wait_until='commit' SSR-HTML (h1, button «Откликнуться») появляется раньше
    выполнения JS-чанков assets.habr.com; клик до монтирования __vue__ уходит впустую."""
    if not page:
        return False
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while True:
        try:
            hydrated = page.evaluate(
                """() => {
                    const btn = document.querySelector('button.button-comp--appearance-main, article.vacancy-show button, .vacancy-header button');
                    let cur = btn;
                    while (cur) {
                        if (cur.__vue__) return true;
                        cur = cur.parentElement;
                    }
                    const root = document.querySelector('article.vacancy-show, .vacancy-show');
                    if (root && root.__vue__) return true;
                    return Array.from(document.querySelectorAll('article, main, section, button')).some(el => Boolean(el.__vue__));
                }"""
            )
            if hydrated:
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:
            time.sleep(poll_ms / 1000.0)


def install_habr_ad_blocker(context) -> bool:
    """Блокирует сторонние рекламные скрипты и висящие трекеры (yandex.ru/ads, VK openapi, Sentry,
    Mixpanel, Jivosite, GTM), которые блокируют DOMContentLoaded при таймауте внешних сетей."""
    if not context or getattr(context, "_habr_ad_blocker_installed", False):
        return False
    try:
        context.route(HABR_BLOCKED_AD_URL_RE, lambda route: route.abort())
        setattr(context, "_habr_ad_blocker_installed", True)
        return True
    except Exception:
        return False


def _attach_streamer_if_needed(streamer, page, context=None):
    """Подключает стример к странице только если активная страница или CDP-сессия изменились."""
    if not streamer or not page:
        return
    try:
        if page.is_closed():
            return
    except Exception:
        return
    if streamer.active_page != page or not streamer.cdp_session:
        streamer.attach(page, context)

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.exists(lock_file) or os.path.islink(lock_file):
        try:
            os.remove(lock_file)
        except Exception:
            pass

def ensure_active_page(context, page=None):
    """Гарантирует наличие живой активной страницы, восстанавливая или создавая новую при закрытии."""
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
            try:
                Stealth(iframe_content_window=False).apply_stealth_sync(new_p)
            except Exception:
                pass
            return new_p
    except Exception as e:
        print(f"[ensure_active_page] Ошибка восстановления страницы: {e}")
    return None

def notify_user_macos(title, message):
    try:
        from ats.captcha_solver import notify_macos, alert_sound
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

def load_config():
    return load_json(CONFIG_PATH, {})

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
            from core.llm import get_candidate_cv_path
            pdf_path = get_candidate_cv_path(lang)
            if pdf_path and os.path.exists(pdf_path):
                file_input.set_input_files(pdf_path)
                print(f"Прикреплен файл резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(800)
    except Exception as e:
        print(f"Ошибка прикрепления файла: {e}")

def fill_habr_response(page, letter, candidate_cfg, lang="ru", client=None, model_name=None, vision_model=None):
    attach_resume_file(page, lang)

    textarea = page.query_selector('textarea[name="body"]') or \
               page.query_selector('textarea#response_letter') or \
               page.query_selector('textarea')
    
    if textarea:
        textarea.fill(letter)
        print("Сопроводительное письмо успешно вставлено в форму!")
        page.wait_for_timeout(600)
    else:
        print("Текстовое поле для письма не потребовалось.")

    submit_btn = page.query_selector('button:has-text("Дополнить отклик")') or \
                 page.query_selector('button:has-text("Отправить отклик")') or \
                 page.query_selector('button:has-text("Отправить")') or \
                 page.query_selector('button:has-text("Откликнуться")') or \
                 page.query_selector('button[type="submit"]') or \
                 page.query_selector('input[type="submit"]')

    if submit_btn:
        submit_btn.click()
        page.wait_for_timeout(3000)
        
        if "не чаще" in page.content().lower():
            print("Хабр попросил подождать (лимит 10 сек): ждем 12 сек и повторяем клик...")
            time.sleep(12)
            submit_btn.click()
            page.wait_for_timeout(3000)

        if client:
            is_sub, proof_quote, audit_reason = audit_submission_visual_proof(
                page=page,
                client=client,
                vision_model=vision_model or "qwen2.5-vl-7b-instruct",
                text_model=model_name or "qwen/qwen3.5-9b"
            )
            if is_sub:
                print(f"Отклик на Хабр Карьере подтверждён: '{proof_quote}'")
                print("Пауза безопасности 12 секунд перед следующим действием...")
                time.sleep(12)
                return True, f"Подтверждено нейросетью: {proof_quote}"
            else:
                print(f"Отклик на Хабр Карьере не подтвержден нейросетью: {audit_reason}")
                return False, audit_reason

        print("ОТКЛИК НА ХАБР КАРЬЕРЕ УСПЕШНО ОТПРАВЛЕН!")
        print("Пауза безопасности 12 секунд перед следующим действием...")
        time.sleep(12)
        return True, "Внутренний отклик Хабр Карьеры"
    return False, "Кнопка отправки отклика не найдена"


def _resolve_habr_external_url(full_url: str, referer_url: str) -> str:
    """Быстро раскрывает 302-редирект внешней ссылки Хабр Карьеры."""
    import urllib.request
    import urllib.error

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    target_site_url = full_url
    try:
        opener = urllib.request.build_opener(NoRedirect)
        probe_req = urllib.request.Request(full_url, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Referer": referer_url
        })
        try:
            with opener.open(probe_req, timeout=5) as probe_resp:
                target_site_url = probe_resp.geturl()
        except urllib.error.HTTPError as e_probe:
            if e_probe.headers.get("Location"):
                target_site_url = e_probe.headers.get("Location")
    except Exception:
        pass
    return target_site_url


def submit_habr_application_on_page(
    page,
    vacancy_title: str,
    company: str,
    chosen_letter: str,
    pdf_path: str,
    lang: str,
    candidate_cfg: dict,
    qa_cfg: Optional[dict],
    cfg: dict,
    llm_client,
    playwright_instance=None,
    external_apply_fn=None,
    check_button_state: bool = False,
    defer_external_fn=None
) -> tuple[bool, str, str]:
    """
    Универсальный обработчик отклика на открытой странице вакансии Хабр Карьеры.
    Возвращает (success: bool, reason: str, platform_tag: str),
    где platform_tag: 'already_applied' | 'closed' | 'deferred_external' | 'Хабр Карьера' | 'Хабр Карьера (ATS)'.
    """
    chosen_letter = ensure_vacancy_in_cover_letter(chosen_letter, vacancy_title, lang=lang)
    context = page.context
    streamer = None
    try:
        from core.browser_streamer import get_active_streamer
        streamer = get_active_streamer()
    except Exception:
        pass

    if check_button_state:
        active_model = cfg.get("model_name", "qwen/qwen3.5-9b")
        apply_btn, apply_type, sel_reason = neural_select_job_apply_button(
            page=page,
            llm_client=llm_client,
            model_name=active_model
        )
        if apply_type == "already_applied":
            return True, f"Вы уже откликались ранее ({sel_reason})", "already_applied"
        if apply_type == "none" or not apply_btn:
            return False, f"Кнопка отклика не найдена или вакансия закрыта ({sel_reason})", "closed"

    ext_btn = page.query_selector('a[href*="/external_response"], a:has-text("Откликнуться у компании"), a:has-text("у компании")')
    internal_btn = page.query_selector('a[href*="/responses/new"], button:has-text("Откликнуться"), a:has-text("Откликнуться")')

    if ext_btn:
        print("Вакансия помечена как внешний отклик на сайте компании.")
        href = ext_btn.get_attribute("href") or ""
        full_url = ("https://career.habr.com" + href) if href.startswith("/") else href
        target_site_url = _resolve_habr_external_url(full_url, page.url)
        print(f"Целевой сайт работодателя: {target_site_url}")

        if defer_external_fn is not None:
            ok_def, def_reason = defer_external_fn(target_site_url)
            return ok_def, def_reason, "deferred_external"

        initial_pages = set(context.pages)
        target_page = None
        nav_ok = False

        try:
            target_page = context.new_page()
            Stealth(iframe_content_window=False).apply_stealth_sync(target_page)
            print("Открываем форму отклика на сайте компании...")
            nav_resp = target_page.goto(target_site_url, wait_until="domcontentloaded", timeout=15000)
            if nav_resp and nav_resp.status >= 500:
                print(f"Сторонний сайт работодателя вернул HTTP {nav_resp.status}")
            elif target_page.url and target_page.url != "about:blank":
                nav_ok = True
        except Exception as e_nav:
            print(f"Ошибка загрузки сайта работодателя ({target_site_url}): {e_nav}")

        if not nav_ok:
            if target_page and not target_page.is_closed():
                try:
                    target_page.close()
                except Exception:
                    pass
            target_page = None
            try:
                with context.expect_page(timeout=5000) as ext_page_info:
                    ext_btn.click()
                target_page = ext_page_info.value
                target_page.wait_for_load_state("domcontentloaded", timeout=10000)
                if target_page.url and target_page.url != "about:blank":
                    nav_ok = True
            except Exception:
                new_pages = [tab for tab in context.pages if tab not in initial_pages and not tab.is_closed()]
                if new_pages:
                    target_page = new_pages[-1]
                    try:
                        target_page.wait_for_load_state("domcontentloaded", timeout=7000)
                        if target_page.url and target_page.url != "about:blank":
                            nav_ok = True
                    except Exception:
                        pass

        if not nav_ok or not target_page or target_page.is_closed() or target_page.url == "about:blank":
            if target_page and not target_page.is_closed():
                try:
                    target_page.close()
                except Exception:
                    pass
            page = ensure_active_page(context, page)
            _attach_streamer_if_needed(streamer, page, context)
            return False, "Сторонний сайт работодателя недоступен (таймаут сети или сбой на сервере компании)", "Хабр Карьера (ATS)"

        print(f"Открылся сторонний сайт работодателя: {target_page.url}")
        target_page.bring_to_front()
        ext_runner = external_apply_fn or apply_to_external_site
        import inspect
        ext_meta = {}
        ext_kwargs = dict(
            page=target_page,
            candidate_cfg=candidate_cfg,
            cover_letter=chosen_letter,
            pdf_path=pdf_path,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            playwright_instance=playwright_instance,
        )
        try:
            sig = inspect.signature(ext_runner)
            if "outcome_meta" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                ext_kwargs["outcome_meta"] = ext_meta
        except Exception:
            pass
        ok, ats_reason = ext_runner(**ext_kwargs)
        is_dry = load_config().get("dry_run", False)
        if target_page != page and not is_dry:
            try:
                if not target_page.is_closed():
                    target_page.close()
            except Exception:
                pass
        page = ensure_active_page(context, page)
        _attach_streamer_if_needed(streamer, page, context)
        if not ok and ext_meta.get("status") == "skipped_auth":
            return False, ats_reason, "skipped_auth"
        return ok, ats_reason, "Хабр Карьера (ATS)"

    if internal_btn:
        is_plain_nav_link = False
        try:
            is_plain_nav_link = bool(
                internal_btn.evaluate(
                    "el => el.tagName === 'A' && Boolean(el.getAttribute('href')) && !el.getAttribute('href').startsWith('#')"
                )
            )
        except Exception:
            pass
        if not is_plain_nav_link and not wait_for_habr_vue_hydration(page, timeout_sec=20.0):
            print("[Хабр Карьера] Предупреждение: Vue-приложение не успело гидратироваться за 20с перед кликом «Откликнуться».")
        internal_btn = page.query_selector('a[href*="/responses/new"], button:has-text("Откликнуться"), a:has-text("Откликнуться")') or internal_btn
        internal_btn.click()
        page.wait_for_timeout(2000)
        success, habr_reason = fill_habr_response(
            page,
            chosen_letter,
            candidate_cfg,
            lang,
            client=llm_client,
            model_name=cfg.get("model_name"),
            vision_model=cfg.get("vision_model", "qwen2.5-vl-7b-instruct")
        )
        return success, habr_reason, "Хабр Карьера"

    return False, "Кнопка отклика ('Откликнуться' / 'у компании') не найдена", "Хабр Карьера"

def build_habr_search_url(query, page_num=1):
    params = {
        "q": query,
        "type": "all",
        "sort": "date",
        "page": page_num
    }
    return f"https://career.habr.com/vacancies?{urllib.parse.urlencode(params)}"

def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = db.get_all_vacancies()
    settled, failed = db.get_settled_and_failed_urls()
    queued_habr = db.get_queued_vac_urls(source="habr")
    if "--retry-failed" in sys.argv:
        applied_urls = set(settled) | queued_habr
    else:
        applied_urls = set(settled) | set(failed) | queued_habr

    min_fit_score = cfg.get("min_fit_score", 7)
    queries = cfg.get("search_queries") or ([cfg.get("target_query")] if cfg.get("target_query") else [])
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    habr_period = "7"
    if "--period" in sys.argv:
        try:
            p_idx = sys.argv.index("--period")
            habr_period = sys.argv[p_idx + 1]
        except Exception:
            pass

    max_days = None
    try:
        if str(habr_period).isdigit() and int(habr_period) > 0:
            max_days = int(habr_period)
    except Exception:
        pass

    print("=" * 70)
    print("Запуск агента поиска и откликов на ХАБР КАРЬЕРЕ (career.habr.com)")
    print(f"Соискатель: {candidate_cfg.get('name') or candidate_cfg.get('name_en') or 'Соискатель'}")
    print(f"Поисковые запросы: {', '.join(queries)}")
    print(f"Период поиска: {habr_period} (дней/режим)")
    print(f"Режим: Полный проход страниц поисковой выдачи (сортировка по дате)")
    print(f"Файлы резюме: PDF готовы к прикреплению")
    print(f" Интервал между откликами: >= 12 секунд (соблюдение лимитов Хабра)")
    print("=" * 70)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Хабр Карьера")

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    applications_count = 0

    cleanup_stale_singleton_lock(HABR_USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    habr_auth_state = os.path.join(HABR_USER_DATA_DIR, "auth_state.json")
    if not os.path.exists(habr_auth_state):
        habr_auth_state = os.path.abspath("./habr_auth_state.json")
    storage_state_arg = habr_auth_state if os.path.exists(habr_auth_state) else None

    with sync_playwright() as p:
        kwargs = {
            "user_data_dir": HABR_USER_DATA_DIR,
            "headless": is_headless,
            "viewport": {"width": 1080, "height": 1920},
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "chromium_sandbox": True,
            "ignore_default_args": ["--enable-automation"],
            "args": [
                "--test-type",
                "--disable-blink-features=AutomationControlled",
                "--start-maximized"
            ]
        }
        def open_browser_context():
            ctx = launch_persistent_context_prefer_system_chrome(p, **kwargs)
            install_habr_ad_blocker(ctx)
            if storage_state_arg and os.path.exists(storage_state_arg):
                try:
                    with open(storage_state_arg, "r", encoding="utf-8") as f:
                        state_data = json.load(f)
                        if "cookies" in state_data:
                            ctx.add_cookies(state_data["cookies"])
                except Exception:
                    pass
            ctx.add_init_script("""
                // Prevent websites from opening separate popup windows with custom dimensions
                const _origOpen = window.open;
                window.open = function(url, target, features) {
                    return _origOpen.call(this, url, target || '_blank');
                };
            """)
            return ctx

        context = open_browser_context()
        page = context.pages[0] if context.pages else context.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(page)

        streamer = BrowserStreamer(stage_name="Хабр Карьера")
        _attach_streamer_if_needed(streamer, page, context)

        def get_valid_page():
            nonlocal context, page
            page = ensure_active_page(context, page)
            if page:
                _attach_streamer_if_needed(streamer, page, context)
                return page
            # Контекст/браузер мертвы (например, Chrome был убит извне) — полный reset и реланч.
            print("[BROWSER RESET] Сессия Хабр недоступна — восстанавливаю браузер...")
            try:
                cleanup_stale_singleton_lock(HABR_USER_DATA_DIR)
                hard_reset_browser_session(context, HABR_USER_DATA_DIR)
                context = open_browser_context()
                page = context.pages[0] if context.pages else context.new_page()
                Stealth(iframe_content_window=False).apply_stealth_sync(page)
                _attach_streamer_if_needed(streamer, page, context)
                return page
            except Exception as e_rec:
                print(f"Не удалось восстановить сессию Хабр: {e_rec}")
                return None

        checked_habr_auth = False

        for query in queries:
            page = get_valid_page()
            print(f"\n Поиск вакансий на Хабре по запросу: '{query}'")
            consecutive_history_pages = 0
            stop_query_due_to_period = False

            for page_idx in range(1, 30):
                if stop_query_due_to_period:
                    break

                page = get_valid_page()

                search_url = build_habr_search_url(query, page_num=page_idx)
                print(f"\n [Хабр | '{query}'] Страница {page_idx}...")
                print(f"URL: {search_url}")

                nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
                    get_valid_page,
                    search_url,
                    max_attempts=3,
                    timeout_ms=HABR_NAV_TIMEOUT_MS,
                    wait_until="commit",
                    wait_selector=HABR_SEARCH_READY_SELECTOR,
                    hydration_timeout_sec=HABR_HYDRATION_TIMEOUT_SEC,
                    min_text_len=50,
                    label="страницы поиска Хабр",
                )
                if not nav_ok or not page:
                    print(f"Ошибка загрузки страницы: {nav_reason}")
                    page = get_valid_page()
                    break
                page.wait_for_timeout(1500)

                if not checked_habr_auth:
                    checked_habr_auth = True
                    try:
                        from auth.auth_verifier import check_habr_structure, AuthState
                        habr_auth = check_habr_structure(page)
                        if habr_auth and habr_auth.status == AuthState.LOGIN_REQUIRED:
                            print("[AUTH_REQUIRED] habr")
                            print("[Хабр Карьера] Вы не авторизованы — нажмите кнопку «Логин» рядом с этапом.")
                            try:
                                context.close()
                            except Exception:
                                pass
                            sys.exit(3)
                    except SystemExit:
                        raise
                    except Exception:
                        pass

                vacancy_links = []
                seen_on_page = set()
                already_in_hist_count = 0
                old_streak = 0

                cards = page.query_selector_all('.vacancy-card')
                if cards:
                    for card in cards:
                        v_id = card.get_attribute("data-vacancy-id")
                        title_el = card.query_selector('.vacancy-card__title-link, .vacancy-card__title a')
                        title = title_el.inner_text().strip() if title_el else ""
                        if not title:
                            backdrop = card.query_selector('.vacancy-card__backdrop-link')
                            if backdrop:
                                title = (backdrop.get_attribute("aria-label") or "").strip()

                        href = title_el.get_attribute("href") if title_el else (f"/vacancies/{v_id}" if v_id else None)
                        if not href and not v_id:
                            continue

                        match = re.search(r'/vacancies/(\d+)', href or "")
                        vacancy_id = match.group(1) if match else v_id
                        if not vacancy_id:
                            continue

                        clean_url = f"https://career.habr.com/vacancies/{vacancy_id}"
                        if clean_url in seen_on_page:
                            continue
                        seen_on_page.add(clean_url)

                        company_el = card.query_selector('.vacancy-card__company a')
                        company_name = company_el.inner_text().strip() if company_el else ""

                        time_el = card.query_selector('time')
                        if time_el and max_days:
                            dt_raw = time_el.get_attribute("datetime")
                            if dt_raw:
                                try:
                                    pub_dt = datetime.fromisoformat(dt_raw)
                                    diff_days = (datetime.now(pub_dt.tzinfo) - pub_dt).total_seconds() / 86400.0
                                    if diff_days > max_days:
                                        old_streak += 1
                                        if old_streak >= 2:
                                            print(f"Граница периода ({max_days} дн.): '{title}' от {pub_dt.strftime('%d.%m.%Y')} ({diff_days:.1f} дн.). Завершаем '{query}'.")
                                            stop_query_due_to_period = True
                                            break
                                        continue
                                    old_streak = 0
                                except Exception:
                                    pass

                        if clean_url in applied_urls:
                            already_in_hist_count += 1
                        else:
                            if not title:
                                title = f"Вакансия #{vacancy_id}"
                            vacancy_links.append({"title": title, "url": clean_url, "company": company_name})

                if not cards:
                    links_elements = page.query_selector_all('a.vacancy-card__title-link, .vacancy-card__title a')
                    if not links_elements:
                        links_elements = page.query_selector_all('a[href*="/vacancies/"]')
                    for el in links_elements:
                        href = el.get_attribute("href") or ""
                        match = re.search(r'/vacancies/(\d+)', href)
                        if not match:
                            continue
                        clean_url = f"https://career.habr.com/vacancies/{match.group(1)}"
                        if clean_url in seen_on_page:
                            continue
                        seen_on_page.add(clean_url)
                        title = el.inner_text().strip() or (el.get_attribute("aria-label") or "").strip()
                        if clean_url in applied_urls:
                            already_in_hist_count += 1
                        elif title:
                            vacancy_links.append({"title": title, "url": clean_url, "company": ""})

                total_on_page = len(seen_on_page)
                print(f"Всего вакансий на странице {page_idx}: {total_on_page} (новых для отклика: {len(vacancy_links)}, уже в истории: {already_in_hist_count})")

                if total_on_page == 0:
                    print(f"Вакансий на странице {page_idx} не найдено. Поиск по запросу '{query}' завершен.")
                    break

                if len(vacancy_links) == 0:
                    if total_on_page > 0:
                        print(f"Все {total_on_page} вакансий на странице {page_idx} уже были обработаны ранее в вашей истории.")
                    consecutive_history_pages += 1
                    if consecutive_history_pages >= 3 or stop_query_due_to_period:
                        print(f"Свежие вакансии по запросу '{query}' на Хабре проверены.")
                        break
                    else:
                        print(f"Страница {page_idx} уже в истории. Проверяем страницу {page_idx + 1}...")
                        continue
                else:
                    consecutive_history_pages = 0

                for idx, item in enumerate(vacancy_links, start=1):
                    page = get_valid_page()
                    print("\n" + "-" * 70)
                    print(f"[{applications_count + 1}] Вакансия: {item['title']}")
                    print(f"Ссылка: {item['url']}")
                    update_stream(action=f"Открытие: {item['title'][:40]}", url=item["url"], title=item["title"])

                    try:
                        vac_ok, page, vac_reason = browser_resilience.navigate_and_verify(
                            get_valid_page,
                            item["url"],
                            max_attempts=3,
                            timeout_ms=HABR_NAV_TIMEOUT_MS,
                            wait_until="commit",
                            wait_selector=HABR_VACANCY_READY_SELECTOR,
                            hydration_timeout_sec=HABR_HYDRATION_TIMEOUT_SEC,
                            min_text_len=50,
                            label="вакансии Хабр",
                        )
                        if not vac_ok or not page:
                            print(f"Ошибка загрузки вакансии {item['url']}: {vac_reason}")
                            page = get_valid_page()
                            continue
                        page.wait_for_timeout(1500)

                        active_model = cfg.get("model_name", "qwen/qwen3.5-9b")
                        apply_btn, apply_type, sel_reason = neural_select_job_apply_button(
                            page=page,
                            llm_client=llm_client,
                            model_name=active_model
                        )

                        if apply_type == "already_applied":
                            print(f" Нейросеть подтвердила, что вы уже откликались на эту вакансию ({sel_reason}). Сохраняем в историю и пропускаем.")
                            applied_urls.add(item["url"])
                            log_application(
                                platform="Хабр Карьера",
                                title=item["title"],
                                company=extract_habr_company(page),
                                url=item["url"],
                                score=8,
                                status="УЖЕ_ОТКЛИКНУЛИСЬ",
                                reason=sel_reason
                            )
                            continue

                        if apply_type == "none" or not apply_btn:
                            print(f"Вакансия закрыта / нет кнопки отклика ({sel_reason}). Сохраняем и пропускаем.")
                            applied_urls.add(item["url"])
                            log_application(
                                platform="Хабр Карьера",
                                title=item["title"],
                                company=extract_habr_company(page) or item.get("company", ""),
                                url=item["url"],
                                score=0,
                                status="ПРОПУЩЕНО (закрыта)",
                                reason=sel_reason
                            )
                            continue

                        company = extract_habr_company(page)
                        if not company or company == "IT-компания":
                            company = item.get("company") or company
                        desc_el = page.query_selector('.style-ugc, .vacancy-description')
                        desc_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3500]

                        lang = detect_language(item["title"] + " " + desc_text)
                        chosen_letter = format_custom_cover_letter(
                            cover_letters.get(lang, cover_letters.get("ru", "")),
                            lang=lang,
                            vacancy_title=item.get("title", ""),
                        )
                        from core.llm import get_candidate_cv_path
                        pdf_path = get_candidate_cv_path(lang, cfg)
                        print(f"Компания: {company} | Язык: {'Английский' if lang == 'en' else 'Русский'}")

                        active_model = cfg.get("model_name", "qwen/qwen3.5-9b")
                        print(f"Оценка соответствия через {active_model}...")
                        analysis = analyze_vacancy(
                            client=llm_client,
                            model_name=active_model,
                            vacancy_title=item["title"],
                            company_name=company,
                            vacancy_text=desc_text,
                            resume_text=cfg.get("resume", "")
                        )

                        score = analysis.get("fit_score")
                        verdict = analysis.get("verdict", "")
                        stats = analysis.get("llm_stats", {})

                        if analysis.get("is_error") or score is None:
                            print(f"[Сбой нейросети] Вакансия '{item['title']}' не была проанализирована моделью: {verdict}")
                            print("Отбраковка без участия LLM запрещена — вакансия пропущена без записи в историю отказов. Повторные попытки и инцидент в реестре ошибок уже выполнены.")
                            continue

                        print(f"Оценка: {score}/10 | Вердикт: {verdict}")

                        if score >= min_fit_score:
                            print(f"Оценка {score} >= {min_fit_score}. Отправляем отклик...")
                            
                            ai_letter = analysis.get("cover_letter", "").strip()
                            if ai_letter and len(ai_letter) > 25:
                                chosen_letter = ensure_vacancy_in_cover_letter(ai_letter, item.get("title", ""), lang=lang)
                                print(f"[Нейро-письмо] Сгенерировано персональное письмо под вакансию")
                            else:
                                chosen_letter = ensure_vacancy_in_cover_letter(chosen_letter, item.get("title", ""), lang=lang)
                            
                            def _defer_habr_external(ext_target_url: str):
                                from ats import platform_router
                                return platform_router._enqueue_external_target_to_queue(
                                    target_url=ext_target_url,
                                    vac_url=item["url"],
                                    source="habr",
                                    title=item.get("title", ""),
                                    company=company,
                                    cover_letter=chosen_letter,
                                    pdf_path=pdf_path,
                                    score=score,
                                    lang=lang,
                                )

                            ok, habr_reason, habr_platform = submit_habr_application_on_page(
                                page=page,
                                vacancy_title=item.get("title", ""),
                                company=company,
                                chosen_letter=chosen_letter,
                                pdf_path=pdf_path,
                                lang=lang,
                                candidate_cfg=candidate_cfg,
                                qa_cfg=qa_cfg,
                                cfg=cfg,
                                llm_client=llm_client,
                                playwright_instance=p,
                                check_button_state=False,
                                defer_external_fn=_defer_habr_external,
                            )
                            page = get_valid_page()

                            if not ok and habr_platform == "Хабр Карьера":
                                try:
                                    from ats import platform_router
                                    ok, habr_reason = platform_router.rescue_with_universal_react(
                                        page=page,
                                        platform_key="habr",
                                        target_url=item["url"],
                                        failure_reason=habr_reason,
                                        cfg=cfg,
                                        candidate_cfg=candidate_cfg,
                                        qa_cfg=qa_cfg,
                                        vacancy_title=item.get("title", ""),
                                        company=company,
                                        cover_letter=chosen_letter,
                                        pdf_path=pdf_path,
                                        lang=lang,
                                    )
                                except Exception:
                                    pass

                            if habr_platform == "deferred_external" and ok:
                                print(f"[Хабр -> Отложенные] {habr_reason}")
                                applied_urls.add(item["url"])
                            elif ok:
                                print(f"ОТКЛИК НА {habr_platform.upper()} УСПЕШНО ОТПРАВЛЕН! ({habr_reason})")
                                log_application(
                                    platform=habr_platform,
                                    title=item["title"],
                                    company=company,
                                    url=item["url"],
                                    score=score,
                                    lang=lang,
                                    status="УСПЕШНО ОТПРАВЛЕНО",
                                    reason=f"Внешний ATS: {habr_reason}" if habr_platform == "Хабр Карьера (ATS)" else habr_reason,
                                    verdict=verdict,
                                    cover_letter=chosen_letter if habr_platform == "Хабр Карьера" else None
                                )
                                applied_urls.add(item["url"])
                                applications_count += 1
                            elif habr_platform == "skipped_auth":
                                print(f"Пропущено для ручного отклика (нужна регистрация/авторизация): {habr_reason}")
                                applied_urls.add(item["url"])
                                log_application(
                                    platform="Хабр Карьера (ATS)",
                                    title=item["title"],
                                    company=company,
                                    url=item["url"],
                                    score=score,
                                    lang=lang,
                                    status="ПРОПУЩЕНО (Регистрация)",
                                    reason=habr_reason,
                                    verdict=verdict,
                                    cover_letter=chosen_letter,
                                )
                            else:
                                print(f"Не удалось откликнуться ({habr_platform}): {habr_reason}")
                                applied_urls.add(item["url"])
                                log_application(
                                    platform=habr_platform,
                                    title=item["title"],
                                    company=company,
                                    url=item["url"],
                                    score=score,
                                    lang=lang,
                                    status="НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                    reason=habr_reason,
                                    verdict=verdict
                                )

                        else:
                            print(f" Оценка {score}/10 < порога {min_fit_score}. Пропускаем (не подходит).")
                            applied_urls.add(item["url"])
                            log_application(
                                platform="Хабр Карьера",
                                title=item["title"],
                                company=company,
                                url=item["url"],
                                score=score,
                                lang=lang,
                                status="ПРОПУЩЕНО (не подходит)",
                                reason=verdict,
                                verdict=verdict
                            )

                    except Exception as e:
                        print(f"Ошибка при обработке вакансии: {e}")
                        continue
                    finally:
                        is_dry = load_config().get("dry_run", False)
                        if not is_dry:
                            for tab in list(context.pages):
                                if tab != page and not tab.is_closed():
                                    try:
                                        tab.close()
                                    except Exception:
                                        pass
                        else:
                            print("[DRY RUN] Вкладки сохранены открытыми для вашего анализа.")

        print("\n" + "=" * 70)
        if applications_count > 0:
            print(f"Завершено! Успешно отправлено новых откликов на Хабре: {applications_count}")
        else:
            print(f"Все доступные вакансии по вашим поисковым запросам на Хабр Карьере уже были обработаны ранее в истории. Новых откликов: 0")
        print("База данных: job_agent.db")
        print("=" * 70)
        if load_config().get("dry_run", False) and "--headless" not in sys.argv:
            print("\n" + "" * 25)
            print("[DRY RUN] Браузер и вкладки сохранены для проверки!")
            print("Нажмите [Enter] для закрытия браузера...")
            print("" * 25 + "\n")
            try:
                input("Нажмите [Enter] для закрытия браузера...")
            except (EOFError, KeyboardInterrupt):
                pass
        try:
            streamer.stop()
        except Exception:
            pass
        context.close()

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
