#!/Users/aleksandrlindemann/Desktop/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import re
import html as _html
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, date
from typing import Optional
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from llm import get_llm_client, analyze_vacancy, answer_screening_question, llm_analyze_modal_action
from logger import log_application
from ats_handler import apply_to_external_site, dismiss_cookie_banners
from captcha_solver import check_and_solve_captcha
from telegram_sender import send_telegram_message
from email_sender import send_email_application
from browser_streamer import BrowserStreamer, update_stream, get_active_streamer
from vision_inspector import audit_submission_visual_proof
import browser_resilience
import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
HIRIFY_USER_DATA_DIR = os.path.abspath("./hirify_browser_data")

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
                Stealth().apply_stealth_sync(new_p)
            except Exception:
                pass
            return new_p
    except Exception as e:
        print(f"⚠️ [ensure_active_page] Ошибка восстановления страницы: {e}")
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

def detect_language(text):
    cyrillic = len(re.findall(r'[а-яА-ЯёЁ]', text))
    latin = len(re.findall(r'[a-zA-Z]', text))
    if latin > 0 and (cyrillic / (cyrillic + latin)) < 0.25:
        return "en"
    return "ru"

_RUS_MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5, "июн": 6,
    "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
}


def is_within_24_hours(
    time_str: str,
    period: str = "1",
    now_dt: Optional[datetime] = None,
) -> tuple[bool, str]:
    """
    Проверяет, опубликована ли вакансия в пределах заданного периода (в днях).
    Возвращает (is_valid, reason).
    """
    p_str = str(period).lower().strip()
    if p_str in ["all", "inf", "infinite", "none", "0", ""]:
        return True, "без ограничений по времени"

    try:
        max_days = float(p_str)
        if max_days <= 0:
            return True, "без ограничений по времени"
        max_hours = max_days * 24.0
    except Exception:
        max_days = 1.0
        max_hours = 24.0

    t = (time_str or "").lower().strip()
    if not t:
        return True, "дата не указана"

    if any(w in t for w in ["минут", "только что", "сегодня", "сейчас", "just now", "today", "minute"]):
        return True, "менее часа назад"

    m_hour = re.search(r'(?:(\d+)\s+)?(?:час|hours?|hrs?\b)', t)
    if m_hour and ("час" in t or "hour" in t or "hr" in t):
        hours = int(m_hour.group(1)) if m_hour.group(1) else 1
        if hours <= max_hours:
            return True, f"{hours} ч назад (<= {int(max_hours)}ч)"
        return False, f"{hours} ч назад (> {int(max_hours)}ч)"

    if "вчера" in t or "yesterday" in t:
        if max_hours >= 48:
            return True, "вчера (<= 48ч)"
        return False, "вчера (> 24ч)"

    m_day = re.search(r'(?:(\d+)\s+)?(?:день|дня|дней|days?\b)', t)
    if m_day:
        days = int(m_day.group(1)) if m_day.group(1) else 1
        if days <= max_days:
            return True, f"{days} дн. назад (<= {int(max_days)}д)"
        return False, f"{days} дн. назад (> {int(max_days)}д)"

    m_week = re.search(r'(?:(\d+)\s+)?(?:недел[юиь]?|нед\b|weeks?\b)', t)
    if m_week:
        weeks = int(m_week.group(1)) if m_week.group(1) else 1
        days = weeks * 7
        if days <= max_days:
            return True, f"{weeks} нед. ({days} дн. <= {int(max_days)}д)"
        return False, f"{weeks} нед. ({days} дн. > {int(max_days)}д)"

    m_month = re.search(r'(?:(\d+)\s+)?(?:месяц(?:а|ев)?|мес\b|months?\b)', t)
    if m_month:
        months = int(m_month.group(1)) if m_month.group(1) else 1
        days = months * 30
        if days <= max_days:
            return True, f"{months} мес. ({days} дн. <= {int(max_days)}д)"
        return False, f"{months} мес. ({days} дн. > {int(max_days)}д)"

    if any(w in t for w in ["год", "лет", "year"]):
        m_year = re.search(r'(\d+)\s+(?:год|лет|year)', t)
        years = int(m_year.group(1)) if m_year else 1
        days = years * 365
        if days <= max_days:
            return True, f"{years} г. ({days} дн. <= {int(max_days)}д)"
        return False, f"{years} г. ({days} дн. > {int(max_days)}д)"

    # Фолбэк для коротких дат формата '27 ноя' / '15 окт'
    m_date = re.search(r'\b(\d{1,2})\s+(янв|фев|мар|апр|май|мая|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*\b', t)
    if m_date:
        day_num = int(m_date.group(1))
        mon_num = _RUS_MONTHS.get(m_date.group(2)[:3])
        if mon_num:
            ref_today = (now_dt or datetime.now()).date()
            try:
                pub_d = date(ref_today.year, mon_num, day_num)
                if pub_d > ref_today:
                    pub_d = date(ref_today.year - 1, mon_num, day_num)
                diff_days = (ref_today - pub_d).days
                if diff_days <= max_days:
                    return True, f"{diff_days} дн. назад ({m_date.group(0)} <= {int(max_days)}д)"
                return False, f"{diff_days} дн. назад ({m_date.group(0)} > {int(max_days)}д)"
            except ValueError:
                pass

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

def extract_time_str_from_text(text: str) -> str:
    """Извлекает строку времени публикации из текста карточки вакансии Hirify."""
    if not text:
        return ""
    norm = text.replace('\n', ' | ')
    m = re.search(
        r'((?:\d+\s+)?(?:час\w*|минут\w*|день|дня|дней|недел[юиь]?|месяц\w*|год\w*|лет)\s+назад'
        r'|(?:\d+\s+)?(?:minute|hour|day|week|month|year)s?\s+ago'
        r'|вчера|сегодня|только что|yesterday|today|just now)',
        norm,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    m_date = re.search(
        r'\b\d{1,2}\s+(?:янв|фев|мар|апр|май|мая|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*\b',
        norm,
        re.IGNORECASE,
    )
    if m_date:
        return m_date.group(0).strip()
    return ""


def extract_time_str(card_element) -> str:
    """Извлекает строку времени публикации из карточки вакансии."""
    try:
        return extract_time_str_from_text(card_element.inner_text())
    except Exception:
        pass
    return ""


def _safe_fill_textarea(textarea_el, text: str) -> bool:
    """
    Безопасно заполняет textarea: сначала пробует Playwright .fill() с коротким таймаутом,
    а при перехвате кликов оверлеем (например, z-[52] Radix backdrop) заполняет через нативный setter + события.
    """
    if not textarea_el:
        return False
    try:
        textarea_el.scroll_into_view_if_needed(timeout=4000)
    except Exception:
        pass
    try:
        textarea_el.fill(text, timeout=5000)
        textarea_el.dispatch_event("input")
        textarea_el.dispatch_event("change")
        return True
    except Exception as e_fill:
        print(f"ℹ️ [Hirify Form] Стандартный fill заблокирован ({str(e_fill).splitlines()[0]}), применяем прямой JS-ввод...")
        try:
            textarea_el.evaluate(
                """(el, val) => {
                    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
                    if (setter) {
                        setter.call(el, val);
                    } else {
                        el.value = val;
                    }
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                text,
            )
            return True
        except Exception as e_js:
            print(f"⚠️ Ошибка при JS-заполнении поля мотивации: {e_js}")
            return False


def _safe_click_button(btn_el, timeout_ms: int = 5000) -> bool:
    """
    Безопасно нажимает кнопку без аварийных падений при перехвате pointer-events оверлеем.
    """
    if not btn_el:
        return False
    try:
        btn_el.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    try:
        btn_el.click(timeout=timeout_ms)
        return True
    except Exception as e_clk:
        print(f"ℹ️ [Hirify Form] Обычный клик перехвачен ({str(e_clk).splitlines()[0]}), пробуем JS-клик...")
        try:
            btn_el.evaluate("el => el.click()")
            return True
        except Exception as e_js:
            print(f"⚠️ Ошибка при клике по кнопке: {e_js}")
            return False


def _find_visible_apply_dialog(page):
    """Возвращает верхнее видимое модальное окно отклика (игнорируя скрытые/фоновые с data-aria-hidden)."""
    from ats_handler import find_visible_dialog
    return find_visible_dialog(page)

def normalize_tg_candidate(raw_val: str) -> str:
    """
    Валидирует и нормализует Telegram-контакт рекрутера.
    Возвращает '@username' или пустую строку (отсекает посты каналов вида t.me/ch/123,
    инвайты +..., ботов, поддержку и невалидные строки вроде '@Показать контакты').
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

    from ats_handler import is_valid_recruiter_telegram
    if not is_valid_recruiter_telegram(u):
        return ""
    return f"@{u}"

_SHORTENER_HOSTS = {
    "lnkd.in", "bit.ly", "t.co", "tinyurl.com", "clck.ru", "vk.cc",
    "goo.gl", "cutt.ly", "rb.gy", "rebrand.ly", "shorturl.at",
    "ow.ly", "buff.ly", "is.gd", "v.gd",
}
_KNOWN_FINAL_HOSTS = (
    "hh.ru", "hh.kz", "hh.by", "career.habr.com", "habr.com",
    "getmatch.ru", "t.me", "telegram.me",
)


def is_hirify_redirect_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return ("api.hirify.me" in low) or ("hirify.me" in low and "/go/" in low)


def _is_bad_or_authwall_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low or low == "about:blank":
        return True
    if low.startswith(("chrome-error://", "data:", "javascript:")):
        return True
    if any(marker in low for marker in (
        "linkedin.com/authwall",
        "linkedin.com/uas/login",
        "accounts.google.com",
        "/auth/login",
    )):
        return True
    return False


def _is_redirector_or_shortener_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low:
        return False
    if is_hirify_redirect_url(low) or "linkedin.com/redir/" in low:
        return True
    try:
        host = (urllib.parse.urlparse(low).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host in _SHORTENER_HOSTS
    except Exception:
        return False


def _is_known_final_platform_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if low.startswith(("tg://", "mailto:")):
        return True
    if "linkedin.com/redir/" in low:
        return False
    try:
        host = (urllib.parse.urlparse(low).hostname or "").lower()
    except Exception:
        return False
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        return not _is_bad_or_authwall_url(low)
    return any(host == d or host.endswith("." + d) for d in _KNOWN_FINAL_HOSTS)


def _unescape_extracted_url(raw: str) -> str:
    val = (raw or "").strip().strip("'\"")
    if not val:
        return ""
    val = val.replace("\\/", "/")
    val = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda m: chr(int(m.group(1), 16)),
        val,
    )
    val = re.sub(
        r"\\x([0-9a-fA-F]{2})",
        lambda m: chr(int(m.group(1), 16)),
        val,
    )
    return _html.unescape(val).strip()


def _normalize_candidate_redirect(candidate: str, base_url: str) -> str:
    cand = _unescape_extracted_url(candidate)
    if not cand:
        return ""
    low = cand.lower()
    if low.startswith(("tg://", "mailto:")):
        return cand
    if not low.startswith(("http://", "https://")):
        cand = urllib.parse.urljoin(base_url, cand)
    if not cand.lower().startswith(("http://", "https://", "tg://", "mailto:")):
        return ""
    if _is_bad_or_authwall_url(cand):
        return ""
    return cand


def _extract_redirect_target_from_html(html_text: str, base_url: str) -> str:
    """Извлекает URL перенаправления из meta-refresh, JS location или кнопки Continue на прокладке."""
    if not html_text:
        return ""

    # 1. <meta http-equiv="refresh" content="2;url=https://...">
    for meta_m in re.finditer(r"<meta\b[^>]*>", html_text, flags=re.IGNORECASE):
        tag = meta_m.group(0)
        if not re.search(r'http-equiv\s*=\s*["\']?refresh["\']?', tag, flags=re.IGNORECASE):
            continue
        content_m = re.search(r'content\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', tag, flags=re.IGNORECASE)
        if not content_m:
            continue
        content_val = next((g for g in content_m.groups() if g is not None), "")
        url_m = re.search(r"url\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s;\"']+))", content_val, flags=re.IGNORECASE)
        if url_m:
            raw_u = next((g for g in url_m.groups() if g is not None), "")
            norm = _normalize_candidate_redirect(raw_u, base_url)
            if norm and norm != base_url and "hirify.me/" not in norm.lower():
                return norm

    # 2. JS window.location.href / location.replace / location.assign в <script>
    for script_m in re.finditer(r"<script\b[^>]*>(.*?)</script>", html_text, flags=re.IGNORECASE | re.DOTALL):
        script_body = script_m.group(1) or ""
        for pat in (
            r'(?:window\.)?location(?:\.href)?\s*=\s*(?:"([^"]+)"|\'([^\']+)\')',
            r'(?:window\.)?location\.(?:replace|assign)\s*\(\s*(?:"([^"]+)"|\'([^\']+)\')\s*\)',
        ):
            jm = re.search(pat, script_body, flags=re.IGNORECASE)
            if jm:
                raw_u = next((g for g in jm.groups() if g is not None), "")
                norm = _normalize_candidate_redirect(raw_u, base_url)
                if norm and norm != base_url and "hirify.me/" not in norm.lower():
                    return norm

    # 3. Fallback <a href="..."> для страниц-прокладок редиректа
    head_low = html_text[:2500].lower()
    if is_hirify_redirect_url(base_url) or "redirecting" in head_low or "redirect didn't work" in head_low:
        for am in re.finditer(r'<a\b[^>]*href\s*=\s*(?:"([^"]+)"|\'([^\']+)\')', html_text, flags=re.IGNORECASE):
            raw_u = next((g for g in am.groups() if g is not None), "")
            norm = _normalize_candidate_redirect(raw_u, base_url)
            if norm and "hirify.me" not in norm.lower():
                return norm

    return ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_fetch_single_hop(context, url: str, timeout_ms: int = 8000):
    """Выполняет одиночный HTTP GET без авто-редиректов через context.request или urllib."""
    req_ctx = getattr(context, "request", None) if context is not None else None
    if req_ctx is not None and callable(getattr(req_ctx, "get", None)):
        resp = req_ctx.get(url, max_redirects=0, timeout=timeout_ms)
        status = getattr(resp, "status", None)
        if isinstance(status, int):
            headers = {str(k).lower(): str(v) for k, v in (getattr(resp, "headers", None) or {}).items()}
            body = ""
            if 200 <= status < 300:
                ctype = headers.get("content-type", "").lower()
                if not ctype or "html" in ctype or "text/" in ctype:
                    try:
                        body = resp.text()
                    except Exception:
                        body = ""
            return status, headers, body

    # Fallback на urllib (когда context=None или context — мок без реального APIRequestContext)
    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with opener.open(req, timeout=max(2.0, timeout_ms / 1000.0)) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            ctype = headers.get("content-type", "").lower()
            body = ""
            if 200 <= status < 300 and (not ctype or "html" in ctype or "text/" in ctype):
                raw_bytes = resp.read(262144)
                body = raw_bytes.decode("utf-8", errors="replace")
            return status, headers, body
    except urllib.error.HTTPError as e:
        headers = {str(k).lower(): str(v) for k, v in (e.headers.items() if e.headers else [])}
        return int(e.code), headers, ""


def _resolve_redirect_via_http(context, start_url: str, max_hops: int = 6) -> Optional[str]:
    """
    Быстро раскрывает 3xx / meta-refresh / JS-location прокладки без ожидания
    domcontentloaded тяжелой целевой страницы (например, LinkedIn).
    """
    cur_url = start_url
    visited = {start_url}

    for hop in range(max_hops):
        if cur_url != start_url and _is_known_final_platform_url(cur_url):
            return cur_url

        hop_timeout = 8000 if _is_redirector_or_shortener_url(cur_url) else 5000
        try:
            status, headers, body = _http_fetch_single_hop(context, cur_url, timeout_ms=hop_timeout)
        except Exception:
            break

        if status in (301, 302, 303, 307, 308):
            loc = (headers.get("location") or "").strip()
            if not loc:
                break
            next_url = _normalize_candidate_redirect(loc, cur_url)
            if not next_url or next_url in visited:
                break
            cur_url = next_url
            visited.add(cur_url)
            if cur_url.lower().startswith(("tg://", "mailto:")):
                return cur_url
            continue

        if 200 <= status < 300:
            next_url = _extract_redirect_target_from_html(body, cur_url)
            if next_url and next_url not in visited:
                cur_url = next_url
                visited.add(cur_url)
                if cur_url.lower().startswith(("tg://", "mailto:")):
                    return cur_url
                continue
            break

        break

    if cur_url != start_url and not _is_bad_or_authwall_url(cur_url) and not is_hirify_redirect_url(cur_url):
        return cur_url
    return None


def resolve_hirify_redirect_url(context, raw_url: str) -> str:
    """
    Раскрывает промежуточные ссылки-редиректы вида https://api.hirify.me/go/...
    до конечного валидного URL.
    Сначала быстро проходит цепочку 3xx / meta-refresh / JS-location по HTTP (не зависая на
    domcontentloaded медленных внешних сайтов вроде LinkedIn), при необходимости дожидается
    завершения динамических редиректов в фоновой вкладке Playwright.
    """
    if not raw_url:
        return raw_url
    raw_url = raw_url.strip()
    url_low = raw_url.lower()
    if "/go/" not in url_low and "api.hirify.me" not in url_low:
        return raw_url

    # 1. Быстрое HTTP/HTML-раскрытие (не ждёт загрузки тяжелых целевых страниц и не падает на их таймауте)
    http_resolved = _resolve_redirect_via_http(context, raw_url)
    if http_resolved and not _is_redirector_or_shortener_url(http_resolved):
        return http_resolved

    start_for_browser = http_resolved or raw_url
    if not context or not callable(getattr(context, "new_page", None)):
        return http_resolved or raw_url

    # 2. Фоновая вкладка Playwright для динамических JS-редиректов / Cloudflare / коротких ссылок
    r_page = None
    captured_urls = []
    html_extracted_urls = []
    goto_err = None

    def _record_url(candidate: str, bucket: list):
        u = (candidate or "").strip()
        if not u or _is_bad_or_authwall_url(u):
            return
        if u.lower().startswith(("http://", "https://", "tg://", "mailto:")):
            if not bucket or bucket[-1] != u:
                bucket.append(u)

    try:
        r_page = context.new_page()
        try:
            Stealth().apply_stealth_sync(r_page)
        except Exception:
            pass

        def _on_request(req):
            try:
                if req.is_navigation_request() and req.frame == r_page.main_frame:
                    _record_url(req.url, captured_urls)
            except Exception:
                pass

        def _on_framenavigated(frame):
            try:
                if frame == r_page.main_frame:
                    _record_url(frame.url, captured_urls)
            except Exception:
                pass

        def _on_response(resp):
            try:
                if resp.request.is_navigation_request() and resp.request.frame == r_page.main_frame:
                    ru = (resp.url or "").strip()
                    if is_hirify_redirect_url(ru) and 200 <= resp.status < 300:
                        ext = _extract_redirect_target_from_html(resp.text(), ru)
                        if ext:
                            _record_url(ext, html_extracted_urls)
            except Exception:
                pass

        if callable(getattr(r_page, "on", None)):
            try:
                r_page.on("request", _on_request)
                r_page.on("framenavigated", _on_framenavigated)
                r_page.on("response", _on_response)
            except Exception:
                pass

        try:
            r_page.goto(start_for_browser, wait_until="commit", timeout=15000)
        except Exception as e_goto:
            goto_err = e_goto

        # В фоне ждём завершения JS/meta-редиректов (до ~10с), не отбрасывая перехваченные URL при сбое цели
        settled_once = False
        for _ in range(20):
            try:
                if r_page.is_closed():
                    break
            except Exception:
                break

            cur = (getattr(r_page, "url", "") or "").strip()
            if cur and not _is_bad_or_authwall_url(cur):
                _record_url(cur, captured_urls)
                if not _is_redirector_or_shortener_url(cur) and "hirify.me/" not in cur.lower():
                    if settled_once:
                        return cur
                    settled_once = True
                    try:
                        r_page.wait_for_timeout(500)
                    except Exception:
                        return cur
                    continue

            # Проверяем <meta refresh> и fallback-ссылку прямо в DOM прокладки
            try:
                dom_link = r_page.evaluate("""() => {
                    const meta = document.querySelector('meta[http-equiv="refresh" i]');
                    if (meta) {
                        const c = meta.getAttribute('content') || '';
                        const m = c.match(/url\\s*=\\s*([^;\\s"']+)/i);
                        if (m && m[1]) return m[1];
                    }
                    const a = document.querySelector('a[href^="http"]:not([href*="hirify.me"]), a[href^="tg://"], a[href^="mailto:"]');
                    return a ? a.href : '';
                }""")
                if dom_link:
                    norm_dom = _normalize_candidate_redirect(str(dom_link), cur or start_for_browser)
                    if norm_dom:
                        _record_url(norm_dom, html_extracted_urls)
                        if not _is_redirector_or_shortener_url(norm_dom) and "hirify.me/" not in norm_dom.lower():
                            return norm_dom
            except Exception:
                pass

            # Если целевая ссылка уже перехвачена (например, до таймаута соединения с LinkedIn)
            for cand in reversed(captured_urls):
                if cand != raw_url and not _is_redirector_or_shortener_url(cand) and "hirify.me/" not in cand.lower():
                    if goto_err is not None:
                        return cand

            try:
                r_page.wait_for_timeout(500)
            except Exception:
                break

        for cand in reversed(captured_urls):
            if cand != raw_url and not _is_redirector_or_shortener_url(cand) and "hirify.me/" not in cand.lower():
                return cand
        for cand in reversed(html_extracted_urls):
            if cand != raw_url and not _is_redirector_or_shortener_url(cand) and "hirify.me/" not in cand.lower():
                return cand
        for cand in reversed(captured_urls):
            if cand != raw_url and not is_hirify_redirect_url(cand):
                return cand
        for cand in reversed(html_extracted_urls):
            if cand != raw_url and not is_hirify_redirect_url(cand):
                return cand

        if goto_err is not None:
            print(f"ℹ️ [Redirect Resolver] Не удалось раскрыть {raw_url}: {goto_err}")
        return http_resolved or raw_url
    except Exception as e:
        print(f"ℹ️ [Redirect Resolver] Не удалось раскрыть {raw_url}: {e}")
        return http_resolved or raw_url
    finally:
        if r_page:
            try:
                if not r_page.is_closed():
                    r_page.close()
            except Exception:
                pass

def route_and_dedupe_contacts(context, tg_list: list, email_list: list, url_list: list, candidate_cfg: dict = None) -> tuple[list, list, list]:
    """
    Раскрывает /go/ редиректы и раскладывает контакты строго по целевым каналам (Telegram / Email / ATS),
    исключая дубли, невалидные юзернеймы и запрещенный мессенджер MAX.
    """
    cand_emails = {"contact.lindemann@gmail.com", "idsmokedried@gmail.com"}
    cand_tgs = {"a_lindemann", "alexanderlindemann"}
    if candidate_cfg:
        ce = (candidate_cfg.get("email") or "").strip().lower()
        if ce:
            cand_emails.add(ce)
        ct = (candidate_cfg.get("telegram") or "").lstrip("@").strip().lower()
        if ct:
            cand_tgs.add(ct)

    clean_tgs = []
    seen_tgs = set()
    clean_emails = []
    seen_emails = set()
    clean_urls = []
    seen_urls = set()

    def add_tg(raw_tg: str):
        norm = normalize_tg_candidate(raw_tg)
        if not norm:
            return
        u_low = norm.lstrip("@").lower()
        if u_low in cand_tgs or u_low in seen_tgs:
            return
        seen_tgs.add(u_low)
        clean_tgs.append(norm)

    def add_email(raw_em: str):
        em = (raw_em or "").replace("mailto:", "").split("?")[0].strip().lower()
        if "@" not in em or "." not in em:
            return
        if em in cand_emails or em in seen_emails:
            return
        seen_emails.add(em)
        clean_emails.append(em)

    for tg in (tg_list or []):
        if isinstance(tg, str) and tg.lower().startswith("http") and ("/go/" in tg.lower() or "api.hirify.me" in tg.lower()):
            resolved = resolve_hirify_redirect_url(context, tg)
            if resolved and resolved != tg:
                print(f"🔀 [Redirect Resolver] {tg} -> {resolved}")
            url_list = list(url_list or []) + [resolved]
        else:
            add_tg(tg)

    for em in (email_list or []):
        add_email(em)

    for raw_u in (url_list or []):
        u = (raw_u or "").strip()
        if not u:
            continue
        if "/go/" in u.lower() or "api.hirify.me" in u.lower():
            resolved = resolve_hirify_redirect_url(context, u)
            if resolved and resolved != u:
                print(f"🔀 [Redirect Resolver] {u} -> {resolved}")
            u = resolved or u

        u_low = u.lower()
        if "max.ru" in u_low:
            continue
        if u_low.startswith("mailto:"):
            add_email(u)
            continue
        if any(w in u_low for w in ["t.me/", "telegram.me/", "tg://"]):
            add_tg(u)
            continue
        # Игнорируем нераскрывшиеся ссылки на сам hirify.me (кроме /go/ если сеть упала)
        if "hirify.me/" in u_low and "/go/" not in u_low:
            continue
        if u.startswith("http") and u not in seen_urls:
            seen_urls.add(u)
            clean_urls.append(u)

    return clean_tgs, clean_emails, clean_urls

def load_hirify_seen_urls(retry_failed: bool = False) -> set:
    """Возвращает все URL вакансий Hirify, уже сохранённые в истории или очереди отложенных сообщений."""
    settled, failed = db.get_settled_and_failed_urls()
    queued = db.get_queued_vac_urls("hirify")
    if retry_failed:
        return set(settled) | set(queued)
    return set(settled) | set(failed) | set(queued)


def run_hirify_agent():
    hirify_period = "1"
    if "--period" in sys.argv:
        try:
            p_idx = sys.argv.index("--period")
            hirify_period = sys.argv[p_idx + 1]
        except Exception:
            pass

    print("=" * 70)
    print(f"🚀 ЗАПУСК АГЕНТА ОТКЛИКОВ HIRIFY.ME (Java Developer, период: {hirify_period}, Бесплатные)")
    print("=" * 70)

    cfg = load_json(CONFIG_PATH)
    if "--dry-run" in sys.argv:
        cfg["dry_run"] = True
    qa_cfg = load_json(QA_PATH)
    applied_urls = load_hirify_seen_urls(retry_failed=("--retry-failed" in sys.argv))

    from check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Hirify.me")

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    resume_text = cfg.get("resume", "")
    candidate_cfg = cfg.get("candidate", {})

    cv_files = cfg.get("cv_files", {})
    default_pdf_ru = cv_files.get("ru", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf")
    default_pdf_en = cv_files.get("en", "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_en.pdf")

    processed_count = 0
    applied_count = 0
    skipped_count = 0
    pending_external_queue = []

    cleanup_stale_singleton_lock(HIRIFY_USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    with sync_playwright() as p:
        def open_browser_context():
            cleanup_stale_singleton_lock(HIRIFY_USER_DATA_DIR)
            hirify_auth_state = os.path.join(HIRIFY_USER_DATA_DIR, "auth_state.json")
            if not os.path.exists(hirify_auth_state):
                hirify_auth_state = os.path.abspath("./hirify_auth_state.json")
            storage_state_arg = hirify_auth_state if os.path.exists(hirify_auth_state) else None

            kwargs = {
                "user_data_dir": HIRIFY_USER_DATA_DIR,
                "headless": is_headless,
                "viewport": {"width": 1080, "height": 1920},
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                "chromium_sandbox": True,
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--test-type",
                    "--disable-blink-features=AutomationControlled",
                    "--start-maximized",
                    "--no-default-browser-check",
                    "--no-first-run",
                    "--disable-dev-shm-usage",
                    "--disable-gpu"
                ]
            }
            ctx = p.chromium.launch_persistent_context(**kwargs)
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
                // Prevent websites from closing the window/tab
                window.close = function() {
                    console.log('[Autopilot] Intercepted window.close() call');
                };
            """)
            return ctx

        context = open_browser_context()
        page = context.pages[0] if context.pages else context.new_page()
        Stealth().apply_stealth_sync(page)

        streamer = BrowserStreamer(stage_name="Hirify")
        streamer.attach(page, context)

        def get_valid_page():
            nonlocal context, page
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
                                page = tab
                                if streamer:
                                    streamer.attach(page, context)
                                return page
                        except Exception:
                            pass
                    page = context.new_page()
                    Stealth().apply_stealth_sync(page)
                    if streamer:
                        streamer.attach(page, context)
                    return page
            except Exception as e:
                print(f"⚠️ Сессия или контекст браузера недоступны: {e}")

            print("🔄 Автоматическое восстановление сессии браузера...")
            try:
                cleanup_stale_singleton_lock(HIRIFY_USER_DATA_DIR)
                context = open_browser_context()
                page = context.pages[0] if context.pages else context.new_page()
                Stealth().apply_stealth_sync(page)
                if streamer:
                    streamer.attach(page, context)
                return page
            except Exception as e_rec:
                print(f"⚠️ Не удалось восстановить сессию браузера: {e_rec}")
                return None

        queries = cfg.get("hirify", {}).get("search_queries") or cfg.get("search_queries", ["Java", "Kotlin"])
        if isinstance(queries, str):
            queries = [queries]
        print(f"🎯 Поисковые запросы на Hirify: {queries}")

        for query in queries:
            print(f"\n" + "=" * 60)
            print(f"🔍 [Hirify.me] Поиск по ключевому слову: {query}")
            print("=" * 60)
            page_num = 1
            stop_all_pages = False
            old_vacancies_streak = 0
            consecutive_history_pages = 0

            while not stop_all_pages:
                encoded_query = urllib.parse.quote_plus(str(query).strip())
                search_url = f"https://hirify.me/?params=title,company&search={encoded_query}&page={page_num}"
                print(f"\n📄 [Hirify.me] Загрузка страницы {page_num}: {search_url}")
                page = get_valid_page()
                if not page:
                    print("❌ Браузер недоступен. Прерываем сбор.")
                    break

                update_stream(action=f"Поиск: {query} (стр. {page_num})", url=search_url, title=f"Hirify - {query}", page=page)

                nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
                    get_valid_page, search_url, label="страницы поиска", max_attempts=3
                )
                if not nav_ok:
                    print(f"⚠️ Не удалось загрузить страницу поиска {search_url}: {nav_reason}")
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
    
                # Извлекаем ссылки и метаинформацию: сначала проверяем дату на ВСЕХ карточках (включая платные и из истории),
                # чтобы сквозной счётчик старых вакансий не сбрасывался на каждой странице.
                valid_vacancies = []
                seen_on_page = set()
                seen_in_history_on_page = 0
                paid_on_page = 0
                old_on_page = 0
                for card in cards:
                    href = card.get_attribute("href")
                    if not href or href in seen_on_page:
                        continue
                    seen_on_page.add(href)

                    full_url = f"https://hirify.me{href}" if href.startswith("/") else href
                    canon_url = db.canonical_url(full_url)

                    # 1. Проверяем время публикации по заданному периоду для каждой карточки
                    time_str = extract_time_str(card)
                    is_fresh, time_reason = is_within_24_hours(time_str, period=hirify_period)
                    if not is_fresh:
                        print(f"⏳ Старше {hirify_period} дн. ({time_str}): {href}")
                        skipped_count += 1
                        old_on_page += 1
                        old_vacancies_streak += 1
                        if old_vacancies_streak >= 5:
                            print(f"⏳ 5 вакансий подряд старше {hirify_period} дн. Завершаем '{query}'.")
                            stop_all_pages = True
                            break
                        continue
                    elif time_str:
                        old_vacancies_streak = 0

                    # 2. Проверяем историю откликов и очередь multichannel_queue
                    if full_url in applied_urls or href in applied_urls or (canon_url and canon_url in applied_urls):
                        skipped_count += 1
                        seen_in_history_on_page += 1
                        continue

                    # 3. Проверяем блюр компании (платная вакансия)
                    if is_paid_or_blurred(card):
                        applied_urls.add(full_url)
                        applied_urls.add(href)
                        paid_on_page += 1
                        skipped_count += 1
                        continue

                    valid_vacancies.append({
                        "href": href,
                        "url": full_url,
                        "time_str": time_str
                    })

                print(
                    f"📋 Отобрано свежих бесплатных: {len(valid_vacancies)} "
                    f"(в истории/очереди: {seen_in_history_on_page}, платных: {paid_on_page}, устаревших: {old_on_page})"
                )

                if not stop_all_pages and len(valid_vacancies) == 0:
                    if seen_in_history_on_page > 0 or old_on_page > 0:
                        consecutive_history_pages += 1
                        if consecutive_history_pages >= 3:
                            print(f"🏁 3 страницы подряд без новых свежих вакансий по запросу '{query}'. Завершаем сбор.")
                            stop_all_pages = True
                    else:
                        consecutive_history_pages = 0
                else:
                    consecutive_history_pages = 0
    
                for item in valid_vacancies:
                    vac_url = item["url"]
                    processed_count += 1
    
                    print("\n" + "-" * 60)
                    print(f"[{processed_count}] 🎯 Обработка вакансии: {vac_url}")
                    print(f"⏰ Опубликовано: {item['time_str']}")
    
                    page = get_valid_page()
                    if not page:
                        print("⚠️ Страница браузера недоступна для открытия вакансии.")
                        continue

                    update_stream(action=f"Открытие: {item.get('href', vac_url)[:40]}", url=vac_url, title="Hirify Вакансия", page=page)

                    nav_ok_v, page, _ = browser_resilience.navigate_and_verify(
                        get_valid_page, vac_url, label="страницы вакансии", max_attempts=2
                    )
                    if not nav_ok_v:
                        continue

                    check_and_solve_captcha(page, context_msg="Страница вакансии Hirify")
                    page.wait_for_timeout(2000)
    
                    # Извлекаем данные о вакансии
                    # Приоритет h1, чтобы не захватить бейдж hirify '.score-title' ("Хорошая вакансия")
                    title_el = page.query_selector('h1') or page.query_selector('[class*="title"]:not([class*="score"]):not([class*="badge"])')
                    title = title_el.inner_text().strip() if title_el else "Java Developer"
    
                    company_el = page.query_selector('a[href*="/companies/"], [class*="company"]:not([class*="description"]), [class*="Company"]')
                    company_raw = company_el.inner_text().strip() if company_el else "Компания с Hirify.me"
                    comp_lines = [l.strip() for l in company_raw.split('\n') if len(l.strip()) > 1 and "ваканси" not in l.lower() and "открытых" not in l.lower()]
                    company = comp_lines[0] if comp_lines else company_raw.split('\n')[0].strip()
    
                    # Приоритет именно описания вакансии (.description), а не контейнера страницы .main-content
                    desc_el = page.query_selector('.description, [class*="description"], article, main')
                    body_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3000]
                    lang = detect_language(body_text)
    
                    print(f"🏢 Компания: {company} | Вакансия: {title} | Язык: {lang}")
    
                    # Оценка соответствия через локальную LLM
                    print(f"⚡ Оценка соответствия через локальную {model_name}...")
                    if streamer:
                        streamer.update(action=f"🧠 Оценка вакансии ({model_name.split('/')[-1]})...", url=vac_url, title=title)
                    analysis = analyze_vacancy(llm_client, model_name, title, company, body_text, resume_text)
                    page = get_valid_page() or page
                    score = analysis.get("fit_score")
                    match_reason = analysis.get("verdict", "")
                    stats = analysis.get("llm_stats", {})

                    if streamer:
                        streamer.update(action=f"⭐ Оценка: {score}/10 | {match_reason[:40]}...", url=vac_url, title=title, score=score)

                    if analysis.get("is_error") or score is None:
                        print(f"🛑 [Сбой нейросети] Вакансия '{title}' не была проанализирована моделью: {match_reason}")
                        print("ℹ️ Отбраковка без участия LLM запрещена — вакансия пропущена без записи в историю отказов. Повторные попытки и инцидент в реестре ошибок уже выполнены.")
                        continue

                    print(f"⭐ Оценка: {score}/10 | Вердикт: {match_reason}")
                    if stats:
                        print(f"📊 Метрики LLM: {stats.get('completion_tokens', 0)} токенов за {stats.get('time_sec', 0)}с ({stats.get('speed_tok_s', 0)} т/с)")
    
                    min_score = cfg.get("min_fit_score", 7)
    
                    if score < min_score:
                        print(f"⏭️ Пропуск: оценка {score} < {min_score}. Причина: {match_reason}")
                        applied_urls.add(vac_url)
                        log_application(
                            platform="Hirify.me",
                            title=title,
                            company=company,
                            url=vac_url,
                            score=score,
                            lang=lang,
                            status="ПРОПУЩЕНО",
                            reason=f"Низкий скор ({score}/{min_score}): {match_reason}",
                            verdict=match_reason
                        )
                        skipped_count += 1
                        continue
    
                    print(f"✅ Оценка {score} >= {min_score}! Переходим к отклику...")
                    update_stream(action=f"Отклик: {title[:35]} ({score}/10)", url=vac_url, title=title, score=score, page=page)
    
                    # Формируем сопроводительное письмо
                    ai_letter = analysis.get("cover_letter", "").strip()
                    if ai_letter and len(ai_letter) > 25:
                        chosen_letter = ai_letter
                        print(f"📝 [Нейро-письмо] Сгенерировано персональное письмо под вакансию")
                    else:
                        base_letter = cfg.get("cover_letters", {}).get(lang, cfg.get("cover_letters", {}).get("ru", ""))
                        # Формируем лаконичное приветствие без упоминания сайта-источника
                        clean_base = re.sub(r'^(добрый день!|hello!|здравствуйте!)\s*', '', base_letter, flags=re.IGNORECASE).strip()
                        if lang == "en":
                            chosen_letter = f"Hello!\nApplying for the {title} position at {company}.\n\n" + clean_base
                        else:
                            chosen_letter = f"Добрый день!\nОткликаюсь на вакансию: {title} в {company}.\n\n" + clean_base
    
                    pdf_path = default_pdf_en if lang == "en" else default_pdf_ru
    
                    # Проверяем, не был ли отклик уже отправлен ранее через Hirify
                    already_applied_el = (
                        page.query_selector(
                            'button:has-text("Отклик отправлен"), button:has-text("Вы откликнулись"), '
                            'span:has-text("Вы откликнулись"), '
                            'button:has-text("Открыть отклик"), a:has-text("Открыть отклик"), '
                            'button:has-text("Посмотреть отклик"), a:has-text("Посмотреть отклик"), '
                            'button:has-text("Мой отклик"), a:has-text("Мой отклик")'
                        ) or
                        page.query_selector('*:has-text("Вы уже откликнулись на эту вакансию")') or
                        page.query_selector('a[href*="/applications/"]')
                    )
                    if already_applied_el and already_applied_el.is_visible():
                        print(f"ℹ️ На странице вакансии уже статус: '{already_applied_el.inner_text().strip()}'.")
                        applied_urls.add(vac_url)
                        log_application(
                            platform="Hirify.me",
                            title=title,
                            company=company,
                            url=vac_url,
                            score=score,
                            lang=lang,
                            status="Успешно",
                            reason="Отклик уже был отправлен ранее на Hirify"
                        )
                        continue
    
                    # Ищем кнопку "Откликнуться" или "Контакты" (включая английскую локализацию и дата-атрибуты)
                    contact_btn = (
                        page.query_selector('button:has-text("Откликнуться"), a:has-text("Откликнуться"), button:has-text("Контакты"), a:has-text("Контакты")') or
                        page.query_selector('button:has-text("Показать контакты"), a:has-text("Показать контакты")') or
                        page.query_selector('button:has-text("Apply"), a:has-text("Apply"), button:has-text("Contacts"), a:has-text("Contacts"), button:has-text("Contact"), a:has-text("Contact")') or
                        page.query_selector('[data-qa*="apply" i], [data-qa*="contact" i], [aria-label*="Откликнуться" i], [aria-label*="Apply" i], [aria-label*="Контакты" i]')
                    )
                    if not contact_btn:
                        # Проверяем, может форма уже открыта на странице
                        form_already_open = page.query_selector('.apply-modal, #vacancy-application-cover-letter, textarea.apply-textarea')
                        if not form_already_open:
                            # Пробуем через LLM найти элемент открытия контактов
                            try:
                                from ats_handler import extract_interactive_dom_elements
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
                                            print(f"🧠 [LLM Навигатор] Найдена кнопка контактов #{tid}: '{matched.get('text')}'")
                            except Exception as e_btn_llm:
                                print(f"ℹ️ Ошибка LLM поиска кнопки контактов: {e_btn_llm}")

                        if not contact_btn and not form_already_open:
                            print("⚠️ Кнопка 'Откликнуться' / 'Контакты' не найдена на странице.")
                            applied_urls.add(vac_url)
                            log_application(
                                platform="Hirify.me",
                                title=title,
                                company=company,
                                url=vac_url,
                                score=score,
                                lang=lang,
                                status="Ошибка",
                                reason="Кнопка Откликнуться/Контакты не найдена"
                            )
                            continue
    
                    target_page = page
                    is_external_tab = False
    
                    dialog_el = page.query_selector('[role="dialog"], [data-state="open"], .apply-modal, .modal')
                    if not (dialog_el and dialog_el.is_visible()) and contact_btn:
                        print(f"👉 Нажимаем кнопку '{contact_btn.inner_text().strip()}'...")
                        try:
                            with page.expect_popup(timeout=2500) as popup_info:
                                contact_btn.click(timeout=4000)
                            target_page = popup_info.value
                            target_page.wait_for_load_state("domcontentloaded")
                            is_external_tab = True
                            print(f"🌐 Открылась внешняя вкладка: {target_page.url}")
                        except Exception:
                            try:
                                contact_btn.click(timeout=4000)
                            except Exception:
                                try:
                                    contact_btn.evaluate("el => el.click()")
                                except Exception:
                                    pass
                            page.wait_for_timeout(2000)
    
                    # Ожидаем появления диалогового окна контактов
                    from ats_handler import find_visible_dialog, dismiss_hirify_scam_warning
                    dialog_el = None
                    for _ in range(6):
                        dialog_el = find_visible_dialog(page)
                        if dialog_el:
                            break
                        page.wait_for_timeout(500)

                    # 0. Быстрое закрытие известного окна предупреждения о мошенниках Hirify
                    dismiss_hirify_scam_warning(page)

                    # Если открыто окно контактов, ждем пока завершится асинхронная подгрузка контактов ("Загружаем контакты...")
                    dialog_el = find_visible_dialog(page)
                    if dialog_el:
                        for _ in range(8):
                            d_txt = dialog_el.inner_text()
                            if "загружаем контакт" not in d_txt.lower():
                                break
                            page.wait_for_timeout(1000)

                    # Если открыто окно контактов ("Ссылки для отклика", "Скопировать", "Загружаем контакты"), то никакой авторизации не требуется!
                    d_txt_check = dialog_el.inner_text().lower() if dialog_el else ""
                    is_contacts_modal = any(w in d_txt_check for w in ["ссылки для отклика", "скопировать", "загружаем контакт", "email:", "telegram:", "url:"])

                    # Проверяем строго модальное окно требования входа только если окно контактов НЕ открылось
                    auth_dialog = None
                    if not is_contacts_modal:
                        auth_dialog = page.query_selector('[role="dialog"]:has-text("нужен аккаунт"), [role="dialog"]:has-text("Введите email и пароль"), .modal:has-text("Введите email и пароль")')
                        if auth_dialog and not (auth_dialog.query_selector('input[type="password"], input[type="email"]') or "пароль" in auth_dialog.inner_text().lower()):
                            auth_dialog = None

                    if auth_dialog and auth_dialog.is_visible():
                        print("\n" + "⚠️ " * 25)
                        print("🚨 ДЛЯ ПРОСМОТРА КОНТАКТОВ ТРЕБУЕТСЯ БЕСПЛАТНЫЙ ВХОД НА HIRIFY.ME!")
                        print("👉 Пожалуйста, войдите в аккаунт через Google или email в открытом браузере!")
                        print("⏳ Агент ожидает авторизации (до 3 минут)...")
                        print("⚠️ " * 25 + "\n")
                        notify_user_macos("Hirify.me 🚨 Вход", "Выполните бесплатный вход в открытом окне Chrome!")

                        start_auth_wait = time.time()
                        while time.time() - start_auth_wait < 180:
                            modal_active = page.query_selector('[role="dialog"]:has-text("нужен аккаунт"), [role="dialog"]:has-text("Введите email и пароль"), [role="dialog"]:has-text("Войдите в аккаунт")')
                            if not modal_active or not modal_active.is_visible():
                                print("🎉 Авторизация на Hirify обнаружена!")
                                page.wait_for_timeout(1500)
                                cur_dialog = page.query_selector('[role="dialog"], [data-state="open"]')
                                if not (cur_dialog and cur_dialog.is_visible()):
                                    cb = page.query_selector('button:has-text("Откликнуться"), button:has-text("Контакты")')
                                    if cb and cb.is_visible():
                                        try:
                                            cb.click(timeout=4000)
                                        except Exception:
                                            try:
                                                cb.evaluate("el => el.click()")
                                            except Exception:
                                                pass
                                        page.wait_for_timeout(2000)
                                break
                            time.sleep(2)

                    applied_successfully = False
                    apply_details = ""

                    # =====================================================================
                    # 1. Внутренняя форма отклика Hirify.me (модальное окно / инлайн-форма)
                    # =====================================================================
                    hirify_modal = _find_visible_apply_dialog(page)
                    motivation_ta = (
                        (hirify_modal and hirify_modal.query_selector('#vacancy-application-cover-letter, textarea.apply-textarea, textarea')) or
                        page.query_selector('#vacancy-application-cover-letter') or
                        page.query_selector('textarea.apply-textarea') or
                        page.query_selector('textarea[placeholder*="Почему вы откликаетесь" i]') or
                        page.query_selector('textarea[placeholder*="мотивац" i]')
                    )
                    hirify_submit_btn = (
                        (hirify_modal and (
                            hirify_modal.query_selector('button:has-text("Отправить отклик")') or
                            hirify_modal.query_selector('button:has-text("Отправить заявку")') or
                            hirify_modal.query_selector('button:has-text("Отправить")')
                        )) or
                        page.query_selector('button:has-text("Отправить отклик")') or
                        page.query_selector('button:has-text("Отправить заявку")')
                    )

                    has_internal_form = False
                    if motivation_ta and motivation_ta.is_visible():
                        has_internal_form = True
                    elif hirify_submit_btn and hirify_submit_btn.is_visible() and not is_contacts_modal:
                        has_internal_form = True

                    if has_internal_form:
                        print("📋 Обнаружена внутренняя форма отклика Hirify.me!")
    
                        # Проверяем выбранный профиль кандидата
                        profile_btn = page.query_selector('[data-testid="profile-trigger"], .profile-trigger')
                        if profile_btn and profile_btn.is_visible():
                            prof_text = profile_btn.inner_text().strip().replace('\n', ' ')
                            print(f"👤 Выбранный профиль Hirify: {prof_text}")
                            if "java" not in prof_text.lower():
                                try:
                                    _safe_click_button(profile_btn, timeout_ms=4000)
                                    page.wait_for_timeout(600)
                                    java_opt = page.query_selector('[role="option"]:has-text("Java"), [data-radix-collection-item]:has-text("Java")')
                                    if java_opt:
                                        _safe_click_button(java_opt, timeout_ms=4000)
                                        page.wait_for_timeout(600)
                                        print(f"✅ Переключен на профиль: {java_opt.inner_text().strip().replace(chr(10), ' ')}")
                                except Exception as e_prof:
                                    print(f"ℹ️ Переключение профиля: {e_prof}")
    
                        # Заполняем поле мотивации (сопроводительное письмо)
                        if motivation_ta:
                            print("✍️ Заполняем поле 'Мотивация' сопроводительным письмом...")
                            if _safe_fill_textarea(motivation_ta, chosen_letter):
                                page.wait_for_timeout(600)
                                print(f"✅ Сопроводительное письмо добавлено ({len(chosen_letter)} симв.)")
    
                        # Проверяем поле загрузки резюме (если присутствует)
                        file_input = page.query_selector('input[type="file"]')
                        if file_input and pdf_path and os.path.exists(pdf_path):
                            try:
                                print(f"📎 Прикрепляем файл резюме: {os.path.basename(pdf_path)}")
                                file_input.set_input_files(pdf_path)
                                page.wait_for_timeout(1000)
                            except Exception as e_file:
                                print(f"ℹ️ Не удалось прикрепить файл: {e_file}")
    
                        # Нажимаем кнопку отправки отклика
                        sub_btn = (
                            (hirify_modal and (
                                hirify_modal.query_selector('button:has-text("Отправить отклик")') or
                                hirify_modal.query_selector('button:has-text("Отправить заявку")') or
                                hirify_modal.query_selector('button:has-text("Отправить")')
                            )) or
                            page.query_selector('button:has-text("Отправить отклик")') or
                            page.query_selector('button:has-text("Отправить заявку")')
                        )
                        if sub_btn:
                            print(f"🚀 Нажимаем кнопку '{sub_btn.inner_text().strip()}'...")
                            _safe_click_button(sub_btn, timeout_ms=5000)
                            page.wait_for_timeout(3000)
                            # Если модалка отклика закрылась, поднимаем страницу вверх, чтобы верхняя плашка статуса ('Открыть/Посмотреть отклик') точно попала в скриншот
                            if not _find_visible_apply_dialog(page):
                                try:
                                    page.evaluate("window.scrollTo(0, 0)")
                                    page.wait_for_timeout(400)
                                except Exception:
                                    pass
    
                            # Нейросетевая проверка подтверждения отправки
                            print("⏳ [Фиксация отклика] Зафиксировано нажатие отправки формы Hirify. Отправлено на подтверждение нейросети...")
                            is_sub, proof_quote, audit_reason = audit_submission_visual_proof(
                                page=page,
                                client=llm_client,
                                vision_model=cfg.get("vision_model", "qwen2.5-vl-7b-instruct"),
                                text_model=model_name
                            )
                            if is_sub:
                                applied_successfully = True
                                apply_details = f"Подтверждено нейросетью: {proof_quote}"
                                print(f"✅ Отклик на Hirify подтверждён: '{proof_quote}'")
                            else:
                                print(f"⚠️ [Нейропроверка] Отклик на Hirify не подтвержден нейросетью: {audit_reason}")
                                err_el = page.query_selector('.error, [class*="error"], [role="alert"]')
                                if err_el and err_el.is_visible():
                                    print(f"⚠️ Ошибка валидации в форме Hirify: {err_el.inner_text().strip()}")
                                try:
                                    if sub_btn and sub_btn.is_visible() and not sub_btn.is_disabled():
                                        print("🔄 Повторная попытка клика отправки...")
                                        if _safe_click_button(sub_btn, timeout_ms=5000):
                                            page.wait_for_timeout(2500)
                                            if not _find_visible_apply_dialog(page):
                                                try:
                                                    page.evaluate("window.scrollTo(0, 0)")
                                                    page.wait_for_timeout(400)
                                                except Exception:
                                                    pass
                                            is_sub2, proof_quote2, audit_reason2 = audit_submission_visual_proof(
                                                page=page,
                                                client=llm_client,
                                                vision_model=cfg.get("vision_model", "qwen2.5-vl-7b-instruct"),
                                                text_model=model_name
                                            )
                                            if is_sub2:
                                                applied_successfully = True
                                                apply_details = f"Подтверждено нейросетью: {proof_quote2}"
                                                print(f"🎉 [Нейросеть подтвердила] Отклик на Hirify успешно подтвержден со второго клика!")
                                except Exception as e_retry:
                                    print(f"⚠️ Ошибка при повторной попытке отправки: {e_retry}")
    
                    # =====================================================================
                    # 2. Нейросетевой мультиканальный отклик по контактам рекрутера
                    # (LLM точно определяет тип сети и аккаунты: Telegram, Email, ATS)
                    # =====================================================================
                    diagnosed_reason = ""
                    is_confirmed_paywall = False
                    contacts_data = {}
                    if not applied_successfully:
                        from ats_handler import (
                            extract_contacts_from_page,
                            collect_hirify_dialog_channels,
                            resolve_hirify_modal_with_llm,
                        )
                        print(f"\n🧠 [Нейросеть контактов] Анализируем вакансию '{title}' через LLM ({model_name})...")
                        if streamer:
                            streamer.update(action=f"🧠 Поиск контактов ({model_name.split('/')[-1]})...", url=vac_url, title=title, score=score)

                        contacts_data = extract_contacts_from_page(
                            page=page,
                            vacancy_title=title,
                            company=company,
                            candidate_cfg=candidate_cfg,
                            client=llm_client,
                            model_name=model_name
                        )

                        all_tg_contacts = list(contacts_data.get("telegrams", []))
                        all_email_contacts = list(contacts_data.get("emails", []))
                        all_external_urls = list(contacts_data.get("external_urls", []))
                        collect_hirify_dialog_channels(page, all_tg_contacts, all_email_contacts, all_external_urls)
                        all_tg_contacts, all_email_contacts, all_external_urls = route_and_dedupe_contacts(
                            context, all_tg_contacts, all_email_contacts, all_external_urls, candidate_cfg=candidate_cfg
                        )
                        has_contacts = bool(all_external_urls or all_email_contacts or all_tg_contacts)

                        if not has_contacts:
                            # Проверяем через LLM открытое модальное окно (дисклеймер о мошенниках, 'Показать контакты' или реальный пейволл)
                            contacts_retry, confirmed_paywall = resolve_hirify_modal_with_llm(
                                page=page,
                                vacancy_title=title,
                                llm_client=llm_client,
                                model_name=model_name,
                                contacts_data=contacts_data,
                                company=company,
                                candidate_cfg=candidate_cfg,
                            )
                            if contacts_retry is not None:
                                contacts_data = contacts_retry
                                retry_tg = list(contacts_retry.get("telegrams", []))
                                retry_em = list(contacts_retry.get("emails", []))
                                retry_urls = list(contacts_retry.get("external_urls", []))
                                collect_hirify_dialog_channels(page, retry_tg, retry_em, retry_urls)
                                all_tg_contacts, all_email_contacts, all_external_urls = route_and_dedupe_contacts(
                                    context, retry_tg, retry_em, retry_urls, candidate_cfg=candidate_cfg
                                )
                                has_contacts = bool(all_external_urls or all_email_contacts or all_tg_contacts)

                            if not has_contacts and confirmed_paywall:
                                is_confirmed_paywall = True
                                diagnosed_reason = confirmed_paywall
                                print(f"🔒 [Нейросеть: Пейволл] {diagnosed_reason}. Пропускаем.")

                        if has_contacts:
                            print(f"📋 [Нейросеть контактов] Извлечены каналы для связи: Telegram={all_tg_contacts}, Email={all_email_contacts}, Ссылки={all_external_urls}")
                            queued_item = {
                                "vac_url": vac_url,
                                "title": title,
                                "company": company,
                                "score": score,
                                "lang": lang,
                                "verdict": match_reason,
                                "cover_letter": chosen_letter,
                                "pdf_path": pdf_path,
                                "external_urls": all_external_urls,
                                "emails": all_email_contacts,
                                "telegrams": all_tg_contacts
                            }
                            pending_external_queue.append(queued_item)
                            db.enqueue_multichannel_items([queued_item], source="hirify")
                            applied_urls.add(vac_url)
                            print(f"📥 [Очередь откликов] Вакансия '{title}' ({company}) сохранена в очередь: ATS={len(all_external_urls)}, Email={len(all_email_contacts)}, Telegram={len(all_tg_contacts)}")
                        elif not diagnosed_reason:
                            diagnosed_reason = "Контакты рекрутера не найдены на странице вакансии"

                    # Фиксация результатов текущей вакансии
                    if applied_successfully:
                        applied_count += 1
                        applied_urls.add(vac_url)
                        log_application(
                            platform="Hirify.me",
                            title=title,
                            company=company,
                            url=vac_url,
                            score=score,
                            lang=lang,
                            status="Успешно",
                            reason=apply_details or "Прямой отклик на платформе Hirify",
                            verdict=match_reason,
                            cover_letter=chosen_letter
                        )
                        notify_user_macos("Hirify.me ✅ Отклик отправлен!", f"{title} в {company}")
                    elif any(q["vac_url"] == vac_url for q in pending_external_queue):
                        print(f"⏳ Вакансия '{title}' ({company}) ожидает отправки в пакетном конвейере.")
                    else:
                        fail_reason = diagnosed_reason or "Контакты не найдены или форма не распознана"
                        applied_urls.add(vac_url)
                        is_paywall = (
                            is_confirmed_paywall
                            or (contacts_data and contacts_data.get("page_status") == "paywall_required")
                            or "plus" in fail_reason.lower()
                            or "пейволл" in fail_reason.lower()
                            or "платн" in fail_reason.lower()
                            or "подписк" in fail_reason.lower()
                        )
                        log_application(
                            platform="Hirify.me",
                            title=title,
                            company=company,
                            url=vac_url,
                            score=score,
                            lang=lang,
                            status="Пропущено" if is_paywall else "Ошибка",
                            reason=fail_reason,
                            verdict=match_reason
                        )
                        print(f"⏭️ Вакансия пропущена: {fail_reason}")
    
                    # Закрываем модальное окно контактов Hirify перед переходом к следующей вакансии
                    try:
                        if page and not page.is_closed():
                            close_btn = page.query_selector(
                                '[role="dialog"] button[aria-label*="close" i], '
                                '[role="dialog"] button:has-text("✕"), '
                                '[role="dialog"] button:has-text("Закрыть"), '
                                '.modal-close, [data-state="open"] button[aria-label*="close" i]'
                            )
                            if close_btn and close_btn.is_visible():
                                close_btn.click()
                            else:
                                page.keyboard.press("Escape")
                            page.wait_for_timeout(500)
                    except Exception:
                        pass

                    # Закрываем дополнительные вкладки только в боевом режиме (сохраняя основную страницу page)
                    is_dry = cfg.get("dry_run", False)
                    if not is_dry:
                        try:
                            for p_tab in list(context.pages):
                                if p_tab != page and not p_tab.is_closed():
                                    p_tab.close()
                            if page and not page.is_closed():
                                page.bring_to_front()
                        except Exception:
                            pass
                    else:
                        print("👁️ [DRY RUN] Вкладки сохранены открытыми для вашего анализа.")

                    # Пауза между откликами
                    time.sleep(3)
    
                page_num += 1
                if page_num > 10:  # Защита от бесконечного цикла
                    break

        if cfg.get("dry_run", False) and "--headless" not in sys.argv and sys.stdin.isatty():
            print("\n" + "🛑 " * 25)
            print("👁️ [DRY RUN] Браузер и все открытые вкладки сохранены для проверки!")
            print("👉 Нажмите [Enter] для закрытия браузера...")
            print("🛑 " * 25 + "\n")
            try:
                input("Нажмите [Enter] для закрытия браузера...")
            except (EOFError, KeyboardInterrupt):
                pass
        try:
            if context and not context.is_closed():
                context.close()
                print("\n🏁 [Hirify] Поиск по страницам завершен. Контекст браузера закрыт.")
        except Exception:
            pass

        # Контакты и сгенерированные письма сохранены в multichannel_queue
        # для последующей отправки через этап «Отложенные сообщения» (deferred_agent.py).
        counts_hirify = db.get_queue_counts("hirify")
        print(
            f"\n📥 [Hirify] Поиск и сбор завершены. В этой сессии добавлено вакансий в очередь: {len(pending_external_queue)}."
            f"\n📦 [Отложенные сообщения] Всего ожидает отправки по источнику Hirify: "
            f"Telegram={counts_hirify.get('telegram', 0)}, Email={counts_hirify.get('email', 0)}, ATS={counts_hirify.get('ats', 0)}."
        )

    print("\n" + "=" * 70)
    print(f"🏁 ЗАВЕРШЕН СБОР ВАКАНСИЙ И КОНТАКТОВ НА HIRIFY.ME")
    print(f"📊 Всего проверено: {processed_count} | Прямых откликов: {applied_count} | В очередь: {len(pending_external_queue)} | Пропущено: {skipped_count}")
    print("=" * 70)

if __name__ == "__main__":
    from stage_runner import stage_entry
    with stage_entry():
        run_hirify_agent()
