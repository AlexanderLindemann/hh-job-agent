#!/usr/bin/env python3
import os
import sys
import time
import json
import re
import random
import urllib.parse
import urllib.request
import argparse
from datetime import datetime
from playwright.sync_api import sync_playwright

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from auth.linkedin_login import is_linkedin_logged_in, LINKEDIN_USER_DATA_DIR
from auth.auth_verifier import launch_auth_browser
from playwright_stealth import Stealth
from ats.ats_handler import apply_to_external_site, dismiss_cookie_banners, ensure_active_page
from ats.captcha_solver import check_and_solve_captcha, notify_macos
from core.logger import log_application
from ats.vision_inspector import audit_submission_visual_proof, diagnose_and_unblock_overlay
from core.browser_streamer import BrowserStreamer
from core import browser_resilience
from core.llm import (
    get_llm_client,
    analyze_linkedin_vacancy,
    answer_screening_question,
    is_technical_question,
    llm_find_linkedin_expand_button,
    llm_analyze_linkedin_external_modal,
    format_custom_cover_letter,
    ensure_vacancy_in_cover_letter,
)
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.islink(lock_file):
        try:
            target = os.readlink(lock_file)
            parts = target.split("-")
            if len(parts) >= 2 and parts[-1].isdigit():
                pid = int(parts[-1])
                os.kill(pid, 0)
                return
        except OSError:
            pass
    for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lock_file = os.path.join(data_dir, fname)
        if os.path.exists(lock_file) or os.path.islink(lock_file):
            try:
                os.remove(lock_file)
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
    except Exception as e:
        print(f"Ошибка чтения {path}: {e}")
        return default

def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения {path}: {e}")

def notify_user_macos(title, message):
    try:
        notify_macos(title, message)
    except Exception:
        pass

_RIGHT_PANE_FINDER_JS = """
function findJobCardsCount(root) {
    if (!root) return 0;
    return root.querySelectorAll('[componentkey*="job-card-component-ref-"], .job-card-container').length;
}

function findLinkedInRightPane() {
    const classic = document.querySelector(
        '.jobs-search__job-details, .scaffold-layout__detail, .jobs-details__main-content, .jobs-details'
    );
    if (classic && classic.clientHeight > 120 && findJobCardsCount(classic) <= 1) {
        return classic;
    }

    const cards = Array.from(document.querySelectorAll(
        '[role="button"][componentkey*="job-card-component-ref-"], .job-card-container'
    ));

    if (cards.length >= 2) {
        const firstCard = cards[0];
        const lastCard = cards[cards.length - 1];
        let leftRoot = firstCard.parentElement;
        while (leftRoot && !leftRoot.contains(lastCard)) {
            leftRoot = leftRoot.parentElement;
        }
        let branch = leftRoot;
        while (branch && branch.parentElement && branch.parentElement !== document.body && branch.parentElement !== document.documentElement) {
            const parent = branch.parentElement;
            const leftRect = branch.getBoundingClientRect();
            const siblings = Array.from(parent.children).filter(ch => {
                if (ch === branch) return false;
                if (findJobCardsCount(ch) > 0) return false;
                const r = ch.getBoundingClientRect();
                if (r.width < 200 || r.height < 150) return false;
                return r.left >= leftRect.right - 30 || (ch.innerText || '').includes('About the job');
            });
            if (siblings.length > 0) {
                siblings.sort((a, b) => (b.clientWidth * b.clientHeight) - (a.clientWidth * a.clientHeight));
                return siblings[0];
            }
            branch = parent;
        }
    }

    const totalCards = cards.length;
    const detailAnchor =
        document.querySelector('div[id*="JobDetails_AboutTheJob"], #job-details, [data-view-name*="job-detail"]') ||
        document.querySelector('button[aria-label*="Easy Apply" i]:not([aria-label*="Filter"]), a[aria-label*="Apply on company website" i]');

    let anchor = detailAnchor;
    if (!anchor) {
        const all = Array.from(document.querySelectorAll('div, section, article, main, h1, h2, h3, p, span'));
        for (let i = all.length - 1; i >= 0; i--) {
            const el = all[i];
            if (findJobCardsCount(el) === 0 && (el.innerText || '').includes('About the job')) {
                anchor = el;
                break;
            }
        }
    }

    if (anchor) {
        let cur = anchor;
        while (cur && cur.parentElement && cur.parentElement !== document.body && cur.parentElement !== document.documentElement) {
            const parent = cur.parentElement;
            if (totalCards >= 2 && findJobCardsCount(parent) >= 2) {
                break;
            }
            cur = parent;
        }
        if (cur && cur !== document.documentElement && (totalCards < 2 || findJobCardsCount(cur) === 0)) {
            return cur;
        }
    }

    if (totalCards >= 2) {
        return null;
    }
    return document.querySelector('main') || document.body;
}

function findRightPaneDescriptionRoot(rightPane) {
    if (!rightPane) return null;
    const direct = rightPane.querySelector(
        'div[id*="JobDetails_AboutTheJob"], #job-details, article, .jobs-description, .jobs-description__content'
    );
    if (direct && (direct.innerText || '').trim().length > 60) {
        return direct;
    }

    const headings = Array.from(rightPane.querySelectorAll('h1, h2, h3, h4, p, span, div'));
    const aboutHeading = headings.find(el => {
        const t = (el.innerText || '').trim().toLowerCase();
        return (t === 'about the job' || t === 'о вакансии') && el.children.length <= 2;
    });
    if (aboutHeading) {
        let cur = aboutHeading.parentElement;
        while (cur && cur !== rightPane && cur !== document.body) {
            const txtLen = (cur.innerText || '').trim().length;
            const hasTopControls = !!cur.querySelector('a[href*="/company/"], button[aria-label*="Easy Apply" i], a[aria-label*="Apply on company website" i]');
            if (hasTopControls) break;
            if (txtLen >= 100) {
                return cur;
            }
            cur = cur.parentElement;
        }
    }

    const inner = Array.from(rightPane.querySelectorAll('div, section, article'));
    for (let i = inner.length - 1; i >= 0; i--) {
        const txt = (inner[i].innerText || '').trim();
        if ((txt.includes('About the job') || txt.includes('О вакансии')) && txt.length > 80) {
            return inner[i];
        }
    }
    return null;
}

function findRightPaneScrollTarget() {
    const rightPane = findLinkedInRightPane();
    if (!rightPane) return { target: null, useDoc: false };

    const descEl = findRightPaneDescriptionRoot(rightPane) || rightPane;

    const isScrollableContainer = (el, allowPlainRightPane) => {
        if (!el || el === document.body || el === document.documentElement) return false;
        if (findJobCardsCount(el) !== 0) return false;
        if (el.clientHeight <= 120 || el.scrollHeight <= el.clientHeight + 20) return false;
        const overflowY = window.getComputedStyle(el).overflowY;
        return overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay' || (allowPlainRightPane && el === rightPane);
    };

    let cur = descEl;
    while (cur && cur !== document.body && cur !== document.documentElement) {
        if (isScrollableContainer(cur, true)) {
            return { target: cur, useDoc: false };
        }
        if (cur === rightPane) break;
        cur = cur.parentElement;
    }

    const descendants = Array.from(rightPane.querySelectorAll('div, section, article, main'))
        .filter(el => isScrollableContainer(el, false))
        .sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
    if (descendants.length > 0) {
        return { target: descendants[0], useDoc: false };
    }

    const docEl = document.scrollingElement || document.documentElement;
    const rightRect = rightPane.getBoundingClientRect();
    if (docEl && docEl.scrollHeight > docEl.clientHeight + 20 && (findJobCardsCount(document) === 0 || rightRect.bottom > window.innerHeight - 20)) {
        return { target: docEl, useDoc: true };
    }
    return { target: null, useDoc: false };
}
"""


def _collect_linkedin_job_cards(page):
    """Собирает карточки вакансий в порядке отображения в выдаче LinkedIn."""
    return page.evaluate("""() => {
        const items = [];
        const allButtons = Array.from(document.querySelectorAll('[role="button"]')).filter(el => {
            const compKey = el.getAttribute('componentkey') || '';
            return compKey.includes('job-card-component-ref-');
        });

        if (allButtons.length > 0) {
            allButtons.forEach((b, idx) => {
                b.setAttribute('data-agent-card-idx', String(idx));
                const compKey = b.getAttribute('componentkey') || '';
                const m = compKey.match(/job-card-component-ref-(\\d+)/) || compKey.match(/(\\d+)/);
                const jobId = m ? m[1] : '';

                const lines = (b.innerText || '').split('\\n').map(l => l.trim()).filter(Boolean);
                let title = lines[0] || '';
                let company = lines[1] || '';
                if (title.startsWith('Selected,') && lines.length > 2) {
                    title = lines[1];
                    company = lines[2];
                }
                const hasEasyApply = (b.innerText || '').includes('Easy Apply');
                items.push({
                    idx: idx,
                    job_id: jobId,
                    component_key: compKey,
                    url: jobId ? `https://www.linkedin.com/jobs/view/${jobId}/` : '',
                    title: title,
                    company: company,
                    has_easy_apply: hasEasyApply,
                    mode: 'sdui_button'
                });
            });
            return items;
        }

        const seen = new Set();
        const links = document.querySelectorAll('a[href*="/jobs/view/"], a[data-control-id]');
        for (const a of links) {
            let href = a.getAttribute('href') || '';
            if (!href.includes('/jobs/view/')) continue;
            href = href.split('?')[0];
            if (seen.has(href)) continue;
            seen.add(href);

            const card = a.closest('.job-card-container, li');
            let title = (a.innerText || '').trim().replace(/\\s+/g, ' ');
            let company = '';
            let hasEasyApply = false;
            if (card) {
                const compEl = card.querySelector('.job-card-container__primary-description, .artdeco-entity-lockup__subtitle, a[href*="/company/"]');
                if (compEl) company = compEl.innerText.trim();
                const ea = card.querySelector('.job-card-container__apply-method, [aria-label*="Easy Apply"]');
                if (ea || (card.innerText || '').includes('Easy Apply')) hasEasyApply = true;
            }
            const m = href.match(/view\\/(\\d+)/);
            const jId = m ? m[1] : '';
            items.push({
                idx: items.length,
                job_id: jId,
                component_key: '',
                url: href,
                title: title,
                company: company,
                has_easy_apply: hasEasyApply,
                mode: 'classic_link'
            });
        }
        return items;
    }""")


def _scroll_linkedin_left_list_once(page):
    """Прокручивает строго контейнер левого списка карточек для подгрузки следующей порции."""
    try:
        return bool(page.evaluate("""() => {
            const cards = Array.from(document.querySelectorAll('[role="button"]')).filter(el => {
                const compKey = el.getAttribute('componentkey') || '';
                return compKey.includes('job-card-component-ref-');
            });
            if (!cards.length) return false;

            let cur = cards[cards.length - 1].parentElement;
            while (cur && cur !== document.body && cur !== document.documentElement) {
                const style = window.getComputedStyle(cur);
                const overflowY = style.overflowY;
                const isScrollable = (overflowY === 'auto' || overflowY === 'scroll' || cur.scrollHeight > cur.clientHeight + 40) && cur.clientHeight > 200;
                const containsRightPane = !!cur.querySelector('div[id*="JobDetails_AboutTheJob"], #job-details');
                if (isScrollable && !containsRightPane) {
                    const before = cur.scrollTop;
                    const step = Math.max(cur.clientHeight || 600, 600);
                    cur.scrollBy({ top: step, behavior: 'instant' });
                    return cur.scrollTop > before;
                }
                cur = cur.parentElement;
            }
            return false;
        }"""))
    except Exception:
        return False


def _read_right_pane_state(page):
    """Читает сигнатуру, заголовок, статус загрузки и длину описания строго из правой панели."""
    return page.evaluate(f"""() => {{
        {_RIGHT_PANE_FINDER_JS}
        const rightPane = findLinkedInRightPane();
        if (!rightPane) return {{ foundRightPane: false, isBusy: true, sig: '', title: '', company: '', textLen: 0, descLen: 0, jobIds: [] }};

        const busyEls = Array.from(rightPane.querySelectorAll(
            '[aria-busy="true"], [role="progressbar"], .spinner, .loading, [class*="skeleton" i], [class*="loader" i]'
        ));
        const isBusy = busyEls.some(el => {{
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) return false;
            const s = window.getComputedStyle(el);
            return s.display !== 'none' && s.visibility !== 'hidden';
        }});

        const titleEl = Array.from(rightPane.querySelectorAll('.job-details-jobs-unified-top-card__job-title, h1, a[href*="/jobs/view/"], h2'))
            .find(el => {{
                const t = (el.innerText || '').trim();
                const tl = t.toLowerCase();
                return t.length > 0 && !tl.includes('notification') && tl !== 'about the job';
            }});
        const title = titleEl ? (titleEl.innerText || '').trim() : '';

        const compEl = Array.from(rightPane.querySelectorAll('a[href*="/company/"], .job-details-jobs-unified-top-card__company-name'))
            .find(el => (el.innerText || '').trim().length > 0);
        const company = compEl ? (compEl.innerText || '').trim() : '';

        const descRoot = findRightPaneDescriptionRoot(rightPane);
        const desc = descRoot ? (descRoot.innerText || '').trim() : '';
        const wholeLen = (rightPane.innerText || '').trim().length;
        const links = Array.from(rightPane.querySelectorAll('a[href*="/jobs/view/"]'))
            .map(a => a.getAttribute('href') || '');
        const jobIds = [];
        for (const href of links) {{
            const m = href.match(/\\/view\\/(\\d+)/);
            if (m) jobIds.push(m[1]);
        }}
        return {{
            foundRightPane: true,
            isBusy: isBusy,
            sig: `${{title}}||${{company}}||${{desc.slice(0, 180)}}`,
            title: title,
            company: company,
            textLen: wholeLen,
            descLen: desc.length,
            jobIds: jobIds,
        }};
    }}""")


def _reset_right_pane_scroll(page):
    """Возвращает прокрутку правой панели описания в начало при открытии новой карточки."""
    try:
        page.evaluate(f"""() => {{
            {_RIGHT_PANE_FINDER_JS}
            const found = findRightPaneScrollTarget();
            if (found && found.target) {{
                found.target.scrollTop = 0;
            }}
        }}""")
    except Exception:
        pass


def _wait_for_right_pane_description(page, max_wait_ms: int = 12000):
    """Динамически ожидает завершения загрузки описания вакансии в правой панели без фиксированных снов."""
    start = time.time()
    max_sec = max_wait_ms / 1000.0
    while time.time() - start < max_sec:
        browser_resilience.wait_for_visual_settle(page, min_quiet_ms=200, max_wait_ms=2000, poll_ms=200)
        st = _read_right_pane_state(page)
        if st.get("foundRightPane") and not st.get("isBusy") and st.get("descLen", 0) >= 60:
            return True
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)
    return False


def _open_sdui_job_card_and_wait(page, card_item):
    """Открывает карточку вакансии в левом списке и ждёт полной загрузки правой панели и блока описания."""
    comp_key = card_item.get("component_key", "")
    card_idx = card_item.get("idx")
    job_id = card_item.get("job_id", "")

    prev_state = _read_right_pane_state(page)
    prev_sig = prev_state.get("sig", "")

    clicked = page.evaluate("""(data) => {
        let el = null;
        if (data.component_key) {
            el = document.querySelector(`[componentkey="${CSS.escape(data.component_key)}"]`);
        }
        if (!el && data.job_id) {
            el = document.querySelector(`[role="button"][componentkey*="job-card-component-ref-${CSS.escape(data.job_id)}"]`);
        }
        if (!el && data.idx !== null && data.idx !== undefined) {
            el = document.querySelector(`[data-agent-card-idx="${data.idx}"]`);
        }
        if (el) {
            el.scrollIntoView({ behavior: 'instant', block: 'nearest' });
            el.click();
            return true;
        }
        return false;
    }""", {"component_key": comp_key, "idx": card_idx, "job_id": job_id})

    if not clicked:
        return False

    fallback_clicked = False
    for attempt in range(60):
        try:
            page.wait_for_timeout(250)
        except Exception:
            time.sleep(0.25)

        cur_state = _read_right_pane_state(page)
        if not cur_state.get("foundRightPane") or cur_state.get("isBusy"):
            continue
        cur_sig = cur_state.get("sig", "")
        has_desc = cur_state.get("descLen", 0) >= 60 or cur_state.get("textLen", 0) >= 220
        pane_link_matches = bool(job_id and job_id in (cur_state.get("jobIds") or []))
        card_title = (card_item.get("title") or "").strip().lower()
        card_company = (card_item.get("company") or "").strip().lower()
        cur_title = (cur_state.get("title") or "").strip().lower()
        cur_company = (cur_state.get("company") or "").strip().lower()
        title_matches = bool(card_title and cur_title and (card_title in cur_title or cur_title in card_title))
        preselected_first_matches = bool(
            card_idx == 0
            and has_desc
            and title_matches
            and (not card_company or not cur_company or card_company in cur_company or cur_company in card_company)
        )

        if has_desc and (pane_link_matches or preselected_first_matches or (cur_sig and cur_sig != prev_sig)):
            browser_resilience.wait_for_visual_settle(page, min_quiet_ms=200, max_wait_ms=1500, poll_ms=150)
            _reset_right_pane_scroll(page)
            return True

        if attempt == 8 and not fallback_clicked:
            fallback_clicked = True
            try:
                loc = None
                if comp_key:
                    loc = page.locator(f'[componentkey={json.dumps(comp_key)}]').first
                elif card_idx is not None:
                    loc = page.locator(f'[data-agent-card-idx="{card_idx}"]').first
                if loc and loc.count() > 0:
                    loc.click(timeout=1500)
            except Exception:
                pass

    _reset_right_pane_scroll(page)
    return True


def _collect_right_pane_expand_candidates(page):
    """Собирает видимые интерактивные элементы и превью описания из правой панели для LLM."""
    return page.evaluate(f"""() => {{
        document.querySelectorAll('[data-agent-expand-id]').forEach(el => el.removeAttribute('data-agent-expand-id'));
        {_RIGHT_PANE_FINDER_JS}
        const rightPane = findLinkedInRightPane();
        if (!rightPane) return {{ descPreview: '', candidates: [] }};

        let descRoot = findRightPaneDescriptionRoot(rightPane);

        const descFull = ((descRoot || rightPane).innerText || '').trim();
        const descPreview = descFull.length > 1300
            ? (descFull.slice(0, 750) + '\\n...\\n' + descFull.slice(-500))
            : descFull;

        const isVisibleBox = (el) => {{
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 1 && rect.height > 1;
        }};

        const rawEls = [];
        const seen = new Set();
        const addEl = (el) => {{
            if (!el || seen.has(el) || !isVisibleBox(el)) return;
            seen.add(el);
            rawEls.push(el);
        }};

        // 1. Все кликабельные элементы внутри блока описания (включая inline span с cursor:pointer)
        if (descRoot) {{
            descRoot.querySelectorAll('button, [role="button"], a, [data-testid="expandable-text-button"], [tabindex="0"], span, div').forEach(el => {{
                const tag = el.tagName.toLowerCase();
                const isSemantic = el.matches('button, [role="button"], a, [data-testid="expandable-text-button"], [tabindex="0"]');
                const cursor = window.getComputedStyle(el).cursor;
                const txtLen = (el.innerText || el.textContent || '').trim().length;
                if (isSemantic || (cursor === 'pointer' && txtLen > 0 && txtLen <= 60)) {{
                    addEl(el);
                }}
            }});
        }}

        // 2. Все явные кнопки/ссылки в правой панели
        rightPane.querySelectorAll('button, [role="button"], a, [data-testid="expandable-text-button"]').forEach(addEl);

        // Убираем вложенные дочерние элементы, если их родитель уже в списке
        const filtered = rawEls.filter(el => !rawEls.some(other => other !== el && other.contains(el)));

        const candidates = [];
        filtered.slice(0, 25).forEach((el) => {{
            const id = candidates.length;
            el.setAttribute('data-agent-expand-id', String(id));
            const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
            const aria = (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
            const inDesc = !!(descRoot && descRoot.contains(el));
            const parentTxt = ((el.parentElement && el.parentElement.innerText) || '').replace(/\\s+/g, ' ').trim();
            candidates.push({{
                id: id,
                tag: el.tagName.toLowerCase(),
                role: el.getAttribute('role') || '',
                text: txt.slice(0, 80),
                aria_label: aria.slice(0, 100),
                aria_expanded: el.getAttribute('aria-expanded') || '',
                in_description_block: inDesc,
                nearby_context: parentTxt.slice(-140),
            }});
        }});

        return {{ descPreview: descPreview, candidates: candidates }};
    }}""")


def _expand_right_pane_description(page, llm_client, model_name):
    """Через LLM определяет и нажимает кнопку раскрытия полного описания ('more' / 'Show more') в правой панели."""
    try:
        snapshot = _collect_right_pane_expand_candidates(page)
        candidates = (snapshot or {}).get("candidates") or []
        desc_preview = (snapshot or {}).get("descPreview") or ""
        if not candidates:
            return False

        decision = llm_find_linkedin_expand_button(
            client=llm_client,
            model_name=model_name,
            desc_preview=desc_preview,
            candidates=candidates,
        )
        if decision is None:
            print("[LLM] Не удалось определить кнопку раскрытия описания — продолжаем без эвристик.")
            return False

        if not decision.get("should_click"):
            return False

        target_id = decision.get("target_id")
        try:
            target_id_int = int(target_id) if target_id is not None else None
        except (TypeError, ValueError):
            target_id_int = None

        matched = next((c for c in candidates if c.get("id") == target_id_int), None)
        if not matched:
            return False

        btn_label = matched.get("text") or matched.get("aria_label") or f"id={target_id_int}"

        before_len = (_read_right_pane_state(page) or {}).get("descLen", 0)
        clicked = False
        try:
            loc = page.locator(f'[data-agent-expand-id="{target_id_int}"]').first
            if loc.count() > 0:
                try:
                    loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                loc.click(timeout=2000)
                clicked = True
        except Exception:
            pass

        if not clicked:
            clicked = bool(page.evaluate("""(tid) => {
                const el = document.querySelector(`[data-agent-expand-id="${tid}"]`);
                if (el) { el.click(); return true; }
                return false;
            }""", target_id_int))

        if clicked:
            for _ in range(12):
                try:
                    page.wait_for_timeout(250)
                except Exception:
                    time.sleep(0.25)
                after_len = (_read_right_pane_state(page) or {}).get("descLen", 0)
                btn_still_collapsed = bool(page.evaluate("""(tid) => {
                    const el = document.querySelector(`[data-agent-expand-id="${tid}"]`);
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    if (st.display === 'none' || st.visibility === 'hidden' || r.width <= 1 || r.height <= 1) return false;
                    return el.getAttribute('aria-expanded') !== 'true';
                }""", target_id_int))
                if after_len > before_len + 20 or not btn_still_collapsed:
                    break
        return clicked
    except Exception as e:
        print(f"Ошибка раскрытия описания LinkedIn: {e}")
        return False


def _smooth_scroll_right_pane_description(page, max_total_pixels=2400):
    """Плавно прокручивает вниз ТОЛЬКО блок описания вакансии (правую панель), не трогая левый список."""
    try:
        info = page.evaluate(f"""() => {{
            {_RIGHT_PANE_FINDER_JS}
            const found = findRightPaneScrollTarget();
            if (!found || !found.target) return {{ canScroll: false }};
            return {{
                canScroll: true,
                useDoc: found.useDoc,
                maxScroll: found.target.scrollHeight - found.target.clientHeight
            }};
        }}""")

        if not info or not info.get("canScroll"):
            return

        target_limit = min(int(info.get("maxScroll", 0)), max_total_pixels)
        if target_limit <= 20:
            return

        scrolled = 0
        while scrolled < target_limit:
            step = random.randint(120, 180)
            res = page.evaluate(f"""(args) => {{
                {_RIGHT_PANE_FINDER_JS}
                const found = findRightPaneScrollTarget();
                const target = found && found.target;
                if (!target) return {{ moved: false }};
                const before = target.scrollTop;
                target.scrollBy({{ top: args.step, behavior: 'instant' }});
                const after = target.scrollTop;
                return {{
                    moved: after > before,
                    atEnd: (after + target.clientHeight) >= (target.scrollHeight - 4),
                    before: before,
                    after: after
                }};
            }}""", {"step": step})

            if not res or not res.get("moved"):
                break
            scrolled += step
            try:
                page.wait_for_timeout(random.randint(150, 220))
            except Exception:
                time.sleep(0.18)
            if res.get("atEnd"):
                break
    except Exception:
        pass


def _extract_linkedin_right_pane_data(page):
    """Извлекает заголовок, компанию, описание и кнопки отклика строго из правой панели."""
    return page.evaluate(f"""() => {{
        document.querySelectorAll('[data-agent-apply-type]').forEach(el => el.removeAttribute('data-agent-apply-type'));
        {_RIGHT_PANE_FINDER_JS}
        const rightPane = findLinkedInRightPane();
        if (!rightPane) {{
            return {{ isApplied: false, company: '', title: '', description: '', hasEasyApply: false, hasExternalApply: false }};
        }}

        let descEl = findRightPaneDescriptionRoot(rightPane);

        let topText = '';
        if (descEl && rightPane !== descEl) {{
            const clone = rightPane.cloneNode(true);
            const cloneDesc = clone.querySelector('div[id*="JobDetails_AboutTheJob"], article, #job-details, .jobs-description, .jobs-description__content');
            if (cloneDesc) {{
                cloneDesc.remove();
                topText = clone.innerText || '';
            }}
        }}
        if (!topText) {{
            const raw = rightPane.innerText || '';
            const idx = raw.indexOf('About the job');
            topText = idx > 0 ? raw.slice(0, idx) : raw.slice(0, 800);
        }}

        const isApplied = (
            topText.includes('Application submitted') ||
            /(^|\\n)\\s*Applied(\\s|$|\\n)/i.test(topText) ||
            !!rightPane.querySelector('.jobs-s-apply__status, [aria-label*="Applied"]')
        );

        let company = '';
        let title = '';
        const compEl = Array.from(rightPane.querySelectorAll('a[href*="/company/"], .job-details-jobs-unified-top-card__company-name'))
            .find(el => (el.innerText || '').trim().length > 0);
        if (compEl) company = (compEl.innerText || '').trim();

        const titleEl = Array.from(rightPane.querySelectorAll('.job-details-jobs-unified-top-card__job-title, h1, a[href*="/jobs/view/"], h2'))
            .find(el => {{
                const t = (el.innerText || '').trim();
                const tl = t.toLowerCase();
                return t.length > 0 && !tl.includes('notification') && tl !== 'about the job';
            }});
        if (titleEl) {{
            title = (titleEl.innerText || '').trim();
        }}

        const desc = descEl ? (descEl.innerText || '').trim() : (rightPane.innerText || '').trim();

        const eaBtn = Array.from(rightPane.querySelectorAll('button, a')).find(b => {{
            const txt = (b.innerText || '').trim();
            const aria = (b.getAttribute('aria-label') || '').trim();
            return (txt === 'Easy Apply' || aria === 'Easy Apply to this job' || aria.startsWith('Easy Apply to')) &&
                   !aria.includes('Filter');
        }});

        const extBtn = Array.from(rightPane.querySelectorAll('a, button')).find(b => {{
            const txt = (b.innerText || '').trim();
            const aria = (b.getAttribute('aria-label') || '').trim();
            return (
                aria.includes('Apply on company website') ||
                (txt === 'Apply' && b.tagName === 'A') ||
                (aria.includes('Apply') && !aria.includes('Easy Apply') && !aria.includes('Filter'))
            );
        }});

        if (eaBtn) eaBtn.setAttribute('data-agent-apply-type', 'easy');
        if (extBtn) extBtn.setAttribute('data-agent-apply-type', 'external');

        return {{
            isApplied: isApplied,
            company: company,
            title: title,
            description: desc,
            hasEasyApply: !!eaBtn,
            hasExternalApply: !!extBtn
        }};
    }}""")

def human_type(input_element, text):
    """
    Быстрое и надежное заполнение поля ввода
    """
    try:
        input_element.fill(str(text), timeout=2000)
    except Exception:
        try:
            input_element.type(str(text), delay=25, timeout=2000)
        except Exception:
            try:
                val = str(text).replace("'", "\\'")
                input_element.evaluate(f"e => e.value = '{val}'")
            except Exception:
                pass

LINKEDIN_GEO_IDS = {
    "worldwide": "92000000",
    "global": "92000000",
    "world": "92000000",
    "european union": "91000000",
    "eu": "91000000",
    "europe": "91000000",
    "european economic area": "91000002",
    "eea": "91000002",
    "emea": "91000007",
    "cyprus": "106774002",
    "serbia": "101855366",
    "georgia": "106315325",
    "armenia": "103030111",
    "united arab emirates": "104305776",
    "uae": "104305776",
    "germany": "101282230",
    "poland": "105072130",
    "netherlands": "102890719",
    "united kingdom": "101165590",
    "uk": "101165590",
    "united states": "103644278",
    "usa": "103644278",
    "spain": "105646813",
    "portugal": "100364837",
    "france": "105015875",
    "italy": "103350119",
    "austria": "103883259",
    "switzerland": "106693272",
    "ireland": "104738515",
    "sweden": "105117694",
    "finland": "100456013",
    "norway": "103819153",
    "denmark": "104514075",
    "belgium": "100565514",
    "czechia": "104508036",
    "czech republic": "104508036",
    "estonia": "102974008",
    "lithuania": "101464403",
    "latvia": "104341318",
    "bulgaria": "105333783",
    "romania": "106670623",
    "croatia": "104688944",
    "greece": "104677530",
    "hungary": "100288700",
    "slovakia": "103119917",
    "slovenia": "106137034",
    "montenegro": "100733275",
    "turkey": "102105699",
    "turkiye": "102105699",
    "türkiye": "102105699",
    "israel": "101620260",
    "kazakhstan": "106049128",
    "uzbekistan": "107734735",
    "azerbaijan": "103226548",
    "kyrgyzstan": "103490790",
    "vietnam": "104195383",
    "singapore": "102454443",
    "thailand": "105146118",
    "indonesia": "102478259",
    "malaysia": "106808692",
    "canada": "101174742",
    "australia": "101452733",
}

_LINKEDIN_GEO_ID_CACHE = {}


def resolve_linkedin_geo_id(location: str, allow_network: bool = False) -> str:
    """
    Возвращает числовой geoId LinkedIn для заданной локации.
    Без geoId авторизованная выдача LinkedIn часто игнорирует текстовый location=
    и отдаёт один и тот же регион по умолчанию.
    """
    key = " ".join((location or "").strip().lower().split())
    if not key:
        return ""
    if key.isdigit():
        return key
    if key in LINKEDIN_GEO_IDS:
        return LINKEDIN_GEO_IDS[key]
    if key in _LINKEDIN_GEO_ID_CACHE:
        return _LINKEDIN_GEO_ID_CACHE[key]
    if not allow_network:
        return ""

    url = (
        "https://www.linkedin.com/jobs-guest/api/typeaheadHits"
        "?typeaheadType=GEO"
        "&geoTypes=COUNTRY_REGION,COUNTRY_CLUSTER,POPULATED_PLACE,ADMIN_DIVISION_1,MARKET_AREA"
        f"&query={urllib.parse.quote(location.strip())}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, list) and data:
            exact = next(
                (
                    str(item.get("id", "")).strip()
                    for item in data
                    if str(item.get("displayName", "")).strip().lower() == key
                    and str(item.get("id", "")).strip().isdigit()
                ),
                "",
            )
            chosen = exact or next(
                (
                    str(item.get("id", "")).strip()
                    for item in data
                    if str(item.get("id", "")).strip().isdigit()
                ),
                "",
            )
            if chosen:
                _LINKEDIN_GEO_ID_CACHE[key] = chosen
                return chosen
        _LINKEDIN_GEO_ID_CACHE[key] = ""
    except Exception as e:
        print(f"[LinkedIn Geo] Не удалось определить geoId для '{location}': {e}")
    return ""


def build_linkedin_search_url(
    query,
    location="Worldwide",
    remote_only=False,
    easy_apply_only=False,
    time_filter="r86400",
    start=0,
    geo_id=None,
    resolve_geo_id=False,
):
    """
    Формирует корректный URL поисковой выдачи LinkedIn Jobs с числовым geoId.
    """
    resolved_geo = str(geo_id).strip() if geo_id else resolve_linkedin_geo_id(location, allow_network=resolve_geo_id)
    params = [
        f"keywords={urllib.parse.quote_plus(query)}",
        f"location={urllib.parse.quote_plus(location)}",
    ]
    if resolved_geo:
        params.append(f"geoId={urllib.parse.quote_plus(resolved_geo)}")
    params.append("sortBy=DD")
    if time_filter:
        params.append(f"f_TPR={time_filter}")
    if remote_only:
        params.append("f_WT=2")
    if easy_apply_only:
        params.append("f_AL=true")
    if start > 0:
        params.append(f"start={start}")
    return f"https://www.linkedin.com/jobs/search/?{'&'.join(params)}"

def _unwrap_linkedin_external_url(raw_url: str) -> str:
    """Раскрывает URL-редиректы LinkedIn (externalApply / redir/redirect) до целевого адреса ATS."""
    url = (raw_url or "").strip()
    if not url or "http" not in url:
        return ""
    if "linkedin.com/jobs/view/externalApply" in url or "linkedin.com/redir/redirect" in url or "url=" in url:
        try:
            parsed_u = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed_u.query)
            if qs.get("url"):
                return qs["url"][0]
        except Exception:
            pass
    return url


def _is_usable_external_ats_url(url: str) -> bool:
    """Проверяет, что извлечённый URL является реальной внешней ссылкой (а не самой страницей вакансии LinkedIn)."""
    u = (url or "").strip().lower()
    if not u.startswith("http"):
        return False
    if "linkedin.com/jobs/view/" in u and "externalapply" not in u and "url=" not in u:
        return False
    if "linkedin.com/jobs/search" in u:
        return False
    return True


def _collect_linkedin_modal_state(page):
    """Извлекает текст и интерактивные элементы открытого диалога LinkedIn (например, 'Share your profile?')."""
    return page.evaluate("""() => {
        document.querySelectorAll('[data-agent-li-modal-id]').forEach(el => el.removeAttribute('data-agent-li-modal-id'));
        const modals = Array.from(document.querySelectorAll('dialog[open], dialog, [role="dialog"], [role="alertdialog"], .artdeco-modal'));
        const visibleModal = modals.find(m => {
            const st = window.getComputedStyle(m);
            if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') <= 0.05) return false;
            const r = m.getBoundingClientRect();
            return r.width > 120 && r.height > 80 && m.querySelectorAll('button, a, [role="button"]').length > 0;
        });
        if (!visibleModal) return { hasModal: false, text: '', elements: [] };

        const rawEls = Array.from(visibleModal.querySelectorAll('button, a, [role="button"], [role="switch"], input[type="checkbox"]'));
        const visibleEls = rawEls.filter(el => {
            const st = window.getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden') return false;
            const r = el.getBoundingClientRect();
            return r.width > 1 && r.height > 1;
        });

        const elements = [];
        visibleEls.slice(0, 25).forEach((el) => {
            const id = elements.length;
            el.setAttribute('data-agent-li-modal-id', String(id));
            const ariaChecked = el.getAttribute('aria-checked');
            let checked = null;
            if (el.tagName.toLowerCase() === 'input' && el.type === 'checkbox') {
                checked = !!el.checked;
            } else if (ariaChecked === 'true' || ariaChecked === 'false') {
                checked = ariaChecked === 'true';
            }
            elements.push({
                id: id,
                tag: el.tagName.toLowerCase(),
                role: el.getAttribute('role') || '',
                type: el.getAttribute('type') || '',
                text: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80),
                aria_label: (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 100),
                href: el.getAttribute('href') || '',
                checked: checked,
            });
        });

        return {
            hasModal: true,
            text: (visibleModal.innerText || '').trim().slice(0, 1500),
            elements: elements,
        };
    }""")


def _dismiss_linkedin_dialog(page):
    """Аккуратно закрывает открытое окно 'Share your profile?' или редирект-диалог без перехода."""
    try:
        dismiss_btn = page.locator(
            'dialog[open] button[aria-label="Dismiss" i], '
            '[role="dialog"] button[aria-label="Dismiss" i], '
            '.artdeco-modal button[aria-label="Dismiss" i], '
            '[role="dialog"] button[aria-label="Close" i]'
        ).first
        if dismiss_btn.count() > 0 and dismiss_btn.is_visible():
            dismiss_btn.click(timeout=1500)
            page.wait_for_timeout(250)
    except Exception:
        pass


def _extract_linkedin_external_apply_url(page, context, external_apply_btn, llm_client, model_name) -> str:
    """
    Обрабатывает нажатие внешней кнопки 'Apply' на LinkedIn:
    1. Если ссылка уже есть прямо в href кнопки — возвращает её.
    2. Иначе кликает кнопку 'Apply' и ждёт либо открытия новой вкладки ATS, либо модального окна 'Share your profile?'.
    3. Если открылось модальное окно: через LLM включает тумблер согласия поделиться профилем (если выключен),
       затем берёт внешнюю ссылку с кнопки 'Continue' либо перехватывает вкладку/редирект после клика по ней.
    """
    direct_href = _unwrap_linkedin_external_url(external_apply_btn.get_attribute("href") or "")
    if _is_usable_external_ats_url(direct_href):
        return direct_href

    pages_before = list(context.pages)
    search_url_before = getattr(page, "url", "") or ""

    try:
        external_apply_btn.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass
    try:
        external_apply_btn.click(timeout=3000)
    except Exception:
        try:
            external_apply_btn.evaluate("e => e.click()")
        except Exception:
            return ""

    def _capture_redirect_from_pages():
        for _ in range(20):
            try:
                page.wait_for_timeout(250)
            except Exception:
                time.sleep(0.25)

            new_pages = [p for p in context.pages if p not in pages_before]
            if new_pages:
                temp_tab = new_pages[-1]
                try:
                    temp_tab.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass
                for _w in range(10):
                    raw_u = getattr(temp_tab, "url", "") or ""
                    unwrapped = _unwrap_linkedin_external_url(raw_u)
                    if unwrapped and "linkedin.com/redir" not in unwrapped.lower() and raw_u != "about:blank":
                        break
                    try:
                        temp_tab.wait_for_timeout(250)
                    except Exception:
                        time.sleep(0.25)
                final_u = _unwrap_linkedin_external_url(getattr(temp_tab, "url", "") or "")
                try:
                    temp_tab.close()
                except Exception:
                    pass
                if _is_usable_external_ats_url(final_u):
                    return final_u, False
                return "", False

            cur_u = getattr(page, "url", "") or ""
            if cur_u and cur_u != search_url_before and "linkedin.com/jobs" not in cur_u.lower():
                final_u = _unwrap_linkedin_external_url(cur_u)
                try:
                    page.go_back(wait_until="domcontentloaded", timeout=15000)
                    browser_resilience.wait_for_visual_settle(page, min_quiet_ms=200, max_wait_ms=3000)
                except Exception:
                    pass
                if _is_usable_external_ats_url(final_u):
                    return final_u, False
                return "", False

            modal_state = _collect_linkedin_modal_state(page)
            if modal_state.get("hasModal"):
                return "", True
        return "", False

    ext_url, has_modal = _capture_redirect_from_pages()
    if ext_url:
        return ext_url

    if not has_modal:
        return ""

    browser_resilience.wait_for_visual_settle(page, min_quiet_ms=150, max_wait_ms=1500)
    modal_state = _collect_linkedin_modal_state(page)
    if not modal_state.get("hasModal"):
        return ""

    decision = llm_analyze_linkedin_external_modal(
        client=llm_client,
        model_name=model_name,
        modal_text=modal_state.get("text", ""),
        interactive_elements=modal_state.get("elements") or [],
    )
    if not decision:
        _dismiss_linkedin_dialog(page)
        return ""

    share_tid = decision.get("share_toggle_id")
    if share_tid is not None:
        try:
            share_tid_int = int(share_tid)
            print("[LLM] Включаем согласие 'Share your profile'...")
            loc_toggle = page.locator(f'[data-agent-li-modal-id="{share_tid_int}"]').first
            if loc_toggle.count() > 0:
                loc_toggle.click(timeout=1500)
            else:
                page.evaluate("(tid) => { const el = document.querySelector(`[data-agent-li-modal-id=\"${tid}\"]`); if (el) el.click(); }", share_tid_int)
            try:
                page.wait_for_timeout(350)
            except Exception:
                time.sleep(0.35)
        except Exception:
            pass

    cont_tid = decision.get("continue_target_id")
    if cont_tid is None:
        _dismiss_linkedin_dialog(page)
        return ""

    try:
        cont_tid_int = int(cont_tid)
    except (TypeError, ValueError):
        _dismiss_linkedin_dialog(page)
        return ""

    btn_href = page.evaluate("""(tid) => {
        const el = document.querySelector(`[data-agent-li-modal-id="${tid}"]`);
        if (!el) return '';
        if (el.getAttribute('href')) return el.getAttribute('href');
        const innerA = el.querySelector('a[href]');
        if (innerA) return innerA.getAttribute('href') || '';
        const outerA = el.closest('a[href]');
        return outerA ? (outerA.getAttribute('href') || '') : '';
    }""", cont_tid_int)
    unwrapped_btn_href = _unwrap_linkedin_external_url(btn_href)
    if _is_usable_external_ats_url(unwrapped_btn_href):
        _dismiss_linkedin_dialog(page)
        return unwrapped_btn_href

    pages_before = list(context.pages)
    try:
        loc_cont = page.locator(f'[data-agent-li-modal-id="{cont_tid_int}"]').first
        if loc_cont.count() > 0:
            loc_cont.click(timeout=2500)
        else:
            page.evaluate("(tid) => { const el = document.querySelector(`[data-agent-li-modal-id=\"${tid}\"]`); if (el) el.click(); }", cont_tid_int)
    except Exception:
        try:
            page.evaluate("(tid) => { const el = document.querySelector(`[data-agent-li-modal-id=\"${tid}\"]`); if (el) el.click(); }", cont_tid_int)
        except Exception:
            _dismiss_linkedin_dialog(page)
            return ""

    ext_url, _ = _capture_redirect_from_pages()
    _dismiss_linkedin_dialog(page)
    return ext_url


def extract_job_id_from_url(url: str) -> str:
    """Извлекает числовой ID вакансии из URL LinkedIn"""
    m = re.search(r'/view/(\d+)', url) or re.search(r'currentJobId=(\d+)', url) or re.search(r'jobId=(\d+)', url)
    return m.group(1) if m else url

def discard_easy_apply_modal(page):
    """
    Корректно закрывает и сбрасывает незавершенное модальное окно Easy Apply
    """
    try:
        dismiss_btns = [
            'dialog button[aria-label="Dismiss"]',
            'button[aria-label="Dismiss"]',
            '.jobs-easy-apply-modal button[aria-label="Dismiss"]',
            'div[role="dialog"] button[aria-label="Dismiss"]',
            'button[data-test-modal-close-btn]'
        ]
        for sel in dismiss_btns:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click()
                time.sleep(1)
                break

        discard_btns = [
            'button[data-control-name="discard_application"]',
            'button:has-text("Discard")',
            'button:has-text("Сбросить")',
            '[data-test-dialog-primary-btn]'
        ]
        for sel in discard_btns:
            d_btn = page.query_selector(sel)
            if d_btn and d_btn.is_visible():
                d_btn.click()
                time.sleep(1)
                break
    except Exception:
        pass

def ensure_linkedin_contact_phone(page, modal, lang="en", candidate_cfg=None):
    """
    Гарантирует заполнение кода страны и номера телефона в LinkedIn Easy Apply
    строго по актуальному профилю кандидата (config.json['candidate']) для языка вакансии.
    """
    from core.llm import get_candidate_phone_info
    phone_info = get_candidate_phone_info(candidate_cfg, lang=lang)
    target_country_code = phone_info.get("dial_code", "")
    target_country_name = (phone_info.get("country_name") or "").lower()
    target_number = phone_info.get("local_digits") or phone_info.get("full_digits") or ""
    if not target_number:
        return

    other_lang = "ru" if str(lang).lower().startswith("en") else "en"
    other_info = get_candidate_phone_info(candidate_cfg, lang=other_lang)
    forbidden_prefixes = []
    if other_info.get("local_digits") and other_info.get("local_digits") != target_number:
        if other_info.get("dial_code") and other_info.get("dial_code") != target_country_code:
            forbidden_prefixes.append(other_info["dial_code"])
        forbidden_prefixes.append(other_info["local_digits"][:4])

    try:
        country_select = (
            modal.query_selector('select[id*="phoneNumber-country" i]') or
            modal.query_selector('select[name*="country" i]') or
            modal.query_selector('select[aria-label*="country code" i]')
        )
        if not country_select:
            selects = modal.query_selector_all('select')
            for sel in selects:
                if not sel.is_visible():
                    continue
                sel_lbl = page.evaluate("""(el) => {
                    const id = el.id;
                    if (id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        } catch(e) {}
                    }
                    const p = el.closest('.fb-dash-form-element, div');
                    return p ? (p.querySelector('label')?.innerText || '') : '';
                }""", sel)
                if any(k in sel_lbl.lower() for k in ["country code", "phone country", "код страны"]):
                    country_select = sel
                    break

        if country_select and country_select.is_visible() and (target_country_code or target_country_name):
            curr_selected = page.evaluate("el => el.options[el.selectedIndex]?.text || ''", country_select)
            code_ok = bool(target_country_code and target_country_code in curr_selected)
            name_ok = bool(target_country_name and target_country_name in curr_selected.lower())
            needs_change = not (code_ok or name_ok)
            if needs_change:
                options = country_select.query_selector_all('option')
                chosen_val = None
                chosen_lbl = None
                for opt in options:
                    t = opt.inner_text().strip()
                    val = opt.get_attribute("value") or t
                    if (target_country_code and target_country_code in t) or (target_country_name and target_country_name in t.lower()):
                        chosen_val = val
                        chosen_lbl = t
                        break
                if chosen_lbl:
                    try:
                        country_select.select_option(label=chosen_lbl)
                    except Exception:
                        country_select.select_option(value=chosen_val)
                    page.wait_for_timeout(300)
                    print(f"  [LinkedIn Phone] Установлен код страны ({lang.upper()}): '{chosen_lbl}'")

        phone_input = (
            modal.query_selector('input[id*="phoneNumber-nationalNumber" i]') or
            modal.query_selector('input[type="tel"]')
        )
        if not phone_input:
            inputs = modal.query_selector_all('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"])')
            for inp in inputs:
                if not inp.is_visible():
                    continue
                inp_lbl = page.evaluate("""(el) => {
                    const id = el.id;
                    if (id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl) return lbl.innerText.trim();
                        } catch(e) {}
                    }
                    const p = el.closest('.fb-dash-form-element, .jobs-easy-apply-form-section__grouping, div');
                    return p ? (p.querySelector('label')?.innerText || '') : '';
                }""", inp)
                if any(k in inp_lbl.lower() for k in ["phone number", "mobile", "телефон", "phone"]):
                    phone_input = inp
                    break

        if phone_input and phone_input.is_visible():
            curr_val = (phone_input.input_value() or "").strip()
            clean_digits = re.sub(r'\D', '', curr_val)
            has_forbidden = any(curr_val.replace(" ", "").replace("-", "").startswith(pfx) for pfx in forbidden_prefixes if pfx)
            is_empty = not curr_val
            is_matching = target_number in clean_digits or (len(target_number) >= 7 and clean_digits.endswith(target_number[-7:]))

            if is_empty or has_forbidden or not is_matching:
                phone_input.click()
                phone_input.fill("")
                phone_input.fill(target_number)
                page.wait_for_timeout(200)
                print(f"  [LinkedIn Phone] Заполнен номер телефона ({lang.upper()}): '{target_number}'")
    except Exception as e:
        print(f"[LinkedIn Phone] Ошибка проверки телефона: {e}")

def solve_field_answer(question_text: str, qa_cfg: dict, candidate_cfg: dict, llm_client, model_name: str, resume_text: str, options: list = None, input_type: str = "text", lang: str = "en") -> str:
    """
    Интеллектуальный ответ на вопросы анкеты LinkedIn Easy Apply:
    100% нейросетевой подход (AI-First) без спагетти-регулярок и без поиска по ключевым словам.
    Локальная нейросеть (Qwen3.5-9B) анализирует семантику вопроса и формирует точный ответ
    на основе базы проверенных знаний qa_answers.json и досье соискателя.
    """
    return answer_screening_question(
        client=llm_client,
        model_name=model_name,
        question_text=question_text,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        options=options,
        input_type=input_type,
        lang=lang
    )

def handle_linkedin_easy_apply(page, candidate_cfg, qa_cfg, llm_client, model_name, resume_text, vacancy_title="", company="", lang="en"):
    """
    Интеллектуальный пошаговый обработчик модального окна LinkedIn Easy Apply:
    - Проходит все шаги анкеты (контакты, резюме, вопросы скрининга, Review)
    - Заполняет текстовые поля, числа, радиокнопки, дропдауны и прикрепляет резюме
    - Проверяет отсутствие ошибок валидации перед нажатием 'Next' / 'Submit'
    - Подтверждает отправку и закрывает модальное окно
    """
    if not lang or lang not in ["ru", "en"]:
        has_cyrillic = bool(re.search(r'[а-яА-ЯёЁ]', vacancy_title + " " + company))
        lang = "ru" if has_cyrillic else "en"

    max_steps = 10
    from core.llm import get_candidate_cv_path
    cv_in_cand = candidate_cfg.get("cv_files") if isinstance(candidate_cfg.get("cv_files"), dict) else {}
    pdf_path = cv_in_cand.get(lang) or cv_in_cand.get("en") or get_candidate_cv_path(lang)
    step_logs = []

    print(f"[Easy Apply] Начинаем пошаговое прохождение формы для {company} - {vacancy_title} (Язык: {lang.upper()})...")

    from ats.form_auditor import (
        build_modal_auditor_system_prompt,
        extract_modal_fields_state,
        process_and_fill_step_neural,
        neural_select_modal_action_button,
    )

    cfg_local = load_json(CONFIG_PATH, {})
    v_model = cfg_local.get("vision_model") or model_name or "qwen2.5-vl-7b-instruct"
    static_system_prompt = build_modal_auditor_system_prompt(
        candidate_cfg=candidate_cfg,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        lang=lang,
    )
    session_failed_strategies = {}
    prev_step_sig = None
    same_step_repairs = 0

    for step_num in range(1, max_steps + 1):
        time.sleep(1.2)

        modal = (
            page.query_selector('dialog[open]') or
            page.query_selector('dialog') or
            page.query_selector('[role="dialog"]') or
            page.query_selector('[role="alertdialog"]') or
            page.query_selector('.jobs-easy-apply-modal') or
            page.query_selector('div[class*="modal" i]')
        )
        if not modal or not modal.is_visible():
            success_text = page.query_selector('*:has-text("Application submitted"), *:has-text("Your application was sent")')
            if success_text and success_text.is_visible():
                print("[Easy Apply] Обнаружено сообщение об успешной отправке отклика!")
                discard_easy_apply_modal(page)
                step_logs.append("Обнаружено сообщение об успешной отправке отклика.")
                return True, "Отклик успешно отправлен через LinkedIn Easy Apply", step_logs
            step_logs.append("Модальное окно Easy Apply закрылось неожиданно.")
            return False, "Модальное окно Easy Apply закрылось неожиданно", step_logs

        print(f"[Easy Apply] Шаг {step_num}...")
        step_logs.append(f"• Шаг {step_num}: открыта страница формы Easy Apply")

        # Определяем шаг выбора резюме строго структурно (только видимые карточки резюме или standalone радио рядом с file-инпутом),
        # НЕ затрагивая обычные радио-вопросы скрининга внутри fieldset / role="radiogroup".
        resume_check = page.evaluate("""(root) => {
            const isVis = (el) => {
                if (!el) return false;
                const cs = window.getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden') return false;
                const r = el.getBoundingClientRect();
                return (el.offsetParent !== null || cs.position === 'fixed') && (r.width > 0 || r.height > 0);
            };
            const cards = Array.from(root.querySelectorAll('[data-test-document-upload-card], .jobs-document-upload-redesign, .jobs-document-upload')).filter(isVis);
            const fileInputs = Array.from(root.querySelectorAll('input[type="file"]')).filter(fi => {
                const wrap = fi.closest('div, section, form') || fi.parentElement;
                return isVis(fi) || (wrap && isVis(wrap));
            });
            const standaloneRadios = Array.from(root.querySelectorAll('input[type="radio"]')).filter(
                r => isVis(r) && !r.closest('fieldset, [role="radiogroup"]')
            );
            const hasResumeCards = cards.length > 0 || (fileInputs.length > 0 && standaloneRadios.length > 0);
            const checkedCardRadio = (cards.length > 0 ? cards.map(c => c.querySelector('input[type="radio"]:checked')).find(Boolean) : null)
                || standaloneRadios.find(r => r.checked);
            const selectedCard = cards.find(c =>
                c.classList.contains('jobs-document-upload-redesign--selected') ||
                c.classList.contains('is-selected') ||
                c.getAttribute('aria-checked') === 'true'
            );
            return {
                has_existing: hasResumeCards,
                is_selected: !!(checkedCardRadio || selectedCard),
                count: cards.length || standaloneRadios.length
            };
        }""", modal)

        if resume_check.get("has_existing"):
            if resume_check.get("is_selected"):
                print(f"  [Easy Apply] В аккаунте доступно {resume_check.get('count')} резюме. Резюме уже выбрано по умолчанию.")
            else:
                print(f"  [Easy Apply] Выбираем верхнее резюме из {resume_check.get('count')} доступных...")
                page.evaluate("""(root) => {
                    const firstCard = root.querySelector('[data-test-document-upload-card], .jobs-document-upload-redesign, .jobs-document-upload');
                    const firstRadio = (firstCard && firstCard.querySelector('input[type="radio"]')) ||
                        Array.from(root.querySelectorAll('input[type="radio"]')).find(r => !r.closest('fieldset, [role="radiogroup"]'));
                    if (firstRadio) {
                        firstRadio.click();
                        firstRadio.checked = true;
                        firstRadio.dispatchEvent(new Event('change', { bubbles: true }));
                        return;
                    }
                    if (firstCard) firstCard.click();
                }""", modal)
                page.wait_for_timeout(300)
        else:
            file_inputs = modal.query_selector_all('input[type="file"]')
            for finp in file_inputs:
                if os.path.exists(pdf_path):
                    try:
                        finp.set_input_files(pdf_path)
                        print(f"  [Easy Apply] Загружен файл резюме: {pdf_path}")
                        page.wait_for_timeout(1000)
                    except Exception as e_file:
                        print(f"  [Easy Apply] Ошибка прикрепления резюме: {e_file}")

        cur_fields_snap = extract_modal_fields_state(page, modal)
        cur_step_sig = tuple(
            (f.get("kind"), f.get("id") or f.get("name") or "", (f.get("question") or "").strip().lower()[:60])
            for f in cur_fields_snap if not f.get("disabled")
        )
        only_errors_mode = False
        if prev_step_sig is not None and cur_step_sig and cur_step_sig == prev_step_sig:
            has_live_err = any(
                f.get("validation_error") or f.get("aria_invalid") or (f.get("required") and not f.get("value"))
                for f in cur_fields_snap if not f.get("disabled")
            )
            if has_live_err and same_step_repairs < 2:
                same_step_repairs += 1
                only_errors_mode = True
                print(f"[Easy Apply] После нажатия кнопки перехода появились ошибки валидации на том же экране — точечный ремонт ({same_step_repairs}/2)...")
                step_logs.append(f"• Точечный ремонт ошибок после клика перехода ({same_step_repairs}/2)")
            else:
                print(f"[Easy Apply] Форма не перешла на следующий шаг (повтор экрана без прогресса).")
                discard_easy_apply_modal(page)
                return False, f"Шаг {step_num}: форма не продвинулась после нажатия кнопки перехода", step_logs
        else:
            prev_step_sig = cur_step_sig
            same_step_repairs = 0

        is_step_valid, audit_msg, audit_step_logs = process_and_fill_step_neural(
            page=page,
            container=modal,
            candidate_cfg=candidate_cfg,
            qa_cfg=qa_cfg,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            step_num=step_num,
            vision_model=v_model,
            lang=lang,
            system_prompt=static_system_prompt,
            session_failed_strategies=session_failed_strategies,
            only_error_fields=only_errors_mode,
        )
        step_logs.extend(audit_step_logs)

        if not is_step_valid:
            print(f"[Easy Apply] Переход заблокирован! На шаге {step_num} остались нерешенные противоречия или ошибки: {audit_msg}")
            step_logs.append(f"Переход заблокирован аудитором: {audit_msg}")
            discard_easy_apply_modal(page)
            return False, f"Шаг {step_num} заблокирован аудитором: {audit_msg}", step_logs

        if page.is_closed():
            step_logs.append("Страница была закрыта.")
            return False, "Страница была закрыта во время обработки формы", step_logs

        modal = (
            page.query_selector('dialog[open]') or
            page.query_selector('dialog') or
            page.query_selector('[role="dialog"]') or
            page.query_selector('.jobs-easy-apply-modal') or
            modal
        )

        action_btn, action_type, act_reason = neural_select_modal_action_button(
            page=page,
            modal=modal,
            llm_client=llm_client,
            model_name=model_name,
            step_num=step_num
        )

        if not action_btn:
            print(f"[Easy Apply] Не найдена кнопка перехода на шаге {step_num}: {act_reason}")
            discard_easy_apply_modal(page)
            step_logs.append(f"Не найдена кнопка перехода: {act_reason}")
            return False, f"Не удалось найти кнопку перехода: {act_reason}", step_logs

        btn_txt = action_btn.inner_text().strip() or action_btn.get_attribute("aria-label") or action_type
        print(f"[Easy Apply] Нейросеть выбрала действие: '{btn_txt}' -> {action_type} ({act_reason})")

        if action_type == "submit":
            print("[Easy Apply] Достигнут финальный шаг Submit. Отправляем заявку...")
            step_logs.append(f"Нажимаем '{btn_txt}' (финальная отправка заявки)...")
            try:
                action_btn.click(timeout=3000)
            except Exception:
                action_btn.evaluate("e => e.click()")
            time.sleep(2.5)

            success_text = page.query_selector('*:has-text("Application submitted"), *:has-text("Your application was sent")')
            if success_text and success_text.is_visible():
                print("[Easy Apply] Вакансия успешно отправлена (подтверждено текстом на странице)!")
                discard_easy_apply_modal(page)
                step_logs.append("Вакансия успешно отправлена (Application submitted).")
                return True, "Отклик успешно отправлен через LinkedIn Easy Apply", step_logs

            is_sub, proof, reason = audit_submission_visual_proof(page, llm_client, vision_model=v_model, text_model=model_name)
            if is_sub and proof.lower() != "none":
                print(f"[Easy Apply] Вакансия успешно отправлена (подтверждено Vision: '{proof}')!")
                discard_easy_apply_modal(page)
                step_logs.append(f"Вакансия успешно отправлена (Vision proof: {proof}).")
                return True, f"Отклик успешно отправлен через LinkedIn Easy Apply ({proof})", step_logs

            if "validation error" in reason.lower() or "ошибк" in reason.lower():
                print(f"[Easy Apply] Ошибка отправки: {reason}")
                step_logs.append(f"Ошибка отправки: {reason}")
                return False, f"Ошибка валидации при отправке в LinkedIn: {reason}", step_logs

            done_btn = page.query_selector('button:has-text("Done"), button[aria-label="Dismiss"]')
            if done_btn and done_btn.is_visible():
                done_btn.click()
                time.sleep(1)
                step_logs.append("Кнопка Done подтверждена.")
                return True, "Отклик отправлен (кнопка Done подтверждена)", step_logs

            step_logs.append(f"Отправка не подтверждена аудитором ({reason}).")
            return False, f"Отправка не подтверждена аудитором ({reason})", step_logs

        print(f"  Нажимаем кнопку '{btn_txt}' (переход к шагу {step_num + 1})...")
        step_logs.append(f"  Нажата кнопка '{btn_txt}' ({action_type})")
        try:
            action_btn.click(timeout=3000)
        except Exception:
            try:
                action_btn.evaluate("e => e.click()")
            except Exception:
                pass
        time.sleep(2.0)

    discard_easy_apply_modal(page)
    step_logs.append(f"Превышено максимальное число шагов ({max_steps}). Форма не перешла к шагу отправки.")
    return False, f"Превышено максимальное число шагов ({max_steps}) в Easy Apply", step_logs

def build_linkedin_history_index(history_rows, queued_vac_urls, recheck_skipped=False):
    """
    Строит раздельные индексы истории из БД для этапа LinkedIn:
    - applied_urls: уже отправленные отклики
    - queued_urls: ссылки, уже стоящие в очереди отложенных сообщений
    - db_skipped_meta: пропущенные по скору в прошлых запусках (с датой и скором)
    """
    applied_urls = set()
    queued_urls = set()
    db_skipped_meta = {}

    for u_q in queued_vac_urls or []:
        if not u_q:
            continue
        queued_urls.add(u_q)
        jid_q = extract_job_id_from_url(u_q)
        if jid_q:
            queued_urls.add(jid_q)

    for h in history_rows or []:
        status_l = (h.get("status", "") or "").lower()
        reason_l = (h.get("reason", "") or "").lower()
        is_legacy_queued_only = "добавлено в очередь сторонних сайтов ats" in reason_l
        is_success = (
            ("успешн" in status_l or "отправлен" in status_l)
            and ("не отправлен" not in status_l)
            and ("ошибк" not in status_l)
            and not is_legacy_queued_only
        )
        is_skipped = "пропущен" in status_l
        u = h.get("url", "")
        if not u:
            continue
        j_id = extract_job_id_from_url(u)
        if is_success:
            applied_urls.add(u)
            if j_id:
                applied_urls.add(j_id)
        elif is_skipped and not recheck_skipped:
            raw_ts = str(h.get("updated_at") or h.get("applied_at") or "").strip()
            meta = {
                "date": raw_ts[:10] if len(raw_ts) >= 10 else "",
                "score": h.get("score"),
            }
            db_skipped_meta[u] = meta
            if j_id:
                db_skipped_meta[j_id] = meta

    return applied_urls, queued_urls, db_skipped_meta


def format_linkedin_skip_reason(
    vac_url,
    job_id,
    min_score,
    applied_urls,
    queued_urls,
    db_skipped_meta,
    session_applied_ids,
    session_queued_ids,
    session_skipped_meta,
    seen_session_job_ids,
):
    """
    Возвращает честное и прозрачное объяснение пропуска карточки:
    чётко различает повторы внутри текущей сессии и записи из прошлых запусков в БД.
    """
    if (vac_url and vac_url in applied_urls) or (job_id and job_id in applied_urls):
        if (vac_url and vac_url in session_applied_ids) or (job_id and job_id in session_applied_ids):
            return f"Уже отправлен отклик в этой сессии: {vac_url}"
        return f"Уже откликались ранее: {vac_url}"

    if (vac_url and vac_url in queued_urls) or (job_id and job_id in queued_urls):
        if (vac_url and vac_url in session_queued_ids) or (job_id and job_id in session_queued_ids):
            return f"Уже добавлена в отложенные в этой сессии: {vac_url}"
        return f"Ссылка уже сохранена в отложенные сообщения: {vac_url}"

    sess_skip = (session_skipped_meta.get(job_id) if job_id else None) or (
        session_skipped_meta.get(vac_url) if vac_url else None
    )
    if sess_skip is not None:
        sc = sess_skip.get("score")
        ms = sess_skip.get("min_score", min_score)
        prev_loc = sess_skip.get("location", "")
        parts = []
        if sc is not None:
            parts.append(f"скор {sc}/10, порог {ms}")
        if prev_loc:
            parts.append(f"локация '{prev_loc}'")
        details = f" ({', '.join(parts)})" if parts else ""
        return f"Уже просмотрена в этой сессии{details}: {vac_url}"

    if job_id and job_id in seen_session_job_ids:
        return f"Уже просмотрена в этой сессии: {vac_url}"

    db_skip = (db_skipped_meta.get(job_id) if job_id else None) or (
        db_skipped_meta.get(vac_url) if vac_url else None
    )
    if db_skip is not None:
        parts = []
        if db_skip.get("date"):
            parts.append(db_skip["date"])
        if db_skip.get("score") is not None:
            parts.append(f"скор {db_skip['score']}/10, порог {min_score}")
        if parts:
            return f"Пропущена в прошлом запуске ({', '.join(parts)}): {vac_url}"
        return f"Пропущена в прошлом запуске по скору: {vac_url}"

    return None


def run_linkedin_agent():
    parser = argparse.ArgumentParser(description="Автопилот поиска и отклика на вакансии в LinkedIn")
    parser.add_argument("--query", type=str, default=None, help="Поисковый запрос (например: 'Java Developer')")
    parser.add_argument("--location", type=str, default=None, help="Локация поиска (например: 'Worldwide', 'Cyprus')")
    parser.add_argument("--remote-only", action="store_true", default=None, help="Искать только Full Remote вакансии")
    parser.add_argument("--easy-apply-only", action="store_true", default=None, help="Откликаться только на вакансии с Easy Apply")
    parser.add_argument("--headless", action="store_true", default=None, help="Запуск в фоновом headless режиме")
    parser.add_argument("--headful", "--no-headless", action="store_true", default=False, help="Запуск с видимым окном браузера")
    parser.add_argument("--max-apps", type=int, default=None, help="Максимум откликов за один прогон")
    parser.add_argument("--job-url", type=str, default=None, help="Целевой URL конкретной вакансии для точечного отклика (например: https://www.linkedin.com/jobs/view/4488382735/)")
    parser.add_argument("--period", type=str, default=None, help="Период поиска вакансий (1, 2, 3, 7, 14, 21, 30 или all)")
    parser.add_argument("--substage", choices=["easy", "ats", "all"], default=None, help="Выбор подэтапа: easy (только Easy Apply), ats (только сторонние сайты ATS), all")
    parser.add_argument("--recheck-skipped", action="store_true", default=False, help="Игнорировать ранее пропущенные по скору вакансии и проверить их заново")
    args = parser.parse_args()

    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    if args.headful:
        is_headless = False
    elif args.headless is not None:
        is_headless = args.headless

    cfg = load_json(CONFIG_PATH, {})
    qa_cfg = load_json(QA_PATH, {})

    if args.substage == "ats":
        print("\n" + "=" * 80)
        print("[LinkedIn Substage] Запуск пакетных откликов на сторонних сайтах компании (ATS)...")
        print("=" * 80)
        from ats.ats_handler import process_ats_queue
        streamer = BrowserStreamer(stage_name="LinkedIn ATS")
        with sync_playwright() as p:
            sent = process_ats_queue(
                streamer=streamer,
                playwright_instance=p,
                is_headless=is_headless,
                candidate_cfg=cfg.get("candidate", {}),
                qa_cfg=qa_cfg,
                source="linkedin"
            )
        print(f"[LinkedIn ATS] Обработка завершена. Успешно отправлено: {sent}")
        return

    history = db.get_all_vacancies()
    applied_urls, queued_urls, db_skipped_meta = build_linkedin_history_index(
        history,
        db.get_queued_vac_urls(source="linkedin"),
        recheck_skipped=args.recheck_skipped,
    )
    session_applied_ids = set()
    session_queued_ids = set()
    session_skipped_meta = {}
    seen_session_job_ids = set()

    linkedin_cfg = cfg.get("linkedin", {})
    search_queries = [args.query] if args.query else (linkedin_cfg.get("search_queries") or cfg.get("search_queries") or [])
    locations = [args.location] if args.location else linkedin_cfg.get("locations", ["Worldwide", "Cyprus", "Serbia", "Georgia", "Armenia", "United Arab Emirates"])
    remote_only = args.remote_only if args.remote_only is not None else linkedin_cfg.get("remote_only", False)
    easy_apply_only = True if args.substage == "easy" else (args.easy_apply_only if args.easy_apply_only is not None else linkedin_cfg.get("easy_apply_only", False))
    max_apps = args.max_apps or linkedin_cfg.get("max_applications_per_run", 25)
    if args.period:
        p_str = str(args.period).lower().strip()
        if p_str in ["1", "2", "3"]:
            time_filter = "r86400"
        elif p_str in ["7", "14"]:
            time_filter = "r604800"
        elif p_str in ["21", "30"]:
            time_filter = "r2592000"
        elif p_str in ["all", "inf", "infinite", "0", "none"]:
            time_filter = None
        else:
            time_filter = "r86400"
    else:
        time_filter = linkedin_cfg.get("time_filter", "r86400")
    min_score = cfg.get("min_fit_score", 7)

    candidate_cfg = cfg.get("candidate", {})
    resume_text = cfg.get("resume", "")
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    lm_studio_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("LinkedIn")

    llm_client = get_llm_client(lm_studio_url)

    cover_letters = cfg.get("cover_letters", {})
    default_letter_en = cover_letters.get("en", "")
    cv_files_cfg = cfg.get("cv_files") if isinstance(cfg.get("cv_files"), dict) else {}
    pdf_path_en = cv_files_cfg.get("en") or cv_files_cfg.get("ru") or ""

    cand_display = candidate_cfg.get("name_en") or candidate_cfg.get("name") or "Candidate"
    cand_role = candidate_cfg.get("title") or (cfg.get("resume_titles") or {}).get("en") or (cfg.get("resume_titles") or {}).get("ru") or ""
    print("\n" + "=" * 80)
    print(f"ЗАПУСК ИНТЕЛЛЕКТУАЛЬНОГО АГЕНТА LINKEDIN{f' ({cand_role})' if cand_role else ''}")
    print(f"Кандидат: {cand_display}")
    print(f"Запросы: {search_queries}")
    print(f"Локации: {locations}")
    print(f"Только удаленка: {'Да' if remote_only else 'Нет (Удаленка + Релокация)'}")
    print(f"Только Easy Apply: {'Да' if easy_apply_only else 'Нет (Easy Apply + ATS Handler)'}")
    print(f"Минимальный скор: {min_score}/10 | Лимит откликов: {max_apps}")
    print("=" * 80 + "\n")

    cleanup_stale_singleton_lock(LINKEDIN_USER_DATA_DIR)

    applied_count = 0
    deferred_count = 0
    skipped_count = 0

    with sync_playwright() as p:
        context = launch_auth_browser(
            p,
            user_data_dir=LINKEDIN_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920},
            offscreen_mode=False,
            prefer_system_chrome=False,
            locale="en-US",
            timezone_id="Europe/Moscow",
            hide_window=True,
            )

        context.add_init_script("""
            window.close = function() {
                console.log('[Autopilot] Intercepted window.close() call');
            };
        """)

        page = context.pages[0] if context.pages else context.new_page()
        try:
            Stealth(iframe_content_window=False).apply_stealth_sync(page)
        except Exception:
            pass

        auth_file = os.path.abspath("./linkedin_auth_state.json")
        if os.path.exists(auth_file):
            try:
                with open(auth_file, "r", encoding="utf-8") as f_st:
                    saved_st = json.load(f_st)
                    if "cookies" in saved_st and saved_st["cookies"]:
                        context.add_cookies(saved_st["cookies"])
                        print(f"[LINKEDIN] Авторизационные куки LinkedIn загружены ({len(saved_st['cookies'])} шт.)")
            except Exception as e_cook:
                print(f"[LINKEDIN] Ошибка загрузки cookies LinkedIn: {e_cook}")

        streamer = BrowserStreamer(stage_name="LinkedIn")
        streamer.attach(page, context)

        def get_valid_page():
            nonlocal page
            page = ensure_active_page(context, page)
            if page and streamer.active_page != page:
                streamer.attach(page, context)
            return page

        print("Открываем LinkedIn Jobs для проверки сессии...")
        nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
            get_valid_page,
            "https://www.linkedin.com/jobs",
            max_attempts=3,
            timeout_ms=35000,
            wait_until="domcontentloaded",
            hydration_timeout_sec=6.0,
            min_text_len=50,
            label="LinkedIn Jobs",
        )
        if nav_ok and page:
            try:
                page.wait_for_timeout(1500)
            except Exception:
                pass

        cur_url = (getattr(page, "url", "") or "").lower() if page else ""
        if not nav_ok or not page or cur_url.startswith("chrome-error://") or not cur_url or cur_url == "about:blank":
            print("\n" + "" * 20)
            print(f"Не удалось подключиться к LinkedIn ({nav_reason}).")
            print("Если LinkedIn заблокирован в вашей сети, включите VPN и повторите попытку.")
            print("" * 20 + "\n")
            try:
                context.close()
            except Exception:
                pass
            sys.exit(1)

        logged_in = is_linkedin_logged_in(page)
        if not logged_in:
            try:
                page.wait_for_timeout(1500)
                logged_in = is_linkedin_logged_in(page)
            except Exception:
                pass

        if not logged_in:
            print("[AUTH_REQUIRED] linkedin")
            print("\n" + "" * 20)
            print("ВЫ НЕ АВТОРИЗОВАНЫ В LINKEDIN!")
            print("Нажмите кнопку «Логин» рядом с этапом LinkedIn или запустите: ./run_linkedin_login.sh")
            print("" * 20 + "\n")
            try:
                context.close()
            except Exception:
                pass
            sys.exit(3)

        print("Сессия LinkedIn активна. Начинаем поиск вакансий...\n")

        search_targets = []
        if args.job_url:
            print(f"Точечный режим: отклик на конкретную вакансию: {args.job_url}")
            t_id = extract_job_id_from_url(args.job_url)
            applied_urls.discard(args.job_url)
            db_skipped_meta.pop(args.job_url, None)
            queued_urls.discard(args.job_url)
            if t_id:
                applied_urls.discard(t_id)
                db_skipped_meta.pop(t_id, None)
                queued_urls.discard(t_id)
            search_targets.append(("Target Vacancy", "Direct", None, [{
                "idx": 0,
                "job_id": t_id,
                "component_key": "",
                "url": args.job_url,
                "title": "Senior Backend Developer",
                "company": "Employer",
                "has_easy_apply": False,
                "mode": "direct"
            }]))
        else:
            resolved_geo_by_loc = {}
            for loc in locations:
                if loc not in resolved_geo_by_loc:
                    resolved_geo_by_loc[loc] = resolve_linkedin_geo_id(loc, allow_network=True)
            for query in search_queries:
                for loc in locations:
                    search_url = build_linkedin_search_url(
                        query=query,
                        location=loc,
                        remote_only=remote_only,
                        easy_apply_only=easy_apply_only,
                        time_filter=time_filter,
                        geo_id=resolved_geo_by_loc.get(loc, ""),
                    )
                    search_targets.append((query, loc, search_url, None))

        for query, loc, search_url, static_cards in search_targets:
            if applied_count >= max_apps:
                break

            is_direct_mode = static_cards is not None
            if is_direct_mode:
                pending_cards = list(static_cards)
            else:
                print("\n" + "=" * 70)
                print(f"Поиск: '{query}' | Локация: '{loc}'")
                print(f"URL: {search_url}")
                print("=" * 70)

                nav_ok_search, page, nav_reason_search = browser_resilience.navigate_and_verify(
                    get_valid_page,
                    search_url,
                    max_attempts=3,
                    timeout_ms=35000,
                    wait_until="domcontentloaded",
                    hydration_timeout_sec=10.0,
                    wait_selector='[role="button"][componentkey*="job-card-component-ref-"], a[href*="/jobs/view/"]',
                    min_text_len=50,
                    label="поисковой выдачи LinkedIn",
                )
                if not nav_ok_search or not page:
                    print(f"Ошибка открытия поискового URL: {nav_reason_search}")
                    page = get_valid_page()
                    continue
                browser_resilience.wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=4000, poll_ms=200)

                check_and_solve_captcha(page, "Страница поиска LinkedIn")
                dismiss_cookie_banners(page)

                pending_cards = _collect_linkedin_job_cards(page)
                print(f"Найдено вакансий в выдаче: {len(pending_cards)}")

            seen_page_keys = set()
            lazy_scroll_attempts = 0

            while pending_cards:
                if applied_count >= max_apps:
                    print(f"Достигнут лимит откликов за сессию ({max_apps}). Завершаем.")
                    break

                j_item = pending_cards.pop(0)
                card_key = j_item.get("job_id") or j_item.get("component_key") or j_item.get("url") or str(j_item.get("idx"))
                if card_key in seen_page_keys:
                    continue
                seen_page_keys.add(card_key)

                mode = j_item.get("mode", "sdui_button")
                card_idx = j_item.get("idx")
                job_id = j_item.get("job_id", "")
                comp_key = j_item.get("component_key", "")
                vac_url = j_item.get("url") or (f"https://www.linkedin.com/jobs/view/{job_id}/" if job_id else page.url)
                fallback_title = j_item.get("title") or "Vacancy"
                fallback_company = j_item.get("company", "LinkedIn Employer")
                fallback_ea = j_item.get("has_easy_apply", False)

                skip_reason_log = None
                if mode != "direct":
                    skip_reason_log = format_linkedin_skip_reason(
                        vac_url=vac_url,
                        job_id=job_id,
                        min_score=min_score,
                        applied_urls=applied_urls,
                        queued_urls=queued_urls,
                        db_skipped_meta=db_skipped_meta,
                        session_applied_ids=session_applied_ids,
                        session_queued_ids=session_queued_ids,
                        session_skipped_meta=session_skipped_meta,
                        seen_session_job_ids=seen_session_job_ids,
                    )

                if skip_reason_log:
                    print(skip_reason_log)
                elif easy_apply_only and not fallback_ea:
                    pass
                else:
                    if job_id:
                        seen_session_job_ids.add(job_id)

                    print("\n" + "-" * 65)
                    print(f"Анализируем вакансию: {vac_url}")

                    opened_ok = True
                    if mode == "sdui_button":
                        opened_ok = _open_sdui_job_card_and_wait(page, j_item)
                        if not opened_ok:
                            if "/jobs/search" not in (getattr(page, "url", "") or "") and vac_url:
                                nav_ok_vac, page, nav_reason_vac = browser_resilience.navigate_and_verify(
                                    get_valid_page,
                                    vac_url,
                                    max_attempts=3,
                                    timeout_ms=35000,
                                    wait_until="domcontentloaded",
                                    min_text_len=50,
                                    label="вакансии LinkedIn",
                                )
                                opened_ok = bool(nav_ok_vac and page)
                                if not opened_ok:
                                    print(f"Ошибка загрузки вакансии: {nav_reason_vac}")
                                    page = get_valid_page()
                            else:
                                print(f"Не удалось найти элемент карточки {card_idx} ({comp_key})")
                    else:
                        nav_ok_vac, page, nav_reason_vac = browser_resilience.navigate_and_verify(
                            get_valid_page,
                            vac_url,
                            max_attempts=3,
                            timeout_ms=35000,
                            wait_until="domcontentloaded",
                            hydration_timeout_sec=10.0,
                            wait_selector='h1, #job-details, [data-view-name*="job-detail"]',
                            min_text_len=50,
                            label="вакансии LinkedIn",
                        )
                        if not nav_ok_vac or not page:
                            print(f"Ошибка загрузки вакансии: {nav_reason_vac}")
                            page = get_valid_page()
                            opened_ok = False
                        else:
                            _wait_for_right_pane_description(page, max_wait_ms=10000)

                    if opened_ok:
                        pane_data = _extract_linkedin_right_pane_data(page)
                        if not pane_data.get("description") and not pane_data.get("isApplied"):
                            _wait_for_right_pane_description(page, max_wait_ms=10000)
                            pane_data = _extract_linkedin_right_pane_data(page)

                        if mode != "direct" and pane_data.get("isApplied"):
                            print("На LinkedIn уже стоит статус 'Applied' (уже откликались ранее).")
                            applied_urls.add(vac_url)
                            if job_id:
                                applied_urls.add(job_id)
                        else:
                            if _expand_right_pane_description(page, llm_client, model_name):
                                pane_data = _extract_linkedin_right_pane_data(page)

                            _smooth_scroll_right_pane_description(page)

                            title = pane_data.get("title") or fallback_title
                            company = pane_data.get("company") or fallback_company
                            if not title or len(title) > 90 or "notification" in title.lower():
                                title = fallback_title
                            if not company:
                                company = fallback_company

                            desc_el = page.query_selector('#job-details, .jobs-description__content, article.jobs-description__container')
                            description = pane_data.get("description") or (desc_el.inner_text().strip() if desc_el else "")
                            if not description:
                                print("Не удалось загрузить описание вакансии из правой панели — пропускаем без записи в историю.")
                            else:
                                print(f"Компания: {company} | Вакансия: {title}")

                                print(f"Оценка соответствия ({model_name})...")
                                analysis = analyze_linkedin_vacancy(
                                    client=llm_client,
                                    model_name=model_name,
                                    vacancy_title=title,
                                    company_name=company,
                                    vacancy_text=description,
                                    resume_text=resume_text,
                                    candidate_cfg=candidate_cfg
                                )
                                score = analysis.get("fit_score")
                                verdict = analysis.get("verdict", "")
                                vac_lang = analysis.get("language", "en")
                                if vac_lang not in ("ru", "en"):
                                    vac_lang = "en"

                                if analysis.get("is_error") or score is None:
                                    print(f"[Сбой нейросети] Вакансия '{title}' не проанализирована: {verdict}. Пропускаем без записи в историю; инцидент зарегистрирован в реестре ошибок.")
                                else:
                                    if score < min_score:
                                        print(f"Пропуск ({score}/10, порог {min_score}): {verdict}")
                                        sess_skip_info = {
                                            "score": score,
                                            "min_score": min_score,
                                            "location": loc,
                                        }
                                        session_skipped_meta[vac_url] = sess_skip_info
                                        if job_id:
                                            session_skipped_meta[job_id] = sess_skip_info
                                        log_application(
                                            platform="LinkedIn",
                                            title=title,
                                            company=company,
                                            url=vac_url,
                                            score=score,
                                            lang=vac_lang,
                                            status="Пропущено",
                                            reason=f"Низкий скор ({score}/10, порог {min_score}): {verdict}",
                                            verdict=verdict
                                        )
                                        skipped_count += 1
                                    else:
                                        print(f"Подходит ({score}/10, порог {min_score}) — переходим к отклику: {verdict}")

                                        easy_apply_btn = page.query_selector('[data-agent-apply-type="easy"]')
                                        external_apply_btn = page.query_selector('[data-agent-apply-type="external"]')

                                        success = False
                                        is_deferred_external = False
                                        apply_reason = ""
                                        apply_type = ""
                                        step_logs = []

                                        if easy_apply_btn and easy_apply_btn.is_visible():
                                            apply_type = "Easy Apply"
                                            print("Обнаружена кнопка 'Easy Apply'. Открываем модальное окно...")
                                            try:
                                                easy_apply_btn.scroll_into_view_if_needed(timeout=2000)
                                            except Exception:
                                                pass
                                            try:
                                                easy_apply_btn.click()
                                            except Exception:
                                                easy_apply_btn.evaluate("e => e.click()")
                                            time.sleep(1.5)

                                            easy_res = handle_linkedin_easy_apply(
                                                page=page,
                                                candidate_cfg=candidate_cfg,
                                                qa_cfg=qa_cfg,
                                                llm_client=llm_client,
                                                model_name=model_name,
                                                resume_text=resume_text,
                                                vacancy_title=title,
                                                company=company,
                                                lang=vac_lang
                                            )
                                            if isinstance(easy_res, tuple) and len(easy_res) == 3:
                                                success, apply_reason, step_logs = easy_res
                                            else:
                                                success, apply_reason = easy_res
                                                step_logs = []

                                        elif external_apply_btn and external_apply_btn.is_visible() and not easy_apply_only:
                                            apply_type = "External ATS"
                                            print("Кнопки Easy Apply нет. Обнаружена кнопка внешнего перехода 'Apply'...")
                                            ext_href = _extract_linkedin_external_apply_url(
                                                page=page,
                                                context=context,
                                                external_apply_btn=external_apply_btn,
                                                llm_client=llm_client,
                                                model_name=model_name,
                                            )

                                            if ext_href and _is_usable_external_ats_url(ext_href):
                                                ai_letter = analysis.get("cover_letter", "").strip()
                                                if ai_letter and len(ai_letter) > 20:
                                                    chosen_letter = ensure_vacancy_in_cover_letter(ai_letter, title, lang=vac_lang)
                                                else:
                                                    fallback_letter = cover_letters.get(vac_lang, default_letter_en)
                                                    chosen_letter = format_custom_cover_letter(fallback_letter, lang=vac_lang, vacancy_title=title)
                                                chosen_pdf = cfg.get("cv_files", {}).get(vac_lang, pdf_path_en)

                                                from ats import platform_router
                                                ok_def, def_reason = platform_router._enqueue_external_target_to_queue(
                                                    target_url=ext_href,
                                                    vac_url=vac_url,
                                                    source="linkedin",
                                                    title=title,
                                                    company=company,
                                                    cover_letter=chosen_letter,
                                                    pdf_path=chosen_pdf,
                                                    score=score,
                                                    lang=vac_lang,
                                                )
                                                if ok_def:
                                                    queued_urls.add(vac_url)
                                                    session_queued_ids.add(vac_url)
                                                    if job_id:
                                                        queued_urls.add(job_id)
                                                        session_queued_ids.add(job_id)
                                                    is_deferred_external = True
                                                    apply_reason = def_reason
                                                    print(f"[LinkedIn -> Отложенные] Вакансия '{title}' ({company}) — {def_reason}")
                                                else:
                                                    success = False
                                                    apply_reason = def_reason
                                            else:
                                                success = False
                                                apply_reason = "Не удалось извлечь адрес стороннего сайта"

                                        else:
                                            print("Не найдена активная кнопка отклика (Easy Apply или Apply).")
                                            success = False
                                            apply_reason = "Кнопка отклика отсутствует или неактивна"

                                        if is_deferred_external:
                                            deferred_count += 1
                                        else:
                                            if success:
                                                applied_urls.add(vac_url)
                                                session_applied_ids.add(vac_url)
                                                if job_id:
                                                    applied_urls.add(job_id)
                                                    session_applied_ids.add(job_id)
                                            else:
                                                discard_easy_apply_modal(page)

                                            status_log = "ОТПРАВЛЕНО" if success else "Ошибка"

                                            log_application(
                                                platform="LinkedIn",
                                                title=title,
                                                company=company,
                                                url=vac_url,
                                                score=score,
                                                lang=vac_lang,
                                                status=status_log,
                                                reason=f"[{apply_type}] {apply_reason}",
                                                verdict=verdict,
                                                details="\n".join(step_logs) if step_logs else ""
                                            )

                                            if success:
                                                applied_count += 1
                                                notify_user_macos("LinkedIn Отклик отправлен!", f"{company} - {title} ({score}/10)")
                                                print(f"УСПЕШНО ОТПРАВЛЕНО ({applied_count}/{max_apps}): {company} - {title}!")
                                            else:
                                                print(f"Отклик не завершен: {apply_reason}")

                                        pause_sec = random.uniform(3.5, 7.0)
                                        print(f"Пауза перед следующей вакансией: {pause_sec:.1f} сек...")
                                        try:
                                            page.wait_for_timeout(int(pause_sec * 1000))
                                        except Exception:
                                            time.sleep(pause_sec)

                if (
                    not pending_cards
                    and not is_direct_mode
                    and applied_count < max_apps
                    and mode == "sdui_button"
                    and len(seen_page_keys) < 25
                    and "/jobs/search" in (getattr(page, "url", "") or "")
                    and lazy_scroll_attempts < 3
                ):
                    new_cards = [
                        c for c in _collect_linkedin_job_cards(page)
                        if (c.get("job_id") or c.get("component_key") or c.get("url") or str(c.get("idx"))) not in seen_page_keys
                    ]
                    if not new_cards:
                        lazy_scroll_attempts += 1
                        if _scroll_linkedin_left_list_once(page):
                            try:
                                page.wait_for_timeout(900)
                            except Exception:
                                time.sleep(0.9)
                            new_cards = [
                                c for c in _collect_linkedin_job_cards(page)
                                if (c.get("job_id") or c.get("component_key") or c.get("url") or str(c.get("idx"))) not in seen_page_keys
                            ]
                    if new_cards:
                        pending_cards.extend(new_cards)

        pending_li = db.get_pending_queue_items(channel_type="ats", source="linkedin")
        if pending_li:
            print(f"\n [Отложенные сообщения] Сохранено сторонних ссылок с LinkedIn: {len(pending_li)} (раздел «Сторонние сайты (ATS)»).")

        if cfg.get("dry_run", False) and not args.headless:
            print("\n" + "" * 25)
            print("[DRY RUN РЕЖИМ] ВСЕ ВКЛАДКИ И БРАУЗЕР ОСТАВЛЕНЫ ОТКРЫТЫМИ!")
            print("Вы можете спокойно просмотреть в браузере, какие поля были заполнены.")
            print("Браузер НЕ закроется автоматически.")
            print("Когда закончите проверку, нажмите [Enter] в этом терминале:")
            print("" * 25 + "\n")
            try:
                input("Нажмите [Enter] для закрытия браузера...")
            except (EOFError, KeyboardInterrupt):
                pass
        context.close()

    print("\n" + "=" * 80)
    print("РАБОТА АГЕНТА LINKEDIN ЗАВЕРШЕНА")
    print(f"Отправлено успешных откликов: {applied_count}")
    print(f"Сохранено сторонних ссылок в отложенные сообщения: {deferred_count}")
    print(f"Пропущено вакансий: {skipped_count}")
    print("=" * 80 + "\n")

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        run_linkedin_agent()
