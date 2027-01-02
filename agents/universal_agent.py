"""
Universal Autonomous ReAct Web Agent
Универсальный агент отклика на вакансии на базе Semantic DOM и LLM Reasoning.
Работает на любых сайтах (Workday, SuccessFactors, Lever, Greenhouse, Revolut People, Huspy и др.)
без захардкоженных селекторов и ключевых слов.
"""

import os
import sys
import json
import time
import re
from urllib.parse import urlparse
from typing import Tuple, Optional, Dict, Any, List, Set

from core import db
from core.llm import (
    get_llm_client,
    safe_chat_completion,
    parse_general_json,
    build_candidate_knowledge_context,
    build_qa_knowledge_context,
    check_discovered_vacancy_fit,
    distill_ats_playbook,
    format_ats_playbook_for_prompt,
    ensure_vacancy_in_cover_letter,
)
from ats.captcha_solver import (
    is_any_captcha_on_page,
    check_and_solve_captcha,
    is_text_image_captcha_active,
    is_interactive_image_captcha_active,
)
from ats.vision_inspector import (
    diagnose_and_unblock_overlay,
    audit_submission_visual_proof,
    advise_stuck_agent_visually,
    set_post_submit_diff_context,
    reset_post_submit_diff_context,
)
from core.browser_streamer import get_active_streamer, update_stream, capture_page_screenshot
from ats.dropdown_handler import select_dropdown_option
from ats.form_auditor import (
    verify_microbatch_visually,
    format_microbatch_vision_report,
    compute_focus_clip_for_eids,
    capture_unchecked_checkbox_sample,
    _build_zoomed_comparison_png_b64,
)
from ats.ats_action_skills import (
    MAX_MICROBATCH_ACTIONS,
    MAX_CHECKBOX_MICROBATCH,
    STRATEGY_DEFAULTS,
    ActionResult,
    build_element_signature,
    classify_action_module,
    execute_text_fill,
    execute_toggle_check,
    execute_dropdown_or_autocomplete,
    execute_option_or_nav_click,
    execute_upload_cv,
    execute_page_scroll,
    _is_toggle_checked_in_dom as _skill_is_toggle_checked_in_dom,
    _values_match as _skill_values_match,
)

_FIND_AGENT_EL_JS = """
const _findAgentEl = (id, root = document) => {
    if (!root) return null;
    const direct = root.querySelector(`[data-agent-id='${id}']`);
    if (direct) return direct;
    const nodes = root.querySelectorAll('*');
    for (const n of nodes) {
        if (n.shadowRoot) {
            const found = _findAgentEl(id, n.shadowRoot);
            if (found) return found;
        }
    }
    return null;
};
const _getAllRoots = (startRoot = document) => {
    const roots = [];
    const queue = [startRoot];
    while (queue.length) {
        const r = queue.shift();
        if (!r) continue;
        roots.push(r);
        try {
            const allNodes = r.querySelectorAll('*');
            for (const n of allNodes) {
                if (n.shadowRoot) queue.push(n.shadowRoot);
            }
        } catch(e) {}
    }
    return roots;
};
const _queryAllDeep = (selector, startRoot = document) => {
    const out = [];
    const seen = new Set();
    for (const r of _getAllRoots(startRoot)) {
        try {
            for (const el of r.querySelectorAll(selector)) {
                if (!seen.has(el)) {
                    seen.add(el);
                    out.push(el);
                }
            }
        } catch(e) {}
    }
    return out;
};
const _getByIdDeep = (id, preferredRoot = null) => {
    if (!id) return null;
    if (preferredRoot && typeof preferredRoot.getElementById === 'function') {
        const hit = preferredRoot.getElementById(id);
        if (hit) return hit;
    }
    const docHit = document.getElementById(id);
    if (docHit) return docHit;
    for (const r of _getAllRoots(document)) {
        if (typeof r.getElementById === 'function') {
            const hit = r.getElementById(id);
            if (hit) return hit;
        }
    }
    return null;
};
"""

EXTRACT_DOM_JS = """(startId) => {
""" + _FIND_AGENT_EL_JS + """
    _queryAllDeep('[data-agent-id]').forEach(el => el.removeAttribute('data-agent-id'));

    const selector = [
        'a', 'button', 'input', 'textarea', 'select',
        '[role="button"]', '[role="link"]', '[role="tab"]', '[role="checkbox"]',
        '[role="radio"]', '[role="combobox"]', '[role="option"]',
        '[role="listbox"]', '[role="menuitem"]', '[contenteditable="true"]',
        '[tabindex="0"]', '[required]', '[data-testid]', '[data-name]',
        '[data-control]', '[onclick]'
    ].join(', ');

    const all = _queryAllDeep(selector);
    const seenAll = new Set(all);

    // Кликабельные листовые элементы (cursor: pointer) во всех корнях (включая Shadow DOM)
    for (const root of _getAllRoots(document)) {
        root.querySelectorAll('*').forEach(el => {
            try {
                if (el.offsetWidth > 0 && el.offsetHeight > 0 && !seenAll.has(el)) {
                    const style = window.getComputedStyle(el);
                    if (style.cursor === 'pointer' && el.children.length <= 3) {
                        const tag = el.tagName.toLowerCase();
                        if (!['html', 'body', 'script', 'style', 'svg', 'path'].includes(tag)) {
                            if (el.closest('a, button, label') && !['input', 'textarea', 'select'].includes(tag)) return;
                            if ((tag === 'span' || tag === 'div') && !(el.innerText || '').trim()) {
                                const wrap = el.parentElement;
                                if (wrap && wrap.querySelector('input[type="radio"], input[type="checkbox"], button')) return;
                            }
                            seenAll.add(el);
                            all.push(el);
                        }
                    }
                }
            } catch(e) {}
        });
    }

    const items = [];
    const itemNodes = [];
    const _docForms = Array.from(document.forms || []);
    let idx = startId;

    function isNodeVisible(node) {
        if (!node) return false;
        try {
            if (typeof node.checkVisibility === 'function') {
                return node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
            }
        } catch(e) {}
        if (node.offsetWidth <= 0 && node.offsetHeight <= 0 && (!node.getClientRects || node.getClientRects().length === 0)) {
            return false;
        }
        try {
            const s = window.getComputedStyle(node);
            return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
        } catch(e) {
            return node.offsetWidth > 0 || node.offsetHeight > 0;
        }
    }

    let activeModalRoot = null;
    let activeModalHasForm = false;
    let activeModalHasIframe = false;
    let activeModalIsStrict = false;
    try {
        const modalCands = _queryAllDeep(
            'dialog[open], [role="dialog"]:not([aria-hidden="true"]):not([data-aria-hidden="true"]), ' +
            '[role="alertdialog"]:not([aria-hidden="true"]):not([data-aria-hidden="true"]), ' +
            '[aria-modal="true"]:not([aria-hidden="true"]):not([data-aria-hidden="true"])'
        );
        for (let mi = modalCands.length - 1; mi >= 0; mi--) {
            const mc = modalCands[mi];
            if (!isNodeVisible(mc)) continue;
            const mr = mc.getBoundingClientRect();
            if (mr.width <= 0 || mr.height <= 0) continue;
            const outerDialog = mc.closest('dialog[open], [role="dialog"]:not([aria-hidden="true"]), [aria-modal="true"]:not([aria-hidden="true"])');
            const effModal = (outerDialog && isNodeVisible(outerDialog)) ? outerDialog : mc;
            const modalIframe = Array.from(effModal.querySelectorAll('iframe')).find(fr => {
                const frR = fr.getBoundingClientRect();
                return frR.width > 0 && frR.height > 0 && isNodeVisible(fr);
            });
            const hasControls = Boolean(modalIframe || effModal.querySelector('input, textarea, select, button, [role="button"], [role="radio"], [role="checkbox"], [role="combobox"]'));
            if (!hasControls) continue;
            activeModalRoot = effModal;
            activeModalHasIframe = Boolean(modalIframe);
            activeModalHasForm = Boolean(modalIframe || effModal.querySelector('input:not([type="hidden"]), textarea, select, [role="radio"], [role="checkbox"], [role="combobox"], form'));
            activeModalIsStrict = Boolean(
                effModal.getAttribute('aria-modal') === 'true' ||
                effModal.tagName.toLowerCase() === 'dialog'
            );
            break;
        }
    } catch(e) {}

    function isHiddenAriaCompanion(node) {
        if (!node || (node.tagName || '').toLowerCase() !== 'input') return false;
        const tp = (node.getAttribute('type') || '').toLowerCase();
        if (node.getAttribute('aria-hidden') === 'true' && node.getAttribute('tabindex') === '-1') return true;
        if (node.getAttribute('tabindex') === '-1' && (tp === 'checkbox' || tp === 'radio') && node.parentElement && node.parentElement.querySelectorAll('button').length >= 2) {
            return true;
        }
        return false;
    }

    function isLabelElementRequired(lbl) {
        if (!lbl) return false;
        const txt = (lbl.innerText || lbl.textContent || '');
        if (txt.includes('*')) return true;
        const cls = (typeof lbl.className === 'string' ? lbl.className : '').toLowerCase();
        if (cls.includes('required')) return true;
        try {
            const afterContent = window.getComputedStyle(lbl, '::after').content || '';
            const beforeContent = window.getComputedStyle(lbl, '::before').content || '';
            if (afterContent.includes('*') || beforeContent.includes('*')) return true;
        } catch(e) {}
        return false;
    }

    function isControlNode(node) {
        if (!node) return false;
        const t = (node.tagName || '').toLowerCase();
        if (['input', 'textarea', 'select', 'button'].includes(t)) {
            if ((node.getAttribute('type') || '').toLowerCase() === 'hidden') return false;
            if (isHiddenAriaCompanion(node)) return false;
            return true;
        }
        const realInps = Array.from(node.querySelectorAll('input:not([type="hidden"]), textarea, select')).filter(n => !isHiddenAriaCompanion(n));
        return realInps.length > 0;
    }

    function countFormControls(node) {
        if (!node) return 0;
        const nodes = Array.from(node.querySelectorAll(
            'input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]), textarea, select, [role="combobox"]'
        ));
        return nodes.filter(n => !isHiddenAriaCompanion(n)).length;
    }

    function isErrorLikeNode(node) {
        if (!node) return false;
        if (node.getAttribute('role') === 'alert') return true;
        const cls = (typeof node.className === 'string' ? node.className : '').toLowerCase();
        return (
            (cls.includes('error') || cls.includes('invalid') || cls.includes('danger') || cls.includes('feedback')) &&
            !cls.includes('label') && !cls.includes('title')
        );
    }

    function findVisualOverlayLabel(el) {
        const rect = el.getBoundingClientRect();
        if (rect.width < 24 || rect.height < 20) return '';
        const scope = (rect.width >= 80 && rect.height >= 50)
            ? ((el.parentElement && el.parentElement.closest('[class*="artboard" i], [class*="card" i], [class*="item" i], [class*="vacancy" i], [class*="job" i], [class*="tile" i], section, article, li')) || document.body)
            : (el.parentElement || document.body);
        if (!scope) return '';
        const snippets = [];
        const seen = new Set();
        const nodes = scope.querySelectorAll('h1, h2, h3, h4, h5, h6, p, span, div, strong, b');
        for (const n of nodes) {
            if (n === el || el.contains(n) || n.contains(el)) continue;
            if (n.children.length > 0) continue;
            if (n.closest('a, button, input, textarea, select')) continue;
            const nr = n.getBoundingClientRect();
            if (nr.width <= 0 || nr.height <= 0) continue;
            const ox = Math.max(0, Math.min(rect.right, nr.right) - Math.max(rect.left, nr.left));
            const oy = Math.max(0, Math.min(rect.bottom, nr.bottom) - Math.max(rect.top, nr.top));
            if (ox > 0 && oy > 0) {
                const txt = (n.innerText || n.textContent || '').trim().replace(/\\s+/g, ' ');
                if (txt && txt.length <= 80 && !seen.has(txt)) {
                    seen.add(txt);
                    snippets.push(txt);
                    if (snippets.length >= 3) break;
                }
            }
        }
        return snippets.join(' — ');
    }

    function findQuestionLabelForButtonGroup(btn) {
        let cur = btn;
        for (let depth = 0; depth < 3 && cur && cur !== document.body; depth++) {
            const p = cur.parentElement;
            if (!p || p.tagName.toLowerCase() === 'form' || p.closest('nav, header, footer') === p) break;
            if (countFormControls(p) > 0) break;
            const grpBtns = Array.from(p.querySelectorAll('button')).filter(b => isNodeVisible(b));
            if (grpBtns.length < 2 || grpBtns.length > 6) {
                cur = p;
                continue;
            }
            const headers = p.querySelectorAll(
                'label, legend, p, span, div, h1, h2, h3, h4, h5, h6'
            );
            for (const h of headers) {
                if (h === btn || h.contains(btn) || btn.contains(h)) continue;
                if (h.querySelector('button')) continue;
                if (isControlNode(h) || isErrorLikeNode(h)) continue;
                if (!isNodeVisible(h)) continue;
                const ht = (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ');
                if (ht && ht.length >= 4 && ht.length <= 240) {
                    return { label: ht, labelRequired: isLabelElementRequired(h), groupEl: p, groupBtns: grpBtns };
                }
            }
            cur = p;
        }
        return null;
    }

    function isOptionButtonActive(btn, groupBtns) {
        if (
            btn.getAttribute('aria-pressed') === 'true' ||
            btn.getAttribute('aria-checked') === 'true' ||
            btn.getAttribute('aria-selected') === 'true' ||
            ['on', 'checked', 'selected', 'active'].includes((btn.getAttribute('data-state') || '').toLowerCase()) ||
            btn.getAttribute('data-selected') === 'true' ||
            btn.getAttribute('data-active') === 'true'
        ) {
            return true;
        }
        const cls = (typeof btn.className === 'string' ? btn.className : '').toLowerCase();
        if (/\\b(selected|active|checked|pressed)\\b/.test(cls)) {
            return true;
        }
        return false;
    }

    function hasAnyButtonGroupDifference(groupBtns) {
        if (!groupBtns || groupBtns.length < 2) return false;
        if (groupBtns.some(b => isOptionButtonActive(b, groupBtns))) return true;
        const sigs = groupBtns.map(b => {
            const st = window.getComputedStyle(b);
            return `${b.className}|${st.backgroundColor}|${st.borderColor}|${st.color}`;
        });
        return new Set(sigs).size > 1;
    }

    function findFieldLabel(el) {
        const tag = el.tagName.toLowerCase();
        const role = (el.getAttribute('role') || '').toLowerCase();
        const isToggleRole = ['checkbox', 'radio', 'switch'].includes(role);
        const isComboboxCtrl = (
            role === 'combobox' ||
            el.getAttribute('aria-haspopup') === 'listbox' ||
            el.getAttribute('data-slot') === 'select-trigger' ||
            (tag === 'button' && !isToggleRole && el.hasAttribute('data-state') && (el.hasAttribute('aria-controls') || !!el.querySelector('[data-placeholder]')))
        );
        if (!isComboboxCtrl && !isToggleRole && (tag === 'a' || tag === 'button' || tag === 'li' || (tag === 'input' && (el.type === 'submit' || el.type === 'button')) || ['button', 'link', 'tab', 'menuitem', 'option'].includes(role))) {
            const ownText = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim().replace(/\\s+/g, ' ');
            if (tag === 'button' && (el.getAttribute('type') || '').toLowerCase() !== 'submit' && ownText && ownText.length <= 40) {
                const grp = findQuestionLabelForButtonGroup(el);
                if (grp && grp.label && grp.label !== ownText) {
                    return grp.label;
                }
            }
            if (ownText) return ownText;
            const img = el.querySelector('img[alt]');
            if (img && img.getAttribute('alt')) return img.getAttribute('alt').trim();
            return findVisualOverlayLabel(el);
        }

        // 1. Явные связи (label[for], оборачивающий label одного поля, aria-labelledby)
        const elRoot = el.getRootNode ? el.getRootNode() : document;
        if (el.id) {
            const forSelector = `label[for="${CSS.escape(el.id)}"]`;
            const lbl = (elRoot && elRoot.querySelector ? elRoot.querySelector(forSelector) : null) || document.querySelector(forSelector);
            if (lbl) {
                const t = (lbl.innerText || lbl.textContent || '').trim().replace(/\\s+/g, ' ');
                if (t) return t;
            }
        }
        const parentLbl = el.closest('label');
        if (parentLbl && countFormControls(parentLbl) <= 1) {
            const t = (parentLbl.innerText || parentLbl.textContent || '').trim().replace(/\\s+/g, ' ');
            if (t) return t;
        }
        const ariaLblBy = el.getAttribute('aria-labelledby');
        if (ariaLblBy) {
            const parts = ariaLblBy.trim().split(/\\s+/).map(id => {
                const ref = _getByIdDeep(id, elRoot);
                return ref ? (ref.innerText || ref.textContent || '').trim().replace(/\\s+/g, ' ') : '';
            }).filter(Boolean);
            if (parts.length) return parts.join(' ');
        }

        // 2. Локальный контейнер ОДНОГО поля и соседние подписи (включая плавающие placeholder'ы вроде .t-input__vis-ph)
        const isToggleEl = (tag === 'input' && (el.type === 'checkbox' || el.type === 'radio')) || ['checkbox', 'radio', 'switch'].includes(role);
        const maxSibLen = isToggleEl ? 300 : 150;
        let cur = el;
        for (let depth = 0; depth < 3 && cur && cur !== document.body; depth++) {
            let prev = cur.previousElementSibling;
            while (prev) {
                if (isControlNode(prev)) break;
                if (!isErrorLikeNode(prev)) {
                    const prevText = (prev.innerText || prev.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (prevText && prevText.length < maxSibLen) {
                        return prevText;
                    }
                }
                prev = prev.previousElementSibling;
            }

            let next = cur.nextElementSibling;
            while (next) {
                if (isControlNode(next)) break;
                if (!isErrorLikeNode(next)) {
                    const nextText = (next.innerText || next.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (nextText && nextText.length < maxSibLen) {
                        return nextText;
                    }
                }
                next = next.nextElementSibling;
            }

            const p = cur.parentElement;
            if (!p || countFormControls(p) > 1) {
                // Никогда не заимствуем label у родительского <form> или контейнера с несколькими полями
                break;
            }
            const headers = p.querySelectorAll(
                'label, legend, [class*="label" i], [class*="vis-ph" i], [class*="placeholder" i], ' +
                '[class*="title" i], [class*="prompt" i], [class*="header" i], [class*="question" i], [class*="caption" i], ' +
                'h1, h2, h3, h4, h5, h6'
            );
            for (const h of headers) {
                if (h !== el && !h.contains(el) && !isControlNode(h) && !isErrorLikeNode(h)) {
                    const hFor = (h.getAttribute('for') || '').trim();
                    if (hFor && hFor !== (el.id || '')) continue;
                    const ht = (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (ht && ht.length < 150) return ht;
                }
            }
            cur = p;
        }

        // 3. Собственные атрибуты элемента (placeholder приоритетнее общих aria-label вроде "oneline")
        if (el.getAttribute('placeholder')) {
            return el.getAttribute('placeholder').trim();
        }
        const aria = (el.getAttribute('aria-label') || '').trim();
        if (aria && !/^(\\s*input|text|oneline|textarea|type and press enter|new\\s*)$/i.test(aria) && !aria.toLowerCase().includes('press enter')) {
            return aria;
        }
        if (el.getAttribute('data-testid')) {
            return el.getAttribute('data-testid').replace(/[-_]/g, ' ').trim();
        }
        if (el.getAttribute('data-name')) {
            return el.getAttribute('data-name').replace(/[-_]/g, ' ').trim();
        }
        if (el.getAttribute('title')) {
            return el.getAttribute('title').trim();
        }
        if (el.getAttribute('name')) {
            return el.getAttribute('name').trim();
        }
        if (isComboboxCtrl) {
            const ownText = (el.innerText || el.textContent || el.value || '').trim().replace(/\\s+/g, ' ');
            if (ownText) return ownText;
        }
        if (isToggleEl) {
            const qBox = el.closest('[role="listitem"], [role="radiogroup"], [role="group"], [role="list"], fieldset');
            if (qBox) {
                const qRoot = el.getRootNode ? el.getRootNode() : document;
                const qAriaBy = qBox.getAttribute('aria-labelledby');
                if (qAriaBy) {
                    const qParts = qAriaBy.trim().split(/\\s+/).map(id => {
                        const ref = _getByIdDeep(id, qRoot);
                        return ref ? (ref.innerText || ref.textContent || '').trim().replace(/\\s+/g, ' ') : '';
                    }).filter(Boolean);
                    if (qParts.length) return qParts.join(' ');
                }
                const qAriaLbl = (qBox.getAttribute('aria-label') || '').trim();
                if (qAriaLbl) return qAriaLbl;
                const qHead = qBox.querySelector('legend, [role="heading"], h1, h2, h3, h4, h5, h6, [class*="question" i], [class*="title" i], [class*="header" i]');
                if (qHead && !qHead.contains(el) && !qHead.querySelector('input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]')) {
                    const qt = (qHead.innerText || qHead.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (qt && qt.length <= 240) return qt;
                }
            }
            const dv = (el.getAttribute('data-value') || '').trim();
            if (dv && dv !== '__other_option__') return dv;
        }
        return aria || '';
    }

    function findFieldError(el) {
        // 1. Проверяем реальные ошибки формата HTML5 (не шумим ERROR на untouched required valueMissing — для них есть [REQUIRED])
        if (el.validity && !el.validity.valid && !el.validity.valueMissing && el.validationMessage) {
            return el.validationMessage;
        }

        // 2. Стандартный доступный атрибут W3C ARIA aria-invalid
        if (el.getAttribute('aria-invalid') === 'true') {
            const errId = el.getAttribute('aria-errormessage') || el.getAttribute('aria-describedby');
            if (errId) {
                const ref = _getByIdDeep(errId, el.getRootNode ? el.getRootNode() : document);
                if (ref && isNodeVisible(ref)) {
                    const t = (ref.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (t) return t;
                }
            }
            return 'Invalid field value';
        }

        // 3. Проверяем сообщения об ошибках в DOM рядом с элементом (ТОЛЬКО РЕАЛЬНО ВИДИМЫЕ, не переходим в общий контейнер формы)
        const _extractVisibleErrorFrom = (container) => {
            if (!container) return '';
            const errEls = container.querySelectorAll('[class*="error" i], [class*="invalid" i], [role="alert"], [class*="invalid-feedback" i], [class*="danger" i]');
            for (const ee of errEls) {
                if (ee !== el && !ee.contains(el) && isNodeVisible(ee)) {
                    const tag = ee.tagName.toUpperCase();
                    if (tag === 'LABEL' || tag === 'INPUT' || tag === 'FORM' || tag === 'BUTTON' || tag === 'TEXTAREA' || tag === 'SELECT') {
                        continue;
                    }
                    const cls = (typeof ee.className === 'string' ? ee.className : '').toLowerCase();
                    if (cls.includes('label') || cls.includes('input') || cls.includes('group') || cls.includes('form') || cls.includes('wrapper') || cls.includes('button') || cls.includes('field')) {
                        continue;
                    }
                    // Только видимый текст! Не использовать скрытый textContent шаблонов
                    const et = (ee.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (et && et.length >= 2 && et.length <= 150) {
                        return et;
                    }
                }
            }
            return '';
        };
        let cur = el;
        for (let depth = 0; depth < 3 && cur && cur !== document.body; depth++) {
            const p = cur.parentElement;
            if (!p || countFormControls(p) > 1) break;
            const foundErr = _extractVisibleErrorFrom(p);
            if (foundErr) return foundErr;
            cur = p;
        }
        const grpErrWrap = el.closest('[role="radiogroup"], [role="group"], [role="list"]');
        if (grpErrWrap && grpErrWrap.tagName.toLowerCase() !== 'form' && countFormControls(grpErrWrap) <= 1) {
            const grpErr = _extractVisibleErrorFrom(grpErrWrap);
            if (grpErr) return grpErr;
        }
        const qErrCard = el.closest('[role="listitem"], fieldset, [class*="question" i], [class*="field" i]');
        if (qErrCard && qErrCard.tagName.toLowerCase() !== 'form' && qErrCard.querySelectorAll('[role="radiogroup"], fieldset').length <= 1 && countFormControls(qErrCard) <= 1) {
            const cardErr = _extractVisibleErrorFrom(qErrCard);
            if (cardErr) return cardErr;
        }
        return '';
    }

    function getExpectedType(tag, type, label, placeholder, name) {
        if (type === 'file') return 'RESUME_FILE';
        if (type === 'url') return 'URL';
        if (type === 'email') return 'EMAIL';
        if (type === 'tel') return 'PHONE';
        return '';
    }

    function findFileSectionContext(el) {
        // Заголовок секции загрузки файла выше виджета (структурно-позиционный, не по ключевым словам):
        // позволяет LLM различить несколько одинаковых виджетов 'Attach' (resume vs cover letter).
        try {
            const elRect = el.getBoundingClientRect();
            let cur = el;
            for (let depth = 0; depth < 5 && cur && cur !== document.body; depth++) {
                const tag = cur.tagName.toLowerCase();
                if (tag === 'form' || tag === 'fieldset') break;
                const headers = cur.querySelectorAll(
                    'legend, [role="heading"], h1, h2, h3, h4, h5, h6, ' +
                    '[class*="question" i], [class*="title" i], [class*="heading" i], ' +
                    '[class*="prompt" i], [class*="caption" i]'
                );
                for (const h of headers) {
                    if (h !== el && h.tagName.toLowerCase() !== 'form' && !isControlNode(h) && !isErrorLikeNode(h)) {
                        const ht = (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ');
                        if (ht && ht.length < 120 && isNodeVisible(h)
                            && h.getBoundingClientRect().bottom <= elRect.top + 4) {
                            return ht;
                        }
                    }
                }
                if (countFormControls(cur) > 2) break;
                cur = cur.parentElement;
            }
        } catch (e) {}
        return '';
    }

    for (const el of all) {
        const tagLower = el.tagName.toLowerCase();
        const typeLower = (el.getAttribute('type') || '').toLowerCase();
        const roleLower = (el.getAttribute('role') || '').toLowerCase();
        const isFile = (tagLower === 'input' && typeLower === 'file');
        const isToggle = (tagLower === 'input' && (typeLower === 'checkbox' || typeLower === 'radio')) || ['checkbox', 'radio', 'switch'].includes(roleLower);

        // Пропускаем внутренние CSS-контроллеры выпадающих списков (tabindex="-1" + соседний aria-haspopup/expanded)
        if (isToggle && el.getAttribute('tabindex') === '-1') {
            const sib = el.nextElementSibling;
            const nm = (el.getAttribute('name') || '').toLowerCase();
            if (nm.includes('dropdown') || (sib && (sib.hasAttribute('aria-haspopup') || sib.hasAttribute('aria-expanded')))) {
                continue;
            }
        }

        // Пропускаем скрытый внутренний companion <input> у Radix/HeadlessUI/shadcn чекбоксов, если рядом есть видимый [role="checkbox"|"radio"|"switch"]
        if (tagLower === 'input' && (typeLower === 'checkbox' || typeLower === 'radio')) {
            const stComp = window.getComputedStyle(el);
            const isHiddenCompanion = (
                el.getAttribute('aria-hidden') === 'true' ||
                stComp.pointerEvents === 'none' ||
                parseFloat(stComp.opacity || '1') <= 0.05
            );
            if (isHiddenCompanion && el.parentElement) {
                const rolePeer = el.parentElement.querySelector('[role="checkbox"], [role="radio"], [role="switch"]');
                if (rolePeer && isNodeVisible(rolePeer)) {
                    continue;
                }
            }
        }

        // Пропускаем неинтерактивные контейнеры-обёртки (div/span/p с data-testid=""), содержащие реальные поля ввода
        if (['div', 'span', 'p', 'section', 'article'].includes(tagLower)
            && !['button', 'link', 'tab', 'checkbox', 'radio', 'switch', 'combobox', 'option', 'menuitem'].includes(roleLower)
            && !el.hasAttribute('onclick')
            && el.getAttribute('contenteditable') !== 'true'
            && el.getAttribute('tabindex') !== '0'
            && countFormControls(el) > 0) {
            continue;
        }
        // Не дублируем <img> внутри уже интерактивных <a> / <button>
        if (tagLower === 'img' && el.closest('a, button')) {
            continue;
        }
        
        let isVis = false;
        const isComboboxRole = (
            roleLower === 'combobox' ||
            Boolean(el.closest('[class*="select__control" i], [class*="select__value-container" i]'))
        );
        try {
            if (typeof el.checkVisibility === 'function') {
                isVis = el.checkVisibility({
                    checkOpacity: !(isToggle || isComboboxRole),
                    checkVisibilityCSS: true
                });
            } else {
                isVis = (el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0);
            }
        } catch(e) {
            isVis = (el.offsetWidth > 0 || el.offsetHeight > 0);
        }

        const rect = el.getBoundingClientRect();
        const curScrollXPre = window.scrollX || window.pageXOffset || 0;
        const curScrollYPre = window.scrollY || window.pageYOffset || 0;
        const absLeftPre = rect.left + curScrollXPre;
        const absRightPre = rect.right + curScrollXPre;
        const absBottomPre = rect.bottom + curScrollYPre;
        const docWPre = Math.max(
            window.innerWidth || 1280,
            document.documentElement ? (document.documentElement.scrollWidth || 0) : 0,
            document.body ? (document.body.scrollWidth || 0) : 0
        );
        const isOffScreenRect = (absRightPre <= -100 || absLeftPre >= (docWPre + 500) || absBottomPre <= -100);

        let hasVisibleLabel = false;
        if ((isToggle || isFile) && (!isVis || rect.width <= 0 || rect.height <= 0 || isOffScreenRect)) {
            const elRoot = el.getRootNode ? el.getRootNode() : document;
            if (el.id) {
                const forSel = `label[for="${CSS.escape(el.id)}"]`;
                const lbl = (elRoot && elRoot.querySelector ? elRoot.querySelector(forSel) : null) || document.querySelector(forSel);
                if (lbl && isNodeVisible(lbl)) hasVisibleLabel = true;
            }
            if (!hasVisibleLabel) {
                const pLbl = el.closest('label');
                if (pLbl && isNodeVisible(pLbl)) hasVisibleLabel = true;
            }
        }

        // Условно скрытый input[type="file"] внутри секции с display:none / visibility:hidden / [hidden]
        // (например, скрытое поле документа в Avature/Emirates) не должен попадать в список активных полей;
        // при этом стилизованный скрытый input[type="file"] внутри ВИДИМОГО виджета/лейбла сохраняется.
        if (isFile && !isVis && !hasVisibleLabel) {
            let fileAncHidden = false;
            let pFile = el.parentElement;
            for (let d = 0; d < 10 && pFile && pFile !== document.body; d++) {
                if (pFile.hasAttribute('hidden')) {
                    fileAncHidden = true;
                    break;
                }
                const pcs = window.getComputedStyle(pFile);
                if (pcs.display === 'none' || pcs.visibility === 'hidden') {
                    fileAncHidden = true;
                    break;
                }
                pFile = pFile.parentElement;
            }
            if (fileAncHidden) {
                continue;
            }
        }

        if (!isVis && !isFile && !hasVisibleLabel) continue;
        if (!isFile && !hasVisibleLabel && (rect.width <= 0 || rect.height <= 0)) continue;

        // Отсеиваем off-screen элементы по обеим осям (например, CSS honeypot-поля на left: -10000px
        // или скрытые за пределами документа слайды), не трогая скрытые input[type="file"] и sr-only toggles с видимым label.
        if (!isFile && !hasVisibleLabel && isOffScreenRect) {
            continue;
        }

        const origTag = el.tagName.toLowerCase();
        const sameSelectCtrlEarly = el.closest('[class*="control" i], .select-shell');
        const btnAriaEarly = (el.getAttribute('aria-label') || '').toLowerCase();
        const inIndicatorsEarly = Boolean(el.closest('[class*="indicators" i]'));
        const isIndicatorBtnOfCombobox = Boolean(
            origTag === 'button' &&
            sameSelectCtrlEarly &&
            sameSelectCtrlEarly.querySelector('input[role="combobox"]') &&
            (inIndicatorsEarly || btnAriaEarly.includes('toggle') || btnAriaEarly.includes('clear'))
        );
        if (isIndicatorBtnOfCombobox) {
            continue;
        }

        // Пропускаем безымянные кнопки форматирования в тулбаре rich-text редактора (B / I / UL / Link),
        // у которых нет собственного текста, aria-label и title, и рядом лежит [contenteditable="true"].
        if (origTag === 'button' && typeLower !== 'submit' && !isToggle) {
            const ownTxtEarly = (el.innerText || el.textContent || '').trim();
            const ownTitleEarly = (el.getAttribute('title') || '').trim();
            if (!ownTxtEarly && !btnAriaEarly.trim() && !ownTitleEarly) {
                let pEdit = el.parentElement;
                let nearRichEditor = false;
                for (let d = 0; d < 4 && pEdit && pEdit !== document.body; d++) {
                    if (pEdit.querySelector('[contenteditable="true"]')) {
                        nearRichEditor = true;
                        break;
                    }
                    pEdit = pEdit.parentElement;
                }
                if (nearRichEditor) {
                    continue;
                }
            }
        }

        idx++;
        el.setAttribute('data-agent-id', String(idx));

        let text = (
            origTag === 'input' || origTag === 'textarea'
                ? (el.value || el.getAttribute('placeholder') || '')
                : (el.innerText || el.textContent || el.getAttribute('value') || el.getAttribute('placeholder') || '')
        ).trim().replace(/\\s+/g, ' ');
        if (text.length > 80) text = text.slice(0, 80) + '...';

        let label = findFieldLabel(el);
        let fileContext = '';
        if (isFile) fileContext = findFileSectionContext(el);
        let error = findFieldError(el);
        let type = el.getAttribute('type') || '';
        let placeholder = el.getAttribute('placeholder') || '';
        let name = el.getAttribute('name') || '';
        let expects = getExpectedType(el.tagName.toLowerCase(), type, label, placeholder, name);

        // Распознавание кастомных combobox / pickers (включая селекторы кода страны телефона и autocomplete select-инпуты)
        const placeholderRe = /^(select|choose|none|--|no selection|bitte wahlen|bitte wählen|выберите|выбрать|wybierz|sélectionner|seleccionar|kies|\\?)/i;
        const clsStr = (typeof el.className === 'string' ? el.className : '').toLowerCase();
        const phoneWrapSel = '.iti, .react-tel-input, .PhoneInput, [class*="phone-input" i], [class*="tel-input" i], [class*="phone" i]';
        const telInputSel = 'input[type="tel"], input[name*="phone" i], input[id*="phone" i]';
        const dialCodeRe = /(?:^|[\\s(])(\\+\\d{1,4})(?=[\\s)\\-:]|$)/;
        // Обходим предков вверх (до 12 уровней, не выходя за form/main и <=4 контролов):
        // на Greenhouse <div class="phone-input__country"> матчит [class*="phone-input"], но НЕ содержит
        // <input type="tel">, который лежит на уровень выше в <fieldset class="phone-input">.
        let hasSiblingTelInput = false;
        let pWrap = el.parentElement;
        for (let d = 0; d < 12 && pWrap && pWrap !== document.body && pWrap !== document.documentElement; d++) {
            const pTag = (pWrap.tagName || '').toLowerCase();
            if (pTag === 'form' || pTag === 'main') break;
            if (countFormControls(pWrap) > 4) break;
            const sibTel = pWrap.querySelector(telInputSel);
            if (sibTel && sibTel !== el && pWrap.matches(phoneWrapSel)) {
                hasSiblingTelInput = true;
                break;
            }
            pWrap = pWrap.parentElement;
        }
        // Универсальное структурное распознавание нативного <select> с диал-кодами (+1, +49, +381...)
        // рядом с <input type="tel"> в Tailwind/кастомных формах без спец-классов (.iti/.PhoneInput).
        let isNativePhonePrefixSelect = false;
        if (!hasSiblingTelInput && origTag === 'select') {
            let pTel = el.parentElement;
            for (let d = 0; d < 4 && pTel && pTel !== document.body && pTel !== document.documentElement; d++) {
                const pTag = (pTel.tagName || '').toLowerCase();
                if (pTag === 'form' || pTag === 'main') break;
                if (countFormControls(pTel) <= 3 && pTel.querySelector(telInputSel)) {
                    const dialCodeOpts = Array.from(el.options || []).filter(o => dialCodeRe.test((o.text || o.value || '').trim()));
                    if (dialCodeOpts.length >= 2) {
                        hasSiblingTelInput = true;
                        isNativePhonePrefixSelect = true;
                    }
                    break;
                }
                pTel = pTel.parentElement;
            }
        }
        const isPhoneCountryPicker = Boolean(
            (hasSiblingTelInput && origTag !== 'input' && origTag !== 'select') ||
            clsStr.includes('selected-flag') ||
            clsStr.includes('phoneinputcountry') ||
            clsStr.includes('country-code')
        );
        const isAutocompleteSelectInput = Boolean(
            origTag === 'input' &&
            ['', 'text', 'search'].includes(typeLower) &&
            (
                (el.getAttribute('autocomplete') === 'off' && placeholder && placeholderRe.test(placeholder.trim())) ||
                Boolean(el.closest('.select2-selection, [role="combobox"]'))
            )
        );
        const isCombobox = (
            el.getAttribute('aria-haspopup') === 'listbox' ||
            el.getAttribute('role') === 'combobox' ||
            el.getAttribute('data-slot') === 'select-trigger' ||
            isPhoneCountryPicker ||
            isAutocompleteSelectInput ||
            (origTag === 'input' && type === 'button') ||
            (el.getAttribute('data-name') && (el.getAttribute('data-name').includes('location') || el.getAttribute('data-name').includes('country'))) ||
            (origTag !== 'a' && el.hasAttribute('aria-expanded')) ||
            (origTag === 'button' && el.hasAttribute('data-state') && (el.hasAttribute('aria-controls') || !!el.querySelector('[data-placeholder]')))
        );

        let tag = origTag;
        if (isCombobox && origTag !== 'select') {
            tag = 'combobox';
        }
        if (isPhoneCountryPicker && !label.toLowerCase().includes('country') && !label.toLowerCase().includes('страна') && !label.toLowerCase().includes('code')) {
            const curCodeHint = (text || el.getAttribute('title') || '').trim();
            label = curCodeHint ? `Phone country code (${curCodeHint})` : 'Phone country code';
        }

        let options = [];
        const isContentEditable = Boolean(
            el.isContentEditable || (el.getAttribute('contenteditable') || '').toLowerCase() === 'true'
        );
        let val = isToggle
            ? ''
            : (isContentEditable
                ? (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ')
                : (el.value || ''));
        let cbPlaceholder = placeholder;
        const isExpanded = el.getAttribute('aria-expanded') === 'true' || el.getAttribute('data-state') === 'open';

        if (origTag === 'select') {
            options = Array.from(el.options).map(o => (o.text || o.value || '').trim()).filter(Boolean).slice(0, 15);
            const sel = el.options[el.selectedIndex];
            if (sel) {
                val = (sel.text || sel.value || '').trim();
                if (!el.value || sel.disabled || placeholderRe.test(val)) {
                    cbPlaceholder = val || cbPlaceholder;
                    val = '';
                }
            }
        } else if (isCombobox && origTag !== 'input') {
            const s2Choices = Array.from(el.querySelectorAll('.select2-selection__choice')).filter(isNodeVisible);
            if (s2Choices.length > 0) {
                const choiceVals = s2Choices
                    .map(ch => (ch.innerText || ch.textContent || '').replace(/^[×x\u00d7]\\s*/, '').trim().replace(/\\s+/g, ' '))
                    .filter(Boolean);
                if (choiceVals.length > 0) {
                    val = choiceVals.join(', ');
                }
            }
            if (!val) {
                const dpAttr = el.getAttribute('data-placeholder');
                const dpChild = el.querySelector('[data-placeholder]');
                const dpChildVis = (dpChild && isNodeVisible(dpChild))
                    ? (dpChild.innerText || dpChild.textContent || '').trim().replace(/\\s+/g, ' ')
                    : '';
                const hasPlaceholderAttr = (dpAttr !== null && (dpAttr === '' || dpAttr === text)) || (!!dpChildVis && dpChildVis === text);
                if (hasPlaceholderAttr || !text || placeholderRe.test(text)) {
                    cbPlaceholder = text || cbPlaceholder;
                    val = '';
                } else if (text) {
                    val = text;
                }
            }
        } else if (isCombobox && origTag === 'input' && !val) {
            const chipSel = '[class*="single-value" i], [class*="singleValue" i], [class*="selected-value" i], [class*="selectedValue" i], [class*="chip" i], .select2-selection__choice, .iti__selected-dial-code, .selected-flag[title]';
            const ctrlRoots = [];
            const explicitCtrl = el.closest('[class*="value-container" i], [class*="control" i], .select2-selection, .select2-container, .iti, .react-tel-input, .PhoneInput');
            if (explicitCtrl && countFormControls(explicitCtrl) <= 2) ctrlRoots.push(explicitCtrl);
            let anc = el.parentElement;
            for (let depth = 0; depth < 4 && anc && anc !== document.body; depth++) {
                if (countFormControls(anc) <= (hasSiblingTelInput ? 2 : 1)) {
                    ctrlRoots.push(anc);
                }
                anc = anc.parentElement;
            }
            for (const cbWrap of ctrlRoots) {
                const chips = Array.from(cbWrap.querySelectorAll(chipSel)).filter(isNodeVisible);
                if (chips.length > 0) {
                    const chipTexts = chips
                        .map(ch => (ch.innerText || ch.textContent || ch.getAttribute('title') || '').replace(/^[×x\u00d7]\\s*/, '').trim().replace(/\\s+/g, ' '))
                        .filter(t => t && !placeholderRe.test(t));
                    if (chipTexts.length > 0) {
                        val = chipTexts.join(', ');
                        break;
                    }
                }
            }
        }
        const isPhonePrefix = Boolean(
            isPhoneCountryPicker ||
            isNativePhonePrefixSelect ||
            (isCombobox && hasSiblingTelInput) ||
            (isCombobox && dialCodeRe.test(val))
        );
        if (isCombobox && val && error && el.validity && el.validity.valueMissing && error === el.validationMessage) {
            error = '';
        }

        const isFormControl = (
            ['input', 'textarea', 'select', 'combobox'].includes(tag) ||
            isToggle ||
            isCombobox ||
            el.isContentEditable
        );
        let labelReq = label.includes('*');
        if (!labelReq && el.id) {
            const elRootReq = el.getRootNode ? el.getRootNode() : document;
            const forLbl = (elRootReq && elRootReq.querySelector ? elRootReq.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null) || document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
            if (isLabelElementRequired(forLbl)) labelReq = true;
        }
        if (!labelReq) {
            const pLblReq = el.closest('label');
            if (isLabelElementRequired(pLblReq)) labelReq = true;
        }
        let isReq = isFormControl && (
            el.hasAttribute('required') ||
            el.getAttribute('aria-required') === 'true' ||
            el.getAttribute('required') !== null ||
            el.getAttribute('data-tilda-req') === '1' ||
            el.getAttribute('data-required') === 'true' ||
            labelReq
        );
        const isChecked = Boolean(
            el.checked ||
            el.getAttribute('aria-checked') === 'true' ||
            ['checked', 'on'].includes((el.getAttribute('data-state') || '').toLowerCase()) ||
            el.getAttribute('data-checked') === 'true'
        );
        const isDisabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled'));

        let isOptionButton = false;
        let groupRequired = false;
        let groupKey = '';
        let groupLabel = '';
        let groupHasSelection = false;
        let optionSelected = false;
        if (
            origTag === 'button' &&
            !isCombobox &&
            !isToggle &&
            typeLower !== 'submit' &&
            text &&
            text.length <= 40 &&
            Boolean(el.closest('form, fieldset, [role="radiogroup"], [role="group"], [role="dialog"]'))
        ) {
            const optGrp = findQuestionLabelForButtonGroup(el);
            if (optGrp && optGrp.label && optGrp.label !== text) {
                isOptionButton = true;
                groupKey = optGrp.label.slice(0, 80);
                groupLabel = optGrp.label.slice(0, 120);
                groupRequired = (
                    Boolean(optGrp.labelRequired) ||
                    optGrp.groupEl.getAttribute('aria-required') === 'true' ||
                    optGrp.label.includes('*')
                );
                optionSelected = isOptionButtonActive(el, optGrp.groupBtns);
                groupHasSelection = hasAnyButtonGroupDifference(optGrp.groupBtns);
            }
        }
        const isRadioToggle = isToggle && ((origTag === 'input' && typeLower === 'radio') || roleLower === 'radio');
        const isCheckboxToggle = isToggle && ((origTag === 'input' && typeLower === 'checkbox') || roleLower === 'checkbox');
        if (isRadioToggle || isCheckboxToggle) {
            const elRootGrp = el.getRootNode ? el.getRootNode() : document;
            const qSelector = 'legend, [role="heading"], h1, h2, h3, h4, h5, h6, [id$="-label"], [class*="question" i], [class*="title" i], [class*="header" i], [class*="prompt" i], .label, label';
            const toggleCtrlSel = 'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]';

            const readQuestionTextFromContainer = (container) => {
                if (!container) return { text: '', node: null };
                const aBy = container.getAttribute('aria-labelledby');
                if (aBy) {
                    const parts = [];
                    let firstNode = null;
                    for (const refId of aBy.trim().split(/\\s+/)) {
                        const ref = _getByIdDeep(refId, elRootGrp);
                        if (ref && !ref.contains(el)) {
                            const rt = (ref.innerText || ref.textContent || '').trim().replace(/\\s+/g, ' ');
                            if (rt) {
                                parts.push(rt);
                                if (!firstNode) firstNode = ref;
                            }
                        }
                    }
                    const joined = parts.join(' ').trim();
                    if (joined && joined.length >= 2 && joined.length <= 240) {
                        return { text: joined, node: firstNode };
                    }
                }
                const aLbl = (container.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                if (aLbl && aLbl.length >= 2 && aLbl.length <= 240) {
                    return { text: aLbl, node: container };
                }
                const heads = container.querySelectorAll(qSelector);
                for (const h of heads) {
                    if (h === el || h.contains(el) || el.contains(h)) continue;
                    if (h.querySelector(toggleCtrlSel)) continue;
                    if (isErrorLikeNode(h)) continue;
                    if (h.tagName.toLowerCase() === 'label') {
                        const hFor = (h.getAttribute('for') || '').trim();
                        if (hFor && _getByIdDeep(hFor, elRootGrp)) continue;
                    }
                    const ht = (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (ht && ht.length >= 2 && ht.length <= 1500) {
                        const normHt = ht.length > 300 ? (ht.slice(0, 175) + ' ... ' + ht.slice(-115)) : ht;
                        return { text: normHt, node: h };
                    }
                }
                return { text: '', node: null };
            };

            const isSingleQuestionBoundary = (node) => {
                if (!node) return false;
                const t = node.tagName.toLowerCase();
                if (t === 'form' || t === 'body') return false;
                const r = (node.getAttribute('role') || '').toLowerCase();
                if (t === 'fieldset' || ['radiogroup', 'group', 'list', 'listitem'].includes(r)) return true;
                const nonToggleCtrls = Array.from(node.querySelectorAll(
                    'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]):not([type="submit"]):not([type="button"]):not([type="reset"]), textarea, select, [role="combobox"]'
                )).filter(n => !isHiddenAriaCompanion(n));
                if (nonToggleCtrls.length > 1) return false;
                if (origTag === 'input' && name) {
                    const diffNamed = Array.from(node.querySelectorAll('input[type="radio"], input[type="checkbox"]')).some(
                        ctrl => ctrl.name && ctrl.name !== name
                    );
                    if (diffNamed) return false;
                }
                if (node.querySelectorAll('h1, h2, h3, h4, h5, h6, legend, [role="heading"]').length > 1) return false;
                return true;
            };

            const rawGrpContainer = isRadioToggle
                ? (el.closest('fieldset, [role="radiogroup"]') || el.closest('[role="listitem"], [class*="question" i], [class*="field" i]'))
                : (el.closest('fieldset, [role="group"], [role="list"]') || el.closest('[role="listitem"], [class*="checkbox-group" i], [class*="question" i], [class*="field" i]'));
            let grpContainer = isSingleQuestionBoundary(rawGrpContainer) ? rawGrpContainer : null;
            const rawQCard = el.closest('[role="listitem"], fieldset, [class*="question" i], [class*="field" i]');
            let qCard = isSingleQuestionBoundary(rawQCard) ? rawQCard : null;

            let qTxt = '';
            let qHeadNode = null;
            if (grpContainer && grpContainer.tagName.toLowerCase() !== 'form') {
                const resGrp = readQuestionTextFromContainer(grpContainer);
                qTxt = resGrp.text;
                qHeadNode = resGrp.node;
            }
            if (!qTxt) {
                let anc = (grpContainer || el).parentElement;
                for (let depth = 0; depth < 4 && anc && anc !== document.body; depth++) {
                    if (!isSingleQuestionBoundary(anc)) break;
                    const resAnc = readQuestionTextFromContainer(anc);
                    if (resAnc.text) {
                        grpContainer = anc;
                        qCard = anc;
                        qTxt = resAnc.text;
                        qHeadNode = resAnc.node;
                        break;
                    }
                    anc = anc.parentElement;
                }
            }
            const multiGroupsInCard = qCard
                ? qCard.querySelectorAll('[role="radiogroup"], [role="group"], [role="list"]').length > 1
                : false;
            if (qCard && qCard.tagName.toLowerCase() !== 'form' && qCard !== grpContainer) {
                const resCard = readQuestionTextFromContainer(qCard);
                if (resCard.text) {
                    if (!qTxt) {
                        if (!multiGroupsInCard) {
                            qTxt = resCard.text;
                            qHeadNode = resCard.node;
                        }
                    } else if (multiGroupsInCard && qTxt !== resCard.text && !qTxt.toLowerCase().includes(resCard.text.toLowerCase().slice(0, 20))) {
                        qTxt = `${resCard.text.slice(0, 60)} — ${qTxt}`;
                    }
                }
            }

            let peers = [];
            if (isRadioToggle) {
                if (origTag === 'input' && name) {
                    peers = Array.from((elRootGrp.querySelectorAll ? elRootGrp : document).querySelectorAll(`input[type="radio"][name="${CSS.escape(name)}"]`));
                } else if (grpContainer && grpContainer.tagName.toLowerCase() !== 'form') {
                    peers = Array.from(grpContainer.querySelectorAll('input[type="radio"], [role="radio"]'));
                }
            } else {
                if (origTag === 'input' && name) {
                    peers = Array.from((elRootGrp.querySelectorAll ? elRootGrp : document).querySelectorAll(`input[type="checkbox"][name="${CSS.escape(name)}"]`));
                } else if (grpContainer && grpContainer.tagName.toLowerCase() !== 'form') {
                    peers = Array.from(grpContainer.querySelectorAll('input[type="checkbox"], [role="checkbox"]'));
                }
            }

            const peerIsReq = peers.some(p => p.hasAttribute('required') || p.getAttribute('aria-required') === 'true' || p.getAttribute('required') !== null);
            const grpReq = Boolean(
                isReq ||
                peerIsReq ||
                (grpContainer && (grpContainer.getAttribute('aria-required') === 'true' || grpContainer.hasAttribute('required'))) ||
                (qCard && !multiGroupsInCard && (qCard.getAttribute('aria-required') === 'true' || qCard.hasAttribute('required'))) ||
                isLabelElementRequired(qHeadNode) ||
                Boolean(qHeadNode && qHeadNode.querySelector('[aria-label*="required" i], [aria-label*="обязательн" i]'))
            );

            if (isRadioToggle) {
                const peerHasSel = peers.length > 0
                    ? peers.some(r => r.checked || r.getAttribute('aria-checked') === 'true')
                    : isChecked;
                let scaleHint = '';
                if (grpContainer && peers.length >= 3) {
                    const allNumeric = peers.every(r => {
                        const al = (r.getAttribute('aria-label') || r.getAttribute('data-value') || r.value || '').trim();
                        return /^\\d{1,2}$/.test(al);
                    });
                    if (allNumeric) {
                        const epTexts = [];
                        const seenEp = new Set();
                        for (const sp of grpContainer.querySelectorAll('span, div')) {
                            if (sp.children.length > 0) continue;
                            if (sp.closest('label, [role="radio"], input, [role="alert"]')) continue;
                            const st = (sp.innerText || sp.textContent || '').trim().replace(/\\s+/g, ' ');
                            if (st && !/^\\d{1,2}$/.test(st) && st.length >= 2 && st.length <= 40 && !seenEp.has(st)) {
                                seenEp.add(st);
                                epTexts.push(st);
                                if (epTexts.length >= 2) break;
                            }
                        }
                        if (epTexts.length === 2) {
                            scaleHint = `(scale: ${epTexts[0]} .. ${epTexts[1]})`;
                        }
                    }
                }
                const rawRadioGKey = (name && qTxt)
                    ? `${name.slice(0, 24)}:${qTxt.slice(0, 52)}`
                    : (qTxt || name || (peers.length >= 2 ? `radio_grp_${peers[0].id || idx}` : ''));
                if (qTxt && qTxt !== label) {
                    groupKey = rawRadioGKey.slice(0, 80);
                    groupLabel = (scaleHint ? `${qTxt} ${scaleHint}` : qTxt).slice(0, 300);
                    groupRequired = grpReq;
                    groupHasSelection = peerHasSel;
                    const qTxtShort = qTxt.length > 105 ? (qTxt.slice(0, 100) + '...') : qTxt;
                    if (!label) {
                        label = qTxtShort;
                    } else if (!label.toLowerCase().includes(qTxt.toLowerCase().slice(0, 24))) {
                        label = `${qTxtShort}: ${label}`;
                    }
                } else if (peers.length >= 2) {
                    groupKey = rawRadioGKey.slice(0, 80);
                    groupRequired = grpReq;
                    groupHasSelection = peerHasSel;
                    if (grpReq && !peerHasSel) isReq = true;
                }
            } else {
                if (peers.length >= 2) {
                    groupKey = (name || qTxt || `cb_grp_${idx}`).slice(0, 80);
                    groupRequired = grpReq;
                    groupHasSelection = peers.some(c => c.checked || c.getAttribute('aria-checked') === 'true');
                    if (groupHasSelection && error && el.validity && el.validity.valueMissing && error === el.validationMessage) {
                        error = '';
                    }
                    if (qTxt && qTxt !== label && qTxt.length <= 160) {
                        groupLabel = qTxt;
                    }
                    if (!label && qTxt) {
                        label = qTxt;
                    }
                } else {
                    if (grpReq) isReq = true;
                    if (!label && qTxt) {
                        label = qTxt;
                    } else if (label && qTxt && label.length <= 20 && !label.toLowerCase().includes(qTxt.toLowerCase().slice(0, 20))) {
                        label = `${qTxt}: ${label}`;
                    }
                }
            }
        }

        const maxLen = (
            (origTag === 'input' || origTag === 'textarea') &&
            typeof el.maxLength === 'number' &&
            el.maxLength > 0 &&
            el.maxLength < 100000
        ) ? el.maxLength : 0;
        if (!error && maxLen > 0 && val && val.length > maxLen) {
            error = `Exceeds max length (${val.length}/${maxLen} chars)`;
        }
        const domKey = (
            el.id ||
            el.getAttribute('name') ||
            el.getAttribute('data-testid') ||
            el.getAttribute('data-name') ||
            ''
        ).trim().slice(0, 80);

        const curScrollY = window.scrollY || window.pageYOffset || 0;
        let effRect = rect;
        if (isFile && (rect.width <= 0 || rect.height <= 0)) {
            let fileVisRect = null;
            if (el.id) {
                try {
                    const fLbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (fLbl) {
                        const flr = fLbl.getBoundingClientRect();
                        const flcs = window.getComputedStyle(fLbl);
                        if (flr.width > 0 && flr.height > 0 && flcs.display !== 'none' && flcs.visibility !== 'hidden') {
                            fileVisRect = flr;
                        }
                    }
                } catch (_) {}
            }
            if (!fileVisRect) {
                let fAnc = el.parentElement;
                for (let fi = 0; fi < 6 && fAnc && fAnc !== document.body && fAnc !== document.documentElement; fi++) {
                    if ((fAnc.tagName || '').toLowerCase() === 'form') break;
                    const far = fAnc.getBoundingClientRect();
                    const fcs = window.getComputedStyle(fAnc);
                    if (far.width > 0 && far.height > 0 && fcs.display !== 'none' && fcs.visibility !== 'hidden') {
                        fileVisRect = far;
                        break;
                    }
                    fAnc = fAnc.parentElement;
                }
            }
            if (fileVisRect) effRect = fileVisRect;
        }
        const absY = Math.round(effRect.top + curScrollY);
        const inViewport = (
            effRect.top >= -50 &&
            effRect.bottom <= (window.innerHeight + 50) &&
            effRect.right >= 0 &&
            effRect.left <= (window.innerWidth + 50)
        );

        let href = '';
        if (origTag === 'a') {
            const rawHref = (el.getAttribute('href') || '').trim();
            if (rawHref && !rawHref.startsWith('javascript:')) {
                href = rawHref.split('?')[0].slice(0, 80);
            }
        }

        const inNavOrFooter = Boolean(el.closest('nav, header, footer'));
        const inActiveModal = Boolean(activeModalRoot && activeModalRoot.contains(el));
        const inFloatingPortal = Boolean(activeModalRoot && el.closest('[role="listbox"], [role="menu"], [data-radix-popper-content-wrapper]'));

        const patternAttr = (el.getAttribute('pattern') || '').trim().slice(0, 60);
        let hintText = '';
        const descIds = (el.getAttribute('aria-describedby') || '').trim();
        if (descIds) {
            const elRootDesc = el.getRootNode ? el.getRootNode() : document;
            const descParts = [];
            for (const dId of descIds.split(/\\s+/)) {
                const dNode = _getByIdDeep(dId, elRootDesc);
                if (dNode && isNodeVisible(dNode) && !isErrorLikeNode(dNode)) {
                    const dt = (dNode.innerText || dNode.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (dt && dt !== error && dt !== label && dt.length <= 140) {
                        descParts.push(dt);
                    }
                }
            }
            hintText = descParts.join(' ').slice(0, 120);
        }

        const _ownerForm = el.form || (el.closest ? el.closest('form') : null);
        const _formIdxRaw = _ownerForm ? _docForms.indexOf(_ownerForm) : -1;
        const formIndex = _formIdxRaw >= 0 ? _formIdxRaw : null;

        items.push({
            id: idx,
            tag: tag,
            type: type,
            role: (el.getAttribute('role') || '').toLowerCase(),
            href: href,
            text: text,
            label: label,
            value: val,
            placeholder: cbPlaceholder,
            pattern: patternAttr,
            hint: hintText,
            maxLength: maxLen,
            domKey: domKey,
            formIndex: formIndex,
            expanded: isExpanded,
            checked: isChecked || optionSelected,
            disabled: isDisabled,
            required: isReq,
            isOptionButton: isOptionButton,
            groupRequired: groupRequired,
            groupKey: groupKey,
            groupLabel: groupLabel,
            groupHasSelection: groupHasSelection,
            error: error,
            expects: expects,
            fileContext: fileContext,
            isCombobox: isCombobox,
            isPhonePrefix: isPhonePrefix,
            hasSeparatePhonePrefix: false,
            phonePrefixDialCode: '',
            contenteditable: isContentEditable,
            options: options,
            inNavOrFooter: inNavOrFooter,
            inActiveModal: inActiveModal,
            inFloatingPortal: inFloatingPortal,
            y: absY,
            inViewport: inViewport
        });
        itemNodes.push(el);
    }

    // Пост-проход: связываем поля телефона (type=tel / EXPECTS=PHONE) с отдельным селектором
    // или статическим префиксом кода страны (+84, +1 и т.д.) в том же контейнере.
    const postDialExtractRe = /(?:^|[\\s(])(\\+\\d{1,4})(?=[\\s)\\-:]|$)/;
    const postExactDialRe = /^\\+\\d{1,4}$/;
    for (let i = 0; i < items.length; i++) {
        const it = items[i];
        if (it.expects !== 'PHONE' && (it.type || '').toLowerCase() !== 'tel') continue;
        const telNode = itemNodes[i];
        if (!telNode) continue;

        let pairedPrefix = false;
        let pairedDial = '';

        const telContainers = [];
        let ancT = telNode.parentElement;
        for (let d = 0; d < 12 && ancT && ancT !== document.body && ancT !== document.documentElement; d++) {
            const aTag = (ancT.tagName || '').toLowerCase();
            if (aTag === 'form' || aTag === 'main') break;
            if (countFormControls(ancT) > 4) break;
            telContainers.push(ancT);
            ancT = ancT.parentElement;
        }
        for (let j = 0; j < items.length; j++) {
            if (i === j || !items[j].isPhonePrefix) continue;
            const prefNode = itemNodes[j];
            if (!prefNode) continue;
            if (telContainers.some(c => c.contains(prefNode))) {
                pairedPrefix = true;
                const candTexts = [
                    items[j].value || '',
                    items[j].text || '',
                    prefNode.getAttribute('title') || '',
                    prefNode.getAttribute('aria-label') || ''
                ];
                for (const ct of candTexts) {
                    const m = postDialExtractRe.exec(String(ct).trim());
                    if (m) {
                        pairedDial = m[1];
                        break;
                    }
                }
                if (pairedDial) break;
            }
        }
        if (!pairedDial) {
            for (const c of telContainers) {
                const isExplicitPhoneBox = c.matches('.iti, .react-tel-input, .PhoneInput, [class*="phone-input" i], [class*="tel-input" i]');
                if (countFormControls(c) > 2 && !isExplicitPhoneBox) continue;
                const staticNodes = c.querySelectorAll('.iti__selected-dial-code, [class*="dial-code" i], [class*="country-code" i], span, div, p, label');
                for (const sn of staticNodes) {
                    if (sn === telNode || sn.contains(telNode) || telNode.contains(sn)) continue;
                    if (sn.closest('[role="listbox"], [role="option"], ul.iti__country-list')) continue;
                    const isExplicitDialEl = sn.matches('.iti__selected-dial-code, [class*="dial-code" i], [class*="country-code" i]');
                    if (sn.children && sn.children.length > 0 && !isExplicitDialEl) continue;
                    if (!isNodeVisible(sn)) continue;
                    const st = (sn.innerText || sn.textContent || '').trim();
                    if (postExactDialRe.test(st)) {
                        pairedPrefix = true;
                        pairedDial = st;
                        break;
                    }
                }
                if (pairedDial) break;
            }
        }

        it.hasSeparatePhonePrefix = pairedPrefix;
        it.phonePrefixDialCode = pairedDial;
    }

    // Детект открытого выпадающего списка (dropdown/listbox/popover) и его прокручиваемости / поиска
    let openDropdown = null;
    try {
        const ddContainers = _queryAllDeep(
            '[role="listbox"], [data-radix-select-viewport], [data-radix-popper-content-wrapper], ' +
            '[class*="listbox" i], [class*="dropdown" i], [class*="popover" i], ul'
        ).filter(c => {
            if (!isNodeVisible(c) || c.closest('nav, header, footer')) return false;
            const r = c.getBoundingClientRect();
            if (r.width < 40 || r.height < 20) return false;
            if ((c.tagName || '').toLowerCase() === 'ul') {
                const role = (c.getAttribute('role') || '').toLowerCase();
                const cls = (typeof c.className === 'string' ? c.className : '').toLowerCase();
                const isExplicit = (role === 'listbox' || role === 'menu' || cls.includes('listbox') || cls.includes('dropdown') || cls.includes('popover'));
                const pos = window.getComputedStyle(c).position;
                if (!isExplicit && pos !== 'absolute' && pos !== 'fixed') return false;
            }
            return !!c.querySelector('[role="option"], [role="menuitem"], li, [class*="option" i], [class*="item" i]');
        });
        if (ddContainers.length > 0) {
            const lb = ddContainers[ddContainers.length - 1];
            const optNodes = Array.from(lb.querySelectorAll('[role="option"], [role="menuitem"], li, [class*="option" i], [class*="item" i]'));
            let scroller = lb;
            if (lb.scrollHeight <= lb.clientHeight + 4) {
                const inner = Array.from(lb.querySelectorAll('*')).find(n => {
                    if (n.scrollHeight <= n.clientHeight + 4) return false;
                    const ov = window.getComputedStyle(n).overflowY;
                    return ov === 'auto' || ov === 'scroll' || ov === 'overlay';
                });
                if (inner) scroller = inner;
            }
            const hasSearch = !!lb.querySelector('input:not([type="hidden"]), [role="searchbox"]');
            openDropdown = {
                totalOptions: optNodes.length,
                isScrollable: scroller.scrollHeight > scroller.clientHeight + 4,
                hasSearchInput: hasSearch,
                scrollTop: Math.round(scroller.scrollTop || 0),
                scrollHeight: Math.round(scroller.scrollHeight || 0),
                clientHeight: Math.round(scroller.clientHeight || 0)
            };
        }
    } catch(e) {}

    const alertNodes = _queryAllDeep('.alert, .error, [role="alert"], .notification, .msg, .ui-state-error, .form-error');
    const alerts = alertNodes
        .filter(n => (n.offsetWidth > 0 || n.offsetHeight > 0) && (n.innerText || '').trim())
        .map(n => n.innerText.trim().replace(/\\s+/g, ' '))
        .slice(0, 3);

    const curScrollY = Math.round(window.scrollY || window.pageYOffset || 0);
    const winHeight = Math.round(window.innerHeight || 800);
    const docHeight = Math.round(Math.max(
        document.body.scrollHeight || 0,
        document.documentElement.scrollHeight || 0,
        document.body.offsetHeight || 0,
        document.documentElement.offsetHeight || 0,
        winHeight
    ));

    return {
        items: items,
        nextId: idx,
        alerts: alerts,
        openDropdown: openDropdown,
        activeModal: activeModalRoot ? { hasForm: activeModalHasForm, hasIframe: activeModalHasIframe, isStrict: activeModalIsStrict } : null,
        title: document.title || '',
        url: window.location.href || '',
        scrollInfo: {
            scrollY: curScrollY,
            viewportHeight: winHeight,
            scrollHeight: docHeight
        }
    };
}"""

def wait_for_page_hydration(page, timeout_sec: int = 8, min_text_len: int = 300):
    """
    Ожидает исчезновения спиннеров/загрузчиков и гидратации динамических SPA через единый browser_resilience.
    """
    from core import browser_resilience
    browser_resilience.wait_for_page_ready(page, timeout_sec=timeout_sec, min_text_len=min_text_len)

def extract_semantic_state(page) -> Tuple[List[dict], Dict[int, Any], List[str], dict]:
    all_items = []
    frame_map = {}
    all_alerts = []
    next_id = 1
    scroll_info = {"scrollY": 0, "viewportHeight": 800, "scrollHeight": 800}

    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
    for frame in frames:
        try:
            res = frame.evaluate(EXTRACT_DOM_JS, next_id)
            items = res.get("items", [])
            for item in items:
                if frame != page.main_frame:
                    item["inChildFrame"] = True
                all_items.append(item)
                frame_map[item["id"]] = frame
            next_id = res.get("nextId", next_id)
            for a in res.get("alerts", []):
                if a not in all_alerts:
                    all_alerts.append(a)
            if frame == page.main_frame and "scrollInfo" in res:
                scroll_info = res["scrollInfo"]
            if res.get("openDropdown") and "openDropdown" not in scroll_info:
                scroll_info["openDropdown"] = res["openDropdown"]
            if isinstance(res.get("activeModal"), dict):
                if res["activeModal"].get("hasForm"):
                    scroll_info["activeModalHasForm"] = True
                if res["activeModal"].get("hasIframe"):
                    scroll_info["activeModalHasIframe"] = True
                if res["activeModal"].get("isStrict"):
                    scroll_info["activeModalIsStrict"] = True
        except Exception:
            continue

    return all_items, frame_map, all_alerts, scroll_info

def format_elements_for_llm(
    elements: List[dict],
    max_elements: int = 140,
    open_dropdown: Optional[dict] = None,
    checkbox_group_states: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    if len(elements) <= max_elements:
        chosen = elements
    else:
        critical_ids = set()
        
        for e in elements:
            tag = (e.get("tag") or "").lower()
            typ = (e.get("type") or "").lower()
            role = (e.get("role") or "").lower()
            
            if (
                tag in ("input", "textarea", "select", "combobox")
                or e.get("isCombobox")
                or typ in ("checkbox", "radio", "file")
                or role in ("checkbox", "radio", "switch", "radiogroup")
            ):
                critical_ids.add(e["id"])
            elif tag == "button" or typ in ("submit", "button") or role == "button":
                critical_ids.add(e["id"])
            elif tag == "a" and any(p in (e.get("href") or "").lower() for p in ("mailto:", "t.me/", "telegram.me/", "tg://")):
                critical_ids.add(e["id"])
            elif e.get("error") or e.get("required"):
                critical_ids.add(e["id"])
        
        chosen_ids = set(critical_ids)
        option_elems = [
            e for e in elements
            if e["id"] not in chosen_ids and ((e.get("role") or "").lower() == "option" or (e.get("tag") or "").lower() == "li")
        ]
        if len(option_elems) > 20:
            mid_start = max(10, (len(option_elems) // 2) - 2)
            sampled_opts = option_elems[:10] + option_elems[mid_start:mid_start + 5] + option_elems[-5:]
        else:
            sampled_opts = option_elems
        sampled_opt_ids = {e["id"] for e in sampled_opts}

        for include_nav in (False, True):
            for e in elements:
                if len(chosen_ids) >= max_elements:
                    break
                if e["id"] in chosen_ids:
                    continue
                if bool(e.get("inNavOrFooter")) != include_nav:
                    continue
                if (e.get("role") or "").lower() == "option" or (e.get("tag") or "").lower() == "li":
                    if e["id"] not in sampled_opt_ids:
                        continue
                chosen_ids.add(e["id"])
            
        chosen = [e for e in elements if e["id"] in chosen_ids]
    chosen = sorted(chosen, key=lambda x: (0 if (x.get("inActiveModal") or x.get("inFloatingPortal")) else 1, x["id"]))

    lines = []
    if open_dropdown:
        dd_total = open_dropdown.get("totalOptions", 0)
        dd_scroll = open_dropdown.get("isScrollable", False)
        dd_search = open_dropdown.get("hasSearchInput", False)
        lines.append(
            f"[OPEN DROPDOWN DETECTED]: {dd_total} options in DOM | "
            f"has_search_input={dd_search} | scrollable_container={dd_scroll} "
            f"(not all options may fit in viewport — use 'select' on the combobox to auto-search/scroll, "
            f"type into the search input if present, or use action 'scroll' with \"scope\": \"dropdown\" "
            f"to scroll INSIDE the options list when scrollable_container=true)."
        )
    seen_cb_groups: Set[str] = set()
    seen_radio_groups: Set[str] = set()
    for e in chosen:
        gkey = e.get("groupKey") or ""
        e_typ = (e.get("type") or "").lower()
        e_role = (e.get("role") or "").lower()
        is_cb_item = (e_typ == "checkbox" or e_role == "checkbox")
        is_radio_item = (e_typ == "radio" or e_role == "radio")
        if gkey and gkey not in seen_cb_groups and is_cb_item:
            seen_cb_groups.add(gkey)
            peers = [
                p for p in elements
                if p.get("groupKey") == gkey
                and ((p.get("type") or "").lower() == "checkbox" or (p.get("role") or "").lower() == "checkbox")
            ]
            if len(peers) >= 2:
                chk_labels = [(p.get("label") or "").strip() for p in peers if p.get("checked")]
                unchk_count = len(peers) - len(chk_labels)
                g_title = (e.get("groupLabel") or gkey).strip()[:90]
                g_state = (checkbox_group_states or {}).get(gkey) or {}
                if g_state.get("status") == "complete":
                    st_tag = " [STATUS: COMPLETE — all matching options selected]"
                elif g_state.get("status") == "in_progress":
                    miss = ", ".join(g_state.get("missing") or [])
                    st_tag = f" [STATUS: IN_PROGRESS — still select matching: {miss}]" if miss else " [STATUS: IN_PROGRESS — check remaining matching options]"
                elif chk_labels:
                    st_tag = " [STATUS: PARTIAL — check if any other options genuinely match candidate profile]"
                elif e.get("groupRequired"):
                    st_tag = " [*REQUIRED_GROUP_EMPTY* — select ALL options matching candidate profile]"
                else:
                    st_tag = ""
                chk_preview = ", ".join(chk_labels[:6]) + (f" (+{len(chk_labels)-6})" if len(chk_labels) > 6 else "")
                lines.append(
                    f"[CHECKBOX GROUP '{g_title}' | checked={len(chk_labels)} ({chk_preview or 'none'}), unchecked={unchk_count}{st_tag}]"
                )
        elif gkey and gkey not in seen_radio_groups and is_radio_item:
            seen_radio_groups.add(gkey)
            peers = [
                p for p in elements
                if p.get("groupKey") == gkey
                and ((p.get("type") or "").lower() == "radio" or (p.get("role") or "").lower() == "radio")
            ]
            if len(peers) >= 2:
                sel_labels = [(p.get("text") or p.get("label") or "").strip() for p in peers if p.get("checked")]
                g_title = (e.get("groupLabel") or gkey).strip()[:300]
                req_tag = " | *REQUIRED_CHOICE_UNSELECTED*" if (e.get("groupRequired") and not sel_labels) else ""
                err_p = next((p.get("error") for p in peers if p.get("error")), "")
                err_tag = f" | [ERROR: '{err_p[:50]}']" if err_p else ""
                sel_str = f"'{sel_labels[0][:50]}'" if sel_labels else "none"
                lines.append(
                    f"[RADIO GROUP '{g_title}' | selected={sel_str}{req_tag}{err_tag}]"
                )
        eid = e["id"]
        parts = [f"[{eid}] <{e['tag']}>"]
        if e.get("type"):
            parts.append(f"type='{e['type']}'")
        if e.get("href"):
            parts.append(f"href='{e['href']}'")
        if e.get("label"):
            parts.append(f"label='{e['label'][:160]}'")
        if e.get("isCombobox"):
            if e.get("expanded"):
                parts.append("[COMBOBOX_OPEN]")
            else:
                parts.append("[COMBOBOX_PICKER: CLICK or SELECT to choose option]")
        if e.get("isPhonePrefix"):
            parts.append("[PHONE_COUNTRY_PREFIX: part of Phone field, NOT general address]")
        if e.get("hasSeparatePhonePrefix"):
            p_dial = (e.get("phonePrefixDialCode") or "").strip()
            if p_dial:
                parts.append(
                    f"[PHONE_LOCAL_ONLY: country code '{p_dial}' is already in the separate prefix field — enter ONLY local digits without '{p_dial}']"
                )
            else:
                parts.append(
                    "[PHONE_LOCAL_ONLY: separate country code field exists — select country code there first, enter ONLY local digits here without +country code]"
                )
        if e.get("visionConfirmed"):
            parts.append(f"[VISION_CONFIRMED: '{str(e['visionConfirmed'])[:35]}' — DO NOT RE-EDIT]")
        if (e.get("contenteditable")):
            parts.append("[RICH_TEXT]")
        if e.get("expects"):
            parts.append(f"[EXPECTS: {e['expects']}]")
        if e.get("fileContext"):
            parts.append(f"[FILE_UPLOAD_SECTION: \"{e['fileContext'][:120]}\"]")
        if e.get("maxLength"):
            parts.append(f"[MAX_LEN: {e['maxLength']}]")
        is_text_like_input = (
            (e.get("tag") or "").lower() in ("input", "textarea")
            and (e.get("type") or "").lower() not in ("checkbox", "radio", "file", "submit", "button", "reset", "hidden")
            and not e.get("isCombobox")
        )
        if is_text_like_input and e.get("placeholder"):
            parts.append(f"placeholder='{str(e['placeholder'])[:50]}'")
        if e.get("pattern"):
            parts.append(f"pattern='{str(e['pattern'])[:50]}'")
        if e.get("hint"):
            parts.append(f"hint='{str(e['hint'])[:100]}'")
        if e.get("error"):
            parts.append(f"[ERROR: '{e['error'][:80]}']")
        if e.get("disabled"):
            parts.append("[DISABLED]")
        elif (
            (e.get("tag") or "").lower() == "select"
            and not (e.get("value") or "").strip()
            and (e.get("options") or [])
        ):
            parts.append("[SELECT_UNFILLED — choose one of the listed options before Submit]")
        is_toggle = (
            (e.get("type") or "").lower() in ("checkbox", "radio")
            or (e.get("role") or "").lower() in ("checkbox", "radio", "switch")
        )
        if is_toggle:
            if e.get("checked"):
                parts.append("[CHECKED]")
            else:
                parts.append("[UNCHECKED]")
                if e.get("groupKey"):
                    if e.get("groupRequired") and not e.get("groupHasSelection"):
                        parts.append("*REQUIRED_CHOICE_UNSELECTED*")
                elif e.get("required"):
                    parts.append("*REQUIRED_EMPTY*")
        elif e.get("isOptionButton"):
            if e.get("checked"):
                parts.append("[SELECTED]")
            elif e.get("groupRequired") and not e.get("groupHasSelection"):
                parts.append("*REQUIRED_CHOICE_UNSELECTED*")
        else:
            if e.get("value"):
                val_str = str(e["value"]).strip().replace("\n", " ")
                if len(val_str) > 60:
                    parts.append(f"[FILLED: '{val_str[:55]}...' ({len(val_str)} chars)]")
                else:
                    parts.append(f"[FILLED: '{val_str}']")
                if e.get("maxLength") and len(str(e["value"])) > int(e["maxLength"]):
                    parts.append(f"[OVERFLOW: {len(str(e['value']))}/{e['maxLength']} chars]")
            elif e.get("isCombobox") and e.get("placeholder"):
                parts.append(f"[UNSELECTED placeholder='{e['placeholder'][:40]}']")
            elif e.get("required") and not e.get("visionConfirmed"):
                parts.append("*REQUIRED_EMPTY*")
            if e.get("checked"):
                parts.append("[CHECKED]")
        val_cmp = str(e.get("value") or "").strip()
        txt_cmp = str(e.get("text") or "").strip()
        ph_cmp = str(e.get("placeholder") or "").strip()
        is_select_with_opts = ((e.get("tag") or "").lower() == "select" and bool(e.get("options")))
        if (
            txt_cmp
            and txt_cmp != (e.get("label") or "").strip()
            and txt_cmp != val_cmp
            and not is_text_like_input
            and not is_select_with_opts
        ):
            parts.append(f"text='{txt_cmp[:50]}'")
        if e.get("options"):
            parts.append(f"options={e['options'][:18]}")
        if e.get("inActiveModal"):
            parts.append("[IN_ACTIVE_MODAL]")
        if e.get("inViewport"):
            parts.append("[IN_VIEW]")
        elif e.get("y") is not None:
            parts.append(f"[y={e['y']}px]")
        lines.append(" ".join(parts))
    return "\n".join(lines)

def verify_submission_with_neural_proof(client, model_name: str, page, vision_model: str = "qwen2.5-vl-7b-instruct") -> Tuple[bool, str, str]:
    """
    Мультимодальный нейросетевой аудит доказательства отправки отклика.
    Использует Qwen2.5-VL-7B (компьютерное зрение) для визуальной проверки экрана успеха
    и выявления ложных успехов (красные ошибки валидации, оставшаяся открытой форма).
    """
    return audit_submission_visual_proof(
        page=page,
        client=client,
        vision_model=vision_model,
        text_model=model_name
    )


def _capture_visible_text_lines(page) -> List[str]:
    """Снимает упорядоченный список видимых текстовых строк (body + Shadow DOM) для DOM-diff после Submit."""
    if not page or not hasattr(page, "evaluate"):
        return []
    try:
        lines = page.evaluate("""() => {
""" + _FIND_AGENT_EL_JS + """
            const out = [];
            const seen = new Set();
            const addBlock = (raw) => {
                if (!raw) return;
                for (const part of String(raw).split(/\\r?\\n/)) {
                    const s = part.replace(/\\s+/g, ' ').trim();
                    if (s.length >= 3 && s.length <= 300 && !seen.has(s)) {
                        seen.add(s);
                        out.push(s);
                        if (out.length >= 600) return;
                    }
                }
            };
            if (document.body) addBlock(document.body.innerText);
            for (const r of _getAllRoots(document)) {
                if (r !== document && r.host) {
                    for (const ch of Array.from(r.children || [])) {
                        const tag = (ch.tagName || '').toLowerCase();
                        if (tag === 'style' || tag === 'script' || tag === 'link') continue;
                        addBlock(ch.innerText || ch.textContent);
                    }
                }
            }
            for (const al of _queryAllDeep('[role="alert"], [aria-live], .toast, [class*="toast" i], [class*="alert" i], [class*="notice" i], [class*="notification" i]')) {
                try {
                    const st = window.getComputedStyle(al);
                    if (st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05) {
                        addBlock(al.innerText || al.textContent);
                    }
                } catch (e) {}
            }
            return out;
        }""")
        return [str(x).strip() for x in (lines or []) if str(x).strip()]
    except Exception:
        return []


def _prepare_submit_visual_diff_before(page, eid: Optional[int]) -> Dict[str, Any]:
    """Сохраняет срез видимого текста и 2.5x область вокруг кнопки Submit до нажатия."""
    lines = _capture_visible_text_lines(page)
    sy, clip, crop_bytes = None, None, None
    if eid is not None:
        try:
            sy, clip = compute_focus_clip_for_eids(
                page, [int(eid)], pad_x=180, pad_top=260, pad_bottom=140
            )
            if clip:
                crop_bytes = capture_page_screenshot(page, type="png", clip=clip)
        except Exception:
            sy, clip, crop_bytes = None, None, None
    return {"lines": lines, "scroll_top": sy, "clip": clip, "crop_bytes": crop_bytes}


def _collect_submit_visual_diff_after(
    page, before_ctx: Optional[Dict[str, Any]], url_before: str
) -> Tuple[List[str], Optional[str]]:
    """Вычисляет появившийся после Submit текст и формирует 2.5x BEFORE/AFTER PNG для Vision."""
    if not before_ctx:
        return [], None
    before_set = set(before_ctx.get("lines") or [])
    after_lines = _capture_visible_text_lines(page)
    newly_appeared = [ln for ln in after_lines if ln not in before_set][:15]

    diff_zoomed_b64: Optional[str] = None
    same_url = bool(page and getattr(page, "url", "") == url_before)
    clip = before_ctx.get("clip")
    before_crop = before_ctx.get("crop_bytes")
    before_sy = before_ctx.get("scroll_top")

    if same_url and clip and before_crop:
        try:
            if before_sy is not None:
                page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", int(before_sy))
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(100)
            after_crop = capture_page_screenshot(page, type="png", clip=clip)
            if after_crop and after_crop != before_crop:
                diff_zoomed_b64 = _build_zoomed_comparison_png_b64(
                    after_crop, before_crop_bytes=before_crop
                )
        except Exception:
            diff_zoomed_b64 = None

    if diff_zoomed_b64 is None and newly_appeared and hasattr(page, "evaluate"):
        try:
            target_phrase = newly_appeared[0][:120]
            notice_box = page.evaluate(
                """(phrase) => {
""" + _FIND_AGENT_EL_JS + """
                const vw = window.innerWidth || 1280;
                const vh = window.innerHeight || 800;
                const sy = window.scrollY || window.pageYOffset || 0;
                let best = null;
                let bestArea = Infinity;
                for (const root of _getAllRoots(document)) {
                    for (const el of root.querySelectorAll('*')) {
                        const tag = (el.tagName || '').toLowerCase();
                        if (['html', 'body', 'script', 'style', 'svg', 'path'].includes(tag)) continue;
                        const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (!txt || !txt.includes(phrase)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 4 || r.height <= 4) continue;
                        const area = r.width * r.height;
                        if (area < bestArea) {
                            bestArea = area;
                            best = {
                                topDoc: r.top + sy,
                                bottomDoc: r.bottom + sy,
                                left: r.left,
                                right: r.right,
                                vw,
                                vh,
                            };
                        }
                    }
                }
                return best;
            }""",
                target_phrase,
            )
            if notice_box:
                vh = int(notice_box["vh"] or 800)
                vw = int(notice_box["vw"] or 1280)
                mid_y = int((notice_box["topDoc"] + notice_box["bottomDoc"]) // 2)
                target_sy = max(0, mid_y - round(vh * 0.4))
                page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", target_sy)
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(120)
                actual_sy = int(page.evaluate("() => window.scrollY || window.pageYOffset || 0") or 0)
                x1 = max(0.0, min(float(notice_box["left"]) - 140.0, float(vw - 260)))
                x2 = min(float(vw), max(x1 + 420.0, float(notice_box["right"]) + 140.0))
                y1 = max(0.0, min(float(notice_box["topDoc"] - actual_sy) - 70.0, float(vh - 140)))
                y2 = min(float(vh), max(y1 + 160.0, float(notice_box["bottomDoc"] - actual_sy) + 90.0))
                n_clip = {
                    "x": round(x1, 1),
                    "y": round(y1, 1),
                    "width": round(max(40.0, x2 - x1), 1),
                    "height": round(max(40.0, y2 - y1), 1),
                }
                notice_crop = capture_page_screenshot(page, type="png", clip=n_clip)
                if notice_crop:
                    diff_zoomed_b64 = _build_zoomed_comparison_png_b64(notice_crop)
        except Exception:
            pass

    return newly_appeared, diff_zoomed_b64

def load_config():
    cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def resolve_iframe_wrapper_if_needed(page):
    """
    Если текущая страница является пустым iframe-враппером (как people-jobs.com),
    направляет страницу напрямую на целевой URL формы в iframe.
    Никогда не срабатывает, если основная страница уже содержит контент/форму,
    а также игнорирует служебные/скрытые iframe (Google proxy, captcha, аналитика).
    """
    from urllib.parse import urlparse

    IGNORED_IFRAME_HOSTS = (
        "googleapis.com",
        "google.com",
        "gstatic.com",
        "recaptcha.net",
        "hcaptcha.com",
        "cloudflare.com",
        "doubleclick.net",
        "googletagmanager.com",
        "intercom.io",
        "hubspot.com",
        "sentry.io",
        "stripe.com",
        "youtube.com",
        "vimeo.com",
    )
    ATS_IFRAME_TOKENS = (
        "apply",
        "careers",
        "revolutpeople",
        "greenhouse",
        "lever",
        "workday",
        "smartrecruiters",
        "successfactors",
        "ashbyhq",
        "bamboohr",
        "recruitee",
        "personio",
    )

    try:
        if len(page.frames) <= 1:
            return

        try:
            main_info = page.evaluate("""() => {
                const bodyText = document.body ? (document.body.innerText || '').trim() : '';
                const interactive = document.querySelectorAll('input, textarea, select, button, a[href]').length;
                return { bodyLen: bodyText.length, interactive };
            }""")
            if isinstance(main_info, dict) and (
                int(main_info.get("bodyLen") or 0) >= 400 or int(main_info.get("interactive") or 0) >= 4
            ):
                return
        except Exception:
            pass

        for fr in page.frames[1:]:
            u = (fr.url or "").strip()
            if not u or not u.startswith(("http://", "https://")):
                continue
            parsed = urlparse(u)
            host = (parsed.hostname or "").lower()
            host_and_path = f"{host}{parsed.path or ''}".lower()

            if any(host == bad or host.endswith("." + bad) for bad in IGNORED_IFRAME_HOSTS):
                continue

            try:
                fr_el = fr.frame_element()
                box = fr_el.bounding_box() if fr_el else None
                if not box or box.get("width", 0) < 250 or box.get("height", 0) < 200:
                    continue
            except Exception:
                continue

            matches_ats = any(tok in host_and_path for tok in ATS_IFRAME_TOKENS)
            has_form_inside = False
            if not matches_ats:
                try:
                    has_form_inside = bool(fr.query_selector("form, input, textarea, select"))
                except Exception:
                    has_form_inside = False

            if matches_ats or has_form_inside:
                print(f"[Universal Agent] Обнаружен целевой iframe формы ({u[:80]}). Перенаправляем для чистого DOM...")
                page.goto(u, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(2000)
                break
    except Exception:
        pass

def _detect_effective_lang(page, vacancy_title: str = "", company: str = "", cover_letter: str = "", explicit_lang: Optional[str] = None) -> str:
    if explicit_lang in ("ru", "en"):
        return explicit_lang
    try:
        body_text = (page.inner_text("body") or "")[:2500]
        cyr = len(re.findall(r'[а-яА-ЯёЁ]', body_text))
        lat = len(re.findall(r'[a-zA-Z]', body_text))
        if cyr + lat >= 20:
            return "ru" if (cyr / (cyr + lat)) >= 0.25 else "en"
    except Exception:
        pass
    is_ru = bool(re.search(r'[а-яА-ЯёЁ]', (vacancy_title or "") + " " + (company or "") + " " + (cover_letter or "")[:200]))
    return "ru" if is_ru else "en"


def _extract_element_meta(el: Optional[dict]) -> Dict[str, Any]:
    """Извлекает стабильные семантические характеристики элемента DOM (без временных data-agent-id)."""
    if not isinstance(el, dict):
        return {}
    meta: Dict[str, Any] = {}
    for key, limit in (
        ("tag", 20),
        ("type", 20),
        ("role", 20),
        ("label", 80),
        ("text", 80),
        ("href", 80),
        ("expects", 24),
    ):
        val = str(el.get(key) or "").strip()
        if val:
            meta[key] = val[:limit]
    if el.get("isCombobox"):
        meta["isCombobox"] = True
    if el.get("isOptionButton"):
        meta["isOptionButton"] = True
    return meta


def _summarize_batch_meta(
    fields_to_fill: list,
    elements: List[dict],
    outcomes_by_eid: Optional[Dict[Any, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Формирует семантическую сводку полей и их исходов в batch_fill (без личных значений)."""
    summary: List[Dict[str, Any]] = []
    el_by_id = {e.get("id"): e for e in elements if isinstance(e, dict) and e.get("id") is not None}
    outcomes_by_eid = outcomes_by_eid or {}
    for item in fields_to_fill:
        if not isinstance(item, dict):
            continue
        f_eid = item.get("element_id")
        el = el_by_id.get(f_eid, {})
        entry: Dict[str, Any] = {"action": str(item.get("action") or "fill").lower().strip()}
        for k, lim in (("tag", 20), ("type", 20), ("label", 60), ("expects", 24)):
            v = str(el.get(k) or "").strip()
            if v:
                entry[k] = v[:lim]
        out_info = outcomes_by_eid.get(f_eid)
        if out_info:
            entry["status"] = out_info.get("status", "ok")
            if out_info.get("error"):
                entry["error"] = str(out_info["error"])[:140]
            if out_info.get("value_hint"):
                entry["value_hint"] = str(out_info["value_hint"])[:60]
        summary.append(entry)
    return summary


def _expand_cover_letter_placeholder(raw_val: Any, cover_letter: str) -> str:
    """Подставляет текст сопроводительного письма вместо плейсхолдеров {{COVER_LETTER}} и {COVER_LETTER}."""
    s = str(raw_val if raw_val is not None else "")
    if "cover_letter" not in s.lower():
        return s
    return re.sub(
        r"\{\{\s*COVER_LETTER\s*\}\}|\{\s*COVER_LETTER\s*\}",
        lambda _: cover_letter or "",
        s,
        flags=re.IGNORECASE,
    )


def _resolve_want_checked(target_el: Optional[dict], raw_val: Any) -> bool:
    """Определяет целевое состояние checkbox/radio: выбор radio-опции (в т.ч. с value='No') всегда означает отметить её."""
    el = target_el if isinstance(target_el, dict) else {}
    is_radio = (el.get("type") or "").lower() == "radio" or (el.get("role") or "").lower() == "radio"
    val_low = str(raw_val if raw_val is not None else "").lower().strip()
    if is_radio:
        return val_low not in ("false", "uncheck")
    return val_low not in ("false", "off", "no", "uncheck", "0")


def _is_placeholder_na(raw_val: Any) -> bool:
    """Определяет пустые заглушки вроде 'N/A' или 'None' для пропуска необязательных полей."""
    return str(raw_val or "").strip().lower() in ("n/a", "na", "none", "null", "нет", "-", "—")


def _compute_step_progress(ev: Dict[str, Any], visited_urls: Optional[set] = None) -> bool:
    """Определяет, приблизил ли шаг агента к отправке резюме на основе реальной дельты состояния."""
    if not ev:
        return False
    if ev.get("confirmed_submission"):
        return True
    if not ev.get("step_success", True):
        return False
    if not ev.get("has_form_before") and ev.get("has_form_after"):
        return True
    if ev.get("opened_new_tab"):
        return True
    url_b = ev.get("url_before") or ""
    url_a = ev.get("url_after") or ""
    act_type = ev.get("action_type") or ""
    if url_a and url_b and url_a != url_b and act_type in ("click", "submit"):
        if visited_urls is not None and url_a in visited_urls and not ev.get("has_form_after"):
            return False
        return True
    if act_type == "batch_fill" and int(ev.get("filled_count") or 0) > 0:
        return True
    if int(ev.get("errors_before") or 0) > 0 and int(ev.get("errors_after") or 0) < int(ev.get("errors_before") or 0):
        return True
    if act_type in ("fill", "upload", "select", "check") and not ev.get("duplicate_skipped"):
        return True
    if act_type == "click":
        meta = ev.get("element_meta")
        if isinstance(meta, dict) and (meta.get("isOptionButton") or meta.get("role") in ("radio", "checkbox", "switch", "option")):
            return True
    return False


def _finalize_playbook_learning(
    client,
    model_name: str,
    entry_url: str,
    final_url: str,
    trajectory_history: List[Dict[str, Any]],
    used_playbooks: Dict[str, Dict[str, Any]],
    is_confirmed: bool,
    dry_run: bool,
    steps_taken: int,
) -> None:
    """
    Сохраняет или обновляет плейбуки сайтов/ATS после завершения прогона:
    - при подтверждённой отправке (not dry_run): сохраняет полный плейбук для домена и семейства ATS;
    - при неуспехе, если форма всё же была открыта (навигационный прогресс): сохраняет navigation-подсказку;
    - обновляет счётчики успехов/сбоев у ранее применённых плейбуков без двойного счёта.
    """
    try:
        for ev in trajectory_history:
            if "is_progress" not in ev:
                ev["is_progress"] = _compute_step_progress(ev)

        upserted_keys: set = set()

        def _upsert_distilled(
            pb_key: str,
            domain: str,
            ats_family: str,
            scope: str,
            events_subset: List[Dict[str, Any]],
            outcome: str,
            ev_entry_url: str,
            ev_final_url: str,
            reuse_distilled: Optional[Dict[str, Any]] = None,
        ) -> Optional[Dict[str, Any]]:
            if not pb_key or not events_subset:
                return None
            existing_rec = db.get_ats_playbook_by_key(pb_key)
            if scope != "full" and existing_rec and existing_rec.get("scope") == "full":
                return None
            if reuse_distilled is not None and existing_rec and existing_rec.get("scope") == scope:
                db.record_ats_playbook_outcome(pb_key, outcome, steps_count=steps_taken)
                upserted_keys.add(pb_key)
                return reuse_distilled
            existing_pb = (existing_rec or {}).get("playbook")
            run_metrics = {
                "steps_taken": steps_taken,
                "outcome": outcome,
                "prev_avg_steps": (existing_rec or {}).get("avg_steps"),
                "prev_last_steps": (existing_rec or {}).get("last_steps"),
                "prev_success_count": (existing_rec or {}).get("success_count"),
                "prev_fail_count": (existing_rec or {}).get("fail_count"),
            }
            distilled = reuse_distilled or distill_ats_playbook(
                client=client,
                model_name=model_name,
                target_domain=domain or ats_family,
                entry_url=ev_entry_url,
                final_url=ev_final_url,
                trajectory_events=events_subset,
                existing_playbook=existing_pb,
                scope=scope,
                run_metrics=run_metrics,
            )
            if distilled:
                db.upsert_ats_playbook(
                    playbook_key=pb_key,
                    domain=domain,
                    ats_family=ats_family,
                    scope=scope,
                    playbook_data=distilled,
                    steps_count=steps_taken,
                    outcome=outcome,
                )
                upserted_keys.add(pb_key)
                print(f"[Playbook Memory] Сохранён {scope}-плейбук '{pb_key}' (шагов: {steps_taken}, исход: {outcome})")
            return distilled

        if is_confirmed and not dry_run:
            entry_domain, entry_family = db.normalize_ats_domain_and_family(entry_url)
            form_domain, form_family = db.normalize_ats_domain_and_family(final_url)
            if not form_domain:
                form_domain, form_family = entry_domain, entry_family

            if entry_domain and form_domain and entry_domain != form_domain:
                entry_events = [
                    e for e in trajectory_history
                    if db.normalize_ats_domain_and_family(e.get("url_before"))[0] == entry_domain
                ]
                form_events = [
                    e for e in trajectory_history
                    if db.normalize_ats_domain_and_family(e.get("url_before"))[0] == form_domain
                ] or trajectory_history

                if any(e.get("is_progress") for e in entry_events):
                    _upsert_distilled(
                        f"domain:{entry_domain}", entry_domain, entry_family,
                        "navigation", entry_events, "success",
                        entry_url, form_events[0].get("url_before") or final_url,
                    )
                dom_distilled = _upsert_distilled(
                    f"domain:{form_domain}", form_domain, form_family,
                    "full", form_events, "success",
                    form_events[0].get("url_before") or final_url, final_url,
                )
                if form_family:
                    _upsert_distilled(
                        f"ats:{form_family}", form_domain, form_family,
                        "full", form_events, "success",
                        form_events[0].get("url_before") or final_url, final_url,
                        reuse_distilled=dom_distilled,
                    )
            elif form_domain:
                dom_distilled = _upsert_distilled(
                    f"domain:{form_domain}", form_domain, form_family,
                    "full", trajectory_history, "success",
                    entry_url, final_url,
                )
                if form_family:
                    _upsert_distilled(
                        f"ats:{form_family}", form_domain, form_family,
                        "full", trajectory_history, "success",
                        entry_url, final_url,
                        reuse_distilled=dom_distilled,
                    )
        else:
            nav_events = [
                e for e in trajectory_history
                if (not e.get("has_form_before") and e.get("has_form_after")) or e.get("opened_new_tab")
            ]
            if nav_events:
                last_nav_step = nav_events[-1].get("step", 0)
                nav_slice = [e for e in trajectory_history if (e.get("step", 0) <= last_nav_step)]
                nav_domain, nav_family = db.normalize_ats_domain_and_family(
                    nav_events[0].get("url_before") or entry_url
                )
                if nav_domain:
                    _upsert_distilled(
                        f"domain:{nav_domain}", nav_domain, nav_family,
                        "navigation", nav_slice, "partial",
                        entry_url, nav_events[-1].get("url_after") or final_url,
                    )
            form_domain, form_family = db.normalize_ats_domain_and_family(final_url)
            if form_domain:
                form_events = [
                    e for e in trajectory_history
                    if db.normalize_ats_domain_and_family(e.get("url_before"))[0] == form_domain
                    and (e.get("has_form_before") or e.get("has_form_after"))
                ]
                if form_events:
                    if f"domain:{form_domain}" not in upserted_keys:
                        part_distilled = _upsert_distilled(
                            f"domain:{form_domain}", form_domain, form_family,
                            "navigation", form_events, "partial",
                            form_events[0].get("url_before") or final_url, final_url,
                        )
                    else:
                        part_distilled = None
                    if form_family and f"ats:{form_family}" not in upserted_keys:
                        _upsert_distilled(
                            f"ats:{form_family}", form_domain, form_family,
                            "navigation", form_events, "partial",
                            form_events[0].get("url_before") or final_url, final_url,
                            reuse_distilled=part_distilled,
                        )

        for pb_key, meta in used_playbooks.items():
            if pb_key in upserted_keys:
                continue
            if is_confirmed and not dry_run:
                db.record_ats_playbook_outcome(pb_key, "success", steps_count=steps_taken)
            elif not is_confirmed:
                pb_scope = meta.get("scope", "full")
                if pb_scope == "navigation" and any(
                    (not e.get("has_form_before") and e.get("has_form_after")) or e.get("opened_new_tab")
                    for e in trajectory_history
                ):
                    db.record_ats_playbook_outcome(pb_key, "partial", steps_count=0)
                elif pb_scope == "full" and not dry_run and trajectory_history:
                    # Провал прогона, который использовал существующий full-плейбук:
                    # запускаем ревизию плейбука через LLM, чтобы вычистить вредные/устаревшие советы
                    # (например, совет пропускать обязательное поле или загрузку резюме),
                    # сохраняя scope='full' и увеличивая fail_count.
                    existing_full = db.get_ats_playbook_by_key(pb_key)
                    if existing_full and existing_full.get("playbook"):
                        pb_dom = meta.get("domain") or existing_full.get("domain") or ""
                        pb_fam = existing_full.get("ats_family") or ""
                        revised = _upsert_distilled(
                            pb_key, pb_dom, pb_fam,
                            "full", trajectory_history, "fail",
                            entry_url, final_url,
                        )
                        if revised is not None:
                            continue
                    db.record_ats_playbook_outcome(pb_key, "fail", steps_count=steps_taken)
                else:
                    db.record_ats_playbook_outcome(pb_key, "fail", steps_count=steps_taken)
    except Exception as e_learn:
        print(f"[Playbook Memory] Ошибка сохранения опыта: {e_learn}")


def _perform_file_upload(active_page, target_frame, loc, target_el: dict, upload_path: str) -> Tuple[bool, str]:
    """Тонкая обёртка над ats_action_skills.execute_upload_cv для обратной совместимости."""
    eid = int((target_el or {}).get("id") or 0)
    res = execute_upload_cv(active_page, target_frame, loc, eid, target_el or {}, upload_path, url=active_page.url)
    return res.ok, res.detail


def _is_toggle_checked_in_dom(target_frame, eid: int) -> Optional[bool]:
    return _skill_is_toggle_checked_in_dom(target_frame, eid, _FIND_AGENT_EL_JS)


def _is_element_disabled(target_frame, eid: int, target_el: Optional[dict] = None) -> bool:
    """Проверяет, отключён ли элемент в DOM (disabled / aria-disabled='true')."""
    try:
        live = target_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
            const el = _findAgentEl(id);
            if (!el) return null;
            return Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled'));
        }""", eid)
        if live is not None:
            return bool(live)
    except Exception:
        pass
    return bool((target_el or {}).get("disabled"))


def _perform_check(target_frame, loc, eid: int, target_el: dict, want_checked: bool = True) -> Tuple[bool, str]:
    """Тонкая обёртка над ats_action_skills.execute_toggle_check с перебором 6 стратегий."""
    active_page = getattr(target_frame, "page", None)
    res = execute_toggle_check(
        active_page=active_page,
        target_frame=target_frame,
        loc=loc,
        eid=eid,
        target_el=target_el,
        want_checked=want_checked,
        find_el_js=_FIND_AGENT_EL_JS,
    )
    return res.ok, res.detail


def _perform_select(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    val_str: str,
    llm_client=None,
    model_name: str = "qwen/qwen3.5-9b",
    candidate_context: str = "",
    qa_context: str = "",
) -> Tuple[bool, str]:
    """
    Делегирует поэтапный выбор значения в выпадающем списке выделенному модулю `dropdown_handler.py`.
    """
    return select_dropdown_option(
        active_page=active_page,
        target_frame=target_frame,
        loc=loc,
        eid=eid,
        target_el=target_el,
        val_str=val_str,
        find_el_js=_FIND_AGENT_EL_JS,
        llm_client=llm_client,
        model_name=model_name,
        candidate_context=candidate_context,
        qa_context=qa_context,
    )


def _extract_visible_text_and_h1_deep(page) -> Tuple[str, str]:
    """Извлекает H1 и видимый текст страницы, включая содержимое открытых Shadow DOM."""
    try:
        res = page.evaluate("""() => {
""" + _FIND_AGENT_EL_JS + """
            let h1Text = '';
            for (const h of _queryAllDeep('h1')) {
                const t = (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ');
                if (t) {
                    h1Text = t.slice(0, 120);
                    break;
                }
            }
            const parts = [];
            const seen = new Set();
            const addText = (txt) => {
                const norm = (txt || '').replace(/\\s+/g, ' ').trim();
                if (norm && !seen.has(norm)) {
                    seen.add(norm);
                    parts.push(norm);
                }
            };
            if (document.body) addText(document.body.innerText);
            for (const r of _getAllRoots(document)) {
                if (r !== document && r.host) {
                    // ShadowRoot: собираем textContent видимых листовых узлов или innerText дочерних элементов
                    const children = Array.from(r.children || []).filter(c => {
                        const tag = (c.tagName || '').toLowerCase();
                        return tag !== 'style' && tag !== 'script' && tag !== 'link';
                    });
                    for (const ch of children) {
                        addText(ch.innerText || ch.textContent);
                    }
                }
            }
            return { h1: h1Text, text: parts.join(' ').slice(0, 1500) };
        }""")
        if isinstance(res, dict):
            return res.get("h1") or "", res.get("text") or ""
    except Exception:
        pass
    try:
        h1_el = page.query_selector("h1")
        h1_str = (h1_el.inner_text() or "").strip().replace("\n", " ")[:120] if h1_el else ""
    except Exception:
        h1_str = ""
    try:
        raw_body_text = page.inner_text("body") or ""
        snippet = re.sub(r"\s+", " ", raw_body_text).strip()[:1500]
    except Exception:
        snippet = ""
    return h1_str, snippet


_KNOWN_MULTI_LEVEL_TLDS = {
    "co.uk", "org.uk", "ac.uk", "gov.uk",
    "com.au", "net.au", "org.au",
    "com.br", "com.ua", "co.jp", "co.kr",
    "com.sg", "com.hk", "com.tr", "com.pl",
    "com.kz", "org.ru", "net.ru", "spb.ru", "msk.ru",
}


def _extract_site_root_domain(url: str) -> str:
    """Извлекает регистрируемый корневой домен (или netloc для localhost/IP) для сравнения сайтов."""
    raw = (url or "").strip()
    if not raw.lower().startswith(("http://", "https://")):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    if host in ("localhost", "127.0.0.1", "::1") or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host):
        netloc = (parsed.netloc or host).strip().lower()
        return netloc[4:] if netloc.startswith("www.") else netloc
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in _KNOWN_MULTI_LEVEL_TLDS:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _is_different_website(base_url: str, target_url: str) -> bool:
    """Возвращает True, если target_url принадлежит другому внешнему сайту относительно base_url."""
    base_root = _extract_site_root_domain(base_url)
    target_root = _extract_site_root_domain(target_url)
    if not base_root or not target_root:
        return False
    return base_root != target_root


def run_universal_react_agent(
    page,
    candidate_cfg: dict,
    cover_letter: str,
    pdf_path: str,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    max_steps: int = 20,
    dry_run: bool = False,
    lang: Optional[str] = None,
    on_known_platform_redirect=None,
    on_external_site_handoff=None,
    outcome_meta: Optional[Dict[str, Any]] = None,
    min_fit_score: Optional[int] = None,
    enforce_discovered_vacancy_fit: bool = True,
) -> Tuple[bool, str]:
    """
    Автономный ReAct-агент: воспринимает страницу, анализирует семантическое дерево
    и последовательно заполняет и отправляет отклик на ЛЮБОМ сайте вне зависимости от языка.
    Переиспользует единую базу знаний (build_candidate_knowledge_context / build_qa_knowledge_context),
    микро-пакетную проверку Vision (form_auditor.verify_microbatch_visually) и post-submit аудит (verify_submission_with_neural_proof).
    """
    cfg = load_config()
    client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    vision_model = cfg.get("vision_model", "qwen2.5-vl-7b-instruct")

    effective_lang = _detect_effective_lang(page, vacancy_title, company, cover_letter, explicit_lang=lang)
    is_ru = (effective_lang == "ru")
    cover_letter = ensure_vacancy_in_cover_letter(cover_letter, vacancy_title, lang=effective_lang)

    from core.llm import (
        load_qa_answers,
        get_candidate_phone_info,
        get_candidate_own_identifiers,
        get_candidate_date_of_birth,
        _clean_cand_val,
    )
    own_ids = get_candidate_own_identifiers(candidate_cfg, cfg)
    phone_info = get_candidate_phone_info(candidate_cfg, lang=effective_lang)
    email = own_ids["email"]
    phone = phone_info["e164"] or phone_info["raw"]
    phone_digits = phone_info["local_digits"] or phone_info["full_digits"]
    phone_country_label = phone_info["country_code_label"] or phone_info["country_name"] or phone_info["dial_code"]
    pref_country = (
        _clean_cand_val(candidate_cfg, "country_ru") or phone_info["country_name"]
        if is_ru
        else _clean_cand_val(candidate_cfg, "country_en", "citizenship") or phone_info["country_name"]
    )
    pref_city = _clean_cand_val(candidate_cfg, "city_ru", "location_ru") if is_ru else _clean_cand_val(candidate_cfg, "city_en", "location_foreign", "location")

    name_en = own_ids["name_en"] or own_ids["name_ru"] or "Candidate"
    name_ru = own_ids["name_ru"] or own_ids["name_en"] or "Соискатель"
    parts_en = name_en.split(None, 1)
    first_name_en = parts_en[0] if parts_en else ""
    last_name_en = parts_en[1] if len(parts_en) > 1 else ""
    parts_ru = name_ru.split(None, 1)
    first_name_ru = parts_ru[0] if parts_ru else ""
    last_name_ru = parts_ru[1] if len(parts_ru) > 1 else ""
    first_name = first_name_ru if is_ru else first_name_en
    last_name = last_name_ru if is_ru else last_name_en

    linkedin = own_ids["linkedin"]
    github = own_ids["github"]
    portfolio = own_ids["portfolio"]
    cv_url = own_ids["cv_url"]
    qa_cfg = qa_cfg if (isinstance(qa_cfg, dict) and isinstance(qa_cfg.get("answers"), list)) else load_qa_answers()
    date_of_birth = get_candidate_date_of_birth(candidate_cfg, qa_cfg)

    dossier_context = build_candidate_knowledge_context(candidate_cfg, lang=effective_lang)
    qa_context = build_qa_knowledge_context(qa_cfg, lang=effective_lang, max_items=None)

    curr_url_l = (page.url or "").lower()
    if "max.ru" in curr_url_l:
        return False, "Сайт требует использования мессенджера MAX, который недоступен у соискателя (отклик пропущен)."

    trajectory_history: List[dict] = []
    latest_vision_observation: str = ""
    pending_step_event: Optional[dict] = None
    visited_urls: set = set()
    entry_url: str = (page.url or "").strip()
    if entry_url:
        visited_urls.add(entry_url)

    def record_step(
        step_num: int,
        thought_text: str,
        act_name: str,
        res_text: str,
        vis_text: str = "",
        action_type: str = "",
        url_before: str = "",
        url_after: str = "",
        has_form_before: bool = False,
        errors_before: int = 0,
        element_meta: Any = None,
        step_success: bool = True,
        opened_new_tab: bool = False,
        filled_count: int = 0,
        duplicate_skipped: bool = False,
        confirmed_submission: bool = False,
    ):
        nonlocal pending_step_event
        ev = {
            "step": step_num,
            "thought": (thought_text or "").strip().replace("\n", " "),
            "action": act_name,
            "action_type": action_type,
            "result": (res_text or "").strip().replace("\n", " "),
            "vision": (vis_text or "").strip().replace("\n", " "),
            "url_before": url_before,
            "url_after": url_after,
            "has_form_before": has_form_before,
            "has_form_after": has_form_before,
            "errors_before": errors_before,
            "errors_after": errors_before,
            "element_meta": element_meta,
            "step_success": step_success,
            "opened_new_tab": opened_new_tab,
            "filled_count": filled_count,
            "duplicate_skipped": duplicate_skipped,
            "confirmed_submission": confirmed_submission,
        }
        trajectory_history.append(ev)
        pending_step_event = ev

    print(f"\n [Universal Agent] Старт автономного отклика на: {page.url} (язык: {effective_lang.upper()})...")
    print(f"Кандидат: {name_en} ({email}) | Вакансия: '{vacancy_title}' ({company}) | Режим: {'DRY RUN' if dry_run else 'LIVE'}")

    active_page = page
    streamer = get_active_streamer()
    if streamer and active_page and active_page.context:
        try:
            if streamer.active_page != active_page:
                streamer.attach(active_page, active_page.context)
        except Exception:
            pass
    update_stream(action=f"Universal Agent: анализ {company or active_page.url[:40]}...", url=active_page.url, page=active_page)

    resolve_iframe_wrapper_if_needed(active_page)
    if streamer and active_page and active_page.context and streamer.active_page != active_page:
        try:
            streamer.attach(active_page, active_page.context)
        except Exception:
            pass

    entry_url = active_page.url
    entry_url_norm = (entry_url or "").split("#")[0].rstrip("/")
    eff_min_fit_score = int(min_fit_score if min_fit_score is not None else cfg.get("min_fit_score", 7))
    checked_discovered_urls: Set[str] = set()
    if entry_url_norm:
        checked_discovered_urls.add(entry_url_norm)
    any_form_filled = False
    has_interacted_with_form = False
    used_playbooks: Dict[str, Dict[str, Any]] = {}
    playbook_cache_by_domain: Dict[str, Optional[Dict[str, Any]]] = {}

    def _get_playbook_for_url(u: str) -> Optional[Dict[str, Any]]:
        dom, _ = db.normalize_ats_domain_and_family(u)
        if dom in playbook_cache_by_domain:
            return playbook_cache_by_domain[dom]
        rec = db.get_ats_playbook(u)
        playbook_cache_by_domain[dom] = rec
        if rec and rec.get("playbook_key"):
            used_playbooks[rec["playbook_key"]] = {
                "scope": rec.get("scope", "full"),
                "domain": dom,
            }
            print(
                f"[Playbook Memory] Загружен опыт для '{dom}': "
                f"{rec['playbook_key']} (scope={rec.get('scope')}, "
                f"успехов={rec.get('success_count', 0)}, ср. шагов={rec.get('avg_steps', 0)})"
            )
        return rec

    _get_playbook_for_url(entry_url)

    caller_pages = set(active_page.context.pages) if (active_page and active_page.context) else set()

    last_action = ""
    last_url = active_page.url
    last_submit_rejected = False
    last_submit_had_validation_errors = False
    last_submit_diff_texts: List[str] = []
    last_submit_net_errors: List[str] = []
    prev_has_form_inputs: Optional[bool] = None

    def _scope_items_to_form(items_list: List[dict], btn_el: Optional[dict]) -> List[dict]:
        """Ограничивает список незаполненных полей/ошибок той же <form>, что и кнопка Submit (если у кнопки есть formIndex)."""
        btn_fi = btn_el.get("formIndex") if isinstance(btn_el, dict) else None
        if btn_fi is None:
            return list(items_list)
        return [it for it in items_list if it.get("formIndex") in (btn_fi, None)]

    def _attach_post_submit_diagnostics(page_obj):
        """Вешает временные слушатели XHR/fetch ошибок (HTTP >= 400) и console/pageerror на момент Submit."""
        captured: List[str] = []
        if not page_obj or not hasattr(page_obj, "on"):
            return captured, (lambda: None)

        def _on_response(resp):
            try:
                status_code = int(getattr(resp, "status", 0) or 0)
                if status_code < 400:
                    return
                req = getattr(resp, "request", None)
                res_type = (getattr(req, "resource_type", "") or "").lower()
                method = (getattr(req, "method", "") or "GET").upper()
                if res_type not in ("xhr", "fetch") and method not in ("POST", "PUT", "PATCH"):
                    return
                r_url = str(getattr(resp, "url", "") or "")[:90]
                snippet = ""
                try:
                    body_txt = (resp.text() or "").strip().replace("\n", " ")
                    if body_txt and not body_txt.lstrip().startswith("<!"):
                        snippet = f" — {body_txt[:140]}"
                except Exception:
                    pass
                entry = f"HTTP {status_code} {method} {r_url}{snippet}"
                if entry not in captured and len(captured) < 8:
                    # Приоритет сетевым HTTP-ответам (с URL и телом ответа) перед общими console-ошибками браузера
                    captured.insert(0, entry)
            except Exception:
                pass

        def _on_pageerror(err):
            try:
                msg = f"JS pageerror: {str(err)[:160]}"
                if msg not in captured and len(captured) < 8:
                    captured.append(msg)
            except Exception:
                pass

        def _on_console(msg):
            try:
                if (getattr(msg, "type", "") or "").lower() != "error":
                    return
                txt = str(getattr(msg, "text", "") or "").strip()[:160]
                if txt:
                    entry = f"Console error: {txt}"
                    if entry not in captured and len(captured) < 8:
                        captured.append(entry)
            except Exception:
                pass

        try:
            page_obj.on("response", _on_response)
            page_obj.on("pageerror", _on_pageerror)
            page_obj.on("console", _on_console)
        except Exception:
            return captured, (lambda: None)

        def _detach():
            for ev_name, handler in (("response", _on_response), ("pageerror", _on_pageerror), ("console", _on_console)):
                try:
                    if hasattr(page_obj, "remove_listener"):
                        page_obj.remove_listener(ev_name, handler)
                except Exception:
                    pass

        return captured, _detach
    session_failed_strategies: Dict[Tuple[str, str], Set[str]] = {}
    vision_confirmed_fields: Dict[str, str] = {}
    vision_confirmed_meta: Dict[str, Dict[str, Any]] = {}
    vision_unconfirmed_sigs: Set[str] = set()
    vision_unconfirmed_notes: Dict[str, str] = {}
    checkbox_group_states: Dict[str, Dict[str, Any]] = {}
    vision_form_scan: Dict[str, List[str]] = {}
    cached_dropdown_options: Dict[str, List[str]] = {}
    unchecked_checkbox_ref_bytes: Optional[bytes] = None

    def _build_checkbox_group_contexts(exec_items: List[Dict[str, Any]], cur_elements: List[dict]) -> List[Dict[str, Any]]:
        """Собирает состояние затронутых групп чекбоксов (для проверки Vision + Q&A: в процессе или завершено)."""
        if not exec_items or not cur_elements:
            return []
        done_toggle_eids = {
            x.get("element_id")
            for x in exec_items
            if (x.get("action_name") or "").upper() == "TOGGLE_CHECK"
            and x.get("dom_status") in ("DONE", "DOM_CHANGED")
            and x.get("element_id") is not None
        }
        if not done_toggle_eids and not any((x.get("action_name") or "").upper() == "TOGGLE_CHECK" for x in exec_items):
            return []
        touched_gkeys = []
        for x in exec_items:
            if (x.get("action_name") or "").upper() != "TOGGLE_CHECK":
                continue
            el_m = next((e for e in cur_elements if e.get("id") == x.get("element_id")), None)
            if el_m and el_m.get("groupKey") and el_m["groupKey"] not in touched_gkeys:
                touched_gkeys.append(el_m["groupKey"])
        contexts = []
        for gkey in touched_gkeys:
            peers = [
                p for p in cur_elements
                if p.get("groupKey") == gkey
                and ((p.get("type") or "").lower() == "checkbox" or (p.get("role") or "").lower() == "checkbox")
            ]
            if len(peers) < 2:
                continue
            chk_labels = []
            unchk_labels = []
            q_label = gkey
            for p in peers:
                if p.get("groupLabel"):
                    q_label = p["groupLabel"]
                lbl = (p.get("label") or p.get("text") or "").strip()
                if not lbl:
                    continue
                if p.get("checked") or p.get("id") in done_toggle_eids:
                    chk_labels.append(lbl)
                else:
                    unchk_labels.append(lbl)
            contexts.append({
                "group_key": gkey,
                "question": q_label,
                "checked_labels": chk_labels,
                "unchecked_labels": unchk_labels,
            })
        return contexts

    def _prepare_visual_before_context(
        target_eids: List[int], *, has_toggle: bool = False
    ) -> Tuple[Optional[bytes], Optional[Dict[str, float]], Optional[int], Optional[bytes]]:
        nonlocal unchecked_checkbox_ref_bytes
        if not target_eids:
            return None, None, None, unchecked_checkbox_ref_bytes
        try:
            sy, clip = compute_focus_clip_for_eids(active_page, target_eids)
            before_bytes = (
                capture_page_screenshot(active_page, type="png", clip=clip)
                if clip
                else None
            )
            if has_toggle:
                live_ref = capture_unchecked_checkbox_sample(active_page, exclude_eids=tuple(target_eids))
                if live_ref:
                    unchecked_checkbox_ref_bytes = live_ref
            return before_bytes, clip, sy, unchecked_checkbox_ref_bytes
        except Exception:
            return None, None, None, unchecked_checkbox_ref_bytes

    def _apply_vision_checkpoint(
        exec_items: List[Dict[str, Any]],
        cur_elements: List[dict],
        *,
        before_crop_bytes: Optional[bytes] = None,
        focus_clip: Optional[Dict[str, float]] = None,
        focus_scroll_top: Optional[int] = None,
        unchecked_ref_bytes: Optional[bytes] = None,
    ) -> Tuple[str, Optional[Tuple[bool, str]]]:
        """Запускает Vision Checkpoint и обновляет vision_confirmed / vision_unconfirmed / failed_strategies."""
        if not exec_items or active_page.url != step_url_before:
            return "", None
        cb_group_ctx = _build_checkbox_group_contexts(exec_items, cur_elements)
        cand_summary_txt = f"{dossier_context[:950]}\n{qa_context[:750]}" if cb_group_ctx else ""
        has_nav_action = any((x.get("action_name") or "").upper() == "NAV_CLICK" for x in exec_items)
        vis_rep = verify_microbatch_visually(
            active_page,
            exec_items,
            client,
            vision_model=vision_model,
            before_crop_bytes=None if has_nav_action else before_crop_bytes,
            focus_clip=None if has_nav_action else focus_clip,
            focus_scroll_top=None if has_nav_action else focus_scroll_top,
            unchecked_ref_bytes=None if has_nav_action else unchecked_ref_bytes,
            checkbox_group_contexts=cb_group_ctx or None,
            candidate_summary=cand_summary_txt,
        )
        if not vis_rep:
            return "", None

        prev_sha = vis_rep.get("_screenshot_sha256")
        if prev_sha and str(vis_rep.get("page_state") or "").lower() != "submitted_confirmation":
            exec_by_eid = {x.get("element_id"): x for x in exec_items if x.get("element_id") is not None}
            has_delayed_unconfirmed = any(
                isinstance(v_it, dict)
                and str(v_it.get("status") or "").lower().strip() in ("unconfirmed", "in_progress")
                and (exec_by_eid.get(v_it.get("element_id")) or {}).get("dom_status") in ("DONE", "DOM_CHANGED")
                for v_it in (vis_rep.get("items") or [])
            )
            if has_delayed_unconfirmed:
                try:
                    import hashlib
                    from core.browser_resilience import wait_for_visual_settle
                    active_page.wait_for_timeout(3000)
                    wait_for_visual_settle(active_page, min_quiet_ms=250, max_wait_ms=1500)
                    doc_h = int(
                        active_page.evaluate(
                            "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
                        )
                        or 0
                    )
                    recheck_bytes = (
                        capture_page_screenshot(active_page, type="png", full_page=True)
                        if 0 < doc_h <= 4500
                        else capture_page_screenshot(active_page, type="png")
                    )
                    if recheck_bytes:
                        new_sha = hashlib.sha256(recheck_bytes).hexdigest()
                        if new_sha != prev_sha:
                            print("[VISION CHECK] Страница обновилась после ожидания (3с) — повторно проверяем кадр нейросетью...")
                            vis_rep_retry = verify_microbatch_visually(
                                active_page,
                                exec_items,
                                client,
                                vision_model=vision_model,
                                before_crop_bytes=None if has_nav_action else before_crop_bytes,
                                focus_clip=None if has_nav_action else focus_clip,
                                focus_scroll_top=None if has_nav_action else focus_scroll_top,
                                unchecked_ref_bytes=None if has_nav_action else unchecked_ref_bytes,
                                checkbox_group_contexts=cb_group_ctx or None,
                                candidate_summary=cand_summary_txt,
                            )
                            if vis_rep_retry:
                                vis_rep = vis_rep_retry
                except Exception:
                    pass

        vis_txt = format_microbatch_vision_report(vis_rep)
        if vis_txt:
            print(vis_txt)
        if str(vis_rep.get("page_state") or "").lower() == "submitted_confirmation":
            audit_res = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
            is_conf = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
            proof_q = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
            if is_conf and str(proof_q or "").lower() != "none":
                return vis_txt, (True, proof_q)
        for v_it in (vis_rep.get("items") or []):
            if not isinstance(v_it, dict):
                continue
            v_status = str(v_it.get("status") or "").lower().strip()
            v_eid = v_it.get("element_id")
            matched_exec = next((x for x in exec_items if x.get("element_id") == v_eid), None)
            v_el = next((e for e in cur_elements if e.get("id") == v_eid), None)
            if not matched_exec or not v_el:
                continue
            sig_v = build_element_signature(v_el)
            v_dom_key = (v_el.get("domKey") or "").strip()
            v_tag = (v_el.get("tag") or "").lower()
            v_type = (v_el.get("type") or "").lower()
            v_y = v_el.get("y")
            if v_status == "confirmed":
                conf_txt = str(matched_exec.get("selected_value") or matched_exec.get("intended_value") or matched_exec.get("detail") or "confirmed")
                vision_confirmed_fields[sig_v] = conf_txt
                vision_confirmed_meta[sig_v] = {
                    "domKey": v_dom_key,
                    "tag": v_tag,
                    "type": v_type,
                    "y": v_y,
                }
                vision_unconfirmed_sigs.discard(sig_v)
                vision_unconfirmed_notes.pop(sig_v, None)
                if v_el.get("isPhonePrefix"):
                    vision_confirmed_fields["__phone_prefix__"] = conf_txt
                # Если DOM-проверка сочла действие неудачным (например, скрытый file-input без чипа в DOM),
                # но Vision визуально подтвердил успех — реабилитируем стратегию в сессии и телеметрии БД,
                # чтобы рабочие стратегии не копили ложные 0 ok / N fail.
                if matched_exec.get("dom_status") not in ("DONE", "DOM_CHANGED"):
                    rehab_act = matched_exec.get("action_name") or ""
                    rehab_sid = matched_exec.get("strategy_id") or ""
                    if rehab_act and rehab_sid and rehab_sid not in ("guard", "exception", "all"):
                        session_failed_strategies.get((sig_v, rehab_act), set()).discard(rehab_sid)
                        try:
                            db.record_action_strategy_outcome(
                                active_page.url,
                                rehab_act,
                                rehab_sid,
                                success=True,
                                error_text="",
                            )
                        except Exception:
                            pass
            elif v_status == "unconfirmed":
                vision_confirmed_fields.pop(sig_v, None)
                vision_confirmed_meta.pop(sig_v, None)
                vision_unconfirmed_sigs.add(sig_v)
                v_note_txt = str(v_it.get("note") or "").strip()
                if v_note_txt:
                    vision_unconfirmed_notes[sig_v] = v_note_txt[:140]
                for old_sig in list(vision_confirmed_meta.keys()):
                    meta_old = vision_confirmed_meta.get(old_sig) or {}
                    same_dom_key = bool(v_dom_key and meta_old.get("domKey") == v_dom_key)
                    same_geom = (
                        meta_old.get("tag") == v_tag
                        and meta_old.get("type") == v_type
                        and isinstance(v_y, (int, float))
                        and isinstance(meta_old.get("y"), (int, float))
                        and abs(int(v_y) - int(meta_old["y"])) <= 45
                    )
                    if same_dom_key or same_geom:
                        vision_confirmed_fields.pop(old_sig, None)
                        vision_confirmed_meta.pop(old_sig, None)
                        vision_unconfirmed_sigs.add(old_sig)
                        if v_note_txt:
                            vision_unconfirmed_notes[old_sig] = v_note_txt[:140]
                if v_el.get("isPhonePrefix"):
                    vision_confirmed_fields.pop("__phone_prefix__", None)
                if matched_exec.get("dom_status") in ("DONE", "DOM_CHANGED"):
                    session_failed_strategies.setdefault(
                        (sig_v, matched_exec["action_name"]), set()
                    ).add(matched_exec.get("strategy_id") or "")
                    db.record_action_strategy_outcome(
                        active_page.url,
                        matched_exec["action_name"],
                        matched_exec.get("strategy_id") or "S1",
                        success=False,
                        error_text=f"vision unconfirmed: {v_it.get('note', '')}",
                    )
        for cg in (vis_rep.get("checkbox_groups") or []):
            if not isinstance(cg, dict) or not cg.get("group_key"):
                continue
            gk = str(cg["group_key"])
            checkbox_group_states[gk] = {
                "status": str(cg.get("status") or "").lower().strip() or "in_progress",
                "missing": [str(m).strip() for m in (cg.get("missing_matching_options") or []) if str(m).strip()],
                "note": str(cg.get("note") or "").strip(),
                "question": str(cg.get("question") or gk).strip(),
            }
        scan = vis_rep.get("form_scan")
        if isinstance(scan, dict):
            vision_form_scan.clear()
            for scan_key in ("unfilled_fields", "visible_buttons", "observations"):
                scan_vals = [str(x).strip() for x in (scan.get(scan_key) or []) if str(x).strip()]
                if scan_vals:
                    vision_form_scan[scan_key] = scan_vals[:8]
        return vis_txt, None

    def _adopt_new_tab_if_opened(pages_before: set, *, wait_appear_ms: int = 0) -> Optional[str]:
        """
        Если клик (в т.ч. с асинхронным window.open или стартовым about:blank) открыл новую вкладку
        с реальным HTTP(S)-URL, переключает active_page и стример на неё вместо закрытия.
        Возвращает 'adopted' | 'max' | None.
        """
        nonlocal active_page
        if not active_page or not active_page.context:
            return None

        new_tabs = [p for p in active_page.context.pages if p not in pages_before and not p.is_closed()]
        if not new_tabs and wait_appear_ms > 0:
            waited = 0
            while waited < wait_appear_ms:
                try:
                    active_page.wait_for_timeout(250)
                except Exception:
                    break
                waited += 250
                new_tabs = [p for p in active_page.context.pages if p not in pages_before and not p.is_closed()]
                if new_tabs:
                    break
        if not new_tabs:
            return None

        new_tab = new_tabs[-1]
        blank_waited = 0
        while blank_waited < 4000:
            cur_u = (new_tab.url or "").strip().lower()
            if cur_u and "about:blank" not in cur_u:
                break
            try:
                new_tab.wait_for_timeout(250)
            except Exception:
                break
            blank_waited += 250

        try:
            new_tab.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass

        new_url = (new_tab.url or "").strip()
        new_url_l = new_url.lower()
        if not new_url or "about:blank" in new_url_l:
            return None
        if "max.ru" in new_url_l:
            return "max"

        print(f"[Universal Agent] Клик открыл форму отклика в новой вкладке: {new_url}. Переключаемся...")
        caller_pages.add(active_page)
        active_page = new_tab
        if streamer:
            try:
                streamer.attach(active_page, active_page.context)
            except Exception:
                pass
        update_stream(action=f"Переход на открытую вкладку формы: {active_page.url[:50]}", url=active_page.url, page=active_page)
        return "adopted"

    def _check_and_handoff_url(
        target_url: str,
        *,
        allow_cross_domain: bool = False,
        record_submit_step: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[bool, str]]:
        """
        Единая проверка перехода на известную площадку (hh/habr/getmatch/linkedin/hirify/telegram/email)
        или другой внешний сайт (при allow_cross_domain=True) с передачей управления роутеру.
        """
        nonlocal active_page
        clean_target = (target_url or "").strip()
        if not clean_target:
            return None
        if on_known_platform_redirect is None and on_external_site_handoff is None:
            return None
        try:
            from ats.platform_router import detect_platform
            plat = detect_platform(clean_target)
        except Exception as e_det:
            print(f"[Universal Agent] Ошибка определения платформы для {clean_target}: {e_det}")
            return None

        is_known = plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max")
        is_cross_site = (not is_known) and allow_cross_domain and _is_different_website(entry_url, clean_target)

        if is_known and on_known_platform_redirect is not None:
            cb = on_known_platform_redirect
            log_kind = f"известную площадку ({plat})"
        elif is_cross_site and on_external_site_handoff is not None:
            cb = on_external_site_handoff
            root_dom = _extract_site_root_domain(clean_target) or clean_target
            log_kind = f"другой внешний сайт ({root_dom})"
        else:
            return None

        if record_submit_step:
            record_step(
                record_submit_step["step"],
                record_submit_step["thought"],
                f"SUBMIT id={record_submit_step['eid']}",
                "REDIRECTED",
                "",
                action_type="submit",
                url_before=record_submit_step["url_before"],
                url_after=clean_target,
                has_form_before=record_submit_step["has_form_before"],
                errors_before=record_submit_step["errors_before"],
                element_meta=record_submit_step["element_meta"],
                step_success=True,
                opened_new_tab=record_submit_step["opened_new_tab"],
            )

        if on_external_site_handoff is not None and active_page not in caller_pages:
            alive_callers = [cp for cp in caller_pages if not cp.is_closed()]
            if alive_callers:
                extra_tab = active_page
                restored_tab = alive_callers[0]
                try:
                    if not extra_tab.is_closed():
                        extra_tab.close()
                except Exception:
                    pass
                active_page = restored_tab
                if streamer:
                    try:
                        streamer.attach(active_page, active_page.context)
                    except Exception:
                        pass

        print(f"[Universal Agent -> Router] Клик ведёт на {log_kind}: {clean_target}. Передаём управление роутеру...")
        return cb(clean_target)

    form_reasoning_escalated = False
    _system_prompt_cache: Dict[tuple, str] = {}

    def _get_navigation_system_prompt() -> str:
        cache_key = ("nav", effective_lang, vacancy_title, company, name_ru if is_ru else name_en)
        cached = _system_prompt_cache.get(cache_key)
        if cached is not None:
            return cached
        cand_loc = candidate_cfg.get("location_ru") if is_ru else candidate_cfg.get("location")
        cand_role = candidate_cfg.get("target_role") or vacancy_title
        nav_sys = f"""You are an autonomous job applicant navigation agent acting on behalf of {name_en}.
Your goal is to reach the application form (or direct recruiter contact) for the vacancy "{vacancy_title}" at "{company}".
IMPORTANT: The website, links, buttons, and notices may be in ANY language. Understand every element semantically regardless of language.

CANDIDATE BRIEF:
- Name: {name_ru if is_ru else name_en} | Target Role: {cand_role} | Preferred Location: {cand_loc or 'Remote / International'}
- Vacancy: "{vacancy_title}" at "{company}"

NAVIGATION DECISION RULES:
0. NO REGISTRATION OR LOGIN ON EXTERNAL SITES (HIGHEST PRIORITY):
   - NEVER register an account, create a password, or click OAuth/SSO login buttons ("Sign in with Google", "Войти", "Зарегистрироваться", etc.).
   - If applying REQUIRES logging in or creating an account (a mandatory login wall with no guest Apply option): set `"action": "skip_auth"`, `"requires_auth_or_registration": true`.
   - Do NOT return `"skip_auth"` merely because an optional header "Sign In" link exists when a guest Apply button/link ("Apply", "Apply now", "Откликнуться") is available!
0.5. LEARNED SITE PLAYBOOK (IF PRESENT):
   - Follow navigation hints in LEARNED SITE PLAYBOOK directly unless the current DOM differs or leads to login/registration.
1. TRAJECTORY & ALREADY-APPLIED CHECK:
   - If the page ALREADY shows a confirmation / "Thank You" / "We've received your application" screen, OR the vacancy page is already in an applied state (displays an active application status/badge, a link to view the submitted application/chat, or only secondary buttons to re-apply with a *different* resume while no primary Apply button exists): return `"action": "confirm_submitted"` immediately — NEVER click "apply with another resume" and NEVER return `"abort"` on an already-applied screen!
   - If the vacancy is closed, broken, or stuck in an unrecoverable deadlock: set `"action": "abort"` (or `"back"` / `"refresh"` if navigation broke).
2. NAVIGATION PRIORITIES:
   - PRIORITY B — MULTI-VACANCY CAREERS DIRECTORY: If on a careers listing with multiple explicit job-title links and one closely matches "{vacancy_title}", click that specific job link (`"is_advancing": true, "is_final_submit": false`). When multiple openings appear, prefer Remote / matching location & stack.
   - PRIORITY C — SINGLE VACANCY PAGE WITHOUT FORM: Click the primary interactive Apply button/link for THIS vacancy (e.g. "Apply", "Apply Now", "Откликнуться", "Bewerben") with `"is_advancing": true, "is_final_submit": false`. ONLY if there is NO web application form and NO non-email Apply button, click a direct recruiter contact link (`mailto:...`, `https://t.me/...`, `https://telegram.me/...`, `tg://...`).
   - NEVER reuse old `element_id` numbers from EXECUTION TRAJECTORY — always read `[id]` directly from INTERACTIVE ELEMENTS!
3. SCROLLING:
   - INTERACTIVE ELEMENTS already lists elements from the entire page (`[y=...px]`). Only use `"scroll"` if you need to trigger lazy-loading or reveal a hidden button; never scroll down when already 100% scrolled.

Respond strictly in valid JSON:
{{
  "thought": "<concise reflection and reasoning for this step>",
  "action": "click" | "scroll" | "back" | "refresh" | "confirm_submitted" | "wait" | "skip_auth" | "abort",
  "requires_auth_or_registration": false | true,
  "element_id": <int or null>,
  "value": "<optional value>",
  "direction": "down" | "bottom" | "up" | "top",
  "scope": "auto" | "page" | "dropdown" | "element" | "container",
  "is_advancing": false | true,
  "is_final_submit": false | true
}}"""
        _system_prompt_cache[cache_key] = nav_sys
        return nav_sys

    def _get_form_system_prompt() -> str:
        cache_key = ("form", effective_lang, vacancy_title, company, pdf_path, cover_letter, date_of_birth)
        cached = _system_prompt_cache.get(cache_key)
        if cached is not None:
            return cached
        dob_ref_line = f"- Date of Birth (from Q&A / Profile): {date_of_birth}\n" if date_of_birth else ""
        form_sys = f"""You are an autonomous job applicant agent acting on behalf of {name_en if not is_ru else name_ru}.
Your goal is to apply for the vacancy "{vacancy_title}" at "{company}".
IMPORTANT: The website, form labels, buttons, dropdown options, and notices may be in ANY language (English, Russian, German, Polish, French, Spanish, Dutch, etc.). Understand every element semantically regardless of language.

QUICK CONTACT REFERENCE (Current site language profile: {effective_lang.upper()}):
- Full Name (RU): {name_ru} | First Name (RU): {first_name_ru} | Last Name (RU): {last_name_ru}
- Full Name (EN): {name_en} | First Name (EN): {first_name_en} | Last Name (EN): {last_name_en}
- Preferred Name for this form ({effective_lang.upper()}): First Name="{first_name}", Last Name="{last_name}", Full Name="{name_ru if is_ru else name_en}"
- Email: {email}
- Phone: {phone} (local digits without country code: {phone_digits})
{dob_ref_line}- Resume File (for upload): {pdf_path}
- Resume / CV URL (Ссылка на резюме): {cv_url}
- Portfolio / Website URL: {portfolio}
- LinkedIn URL: {linkedin} | GitHub URL: {github}
- Motivation / Cover Letter:
{cover_letter}

{dossier_context}

{qa_context}

DECISION RULES:
0. NO REGISTRATION OR LOGIN ON EXTERNAL SITES (HIGHEST PRIORITY):
   - NEVER register an account, create a password, fill a sign-up/login form, or click OAuth/SSO login buttons ("Sign in with Google", "Войти", "Зарегистрироваться", etc.).
   - If you clearly understand that applying on this website REQUIRES authentication, logging in, creating an account, or completing a registration procedure (either immediately on the landing page, in a modal, or after clicking "Apply" on a previous step — e.g. a login wall, "Sign in / Create account to apply", a registration form with password fields, or "Чтобы откликнуться, войдите/зарегистрируйтесь"):
     Set `"action": "skip_auth"`, `"requires_auth_or_registration": true`, and explain why in `"thought"`.
   - IMPORTANT DISTINCTION: Do NOT return `"skip_auth"` and do NOT set `"requires_auth_or_registration": true` merely because there is an optional "Sign In" / "Login" / "Sign in to apply" button/link in the page or header if a direct guest application form (Name, Email, Resume, Submit) OR a guest Apply button ("Apply now", "Apply without registration", "Откликнуться") is available without logging in!
0.5. LEARNED SITE PLAYBOOK (IF PRESENT):
   - If LEARNED SITE PLAYBOOK in the user message lists navigation, form-filling, or submit hints from previous runs, follow them directly to minimize wasted steps (unless the current DOM/page clearly differs from the playbook, or unless following it would lead to registration/login).
1. TRAJECTORY & DEADLOCK REFLECTION:
   - Review EXECUTION TRAJECTORY carefully!
   - If the page ALREADY shows a confirmation / "Thank You" / "We've received your application" screen, OR the vacancy page is ALREADY in an applied state (displays an active application status/badge, a link to view the submitted application/chat, or only secondary buttons to re-apply with a *different* resume while no primary Apply button exists — even if previous steps had errors), return `"action": "confirm_submitted"` immediately — NEVER click "apply with another resume" and NEVER return `"abort"` on an already-applied/confirmation screen!
   - If actions are repeatedly failing, form elements are missing, or the page is stuck on an error, WAF challenge, or CAPTCHA without active application form fields:
     Set action to "abort" and explain the deadlock in "thought" (or use "back" / "refresh" if navigation/page state broke).
   - If the vacancy is already closed or the page is broken: Set action to "abort".
2. INITIAL NAVIGATION vs FORM FILLING (STRICT PRIORITY):
   - PRIORITY A — APPLICATION FORM PRESENT: If INTERACTIVE ELEMENTS already contain an application form (Name, Email, Phone, Resume, Consent, Submit) AND Main Heading (H1) / URL already corresponds to the target role (or there is no specific job-title link better matching "{vacancy_title}"), FILL THE FORM IMMEDIATELY using `batch_fill`! NEVER leave an active application form page by clicking header/footer/category links (e.g. "Fintech", "E-Com", "About", "Blog").
   - PRIORITY B — MULTI-VACANCY CAREERS DIRECTORY: Only when you are on a general careers listing page (no specific vacancy H1) that displays multiple explicit JOB TITLE links (e.g. "Java Developer", "Frontend Developer", "QA Engineer") and one job-title link closely matches "{vacancy_title}", click that specific job link (`"is_advancing": true, "is_final_submit": false`). When multiple locations/openings appear, prefer Remote / Visa-Sponsored / matching location & stack from Candidate Dossier. Otherwise, if the page has a general/custom application form, fill that form via `batch_fill`.
   - PRIORITY C — SINGLE VACANCY PAGE WITHOUT FORM: If you are on a job description page with NO form inputs yet, first check if the vacancy is already in an applied state (if so, return `"confirm_submitted"` immediately — do NOT click secondary "apply with another resume" buttons). Otherwise, click the primary interactive Apply button/link for THIS vacancy (e.g. "Apply", "Apply Now", "Откликнуться", "Bewerben") that leads to an application form or portal (`"is_advancing": true, "is_final_submit": false`). ONLY if there is NO web application form and NO non-email Apply button, click a direct recruiter contact link (`mailto:...`, `https://t.me/...`, `https://telegram.me/...`, `tg://...`) in INTERACTIVE ELEMENTS.
3. BATCH FILL & TOP-TO-BOTTOM ORDER (STRONGLY RECOMMENDED FOR FORM FIELDS):
   - Always fill the TOPMOST unfilled required fields first (check `Topmost Unfilled Required Fields` and smallest `[y=...px]` — NEVER skip over upper `*REQUIRED_EMPTY*` fields like privacy/consent dropdowns to jump further down!).
   - NEVER reuse old `element_id` numbers from `EXECUTION TRAJECTORY` — element IDs are freshly assigned on EVERY turn; ALWAYS read exact `[id]` directly from `INTERACTIVE ELEMENTS`!
   - When multiple input fields, textareas, `[RICH_TEXT]` editors, file uploads, checkboxes, or selects are present on the form:
     Fill them in concise MICRO-BATCHES of up to {MAX_MICROBATCH_ACTIONS} fields visible within one viewport screen (or up to {MAX_CHECKBOX_MICROBATCH} checkboxes when checking a multi-checkbox skill/interest group) using `"action": "batch_fill"`.
     For multi-checkbox groups (`[CHECKBOX GROUP ...]`), check ALL options matching candidate profile (up to {MAX_CHECKBOX_MICROBATCH} per step); continue until `[CHECKBOX GROUP]` reaches `[STATUS: COMPLETE]` (or Vision reports `missing_matching_options` is empty). Do NOT check unrelated skills/technologies the candidate does not have!
     You may combine text inputs, `[RICH_TEXT]` cover-letter editors, native selects, file upload, and consent checkboxes in one `batch_fill` when they belong to the same visible screen; place file upload or independent selects alongside simple fields (the executor automatically stops if upload/select mutates the DOM).
     ONLY include `"action": "upload"` when a file input (`[EXPECTS: RESUME_FILE]` or `type='file'`) or an explicit Upload/Attach CV button is actually listed in INTERACTIVE ELEMENTS. NEVER invent an upload action on navigation links or unrelated elements!
     For long motivation / cover letter / "about me" fields (including `[RICH_TEXT]` contenteditable divs), pass "{{{{COVER_LETTER}}}}" as the value — it will automatically expand to the full prepared cover letter verbatim (saving tokens and avoiding JSON truncation). IMPORTANT: If a field shows `[MAX_LEN: N]` or mentions a character limit (e.g. <= 255 chars) shorter than the full cover letter, do NOT pass "{{{{COVER_LETTER}}}}" verbatim — write a concise summary strictly within that character limit that still mentions the target vacancy title (`{vacancy_title or 'target role'}`)!
     Do NOT fill OPTIONAL (non-required) company-specific or open-ended fields (e.g. "Have you built anything in <Product>?", "Additional notes") with placeholder junk like "N/A", "None", or "-" — simply OMIT optional fields when the candidate has no genuine answer!
     Example (replace `<...>` with real `id`s from INTERACTIVE ELEMENTS; include `"upload"` only if a file input is present):
     {{
       "thought": "Fill visible form fields and attach resume in one batch.",
       "action": "batch_fill",
       "fields": [
         {{"element_id": <name_id>, "value": "{name_en if not is_ru else name_ru}"}},
         {{"element_id": <email_id>, "value": "{email}"}},
         {{"element_id": <phone_id>, "value": "{phone}"}},
         {{"element_id": <message_id>, "value": "{{{{COVER_LETTER}}}}"}},
         {{"element_id": <file_input_id>, "action": "upload", "value": "{pdf_path}"}},
         {{"element_id": <consent_id>, "action": "check", "value": "true"}}
       ]
     }}
4. SCROLL ACTION:
   - If form fields, questions, or the submit button are located further down the page (check [y=...px] or Scroll Guidance):
     Use action "scroll" with "direction": "down" | "bottom" | "up" | "top" (or "element_id": <id>).
   - Optional "scope" selects WHAT to scroll: "page" (the whole page — default fallback), "dropdown" (an open dropdown/options popup list), "element" (with element_id — a specific scrollable element), "container" (any scrollable container). "auto" (default) picks the most specific target automatically: with element_id → that element; otherwise an open dropdown, then a scrollable container, then the page.
   - If an options popup is open ([OPEN DROPDOWN DETECTED] with scrollable_container=true) and you need to reach further options: use action "scroll" with "scope": "dropdown" — this scrolls INSIDE the options list and NEVER moves the page.
   - NEVER repeat "scroll" down/bottom when Scroll Position is already 100% scrolled (or when a previous scroll did not change position). If the target button is above the viewport, scroll "top" or "up".
5. FIX VALIDATION ERRORS FIRST: Any field marked with [ERROR: ...] or reported by Vision Observation must be fixed immediately!
6. COMBOBOXES, DROPDOWNS & COUNTRY SELECTION (MULTI-STEP AWARE):
   - Fields with <combobox>, [COMBOBOX_PICKER], [COMBOBOX_OPEN], or <select> often hold large lists (countries, phone codes, locations) that work as a MULTI-STEP interaction:
     * Clicking/opening the field reveals a popup list (sometimes with a search input, sometimes without search requiring scrolling inside the popup because not all options fit in the visible box).
     * When you use action "select" with `"element_id"` and `"value"`, the executor opens the picker, types into a search box if one appears, or scrolls through the full scrollable list to click the option and verify the field changed.
     * Alternatively, you can "click" the combobox first to open it, inspect `[OPEN DROPDOWN DETECTED]` and the revealed search input or options, and then "fill" the search input or "click"/"select" an option on the next step.
     * If a previous "select" reported `Available options: [...]` because the target option does not exist in that list, NEVER repeat the same missing value — immediately pick a matching valid option from the reported `Available options`!
     * For location / city autocomplete fields (e.g. `Select location`), typing only a country name may yield 0 options — if an autocomplete yields 0 options, search by a specific **city name** from the candidate profile{f' (e.g. "{pref_city}")' if pref_city else ''} or "Remote", and ALWAYS click/select a dropdown option rather than leaving plain typed text!
     * DEPENDENT SELECTS (Country to City): cascading forms often keep the dependent select (e.g. "Select city") disabled until the parent ("Country") is chosen; once you pick a Country, the dependent select becomes enabled and auto-populates with real options via AJAX. After choosing Country/Region, ALWAYS re-check the element list for a dependent select (City / Location / Region / Province) that just became available — any <select> tagged [SELECT_UNFILLED] with real options MUST be filled via "select" BEFORE Submit! Never assume "required fields are done" without re-scanning the list for newly enabled selects!
     * For legal / privacy / policy confirmation `*REQUIRED_EMPTY*` comboboxes (e.g. `"BY SUBMITTING YOUR APPLICATION YOU CONFIRM YOU'VE READ OUR *"`, `"Acknowledge/Confirm"`, terms/gdpr dropdowns): NEVER skip them as disclaimer text! Immediately use `"action": "select"` with `"Acknowledge/Confirm"` or `"Confirm"` (or `"click"` if unsure — the selector auto-matches the confirmation option or opens exact options).
   - COUNTRY SELECTION RULE (CRITICAL):
     * Pick the country matching the candidate's profile and Q&A for the current vacancy language ({effective_lang.upper()}){f' — preferred: **{pref_country}**' if pref_country else ''}{f' / phone code **{phone_country_label}**' if phone_country_label else ''}.
     * FALLBACK RULE: If the candidate's country is not present in the dropdown's available options (e.g. a regional EU-only list), select **ANY valid available option** from the list (or check Q&A for relocation/location preference) rather than leaving a required field unselected!
7. FORMAT TYPES & FIELD MAPPING:
   - NAME FIELDS: Use the form language ({effective_lang.upper()}: First Name="{first_name}", Last Name="{last_name}"). When separate First Name ("Имя") and Last Name ("Фамилия") inputs exist, put ONLY "{first_name}" in First Name and ONLY "{last_name}" in Last Name — NEVER put the full name into First Name!
   - [EXPECTS: URL] & LINK FIELDS: Match the field's meaning! For a Resume/CV link ("Ссылка на резюме", "Resume link", "CV URL"), fill {cv_url or '(omit if optional and empty)'}. For LinkedIn, fill {linkedin or '(omit if optional and empty)'}. For GitHub / Social links ("Ссылки на соцсети"), fill {github or linkedin or '(omit if optional and empty)'}. For generic Website/Portfolio, fill {portfolio or '(omit if optional and empty)'}. NEVER write "yes"/"no".
   - [EXPECTS: RESUME_FILE]: Use action 'upload' to attach {pdf_path}. If the page has SEVERAL file-upload widgets ([EXPECTS: RESUME_FILE]), tell them apart by [FILE_UPLOAD_SECTION: ...]: the resume PDF goes into the section meant for resume/CV and NEVER into a "Cover letter"/"Motivation letter" widget!
   - [EXPECTS: EMAIL]: Fill {email}.
   - [EXPECTS: PHONE]: Note that a `Country` / `Phone country code` combobox/select marked `[PHONE_COUNTRY_PREFIX]` right next to/above `Phone*` is the **phone number prefix**{f' (e.g., `{phone_country_label}`)' if phone_country_label else ''}, NOT a separate mailing address country! Whenever `[PHONE_COUNTRY_PREFIX]` or `[PHONE_LOCAL_ONLY]` is present, select the candidate's matching phone country prefix{f' (`{phone_country_label}`)' if phone_country_label else ''} in `[PHONE_COUNTRY_PREFIX]` FIRST (if not yet filled) and enter ONLY `{phone_digits}` (local digits WITHOUT `+`/country code!) into the main phone field — NEVER repeat the country code (e.g. `+84`) inside the main phone field when a separate country code field exists! Use full `{phone}` ONLY when there is NO separate country code field. Once `[PHONE_COUNTRY_PREFIX]` is `[FILLED: ...]` or `[VISION_CONFIRMED: ...]`, DO NOT re-select or touch it again!
   - DATE & FORMATTED INPUTS (CRITICAL): Use the candidate's EXACT Date of Birth from QUICK CONTACT REFERENCE / Q&A (never invent a date when Date of Birth is provided!). ALWAYS inspect `placeholder='...'`, `pattern='...'`, `hint='...'`, and any validation `[ERROR: ...]` on date/masked fields and convert the date to match the EXACT format mask (order, separator, and year digit count!):
     * `dd/mm/yy` or `DD/MM/YY` -> **2-digit year** (e.g. `05/03/90`, NEVER 4-digit `05/03/1990`!).
     * `dd/mm/yyyy` or `DD/MM/YYYY` -> 4-digit year (e.g. `05/03/1990`).
     * `mm/dd/yy` -> `03/05/90`; `mm/dd/yyyy` -> `03/05/1990`; `yyyy-mm-dd` or `<input type='date'>` -> `1990-03-05`.
     * Never ignore a `yy` vs `yyyy` distinction or separator (`/` vs `-` vs `.`)! If a field has an error mentioning a required format (e.g. `The date must have this format: DD/MM/YY`), immediately rewrite the value in that exact format.
8. CONSENT CHECKBOXES: Check affirmative consent/privacy checkboxes; leave optional newsletter/marketing checkboxes unchecked.
9. AVOID LOOPS & PROCEED TO SUBMIT:
   - If fields are marked `[FILLED: ...]`, `[CHECKED]`, or `[VISION_CONFIRMED: ...]`, DO NOT re-fill or re-select them! Only touch them if there is an active `[ERROR: ...]` or Vision explicitly reported `НЕ ПОДТВЕРЖДЕНО` on the previous step!
   - Do NOT invent or scroll looking for Q&A questions (e.g. test readiness, salary, relocation) that are not present in INTERACTIVE ELEMENTS. Only answer questions that actually appear on the form.
   - If clicking a button to open the form or go to the next step (Next / Continue / Далее / Weiter / Dalej / Suivant), set `"is_advancing": true` and `"is_final_submit": false`.
   - When all required fields are filled and the final Submit button (Submit / Send / Отправить / Absenden / Wyślij / Envoyer) is visible and NOT `[DISABLED]`, click it IMMEDIATELY and set `"is_advancing": true` and `"is_final_submit": true`!
   - CRITICAL: Set `"is_final_submit": true` ONLY when `element_id` IS the final Submit button itself — NEVER set `"is_final_submit": true` when clicking a Yes/No option button, radio, checkbox, or field!
   - If the Submit button is marked `[DISABLED]`, do NOT click it — inspect which required field, autocomplete dropdown selection, file upload, or consent checkbox is still incomplete/unselected and fix it first!
10. SCREENING QUESTIONS & FORM VALUES:
   - ALWAYS read the FULL `[RADIO GROUP '...']` / `[CHECKBOX GROUP '...']` question and consult CANDIDATE DOSSIER & VERIFIED Q&A KNOWLEDGE BASE above before selecting Yes/No!
   - VISA & WORK AUTHORIZATION: Do NOT confuse "legally authorized to work in <country>" (usually `No` for US/EU local jobs unless candidate holds citizenship/permit there) with "require visa sponsorship" (`Yes` when candidate requires visa sponsorship for local/relocation employment — check `Visa Sponsorship Required` in Candidate Info!).
   - RELATIVES / PRIOR EMPLOYMENT / CONFLICT OF INTEREST (e.g., "Do you have any relatives currently working for <Company>?", "Have you previously worked for <Company>?"): Answer `No` unless explicitly listed in the candidate's dossier/work history.
   - APPLICATION / INTERVIEW POLICIES (e.g., agreeing not to use AI during live real-time interviews, code of conduct, data privacy acknowledgment): Answer `Yes` / confirm agreement so the application can proceed.
   - For radio buttons (`type='radio'` / `role='radio'`), pass `"value": "true"` (or the option text) with `"action": "check"` on the EXACT chosen option's `element_id` (`... : Yes` OR `... : No`).

Respond strictly in valid JSON:
{{
  "thought": "<concise reflection on trajectory and reasoning for this step>",
  "action": "batch_fill" | "click" | "fill" | "upload" | "select" | "check" | "scroll" | "back" | "refresh" | "confirm_submitted" | "wait" | "skip_auth" | "abort",
  "requires_auth_or_registration": false | true,
  "element_id": <int or null>,
  "value": "<text to fill, option to select, direction to scroll, or empty>",
  "fields": [
    {{"element_id": <int>, "value": "<val>", "action": "fill" | "upload" | "check" | "select"}}
  ],
  "direction": "down" | "bottom" | "up" | "top",
  "scope": "auto" | "page" | "dropdown" | "element" | "container" (optional, for scroll actions),
  "is_advancing": false | true,
  "is_final_submit": false | true
}}"""
        _system_prompt_cache[cache_key] = form_sys
        return form_sys

    overlay_checked_origins: Set[str] = set()

    for step in range(1, max_steps + 1):
        if streamer:
            try:
                streamer.process_interactions(active_page)
            except Exception:
                pass

        def _handle_extra_tabs_before_step() -> Optional[Tuple[bool, str]]:
            nonlocal last_url
            if not (active_page.context and len(active_page.context.pages) > len(caller_pages)):
                return None
            can_adopt = (prev_has_form_inputs is False) or (last_action in ("click", "advancing_click"))
            if can_adopt:
                res_ad = _adopt_new_tab_if_opened(caller_pages | {active_page}, wait_appear_ms=0)
                if res_ad == "max":
                    return False, "Новая вкладка требует мессенджер MAX, который недоступен у соискателя."
                if res_ad == "adopted":
                    last_url = active_page.url
                    wait_for_page_hydration(active_page, timeout_sec=8)
                    handoff_res = _check_and_handoff_url(active_page.url, allow_cross_domain=True)
                    if handoff_res is not None:
                        return handoff_res
                    return None
            for extra_p in list(active_page.context.pages):
                if extra_p != active_page and extra_p not in caller_pages and not extra_p.is_closed():
                    try:
                        extra_p.close()
                    except Exception:
                        pass
            return None

        tab_early_res = _handle_extra_tabs_before_step()
        if tab_early_res is not None:
            return tab_early_res

        wait_for_page_hydration(active_page, timeout_sec=8)

        tab_post_hyd_res = _handle_extra_tabs_before_step()
        if tab_post_hyd_res is not None:
            return tab_post_hyd_res

        if step == 1 and not last_action and (active_page.url or "").strip().lower().startswith(("http://", "https://")):
            entry_url = (active_page.url or "").strip()

        top_handoff_res = _check_and_handoff_url(
            active_page.url,
            allow_cross_domain=(step > 1 and last_action in ("click", "advancing_click")),
        )
        if top_handoff_res is not None:
            return top_handoff_res

        cur_overlay_origin = ""
        try:
            cur_overlay_origin = (urlparse(active_page.url or "").netloc or "").lower()
        except Exception:
            cur_overlay_origin = ""
        should_check_overlay = (step == 1) or (bool(cur_overlay_origin) and cur_overlay_origin not in overlay_checked_origins)
        if should_check_overlay:
            if cur_overlay_origin:
                overlay_checked_origins.add(cur_overlay_origin)
            _overlay_probe_js = """() => {
                    const els = Array.from(document.querySelectorAll(
                        'dialog[open], [role="dialog"], [aria-modal="true"], ' +
                        '[class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i], ' +
                        '[id*="onetrust" i], [class*="onetrust" i], ' +
                        '[class*="modal" i], [class*="overlay" i], [class*="banner" i]'
                    ));
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width >= 120 && r.height >= 40) {
                            const s = window.getComputedStyle(el);
                            if (s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.1) {
                                if (s.position === 'fixed' || s.position === 'sticky' || el.matches('dialog[open], [role="dialog"], [aria-modal="true"]')) {
                                    return true;
                                }
                            }
                        }
                    }
                    return false;
                }"""
            has_potential_overlay = False
            try:
                has_potential_overlay = bool(active_page.evaluate(_overlay_probe_js))
            except Exception:
                has_potential_overlay = True
            if has_potential_overlay:
                # Быстрое структурное закрытие стандартных cookie-баннеров (OneTrust/Cookiebot/Didomi)
                # до вызова Vision — закрывает свежий баннер при переходе на новый поддомен (например external.emiratesgroupcareers.com).
                try:
                    from ats.ats_handler import dismiss_cookie_banners
                    dismiss_cookie_banners(active_page)
                    active_page.wait_for_timeout(300)
                    has_potential_overlay = bool(active_page.evaluate(_overlay_probe_js))
                except Exception:
                    pass
            if has_potential_overlay:
                print("[Universal Agent] Обнаружен потенциальный оверлей/баннер — проверяем через Vision...")
                update_stream(action="Проверка и закрытие оверлеев / cookie-баннеров...", url=active_page.url, page=active_page)
                unblocked, unblock_msg = diagnose_and_unblock_overlay(active_page, client, vision_model)
                if unblocked:
                    print(f"[Universal Agent] {unblock_msg}")
                    record_step(
                        step, "Dismissed blocking overlay/cookie banner via Vision",
                        "VISION_UNBLOCK", unblock_msg, unblock_msg,
                        action_type="overlay_unblock", url_before=active_page.url, url_after=active_page.url,
                        step_success=True,
                    )
                    latest_vision_observation = ""
                    active_page.wait_for_timeout(1000)
                elif unblock_msg and unblock_msg.startswith("[MANDATORY_LOGIN]"):
                    latest_vision_observation = unblock_msg

        elements, frame_map, alerts, scroll_info = [], {}, [], {}
        active_modal_scoped = False
        has_form_inputs = False
        cur_errors_count = 0

        def _refresh_dom_state():
            nonlocal elements, frame_map, alerts, scroll_info, active_modal_scoped, has_form_inputs, cur_errors_count
            elements, frame_map, alerts, scroll_info = extract_semantic_state(active_page)
            active_modal_scoped = False
            if scroll_info.get("activeModalIsStrict") and scroll_info.get("activeModalHasForm"):
                include_child_frames = bool(scroll_info.get("activeModalHasIframe"))
                modal_only = [
                    e for e in elements
                    if e.get("inActiveModal") or e.get("inFloatingPortal") or (include_child_frames and e.get("inChildFrame"))
                ]
                if modal_only:
                    elements = modal_only
                    active_modal_scoped = True
            has_form_inputs = any(
                (e.get("tag") or "").lower() in ("input", "textarea", "select", "combobox")
                or e.get("isCombobox")
                or (e.get("type") or "").lower() in ("file", "checkbox", "radio", "email", "tel", "text", "url")
                or (e.get("role") or "").lower() in ("checkbox", "radio", "switch", "radiogroup")
                for e in elements
            )
            cur_errors_count = sum(1 for e in elements if e.get("error"))

        _refresh_dom_state()
        if len(elements) == 0:
            active_page.wait_for_timeout(3500)
            _refresh_dom_state()
        elif len(elements) <= 5:
            try:
                _quick_body_len = int(active_page.evaluate("() => ((document.body && document.body.innerText) || '').trim().length") or 0)
            except Exception:
                _quick_body_len = 0
            if _quick_body_len < 300:
                active_page.wait_for_timeout(3500)
                _refresh_dom_state()

        captcha_solved_this_step = False
        captcha_deferred_for_form = False
        has_captcha, cap_reason = is_any_captcha_on_page(active_page)
        if has_captcha:
            is_blocking_challenge, _ = is_text_image_captcha_active(active_page)
            is_blocking_img, _ = is_interactive_image_captcha_active(active_page)
            has_unfilled_required = any(
                (e.get("required") and not e.get("value") and not e.get("checked")) or e.get("error")
                for e in elements
            )
            has_empty_text_field = any(
                not e.get("value")
                and not e.get("disabled")
                and (
                    (e.get("tag") or "").lower() in ("textarea", "select")
                    or (
                        (e.get("tag") or "").lower() == "input"
                        and (e.get("type") or "").lower() in ("text", "email", "tel", "url", "password", "search", "file")
                    )
                    or (e.get("role") or "").lower() in ("textbox", "searchbox", "combobox")
                )
                for e in elements
            )
            has_submit_button = any(
                (
                    (e.get("type") or "").lower() == "submit"
                    or (
                        (e.get("tag") or "").lower() == "button"
                        and (e.get("type") or "").lower() not in ("reset", "file")
                        and not e.get("isOptionButton")
                        and not e.get("isCombobox")
                        and not e.get("inNavOrFooter")
                    )
                )
                for e in elements
            )
            if not (is_blocking_challenge or is_blocking_img) and has_form_inputs and (
                has_unfilled_required or (has_empty_text_field and has_submit_button)
            ):
                captcha_deferred_for_form = True
                print(f"[Universal Agent] Капча в форме ({cap_reason}) — решим автоматически перед Submit, сначала заполняем поля")
            else:
                print(f"[Universal Agent] Обнаружена реальная капча: {cap_reason}")
                try:
                    cap_ok = check_and_solve_captcha(active_page, f"Universal Agent Step {step}")
                    if cap_ok:
                        still_cap, _ = is_any_captcha_on_page(active_page)
                        if not still_cap:
                            captcha_solved_this_step = True
                            try:
                                active_page.wait_for_timeout(350)
                            except Exception:
                                pass
                            _refresh_dom_state()
                except Exception as e_c:
                    print(f"[Universal Agent] Ошибка модуля капчи: {e_c}")
        if pending_step_event is not None:
            pending_step_event["url_after"] = active_page.url
            pending_step_event["has_form_after"] = has_form_inputs
            pending_step_event["errors_after"] = cur_errors_count
            pending_step_event["is_progress"] = _compute_step_progress(pending_step_event, visited_urls=visited_urls)
            if (
                last_action == "advancing_click"
                and not pending_step_event["is_progress"]
                and has_form_inputs
                and active_page.url == pending_step_event.get("url_before")
                and vision_confirmed_fields
            ):
                vision_confirmed_fields.clear()
                vision_confirmed_meta.clear()
            if active_page.url:
                visited_urls.add(active_page.url)
            pending_step_event = None

        should_check_proof = (
            step > 1 and (
                (last_action == "submit" and active_page.url != last_url) or
                (has_interacted_with_form and last_action == "advancing_click" and not has_form_inputs) or
                (has_interacted_with_form and active_page.url != last_url and not has_form_inputs) or
                (has_interacted_with_form and prev_has_form_inputs is True and not has_form_inputs) or
                (step == max_steps and last_action in ("submit", "advancing_click"))
            )
        )
        if should_check_proof:
            is_confirmed, proof_quote, audit_reason = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
            if is_confirmed and proof_quote.lower() != "none":
                if trajectory_history:
                    trajectory_history[-1]["confirmed_submission"] = True
                    trajectory_history[-1]["is_progress"] = True
                _finalize_playbook_learning(
                    client=client, model_name=model_name,
                    entry_url=entry_url, final_url=active_page.url,
                    trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                    is_confirmed=True, dry_run=dry_run, steps_taken=step - 1,
                )
                print(f"[Universal Agent] Отправка подтверждена: '{proof_quote}'")
                return True, f"Отклик успешно отправлен и подтвержден доказательством: {proof_quote}"
            elif audit_reason and audit_reason.strip() and audit_reason.strip().lower() != "none":
                if last_action == "submit" or not has_form_inputs:
                    latest_vision_observation = audit_reason.strip()

        prev_has_form_inputs = has_form_inputs

        cur_url_norm = (active_page.url or "").split("#")[0].rstrip("/")
        if (
            enforce_discovered_vacancy_fit
            and not any_form_filled
            and step > 1
            and cur_url_norm
            and cur_url_norm not in checked_discovered_urls
        ):
            checked_discovered_urls.add(cur_url_norm)
            try:
                disc_title = active_page.title() or ""
            except Exception:
                disc_title = ""
            disc_h1, _ = _extract_visible_text_and_h1_deep(active_page)
            try:
                disc_body = (active_page.inner_text("body") or "")[:6000]
            except Exception:
                disc_body = ""
            if len(disc_body.strip()) >= 400:
                fit_res = check_discovered_vacancy_fit(
                    client=client,
                    model_name=model_name,
                    page_url=active_page.url,
                    page_title=disc_title,
                    page_h1=disc_h1,
                    page_text=disc_body,
                    candidate_cfg=candidate_cfg,
                    expected_title=vacancy_title,
                    expected_company=company,
                    min_fit_score=eff_min_fit_score,
                )
                if fit_res.get("checked") and not fit_res.get("is_error"):
                    found_score = int(fit_res.get("fit_score") or 0)
                    found_verdict = fit_res.get("verdict") or ""
                    found_title = fit_res.get("title") or vacancy_title
                    if fit_res.get("should_skip"):
                        skip_msg = (
                            f"Найденная на портале вакансия '{found_title}' не подходит по критериям "
                            f"({found_score}/10, порог {eff_min_fit_score}): {found_verdict}"
                        )
                        print(f"[Universal Agent] {skip_msg}")
                        update_stream(action=f"Вакансия не прошла проверку ({found_score}/10, порог {eff_min_fit_score})", url=active_page.url, page=active_page)
                        if isinstance(outcome_meta, dict):
                            outcome_meta["status"] = "skipped_low_score"
                            outcome_meta["score"] = found_score
                            outcome_meta["verdict"] = found_verdict
                            outcome_meta["title"] = found_title
                            outcome_meta["reason"] = skip_msg
                            outcome_meta["final_url"] = active_page.url
                        return False, skip_msg
                    print(f"[Universal Agent] Найденная вакансия проверена ({found_score}/10, порог {eff_min_fit_score}): {found_verdict[:120]}")
                    if found_title:
                        vacancy_title = found_title
                    found_lang = fit_res.get("language")
                    if found_lang in ("ru", "en") and found_lang != effective_lang:
                        effective_lang = found_lang
                        is_ru = (effective_lang == "ru")
                        pdf_path = cfg.get("cv_files", {}).get(effective_lang, pdf_path)
                        if fit_res.get("cover_letter"):
                            cover_letter = fit_res["cover_letter"]
                    cover_letter = ensure_vacancy_in_cover_letter(cover_letter, vacancy_title, lang=effective_lang)

        cur_y = scroll_info.get("scrollY", 0)
        win_h = scroll_info.get("viewportHeight", 800)
        doc_h = scroll_info.get("scrollHeight", 800)
        scroll_pct = int((cur_y / max(doc_h - win_h, 1)) * 100) if doc_h > win_h else 100
        has_content_below = (doc_h > win_h + 200) and ((cur_y + win_h) < (doc_h - 100))
        scroll_guidance = (
            f"INTERACTIVE ELEMENTS already includes ALL elements from the entire page (0..{doc_h}px, including [y=...px] items below the fold). "
            f"Do NOT scroll just to inspect elements—act directly on INTERACTIVE ELEMENTS! Only scroll down if you specifically need to trigger lazy-loading."
            if has_content_below else
            "Page is ALREADY AT THE BOTTOM (100% of page content is revealed). Do NOT use action 'scroll' down/bottom! All form fields and buttons are already in INTERACTIVE ELEMENTS."
        )

        if len(elements) <= 3 and not latest_vision_observation and not should_check_proof and step > 1 and last_action in ("submit", "advancing_click"):
            _, _, audit_reason = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
            if audit_reason and audit_reason.strip() and audit_reason.strip().lower() != "none":
                latest_vision_observation = audit_reason.strip()

        for e in elements:
            e_sig = build_element_signature(e)
            if not e.get("options") and cached_dropdown_options.get(e_sig):
                e["options"] = cached_dropdown_options[e_sig]
            if e.get("maxLength") and e.get("value") and len(str(e["value"])) > int(e["maxLength"]):
                vision_confirmed_fields.pop(e_sig, None)
                vision_confirmed_meta.pop(e_sig, None)
                if not e.get("error"):
                    e["error"] = f"Exceeds max length ({len(str(e['value']))}/{e['maxLength']} chars)"
            conf_val = vision_confirmed_fields.get(e_sig) or (
                vision_confirmed_fields.get("__phone_prefix__") if e.get("isPhonePrefix") else None
            )
            if conf_val:
                if e.get("error"):
                    vision_confirmed_fields.pop(e_sig, None)
                    vision_confirmed_meta.pop(e_sig, None)
                    if e.get("isPhonePrefix"):
                        vision_confirmed_fields.pop("__phone_prefix__", None)
                else:
                    e["visionConfirmed"] = conf_val

        error_items = [e for e in elements if e.get("error")]
        submit_candidates = [
            e for e in elements
            if (e.get("type") or "").lower() == "submit"
            or (
                (e.get("tag") or "").lower() == "button"
                and (e.get("type") or "").lower() not in ("reset", "file")
                and not e.get("isOptionButton")
                and not e.get("isCombobox")
                and not e.get("inNavOrFooter")
            )
        ]
        submit_candidates.sort(key=lambda b: (0 if (b.get("type") or "").lower() == "submit" else 1, b.get("id", 0)))
        enabled_submit_candidates = [b for b in submit_candidates if not b.get("disabled")]
        submit_btn_status_str = (
            ", ".join(
                f"[{b['id']}] '{(b.get('label') or b.get('text') or '')[:40]}' -> "
                + ("DISABLED" if b.get("disabled") else "ENABLED (clickable now!)")
                for b in submit_candidates[:4]
            )
            if submit_candidates
            else "None detected"
        )

        formatted_elements = format_elements_for_llm(
            elements,
            open_dropdown=scroll_info.get("openDropdown"),
            checkbox_group_states=checkbox_group_states,
        )
        unfilled_req_sorted: List[dict] = []
        seen_top_gkeys: Set[str] = set()
        for e in sorted(elements, key=lambda item: (item.get("y") if item.get("y") is not None else 999999, item.get("id", 0))):
            if e.get("disabled"):
                continue
            gk = e.get("groupKey") or ""
            if gk:
                if gk in seen_top_gkeys:
                    continue
                if e.get("groupRequired") and not e.get("groupHasSelection"):
                    seen_top_gkeys.add(gk)
                    unfilled_req_sorted.append(e)
            else:
                is_t = (e.get("type") or "").lower() in ("checkbox", "radio") or (e.get("role") or "").lower() in ("checkbox", "radio", "switch")
                is_missing = (
                    (e.get("required") and not (e.get("checked") if is_t else e.get("value")) and not e.get("visionConfirmed"))
                    or bool(e.get("error"))
                )
                if is_missing:
                    unfilled_req_sorted.append(e)
        topmost_req_str = (
            ", ".join(
                f"[{e['id']}] '{(e.get('groupLabel') or e.get('label') or '')[:42]}' (y={e.get('y')}px)"
                for e in unfilled_req_sorted[:8]
            )
            + (f" (+{len(unfilled_req_sorted) - 8} more)" if len(unfilled_req_sorted) > 8 else "")
            if unfilled_req_sorted
            else "None"
        )
        valid_id_sample = [e["id"] for e in elements]
        valid_id_hint = (
            f"{valid_id_sample[0]}..{valid_id_sample[-1]} ({len(valid_id_sample)} elements; ALWAYS read current [id] from INTERACTIVE ELEMENTS below — never reuse IDs from previous steps)"
            if valid_id_sample
            else "none"
        )

        vision_feedback_lines: List[str] = []
        for e in elements:
            e_sig = build_element_signature(e)
            conf_val = vision_confirmed_fields.get(e_sig) or (
                vision_confirmed_fields.get("__phone_prefix__") if e.get("isPhonePrefix") else None
            )
            e_lbl = (e.get("groupLabel") or e.get("label") or e.get("text") or "")[:40]
            if conf_val:
                vision_feedback_lines.append(
                    f"CONFIRMED [{e['id']}] '{e_lbl}' = {str(conf_val)[:60]} — already verified by the vision model, do NOT re-fill this field"
                )
            elif e_sig in vision_unconfirmed_sigs:
                v_note_fb = vision_unconfirmed_notes.get(e_sig) or ""
                note_part = f" (Vision note: '{v_note_fb}')" if v_note_fb else ""
                vision_feedback_lines.append(
                    f"NOT CONFIRMED [{e['id']}] '{e_lbl}'{note_part} — the vision model could not verify the value; re-check it on screen and fix it with a different strategy or format if needed"
                )
        for gk, g_state in checkbox_group_states.items():
            if str(g_state.get("status") or "").lower().strip() != "in_progress":
                continue
            g_q = str(g_state.get("question") or gk)[:60]
            g_miss = ", ".join(g_state.get("missing") or [])
            vision_feedback_lines.append(
                f"CHECKBOX GROUP '{g_q}' — still select the matching options: {g_miss}"
                if g_miss
                else f"CHECKBOX GROUP '{g_q}' — verify the remaining matching options are selected"
            )
        if vision_form_scan:
            scan_unfilled = vision_form_scan.get("unfilled_fields") or []
            scan_buttons = vision_form_scan.get("visible_buttons") or []
            scan_observations = vision_form_scan.get("observations") or []
            if scan_unfilled:
                vision_feedback_lines.append(
                    f"VISION FORM SCAN — fields that are EMPTY on screen right now (match them by label in INTERACTIVE ELEMENTS and fill BEFORE Submit): {', '.join(scan_unfilled[:6])}"
                )
            if scan_buttons:
                vision_feedback_lines.append(
                    f"VISION FORM SCAN — action buttons visible on screen: {', '.join(scan_buttons[:5])}"
                )
            for obs_line in scan_observations[:3]:
                vision_feedback_lines.append(f"VISION FORM SCAN — observation: {obs_line}")
        vision_checkpoint_feedback = "\n".join(vision_feedback_lines[:12])
        vision_feedback_section = (
            "VISION CHECKPOINT FEEDBACK (verified by the vision model after your last action chain — plan the next actions accordingly; "
            "remaining unfilled required fields are listed in PAGE CONTEXT above):\n"
            f"{vision_checkpoint_feedback}\n"
        ) if vision_checkpoint_feedback else ""
        print(f"\n [Universal Agent] Шаг {step} | URL: {active_page.url[:80]} | Элементов: {len(elements)} | Скролл: {cur_y}/{doc_h}px ({scroll_pct}%)")
        update_stream(action=f"Шаг {step}/{max_steps}: анализ формы ({len(elements)} эл.)...", url=active_page.url, page=active_page)

        stagnation_streak = 0
        for prev_ev in reversed(trajectory_history):
            if prev_ev.get("is_progress"):
                break
            stagnation_streak += 1

        ready_to_submit_notice = ""
        if stagnation_streak >= 2 and stagnation_streak % 2 == 0:
            already_tried_advancing_without_progress = any(
                ev.get("action_type") in ("click", "submit") and not ev.get("is_progress")
                for ev in trajectory_history[-stagnation_streak:]
            )
            if (
                not unfilled_req_sorted
                and not error_items
                and enabled_submit_candidates
                and not last_submit_rejected
                and not already_tried_advancing_without_progress
            ):
                ready_btn = enabled_submit_candidates[0]
                ready_lbl = (ready_btn.get("label") or ready_btn.get("text") or "Submit")[:45]
                ready_to_submit_notice = (
                    f"ALL REQUIRED FIELDS FILLED & SUBMIT BUTTON ENABLED: "
                    f"Click [{ready_btn['id']}] '{ready_lbl}' IMMEDIATELY with \"is_advancing\": true, \"is_final_submit\": true!\n"
                )
            else:
                try:
                    focus_el = (
                        next(
                            (
                                e for e in elements
                                if e.get("error")
                                or (e.get("required") and not e.get("value") and not e.get("checked"))
                                or (e.get("groupRequired") and not e.get("groupHasSelection"))
                            ),
                            None,
                        )
                        or next(
                            (e for e in elements if (e.get("type") or "").lower() == "submit"),
                            None,
                        )
                        or next(
                            (
                                e for e in reversed(elements)
                                if (e.get("tag") or "").lower() == "button"
                                and not e.get("isOptionButton")
                                and not e.get("inNavOrFooter")
                            ),
                            None,
                        )
                    )
                    if focus_el and focus_el.get("id") in frame_map:
                        frame_map[focus_el["id"]].locator(f'[data-agent-id="{focus_el["id"]}"]').first.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                recent_summary = "\n".join(
                    f"Step {ev.get('step')}: {ev.get('action')} -> {ev.get('result')}"
                    for ev in trajectory_history[-stagnation_streak:]
                )
                filled_dom_cnt = sum(1 for e in elements if e.get("value") or e.get("checked") or e.get("visionConfirmed"))
                err_summary_str = ", ".join(
                    f"[{e['id']}] {e.get('error')}" for e in error_items[:4]
                ) or "None"
                dom_state_summary = (
                    f"Filled/checked elements in DOM: {filled_dom_cnt}/{len(elements)} | "
                    f"Unfilled required fields: {topmost_req_str} | "
                    f"Errors: {err_summary_str} | "
                    f"Submit buttons: {submit_btn_status_str}"
                    + (" | CAPTCHA solved on this step" if captcha_solved_this_step else "")
                    + (" | CAPTCHA present — deferred until Submit (fill fields first)" if captcha_deferred_for_form else "")
                )
                vis_advice = advise_stuck_agent_visually(
                    active_page,
                    client,
                    vision_model=vision_model,
                    failed_context=recent_summary,
                    dom_state_summary=dom_state_summary,
                )
                if vis_advice:
                    latest_vision_observation = (
                        f"Visual Advisor: {vis_advice} | {latest_vision_observation}"
                        if latest_vision_observation and not latest_vision_observation.startswith("Visual Advisor:")
                        else f"Visual Advisor: {vis_advice}"
                    )

        error_notice = ""
        if ready_to_submit_notice:
            error_notice += ready_to_submit_notice
        if captcha_solved_this_step and enabled_submit_candidates and not unfilled_req_sorted and not error_items:
            ready_btn = enabled_submit_candidates[0]
            ready_lbl = (ready_btn.get("label") or ready_btn.get("text") or "Submit")[:45]
            error_notice += (
                f"CAPTCHA CHECKBOX SOLVED ON THIS STEP & SUBMIT IS ENABLED: "
                f"Click [{ready_btn['id']}] '{ready_lbl}' IMMEDIATELY with \"is_advancing\": true, \"is_final_submit\": true!\n"
            )
        if error_items:
            err_descs = [f"- Element [{e['id']}] '{e.get('label')}': {e.get('error')}" for e in error_items[:5]]
            error_notice += "CRITICAL FORM VALIDATION ERRORS THAT MUST BE RESOLVED:\n" + "\n".join(err_descs) + "\n"
        if last_submit_diff_texts and active_page.url == last_url and has_form_inputs:
            diff_preview = "\n".join(f"  * {t[:220]}" for t in last_submit_diff_texts[:5])
            error_notice += (
                "NEWLY APPEARED PAGE MESSAGE AFTER LAST SUBMIT (HIGHEST PRIORITY — READ THIS FIRST!):\n"
                f"{diff_preview}\n"
            )
        if last_submit_net_errors and active_page.url == last_url and has_form_inputs:
            net_preview = "\n".join(f"  * {e[:220]}" for e in last_submit_net_errors[:5])
            error_notice += (
                "POST-SUBMIT NETWORK / CONSOLE ERRORS DETECTED AFTER LAST SUBMIT:\n"
                f"{net_preview}\n"
            )
        if last_submit_rejected and active_page.url == last_url and has_form_inputs:
            if last_submit_had_validation_errors or unfilled_req_sorted or error_items:
                error_notice += (
                    "PREVIOUS SUBMIT WAS REJECTED BY THE SITE — DO NOT click Submit again until you fill or fix the missing/invalid fields! "
                    "Check Topmost Unfilled Required Fields, [RADIO GROUP] / [CHECKBOX GROUP] tags, and Vision Feedback below.\n"
                )
            else:
                error_notice += (
                    "PREVIOUS SUBMIT CLICK DID NOT ADVANCE THE FORM (no missing required fields or DOM validation errors found). "
                    "Click the Submit button again to automatically switch to an alternative submit strategy (JS click / mouse dispatch / form.requestSubmit).\n"
                )
        if latest_vision_observation and (stagnation_streak >= 1 or last_submit_rejected or last_action == "submit"):
            error_notice += f"VISION FEEDBACK (ACT ON THIS NOW):\n{latest_vision_observation}\n"
        if last_action == "noop_scroll":
            error_notice += "CRITICAL: Previous SCROLL did nothing because the page cannot scroll further in that direction. DO NOT return action 'scroll'! Click the Submit button or interact with visible fields.\n"
        if stagnation_streak >= 2:
            last_failed_acts = [f"Step {ev.get('step')}: {ev.get('action')} -> {ev.get('result')}" for ev in trajectory_history[-min(stagnation_streak, 3):]]
            error_notice += (
                f"STAGNATION ALERT ({stagnation_streak} consecutive steps with NO progress):\n"
                + "\n".join(f"  * {line}" for line in last_failed_acts)
                + "\nDO NOT repeat the exact same failing action! Change strategy: use direct action 'check' / 'click' / 'select' with exact 'element_id', press Escape if an unwanted dropdown is open, or act directly on Vision Feedback above.\n"
            )

        if trajectory_history:
            traj_blocks = []
            for entry in trajectory_history:
                block_lines = [f"- Step {entry['step']}:"]
                if entry.get("thought"):
                    block_lines.append(f"  Thought: {entry['thought']}")
                block_lines.append(f"  Action: {entry.get('action')} -> Result: {entry.get('result')}")
                if entry.get("vision"):
                    block_lines.append(f"  Vision Observation: {entry.get('vision')}")
                traj_blocks.append("\n".join(block_lines))
            formatted_trajectory = "\n".join(traj_blocks)
        else:
            formatted_trajectory = "None (initial step)"

        try:
            page_title_str = active_page.title()
        except Exception:
            page_title_str = ""
        page_h1_str, page_text_snippet = _extract_visible_text_and_h1_deep(active_page)

        current_playbook_rec = _get_playbook_for_url(active_page.url)
        playbook_context = format_ats_playbook_for_prompt(current_playbook_rec, max_chars=2200)
        telemetry_context = db.format_action_telemetry_for_prompt(active_page.url)

        has_file_upload = any(
            (e.get("type") or "").lower() == "file" or e.get("expects") == "RESUME_FILE"
            for e in elements
        )
        form_inputs_status = (
            "PRESENT (fill all required form fields — or if this is a multi-vacancy portal listing a specific matching role, open that vacancy first)"
            if has_form_inputs else
            "NONE (click the Apply button/link for the matching vacancy — or if no Apply button/form exists, click a direct recruiter contact link like mailto: or t.me/)"
        )

        # Разделяем фазу навигации (нет реальных полей формы — компактный system-промпт без 17KB Q&A) и фазу
        # заполнения формы (100% статический system-префикс для KV Prefix Cache в llama.cpp/oMLX).
        has_real_form_controls = any(
            (e.get("tag") or "").lower() in ("input", "textarea", "select")
            or e.get("contenteditable")
            or (e.get("role") or "").lower() in ("checkbox", "radio", "switch", "radiogroup", "textbox")
            for e in elements
        )
        combobox_count = sum(1 for e in elements if e.get("isCombobox"))
        is_nav_phase = (not has_form_inputs) or (not has_real_form_controls and combobox_count <= 1)
        sys_prompt = _get_navigation_system_prompt() if is_nav_phase else _get_form_system_prompt()

        user_prompt = f"""PAGE CONTEXT:
- Title: "{page_title_str}"
- Main Heading (H1): "{page_h1_str or 'None'}"
- URL: "{active_page.url}"
- Active Modal Dialog: {"OPEN (showing ONLY modal form elements below — background page elements hidden)" if active_modal_scoped else "None"}
- Form Inputs on Page: {form_inputs_status}
- File Upload Field in DOM: {"PRESENT ([EXPECTS: RESUME_FILE])" if has_file_upload else "NONE (do NOT use action 'upload' — pass resume URL instead if asked for links/CV)"}
- Agent Turn: {step} of {max_steps} max allowable turns (internal turn counter, not the website's step count)
- Page Height: {doc_h}px, Viewport: {win_h}px
- Scroll Position: {cur_y}px / {doc_h}px ({scroll_pct}% scrolled)
- Scroll Guidance: {scroll_guidance}
- Topmost Unfilled Required Fields (MUST FILL TOP-TO-BOTTOM BEFORE LOWER FIELDS): {topmost_req_str}
- Submit / Primary Action Button Status: {submit_btn_status_str}
{f"- Captcha Status: SOLVED on this step (checkbox verified — check if Submit is now ENABLED!){chr(10)}" if captcha_solved_this_step else ""}{f"- Captcha Status: PRESENT ({cap_reason}) — DO NOT click the captcha / 'I am not a robot' checkbox yourself! Fill ALL required fields top-to-bottom first; the agent solves the captcha automatically right before you click Submit.{chr(10)}" if captcha_deferred_for_form else ""}- Current Element IDs in DOM: {valid_id_hint}
- Page Alerts / Notices: {alerts if alerts else 'None'}
- Visible Page Text Excerpt: "{page_text_snippet or 'None'}"
- Latest Vision Observation: {latest_vision_observation if latest_vision_observation else 'None'}

{vision_feedback_section}
LEARNED SITE PLAYBOOK (EXPERIENCE FROM PREVIOUS RUNS ON THIS SITE/ATS):
{playbook_context}

LEARNED ACTION STRATEGY TELEMETRY (WHAT WORKED / FAILED ON THIS ATS):
{telemetry_context}

EXECUTION TRAJECTORY (ALL PREVIOUS STEPS LOG):
{formatted_trajectory}

{error_notice}
INTERACTIVE ELEMENTS:
{formatted_elements}
"""

        # Точечное управление reasoning_effort с сохранением KV-кэша:
        # - В фазе навигации: 'none' на простых страницах (<=12 элементов без сбоев), 'low' на каталогах / при сбоях.
        # - В фазе формы: 'none' на чистых формах; эскалация в 'low' при наличии radio/checkbox-групп,
        #   ошибок валидации, Vision unconfirmed, отклонённого Submit или stagnation (и далее держим 'low'
        #   монотонно до конца формы, чтобы смена reasoning_effort не сбрасывала KV-кэш).
        if is_nav_phase:
            use_reasoning = bool(
                len(elements) > 12
                or stagnation_streak >= 1
                or last_action == "retry"
                or bool(error_items)
            )
        else:
            has_choice_groups = any(bool(e.get("groupKey")) for e in elements)
            # На Qwen4 GGUF reasoning_effort='low' включает полный неограниченный thinking (+150-240с/шаг
            # и сброс KV-кэша), поэтому эскалируем только на сложных radio/checkbox-группах или при
            # реальном застревании (stagnation_streak >= 2). Одиночные ошибки валидации модель быстро
            # исправляет на 'none' с живым KV-кэшем (~10-15с).
            if has_choice_groups or stagnation_streak >= 2:
                form_reasoning_escalated = True
            use_reasoning = form_reasoning_escalated

        step_messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ]
        decision = None
        raw_text = ""
        try:
            resp = safe_chat_completion(
                client=client,
                model=model_name,
                messages=step_messages,
                temperature=0.1,
                max_tokens=4096,
                reasoning_effort="low" if use_reasoning else "none",
                task_name="universal_react_step"
            )
            msg = resp.choices[0].message
            raw_text = (msg.content or "")
            reasoning_text = getattr(msg, "reasoning_content", "") or ""
            decision = parse_general_json(raw_text) or parse_general_json(reasoning_text)
            if (not decision or "action" not in decision) and use_reasoning:
                print(f"[Universal Agent] Шаг {step}: JSON не распарсился в режиме reasoning — повторяем быстро с reasoning_effort='none'...")
                resp_fb = safe_chat_completion(
                    client=client,
                    model=model_name,
                    messages=step_messages,
                    temperature=0.1,
                    max_tokens=4096,
                    reasoning_effort="none",
                    task_name="universal_react_step"
                )
                msg_fb = resp_fb.choices[0].message
                raw_text = (msg_fb.content or "")
                reasoning_fb = getattr(msg_fb, "reasoning_content", "") or ""
                decision = parse_general_json(raw_text) or parse_general_json(reasoning_fb)
        except Exception as e_llm:
            print(f"[Universal Agent] Ошибка LLM: {e_llm}")
            record_step(step, "LLM communication error", "RETRY", f"Error: {e_llm}", latest_vision_observation)
            latest_vision_observation = ""
            last_action = "retry"
            last_url = active_page.url
            continue

        if not decision or "action" not in decision:
            print(f"[Universal Agent] Некорректный ответ LLM на шаге {step}: {raw_text[:100]}")
            record_step(step, "LLM returned invalid or incomplete JSON", "RETRY", f"Invalid response: {raw_text[:60]}", latest_vision_observation)
            latest_vision_observation = ""
            last_action = "retry"
            last_url = active_page.url
            continue

        thought = decision.get("thought", "")
        action = str(decision.get("action", "")).lower().strip()
        requires_auth_or_reg = bool(decision.get("requires_auth_or_registration"))
        eid = decision.get("element_id")
        val = decision.get("value", "")
        is_final_submit = bool(decision.get("is_final_submit"))
        is_advancing_decision = bool(decision.get("is_advancing"))

        print(f"[Шаг {step}] Действие: {action.upper()} (id={eid}, val={val!r}) | Мысль: {thought}")
        update_stream(action=f"Шаг {step}: {action.upper()} — {thought[:75]}", url=active_page.url, page=active_page)

        step_url_before = active_page.url
        opened_new_tab_this_step = False

        if action == "skip_auth" or requires_auth_or_reg:
            skip_reason = f"Требуется авторизация/регистрация — пропущено для ручного отклика: {thought}"
            print(f"[Universal Agent] {skip_reason}")
            update_stream(action=f"Пропущено (нужна регистрация/авторизация): {thought[:60]}", url=active_page.url, page=active_page)
            record_step(
                step, thought, "SKIP_AUTH", f"Skipped auth/registration wall: {thought}", latest_vision_observation,
                action_type="skip_auth", url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count, step_success=False,
            )
            if isinstance(outcome_meta, dict):
                outcome_meta["status"] = "skipped_auth"
                outcome_meta["reason"] = skip_reason
                outcome_meta["final_url"] = active_page.url
            return False, skip_reason

        def _finish_applied_outcome(
            act_label: str,
            is_prior_applied: bool,
            proof_quote: str,
            audit_reason: str,
            element_meta: Any = None,
            opened_new_tab: bool = False,
        ) -> Tuple[bool, str]:
            if is_prior_applied:
                if isinstance(outcome_meta, dict):
                    outcome_meta["status"] = "already_applied"
                    outcome_meta["reason"] = f"Отклик уже был отправлен ранее: {proof_quote}"
                    outcome_meta["final_url"] = active_page.url
                res_tag, msg_verb, ret_prefix = "ALREADY_APPLIED", "Already applied", "Вы уже откликались на эту вакансию ранее"
                stream_msg = f"Уже откликались ранее: {proof_quote[:60]}"
                print(f"[Universal Agent LIVE] Отклик уже был отправлен ранее: '{proof_quote}'")
            else:
                res_tag, msg_verb, ret_prefix = "CONFIRMED", "Confirmed", "Отправлено и подтверждено нейросетью"
                stream_msg = f"Подтверждено: {proof_quote[:60]}"
                print(f"[Universal Agent] Отправка подтверждена: '{proof_quote}'")
            record_step(
                step, thought, act_label, res_tag,
                f"{msg_verb}: {proof_quote} ({audit_reason[:120]})",
                action_type="submit", url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                element_meta=element_meta, step_success=True, opened_new_tab=opened_new_tab,
                confirmed_submission=True,
            )
            trajectory_history[-1]["is_progress"] = True
            _finalize_playbook_learning(
                client=client, model_name=model_name,
                entry_url=entry_url, final_url=active_page.url,
                trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                is_confirmed=True, dry_run=dry_run, steps_taken=step,
            )
            update_stream(action=stream_msg, url=active_page.url, page=active_page)
            return True, f"{ret_prefix}: {proof_quote}"

        if action == "confirm_submitted":
            print(f"[CONFIRM_SUBMITTED] Проверка страницы подтверждения по решению нейросети...")
            audit_res = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
            is_confirmed = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
            proof_quote = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
            audit_reason = audit_res.audit_reason if hasattr(audit_res, "audit_reason") else audit_res[2]
            is_already_applied = bool(getattr(audit_res, "is_already_applied", False))
            if (is_confirmed or is_already_applied) and str(proof_quote or "").lower() != "none":
                return _finish_applied_outcome(
                    "CONFIRM_SUBMITTED",
                    is_prior_applied=(is_already_applied and not is_confirmed),
                    proof_quote=proof_quote,
                    audit_reason=audit_reason,
                )
            latest_vision_observation = f"confirm_submitted rejected: {audit_reason}"
            record_step(
                step, thought, "CONFIRM_SUBMITTED", f"Not confirmed: {audit_reason}", latest_vision_observation,
                action_type="wait", url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count, step_success=False,
            )
            last_action = "confirm_submitted"
            last_url = active_page.url
            continue

        if action in ("back", "refresh"):
            nav_act = "PAGE_BACK" if action == "back" else "PAGE_REFRESH"
            print(f"  [{nav_act}] '{active_page.url[:60]}'")
            try:
                if action == "back":
                    active_page.go_back(timeout=10000)
                else:
                    active_page.reload(timeout=15000)
                wait_for_page_hydration(active_page, timeout_sec=6)
                record_step(
                    step, thought, nav_act, f"Navigated ({nav_act}) -> {active_page.url[:60]}", "",
                    action_type="click", url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count, step_success=True,
                )
            except Exception as e_nav:
                record_step(
                    step, thought, nav_act, f"FAILED: {str(e_nav)[:80]}", "",
                    action_type="click", url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count, step_success=False,
                )
            latest_vision_observation = ""
            last_action = action
            last_url = active_page.url
            continue

        if action == "abort":
            print(f"[Universal Agent] Нейросеть приняла семантическое решение прекратить отклик: {thought}")
            record_step(
                step, thought, "ABORT", f"Aborted: {thought}", latest_vision_observation,
                action_type="abort", url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count, step_success=False,
            )
            _finalize_playbook_learning(
                client=client, model_name=model_name,
                entry_url=entry_url, final_url=active_page.url,
                trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                is_confirmed=False, dry_run=dry_run, steps_taken=step,
            )
            return False, f"Отклик остановлен агентом: {thought}"

        if action == "wait":
            print(f"[Universal Agent] Ожидание гидратации страницы по решению нейросети ({thought})...")
            active_page.wait_for_timeout(3000)
            record_step(
                step, thought, "WAIT", "Waited 3s for page hydration", latest_vision_observation,
                action_type="wait", url_before=step_url_before,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
            )
            latest_vision_observation = ""
            last_action = "wait"
            last_url = active_page.url
            continue

        if action == "scroll":
            scroll_dir = str(decision.get("direction") or val or "down").lower().strip()
            scroll_scope = str(decision.get("scope") or "auto").lower().strip()
            if scroll_scope not in ("auto", "page", "dropdown", "element", "container"):
                scroll_scope = "auto"
            s_frame = frame_map.get(eid) if (eid and eid in frame_map) else None
            s_loc = s_frame.locator(f'[data-agent-id="{eid}"]').first if s_frame else None
            s_el = next((e for e in elements if e["id"] == eid), None) if eid else None
            scroll_res = execute_page_scroll(
                active_page,
                target_frame=s_frame,
                loc=s_loc,
                eid=eid if s_frame else None,
                target_el=s_el,
                direction=scroll_dir,
                cur_y=cur_y,
                find_el_js=_FIND_AGENT_EL_JS,
                url=active_page.url,
                session_failed_strategies=session_failed_strategies,
                scroll_scope=scroll_scope,
            )
            print(scroll_res.format_log_line())
            if scroll_res.ok:
                last_action = "scroll"
                vis_scroll_note = ""
                if eid is not None and s_el is not None:
                    vis_scroll_rep = verify_microbatch_visually(
                        active_page,
                        [{
                            "element_id": eid,
                            "action_name": "PAGE_SCROLL",
                            "field_label": scroll_res.field_label,
                            "intended_value": scroll_dir,
                            "dom_status": scroll_res.status,
                            "detail": scroll_res.detail,
                            "strategy_id": scroll_res.strategy_id,
                            "y": s_el.get("y"),
                        }],
                        client,
                        vision_model=vision_model,
                    )
                    if vis_scroll_rep:
                        vis_scroll_note = format_microbatch_vision_report(vis_scroll_rep)
                        print(vis_scroll_note)
                record_step(
                    step, thought, f"SCROLL {scroll_dir.upper()}", f"{scroll_res.strategy_id}: {scroll_res.detail}", vis_scroll_note,
                    action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=True,
                )
                latest_vision_observation = vis_scroll_note
            else:
                last_action = "noop_scroll"
                record_step(
                    step, thought, f"SCROLL {scroll_dir.upper()}",
                    f"NO-OP FAILED: {scroll_res.detail}. Stop scrolling and interact with visible fields or Submit/Apply button!", "",
                    action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=False,
                )
                latest_vision_observation = ""
            last_url = active_page.url
            continue

        if action == "batch_fill":
            fields_to_fill = decision.get("fields") or []
            if not isinstance(fields_to_fill, list) or len(fields_to_fill) == 0:
                if eid:
                    eid_el = next((e for e in elements if e["id"] == eid), {})
                    eid_tag = (eid_el.get("tag") or "").lower()
                    eid_type = (eid_el.get("type") or "").lower()
                    eid_role = (eid_el.get("role") or "").lower()
                    if eid_type in ("checkbox", "radio") or eid_role in ("checkbox", "radio", "switch"):
                        inferred_act = "check"
                        inferred_val = val if str(val).strip() else "true"
                    elif eid_el.get("isCombobox") or eid_tag == "select":
                        inferred_act = "select"
                        inferred_val = val
                    elif eid_type == "file" or eid_el.get("expects") == "RESUME_FILE":
                        inferred_act = "upload"
                        inferred_val = val
                    else:
                        inferred_act = "fill"
                        inferred_val = val
                    fields_to_fill = [{"element_id": eid, "value": inferred_val, "action": inferred_act}]
                else:
                    msg = "FAILED: batch_fill called with empty 'fields' list and element_id=None. Use direct action ('check', 'click', 'select', 'fill') with element_id."
                    print(f"[Universal Agent Batch] {msg}")
                    record_step(
                        step, thought, "BATCH_FILL (0 fields)", msg, latest_vision_observation,
                        action_type="batch_fill", url_before=step_url_before,
                        has_form_before=has_form_inputs, errors_before=cur_errors_count,
                        step_success=False, filled_count=0,
                    )
                    last_action = "batch_fill"
                    last_url = active_page.url
                    latest_vision_observation = ""
                    continue

            total_planned = len(fields_to_fill)
            all_cb_batch = total_planned > 0 and all(
                classify_action_module(
                    str(it.get("action") or "fill").lower().strip(),
                    next((e for e in elements if e["id"] == it.get("element_id")), {}),
                ) == "TOGGLE_CHECK"
                for it in fields_to_fill[:MAX_CHECKBOX_MICROBATCH]
            )
            eff_batch_cap = MAX_CHECKBOX_MICROBATCH if all_cb_batch else MAX_MICROBATCH_ACTIONS
            # Viewport Span Guard: ограничиваем микро-батч не только числом действий (eff_batch_cap),
            # но и вертикальным разбросом полей, чтобы все заполненные поля поместились в один кадр
            # Vision Checkpoint и не выпадали в 'not_visible_in_frame'.
            max_y_span = max(450, int((win_h or 800) * 0.80))
            microbatch_items = []
            span_min_y: Optional[int] = None
            span_max_y: Optional[int] = None
            viewport_span_trimmed = False
            for cand_it in fields_to_fill[:eff_batch_cap]:
                cand_el = next((e for e in elements if e["id"] == cand_it.get("element_id")), None)
                cand_y = cand_el.get("y") if isinstance(cand_el, dict) else None
                if isinstance(cand_y, (int, float)):
                    cand_yi = int(cand_y)
                    new_min = cand_yi if span_min_y is None else min(span_min_y, cand_yi)
                    new_max = cand_yi if span_max_y is None else max(span_max_y, cand_yi)
                    if microbatch_items and (new_max - new_min) > max_y_span:
                        viewport_span_trimmed = True
                        break
                    span_min_y, span_max_y = new_min, new_max
                microbatch_items.append(cand_it)

            if len(microbatch_items) < total_planned:
                trim_why = "разброс по высоте > экрана Vision" if viewport_span_trimmed else f"лимит {eff_batch_cap}"
                print(f"[MICRO-BATCH] Берём первые {len(microbatch_items)} из {total_planned} действий ({trim_why}; остальные после проверки Vision/DOM)")
            else:
                print(f"[MICRO-BATCH] Выполнение {len(microbatch_items)} действий:")

            mb_form_eids = [
                int(it["element_id"])
                for it in microbatch_items
                if it.get("element_id") in frame_map
                and classify_action_module(
                    str(it.get("action") or "fill").lower().strip(),
                    next((e for e in elements if e["id"] == it.get("element_id")), {}),
                ) != "NAV_CLICK"
            ]
            mb_mods = [
                classify_action_module(
                    str(it.get("action") or "fill").lower().strip(),
                    next((e for e in elements if e["id"] == it.get("element_id")), {}),
                )
                for it in microbatch_items
            ]
            mb_has_toggle = any(m == "TOGGLE_CHECK" for m in mb_mods)
            mb_needs_before_crop = mb_has_toggle or any(
                m in ("OPTION_CLICK", "DROPDOWN_PICK", "AUTOCOMPLETE_PICK") for m in mb_mods
            )
            if mb_form_eids and mb_needs_before_crop:
                mb_before_bytes, mb_focus_clip, mb_focus_sy, mb_unchecked_ref = _prepare_visual_before_context(
                    mb_form_eids, has_toggle=mb_has_toggle
                )
            elif mb_form_eids:
                mb_before_bytes, mb_unchecked_ref = None, None
                try:
                    mb_focus_sy, mb_focus_clip = compute_focus_clip_for_eids(active_page, mb_form_eids)
                except Exception:
                    mb_focus_sy, mb_focus_clip = None, None
            else:
                mb_before_bytes, mb_focus_clip, mb_focus_sy, mb_unchecked_ref = (None, None, None, None)

            filled_count = 0
            fail_count = 0
            batch_results = []
            outcomes_by_eid: Dict[Any, Dict[str, Any]] = {}
            executed_for_vision: List[Dict[str, Any]] = []
            batch_stopped_reason = ""

            mb_initial_control_count = None
            try:
                mb_initial_control_count = int(
                    active_page.evaluate(
                        "() => document.querySelectorAll('input:not([type=\"hidden\"]), select, textarea').length"
                    ) or 0
                )
            except Exception:
                mb_initial_control_count = None

            for mb_idx, item in enumerate(microbatch_items):
                f_eid = item.get("element_id")
                f_val = item.get("value", "")
                f_act = str(item.get("action") or "fill").lower().strip()
                if f_eid not in frame_map:
                    fail_count += 1
                    cur_id_span = f"{elements[0]['id']}..{elements[-1]['id']}" if elements else "empty"
                    err_m = f"element_id={f_eid} not found in CURRENT DOM (re-read fresh IDs {cur_id_span} from INTERACTIVE ELEMENTS!)"
                    batch_results.append(f"FAIL id={f_eid}: stale/missing ID")
                    outcomes_by_eid[f_eid] = {"status": "fail", "error": err_m}
                    print(f"  [FAIL] ACTION id={f_eid} | element_id not in current DOM ({cur_id_span})")
                    continue
                f_frame = frame_map[f_eid]
                f_loc = f_frame.locator(f'[data-agent-id="{f_eid}"]').first
                f_el = next((e for e in elements if e["id"] == f_eid), {})
                f_expects = f_el.get("expects", "")
                mod_name = classify_action_module(f_act, f_el)
                f_sig = build_element_signature(f_el)
                already_vis_conf = vision_confirmed_fields.get(f_sig) or (
                    vision_confirmed_fields.get("__phone_prefix__") if f_el.get("isPhonePrefix") else None
                )
                f_val_for_vis = _expand_cover_letter_placeholder(f_val, cover_letter) if mod_name in ("TEXT_FILL", "DATE_PICK") else f_val
                vis_conf_matches_intended = True
                if already_vis_conf and mod_name in ("TEXT_FILL", "DATE_PICK"):
                    if f_el.get("contenteditable"):
                        vis_conf_matches_intended = (
                            re.sub(r"\s+", " ", str(already_vis_conf)).strip()
                            == re.sub(r"\s+", " ", str(f_val_for_vis)).strip()
                        )
                    else:
                        vis_conf_matches_intended = str(already_vis_conf).strip() == str(f_val_for_vis).strip()
                if (
                    already_vis_conf
                    and not f_el.get("error")
                    and not last_submit_rejected
                    and f_sig not in vision_unconfirmed_sigs
                    and vis_conf_matches_intended
                ):
                    res = ActionResult(
                        status="SKIPPED",
                        action_name=mod_name,
                        element_id=f_eid,
                        field_label=f_el.get("label") or f_el.get("text") or "",
                        intended_value=str(f_val),
                        strategy_id="S0_vision_confirmed",
                        detail=f"already confirmed by Vision ('{str(already_vis_conf)[:25]}')",
                    )
                    print(res.format_log_line())
                    batch_results.append(f"SKIP id={f_eid}: {res.detail}")
                    outcomes_by_eid[f_eid] = {"status": "skip", "value_hint": str(f_val)}
                    continue
                if already_vis_conf and (not vis_conf_matches_intended or f_sig in vision_unconfirmed_sigs):
                    vision_confirmed_fields.pop(f_sig, None)
                    vision_confirmed_meta.pop(f_sig, None)

                try:
                    f_loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass

                try:
                    if mod_name == "UPLOAD_CV":
                        upload_path = pdf_path if os.path.exists(pdf_path) else str(f_val)
                        res = execute_upload_cv(
                            active_page, f_frame, f_loc, f_eid, f_el, upload_path,
                            url=active_page.url,
                            session_failed_strategies=session_failed_strategies,
                        )
                    elif mod_name == "TOGGLE_CHECK":
                        want_checked = _resolve_want_checked(f_el, f_val)
                        res = execute_toggle_check(
                            active_page, f_frame, f_loc, f_eid, f_el,
                            want_checked=want_checked,
                            find_el_js=_FIND_AGENT_EL_JS,
                            url=active_page.url,
                            force_retry=(f_sig in vision_unconfirmed_sigs),
                            session_failed_strategies=session_failed_strategies,
                        )
                    elif mod_name in ("DROPDOWN_PICK", "AUTOCOMPLETE_PICK"):
                        res = execute_dropdown_or_autocomplete(
                            active_page, f_frame, f_loc, f_eid, f_el, str(f_val),
                            find_el_js=_FIND_AGENT_EL_JS,
                            llm_client=client, model_name=model_name,
                            candidate_context=dossier_context, qa_context=qa_context,
                            url=active_page.url,
                            action_name=mod_name,
                            keep_open_on_in_progress=True,
                            session_failed_strategies=session_failed_strategies,
                        )
                    elif mod_name in ("OPTION_CLICK", "NAV_CLICK"):
                        res = execute_option_or_nav_click(
                            active_page, f_frame, f_loc, f_eid, f_el, str(f_val),
                            find_el_js=_FIND_AGENT_EL_JS,
                            url=active_page.url,
                            action_name=mod_name,
                            session_failed_strategies=session_failed_strategies,
                        )
                    else:
                        f_val = _expand_cover_letter_placeholder(f_val, cover_letter)
                        if not f_el.get("required") and _is_placeholder_na(f_val):
                            res = ActionResult(
                                status="SKIPPED", action_name=mod_name, element_id=f_eid,
                                field_label=f_el.get("label") or "", intended_value=str(f_val),
                                strategy_id="guard_na", detail=f"omitted placeholder '{str(f_val).strip()}' on optional field",
                            )
                        else:
                            if f_expects == "URL" and str(f_val).lower() in ["yes", "no", "true", "false", "y", "n"]:
                                f_val = linkedin
                            res = execute_text_fill(
                                active_page, f_frame, f_loc, f_eid, f_el, str(f_val),
                                find_el_js=_FIND_AGENT_EL_JS,
                                url=active_page.url,
                                action_name=mod_name,
                                force_retry=(f_sig in vision_unconfirmed_sigs or bool(f_el.get("error")) or last_submit_rejected),
                                session_failed_strategies=session_failed_strategies,
                            )
                except Exception as e_b:
                    res = ActionResult(
                        status="FAILED_RETRYABLE", action_name=mod_name, element_id=f_eid,
                        field_label=f_el.get("label") or "", intended_value=str(f_val),
                        strategy_id="exception", detail=str(e_b)[:80],
                    )

                print(res.format_log_line())
                if res.opened_options:
                    cached_dropdown_options[f_sig] = list(res.opened_options)[:18]

                eff_avail_opts = list(res.opened_options or cached_dropdown_options.get(f_sig) or [])[:18]
                if res.status == "SKIPPED":
                    batch_results.append(f"SKIP id={f_eid}: {res.detail}")
                    outcomes_by_eid[f_eid] = {"status": "skip", "value_hint": str(f_val)}
                    if res.action_name in ("DROPDOWN_PICK", "AUTOCOMPLETE_PICK") and f_sig in vision_unconfirmed_sigs:
                        executed_for_vision.append({
                            "element_id": f_eid,
                            "action_name": res.action_name,
                            "field_label": res.field_label,
                            "intended_value": res.intended_value,
                            "selected_value": res.selected_value or str(f_el.get("value") or ""),
                            "available_options": eff_avail_opts,
                            "dom_status": res.status,
                            "detail": res.detail,
                            "strategy_id": res.strategy_id,
                            "y": f_el.get("y"),
                        })
                elif res.ok:
                    filled_count += 1
                    batch_results.append(f"{res.action_name} id={f_eid}: {res.detail}")
                    outcomes_by_eid[f_eid] = {"status": "ok", "value_hint": res.selected_value or str(f_val)}
                    executed_for_vision.append({
                        "element_id": f_eid,
                        "action_name": res.action_name,
                        "field_label": res.field_label,
                        "intended_value": res.intended_value,
                        "selected_value": res.selected_value,
                        "available_options": eff_avail_opts,
                        "placeholder": str(f_el.get("placeholder") or ""),
                        "format_hint": str(f_el.get("pattern") or f_el.get("hint") or ""),
                        "dom_status": res.status,
                        "detail": res.detail,
                        "strategy_id": res.strategy_id,
                        "y": f_el.get("y"),
                    })
                else:
                    fail_count += 1
                    batch_results.append(f"FAIL id={f_eid} ({res.action_name}): {res.detail}")
                    outcomes_by_eid[f_eid] = {"status": "fail", "error": res.detail, "value_hint": str(f_val)}
                    executed_for_vision.append({
                        "element_id": f_eid,
                        "action_name": res.action_name,
                        "field_label": res.field_label,
                        "intended_value": res.intended_value,
                        "selected_value": res.selected_value,
                        "available_options": eff_avail_opts,
                        "placeholder": str(f_el.get("placeholder") or ""),
                        "format_hint": str(f_el.get("pattern") or f_el.get("hint") or ""),
                        "dom_status": res.status,
                        "detail": res.detail,
                        "strategy_id": res.strategy_id,
                        "y": f_el.get("y"),
                    })

                if active_page.url != step_url_before:
                    batch_stopped_reason = "URL changed during batch"
                    break
                if res.status == "IN_PROGRESS":
                    batch_stopped_reason = f"{res.action_name} open/in-progress"
                    break
                if res.dom_changed:
                    # Для UPLOAD_CV проверяем, реально ли загрузка перестроила/автозаполнила оставшиеся поля батча.
                    # Если все оставшиеся поля живы в DOM и не изменили значения — продолжаем батч без лишнего круга!
                    rem_items = microbatch_items[mb_idx + 1:]
                    keep_going_after_upload = False
                    if res.action_name == "UPLOAD_CV" and rem_items:
                        try:
                            rem_checks = []
                            for r_it in rem_items:
                                r_eid = r_it.get("element_id")
                                if r_eid not in frame_map or frame_map[r_eid] != active_page.main_frame:
                                    rem_checks = []
                                    break
                                r_el = next((e for e in elements if e["id"] == r_eid), {})
                                rem_checks.append((int(r_eid), str(r_el.get("value") or "").strip()))
                            if rem_checks:
                                dom_intact = bool(active_page.evaluate(
                                    """(pairs) => {
""" + _FIND_AGENT_EL_JS + """
                                        for (const [id, oldVal] of pairs) {
                                            const el = _findAgentEl(id);
                                            if (!el || !el.isConnected || el.disabled) return false;
                                            const cur = el.isContentEditable
                                                ? (el.innerText || el.textContent || '').trim()
                                                : String(el.value ?? '').trim();
                                            if (!oldVal && cur) return false;
                                        }
                                        return true;
                                    }""",
                                    rem_checks,
                                ))
                                keep_going_after_upload = dom_intact
                        except Exception:
                            keep_going_after_upload = False
                    if not keep_going_after_upload:
                        batch_stopped_reason = f"{res.action_name} triggered DOM barrier"
                        break
                elif res.ok and res.action_name in ("DROPDOWN_PICK", "AUTOCOMPLETE_PICK", "OPTION_CLICK"):
                    # Динамическая перестройка формы после выбора селекта/опции (например, Country: Serbia -> Vietnam
                    # удаляет/заменяет поля адреса и имени, либо Country -> City открывает новый зависимый селект):
                    # проверяем структурно, живы ли оставшиеся элементы батча и не изменился ли состав контролов формы.
                    rem_items = microbatch_items[mb_idx + 1:]
                    if rem_items:
                        try:
                            active_page.wait_for_timeout(150)
                            rem_main_eids = [
                                int(r_it["element_id"])
                                for r_it in rem_items
                                if r_it.get("element_id") in frame_map
                                and frame_map[r_it["element_id"]] == active_page.main_frame
                            ]
                            if rem_main_eids:
                                dom_state_after_pick = active_page.evaluate(
                                    """(args) => {
""" + _FIND_AGENT_EL_JS + """
                                        const ids = args.ids || [];
                                        let allLive = true;
                                        for (const id of ids) {
                                            const el = _findAgentEl(id);
                                            if (!el || !el.isConnected || el.disabled) {
                                                allLive = false;
                                                break;
                                            }
                                            const cs = window.getComputedStyle(el);
                                            if (cs.display === 'none' || cs.visibility === 'hidden') {
                                                allLive = false;
                                                break;
                                            }
                                        }
                                        const ctrlCnt = document.querySelectorAll('input:not([type="hidden"]), select, textarea').length;
                                        return { allLive, ctrlCnt };
                                    }""",
                                    {"ids": rem_main_eids},
                                )
                                if isinstance(dom_state_after_pick, dict):
                                    all_live = bool(dom_state_after_pick.get("allLive", True))
                                    new_cnt = int(dom_state_after_pick.get("ctrlCnt") or 0)
                                    cnt_changed = (
                                        mb_initial_control_count is not None
                                        and abs(new_cnt - mb_initial_control_count) >= 1
                                    )
                                    if (not all_live) or cnt_changed:
                                        batch_stopped_reason = f"{res.action_name} rebuilt form DOM"
                                        break
                        except Exception:
                            pass

            if batch_stopped_reason:
                print(f"  [MICRO-BATCH] Пауза чанка ({batch_stopped_reason}) для обновления DOM/Vision")

            print(f"[Universal Agent Batch] Успешно заполнено {filled_count} полей формы за один шаг!" + (f" (ошибок: {fail_count})" if fail_count else ""))
            update_stream(action=f"Шаг {step}: {filled_count} ок / {fail_count} ош.", url=active_page.url, page=active_page)

            vision_checkpoint_summary, conf_res = _apply_vision_checkpoint(
                executed_for_vision,
                elements,
                before_crop_bytes=mb_before_bytes,
                focus_clip=mb_focus_clip,
                focus_scroll_top=mb_focus_sy,
                unchecked_ref_bytes=mb_unchecked_ref,
            )
            if conf_res is not None:
                _, proof_q = conf_res
                record_step(
                    step, thought, f"BATCH_FILL ({filled_count} fields)", "CONFIRMED", vision_checkpoint_summary,
                    action_type="batch_fill", url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                    step_success=True, filled_count=filled_count, confirmed_submission=True,
                )
                _finalize_playbook_learning(
                    client=client, model_name=model_name,
                    entry_url=entry_url, final_url=active_page.url,
                    trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                    is_confirmed=True, dry_run=dry_run, steps_taken=step,
                )
                return True, f"Отправлено и подтверждено нейросетью: {proof_q}"

            batch_meta = _summarize_batch_meta(microbatch_items, elements, outcomes_by_eid=outcomes_by_eid)
            trunc_note = f" | Planned {total_planned}, executed micro-batch {len(microbatch_items)}." if total_planned > len(microbatch_items) else ""
            record_step(
                step, thought, f"BATCH_FILL ({filled_count} fields)", ("; ".join(batch_results) or "No fields modified") + trunc_note, vision_checkpoint_summary,
                action_type="batch_fill", url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                element_meta=batch_meta, step_success=(filled_count > 0), filled_count=filled_count,
            )
            if filled_count > 0 or active_page.url != step_url_before:
                last_submit_rejected = False
                last_submit_had_validation_errors = False
                last_submit_diff_texts = []
                last_submit_net_errors = []
            if filled_count > 0:
                has_interacted_with_form = True
            if filled_count > 0 and (cur_url_norm != entry_url_norm or filled_count >= 2 or has_file_upload):
                any_form_filled = True
            last_action = "batch_fill"
            last_url = active_page.url
            latest_vision_observation = vision_checkpoint_summary
            active_page.wait_for_timeout(1000)
            continue

        if eid not in frame_map:
            msg = f"{action.upper()} on id={eid} FAILED (Element not found in DOM)"
            print(f"[Universal Agent] {msg}")
            record_step(
                step, thought, f"{action.upper()} id={eid}", msg, latest_vision_observation,
                action_type=action, url_before=step_url_before, has_form_before=has_form_inputs,
                errors_before=cur_errors_count, step_success=False,
            )
            latest_vision_observation = ""
            last_action = action
            last_url = active_page.url
            continue

        target_frame = frame_map[eid]
        loc = target_frame.locator(f'[data-agent-id="{eid}"]').first

        target_el = next((e for e in elements if e["id"] == eid), {})
        target_text = (target_el.get("text") or "").lower()
        target_label = (target_el.get("label") or "").lower()
        target_tag = target_el.get("tag", "")
        target_type = (target_el.get("type") or "").lower()
        target_role = (target_el.get("role") or "").lower()
        target_expects = target_el.get("expects", "")
        is_combobox = target_el.get("isCombobox", False) or target_tag == "combobox"

        if target_expects == "URL" and action == "fill":
            if str(val).lower() in ["yes", "no", "true", "false", "y", "n"]:
                val = linkedin
                print(f"[Universal Agent] Автокоррекция: заменен '{decision.get('value')}' на валидный URL: {val}")

        cur_val = str(target_el.get("value", "")).strip()
        new_val = str(val).strip()
        if action == "fill" and cur_val and new_val and cur_val == new_val and not last_submit_rejected and not target_el.get("error"):
            msg = f"Step {step}: Field [{eid}] already has value '{new_val[:30]}'. Duplicate fill skipped."
            print(f"[Universal Agent] {msg}")
            record_step(
                step, thought, f"FILL id={eid}", f"Field [{eid}] already contains desired value '{new_val[:30]}'. Duplicate fill skipped.", latest_vision_observation,
                action_type="fill", url_before=step_url_before, has_form_before=has_form_inputs,
                errors_before=cur_errors_count, duplicate_skipped=True,
            )
            latest_vision_observation = ""
            last_action = action
            last_url = active_page.url
            continue

        if target_el.get("isOptionButton"):
            if is_final_submit or is_advancing_decision:
                print(f"[Universal Agent] Сброшен ложный флаг submit/advancing на option-кнопке [{eid}] ('{target_el.get('text')}').")
            is_final_submit = False
            is_advancing_decision = False

        is_advancing_button = is_final_submit or is_advancing_decision
        is_nav_link = (target_tag == "a" and bool(target_el.get("href")) and not is_final_submit)

        target_sig = build_element_signature(target_el)
        failed_submit_strats = session_failed_strategies.get((target_sig, "SUBMIT_CLICK"), set())
        untried_submit_strats = [
            s for s in STRATEGY_DEFAULTS.get("SUBMIT_CLICK", []) if s not in failed_submit_strats
        ]
        scoped_unfilled_req = _scope_items_to_form(unfilled_req_sorted, target_el)
        scoped_error_items = _scope_items_to_form(error_items, target_el)

        if (
            is_final_submit
            and action == "click"
            and not is_nav_link
            and last_submit_rejected
            and active_page.url == last_url
            and has_form_inputs
            and (
                last_submit_had_validation_errors
                or scoped_unfilled_req
                or scoped_error_items
                or (last_action == "submit" and not captcha_solved_this_step and not untried_submit_strats)
            )
        ):
            scoped_top_req_str = ", ".join(
                f"[{e['id']}] '{(e.get('groupLabel') or e.get('label') or e.get('text') or '')[:45]}' (y={e.get('y')}px)"
                for e in scoped_unfilled_req[:6]
            )
            missing_hint = scoped_top_req_str if scoped_unfilled_req else (
                ", ".join(f"[{e['id']}] '{e.get('label')}'" for e in scoped_error_items[:4]) if scoped_error_items else "see Vision Feedback"
            )
            err_red = (
                f"BLOCKED_REDUNDANT_SUBMIT: Site already rejected Submit on this form and no fields were fixed since then! "
                f"Fill or fix missing/invalid fields first ({missing_hint}) before clicking Submit [{eid}] again."
            )
            print(f"[Universal Agent Pre-Verification] {err_red}")
            record_step(
                step, thought, f"SUBMIT id={eid}", err_red, latest_vision_observation,
                action_type="submit",
                url_before=step_url_before, has_form_before=has_form_inputs,
                errors_before=cur_errors_count, step_success=False,
            )
            last_action = "submit"
            last_url = active_page.url
            continue

        if action == "click" and not is_nav_link and _is_element_disabled(target_frame, eid, target_el):
            enabled_after_cap = False
            try:
                has_cap_dis, _ = is_any_captcha_on_page(active_page)
                if has_cap_dis:
                    print(f"[Universal Agent] Кнопка [{eid}] отключена, обнаружена активная капча — пробуем решить перед блокировкой...")
                    if check_and_solve_captcha(active_page, f"Кнопка [{eid}] отключена — решение капчи"):
                        active_page.wait_for_timeout(400)
                        if not _is_element_disabled(target_frame, eid, target_el):
                            enabled_after_cap = True
                            print(f"[Universal Agent] Кнопка [{eid}] стала активной после решения капчи — выполняем клик!")
            except Exception:
                pass
            if not enabled_after_cap:
                btn_name = target_el.get("label") or target_el.get("text") or str(eid)
                err_dis = (
                    f"BLOCKED: Element [{eid}] '{btn_name}' is DISABLED (disabled=true) and cannot be clicked! "
                    f"Complete or fix all required fields first (e.g. check character limits [MAX_LEN], select a real option from an autocomplete/location dropdown rather than plain text, attach resume file, or check consent/CAPTCHA) until the button becomes enabled."
                )
                print(f"[Universal Agent Pre-Verification] {err_dis}")
                record_step(
                    step, thought, f"CLICK id={eid}", err_dis, latest_vision_observation,
                    action_type="submit" if is_final_submit else "click",
                    url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=False,
                )
                latest_vision_observation = ""
                last_action = action
                last_url = active_page.url
                continue

        if is_final_submit and action == "click" and not is_nav_link and not dry_run:
            try:
                has_cap_pre, _ = is_any_captcha_on_page(active_page)
                if has_cap_pre:
                    print(f"[Universal Agent] Обновляем/решаем капчу непосредственно перед отправкой формы [{eid}]...")
                    if check_and_solve_captcha(active_page, f"Перед нажатием кнопки отправки [{eid}]"):
                        active_page.wait_for_timeout(400)
            except Exception:
                pass
            if _is_element_disabled(target_frame, eid, target_el):
                btn_name = target_el.get("label") or target_el.get("text") or str(eid)
                err_dis_post = f"BLOCKED: Element [{eid}] '{btn_name}' is DISABLED (disabled=true) even after CAPTCHA check!"
                print(f"[Universal Agent Pre-Verification] {err_dis_post}")
                record_step(
                    step, thought, f"SUBMIT id={eid}", err_dis_post, latest_vision_observation,
                    action_type="submit", url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=False,
                )
                latest_vision_observation = ""
                last_action = "submit"
                last_url = active_page.url
                continue

        if is_advancing_button and action == "click" and not is_nav_link and is_final_submit and dry_run:
            ss_path = f"dry_run_form_ready_{int(time.time())}.png"
            try:
                capture_page_screenshot(active_page, path=ss_path, full_page=True)
                print(f"[Universal Agent DRY RUN] Форма полностью заполнена и сохранена: {ss_path}")
            except Exception:
                pass
            print(f"[Universal Agent DRY RUN] Все обязательные поля заполнены. Кнопка отправки [{eid}] валидирована нейросетью!")
            return True, f"DRY RUN: Все обязательные поля успешно заполнены. Кнопка отправки [{eid}] валидирована нейросетью ({thought})."

        step_success = True
        err_msg = ""

        try:
            loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass

        pages_before_click = set(active_page.context.pages) if (action == "click" and active_page.context) else set()

        single_executed_for_vision: Optional[List[Dict[str, Any]]] = None
        used_submit_strategy = ""
        submit_diff_before_ctx: Optional[Dict[str, Any]] = None
        submit_net_errors: List[str] = []
        detach_submit_diag = lambda: None
        is_single_form_action = (
            action in ("upload", "select", "fill", "check")
            or is_combobox
            or target_tag == "select"
            or (action == "click" and ((target_tag == "input" and target_type in ("checkbox", "radio")) or target_role in ("checkbox", "radio", "switch")))
        )
        s_is_toggle = (
            action == "check"
            or (target_tag == "input" and target_type in ("checkbox", "radio"))
            or target_role in ("checkbox", "radio", "switch")
        )
        sg_before_bytes, sg_focus_clip, sg_focus_sy, sg_unchecked_ref = (
            _prepare_visual_before_context([eid], has_toggle=s_is_toggle)
            if (is_single_form_action and not is_advancing_button)
            else (None, None, None, None)
        )

        try:
            if action == "click" or (action == "check" and not is_combobox and target_tag != "select"):
                if action == "click" and target_tag == "a" and on_known_platform_redirect is not None:
                    try:
                        raw_href = (loc.get_attribute("href") or target_el.get("href") or "").strip()
                        if raw_href.lower().startswith(("mailto:", "tg://")):
                            print(f"[Universal Agent -> Router] Клик по прямой контактной ссылке: {raw_href}. Передаём роутеру...")
                            return on_known_platform_redirect(raw_href)
                    except Exception:
                        pass

                if (target_tag == "input" and target_type in ("checkbox", "radio")) or target_role in ("checkbox", "radio", "switch") or (action == "check" and not is_combobox and target_tag != "select"):
                    want_checked = _resolve_want_checked(target_el, val)
                    chk_res = execute_toggle_check(
                        active_page, target_frame, loc, eid, target_el,
                        want_checked=want_checked,
                        find_el_js=_FIND_AGENT_EL_JS,
                        url=active_page.url,
                        force_retry=(target_sig in vision_unconfirmed_sigs),
                        session_failed_strategies=session_failed_strategies,
                    )
                    print(chk_res.format_log_line())
                    single_executed_for_vision = [{
                        "element_id": eid, "action_name": chk_res.action_name,
                        "field_label": chk_res.field_label, "intended_value": chk_res.intended_value,
                        "dom_status": chk_res.status, "detail": chk_res.detail,
                        "strategy_id": chk_res.strategy_id, "y": target_el.get("y"),
                    }]
                    if not chk_res.ok:
                        step_success = False
                        err_msg = chk_res.detail[:80]
                else:
                    click_action_name = (
                        "OPTION_CLICK"
                        if target_el.get("isOptionButton")
                        else ("SUBMIT_CLICK" if (is_final_submit and not is_nav_link) else "NAV_CLICK")
                    )
                    if click_action_name == "SUBMIT_CLICK" and not dry_run:
                        submit_diff_before_ctx = _prepare_submit_visual_diff_before(active_page, eid)
                        submit_net_errors, detach_submit_diag = _attach_post_submit_diagnostics(active_page)
                    click_res = execute_option_or_nav_click(
                        active_page, target_frame, loc, eid, target_el, str(val),
                        find_el_js=_FIND_AGENT_EL_JS,
                        url=active_page.url,
                        action_name=click_action_name,
                        session_failed_strategies=session_failed_strategies,
                        defer_telemetry=(click_action_name == "SUBMIT_CLICK"),
                    )
                    if click_action_name == "SUBMIT_CLICK":
                        used_submit_strategy = click_res.strategy_id or ""
                    print(click_res.format_log_line())
                    if not click_res.ok:
                        detach_submit_diag()
                        step_success = False
                        err_msg = click_res.detail[:80]

                if action == "click" and active_page.context:
                    tab_wait_ms = 2500 if (not is_final_submit and not has_form_inputs) else 1200
                    res_ad = _adopt_new_tab_if_opened(pages_before_click, wait_appear_ms=tab_wait_ms)
                    if res_ad == "max":
                        return False, "Новая вкладка требует мессенджер MAX, который недоступен у соискателя."
                    if res_ad == "adopted":
                        opened_new_tab_this_step = True
                        handoff_res = _check_and_handoff_url(
                            active_page.url,
                            allow_cross_domain=((not is_final_submit) or is_nav_link or (not has_form_inputs)),
                        )
                        if handoff_res is not None:
                            return handoff_res

            elif action == "upload":
                try:
                    upload_path = pdf_path if os.path.exists(pdf_path) else str(val)
                    up_res = execute_upload_cv(
                        active_page, target_frame, loc, eid, target_el, upload_path,
                        url=active_page.url,
                        session_failed_strategies=session_failed_strategies,
                    )
                    print(up_res.format_log_line())
                    single_executed_for_vision = [{
                        "element_id": eid, "action_name": up_res.action_name,
                        "field_label": up_res.field_label, "intended_value": up_res.intended_value,
                        "dom_status": up_res.status, "detail": up_res.detail,
                        "strategy_id": up_res.strategy_id, "y": target_el.get("y"),
                    }]
                    if up_res.ok:
                        print(f"[Universal Agent] Файл резюме прикреплен: {upload_path}")
                    else:
                        step_success = False
                        err_msg = up_res.detail[:80]
                except Exception as e_up:
                    step_success = False
                    err_msg = str(e_up)[:80]

            elif action == "select" or is_combobox or target_tag == "select" or (action == "fill" and target_type == "button"):
                sel_mod = classify_action_module("select", target_el)
                sel_res = execute_dropdown_or_autocomplete(
                    active_page, target_frame, loc, eid, target_el, str(val),
                    find_el_js=_FIND_AGENT_EL_JS,
                    llm_client=client, model_name=model_name,
                    candidate_context=dossier_context, qa_context=qa_context,
                    url=active_page.url,
                    action_name=sel_mod,
                    keep_open_on_in_progress=True,
                    session_failed_strategies=session_failed_strategies,
                )
                print(sel_res.format_log_line())
                if sel_res.opened_options:
                    cached_dropdown_options[target_sig] = list(sel_res.opened_options)[:18]
                single_executed_for_vision = [{
                    "element_id": eid, "action_name": sel_res.action_name,
                    "field_label": sel_res.field_label, "intended_value": sel_res.intended_value,
                    "selected_value": sel_res.selected_value,
                    "available_options": list(sel_res.opened_options or cached_dropdown_options.get(target_sig) or [])[:18],
                    "dom_status": sel_res.status, "detail": sel_res.detail,
                    "strategy_id": sel_res.strategy_id, "y": target_el.get("y"),
                }]
                if sel_res.ok:
                    print(f"[Universal Agent] {sel_res.detail} в [{eid}]!")
                else:
                    step_success = False
                    err_msg = sel_res.detail[:350]

            elif action == "fill":
                val = _expand_cover_letter_placeholder(val, cover_letter)
                if not target_el.get("required") and _is_placeholder_na(val):
                    msg = f"Step {step}: Skipped N/A placeholder on optional field [{eid}]."
                    print(f"[Universal Agent] {msg}")
                    record_step(
                        step, thought, f"FILL id={eid}", msg, latest_vision_observation,
                        action_type="fill", url_before=step_url_before, has_form_before=has_form_inputs,
                        errors_before=cur_errors_count, duplicate_skipped=True,
                    )
                    latest_vision_observation = ""
                    last_action = action
                    last_url = active_page.url
                    continue
                fill_mod = classify_action_module("fill", target_el)
                fill_res = execute_text_fill(
                    active_page, target_frame, loc, eid, target_el, str(val),
                    find_el_js=_FIND_AGENT_EL_JS,
                    url=active_page.url,
                    action_name=fill_mod,
                    force_retry=(target_sig in vision_unconfirmed_sigs or bool(target_el.get("error")) or last_submit_rejected),
                    session_failed_strategies=session_failed_strategies,
                )
                print(fill_res.format_log_line())
                if fill_res.status != "SKIPPED":
                    single_executed_for_vision = [{
                        "element_id": eid, "action_name": fill_res.action_name,
                        "field_label": fill_res.field_label, "intended_value": fill_res.intended_value,
                        "placeholder": str(target_el.get("placeholder") or ""),
                        "format_hint": str(target_el.get("pattern") or target_el.get("hint") or ""),
                        "dom_status": fill_res.status, "detail": fill_res.detail,
                        "strategy_id": fill_res.strategy_id, "y": target_el.get("y"),
                    }]
                if not fill_res.ok:
                    step_success = False
                    err_msg = fill_res.detail[:80]
                elif "press enter" in target_label or "press enter" in (target_el.get("text") or "").lower():
                    try:
                        loc.press("Enter")
                    except Exception:
                        pass

        except Exception as e_act:
            try:
                detach_submit_diag()
            except Exception:
                pass
            step_success = False
            err_msg = str(e_act)[:80]
            print(f"[Universal Agent] Ошибка исполнения {action} на id={eid}: {err_msg}")
            if any(w in err_msg.lower() for w in ["intercept", "obscured", "covered", "click", "timeout", "detached"]):
                print(f"[Universal Agent] Подозрение на блокирующий оверлей или модальное окно. Запускаем Vision диагностику...")
                unblocked, unblock_msg = diagnose_and_unblock_overlay(active_page, client, vision_model)
                if unblocked:
                    print(f"[Universal Agent] {unblock_msg}")
                    latest_vision_observation = ""
                    active_page.wait_for_timeout(1000)

        target_meta = _extract_element_meta(target_el)
        step_action_type = "submit" if is_final_submit else action

        # Всегда запускаем Vision Checkpoint для одиночных form-действий (upload / fill / select / check),
        # даже если DOM-проверка вернула FAILED_RETRYABLE (симметрично с BATCH_FILL):
        # на сайтах со скрытыми/кастомными виджетами Vision может подтвердить реальный успех на экране
        # (например, прикреплённый файл CV_en.pdf при сбое DOM-чипа) или сразу дать визуальный контекст сбоя.
        single_vis_summary = ""
        if single_executed_for_vision and not is_advancing_button and active_page.url == step_url_before:
            single_vis_summary, conf_res = _apply_vision_checkpoint(
                single_executed_for_vision,
                elements,
                before_crop_bytes=sg_before_bytes,
                focus_clip=sg_focus_clip,
                focus_scroll_top=sg_focus_sy,
                unchecked_ref_bytes=sg_unchecked_ref,
            )
            if conf_res is not None:
                _, proof_q = conf_res
                record_step(
                    step, thought, f"{action.upper()} id={eid}", "CONFIRMED", single_vis_summary,
                    action_type=step_action_type, url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                    element_meta=target_meta, step_success=True, confirmed_submission=True,
                )
                _finalize_playbook_learning(
                    client=client, model_name=model_name,
                    entry_url=entry_url, final_url=active_page.url,
                    trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                    is_confirmed=True, dry_run=dry_run, steps_taken=step,
                )
                return True, f"Отправлено и подтверждено нейросетью: {proof_q}"
            if (not step_success) and (target_sig in vision_confirmed_fields):
                step_success = True
                err_msg = ""

        if step_success:
            if not (is_final_submit and not dry_run):
                record_step(
                    step, thought, f"{action.upper()} id={eid} val={val!r}" if val else f"{action.upper()} id={eid}",
                    "SUCCESS", single_vis_summary or latest_vision_observation,
                    action_type=step_action_type, url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                    element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                )
            latest_vision_observation = single_vis_summary
            if is_advancing_button:
                if is_final_submit:
                    last_action = "submit"
                elif is_nav_link:
                    last_action = action
                    last_submit_rejected = False
                    last_submit_had_validation_errors = False
                    last_submit_diff_texts = []
                else:
                    last_action = "advancing_click"
                    last_submit_rejected = False
                    last_submit_had_validation_errors = False
                    last_submit_diff_texts = []
                    # Многошаговые SPA-визарды (Phenom/Workday/SmartRecruiters) при клике Next Step
                    # часто делают асинхронный POST-запрос (1-3с), временно переводя кнопку в disabled
                    # или показывая спиннер до смены шага. Дожидаемся завершения перехода, чтобы
                    # следующий шаг не сканировал устаревший DOM предыдущего этапа.
                    if action == "click" and active_page.url == step_url_before:
                        try:
                            active_page.wait_for_timeout(350)
                            adv_deadline = time.monotonic() + 4.0
                            while time.monotonic() < adv_deadline and active_page.url == step_url_before:
                                still_busy = bool(active_page.evaluate(
                                    """(id) => {
""" + _FIND_AGENT_EL_JS + """
                                        const el = _findAgentEl(id);
                                        if (!el || !el.isConnected) return false;
                                        const btnBusy = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
                                        const hasSpinner = document.querySelectorAll('[role="progressbar"], [aria-busy="true"]').length > 0;
                                        return btnBusy || hasSpinner;
                                    }""",
                                    eid,
                                ))
                                if not still_busy:
                                    break
                                active_page.wait_for_timeout(300)
                        except Exception:
                            pass
            else:
                last_action = action
                last_submit_rejected = False
                last_submit_had_validation_errors = False
                last_submit_diff_texts = []
                last_submit_net_errors = []
            if step_success and action in ("fill", "select", "check", "upload"):
                has_interacted_with_form = True
                if cur_url_norm != entry_url_norm:
                    any_form_filled = True

            handoff_res = _check_and_handoff_url(
                active_page.url,
                allow_cross_domain=(
                    action == "click" and ((not is_final_submit) or is_nav_link or (not has_form_inputs))
                ),
                record_submit_step=(
                    {
                        "step": step,
                        "thought": thought,
                        "eid": eid,
                        "url_before": step_url_before,
                        "has_form_before": has_form_inputs,
                        "errors_before": cur_errors_count,
                        "element_meta": target_meta,
                        "opened_new_tab": opened_new_tab_this_step,
                    }
                    if (is_final_submit and not dry_run)
                    else None
                ),
            )
            if handoff_res is not None:
                return handoff_res

            if is_final_submit and not dry_run:
                print(f"[Universal Agent] Клик по кнопке отправки [{eid}] выполнен. Ожидаем ответ сайта и запускаем Post-submit аудит...")
                update_stream(action="Заявка отправлена — проверка подтверждения нейросетью...", url=active_page.url, page=active_page)
                try:
                    active_page.wait_for_timeout(2500)
                    wait_for_page_hydration(active_page, timeout_sec=6, min_text_len=20)
                finally:
                    try:
                        detach_submit_diag()
                    except Exception:
                        pass
                if submit_net_errors:
                    print(f"[Post-Submit Network/Console] Зафиксированы ошибки после Submit: {submit_net_errors[:3]}")

                post_wait_handoff = _check_and_handoff_url(
                    active_page.url,
                    allow_cross_domain=False,
                    record_submit_step={
                        "step": step,
                        "thought": thought,
                        "eid": eid,
                        "url_before": step_url_before,
                        "has_form_before": has_form_inputs,
                        "errors_before": cur_errors_count,
                        "element_meta": target_meta,
                        "opened_new_tab": opened_new_tab_this_step,
                    },
                )
                if post_wait_handoff is not None:
                    return post_wait_handoff

                newly_appeared_texts, diff_zoomed_b64 = _collect_submit_visual_diff_after(
                    active_page, submit_diff_before_ctx, step_url_before
                )
                if newly_appeared_texts:
                    print(f"[Post-Submit Diff] Новый текст на странице после Submit: {newly_appeared_texts[:4]}")

                def _run_proof_with_diff():
                    diff_tok = set_post_submit_diff_context(newly_appeared_texts, diff_zoomed_b64)
                    try:
                        return verify_submission_with_neural_proof(
                            client, model_name, active_page, vision_model=vision_model
                        )
                    finally:
                        reset_post_submit_diff_context(diff_tok)

                print("[Universal Agent] Запуск Post-submit визуального и DOM-аудита отправки...")
                audit_res = _run_proof_with_diff()
                if getattr(audit_res, "is_captcha", False):
                    print(f"[Universal Agent] Нейросеть обнаружила капчу ({getattr(audit_res, 'captcha_type', 'none')}): {audit_res.audit_reason}")
                    if check_and_solve_captcha(active_page, "Нейросеть зафиксировала капчу"):
                        active_page.wait_for_timeout(2000)
                        newly_appeared_texts, diff_zoomed_b64 = _collect_submit_visual_diff_after(
                            active_page, submit_diff_before_ctx, step_url_before
                        )
                        audit_res = _run_proof_with_diff()

                is_confirmed = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
                proof_quote = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
                audit_reason = audit_res.audit_reason if hasattr(audit_res, "audit_reason") else audit_res[2]
                is_already_applied = bool(getattr(audit_res, "is_already_applied", False))

                if (
                    not is_confirmed
                    and not is_already_applied
                    and not getattr(audit_res, "is_captcha", False)
                    and not getattr(audit_res, "has_validation_errors", False)
                    and getattr(audit_res, "is_pending", False)
                ):
                    print("[Universal Agent] Форма в процессе отправки (спиннер/ожидание ответа сайта) — ждём ещё 5 сек и перепроверяем...")
                    update_stream(action="Ожидание завершения отправки формой...", url=active_page.url, page=active_page)
                    active_page.wait_for_timeout(4500)
                    wait_for_page_hydration(active_page, timeout_sec=6, min_text_len=20)
                    pending_handoff = _check_and_handoff_url(
                        active_page.url,
                        allow_cross_domain=False,
                        record_submit_step={
                            "step": step,
                            "thought": thought,
                            "eid": eid,
                            "url_before": step_url_before,
                            "has_form_before": has_form_inputs,
                            "errors_before": cur_errors_count,
                            "element_meta": target_meta,
                            "opened_new_tab": opened_new_tab_this_step,
                        },
                    )
                    if pending_handoff is not None:
                        return pending_handoff
                    newly_appeared_texts, diff_zoomed_b64 = _collect_submit_visual_diff_after(
                        active_page, submit_diff_before_ctx, step_url_before
                    )
                    audit_res = _run_proof_with_diff()
                    is_confirmed = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
                    proof_quote = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
                    audit_reason = audit_res.audit_reason if hasattr(audit_res, "audit_reason") else audit_res[2]
                    is_already_applied = bool(getattr(audit_res, "is_already_applied", False))

                if is_already_applied and str(proof_quote or "").lower() != "none":
                    return _finish_applied_outcome(
                        f"SUBMIT id={eid}",
                        is_prior_applied=True,
                        proof_quote=proof_quote,
                        audit_reason=audit_reason,
                        element_meta=target_meta,
                        opened_new_tab=opened_new_tab_this_step,
                    )

                if is_confirmed and proof_quote.lower() != "none":
                    if used_submit_strategy:
                        try:
                            db.record_action_strategy_outcome(
                                active_page.url, "SUBMIT_CLICK", used_submit_strategy, success=True
                            )
                        except Exception:
                            pass
                    return _finish_applied_outcome(
                        f"SUBMIT id={eid}",
                        is_prior_applied=False,
                        proof_quote=proof_quote,
                        audit_reason=audit_reason,
                        element_meta=target_meta,
                        opened_new_tab=opened_new_tab_this_step,
                    )
                else:
                    if not getattr(audit_res, "is_pending", False) and not getattr(audit_res, "is_captcha", False):
                        if vision_confirmed_fields:
                            vision_confirmed_fields.clear()
                            vision_confirmed_meta.clear()
                        has_val_errs = bool(getattr(audit_res, "has_validation_errors", False))
                        last_submit_had_validation_errors = bool(has_val_errs or scoped_unfilled_req or scoped_error_items)
                        if active_page.url == step_url_before and has_form_inputs:
                            last_submit_rejected = True
                        last_submit_diff_texts = list(newly_appeared_texts[:5])
                        last_submit_net_errors = list(submit_net_errors[:5])
                        if not last_submit_had_validation_errors and used_submit_strategy:
                            session_failed_strategies.setdefault(
                                (target_sig, "SUBMIT_CLICK"), set()
                            ).add(used_submit_strategy)
                            try:
                                db.record_action_strategy_outcome(
                                    active_page.url,
                                    "SUBMIT_CLICK",
                                    used_submit_strategy,
                                    success=False,
                                    error_text=(submit_net_errors[0][:120] if submit_net_errors else "submit did not advance form"),
                                )
                            except Exception:
                                pass
                            remaining_submit_strats = [
                                s for s in STRATEGY_DEFAULTS.get("SUBMIT_CLICK", [])
                                if s not in session_failed_strategies.get((target_sig, "SUBMIT_CLICK"), set())
                            ]
                            if not remaining_submit_strats and active_page.url == step_url_before:
                                net_hint = f" ({submit_net_errors[0][:120]})" if submit_net_errors else ""
                                abort_msg = f"Форма не приняла отправку после перебора всех стратегий Submit{net_hint}"
                                print(f"[Universal Agent] Досрочная остановка: {abort_msg}")
                                record_step(
                                    step, thought, f"SUBMIT id={eid}", abort_msg, audit_reason,
                                    action_type="submit", url_before=step_url_before, url_after=active_page.url,
                                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                                    element_meta=target_meta, step_success=False, opened_new_tab=opened_new_tab_this_step,
                                )
                                _finalize_playbook_learning(
                                    client=client, model_name=model_name,
                                    entry_url=entry_url, final_url=active_page.url,
                                    trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                                    is_confirmed=False, dry_run=dry_run, steps_taken=step,
                                )
                                return False, abort_msg
                        if has_val_errs:
                            print(f"[Universal Agent] Сайт отклонил отправку (ошибки валидации) — передаём обратную связь агенту для исправления.")
                    if newly_appeared_texts:
                        diff_inline = " | ".join(newly_appeared_texts[:4])
                        latest_vision_observation = (
                            f"NEWLY APPEARED ON PAGE: {diff_inline}"
                            + (f" | {audit_reason}" if audit_reason else "")
                        )
                    elif audit_reason:
                        latest_vision_observation = audit_reason
                    record_step(
                        step, thought, f"SUBMIT id={eid}",
                        f"Submit was clicked, but verification did not find proof of submission yet ({audit_reason})",
                        audit_reason,
                        action_type="submit", url_before=step_url_before, url_after=active_page.url,
                        has_form_before=has_form_inputs, errors_before=cur_errors_count,
                        element_meta=target_meta, step_success=False, opened_new_tab=opened_new_tab_this_step,
                    )
        else:
            record_step(
                step, thought, f"{action.upper()} id={eid}", f"FAILED: {err_msg}", single_vis_summary or latest_vision_observation,
                action_type=step_action_type, url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                element_meta=target_meta, step_success=False, opened_new_tab=opened_new_tab_this_step,
            )
            latest_vision_observation = single_vis_summary
            last_action = action

        last_url = active_page.url

    _finalize_playbook_learning(
        client=client, model_name=model_name,
        entry_url=entry_url, final_url=active_page.url,
        trajectory_history=trajectory_history, used_playbooks=used_playbooks,
        is_confirmed=False, dry_run=dry_run, steps_taken=max_steps,
    )
    return False, f"Достигнут лимит шагов ({max_steps}) без подтверждения отправки"
