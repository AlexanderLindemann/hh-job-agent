"""
Модуль глобальной устойчивости сессий Playwright к навигациям и смене Execution Context.
Автоматически перехватывает и самовосстанавливает ошибки вида:
- 'Page.query_selector: Execution context was destroyed, most likely because of a navigation'
- 'ElementHandle.is_visible: Execution context was destroyed...'
- 'Target closed', 'Frame was detached', 'Element is not attached to the DOM'
Ошибки падения рендерера Chromium ('Target crashed' / 'Page crashed') намеренно пробрасываются
наружу: мёртвая вкладка не оживает от повторных вызовов — восстановление возможно только
созданием новой вкладки на уровне агента (см. agents/telegram_sender.recover_page_after_renderer_crash).
"""

import re
import os
import signal
import subprocess
import sys
import time
import functools
from typing import Any, Callable, Optional, Tuple, Union
from playwright.sync_api import Page, ElementHandle, Locator

_IS_PATCHED = False
_LLM_VERIFIED_LIVE_PAGES: dict = {}
_LLM_VERIFIED_LIVE_TTL_SEC = 120.0


def _mark_page_verified_live(page) -> None:
    """Помечает текущую пару (page, url) как семантически подтверждённую живую страницу (напр. при ложном HTTP 404)."""
    if not page:
        return
    try:
        cur_url = (getattr(page, "url", "") or "").strip()
    except Exception:
        cur_url = ""
    if not cur_url:
        return
    now = time.monotonic()
    expired = [k for k, ts in _LLM_VERIFIED_LIVE_PAGES.items() if now - ts > _LLM_VERIFIED_LIVE_TTL_SEC]
    for k in expired:
        _LLM_VERIFIED_LIVE_PAGES.pop(k, None)
    if len(_LLM_VERIFIED_LIVE_PAGES) >= 64:
        oldest_key = min(_LLM_VERIFIED_LIVE_PAGES, key=_LLM_VERIFIED_LIVE_PAGES.get)
        _LLM_VERIFIED_LIVE_PAGES.pop(oldest_key, None)
    _LLM_VERIFIED_LIVE_PAGES[(id(page), cur_url)] = now


def _is_page_verified_live(page) -> bool:
    """Возвращает True, если для текущей пары (page, url) недавно подтверждён живой контент через LLM."""
    if not page:
        return False
    try:
        cur_url = (getattr(page, "url", "") or "").strip()
    except Exception:
        return False
    if not cur_url:
        return False
    ts = _LLM_VERIFIED_LIVE_PAGES.get((id(page), cur_url))
    if ts is None:
        return False
    if time.monotonic() - ts > _LLM_VERIFIED_LIVE_TTL_SEC:
        _LLM_VERIFIED_LIVE_PAGES.pop((id(page), cur_url), None)
        return False
    return True


def _extract_http_error_page_snapshot(page) -> Optional[dict]:
    """
    Собирает компактный DOM-срез страницы после получения HTTP >= 400, чтобы отличить
    настоящую страницу ошибки от SPA/SSR-сайта, отдавшего ошибочный HTTP-код при живом контенте.
    """
    if not page:
        return None
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return None
    except Exception:
        return None

    try:
        url_low = (getattr(page, "url", "") or "").strip().lower()
    except Exception:
        url_low = ""
    if not url_low or url_low == "about:blank" or url_low.startswith("chrome-error://"):
        return None

    try:
        wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2000, poll_ms=250)
    except Exception:
        pass

    try:
        snap = page.evaluate("""() => {
            const isVisible = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const s = window.getComputedStyle(el);
                return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05;
            };
            const headings = [];
            for (const h of document.querySelectorAll('h1, h2, h3')) {
                if (!isVisible(h)) continue;
                const t = (h.innerText || '').trim().replace(/\\s+/g, ' ');
                if (t && !headings.includes(t)) headings.push(t.slice(0, 160));
                if (headings.length >= 8) break;
            }
            const buttons = [];
            const seenBtn = new Set();
            for (const b of document.querySelectorAll('button, input[type="submit"], [role="button"], main a, form a')) {
                if (!isVisible(b)) continue;
                const t = (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                if (t && !seenBtn.has(t)) {
                    seenBtn.add(t);
                    buttons.push(t.slice(0, 80));
                }
                if (buttons.length >= 15) break;
            }
            const bodyText = document.body ? (document.body.innerText || '').trim() : '';
            return {
                url: window.location.href || '',
                title: (document.title || '').trim(),
                headings,
                formsCount: document.querySelectorAll('form').length,
                inputsCount: document.querySelectorAll('input:not([type="hidden"]), textarea, select').length,
                buttons,
                bodyText: bodyText.slice(0, 2500),
                bodyLen: bodyText.length,
            };
        }""")
    except Exception:
        return None

    return snap if isinstance(snap, dict) else None


def _check_http_error_page_has_live_content(page, *, url: str, http_status: int) -> Tuple[bool, str]:
    """
    Проверяет страницу, отдавшую HTTP >= 400: если в DOM отрендерился непустой контент (>= 50 симв.),
    передаёт срез в LLM (classify_http_error_page_content) для семантической классификации.
    """
    snap = _extract_http_error_page_snapshot(page)
    if not snap:
        return False, "Не удалось прочитать DOM страницы"
    body_len = int(snap.get("bodyLen") or 0)
    if body_len < 50:
        return False, f"Недостаточно контента ({body_len} симв.)"

    try:
        from core.llm import classify_http_error_page_content
        res = classify_http_error_page_content(
            url=snap.get("url") or url,
            http_status=http_status,
            page_title=snap.get("title") or "",
            headings=snap.get("headings") or [],
            forms_count=int(snap.get("formsCount") or 0),
            inputs_count=int(snap.get("inputsCount") or 0),
            buttons=snap.get("buttons") or [],
            body_text=snap.get("bodyText") or "",
            body_len=body_len,
        )
        return bool(res.get("has_live_content")), str(res.get("reason") or "")
    except Exception as e:
        print(f"[Navigation] Ошибка проверки HTTP {http_status} для {url}: {e}")
        return False, str(e)

TRANSIENT_NETWORK_ERRORS = (
    "err_name_not_resolved",
    "err_internet_disconnected",
    "err_network_changed",
    "err_connection_closed",
    "err_connection_reset",
    "err_connection_aborted",
    "err_connection_timed_out",
    "err_timed_out",
    "net::err_",
    "timeout",
)

def _is_target_closed_error(err: Exception) -> bool:
    """Проверяет, означает ли ошибка закрытие страницы, контекста или процесса браузера."""
    err_str = str(err).lower()
    err_name = type(err).__name__.lower()
    return "targetclosed" in err_name or any(phrase in err_str for phrase in [
        "target closed",
        "has been closed",
        "target page, context or browser",
        "session closed",
    ])

def is_renderer_crash_error(err: Exception) -> bool:
    """Проверяет, является ли ошибка падением рендерера Chromium-вкладки ('Target crashed' / 'Page crashed').
    В отличие от 'target closed', краш рендерера (обычно OOM) не лечится ни goto/reload, ни повтором:
    спасает только новая вкладка в том же браузер-контексте."""
    err_str = str(err).lower()
    return "target crashed" in err_str or "page crashed" in err_str

def is_navigation_or_stale_error(err: Exception) -> bool:
    """Проверяет, вызвана ли ошибка сбросом контекста выполнения, навигацией или устареванием DOM-элемента."""
    if _is_target_closed_error(err):
        return True
    err_str = str(err).lower()
    return any(phrase in err_str for phrase in [
        "execution context was destroyed",
        "context with specified id",
        "frame was detached",
        "element is not attached",
        "cannot find context",
        "navigation"
    ])

def is_transient_network_error(err: Exception) -> bool:
    """Проверяет, вызвана ли ошибка временным сетевым/DNS-сбоем или таймаутом загрузки."""
    err_str = str(err).lower()
    return any(k in err_str for k in TRANSIENT_NETWORK_ERRORS)

def is_page_loaded(
    page,
    min_text_len: int = 50,
    check_spinners: bool = True,
    require_ready_state: bool = True,
    ignore_http_title: bool = False,
) -> Tuple[bool, str]:
    """
    Универсально определяет, загрузилась ли страница и готова ли она к работе:
    - страница открыта и не на chrome-error:// / about:blank
    - при require_ready_state=True: document.readyState == 'interactive' | 'complete'
      (при require_ready_state=False проверка readyState пропускается — на сайтах с постоянными
      синхронными скриптами в <head> (напр. career.habr.com) readyState навсегда остаётся 'loading',
      хотя SSR-контент уже готов; готовность там определяется явным wait_selector)
    - отсутствуют системные страницы ошибок (net::ERR_*, 403/404/502/503)
    - при check_spinners=True отсутствуют активные индикаторы загрузки SPA
    - длина видимого текста body >= min_text_len
    Возвращает (is_loaded: bool, reason: str).
    """
    if not page:
        return False, "Страница отсутствует (None)"
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return False, "Страница закрыта"
    except Exception:
        return False, "Страница недоступна"

    try:
        url_low = (getattr(page, "url", "") or "").strip().lower()
    except Exception:
        url_low = ""

    if not url_low or url_low == "about:blank":
        return False, "Пустая страница (about:blank)"
    if url_low.startswith("chrome-error://"):
        return False, f"Системная ошибка загрузки браузера ({url_low})"

    try:
        state = page.evaluate("""() => {
            const rs = document.readyState || '';
            const title = (document.title || '').trim();
            const bodyText = document.body ? (document.body.innerText || '').trim() : '';
            const interactiveCount = document.querySelectorAll('a[href], button, input, textarea, select, form').length;
            const hasBusy = Boolean(
                document.querySelector('[aria-busy="true"], .spinner, .loading, .fd-busy-indicator, [data-automation-id="loadingBar"]')
            );
            return { readyState: rs, title, bodyText: bodyText.slice(0, 1500), bodyLen: bodyText.length, interactiveCount, hasBusy };
        }""")
    except Exception as e:
        return False, f"Ошибка проверки DOM: {e}"

    if not isinstance(state, dict):
        return False, "DOM не вернул состояние готовности"

    rs = (state.get("readyState") or "").lower()
    body_len = int(state.get("bodyLen") or 0)
    interactive_count = int(state.get("interactiveCount") or 0)
    if require_ready_state and rs not in ("interactive", "complete"):
        # Медленные внешние скрипты/метрики иногда держат readyState='loading' после commit-фолбэка,
        # хотя основной SSR-контент и форма уже отрендерились в DOM (напр. usetech.ru).
        has_usable_dom = (
            rs == "loading"
            and body_len >= max(min_text_len, 250)
            and interactive_count >= 3
            and not state.get("hasBusy")
        )
        if not has_usable_dom:
            return False, f"Документ ещё не готов (readyState={rs or 'unknown'})"

    title_low = (state.get("title") or "").lower()
    body_low = (state.get("bodyText") or "").lower()

    if not ignore_http_title and not _is_page_verified_live(page):
        if any(b in title_low for b in ["403 forbidden", "403 - forbidden", "access denied", "404 not found", "error 403", "error 404", "502 bad gateway", "503 service unavailable"]):
            return False, f"HTTP ошибка в заголовке ({state.get('title')})"
    if "net::err_" in body_low or "err_connection_reset" in body_low or "err_name_not_resolved" in body_low:
        return False, "Сетевая ошибка в содержимом страницы"
    if not ignore_http_title and not _is_page_verified_live(page):
        if body_len < 600 and "403 forbidden" in body_low:
            return False, "Доступ запрещен (403 Forbidden)"

    if check_spinners:
        has_loading_text = body_len < 500 and any(w in body_low for w in ["loading...", "please wait", "загрузка..."])
        if has_loading_text or state.get("hasBusy"):
            return False, "Идёт гидратация / загрузка SPA (спиннер активен)"

    if min_text_len > 0 and body_len < min_text_len:
        return False, f"Недостаточно контента на странице ({body_len} < {min_text_len} симв.)"

    return True, "ok"

def _maybe_refresh_streamer_if_idle(page, idle_sec: Optional[float] = None):
    """Обновляет кадр трансляции, если прошло >= idle_sec без новых кадров или UI запросил обновление."""
    try:
        from core.browser_streamer import get_active_streamer
        streamer = get_active_streamer()
        if streamer and page and streamer.active_page == page:
            streamer.maybe_refresh_if_idle(page, idle_sec=idle_sec)
    except Exception:
        pass


def wait_for_visual_settle(
    page,
    min_quiet_ms: int = 300,
    max_wait_ms: int = 2800,
    poll_ms: int = 250,
) -> bool:
    """
    Дожидается завершения асинхронных спиннеров, переходов и DOM-мутаций перед снимком для Vision/трансляции.
    На статичных страницах завершается за ~min_quiet_ms; при активном спиннере или изменении значений ждёт до max_wait_ms.
    """
    if not page:
        return False
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return False
    except Exception:
        return False

    start = time.time()
    max_sec = max(0.2, max_wait_ms / 1000.0)
    quiet_sec = max(0.05, min_quiet_ms / 1000.0)
    prev_fp = None
    quiet_since: Optional[float] = None

    while True:
        try:
            snap = page.evaluate("""() => {
                const rs = document.readyState || '';
                const textLen = document.body ? (document.body.innerText || '').length : 0;
                const dialogs = document.querySelectorAll('dialog[open], [role="dialog"], [aria-modal="true"], [role="listbox"]').length;
                const errors = document.querySelectorAll('[aria-invalid="true"], .error, .inline-error, [class*="error" i]').length;
                const busyEls = Array.from(document.querySelectorAll(
                    '[aria-busy="true"], [role="progressbar"], .spinner, .loading, .animate-spin, [data-loading="true"], [class*="spinner" i], [class*="loader" i]'
                ));
                const hasBusy = busyEls.some(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = window.getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05;
                });
                const controls = Array.from(document.querySelectorAll('input, textarea, select'));
                let valSig = '';
                for (let i = 0; i < Math.min(controls.length, 40); i++) {
                    const c = controls[i];
                    valSig += (c.value || '') + '|' + (c.checked ? '1' : '0') + ';';
                }
                return { rs, textLen, dialogs, errors, hasBusy, valSig };
            }""")
        except Exception:
            return False

        if not isinstance(snap, dict):
            return True

        now = time.time()
        is_busy = bool(snap.get("hasBusy")) or (snap.get("rs") == "loading")
        cur_fp = (
            snap.get("rs"),
            snap.get("textLen"),
            snap.get("dialogs"),
            snap.get("errors"),
            snap.get("valSig"),
        )

        if is_busy:
            prev_fp = cur_fp
            quiet_since = None
        elif prev_fp is not None and cur_fp == prev_fp:
            if quiet_since is None:
                quiet_since = now
            if now - quiet_since >= quiet_sec:
                _maybe_refresh_streamer_if_idle(page)
                return True
        else:
            prev_fp = cur_fp
            quiet_since = now

        if now - start >= max_sec:
            _maybe_refresh_streamer_if_idle(page)
            return False

        try:
            page.wait_for_timeout(poll_ms)
        except Exception:
            time.sleep(poll_ms / 1000.0)


def wait_for_page_stability(page, timeout_ms: int = 4000):
    """
    Безопасно ожидает завершения навигации и готовности DOM.
    Не выбрасывает исключений при закрытии страницы или таймауте.
    """
    if not page:
        return
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return
        if hasattr(page, "wait_for_load_state"):
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
            time.sleep(0.2)
        _maybe_refresh_streamer_if_idle(page)
    except Exception:
        pass

def wait_for_page_ready(
    page,
    timeout_sec: float = 8.0,
    min_text_len: int = 300,
    wait_selector: Optional[str] = None,
    poll_interval_ms: int = 800,
    require_ready_state: bool = True
) -> Tuple[bool, str]:
    """
    Единое ожидание полной готовности и гидратации страницы (SPA-спиннеры, DOM readyState, опциональный селектор).
    Заменяет разрозненные реализации wait_for_page_hydration / ожиданий готовности.
    Если wait_selector найден — страница считается готовой сразу (селектор = явный сигнал готовности контента):
    это единственный надёжный способ для сайтов, где readyState навсегда 'loading' (career.habr.com).
    """
    if not page:
        return False, "Страница отсутствует (None)"

    if require_ready_state:
        wait_for_page_stability(page, timeout_ms=min(int(timeout_sec * 1000), 5000))

    if wait_selector:
        try:
            page.wait_for_selector(wait_selector, timeout=int(timeout_sec * 1000))
            _maybe_refresh_streamer_if_idle(page)
            return True, "ok"
        except Exception:
            pass

    start = time.time()
    last_reason = "таймаут ожидания готовности страницы"
    while time.time() - start < timeout_sec:
        ok, reason = is_page_loaded(page, min_text_len=min_text_len, check_spinners=True, require_ready_state=require_ready_state)
        if ok:
            _maybe_refresh_streamer_if_idle(page)
            return True, "ok"
        last_reason = reason
        if any(k in reason.lower() for k in ["chrome-error", "http ошибка", "сетевая ошибка", "403 forbidden", "закрыта", "пустая страница"]):
            return False, reason
        try:
            page.wait_for_timeout(poll_interval_ms)
        except Exception:
            time.sleep(poll_interval_ms / 1000.0)

    _maybe_refresh_streamer_if_idle(page)
    ok_final, final_reason = is_page_loaded(page, min_text_len=0, check_spinners=True, require_ready_state=require_ready_state)
    return (ok_final, final_reason if not ok_final else "ok") if min_text_len == 0 else (False, last_reason)

def _try_solve_403_captcha(page) -> bool:
    """HTTP 403 часто — не мёртвый URL, а Cloudflare Turnstile interstitial ('Just a moment').
    Ограниченная попытка существующим решателем чекбокса: клик + ожидание токена/исчезновения
    фрейма. Без 5-минутного ручного wait_for_user_captcha — в headless-автопайплайне
    человека у окна нет. Возвращает True, только если капчи больше нет на странице."""
    try:
        from ats.captcha_solver import is_any_captcha_on_page, solve_robot_verification_or_captcha
        has_cap, reason = is_any_captcha_on_page(page)
        if not has_cap:
            return False
        print(f"[Navigation] HTTP 403 с капчей ({reason}) — пробуем существующий решатель чекбокса...")
        solved, desc = solve_robot_verification_or_captcha(page)
        if solved:
            page.wait_for_timeout(1000)
            still, _ = is_any_captcha_on_page(page)
            if not still:
                print(f"[Navigation] Капча пройдена ({desc}) — повторяем загрузку")
                return True
        print("[Navigation] Капча по чекбоксу не пройдена автоматически — оставляем как HTTP 403")
        return False
    except Exception as e:
        print(f"[Navigation] Попытка решения капчи на HTTP 403 не удалась: {e}")
        return False


def navigate_and_verify(
    page_or_getter: Union[Any, Callable[[], Any]],
    url: str,
    *,
    max_attempts: int = 3,
    timeout_ms: int = 30000,
    wait_until: str = "domcontentloaded",
    commit_fallback: bool = True,
    min_text_len: int = 0,
    hydration_timeout_sec: float = 0.0,
    wait_selector: Optional[str] = None,
    label: str = "страницы"
) -> Tuple[bool, Any, str]:
    """
    Универсальная загрузка URL с повторами при сетевых/DNS-сбоях, восстановлением вкладки,
    фолбэком на wait_until='commit' при таймауте и проверкой фактической загрузки через is_page_loaded().
    Возвращает (success: bool, page, reason: str).
    """
    def resolve_page():
        if callable(page_or_getter) and not hasattr(page_or_getter, "goto"):
            return page_or_getter()
        return page_or_getter

    last_reason = "Неизвестная ошибка загрузки"
    captcha_retry_done = False
    cur_page = resolve_page()

    for attempt in range(1, max_attempts + 1):
        cur_page = resolve_page()
        if not cur_page:
            return False, None, "Страница браузера недоступна"

        try:
            resp = cur_page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            resp_status = getattr(resp, "status", None) if resp is not None else None
            http_error_overridden = False
            if isinstance(resp_status, int) and resp_status >= 400:
                last_reason = f"HTTP {resp_status}"
                has_live, live_reason = _check_http_error_page_has_live_content(
                    cur_page,
                    url=url,
                    http_status=resp_status,
                )
                if has_live:
                    http_error_overridden = True
                    _mark_page_verified_live(cur_page)
                    print(
                        f"[Navigation] {url} вернула {last_reason}, но страница отобразила рабочий контент "
                        f"({live_reason or 'подтверждено LLM'}) — продолжаем."
                    )
                else:
                    if resp_status == 403 and not captcha_retry_done:
                        # Cloudflare Turnstile interstitial: решаем чекбокс и повторяем
                        # загрузку один раз, вместо мгновенного failed.
                        captcha_retry_done = True
                        if attempt < max_attempts and _try_solve_403_captcha(cur_page):
                            continue
                    if resp_status in (403, 404, 410):
                        return False, cur_page, f"Страница недоступна ({last_reason})"
                    if attempt < max_attempts:
                        wait_sec = 3 * attempt
                        print(f"Ответ {last_reason} при загрузке {label} {url} (попытка {attempt}/{max_attempts}). Повтор через {wait_sec}с...")
                        time.sleep(wait_sec)
                        continue
                    return False, cur_page, last_reason

            if hydration_timeout_sec > 0 or wait_selector:
                ok_ready, ready_reason = wait_for_page_ready(
                    cur_page,
                    timeout_sec=max(hydration_timeout_sec, 2.0),
                    min_text_len=min_text_len,
                    wait_selector=wait_selector,
                    # явный wait_selector заменяет проверку readyState (на Habr DCL недостижим)
                    require_ready_state=not wait_selector
                )
            else:
                ok_ready, ready_reason = is_page_loaded(
                    cur_page,
                    min_text_len=min_text_len,
                    check_spinners=False,
                    ignore_http_title=http_error_overridden,
                )

            if ok_ready:
                return True, cur_page, "ok"

            last_reason = ready_reason
            if any(k in ready_reason.lower() for k in ["chrome-error", "сетевая ошибка", "пустая страница"]):
                if attempt < max_attempts:
                    wait_sec = 5 * attempt
                    print(f"{label.capitalize()} не загрузилась ({ready_reason}) {url} (попытка {attempt}/{max_attempts}). Повтор через {wait_sec}с...")
                    time.sleep(wait_sec)
                    continue
            return False, cur_page, ready_reason

        except Exception as e:
            err_str = str(e)
            err_low = err_str.lower()
            last_reason = err_str

            if commit_fallback and "timeout" in err_low and wait_until != "commit":
                try:
                    print(f"Таймаут {wait_until} для {url}, пробуем загрузку по commit...")
                    cur_page.goto(url, wait_until="commit", timeout=timeout_ms)
                    if wait_selector:
                        ok_c, reason_c = wait_for_page_ready(
                            cur_page,
                            timeout_sec=max(hydration_timeout_sec, 60.0),
                            min_text_len=min_text_len,
                            wait_selector=wait_selector,
                            require_ready_state=False
                        )
                    else:
                        wait_for_page_stability(cur_page, timeout_ms=4000)
                        ok_c, reason_c = is_page_loaded(cur_page, min_text_len=min_text_len, check_spinners=False)
                    if ok_c:
                        return True, cur_page, "ok"
                    last_reason = reason_c
                except Exception as e_commit:
                    last_reason = str(e_commit)

            is_net = is_transient_network_error(e)
            is_stale = is_navigation_or_stale_error(e) or "closed" in err_low or "target" in err_low
            if attempt < max_attempts and (is_net or is_stale):
                wait_sec = 5 * attempt if is_net else 2
                print(f"Ошибка загрузки {label} {url} (попытка {attempt}/{max_attempts}): {e}. Повтор через {wait_sec}с...")
                time.sleep(wait_sec)
                continue

            print(f"Ошибка загрузки {label} {url}: {last_reason}")
            return False, resolve_page(), last_reason

    return False, cur_page, last_reason

def _profile_chrome_pids(user_data_dir: str):
    """PID всех процессов Chrome, запущенных с данным user_data_dir (zombie-проверка перед реланчем)."""
    if not user_data_dir:
        return []
    if sys.platform == "win32":
        pids = []
        try:
            target = os.path.abspath(user_data_dir).lower()
            ps_cmd = (
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='chromium.exe'\" "
                "-ErrorAction SilentlyContinue | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=creationflags,
            ).stdout
            for line in out.splitlines():
                pid_s, _, cmd = line.partition("\t")
                cmd_low = cmd.lower()
                if (target in cmd_low or user_data_dir.lower() in cmd_low) and "--user-data-dir=" in cmd_low:
                    try:
                        pids.append(int(pid_s.strip()))
                    except ValueError:
                        pass
        except Exception:
            return []
        return pids

    try:
        out = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_s, _, cmd = line.partition(" ")
        if user_data_dir in cmd and "--user-data-dir=" in cmd and "grep" not in cmd:
            try:
                pids.append(int(pid_s))
            except ValueError:
                pass
    return pids


def hard_reset_browser_session(context, user_data_dir: str):
    """
    Детерминированный сброс браузерной сессии ПЕРЕД реланчем с тем же user_data_dir.

    Почему: если старый persistent context умер (зомби-соединение или реальная гибель Chrome),
    могут остаться живые процессы Chrome этого профиля. Реланч с тем же профилем
    конфликтует с зомби (SingletonLock/профиль), и новое восстановление тоже падает —
    замкнутый цикл «смерть → восстановление → снова смерть». Здесь:
      1) попробуем штатно закрыть старый context (игнорируем ошибки мёртвого соединения);
      2) убьём все процессы Chrome этого профиля (taskkill на Windows; SIGTERM → ожидание → SIGKILL на POSIX);
      3) удалим Singleton-lock файлы (cleanup вызывается агентом отдельно).
    Логирует диагноз смерти: профиль был жив (зомби-контекст) или реально мёртв.
    """
    try:
        if context is not None:
            context.close()
    except Exception:
        pass

    pids = _profile_chrome_pids(user_data_dir)
    if pids:
        print(f"[BROWSER RESET] Зомби-контекст: Chrome-процесс профиля был жив (pid {pids}); убиваю перед реланчем...")
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            for pid in pids:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        creationflags=creationflags,
                    )
                except Exception:
                    pass
            time.sleep(0.5)
        else:
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
            deadline = time.time() + 5
            while time.time() < deadline:
                alive = _profile_chrome_pids(user_data_dir)
                if not alive:
                    break
                time.sleep(0.3)
            alive = _profile_chrome_pids(user_data_dir)
            if alive:
                print(f"[BROWSER RESET] Процессы не вышли за 5с — SIGKILL {alive}")
                sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
                for pid in alive:
                    try:
                        os.kill(pid, sigkill)
                    except Exception:
                        pass
                time.sleep(0.5)
    else:
        print("[BROWSER RESET] Chrome профиля реально мёртв (не зомби) — чистый реланч.")

    # Сохраняем доказательства смерти: Chrome обрезает chrome_debug.log при каждом запуске,
    # поэтому перед реланчем переименуем лог умершего процесса в chrome_debug.last.log.
    try:
        dbg = os.path.join(user_data_dir, "chrome_debug.log")
        if os.path.exists(dbg):
            os.replace(dbg, os.path.join(user_data_dir, "chrome_debug.last.log"))
    except Exception:
        pass


def arm_macos_early_hide(user_data_dir, headless: bool) -> None:
    """Готовит macOS-защиту фокуса ДО headed-лаунча Chrome-агента.

    Вызывается до launch_persistent_context: запускает раннее скрытие окна —
    alpha=0 гасится сразу после появления браузерного процесса, до первого
    рендера, чтобы окно не мелькало на рабочем столе и не уводило фокус.
    Скрытое окно не может стать frontmost (проверено эмпирически), поэтому
    перехвата фокуса пользователя не происходит.
    """
    if sys.platform != "darwin" or headless or not user_data_dir:
        return
    from auth.auth_verifier import _schedule_early_hide
    _schedule_early_hide(user_data_dir)


def hide_agent_window(context, logger=print, user_data_dir: Optional[str] = None):
    """
    Скрывает окна рабочего Chrome агента на macOS, не давая им дублировать
    CDP-трансляцию в Studio UI на рабочем столе.

    Механизм (macOS): скрытие по PID Chrome-процесса с данным --user-data-dir
    (CGS alpha=0 без TCC-прав, fallback System Events) — тот же проверенный
    механизм, что в auth/auth_verifier.py (режим Gmail): `_hide_macos_chrome_by_pid`
    + отложенные повторы + повторное скрытие на каждое новое окно контекста.

    Почему не offscreen через CDP на macOS: Chrome на macOS отказывается держать окна
    полностью за экраном при CDP `Browser.setWindowBounds` — позиция клампится
    (эмпирически: left:-3200/-9999 -> кламп в -819), minimized через CDP не применяется.
    Offscreen-CDP оставлен только как fallback для не-macOS платформ.
    На macOS window подавляется launch-флагами `--window-position=-3200,-3200
    --start-minimized` (окно не появляется on-screen — проверено эмпирически на
    macOS 27) плюс CGS alpha=0 как запасной контур.

    На macOS user_data_dir обязателен: по нему находится PID именно агентского
    Chrome (личный Chrome пользователя с другим профилем не затрагивается).
    Вызывается после каждого лаунча/реланча агентного браузера (headed режим).
    """
    if context is None:
        return
    if sys.platform == "darwin" and user_data_dir:
        from auth.auth_verifier import (
            _find_chrome_browser_pid,
            _hide_macos_chrome_by_pid,
            _start_macos_hide_watchdog,
        )
        abs_dir = os.path.abspath(user_data_dir)
        pid = None
        for _ in range(12):
            pid = _find_chrome_browser_pid(abs_dir)
            if pid:
                break
            time.sleep(0.05)
        hidden = _hide_macos_chrome_by_pid(pid, abs_dir)

        # Постоянный watchdog перескрытия — общий механизм auth_verifier
        # (Chrome сам может снова активировать окно: новые вкладки, bring_to_front).
        _start_macos_hide_watchdog(abs_dir, pid)
        if hidden or pid:
            logger(f"[BROWSER] Окно агента скрыто (PID {pid}) + watchdog перескрытия — трансляция CDP продолжается.")
        else:
            logger("[BROWSER] Не найден Chrome-процесс агента — окно может остаться видимым.")
        return
    hidden = 0
    try:
        pages = list(context.pages)
    except Exception:
        pages = []
    for page in pages:
        try:
            if page.is_closed():
                continue
            cdp = context.new_cdp_session(page)
            try:
                info = cdp.send("Target.getTargetInfo")
                tid = info["targetInfo"]["targetId"]
                win = cdp.send("Browser.getWindowForTarget", {"targetId": tid})
                cdp.send("Browser.setWindowBounds", {
                    "windowId": win["windowId"],
                    "bounds": {"left": -3200, "top": 0, "width": 1080, "height": 900},
                })
                hidden += 1
            finally:
                try:
                    cdp.detach()
                except Exception:
                    pass
        except Exception as e:
            logger(f"[BROWSER] Не удалось скрыть окно агента: {str(e)[:120]}")
    if hidden:
        logger(f"[BROWSER] Окна агента скрыты за экраном ({hidden}) — трансляция CDP продолжается.")


def apply_stealth(page) -> None:
    """
    Применяет playwright-stealth к странице с отключённым `iframe_content_window=False`.

    Почему `iframe_content_window=False` обязателен:
    эвейжн `iframe.contentWindow.js` в playwright-stealth перехватывает setter `iframe.srcdoc`
    у ещё не вставленных в DOM iframe и навсегда подменяет `iframe.contentWindow` на
    `new Proxy(window, ...)` (верхнее окно!). Скрипты фингерпринтинга (FingerprintJS на hh.ru и др.)
    создают скрытый `<iframe srcdoc="...">` для замера шрифтов и пишут
    `iframe.contentWindow.document.body.style.width = '4000px'`, что через этот Proxy
    растягивает `document.body` ОСНОВНОЙ страницы до 4000px и уводит весь интерфейс за правый край
    вьюпорта 1080px (белый экран в Studio и провал Vision-аудита).
    """
    if page is None:
        return
    from playwright_stealth import Stealth
    Stealth(iframe_content_window=False).apply_stealth_sync(page)


def launch_persistent_context_prefer_system_chrome(playwright_instance, **kwargs):
    """
    Запускает persistent context Playwright без появления всплывающих окон и перехвата фокуса.

    - В headless-режиме (по умолчанию для всех рабочих этапов кроме Gmail) используется
      Playwright Chromium (`channel="chromium"`, `--headless=new`, актуальный движок 159+):
      0 окон, 0 иконок в Dock, 0 перехватов фокуса, НЕ убивается macOS BTM (в отличие от
      headless системного `Google Chrome.app`, который loginwindow/BTM force-quit'ит через ~36с),
      при этом CDP Screencast и загрузка CV (включая Greenhouse S1/S3) работают штатно.
    - В явном headed-режиме (`headless=False`) запускается системный Chrome (`channel="chrome"`)
      с подавлением окна (`--start-minimized`, без конфликтующего `--start-maximized`) и скрытием
      через `arm_macos_early_hide` + `hide_agent_window`.
    """
    is_headless = bool(kwargs.get("headless", False))
    raw_args = list(kwargs.get("args") or [])

    if is_headless:
        clean_args = [a for a in raw_args if a not in ("--start-maximized", "--start-minimized")]
        kwargs["args"] = clean_args
        try:
            return playwright_instance.chromium.launch_persistent_context(
                channel="chromium", **kwargs
            )
        except Exception as e:
            print(f"[BROWSER] Playwright channel='chromium' недоступен ({e}) — fallback на стандартный Chromium.")
            return playwright_instance.chromium.launch_persistent_context(**kwargs)

    # Headed-режим (отладка / явный AGENT_HEADLESS=0): на macOS готовим раннее скрытие
    # и убираем конфликтующий --start-maximized, оставляя только --start-minimized.
    arm_macos_early_hide(kwargs.get("user_data_dir"), False)
    if sys.platform == "darwin":
        clean_args = [a for a in raw_args if a not in ("--start-maximized", "--start-minimized")]
        clean_args.append("--start-minimized")
        kwargs["args"] = clean_args
    try:
        ctx = playwright_instance.chromium.launch_persistent_context(
            channel="chrome", **kwargs
        )
    except Exception as e:
        print(f"[BROWSER] Системный Chrome недоступен ({e}) — fallback на Playwright Chromium.")
        ctx = playwright_instance.chromium.launch_persistent_context(**kwargs)
    hide_agent_window(ctx, user_data_dir=kwargs.get("user_data_dir"))
    return ctx


def patch_playwright_resilience():
    """
    Устанавливает глобальную защиту Playwright (Page, ElementHandle, Locator)
    от ошибок сброса execution context и фоновых навигаций.
    """
    global _IS_PATCHED
    if _IS_PATCHED:
        return

    _orig_page_query_selector = Page.query_selector
    _orig_page_query_selector_all = Page.query_selector_all
    _orig_page_inner_text = Page.inner_text
    _orig_page_content = Page.content
    _orig_page_evaluate = Page.evaluate
    _orig_page_wait_for_timeout = Page.wait_for_timeout

    @functools.wraps(_orig_page_wait_for_timeout)
    def resilient_page_wait_for_timeout(self, timeout_ms, *args, **kwargs):
        try:
            if hasattr(self, "is_closed") and self.is_closed():
                time.sleep(timeout_ms / 1000.0)
                return
            remaining = int(timeout_ms or 0)
            if remaining > 3000:
                while remaining > 0:
                    chunk = min(remaining, 3000)
                    _orig_page_wait_for_timeout(self, chunk, *args, **kwargs)
                    remaining -= chunk
                    _maybe_refresh_streamer_if_idle(self)
                return
            res = _orig_page_wait_for_timeout(self, timeout_ms, *args, **kwargs)
            if remaining >= 800:
                _maybe_refresh_streamer_if_idle(self)
            return res
        except Exception as e:
            if is_navigation_or_stale_error(e) or "target" in str(e).lower() or "closed" in str(e).lower():
                time.sleep(timeout_ms / 1000.0)
                return
            raise

    def _call_page_with_resilience(page, fn, default_value):
        for attempt in range(3):
            try:
                if page.is_closed():
                    return default_value
                return fn()
            except Exception as e:
                if _is_target_closed_error(e) or page.is_closed():
                    return default_value
                if is_renderer_crash_error(e):
                    # Краш рендерера не восстанавливается повтором на той же вкладке —
                    # пробрасываем, чтобы агент восстановил страницу новой вкладкой.
                    raise
                if is_navigation_or_stale_error(e):
                    wait_for_page_stability(page)
                    if attempt == 2:
                        return default_value
                else:
                    raise

    @functools.wraps(_orig_page_query_selector)
    def resilient_page_query_selector(self, selector, *args, **kwargs):
        return _call_page_with_resilience(
            self, lambda: _orig_page_query_selector(self, selector, *args, **kwargs), None
        )

    @functools.wraps(_orig_page_query_selector_all)
    def resilient_page_query_selector_all(self, selector, *args, **kwargs):
        return _call_page_with_resilience(
            self, lambda: _orig_page_query_selector_all(self, selector, *args, **kwargs), []
        )

    @functools.wraps(_orig_page_inner_text)
    def resilient_page_inner_text(self, selector, *args, **kwargs):
        return _call_page_with_resilience(
            self, lambda: _orig_page_inner_text(self, selector, *args, **kwargs), ""
        )

    @functools.wraps(_orig_page_content)
    def resilient_page_content(self, *args, **kwargs):
        return _call_page_with_resilience(
            self, lambda: _orig_page_content(self, *args, **kwargs), ""
        )

    @functools.wraps(_orig_page_evaluate)
    def resilient_page_evaluate(self, expression, *args, **kwargs):
        return _call_page_with_resilience(
            self, lambda: _orig_page_evaluate(self, expression, *args, **kwargs), None
        )

    Page.query_selector = resilient_page_query_selector
    Page.query_selector_all = resilient_page_query_selector_all
    Page.inner_text = resilient_page_inner_text
    Page.content = resilient_page_content
    Page.evaluate = resilient_page_evaluate
    Page.wait_for_timeout = resilient_page_wait_for_timeout

    _orig_el_query_selector = ElementHandle.query_selector
    _orig_el_query_selector_all = ElementHandle.query_selector_all
    _orig_el_is_visible = ElementHandle.is_visible
    _orig_el_is_disabled = ElementHandle.is_disabled
    _orig_el_inner_text = ElementHandle.inner_text
    _orig_el_get_attribute = ElementHandle.get_attribute
    _orig_el_scroll = ElementHandle.scroll_into_view_if_needed

    @functools.wraps(_orig_el_query_selector)
    def resilient_el_query_selector(self, selector, *args, **kwargs):
        try:
            return _orig_el_query_selector(self, selector, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return None
            raise

    @functools.wraps(_orig_el_query_selector_all)
    def resilient_el_query_selector_all(self, selector, *args, **kwargs):
        try:
            return _orig_el_query_selector_all(self, selector, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return []
            raise

    @functools.wraps(_orig_el_is_visible)
    def resilient_el_is_visible(self, *args, **kwargs):
        try:
            return _orig_el_is_visible(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return False
            raise

    @functools.wraps(_orig_el_is_disabled)
    def resilient_el_is_disabled(self, *args, **kwargs):
        try:
            return _orig_el_is_disabled(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return True
            raise

    @functools.wraps(_orig_el_inner_text)
    def resilient_el_inner_text(self, *args, **kwargs):
        try:
            return _orig_el_inner_text(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return ""
            raise

    @functools.wraps(_orig_el_get_attribute)
    def resilient_el_get_attribute(self, name, *args, **kwargs):
        try:
            return _orig_el_get_attribute(self, name, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return None
            raise

    @functools.wraps(_orig_el_scroll)
    def resilient_el_scroll(self, *args, **kwargs):
        try:
            return _orig_el_scroll(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return None
            raise

    ElementHandle.query_selector = resilient_el_query_selector
    ElementHandle.query_selector_all = resilient_el_query_selector_all
    ElementHandle.is_visible = resilient_el_is_visible
    ElementHandle.is_disabled = resilient_el_is_disabled
    ElementHandle.inner_text = resilient_el_inner_text
    ElementHandle.get_attribute = resilient_el_get_attribute
    ElementHandle.scroll_into_view_if_needed = resilient_el_scroll

    _orig_loc_is_visible = Locator.is_visible
    _orig_loc_inner_text = Locator.inner_text
    _orig_loc_count = Locator.count

    @functools.wraps(_orig_loc_is_visible)
    def resilient_loc_is_visible(self, *args, **kwargs):
        try:
            return _orig_loc_is_visible(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return False
            raise

    @functools.wraps(_orig_loc_inner_text)
    def resilient_loc_inner_text(self, *args, **kwargs):
        try:
            return _orig_loc_inner_text(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return ""
            raise

    @functools.wraps(_orig_loc_count)
    def resilient_loc_count(self, *args, **kwargs):
        try:
            return _orig_loc_count(self, *args, **kwargs)
        except Exception as e:
            if is_navigation_or_stale_error(e):
                return 0
            raise

    Locator.is_visible = resilient_loc_is_visible
    Locator.inner_text = resilient_loc_inner_text
    Locator.count = resilient_loc_count

    _IS_PATCHED = True

patch_playwright_resilience()
