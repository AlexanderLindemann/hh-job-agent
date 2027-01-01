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
from datetime import datetime, timezone
from typing import Optional
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from core.llm import get_llm_client, analyze_vacancy, answer_screening_question, format_custom_cover_letter, ensure_vacancy_in_cover_letter
from core.logger import log_application
from ats.ats_handler import apply_to_external_site
from ats.captcha_solver import check_and_solve_captcha, is_any_captcha_on_page
from ats.vision_inspector import audit_submission_visual_proof
from ats.form_auditor import neural_select_job_apply_button
from auth.auth_verifier import check_getmatch_structure, AuthState
from core.browser_streamer import BrowserStreamer, update_stream
from core.browser_resilience import launch_persistent_context_prefer_system_chrome
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
GETMATCH_USER_DATA_DIR = os.path.abspath("./getmatch_browser_data")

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

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.exists(lock_file) or os.path.islink(lock_file):
        try:
            os.remove(lock_file)
        except Exception:
            pass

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


def parse_period_max_days(period: Optional[str]) -> Optional[float]:
    """Преобразует параметр --period в число дней или None (без ограничения)."""
    if period is None:
        return None
    p_str = str(period).lower().strip()
    if not p_str or p_str in ("all", "inf", "infinite", "0", "none"):
        return None
    if p_str == "24h":
        return 1.0
    try:
        val = float(p_str)
        return val if val > 0 else None
    except ValueError:
        return None


def map_getmatch_period_to_pa(period: Optional[str]) -> str:
    """Сопоставляет значение --period с query-параметром pa= на getmatch.ru."""
    if period is None:
        return "all"
    p_str = str(period).lower().strip()
    if not p_str or p_str in ("all", "inf", "infinite", "0", "none"):
        return "all"
    if p_str in ("1", "24h"):
        return "1d"
    if p_str in ("2", "3"):
        return "3d"
    if p_str == "7":
        return "7d"
    if p_str in ("14", "21", "30"):
        return "30d"
    max_days = parse_period_max_days(p_str)
    if max_days is None:
        return "all"
    if max_days <= 1:
        return "1d"
    if max_days <= 3:
        return "3d"
    if max_days <= 7:
        return "7d"
    if max_days <= 30:
        return "30d"
    return "all"


GETMATCH_KNOWN_SPECS = [
    "java_scala",
    "python",
    "golang",
    "c_plus_plus",
    "csharp",
    "php",
    "ruby",
    "frontend",
    "fullstack",
    "mobile",
    "gamedev",
    "machine_learning",
    "data_engineering",
    "devops",
    "qa",
    "security",
    "analytics",
    "product",
    "project",
    "design",
]


def resolve_getmatch_specs(cfg: dict, llm_client=None, model_name: str = "") -> list[str]:
    """
    Определяет подходящие специализации GetMatch строго под резюме и профиль текущего кандидата:
    1) Если в config.json задан getmatch.specs — использует его.
    2) Иначе семантически подбирает 1-3 подходящих слага из GETMATCH_KNOWN_SPECS через LLM.
    """
    gm_cfg = cfg.get("getmatch") if isinstance(cfg.get("getmatch"), dict) else {}
    explicit = [str(s).strip() for s in (gm_cfg.get("specs") or []) if str(s).strip()]
    if explicit:
        return explicit

    cand = cfg.get("candidate") if isinstance(cfg.get("candidate"), dict) else {}
    titles = cfg.get("resume_titles") if isinstance(cfg.get("resume_titles"), dict) else {}
    queries = [str(q).strip() for q in (cfg.get("search_queries") or []) if str(q).strip()]
    profile_summary = "\n".join(
        p for p in [
            f"Должность: {cand.get('title') or titles.get('ru') or titles.get('en') or ''}",
            f"Поисковые запросы: {', '.join(queries)}" if queries else "",
            f"Резюме: {str(cfg.get('resume_structured_ru') or cfg.get('resume_structured_en') or cfg.get('resume') or '')[:1200]}",
        ] if p.strip()
    )
    if llm_client and model_name and profile_summary.strip():
        try:
            from core.llm import safe_chat_completion, parse_general_json
            resp = safe_chat_completion(
                llm_client,
                model=model_name,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Выбери 1-3 наиболее подходящих раздела getmatch.ru строго из разрешённого списка "
                            "под профиль кандидата. Отвечай строго валидным JSON: {\"specs\": [\"...\"]}."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Разрешённые разделы getmatch.ru: {', '.join(GETMATCH_KNOWN_SPECS)}\n\n"
                            f"Профиль кандидата:\n{profile_summary}\n\n"
                            "Верни JSON с 1-3 наиболее релевантными разделами."
                        ),
                    },
                ],
                temperature=0.05,
                max_tokens=200,
                task_name="getmatch_spec_selection",
            )
            raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
            parsed = parse_general_json(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("specs"), list):
                picked = [str(s).strip() for s in parsed["specs"] if str(s).strip() in GETMATCH_KNOWN_SPECS]
                if picked:
                    return list(dict.fromkeys(picked))[:3]
        except Exception as e_spec:
            print(f"[GetMatch] Не удалось подобрать разделы через LLM: {e_spec}")

    return ["backend"]


def build_getmatch_search_url(spec: str, page_num: int = 1, period: Optional[str] = "7") -> str:
    """Формирует URL поисковой выдачи GetMatch с учётом фильтра периода pa=."""
    pa = map_getmatch_period_to_pa(period)
    return f"https://getmatch.ru/vacancies/{spec}?p={page_num}&sa=any&pa={pa}&sp={spec}"


def is_offer_within_period(
    published_at_raw: Optional[str],
    max_days: Optional[float],
    now_dt: Optional[datetime] = None,
) -> tuple[bool, Optional[float]]:
    """
    Проверяет, укладывается ли дата публикации (ISO UTC) в окно max_days.
    Если max_days не задан или дата отсутствует/не распарсилась, возвращает True (не отбрасываем вслепую).
    """
    if max_days is None or not published_at_raw:
        return True, None
    try:
        norm = str(published_at_raw).strip().replace("Z", "+00:00")
        pub_dt = datetime.fromisoformat(norm)
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        ref_now = now_dt or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        diff_days = (ref_now.astimezone(pub_dt.tzinfo) - pub_dt).total_seconds() / 86400.0
        return diff_days <= max_days, diff_days
    except Exception:
        return True, None


def extract_vacancy_published_at(page) -> Optional[str]:
    """Извлекает дату публикации (datePosted / published_at) со страницы вакансии GetMatch."""
    try:
        return page.evaluate("""() => {
            const scripts = document.querySelectorAll('script[type="application/ld+json"]');
            for (const s of scripts) {
                try {
                    const data = JSON.parse(s.textContent || '{}');
                    if (data && data.datePosted) return String(data.datePosted);
                } catch (e) {}
            }
            const html = document.documentElement ? document.documentElement.innerHTML : '';
            const m = html.match(/"published_at"\\s*:\\s*"([^"]+)"/) || html.match(/"datePosted"\\s*:\\s*"([^"]+)"/);
            return m ? m[1] : null;
        }""")
    except Exception:
        return None


def _is_url_seen(url: str, applied_urls: set) -> bool:
    if not url:
        return False
    return url in applied_urls or db.canonical_url(url) in applied_urls


def _mark_url_seen(url: str, applied_urls: set) -> None:
    if not url:
        return
    applied_urls.add(url)
    canon = db.canonical_url(url)
    if canon:
        applied_urls.add(canon)


def collect_getmatch_page_vacancies(
    page,
    search_url: str,
    spec: str,
    page_num: int,
    applied_urls: set,
    max_days: Optional[float],
    api_wait_timeout_s: float = 4.0,
) -> dict:
    """
    Загружает страницу выдачи GetMatch, перехватывая ответ /api/offers для точного учёта
    даты публикации и пагинации, с безопасным DOM-фолбэком по числовым ID вакансий.
    """
    captured_api = {}

    def _on_response(resp):
        try:
            u = resp.url or ""
            if "/api/offers" not in u or resp.status != 200:
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            if qs.get("sp", [None])[0] != spec:
                return
            p_param = qs.get("p", [None])[0]
            if p_param is not None and str(p_param) != str(page_num):
                return
            data = resp.json()
            if isinstance(data, dict) and "offers" in data:
                captured_api["data"] = data
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        page.goto(search_url, wait_until="domcontentloaded")
        deadline = time.monotonic() + max(0.0, api_wait_timeout_s)
        while "data" not in captured_api and time.monotonic() < deadline:
            page.wait_for_timeout(250)
        if api_wait_timeout_s > 0:
            page.wait_for_timeout(500)
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    vacancy_links = []
    seen_on_page = set()
    skipped_old = 0
    in_period_count = 0

    api_data = captured_api.get("data")
    if isinstance(api_data, dict):
        offers = api_data.get("offers") or []
        meta = api_data.get("meta") or {}
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            raw_url = offer.get("url") or (f"/vacancies/{offer.get('id')}" if offer.get("id") else "")
            if not raw_url:
                continue
            clean_path = raw_url.split("?")[0]
            clean_url = f"https://getmatch.ru{clean_path}" if clean_path.startswith("/") else clean_path
            canon = db.canonical_url(clean_url)
            if canon in seen_on_page:
                continue
            seen_on_page.add(canon)

            pub_raw = offer.get("published_at")
            within_period, diff_days = is_offer_within_period(pub_raw, max_days)
            if not within_period:
                skipped_old += 1
                continue

            in_period_count += 1
            if not _is_url_seen(clean_url, applied_urls):
                title = (offer.get("position") or "Developer").strip()
                vacancy_links.append({
                    "title": title,
                    "url": clean_url,
                    "published_at": pub_raw,
                    "age_days": diff_days,
                })

        total_offers = len(seen_on_page)
        meta_total = meta.get("total")
        meta_offset = meta.get("offset", (page_num - 1) * 20)
        meta_limit = meta.get("limit", 20)
        has_more = bool(offers)
        if meta_total is not None and (meta_offset + meta_limit) >= meta_total:
            has_more = False
        if max_days is not None and offers and in_period_count == 0:
            has_more = False

        return {
            "source": "api",
            "total_on_page": total_offers,
            "in_period_count": in_period_count,
            "skipped_old": skipped_old,
            "vacancy_links": vacancy_links,
            "has_more_pages": has_more,
        }

    links_elements = page.query_selector_all('a[href*="/vacancies/"]')
    for el in links_elements:
        href = el.get_attribute("href") or ""
        if "__seo" in href or f"/vacancies/{spec}" in href:
            continue
        if not re.search(r'/vacancies/\d+', href):
            continue
        title = el.inner_text().strip()
        clean_path = href.split("?")[0]
        clean_url = f"https://getmatch.ru{clean_path}" if clean_path.startswith("/") else clean_path
        canon = db.canonical_url(clean_url)
        if canon in seen_on_page:
            continue
        seen_on_page.add(canon)
        if not _is_url_seen(clean_url, applied_urls):
            vacancy_links.append({
                "title": title or "Developer",
                "url": clean_url,
                "published_at": None,
                "age_days": None,
            })

    total_offers = len(seen_on_page)
    return {
        "source": "dom",
        "total_on_page": total_offers,
        "in_period_count": total_offers,
        "skipped_old": 0,
        "vacancy_links": vacancy_links,
        "has_more_pages": total_offers > 0,
    }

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
            from core.llm import get_candidate_cv_path
            pdf_path = get_candidate_cv_path(lang)
            if pdf_path and os.path.exists(pdf_path):
                file_input.set_input_files(pdf_path)
                print(f"Прикреплен PDF резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(800)
    except Exception as e:
        print(f"Ошибка прикрепления файла: {e}")


def submit_getmatch_application_on_page(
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
    apply_btn=None,
    external_apply_fn=None,
    defer_external_fn=None
) -> tuple[bool, str, str]:
    """
    Универсальный обработчик отклика на открытой странице вакансии GetMatch.
    Возвращает (success: bool, reason: str, platform_tag: str),
    где platform_tag: 'already_applied' | 'closed' | 'deferred_external' | 'GetMatch' | 'GetMatch (ATS)'.
    """
    chosen_letter = ensure_vacancy_in_cover_letter(chosen_letter, vacancy_title, lang=lang)
    context = page.context
    active_model = cfg.get("model_name", "qwen/qwen3.5-9b")

    if not apply_btn or not apply_btn.is_visible():
        selected_btn, apply_type, sel_reason = neural_select_job_apply_button(
            page=page,
            llm_client=llm_client,
            model_name=active_model
        )
        if apply_type == "already_applied":
            return True, f"Вы уже откликались ранее ({sel_reason})", "already_applied"
        if apply_type == "none" or not selected_btn:
            selected_btn = (
                page.query_selector('button:has-text("Откликнуться")')
                or page.query_selector('a:has-text("Откликнуться")')
                or page.query_selector('button:has-text("Подать резюме")')
                or page.query_selector('a:has-text("Подать резюме")')
            )
            if not selected_btn:
                return False, f"Кнопка 'Откликнуться' отсутствует или вакансия закрыта ({sel_reason})", "closed"
        apply_btn = selected_btn

    initial_pages = set(context.pages)
    target_page = page
    is_external = False

    try:
        with context.expect_page(timeout=4000) as new_page_info:
            apply_btn.click()
        target_page = new_page_info.value
        is_external = True
        target_page.wait_for_load_state("domcontentloaded")
        print(f"Открылся сторонний сайт работодателя: {target_page.url}")
    except Exception:
        new_pages = [tab for tab in context.pages if tab not in initial_pages and not tab.is_closed()]
        if new_pages:
            target_page = new_pages[-1]
            is_external = True
            target_page.wait_for_load_state("domcontentloaded")
            print(f"Открылся сторонний сайт работодателя (через context.pages): {target_page.url}")
        else:
            page.wait_for_timeout(2000)
            if "getmatch.ru" not in (page.url or "").lower():
                target_page = page
                is_external = True
                print(f"Произошел редирект на сторонний сайт: {page.url}")

    if is_external:
        ext_url = target_page.url
        if defer_external_fn is not None:
            if target_page != page:
                try:
                    if not target_page.is_closed():
                        target_page.close()
                except Exception:
                    pass
            ok_def, def_reason = defer_external_fn(ext_url)
            return ok_def, def_reason, "deferred_external"

        print("Заполняем форму на стороннем сайте работодателя...")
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
        success, ats_reason = ext_runner(**ext_kwargs)
        is_dry = load_config().get("dry_run", False)
        if target_page != page and not is_dry:
            try:
                if not target_page.is_closed():
                    target_page.close()
            except Exception:
                pass
        if not success and ext_meta.get("status") == "skipped_auth":
            return False, ats_reason, "skipped_auth"
        return success, ats_reason, "GetMatch (ATS)"

    page.wait_for_timeout(1000)
    textarea = page.query_selector('textarea[name="cover_letter"], textarea[name="message"], textarea[placeholder*="письмо"], textarea')
    if textarea and textarea.is_visible():
        final_letter = chosen_letter
        q_el = page.query_selector('.b-apply-vacancy-info__comment-placeholder, p:has-text("Вопросы от рекрутера") + div')
        q_text = q_el.inner_text().strip() if q_el else ""
        if q_text and len(q_text) > 5:
            print(f"Обнаружен вопрос рекрутера в форме отклика:\n   «{q_text}»")
            print(f"Формируем ответ на вопрос рекрутера через {active_model}...")
            from core.llm import load_qa_answers
            ans = answer_screening_question(
                client=llm_client,
                model_name=active_model,
                question_text=q_text,
                resume_text=cfg.get("resume", ""),
                qa_cfg=load_qa_answers(),
                vacancy_title=vacancy_title,
                company_name=company,
                lang=lang
            )
            if ans:
                final_letter = f"{ans}\n\n{chosen_letter}"
                print("Ответ на вопрос рекрутера интегрирован в сопроводительное письмо!")

        textarea.fill(final_letter)
        print("Сопроводительное письмо вставлено в модальное окно GetMatch!")
        page.wait_for_timeout(500)

    attach_resume_file(page, lang)

    submit_btn = (
        page.query_selector('button:has-text("Отправить отклик")')
        or page.query_selector('.modal button:has-text("Откликнуться")')
        or page.query_selector('.modal button:has-text("Отправить")')
        or page.query_selector('button[type="submit"]')
    )

    if submit_btn:
        submit_btn.click()
        page.wait_for_timeout(3000)

        v_model = cfg.get("vision_model", "qwen2.5-vl-7b-instruct")
        is_sub, proof_quote, audit_reason = audit_submission_visual_proof(
            page=page,
            client=llm_client,
            vision_model=v_model,
            text_model=cfg.get("model_name")
        )
        if is_sub:
            return True, f"Подтверждено нейросетью: {proof_quote}", "GetMatch"
        return False, audit_reason, "GetMatch"

    return False, "Не найдена кнопка подтверждения отправки в модальном окне", "GetMatch"

def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = db.get_all_vacancies()
    settled, failed = db.get_settled_and_failed_urls()
    queued_gm = db.get_queued_vac_urls(source="getmatch")
    if "--retry-failed" in sys.argv:
        applied_urls = set(settled) | queued_gm
    else:
        applied_urls = set(settled) | set(failed) | queued_gm

    min_fit_score = cfg.get("min_fit_score", 7)
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    getmatch_period = "7"
    if "--period" in sys.argv:
        try:
            p_idx = sys.argv.index("--period")
            getmatch_period = sys.argv[p_idx + 1]
        except Exception:
            pass
    else:
        for arg in sys.argv[1:]:
            if arg.startswith("--period="):
                getmatch_period = arg.split("=", 1)[1]
                break

    pa_filter = map_getmatch_period_to_pa(getmatch_period)
    max_days = parse_period_max_days(getmatch_period)

    print("=" * 70)
    print("Запуск агента поиска и откликов на GETMATCH.RU")
    print(f"Соискатель: {candidate_cfg.get('name') or candidate_cfg.get('name_en') or 'Соискатель'}")
    print(f"Поиск: Актуальные направления на платформе getmatch.ru (по профилю кандидата)")
    print(f"Период поиска: {getmatch_period} (фильтр GetMatch: pa={pa_filter})")
    print(f"Режим: Проход страниц с учётом фильтра периода и остановкой в конце выдачи")
    print(f"Внешние ATS: автоматическое заполнение форм и прикрепление резюме")
    print("=" * 70)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("GetMatch")

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    active_model = cfg.get("model_name", "qwen/qwen3.5-9b")
    applications_count = 0
    current_page = 1
    max_pages = 50

    cleanup_stale_singleton_lock(GETMATCH_USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    getmatch_auth_state = os.path.join(GETMATCH_USER_DATA_DIR, "auth_state.json")
    if not os.path.exists(getmatch_auth_state):
        getmatch_auth_state = os.path.abspath("./getmatch_auth_state.json")
    storage_state_arg = getmatch_auth_state if os.path.exists(getmatch_auth_state) else None

    with sync_playwright() as p:
        kwargs = {
            "user_data_dir": GETMATCH_USER_DATA_DIR,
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
        context = launch_persistent_context_prefer_system_chrome(p, **kwargs)
        if storage_state_arg and os.path.exists(storage_state_arg):
            try:
                with open(storage_state_arg, "r", encoding="utf-8") as f:
                    state_data = json.load(f)
                    if "cookies" in state_data:
                        context.add_cookies(state_data["cookies"])
            except Exception:
                pass
        context.add_init_script("""
            // Prevent websites from opening separate popup windows with custom dimensions
            const _origOpen = window.open;
            window.open = function(url, target, features) {
                return _origOpen.call(this, url, target || '_blank');
            };
        """)

        page = context.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(page)

        streamer = BrowserStreamer(stage_name="GetMatch")
        streamer.attach(page, context)

        print("Проверка авторизации на getmatch.ru...")
        try:
            page.goto("https://getmatch.ru", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            auth_res = check_getmatch_structure(page)
            if auth_res and auth_res.status == AuthState.LOGIN_REQUIRED:
                print("[AUTH_REQUIRED] getmatch")
                print("\n" + "" * 25)
                print("[GetMatch] ТРЕБУЕТСЯ АВТОРИЗАЦИЯ!")
                print("Сессия в getmatch_browser_data не авторизована.")
                print("Нажмите кнопку «Логин» рядом с этапом GetMatch или выполните: ./.venv/bin/python auth/getmatch_login.py")
                print("" * 25 + "\n")
                context.close()
                sys.exit(3)
            elif auth_res and auth_res.status == AuthState.LOGGED_IN:
                print("Авторизация на GetMatch подтверждена.")
        except Exception as e_auth:
            print(f"Предупреждение при проверке авторизации: {e_auth}")

        getmatch_specs = resolve_getmatch_specs(cfg, llm_client=llm_client, model_name=active_model)
        print(f"[GetMatch] Выбранные направления поиска: {', '.join(getmatch_specs)}")
        for spec in getmatch_specs:
            current_page = 1
            consecutive_history_pages = 0
            print(f"\n [GetMatch] Поиск вакансий по направлению: {spec}")
            while current_page <= max_pages:
                search_url = build_getmatch_search_url(spec, page_num=current_page, period=getmatch_period)
                print(f"\n [GetMatch | {spec}] Загрузка страницы {current_page}...")
                print(f"URL: {search_url}")

                page = ensure_active_page(context, page)
                if not page:
                    print("Не удалось восстановить активную страницу.")
                    break

                try:
                    page_data = collect_getmatch_page_vacancies(
                        page=page,
                        search_url=search_url,
                        spec=spec,
                        page_num=current_page,
                        applied_urls=applied_urls,
                        max_days=max_days,
                    )
                except Exception as e:
                    print(f"Ошибка загрузки страницы {current_page} ({spec}): {e}")
                    break

                vacancy_links = page_data["vacancy_links"]
                total_on_page = page_data["total_on_page"]
                skipped_old = page_data["skipped_old"]
                has_more_pages = page_data["has_more_pages"]

                old_info = f", старше {getmatch_period} дн.: {skipped_old}" if skipped_old else ""
                print(f"Всего вакансий на странице {current_page} ({spec}): {total_on_page} (новых: {len(vacancy_links)}{old_info})")
                if total_on_page == 0:
                    print(f"Вакансии в категории '{spec}' за период '{getmatch_period}' подошли к концу на странице {current_page}.")
                    break

                if len(vacancy_links) == 0:
                    if not has_more_pages:
                        print(f"Достигнут конец выдачи / граница периода '{getmatch_period}' для '{spec}' на странице {current_page}.")
                        break
                    consecutive_history_pages += 1
                    print(f"Все {total_on_page} вакансий на странице {current_page} уже в истории или вне периода ({consecutive_history_pages}/2).")
                    if consecutive_history_pages >= 2:
                        print(f"Свежие вакансии в категории '{spec}' проверены (2 страницы подряд без новых вакансий).")
                        break
                    current_page += 1
                    continue

                consecutive_history_pages = 0

                for idx, item in enumerate(vacancy_links, start=1):
                    print("\n" + "-" * 70)
                    print(f"[Стр. {current_page} | Вакансия {idx}/{len(vacancy_links)}] {item['title']}")
                    print(f"Ссылка: {item['url']}")
                    update_stream(action=f"Открытие: {item['title'][:40]}", url=item["url"], title=item["title"])

                    try:
                        page = ensure_active_page(context, page)
                        if not page:
                            print("Не удалось восстановить активную страницу.")
                            continue
                        page.goto(item["url"], wait_until="domcontentloaded")
                        page.wait_for_timeout(2000)

                        if max_days is not None and not item.get("published_at"):
                            page_pub_raw = extract_vacancy_published_at(page)
                            within_period, diff_days = is_offer_within_period(page_pub_raw, max_days)
                            if not within_period:
                                age_txt = f"{diff_days:.1f} дн. назад" if diff_days is not None else page_pub_raw
                                print(f"Вакансия опубликована {age_txt} (порог: {getmatch_period} дн.). Пропускаем.")
                                continue

                        apply_btn, apply_type, sel_reason = neural_select_job_apply_button(
                            page=page,
                            llm_client=llm_client,
                            model_name=active_model
                        )

                        if apply_type == "already_applied":
                            print(f" Нейросеть подтвердила, что вы уже откликались на эту вакансию ({sel_reason}). Сохраняем и пропускаем.")
                            _mark_url_seen(item["url"], applied_urls)
                            log_application(
                                platform="GetMatch",
                                title=item["title"],
                                company=extract_getmatch_company(page),
                                url=item["url"],
                                score=8,
                                status="УЖЕ_ОТКЛИКНУЛИСЬ",
                                reason=sel_reason
                            )
                            continue

                        if apply_type == "none" or not apply_btn:
                            print(f"Вакансия закрыта / нет кнопки отклика ({sel_reason}). Сохраняем и пропускаем.")
                            _mark_url_seen(item["url"], applied_urls)
                            log_application(
                                platform="GetMatch",
                                title=item["title"],
                                company=extract_getmatch_company(page),
                                url=item["url"],
                                score=0,
                                status="ПРОПУЩЕНО (закрыта)",
                                reason=sel_reason
                            )
                            continue

                        company = extract_getmatch_company(page)
                        desc_el = page.query_selector('.b-vacancy-description, .vacancy-description, main, body')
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
                            print(f"Оценка {score} >= {min_fit_score}. Начинаем отклик...")

                            ai_letter = analysis.get("cover_letter", "").strip()
                            if ai_letter and len(ai_letter) > 25:
                                chosen_letter = ensure_vacancy_in_cover_letter(ai_letter, item.get("title", ""), lang=lang)
                                print(f"[Нейро-письмо] Сгенерировано персональное письмо под вакансию")
                            else:
                                chosen_letter = ensure_vacancy_in_cover_letter(chosen_letter, item.get("title", ""), lang=lang)

                            def _defer_getmatch_external(ext_target_url: str):
                                from ats import platform_router
                                return platform_router._enqueue_external_target_to_queue(
                                    target_url=ext_target_url,
                                    vac_url=item["url"],
                                    source="getmatch",
                                    title=item.get("title", ""),
                                    company=company,
                                    cover_letter=chosen_letter,
                                    pdf_path=pdf_path,
                                    score=score,
                                    lang=lang,
                                )

                            ok, gm_reason, gm_platform = submit_getmatch_application_on_page(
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
                                apply_btn=apply_btn,
                                defer_external_fn=_defer_getmatch_external,
                            )
                            if not ok and gm_platform == "GetMatch":
                                try:
                                    from ats import platform_router
                                    ok, gm_reason = platform_router.rescue_with_universal_react(
                                        page=page,
                                        platform_key="getmatch",
                                        target_url=item["url"],
                                        failure_reason=gm_reason,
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
                            if gm_platform == "deferred_external" and ok:
                                print(f"[GetMatch -> Отложенные] {gm_reason}")
                                _mark_url_seen(item["url"], applied_urls)
                            elif ok:
                                print(f"ОТКЛИК НА {gm_platform.upper()} УСПЕШНО ОТПРАВЛЕН! ({gm_reason})")
                                log_application(gm_platform, item["title"], company, item["url"], score, lang, "УСПЕШНО ОТПРАВЛЕНО", gm_reason, verdict=verdict)
                                _mark_url_seen(item["url"], applied_urls)
                                applications_count += 1
                            elif gm_platform == "skipped_auth":
                                print(f"Пропущено для ручного отклика (нужна регистрация/авторизация): {gm_reason}")
                                _mark_url_seen(item["url"], applied_urls)
                                log_application("GetMatch (ATS)", item["title"], company, item["url"], score, lang, "ПРОПУЩЕНО (Регистрация)", gm_reason, verdict=verdict, cover_letter=chosen_letter)
                            else:
                                print(f"Не удалось отправить отклик ({gm_platform}): {gm_reason}")
                                _mark_url_seen(item["url"], applied_urls)
                                log_application(gm_platform, item["title"], company, item["url"], score, lang, "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ", gm_reason, verdict=verdict)

                            print("Пауза безопасности 8 секунд...")
                            time.sleep(8)

                        else:
                            print(f" Оценка {score} < {min_fit_score}. Пропускаем (не подходит).")
                            _mark_url_seen(item["url"], applied_urls)
                            log_application("GetMatch", item["title"], company, item["url"], score, lang, "ПРОПУЩЕНО (не подходит)", verdict, verdict=verdict)

                    except Exception as e:
                        err_msg = f"Ошибка обработки: {str(e)[:80]}"
                        print(f"{err_msg}")
                        comp = company if ('company' in locals() and company) else "Неизвестно"
                        sc = score if ('score' in locals() and score is not None) else 5
                        lg = lang if ('lang' in locals() and lang) else "ru"
                        log_application("GetMatch", item["title"], comp, item["url"], sc, lg, "ОШИБКА", err_msg)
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

                if not has_more_pages:
                    print(f"Обработана последняя доступная страница выдачи '{spec}' за период '{getmatch_period}'.")
                    break
                current_page += 1

        print("\n" + "=" * 70)
        print(f"Завершен поиск на GetMatch! Всего отправлено откликов: {applications_count}")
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
        context.close()

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
