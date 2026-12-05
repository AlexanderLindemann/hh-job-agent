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
from typing import Tuple, Optional, Dict, Any, List

import db
from llm import (
    get_llm_client,
    safe_chat_completion,
    parse_general_json,
    build_candidate_knowledge_context,
    build_qa_knowledge_context,
    distill_ats_playbook,
    format_ats_playbook_for_prompt,
)
from captcha_solver import is_any_captcha_on_page, check_and_solve_captcha
from vision_inspector import diagnose_and_unblock_overlay, audit_submission_visual_proof, advise_stuck_agent_visually
from browser_streamer import get_active_streamer, update_stream, capture_page_screenshot
from dropdown_handler import select_dropdown_option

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
        return aria || '';
    }

    function findFieldError(el) {
        // 1. Проверяем браузерную валидацию HTML5 (универсально на уровне браузера на любом языке)
        if (el.validity && !el.validity.valid && el.validationMessage) {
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
        let cur = el;
        for (let depth = 0; depth < 3 && cur && cur !== document.body; depth++) {
            const p = cur.parentElement;
            if (!p || countFormControls(p) > 1) break;
            const errEls = p.querySelectorAll('[class*="error" i], [class*="invalid" i], [role="alert"], [class*="invalid-feedback" i], [class*="danger" i]');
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
            cur = p;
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
        try {
            if (typeof el.checkVisibility === 'function') {
                isVis = el.checkVisibility({
                    checkOpacity: !isToggle,
                    checkVisibilityCSS: true
                });
            } else {
                isVis = (el.offsetWidth > 0 || el.offsetHeight > 0 || el.getClientRects().length > 0);
            }
        } catch(e) {
            isVis = (el.offsetWidth > 0 || el.offsetHeight > 0);
        }

        const rect = el.getBoundingClientRect();
        let hasVisibleLabel = false;
        if (isToggle && (!isVis || rect.width <= 0 || rect.height <= 0)) {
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

        if (!isVis && !isFile && !hasVisibleLabel) continue;
        if (!isFile && !hasVisibleLabel && (rect.width <= 0 || rect.height <= 0)) continue;

        idx++;
        el.setAttribute('data-agent-id', String(idx));

        let text = (el.innerText || el.textContent || el.getAttribute('value') || el.getAttribute('placeholder') || '').trim().replace(/\\s+/g, ' ');
        if (text.length > 80) text = text.slice(0, 80) + '...';

        let label = findFieldLabel(el);
        let error = findFieldError(el);
        let type = el.getAttribute('type') || '';
        let placeholder = el.getAttribute('placeholder') || '';
        let name = el.getAttribute('name') || '';
        let expects = getExpectedType(el.tagName.toLowerCase(), type, label, placeholder, name);

        // Распознавание кастомных combobox / pickers (включая селекторы кода страны телефона и autocomplete select-инпуты)
        const placeholderRe = /^(select|choose|none|--|no selection|bitte wahlen|bitte wählen|выберите|выбрать|wybierz|sélectionner|seleccionar|kies|\\?)/i;
        const origTag = el.tagName.toLowerCase();
        const clsStr = (typeof el.className === 'string' ? el.className : '').toLowerCase();
        const phoneWrap = el.closest('.iti, .react-tel-input, .PhoneInput, [class*="phone-input" i], [class*="tel-input" i]');
        const isPhoneCountryPicker = Boolean(
            (phoneWrap && origTag !== 'input') ||
            clsStr.includes('selected-flag') ||
            clsStr.includes('phoneinputcountry') ||
            clsStr.includes('country-code')
        );
        const isAutocompleteSelectInput = Boolean(
            origTag === 'input' &&
            ['', 'text', 'search'].includes(typeLower) &&
            el.getAttribute('autocomplete') === 'off' &&
            placeholder && placeholderRe.test(placeholder.trim())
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
        let val = isToggle ? '' : (el.value || '');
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
        } else if (isCombobox && origTag === 'input' && !val) {
            const cbWrap = el.closest('[class*="control" i], [class*="select" i], [class*="combobox" i]') || el.parentElement;
            if (cbWrap && countFormControls(cbWrap) <= 1) {
                const chip = cbWrap.querySelector('[class*="single-value" i], [class*="singleValue" i], [class*="selected" i], [class*="chip" i]');
                if (chip && isNodeVisible(chip)) {
                    const chipTxt = (chip.innerText || chip.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (chipTxt && !placeholderRe.test(chipTxt)) {
                        val = chipTxt;
                    }
                }
            }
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
        const isReq = isFormControl && (
            el.hasAttribute('required') ||
            el.getAttribute('aria-required') === 'true' ||
            el.getAttribute('required') !== null ||
            el.getAttribute('data-tilda-req') === '1' ||
            el.getAttribute('data-required') === 'true' ||
            labelReq
        );
        const isChecked = el.checked || el.getAttribute('aria-checked') === 'true';
        const isDisabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled'));

        let isOptionButton = false;
        let groupRequired = false;
        let groupKey = '';
        let groupHasSelection = false;
        let optionSelected = false;
        if (origTag === 'button' && !isCombobox && !isToggle && typeLower !== 'submit' && text && text.length <= 40) {
            const optGrp = findQuestionLabelForButtonGroup(el);
            if (optGrp && optGrp.label && optGrp.label !== text) {
                isOptionButton = true;
                groupKey = optGrp.label.slice(0, 80);
                groupRequired = (
                    Boolean(optGrp.labelRequired) ||
                    optGrp.groupEl.getAttribute('aria-required') === 'true' ||
                    optGrp.label.includes('*')
                );
                optionSelected = isOptionButtonActive(el, optGrp.groupBtns);
                groupHasSelection = hasAnyButtonGroupDifference(optGrp.groupBtns);
            }
        }
        if (isToggle && origTag === 'input' && typeLower === 'radio') {
            const fs = el.closest('fieldset, [role="radiogroup"]');
            if (fs) {
                const qLbl = fs.querySelector('legend, label');
                if (qLbl && !qLbl.contains(el)) {
                    const qTxt = (qLbl.innerText || qLbl.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (qTxt && qTxt !== label && qTxt.length >= 4 && qTxt.length <= 240) {
                        label = `${qTxt}: ${label}`;
                        groupKey = qTxt.slice(0, 80);
                        groupRequired = isLabelElementRequired(qLbl) || fs.getAttribute('aria-required') === 'true' || isReq;
                        const peerRadios = Array.from(fs.querySelectorAll('input[type="radio"]'));
                        groupHasSelection = peerRadios.some(r => r.checked || r.getAttribute('aria-checked') === 'true');
                    }
                }
            }
        }

        const curScrollY = window.scrollY || window.pageYOffset || 0;
        const absY = Math.round(rect.top + curScrollY);
        const inViewport = (rect.top >= -50 && rect.bottom <= (window.innerHeight + 50));

        let href = '';
        if (origTag === 'a') {
            const rawHref = (el.getAttribute('href') || '').trim();
            if (rawHref && !rawHref.startsWith('javascript:')) {
                href = rawHref.split('?')[0].slice(0, 80);
            }
        }

        const inNavOrFooter = Boolean(el.closest('nav, header, footer'));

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
            expanded: isExpanded,
            checked: isChecked || optionSelected,
            disabled: isDisabled,
            required: isReq,
            isOptionButton: isOptionButton,
            groupRequired: groupRequired,
            groupKey: groupKey,
            groupHasSelection: groupHasSelection,
            error: error,
            expects: expects,
            isCombobox: isCombobox,
            options: options,
            inNavOrFooter: inNavOrFooter,
            y: absY,
            inViewport: inViewport
        });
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
        title: document.title || '',
        url: window.location.href || '',
        scrollInfo: {
            scrollY: curScrollY,
            viewportHeight: winHeight,
            scrollHeight: docHeight
        }
    };
}"""

def wait_for_page_hydration(page, timeout_sec: int = 8):
    """
    Ожидает исчезновения спиннеров/загрузчиков и гидратации динамических SPA через единый browser_resilience.
    """
    import browser_resilience
    browser_resilience.wait_for_page_ready(page, timeout_sec=timeout_sec, min_text_len=300)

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
        except Exception:
            continue

    return all_items, frame_map, all_alerts, scroll_info

def format_elements_for_llm(elements: List[dict], max_elements: int = 140, open_dropdown: Optional[dict] = None) -> str:
    if len(elements) <= max_elements:
        chosen = elements
    else:
        # Приоритизация элементов БЕЗ ключевых слов (на базе стандартной HTML-семантики):
        # 1. Поля формы: input, textarea, select, combobox, checkbox, radio, file
        # 2. Кнопки и триггеры действий: button, type=submit/button, role=button
        # 3. Элементы с реальными ошибками валидации или обязательные незаполненные поля
        critical_ids = set()
        
        for e in elements:
            tag = (e.get("tag") or "").lower()
            typ = (e.get("type") or "").lower()
            role = (e.get("role") or "").lower()
            
            # Поля ввода данных
            if tag in ("input", "textarea", "select", "combobox") or e.get("isCombobox") or typ in ("checkbox", "radio", "file"):
                critical_ids.add(e["id"])
            # Кнопки и триггеры действий (Submit, Next, Apply, Save и т.д. на любом языке)
            elif tag == "button" or typ in ("submit", "button") or role == "button":
                critical_ids.add(e["id"])
            # Прямые ссылки связи с рекрутером (Email / Telegram), чтобы не терялись в длинных страницах
            elif tag == "a" and any(p in (e.get("href") or "").lower() for p in ("mailto:", "t.me/", "telegram.me/", "tg://")):
                critical_ids.add(e["id"])
            # Ошибки и обязательные поля
            elif e.get("error") or e.get("required"):
                critical_ids.add(e["id"])
        
        # Добираем остальные элементы (ограничиваем опции открытого списка так, чтобы показать начало, середину и конец списка)
        chosen_ids = set(critical_ids)
        option_elems = [
            e for e in elements
            if e["id"] not in chosen_ids and ((e.get("role") or "").lower() == "option" or (e.get("tag") or "").lower() == "li")
        ]
        if len(option_elems) > 20:
            # Берём первые 10, 5 из середины и последние 5 (чтобы длинные списки вроде стран A..Z не скрывали конец алфавита)
            mid_start = max(10, (len(option_elems) // 2) - 2)
            sampled_opts = option_elems[:10] + option_elems[mid_start:mid_start + 5] + option_elems[-5:]
        else:
            sampled_opts = option_elems
        sampled_opt_ids = {e["id"] for e in sampled_opts}

        # Добираем остальные элементы:
        # 1) сначала все элементы основного контента страницы (вне nav/header/footer), чтобы длинное меню не обрезало <a href="...">Apply</a>!
        # 2) затем оставшиеся ссылки из nav/header/footer, если остался бюджет.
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
        # Сохраняем естественный порядок DOM (сверху вниз)
        chosen.sort(key=lambda x: x["id"])

    lines = []
    if open_dropdown:
        dd_total = open_dropdown.get("totalOptions", 0)
        dd_scroll = open_dropdown.get("isScrollable", False)
        dd_search = open_dropdown.get("hasSearchInput", False)
        lines.append(
            f"[OPEN DROPDOWN DETECTED]: {dd_total} options in DOM | "
            f"has_search_input={dd_search} | scrollable_container={dd_scroll} "
            f"(not all options may fit in viewport — use 'select' on the combobox to auto-search/scroll, "
            f"or type into the search input if present)."
        )
    for e in chosen:
        eid = e["id"]
        parts = [f"[{eid}] <{e['tag']}>"]
        if e.get("type"):
            parts.append(f"type='{e['type']}'")
        if e.get("href"):
            parts.append(f"href='{e['href']}'")
        if e.get("label"):
            parts.append(f"label='{e['label'][:70]}'")
        if e.get("isCombobox"):
            if e.get("expanded"):
                parts.append("[COMBOBOX_OPEN]")
            else:
                parts.append("[COMBOBOX_PICKER: CLICK or SELECT to choose option]")
        if e.get("expects"):
            parts.append(f"[EXPECTS: {e['expects']}]")
        if e.get("error"):
            parts.append(f"🚨 [ERROR: '{e['error'][:50]}']")
        if e.get("disabled"):
            parts.append("[DISABLED]")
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
            elif e.get("isCombobox") and e.get("placeholder"):
                parts.append(f"[UNSELECTED placeholder='{e['placeholder'][:40]}']")
            elif e.get("required"):
                parts.append("*REQUIRED_EMPTY*")
            if e.get("checked"):
                parts.append("[CHECKED]")
        if e.get("text") and e.get("text") != e.get("label"):
            parts.append(f"text='{e['text'][:50]}'")
        if e.get("options"):
            parts.append(f"options={e['options'][:6]}")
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

def load_config():
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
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

        # 1. Если основная страница сама уже содержит описание вакансии / кнопки / форму — не уходим в iframe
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

            # Проверяем видимый размер iframe, чтобы не переходить на скрытые 0x0/1x1 технические фреймы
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
                print(f"🌐 [Universal Agent] Обнаружен целевой iframe формы ({u[:80]}). Перенаправляем для чистого DOM...")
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
        # Возврат на уже посещённый ранее URL без появления формы — это пинг-понг, а не прогресс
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
        ):
            if not pb_key or not events_subset:
                return
            existing_rec = db.get_ats_playbook_by_key(pb_key)
            if scope != "full" and existing_rec and existing_rec.get("scope") == "full":
                return
            existing_pb = (existing_rec or {}).get("playbook")
            run_metrics = {
                "steps_taken": steps_taken,
                "outcome": outcome,
                "prev_avg_steps": (existing_rec or {}).get("avg_steps"),
                "prev_last_steps": (existing_rec or {}).get("last_steps"),
                "prev_success_count": (existing_rec or {}).get("success_count"),
                "prev_fail_count": (existing_rec or {}).get("fail_count"),
            }
            distilled = distill_ats_playbook(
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
                print(f"🧠 [Playbook Memory] Сохранён {scope}-плейбук '{pb_key}' (шагов: {steps_taken}, исход: {outcome})")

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
                _upsert_distilled(
                    f"domain:{form_domain}", form_domain, form_family,
                    "full", form_events, "success",
                    form_events[0].get("url_before") or final_url, final_url,
                )
                if form_family:
                    _upsert_distilled(
                        f"ats:{form_family}", form_domain, form_family,
                        "full", form_events, "success",
                        form_events[0].get("url_before") or final_url, final_url,
                    )
            elif form_domain:
                _upsert_distilled(
                    f"domain:{form_domain}", form_domain, form_family,
                    "full", trajectory_history, "success",
                    entry_url, final_url,
                )
                if form_family:
                    _upsert_distilled(
                        f"ats:{form_family}", form_domain, form_family,
                        "full", trajectory_history, "success",
                        entry_url, final_url,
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
            # Сохраняем уроки неудач на домене формы (например, jobs.ashbyhq.com / ats:ashby), если он не full
            form_domain, form_family = db.normalize_ats_domain_and_family(final_url)
            if form_domain:
                form_events = [
                    e for e in trajectory_history
                    if db.normalize_ats_domain_and_family(e.get("url_before"))[0] == form_domain
                    and (e.get("has_form_before") or e.get("has_form_after"))
                ]
                if form_events:
                    if f"domain:{form_domain}" not in upserted_keys:
                        _upsert_distilled(
                            f"domain:{form_domain}", form_domain, form_family,
                            "navigation", form_events, "partial",
                            form_events[0].get("url_before") or final_url, final_url,
                        )
                    if form_family and f"ats:{form_family}" not in upserted_keys:
                        _upsert_distilled(
                            f"ats:{form_family}", form_domain, form_family,
                            "navigation", form_events, "partial",
                            form_events[0].get("url_before") or final_url, final_url,
                        )

        for pb_key, meta in used_playbooks.items():
            if pb_key in upserted_keys:
                continue
            if is_confirmed and not dry_run:
                db.record_ats_playbook_outcome(pb_key, "success", steps_count=steps_taken)
            elif not is_confirmed:
                # Если navigation-плейбук реально открыл форму, не штрафуем его за ошибку на самой форме
                pb_scope = meta.get("scope", "full")
                if pb_scope == "navigation" and any(
                    (not e.get("has_form_before") and e.get("has_form_after")) or e.get("opened_new_tab")
                    for e in trajectory_history
                ):
                    db.record_ats_playbook_outcome(pb_key, "partial", steps_count=0)
                else:
                    db.record_ats_playbook_outcome(pb_key, "fail", steps_count=steps_taken)
    except Exception as e_learn:
        print(f"⚠️ [Playbook Memory] Ошибка сохранения опыта: {e_learn}")


def _perform_file_upload(active_page, target_frame, loc, target_el: dict, upload_path: str) -> Tuple[bool, str]:
    """
    Безопасно прикрепляет файл резюме к элементу формы:
    - Для <input type='file'> напрямую вызывает set_input_files.
    - Запрещает кликать по навигационным ссылкам <a href='...'>, <button type='submit'> или обычным <input>/<textarea>/<select>,
      чтобы галлюцинированный upload не перезагружал страницу и не сбрасывал заполненную форму.
    """
    if not upload_path or not os.path.exists(upload_path):
        return False, f"Resume file not found: {upload_path}"

    f_tag = (target_el.get("tag") or "").lower()
    f_type = (target_el.get("type") or "").lower()
    f_href = (target_el.get("href") or "").strip()

    if f_tag == "input" and f_type == "file":
        try:
            if target_el.get("label"):
                target_frame.locator(f'label:has-text("{target_el["label"][:30]}")').first.scroll_into_view_if_needed(timeout=1000)
        except Exception:
            pass
        loc.set_input_files(upload_path, timeout=5000)
        return True, "CV attached"

    if f_tag in ("input", "textarea", "select", "combobox"):
        return False, f"Element is <{f_tag} type='{f_type}'>, not a file input"

    if f_tag == "a" and f_href and not f_href.startswith("#"):
        return False, f"Element is a navigation link (href='{f_href}'), not a file upload trigger"

    if f_type == "submit":
        return False, "Element is a submit button, not a file upload trigger"

    file_input = target_frame.locator('input[type="file"]')
    if file_input.count() == 1:
        file_input.first.set_input_files(upload_path, timeout=5000)
        return True, "CV attached"

    if file_input.count() > 1:
        # Ищем ближайший input[type=file] в предках триггера
        for ancestor_depth in (1, 2, 3):
            try:
                scoped = loc.locator(f'xpath={"../" * ancestor_depth}input[@type="file"]').first
                if scoped.count() > 0:
                    scoped.set_input_files(upload_path, timeout=5000)
                    return True, "CV attached"
            except Exception:
                pass

    with active_page.expect_file_chooser(timeout=3000) as fc_info:
        loc.click(force=True)
    fc_info.value.set_files(upload_path)
    return True, "CV attached"


def _is_toggle_checked_in_dom(target_frame, eid: int) -> Optional[bool]:
    try:
        return target_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
            const el = _findAgentEl(id);
            if (!el) return null;
            if (typeof el.checked === 'boolean' && (el.tagName || '').toLowerCase() === 'input') {
                return el.checked;
            }
            return el.getAttribute('aria-checked') === 'true';
        }""", eid)
    except Exception:
        return None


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
    """
    Надёжно переключает checkbox / radio / role='checkbox' (включая 1x1px sr-only элементы),
    проверяя фактическое изменение состояния в DOM после действия.
    """
    cur_state = _is_toggle_checked_in_dom(target_frame, eid)
    if cur_state is not None and cur_state == want_checked:
        return True, "already checked" if want_checked else "already unchecked"

    # 0. Если передан скрытый aria-hidden companion <input> у Radix/shadcn/HeadlessUI — переключаем связанный [role="checkbox"|"radio"|"switch"]
    try:
        switched_via_peer = target_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
            const el = _findAgentEl(id);
            if (!el) return false;
            const st = window.getComputedStyle(el);
            const isHiddenPeer = el.getAttribute('aria-hidden') === 'true' || st.pointerEvents === 'none' || parseFloat(st.opacity || '1') <= 0.05;
            if (isHiddenPeer && el.parentElement) {
                const peer = el.parentElement.querySelector('[role="checkbox"], [role="radio"], [role="switch"]');
                if (peer) {
                    peer.scrollIntoView({block: 'center'});
                    peer.click();
                    return true;
                }
            }
            return false;
        }""", eid)
        if switched_via_peer and _is_toggle_checked_in_dom(target_frame, eid) == want_checked:
            return True, "checked" if want_checked else "unchecked"
    except Exception:
        pass

    # 1. Стандартный check/uncheck Playwright
    try:
        if want_checked:
            loc.check(timeout=1500, force=True)
        else:
            loc.uncheck(timeout=1500, force=True)
    except Exception:
        pass

    if _is_toggle_checked_in_dom(target_frame, eid) == want_checked:
        return True, "checked" if want_checked else "unchecked"

    # 2. Прямой JS el.click() (работает для 1x1 sr-only input и не задевает <a>-ссылки внутри <label>)
    try:
        target_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
            const el = _findAgentEl(id);
            if (el) {
                el.scrollIntoView({block: 'center'});
                el.click();
            }
        }""", eid)
    except Exception:
        pass

    if _is_toggle_checked_in_dom(target_frame, eid) == want_checked:
        return True, "checked" if want_checked else "unchecked"

    # 3. Клик по верхнему левому углу связанного <label> (индикатор чекбокса, вдали от ссылок)
    try:
        el_id = target_frame.evaluate("(id) => {\n" + _FIND_AGENT_EL_JS + "\nreturn _findAgentEl(id)?.id || '';\n}", eid)
        label_candidates = []
        if el_id:
            label_candidates.append(target_frame.locator(f'label[for="{el_id}"]').first)
        label_candidates.append(loc.locator("xpath=ancestor::label[1]").first)
        label_candidates.append(loc.locator("xpath=following-sibling::label[1]").first)
        for lbl_loc in label_candidates:
            try:
                if lbl_loc and lbl_loc.count() > 0:
                    lbl_loc.scroll_into_view_if_needed(timeout=1000)
                    lbl_loc.click(position={"x": 6, "y": 6}, timeout=1500, force=True)
                    if _is_toggle_checked_in_dom(target_frame, eid) == want_checked:
                        return True, "checked" if want_checked else "unchecked"
            except Exception:
                pass
    except Exception:
        pass

    if _is_toggle_checked_in_dom(target_frame, eid) == want_checked:
        return True, "checked" if want_checked else "unchecked"

    # 4. Обычный force-click по самому элементу (для кастомных role="checkbox")
    try:
        loc.click(timeout=1500, force=True)
    except Exception:
        pass

    final_state = _is_toggle_checked_in_dom(target_frame, eid)
    if final_state == want_checked:
        return True, "checked" if want_checked else "unchecked"
    return False, f"Checkbox state remained {final_state} (wanted {want_checked})"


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
            return { h1: h1Text, text: parts.join(' ').slice(0, 900) };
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
        snippet = re.sub(r"\s+", " ", raw_body_text).strip()[:900]
    except Exception:
        snippet = ""
    return h1_str, snippet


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
    outcome_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Автономный ReAct-агент: воспринимает страницу, анализирует семантическое дерево
    и последовательно заполняет и отправляет отклик на ЛЮБОМ сайте вне зависимости от языка.
    Переиспользует единую базу знаний (build_candidate_knowledge_context / build_qa_knowledge_context)
    и визуальный аудит формы (form_auditor.audit_step_visually), как в LinkedIn.
    """
    cfg = load_config()
    client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    vision_model = cfg.get("vision_model", "qwen2.5-vl-7b-instruct")

    effective_lang = _detect_effective_lang(page, vacancy_title, company, cover_letter, explicit_lang=lang)
    is_ru = (effective_lang == "ru")

    email = candidate_cfg.get("email", "contact.lindemann@gmail.com")
    if is_ru:
        phone = candidate_cfg.get("phone_ru_raw", candidate_cfg.get("phone_ru", "+79505421842"))
        phone_digits = "9505421842"
    else:
        phone = candidate_cfg.get("phone_vn_raw", candidate_cfg.get("phone_vn", "+84833018523"))
        phone_digits = "833018523"
    name_en = candidate_cfg.get("name_en", "Aleksandr Lindemann")
    name_ru = candidate_cfg.get("name", "Александр Линдеманн")
    parts_en = name_en.split(None, 1)
    first_name_en = parts_en[0] if parts_en else "Aleksandr"
    last_name_en = parts_en[1] if len(parts_en) > 1 else "Lindemann"
    parts_ru = name_ru.split(None, 1)
    first_name_ru = parts_ru[0] if parts_ru else "Александр"
    last_name_ru = parts_ru[1] if len(parts_ru) > 1 else "Линдеманн"
    first_name = first_name_ru if is_ru else first_name_en
    last_name = last_name_ru if is_ru else last_name_en

    linkedin = candidate_cfg.get("linkedin", "https://linkedin.com/in/aleksandr-lindemann")
    github = candidate_cfg.get("github", "https://github.com/AlexanderLindemann")
    portfolio = candidate_cfg.get("portfolio", "https://aleksandrs.store")
    cv_url = candidate_cfg.get("cv_url") or (portfolio.rstrip("/") + "/cv" if portfolio else "https://aleksandrs.store/cv")

    from llm import load_qa_answers
    qa_cfg = load_qa_answers()

    dossier_context = build_candidate_knowledge_context(candidate_cfg, lang=effective_lang)
    qa_context = build_qa_knowledge_context(qa_cfg, lang=effective_lang, max_items=None)

    curr_url_l = (page.url or "").lower()
    if "max.ru" in curr_url_l:
        return False, "Сайт требует использования мессенджера MAX, который недоступен у соискателя (отклик пропущен)."

    trajectory_history: List[dict] = []
    latest_vision_observation: str = ""
    pending_step_event: Optional[dict] = None
    visited_urls: set = set()
    if page.url:
        visited_urls.add(page.url)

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

    print(f"\n🧠 [Universal Agent] Старт автономного отклика на: {page.url} (язык: {effective_lang.upper()})...")
    print(f"🎯 Кандидат: {name_en} ({email}) | Вакансия: '{vacancy_title}' ({company}) | Режим: {'DRY RUN' if dry_run else 'LIVE'}")

    active_page = page
    streamer = get_active_streamer()
    if streamer and active_page and active_page.context:
        try:
            if streamer.active_page != active_page:
                streamer.attach(active_page, active_page.context)
        except Exception:
            pass
    update_stream(action=f"🧠 Universal Agent: анализ {company or active_page.url[:40]}...", url=active_page.url, page=active_page)

    resolve_iframe_wrapper_if_needed(active_page)
    if streamer and active_page and active_page.context and streamer.active_page != active_page:
        try:
            streamer.attach(active_page, active_page.context)
        except Exception:
            pass

    entry_url = active_page.url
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
                f"📚 [Playbook Memory] Загружен опыт для '{dom}': "
                f"{rec['playbook_key']} (scope={rec.get('scope')}, "
                f"успехов={rec.get('success_count', 0)}, ср. шагов={rec.get('avg_steps', 0)})"
            )
        return rec

    _get_playbook_for_url(entry_url)

    # Запоминаем вкладки, существовавшие до старта отклика (чтобы случайно не закрыть родительскую вкладку поиска)
    caller_pages = set(active_page.context.pages) if (active_page and active_page.context) else set()

    last_action = ""
    last_url = active_page.url

    for step in range(1, max_steps + 1):
        if streamer:
            try:
                streamer.process_interactions(active_page)
            except Exception:
                pass

        # Закрываем только случайные всплывающие pop-up вкладки, открытые этим сторонним сайтом во время отклика
        if active_page.context and len(active_page.context.pages) > len(caller_pages):
            for extra_p in list(active_page.context.pages):
                if extra_p != active_page and extra_p not in caller_pages and not extra_p.is_closed():
                    try:
                        extra_p.close()
                    except Exception:
                        pass

        wait_for_page_hydration(active_page, timeout_sec=8)

        if on_known_platform_redirect is not None:
            try:
                from platform_router import detect_platform
                cur_plat = detect_platform(active_page.url)
                if cur_plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max"):
                    print(f"🔀 [Universal Agent -> Router] Страница перешла на известную площадку ({cur_plat}): {active_page.url}. Передаём управление роутеру...")
                    return on_known_platform_redirect(active_page.url)
            except Exception as e_redir:
                print(f"⚠️ [Universal Agent] Ошибка передачи редиректа в роутер: {e_redir}")

        # 0. Автоматическая визуальная диагностика и снятие блокирующих оверлеев / cookie-баннеров (Vision)
        # Запускаем на шаге 1 только если в DOM присутствуют модалки/оверлеи/cookie-баннеры (иначе экономим ~25с;
        # при перехвате клика оверлей всё равно будет снят через fallback).
        if step == 1:
            has_potential_overlay = False
            try:
                has_potential_overlay = bool(active_page.evaluate("""() => {
                    const els = Array.from(document.querySelectorAll(
                        'dialog[open], [role="dialog"], [aria-modal="true"], ' +
                        '[class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i], ' +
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
                }"""))
            except Exception:
                has_potential_overlay = True
            if has_potential_overlay:
                print("🛡️ [Universal Agent] Обнаружен потенциальный оверлей/баннер — проверяем через Vision...")
                update_stream(action="🛡️ Проверка и закрытие оверлеев / cookie-баннеров...", url=active_page.url, page=active_page)
                unblocked, unblock_msg = diagnose_and_unblock_overlay(active_page, client, vision_model)
                if unblocked:
                    print(f"🎉 [Universal Agent] {unblock_msg}")
                    record_step(
                        step, "Dismissed blocking overlay/cookie banner via Vision",
                        "VISION_UNBLOCK", unblock_msg, unblock_msg,
                        action_type="overlay_unblock", url_before=active_page.url, url_after=active_page.url,
                        step_success=True,
                    )
                    # Очищаем наблюдение, чтобы LLM не пыталась повторно нажимать уже снятый баннер
                    latest_vision_observation = ""
                    active_page.wait_for_timeout(1000)
                elif unblock_msg and unblock_msg.startswith("[MANDATORY_LOGIN]"):
                    latest_vision_observation = unblock_msg

        # 1. Проверяем РЕАЛЬНУЮ капчу (без ложных срабатываний на невидимые enterprise бейджи)
        has_captcha, cap_reason = is_any_captcha_on_page(active_page)
        if has_captcha:
            print(f"⚠️ [Universal Agent] Обнаружена реальная капча: {cap_reason}")
            try:
                check_and_solve_captcha(active_page, f"Universal Agent Step {step}")
            except Exception as e_c:
                print(f"⚠️ [Universal Agent] Ошибка модуля капчи: {e_c}")

        # 2. Извлекаем семантическое состояние и пространственные координаты скролла
        elements, frame_map, alerts, scroll_info = extract_semantic_state(active_page)
        if len(elements) <= 5:
            active_page.wait_for_timeout(3500)
            elements, frame_map, alerts, scroll_info = extract_semantic_state(active_page)

        has_form_inputs = any(
            (e.get("tag") or "").lower() in ("input", "textarea", "select", "combobox")
            or e.get("isCombobox")
            or (e.get("type") or "").lower() in ("file", "checkbox", "radio", "email", "tel", "text", "url")
            for e in elements
        )
        cur_errors_count = sum(1 for e in elements if e.get("error"))
        if pending_step_event is not None:
            pending_step_event["url_after"] = active_page.url
            pending_step_event["has_form_after"] = has_form_inputs
            pending_step_event["errors_after"] = cur_errors_count
            pending_step_event["is_progress"] = _compute_step_progress(pending_step_event, visited_urls=visited_urls)
            if active_page.url:
                visited_urls.add(active_page.url)
            pending_step_event = None

        # 3. Мультимодальная проверка доказательства отправки (Visual Proof of Submission)
        # Запускаем после финальной отправки (если сменился URL) либо после advancing_click,
        # если на открывшейся странице НЕТ полей формы (например, 1-клик отклик без анкеты).
        should_check_proof = (
            step > 1 and (
                (last_action == "submit" and active_page.url != last_url) or
                (last_action == "advancing_click" and not has_form_inputs) or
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
                print(f"🎉 [Universal Agent] Нейросеть подтвердила успешную отправку!\n   Доказательство: '{proof_quote}'\n   Причина: {audit_reason}")
                return True, f"Отклик успешно отправлен и подтвержден доказательством: {proof_quote}"
            elif audit_reason and audit_reason.strip() and audit_reason.strip().lower() != "none":
                if last_action == "submit" or not has_form_inputs:
                    latest_vision_observation = audit_reason.strip()

        # Расчет пространственного положения страницы и необходимости скролла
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

        # Если на странице практически нет элементов и Vision еще не смотрел на этом шаге — получаем визуальное состояние
        if len(elements) <= 3 and not latest_vision_observation and not should_check_proof and step > 1 and last_action in ("submit", "advancing_click"):
            _, _, audit_reason = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
            if audit_reason and audit_reason.strip() and audit_reason.strip().lower() != "none":
                latest_vision_observation = audit_reason.strip()

        formatted_elements = format_elements_for_llm(elements, open_dropdown=scroll_info.get("openDropdown"))
        print(f"\n🌐 [Universal Agent] Шаг {step} | URL: {active_page.url[:80]} | Элементов: {len(elements)} | Скролл: {cur_y}/{doc_h}px ({scroll_pct}%)")
        update_stream(action=f"🤖 Шаг {step}/{max_steps}: анализ формы ({len(elements)} эл.)...", url=active_page.url, page=active_page)

        # Детектор зацикливания (stagnation): подсчет подряд идущих шагов без реального прогресса DOM/URL
        stagnation_streak = 0
        for prev_ev in reversed(trajectory_history):
            if prev_ev.get("is_progress"):
                break
            stagnation_streak += 1

        if stagnation_streak >= 2 and stagnation_streak % 2 == 0:
            # Скроллим к первому незаполненному обязательному полю/группе или кнопке submit, чтобы Vision видел проблему
            try:
                focus_el = (
                    next(
                        (
                            e for e in elements
                            if e.get("error")
                            or (e.get("required") and not e.get("value") and not e.get("checked"))
                            or (e.get("isOptionButton") and e.get("groupRequired") and not e.get("groupHasSelection"))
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
            vis_advice = advise_stuck_agent_visually(
                active_page, client, vision_model=vision_model, failed_context=recent_summary
            )
            if vis_advice:
                latest_vision_observation = (
                    f"{latest_vision_observation} | Visual Advisor: {vis_advice}"
                    if latest_vision_observation
                    else vis_advice
                )

        # Выделяем критические ошибки валидации и предупреждение о зацикливании
        error_items = [e for e in elements if e.get("error")]
        error_notice = ""
        if error_items:
            err_descs = [f"- Element [{e['id']}] '{e.get('label')}': {e.get('error')}" for e in error_items[:5]]
            error_notice = "🚨 CRITICAL FORM VALIDATION ERRORS THAT MUST BE RESOLVED:\n" + "\n".join(err_descs) + "\n"
        if last_action == "noop_scroll":
            error_notice += "🚨 CRITICAL: Previous SCROLL did nothing because the page cannot scroll further in that direction. DO NOT return action 'scroll'! Click the Submit button or interact with visible fields.\n"
        if stagnation_streak >= 2:
            last_failed_acts = [f"Step {ev.get('step')}: {ev.get('action')} -> {ev.get('result')}" for ev in trajectory_history[-min(stagnation_streak, 3):]]
            error_notice += (
                f"🚨 STAGNATION ALERT ({stagnation_streak} consecutive steps with NO progress):\n"
                + "\n".join(f"  * {line}" for line in last_failed_acts)
                + "\nDO NOT repeat the exact same failing action! Change strategy: use direct action 'check' / 'click' / 'select' with exact 'element_id', press Escape if an unwanted dropdown is open, or consult Latest Vision Observation above.\n"
            )

        # Формируем читаемую историю траектории выполнения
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

        # 4. Формируем промпт агенту (единая база знаний и полная независимость от языка сайта)
        current_playbook_rec = _get_playbook_for_url(active_page.url)
        playbook_context = format_ats_playbook_for_prompt(current_playbook_rec)

        has_file_upload = any(
            (e.get("type") or "").lower() == "file" or e.get("expects") == "RESUME_FILE"
            for e in elements
        )
        batch_upload_example = (
            f'         {{"element_id": <file_input_id>, "action": "upload", "value": "{pdf_path}"}},\n'
            if has_file_upload else ""
        )
        form_inputs_status = (
            "PRESENT (fill all required form fields — or if this is a multi-vacancy portal listing a specific matching role, open that vacancy first)"
            if has_form_inputs else
            "NONE (click the Apply button/link for the matching vacancy — or if no Apply button/form exists, click a direct recruiter contact link like mailto: or t.me/)"
        )

        prompt = f"""You are an autonomous job applicant agent acting on behalf of Aleksandr Lindemann.
Your goal is to apply for the vacancy "{vacancy_title}" at "{company}".
IMPORTANT: The website, form labels, buttons, dropdown options, and notices may be in ANY language (English, Russian, German, Polish, French, Spanish, Dutch, etc.). Understand every element semantically regardless of language.

QUICK CONTACT REFERENCE (Current site language profile: {effective_lang.upper()}):
- Full Name (RU): {name_ru} | First Name (RU): {first_name_ru} | Last Name (RU): {last_name_ru}
- Full Name (EN): {name_en} | First Name (EN): {first_name_en} | Last Name (EN): {last_name_en}
- Preferred Name for this form ({effective_lang.upper()}): First Name="{first_name}", Last Name="{last_name}", Full Name="{name_ru if is_ru else name_en}"
- Email: {email}
- Phone: {phone} (local digits without country code: {phone_digits})
- Resume File (for upload): {pdf_path}
- Resume / CV URL (Ссылка на резюме): {cv_url}
- Portfolio / Website URL: {portfolio}
- LinkedIn URL: {linkedin} | GitHub URL: {github}
- Motivation / Cover Letter:
{cover_letter}

{dossier_context}

{qa_context}

PAGE CONTEXT:
- Title: "{page_title_str}"
- Main Heading (H1): "{page_h1_str or 'None'}"
- URL: "{active_page.url}"
- Form Inputs on Page: {form_inputs_status}
- File Upload Field in DOM: {"PRESENT ([EXPECTS: RESUME_FILE])" if has_file_upload else "NONE (do NOT use action 'upload' — pass resume URL instead if asked for links/CV)"}
- Agent Turn: {step} of {max_steps} max allowable turns (internal turn counter, not the website's step count)
- Page Height: {doc_h}px, Viewport: {win_h}px
- Scroll Position: {cur_y}px / {doc_h}px ({scroll_pct}% scrolled)
- Scroll Guidance: {scroll_guidance}
- Page Alerts / Notices: {alerts if alerts else 'None'}
- Visible Page Text Excerpt: "{page_text_snippet or 'None'}"
- Latest Vision Observation: {latest_vision_observation if latest_vision_observation else 'None'}

LEARNED SITE PLAYBOOK (EXPERIENCE FROM PREVIOUS RUNS ON THIS SITE/ATS):
{playbook_context}

EXECUTION TRAJECTORY (ALL PREVIOUS STEPS LOG):
{formatted_trajectory}

{error_notice}
INTERACTIVE ELEMENTS:
{formatted_elements}

DECISION RULES:
0. NO REGISTRATION OR LOGIN ON EXTERNAL SITES (HIGHEST PRIORITY):
   - NEVER register an account, create a password, fill a sign-up/login form, or click OAuth/SSO login buttons ("Sign in with Google", "Войти", "Зарегистрироваться", etc.).
   - If you clearly understand that applying on this website REQUIRES authentication, logging in, creating an account, or completing a registration procedure (either immediately on the landing page, in a modal, or after clicking "Apply" on a previous step — e.g. a login wall, "Sign in / Create account to apply", a registration form with password fields, or "Чтобы откликнуться, войдите/зарегистрируйтесь"):
     Set `"action": "skip_auth"`, `"requires_auth_or_registration": true`, and explain why in `"thought"`.
   - IMPORTANT DISTINCTION: Do NOT return `"skip_auth"` merely because there is an optional "Sign In" / "Login" link in the site header/navigation bar or an optional "Apply with LinkedIn" button if a direct guest application form (Name, Email, Resume, Submit) OR a guest Apply button ("Apply now", "Apply without registration", "Откликнуться") is available without logging in!
0.5. LEARNED SITE PLAYBOOK (IF PRESENT):
   - If LEARNED SITE PLAYBOOK above lists navigation, form-filling, or submit hints from previous runs, follow them directly to minimize wasted steps (unless the current DOM/page clearly differs from the playbook, or unless following it would lead to registration/login).
1. TRAJECTORY & DEADLOCK REFLECTION:
   - Review the EXECUTION TRAJECTORY above carefully!
   - If actions are repeatedly failing, form elements are missing, or the page is stuck on an error, WAF challenge, or CAPTCHA without active application form fields:
     Set action to "abort" and explain the deadlock in "thought".
   - If the vacancy is already closed or the page is broken: Set action to "abort".
2. INITIAL NAVIGATION vs FORM FILLING (STRICT PRIORITY):
   - PRIORITY A — APPLICATION FORM PRESENT: If INTERACTIVE ELEMENTS already contain an application form (Name, Email, Phone, Resume, Consent, Submit) AND Main Heading (H1) / URL already corresponds to the target role (or there is no specific job-title link better matching "{vacancy_title}"), FILL THE FORM IMMEDIATELY using `batch_fill`! NEVER leave an active application form page by clicking header/footer/category links (e.g. "Fintech", "E-Com", "About", "Blog").
   - PRIORITY B — MULTI-VACANCY CAREERS DIRECTORY: Only when you are on a general careers listing page (no specific vacancy H1) that displays multiple explicit JOB TITLE links (e.g. "Java Developer", "Frontend Developer", "QA Engineer") and one job-title link closely matches "{vacancy_title}", click that specific job link (`"is_advancing": true, "is_final_submit": false`). Otherwise, if the page has a general/custom application form, fill that form via `batch_fill`.
   - PRIORITY C — SINGLE VACANCY PAGE WITHOUT FORM: If you are on a job description page with NO form inputs yet, first click the primary interactive Apply button/link for THIS vacancy (e.g. "Apply", "Apply Now", "Откликнуться", "Bewerben") that leads to an application form or portal (`"is_advancing": true, "is_final_submit": false`). ONLY if there is NO web application form and NO non-email Apply button, click a direct recruiter contact link (`mailto:...`, `https://t.me/...`, `https://telegram.me/...`, `tg://...`) in INTERACTIVE ELEMENTS.
3. BATCH FILL (STRONGLY RECOMMENDED FOR FORM FIELDS):
   - When multiple input fields, textareas, file uploads, checkboxes, or selects are present on the form:
     Fill ALL of them in a SINGLE STEP using action "batch_fill" with the "fields" array!
     ONLY include `"action": "upload"` when a file input (`[EXPECTS: RESUME_FILE]` or `type='file'`) or an explicit Upload/Attach CV button is actually listed in INTERACTIVE ELEMENTS. NEVER invent an upload action on navigation links or unrelated elements!
     For long motivation / cover letter / "about me" fields, you MAY pass "{{{{COVER_LETTER}}}}" as the value — it will automatically expand to the full prepared cover letter verbatim (saving tokens and avoiding JSON truncation).
     Do NOT fill OPTIONAL (non-required) company-specific or open-ended fields (e.g. "Have you built anything in <Product>?", "Additional notes") with placeholder junk like "N/A", "None", or "-" — simply OMIT optional fields when the candidate has no genuine answer!
     Example (replace `<...>` with real `id`s from INTERACTIVE ELEMENTS):
     {{
       "thought": "Fill all visible form fields and accept consent in one batch.",
       "action": "batch_fill",
       "fields": [
         {{"element_id": <name_id>, "value": "{name_en if not is_ru else name_ru}"}},
         {{"element_id": <message_id>, "value": "{{{{COVER_LETTER}}}}"}},
         {{"element_id": <phone_id>, "value": "{phone}"}},
         {{"element_id": <email_id>, "value": "{email}"}},
{batch_upload_example}         {{"element_id": <consent_id>, "action": "check", "value": "true"}}
       ]
     }}
4. SCROLL ACTION:
   - If form fields, questions, or the submit button are located further down the page (check [y=...px] or Scroll Guidance):
     Use action "scroll" with "direction": "down" | "bottom" | "up" | "top" (or "element_id": <id>).
   - NEVER repeat "scroll" down/bottom when Scroll Position is already 100% scrolled (or when a previous scroll did not change position). If the target button is above the viewport, scroll "top" or "up".
5. FIX VALIDATION ERRORS FIRST: Any field marked with 🚨 [ERROR: ...] or reported by Vision Observation must be fixed immediately!
6. COMBOBOXES, DROPDOWNS & COUNTRY SELECTION (MULTI-STEP AWARE):
   - Fields with <combobox>, [COMBOBOX_PICKER], [COMBOBOX_OPEN], or <select> often hold large lists (countries, phone codes, locations) that work as a MULTI-STEP interaction:
     * Clicking/opening the field reveals a popup list (sometimes with a search input, sometimes without search requiring scrolling inside the popup because not all options fit in the visible box).
     * When you use action "select" with `"element_id"` and `"value"`, the executor opens the picker, types into a search box if one appears, or scrolls through the full scrollable list to click the option and verify the field changed.
     * Alternatively, you can "click" the combobox first to open it, inspect `[OPEN DROPDOWN DETECTED]` and the revealed search input or options, and then "fill" the search input or "click"/"select" an option on the next step.
     * If a previous "select" reported `Available options: [...]` because the target option does not exist in that list, NEVER repeat the same missing value — immediately pick a matching valid option from the reported `Available options`!
     * For location / city autocomplete fields (e.g. `Select location`), typing only a country name may yield 0 options — if an autocomplete yields 0 options, search by a specific **city name** from the candidate profile (e.g. "Da Nang", "Ho Chi Minh", "Hanoi") or "Remote", and ALWAYS click/select a dropdown option rather than leaving plain typed text!
   - COUNTRY SELECTION RULE (CRITICAL):
     * For foreign / international / English-language vacancies: prefer **Vietnam** (`Vietnam`, `Viet Nam`, `Вьетнам`, `+84`) if present in the options.
     * For Russian / Russian-language vacancies (without foreign relocation): prefer **Russia** (`Russia`, `Russian Federation`, `Россия`, `+7`) if present in the options.
     * FALLBACK RULE: If **neither** the preferred country nor Russia/Vietnam is present in the dropdown's available options (e.g. a regional EU-only list), select **ANY valid available option** from the list (for example, the first valid country listed) rather than leaving the field unselected!
7. FORMAT TYPES & FIELD MAPPING:
   - NAME FIELDS: Use the form language ({effective_lang.upper()}: First Name="{first_name}", Last Name="{last_name}"). When separate First Name ("Имя") and Last Name ("Фамилия") inputs exist, put ONLY "{first_name}" in First Name and ONLY "{last_name}" in Last Name — NEVER put the full name into First Name!
   - [EXPECTS: URL] & LINK FIELDS: Match the field's meaning! For a Resume/CV link ("Ссылка на резюме", "Resume link", "CV URL"), ALWAYS fill {cv_url} (NEVER GitHub). For LinkedIn, fill {linkedin}. For GitHub / Social links ("Ссылки на соцсети"), fill {github} (or {linkedin}). For generic Website/Portfolio, fill {portfolio}. NEVER write "yes"/"no".
   - [EXPECTS: RESUME_FILE]: Use action 'upload' to attach {pdf_path}.
   - [EXPECTS: EMAIL]: Fill {email}.
   - [EXPECTS: PHONE]: If a separate "Phone country code" combobox/dropdown exists next to the phone field, ALWAYS select the matching country (`Vietnam` / `+84` for international, `Russia` / `+7` for RU) in that dropdown FIRST (before filling the phone number in `batch_fill`), and then fill {phone} (or {phone_digits} if country code is already shown in the selector).
8. CONSENT CHECKBOXES: Check affirmative consent/privacy checkboxes; leave optional newsletter/marketing checkboxes unchecked.
9. AVOID LOOPS & PROCEED TO SUBMIT:
   - If fields are already filled (marked [FILLED: ...]) or checked ([CHECKED]), DO NOT re-fill them!
   - Do NOT invent or scroll looking for Q&A questions (e.g. test readiness, salary, relocation) that are not present in INTERACTIVE ELEMENTS. Only answer questions that actually appear on the form.
   - If clicking a button to open the form or go to the next step (Next / Continue / Далее / Weiter / Dalej / Suivant), set `"is_advancing": true` and `"is_final_submit": false`.
   - When all required fields are filled and the final Submit button (Submit / Send / Отправить / Absenden / Wyślij / Envoyer) is visible and NOT `[DISABLED]`, click it IMMEDIATELY and set `"is_advancing": true` and `"is_final_submit": true`!
   - CRITICAL: Set `"is_final_submit": true` ONLY when `element_id` IS the final Submit button itself — NEVER set `"is_final_submit": true` when clicking a Yes/No option button, radio, checkbox, or field!
   - If the Submit button is marked `[DISABLED]`, do NOT click it — inspect which required field, autocomplete dropdown selection, file upload, or consent checkbox is still incomplete/unselected and fix it first!
10. SCREENING QUESTIONS & FORM VALUES:
   - ALWAYS consult the CANDIDATE DOSSIER & VERIFIED Q&A KNOWLEDGE BASE above (including rules on location, phone, salary, notice period, visa, and take-home tests).

Respond strictly in valid JSON:
{{
  "thought": "<concise reflection on trajectory and reasoning for this step>",
  "action": "batch_fill" | "click" | "fill" | "upload" | "select" | "check" | "scroll" | "wait" | "skip_auth" | "abort",
  "requires_auth_or_registration": false | true,
  "element_id": <int or null>,
  "value": "<text to fill, option to select, direction to scroll, or empty>",
  "fields": [
    {{"element_id": <int>, "value": "<val>", "action": "fill" | "upload" | "check" | "select"}}
  ],
  "direction": "down" | "bottom" | "up" | "top",
  "is_advancing": false | true,
  "is_final_submit": false | true
}}
"""

        # На обычных шагах используем быстрый режим (reasoning_effort="none", т.к. рассуждение уже идет в JSON-поле "thought").
        # При затяжном зацикливании (stagnation_streak >= 3) включаем reasoning_effort="low" для выхода из тупика;
        # если с reasoning модель упёрлась в лимит токенов и не выдала JSON — сразу повторяем один раз без reasoning.
        use_reasoning = bool(stagnation_streak >= 3)
        decision = None
        raw_text = ""
        try:
            resp = safe_chat_completion(
                client=client,
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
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
                print(f"⚠️ [Universal Agent] Шаг {step}: JSON не распарсился в режиме reasoning — повторяем быстро с reasoning_effort='none'...")
                resp_fb = safe_chat_completion(
                    client=client,
                    model=model_name,
                    messages=[{"role": "user", "content": prompt}],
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
            print(f"⚠️ [Universal Agent] Ошибка LLM: {e_llm}")
            record_step(step, "LLM communication error", "RETRY", f"Error: {e_llm}", latest_vision_observation)
            latest_vision_observation = ""
            last_action = "retry"
            last_url = active_page.url
            continue

        if not decision or "action" not in decision:
            print(f"⚠️ [Universal Agent] Некорректный ответ LLM на шаге {step}: {raw_text[:100]}")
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

        print(f"🤖 [Шаг {step}] Действие: {action.upper()} (id={eid}, val={val!r}) | Мысль: {thought}")
        update_stream(action=f"🤖 Шаг {step}: {action.upper()} — {thought[:75]}", url=active_page.url, page=active_page)

        step_url_before = active_page.url
        opened_new_tab_this_step = False

        if action == "skip_auth" or requires_auth_or_reg:
            skip_reason = f"Требуется авторизация/регистрация — пропущено для ручного отклика: {thought}"
            print(f"⏭️ [Universal Agent] {skip_reason}")
            update_stream(action=f"⏭️ Пропущено (нужна регистрация/авторизация): {thought[:60]}", url=active_page.url, page=active_page)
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

        if action == "abort":
            print(f"🛑 [Universal Agent] Нейросеть приняла семантическое решение прекратить отклик: {thought}")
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
            print(f"⏳ [Universal Agent] Ожидание гидратации страницы по решению нейросети ({thought})...")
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

        # ---------------------------------------------------------
        # ДЕЙСТВИЕ: Скролл страницы (SCROLL)
        # ---------------------------------------------------------
        if action == "scroll":
            last_action = "scroll"
            scroll_dir = str(decision.get("direction") or val or "down").lower().strip()
            if eid and eid in frame_map:
                try:
                    loc = frame_map[eid].locator(f'[data-agent-id="{eid}"]').first
                    loc.scroll_into_view_if_needed(timeout=2500)
                    print(f"📜 [Universal Agent] Проскроллено к элементу id={eid}")
                    record_step(
                        step, thought, f"SCROLL id={eid}", f"Scrolled element id={eid} into view", "",
                        action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                        errors_before=cur_errors_count, step_success=True,
                    )
                except Exception as e_sc:
                    record_step(
                        step, thought, f"SCROLL id={eid}", f"Scroll error: {e_sc}", "",
                        action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                        errors_before=cur_errors_count, step_success=False,
                    )
            else:
                if scroll_dir in ("bottom", "end"):
                    active_page.evaluate("() => window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")
                elif scroll_dir in ("top", "start"):
                    active_page.evaluate("() => window.scrollTo({top: 0, behavior: 'smooth'})")
                elif scroll_dir == "up":
                    active_page.evaluate("() => window.scrollBy({top: -Math.round(window.innerHeight * 0.75), behavior: 'smooth'})")
                else:  # down
                    active_page.evaluate("() => window.scrollBy({top: Math.round(window.innerHeight * 0.75), behavior: 'smooth'})")
                active_page.wait_for_timeout(800)
                new_y = active_page.evaluate("() => Math.round(window.scrollY)")
                max_y = active_page.evaluate("() => Math.round(document.body.scrollHeight)")
                if new_y is not None and abs(int(new_y) - int(cur_y)) < 10:
                    # Если window не скроллится (например, форма внутри overflow-y контейнера), скроллим крупнейший скролл-контейнер
                    container_scrolled = active_page.evaluate("""(dir) => {
                        const scrollers = Array.from(document.querySelectorAll('*')).filter(el => {
                            if (el === document.body || el === document.documentElement) return false;
                            if (el.scrollHeight <= el.clientHeight + 50) return false;
                            const ov = window.getComputedStyle(el).overflowY;
                            return ov === 'auto' || ov === 'scroll' || ov === 'overlay';
                        }).sort((a, b) => (b.clientHeight * b.clientWidth) - (a.clientHeight * a.clientWidth));
                        const box = scrollers[0];
                        if (!box) return null;
                        const prevTop = box.scrollTop;
                        if (dir === 'bottom' || dir === 'end') box.scrollTop = box.scrollHeight;
                        else if (dir === 'top' || dir === 'start') box.scrollTop = 0;
                        else if (dir === 'up') box.scrollTop -= Math.round(box.clientHeight * 0.75);
                        else box.scrollTop += Math.round(box.clientHeight * 0.75);
                        return Math.abs(box.scrollTop - prevTop) >= 10 ? {top: Math.round(box.scrollTop), max: Math.round(box.scrollHeight)} : null;
                    }""", scroll_dir)
                    if container_scrolled:
                        print(f"📜 [Universal Agent] Проскроллен контейнер {scroll_dir} ({container_scrolled['top']}px / {container_scrolled['max']}px)")
                        record_step(
                            step, thought, f"SCROLL {scroll_dir.upper()}", f"Scrolled inner container {scroll_dir} to {container_scrolled['top']}px / {container_scrolled['max']}px", "",
                            action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                            errors_before=cur_errors_count, step_success=True,
                        )
                        last_action = "scroll"
                    else:
                        print(f"⚠️ [Universal Agent] Скролл {scroll_dir} не изменил позицию ({new_y}px / {max_y}px)")
                        record_step(
                            step, thought, f"SCROLL {scroll_dir.upper()}",
                            f"NO-OP FAILED: Page is already at {new_y}px / {max_y}px and cannot scroll {scroll_dir}. Stop scrolling and click the visible Submit/Apply button!", "",
                            action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                            errors_before=cur_errors_count, step_success=False,
                        )
                        last_action = "noop_scroll"
                else:
                    print(f"📜 [Universal Agent] Проскроллено {scroll_dir} (текущая позиция: {new_y}px / {max_y}px)")
                    record_step(
                        step, thought, f"SCROLL {scroll_dir.upper()}", f"Scrolled {scroll_dir} to {new_y}px / {max_y}px", "",
                        action_type="scroll", url_before=step_url_before, has_form_before=has_form_inputs,
                        errors_before=cur_errors_count, step_success=True,
                    )
                    last_action = "scroll"
            last_url = active_page.url
            latest_vision_observation = ""
            continue

        # ---------------------------------------------------------
        # ДЕЙСТВИЕ: Пакетное заполнение полей формы (BATCH_FILL)
        # ---------------------------------------------------------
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
                    print(f"⚠️ [Universal Agent Batch] {msg}")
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

            filled_count = 0
            fail_count = 0
            batch_results = []
            outcomes_by_eid: Dict[Any, Dict[str, Any]] = {}
            for item in fields_to_fill:
                f_eid = item.get("element_id")
                f_val = item.get("value", "")
                f_act = str(item.get("action") or "fill").lower().strip()
                if f_eid not in frame_map:
                    fail_count += 1
                    err_m = "element_id not found in DOM"
                    batch_results.append(f"FAIL id={f_eid}: {err_m}")
                    outcomes_by_eid[f_eid] = {"status": "fail", "error": err_m}
                    continue
                f_frame = frame_map[f_eid]
                f_loc = f_frame.locator(f'[data-agent-id="{f_eid}"]').first
                f_el = next((e for e in elements if e["id"] == f_eid), {})
                f_tag = f_el.get("tag", "")
                f_type = (f_el.get("type") or "").lower()
                f_role = (f_el.get("role") or "").lower()
                f_expects = f_el.get("expects", "")

                try:
                    f_loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass

                try:
                    if f_act == "upload" or f_type == "file" or f_expects == "RESUME_FILE":
                        upload_path = pdf_path if os.path.exists(pdf_path) else str(f_val)
                        up_ok, up_msg = _perform_file_upload(active_page, f_frame, f_loc, f_el, upload_path)
                        if up_ok:
                            filled_count += 1
                            batch_results.append(f"UPLOAD id={f_eid}: {up_msg}")
                            outcomes_by_eid[f_eid] = {"status": "ok"}
                            print(f"📎 [Universal Agent Batch] Файл резюме прикреплен к [{f_eid}]: {upload_path}")
                        else:
                            fail_count += 1
                            batch_results.append(f"FAIL id={f_eid}: {up_msg}")
                            outcomes_by_eid[f_eid] = {"status": "fail", "error": up_msg}
                            print(f"⚠️ [Universal Agent Batch] Отклонен upload для [{f_eid}]: {up_msg}")
                    elif f_act == "check" or f_type in ("checkbox", "radio") or f_role in ("checkbox", "radio", "switch"):
                        want_checked = str(f_val).lower().strip() not in ("false", "off", "no", "uncheck", "0")
                        chk_ok, chk_msg = _perform_check(f_frame, f_loc, f_eid, f_el, want_checked=want_checked)
                        if chk_ok:
                            if chk_msg in ("already checked", "already unchecked"):
                                batch_results.append(f"SKIP id={f_eid}: {chk_msg}")
                                outcomes_by_eid[f_eid] = {"status": "skip"}
                            else:
                                filled_count += 1
                                batch_results.append(f"CHECK id={f_eid}: {chk_msg}")
                                outcomes_by_eid[f_eid] = {"status": "ok"}
                        else:
                            fail_count += 1
                            batch_results.append(f"FAIL id={f_eid}: {chk_msg}")
                            outcomes_by_eid[f_eid] = {"status": "fail", "error": chk_msg}
                            print(f"⚠️ [Universal Agent Batch] Не удалось отметить чекбокс [{f_eid}]: {chk_msg}")
                    elif f_act == "select" or f_el.get("isCombobox") or f_tag == "select":
                        sel_ok, sel_msg = _perform_select(
                            active_page, f_frame, f_loc, f_eid, f_el, str(f_val),
                            llm_client=client, model_name=model_name,
                            candidate_context=dossier_context, qa_context=qa_context,
                        )
                        if sel_ok:
                            if sel_msg.startswith("Already selected"):
                                batch_results.append(f"SKIP id={f_eid}: {sel_msg}")
                                outcomes_by_eid[f_eid] = {"status": "skip", "value_hint": str(f_val)}
                            else:
                                filled_count += 1
                                batch_results.append(f"SELECT id={f_eid}: {sel_msg}")
                                outcomes_by_eid[f_eid] = {"status": "ok", "value_hint": str(f_val)}
                        else:
                            fail_count += 1
                            batch_results.append(f"FAIL id={f_eid}: {sel_msg}")
                            outcomes_by_eid[f_eid] = {"status": "fail", "error": sel_msg, "value_hint": str(f_val)}
                            print(f"⚠️ [Universal Agent Batch] Не удалось выбрать '{f_val}' в [{f_eid}]: {sel_msg}")
                    elif f_act == "click" or f_el.get("isOptionButton") or (f_tag == "button" and f_type != "submit" and not f_el.get("isCombobox")):
                        if f_el.get("isOptionButton") and f_el.get("checked"):
                            batch_results.append(f"SKIP id={f_eid}: already selected")
                            outcomes_by_eid[f_eid] = {"status": "skip"}
                            continue
                        try:
                            f_loc.click(timeout=3000)
                        except Exception:
                            try:
                                f_loc.click(timeout=2000, force=True)
                            except Exception:
                                f_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
                                    const el = _findAgentEl(id);
                                    if (el) el.click();
                                }""", f_eid)
                        filled_count += 1
                        opt_txt = f_el.get("text") or str(f_val)
                        batch_results.append(f"CLICK id={f_eid}: {str(opt_txt)[:25]}")
                        outcomes_by_eid[f_eid] = {"status": "ok"}
                    else:  # fill
                        if f_tag not in ("input", "textarea") and not f_el.get("contenteditable"):
                            fail_count += 1
                            err_nf = f"Cannot fill <{f_tag}> (use click/select/check)"
                            batch_results.append(f"FAIL id={f_eid}: {err_nf}")
                            outcomes_by_eid[f_eid] = {"status": "fail", "error": err_nf}
                            continue
                        f_val = _expand_cover_letter_placeholder(f_val, cover_letter)
                        if not f_el.get("required") and _is_placeholder_na(f_val):
                            batch_results.append(f"SKIP id={f_eid}: omitted placeholder '{str(f_val).strip()}' on optional field")
                            outcomes_by_eid[f_eid] = {"status": "skip"}
                            continue
                        if f_expects == "URL" and str(f_val).lower() in ["yes", "no", "true", "false", "y", "n"]:
                            f_val = linkedin
                        cur_f_val = str(f_el.get("value", "")).strip()
                        new_f_val = str(f_val).strip()
                        if cur_f_val and new_f_val and cur_f_val == new_f_val:
                            batch_results.append(f"SKIP id={f_eid}: already has value")
                            outcomes_by_eid[f_eid] = {"status": "skip"}
                            continue
                        try:
                            f_loc.fill(str(f_val), timeout=3000)
                        except Exception:
                            f_frame.evaluate("""([id, v]) => {
""" + _FIND_AGENT_EL_JS + """
                                const el = _findAgentEl(id);
                                if (el) {
                                    el.value = v;
                                    el.dispatchEvent(new Event('input', {bubbles: true}));
                                    el.dispatchEvent(new Event('change', {bubbles: true}));
                                }
                            }""", [f_eid, str(f_val)])
                        filled_count += 1
                        batch_results.append(f"FILL id={f_eid}: {str(f_val)[:25]}")
                        outcomes_by_eid[f_eid] = {"status": "ok"}
                except Exception as e_b:
                    fail_count += 1
                    err_b = str(e_b)[:80]
                    batch_results.append(f"FAIL id={f_eid}: {err_b}")
                    outcomes_by_eid[f_eid] = {"status": "fail", "error": err_b}

            print(f"✅ [Universal Agent Batch] Успешно заполнено {filled_count} полей формы за один шаг!" + (f" (ошибок: {fail_count})" if fail_count else ""))
            update_stream(action=f"✍️ Шаг {step}: заполнено {filled_count} полей формы", url=active_page.url, page=active_page)
            batch_meta = _summarize_batch_meta(fields_to_fill, elements, outcomes_by_eid=outcomes_by_eid)
            record_step(
                step, thought, f"BATCH_FILL ({filled_count} fields)", "; ".join(batch_results) or "No fields modified", "",
                action_type="batch_fill", url_before=step_url_before,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                element_meta=batch_meta, step_success=(filled_count > 0), filled_count=filled_count,
            )
            last_action = "batch_fill"
            last_url = active_page.url
            latest_vision_observation = ""
            active_page.wait_for_timeout(1000)
            continue

        if eid not in frame_map:
            msg = f"{action.upper()} on id={eid} FAILED (Element not found in DOM)"
            print(f"⚠️ [Universal Agent] {msg}")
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

        # Защита от заполнения URL-полей словом "yes"
        if target_expects == "URL" and action == "fill":
            if str(val).lower() in ["yes", "no", "true", "false", "y", "n"]:
                val = linkedin
                print(f"🔧 [Universal Agent] Автокоррекция: заменен '{decision.get('value')}' на валидный URL: {val}")

        # Защита от зацикливания: если поле уже содержит это точное значение, не повторять ввод
        cur_val = str(target_el.get("value", "")).strip()
        new_val = str(val).strip()
        if action == "fill" and cur_val and new_val and cur_val == new_val:
            msg = f"Step {step}: Field [{eid}] already has value '{new_val[:30]}'. Duplicate fill skipped."
            print(f"ℹ️ [Universal Agent] {msg}")
            record_step(
                step, thought, f"FILL id={eid}", f"Field [{eid}] already contains desired value '{new_val[:30]}'. Duplicate fill skipped.", latest_vision_observation,
                action_type="fill", url_before=step_url_before, has_form_before=has_form_inputs,
                errors_before=cur_errors_count, duplicate_skipped=True,
            )
            latest_vision_observation = ""
            last_action = action
            last_url = active_page.url
            continue

        # Защита от ложного is_final_submit на кнопках выбора ответа (Yes/No и т.п.)
        if target_el.get("isOptionButton"):
            if is_final_submit or is_advancing_decision:
                print(f"🛡️ [Universal Agent] Сброшен ложный флаг submit/advancing на option-кнопке [{eid}] ('{target_el.get('text')}').")
            is_final_submit = False
            is_advancing_decision = False

        # Проверка нажатия кнопки перехода или финальной отправки (языко-независимо по семантике LLM + Vision аудит)
        # Не блокируем навигацию по ссылкам <a href="..."> (например, выбор конкретной вакансии в списке),
        # даже если ниже на странице есть резервная форма с обязательными полями.
        is_advancing_button = is_final_submit or is_advancing_decision
        is_nav_link = (target_tag == "a" and bool(target_el.get("href")) and not is_final_submit)
        if is_advancing_button and action == "click" and not is_nav_link:
            # 1. Проверяем наличие незаполненных обязательных полей в DOM (для чекбоксов/радио смотрим только checked, т.к. value в HTML часто 'on')
            def _is_req_element_empty(el_item: dict) -> bool:
                if el_item.get("groupKey"):
                    return bool(el_item.get("groupRequired")) and not el_item.get("groupHasSelection")
                if not el_item.get("required"):
                    return False
                is_tog = (
                    (el_item.get("type") or "").lower() in ("checkbox", "radio")
                    or (el_item.get("role") or "").lower() in ("checkbox", "radio", "switch")
                )
                if is_tog:
                    return not el_item.get("checked")
                return not el_item.get("value") and not el_item.get("checked")

            empty_reqs = []
            seen_empty_groups = set()
            for e in elements:
                if not _is_req_element_empty(e):
                    continue
                gk = e.get("groupKey")
                if gk:
                    if gk in seen_empty_groups:
                        continue
                    seen_empty_groups.add(gk)
                empty_reqs.append(e)
            if empty_reqs:
                err_req = f"Попытка перехода, но {len(empty_reqs)} обязательных полей еще не заполнены: {[e.get('label') for e in empty_reqs[:3]]}"
                print(f"⚠️ [Universal Agent Pre-Verification] {err_req}")
                record_step(
                    step, thought, f"CLICK id={eid}", f"BLOCKED: {err_req}. Fill required fields first!", latest_vision_observation,
                    action_type="click", url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=False,
                )
                latest_vision_observation = ""
                last_action = action
                last_url = active_page.url
                continue

            # 2. Проверяем наличие активных ошибок валидации на странице
            error_fields = [e for e in elements if e.get("error")]
            if error_fields:
                err_notice = f"Попытка перехода заблокирована: на форме {len(error_fields)} ошибок валидации: {[e.get('error') for e in error_fields[:3]]}"
                print(f"⛔ [Universal Agent Pre-Verification] {err_notice}")
                record_step(
                    step, thought, f"CLICK id={eid}", f"BLOCKED: {err_notice}. Fix errors before advancing!", latest_vision_observation,
                    action_type="click", url_before=step_url_before, has_form_before=has_form_inputs,
                    errors_before=cur_errors_count, step_success=False,
                )
                latest_vision_observation = ""
                last_action = action
                last_url = active_page.url
                continue

        if action == "click" and not is_nav_link and _is_element_disabled(target_frame, eid, target_el):
            btn_name = target_el.get("label") or target_el.get("text") or str(eid)
            err_dis = (
                f"BLOCKED: Element [{eid}] '{btn_name}' is DISABLED (disabled=true) and cannot be clicked! "
                f"Complete or fix all required fields first (e.g. select a real option from an autocomplete/location dropdown rather than plain text, attach resume file, or check consent) until the button becomes enabled."
            )
            print(f"⛔ [Universal Agent Pre-Verification] {err_dis}")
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

        if is_advancing_button and action == "click" and not is_nav_link:
            # 3. Перед финальной отправкой выполняем визуальный pre-flight аудит формы (сначала скроллим форму в кадр)
            if is_final_submit:
                try:
                    loc.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                try:
                    from form_auditor import audit_step_visually
                    print(f"👁️ [Universal Agent] Pre-flight Vision проверка формы перед нажатием кнопки отправки [{eid}]...")
                    update_stream(action="👁️ Pre-flight Vision аудит формы перед отправкой...", url=active_page.url, page=active_page)
                    is_vis_clean, vis_errs, vis_summary = audit_step_visually(active_page, client, vision_model)
                    if not is_vis_clean and vis_errs:
                        vis_err_txt = "; ".join(vis_errs[:3])
                        print(f"⛔ [Universal Agent Vision Pre-Check] Отправка отложена — зрение выявило ошибки/пропуски: {vis_err_txt}")
                        latest_vision_observation = f"Pre-submit visual check found issues: {vis_err_txt} ({vis_summary})"
                        record_step(
                            step, thought, f"CLICK id={eid}", f"BLOCKED by visual audit: {vis_err_txt}. Fix before submitting!", latest_vision_observation,
                            action_type="click", url_before=step_url_before, has_form_before=has_form_inputs,
                            errors_before=cur_errors_count, step_success=False,
                        )
                        last_action = action
                        last_url = active_page.url
                        continue
                    print(f"✅ [Universal Agent] Pre-flight Vision проверка пройдена — нажимаем кнопку отправки [{eid}]...")
                except Exception:
                    pass

            if is_final_submit and dry_run:
                ss_path = f"dry_run_form_ready_{int(time.time())}.png"
                try:
                    capture_page_screenshot(active_page, path=ss_path, full_page=True)
                    print(f"📸 [Universal Agent DRY RUN] Форма полностью заполнена и сохранена: {ss_path}")
                except Exception:
                    pass
                print(f"🎉 [Universal Agent DRY RUN] Все обязательные поля заполнены. Кнопка отправки [{eid}] валидирована нейросетью!")
                return True, f"DRY RUN: Все обязательные поля успешно заполнены. Кнопка отправки [{eid}] валидирована нейросетью ({thought})."

        step_success = True
        err_msg = ""

        # Плавный скролл к целевому элементу перед взаимодействием (чтобы пользователь видел в окне трансляции)
        try:
            loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass

        pages_before_click = set(active_page.context.pages) if (action == "click" and active_page.context) else set()

        try:
            # 1. Обработка клика / чекбокса
            if action in ("click", "check"):
                if action == "click" and target_tag == "a" and on_known_platform_redirect is not None:
                    try:
                        raw_href = (loc.get_attribute("href") or target_el.get("href") or "").strip()
                        if raw_href.lower().startswith(("mailto:", "tg://")):
                            print(f"🔀 [Universal Agent -> Router] Клик по прямой контактной ссылке: {raw_href}. Передаём роутеру...")
                            return on_known_platform_redirect(raw_href)
                    except Exception:
                        pass

                if (target_tag == "input" and target_type in ("checkbox", "radio")) or target_role in ("checkbox", "radio", "switch") or (action == "check"):
                    want_checked = str(val).lower().strip() not in ("false", "off", "no", "uncheck", "0")
                    chk_ok, chk_msg = _perform_check(target_frame, loc, eid, target_el, want_checked=want_checked)
                    if not chk_ok:
                        step_success = False
                        err_msg = chk_msg[:80]
                        print(f"⚠️ [Universal Agent] Не удалось переключить чекбокс [{eid}]: {err_msg}")
                else:
                    try:
                        loc.click(timeout=3000)
                    except Exception as e_clk:
                        try:
                            loc.click(timeout=2000, force=True)
                        except Exception:
                            target_frame.evaluate("""(id) => {
""" + _FIND_AGENT_EL_JS + """
                                const el = _findAgentEl(id);
                                if (el) {
                                    el.scrollIntoView({block: 'center', inline: 'center'});
                                    el.click();
                                }
                            }""", eid)

                # Если клик (например, "Откликнуться" / "Apply") открыл форму в новой вкладке — переключаемся на нее!
                if action == "click" and active_page.context:
                    active_page.wait_for_timeout(1200)
                    new_tabs = [p for p in active_page.context.pages if p not in pages_before_click and not p.is_closed()]
                    if new_tabs:
                        new_tab = new_tabs[-1]
                        try:
                            new_tab.wait_for_load_state("domcontentloaded", timeout=15000)
                        except Exception:
                            pass
                        new_url = (new_tab.url or "").lower()
                        if new_url and "about:blank" not in new_url:
                            if "max.ru" in new_url:
                                return False, "Новая вкладка требует мессенджер MAX, который недоступен у соискателя."
                            print(f"📑 [Universal Agent] Клик открыл форму отклика в новой вкладке: {new_tab.url}. Переключаемся...")
                            opened_new_tab_this_step = True
                            caller_pages.add(active_page)
                            active_page = new_tab
                            if streamer:
                                try:
                                    streamer.attach(active_page, active_page.context)
                                except Exception:
                                    pass
                            update_stream(action=f"📑 Переход на открытую вкладку формы: {active_page.url[:50]}", url=active_page.url, page=active_page)
                            if on_known_platform_redirect is not None:
                                try:
                                    from platform_router import detect_platform
                                    new_plat = detect_platform(active_page.url)
                                    if new_plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max"):
                                        print(f"🔀 [Universal Agent -> Router] Новая вкладка ведёт на известную площадку ({new_plat}): {active_page.url}. Передаём управление роутеру...")
                                        return on_known_platform_redirect(active_page.url)
                                except Exception as e_tab_redir:
                                    print(f"⚠️ [Universal Agent] Ошибка передачи вкладки в роутер: {e_tab_redir}")

            # 2. Загрузка файла резюме
            elif action == "upload":
                try:
                    upload_path = pdf_path if os.path.exists(pdf_path) else str(val)
                    up_ok, up_msg = _perform_file_upload(active_page, target_frame, loc, target_el, upload_path)
                    if up_ok:
                        print(f"📎 [Universal Agent] Файл резюме прикреплен: {upload_path}")
                    else:
                        step_success = False
                        err_msg = up_msg[:80]
                        print(f"⚠️ [Universal Agent] Отклонен upload для [{eid}]: {err_msg}")
                except Exception as e_up:
                    step_success = False
                    err_msg = str(e_up)[:80]

            # 3. Выбор из списка / комбобокса (или FILL в combobox/picker)
            elif action == "select" or is_combobox or target_tag == "select" or (action == "fill" and target_type == "button"):
                sel_ok, sel_msg = _perform_select(
                    active_page, target_frame, loc, eid, target_el, str(val),
                    llm_client=client, model_name=model_name,
                    candidate_context=dossier_context, qa_context=qa_context,
                )
                if sel_ok:
                    print(f"✅ [Universal Agent] {sel_msg} в [{eid}]!")
                else:
                    step_success = False
                    err_msg = sel_msg[:80]
                    print(f"⚠️ [Universal Agent] {err_msg}")

            # 4. Заполнение обычного текстового поля
            elif action == "fill":
                val = _expand_cover_letter_placeholder(val, cover_letter)
                if not target_el.get("required") and _is_placeholder_na(val):
                    msg = f"Step {step}: Skipped N/A placeholder on optional field [{eid}]."
                    print(f"ℹ️ [Universal Agent] {msg}")
                    record_step(
                        step, thought, f"FILL id={eid}", msg, latest_vision_observation,
                        action_type="fill", url_before=step_url_before, has_form_before=has_form_inputs,
                        errors_before=cur_errors_count, duplicate_skipped=True,
                    )
                    latest_vision_observation = ""
                    last_action = action
                    last_url = active_page.url
                    continue
                try:
                    loc.fill(str(val), timeout=3000)
                except Exception:
                    try:
                        loc.fill(str(val), timeout=1500, force=True)
                    except Exception:
                        target_frame.evaluate("""([id, v]) => {
""" + _FIND_AGENT_EL_JS + """
                            const el = _findAgentEl(id);
                            if (el) {
                                el.value = v;
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }
                        }""", [eid, str(val)])
                
                if "press enter" in target_label or "press enter" in (target_el.get("text") or "").lower():
                    try:
                        loc.press("Enter")
                    except Exception:
                        pass

        except Exception as e_act:
            step_success = False
            err_msg = str(e_act)[:80]
            print(f"⚠️ [Universal Agent] Ошибка исполнения {action} на id={eid}: {err_msg}")
            # Если действие заблокировано оверлеем или модальным окном — запускаем Vision диагностику
            if any(w in err_msg.lower() for w in ["intercept", "obscured", "covered", "click", "timeout", "detached"]):
                print(f"👁️ [Universal Agent] Подозрение на блокирующий оверлей или модальное окно. Запускаем Vision диагностику...")
                unblocked, unblock_msg = diagnose_and_unblock_overlay(active_page, client, vision_model)
                if unblocked:
                    print(f"🎉 [Universal Agent] {unblock_msg}")
                    latest_vision_observation = ""
                    active_page.wait_for_timeout(1000)

        target_meta = _extract_element_meta(target_el)
        step_action_type = "submit" if is_final_submit else action

        if step_success:
            if not (is_final_submit and not dry_run):
                record_step(
                    step, thought, f"{action.upper()} id={eid} val={val!r}" if val else f"{action.upper()} id={eid}",
                    "SUCCESS", latest_vision_observation,
                    action_type=step_action_type, url_before=step_url_before, url_after=active_page.url,
                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                    element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                )
            latest_vision_observation = ""
            if is_advancing_button:
                if is_final_submit:
                    last_action = "submit"
                elif is_nav_link:
                    # Обычный переход по <a href="..."> — это навигация между страницами, а не отправка отклика
                    last_action = action
                else:
                    last_action = "advancing_click"
            else:
                last_action = action

            if on_known_platform_redirect is not None:
                try:
                    from platform_router import detect_platform
                    cur_plat = detect_platform(active_page.url)
                    if cur_plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max"):
                        print(f"🔀 [Universal Agent -> Router] Страница перешла на известную площадку ({cur_plat}): {active_page.url}. Передаём управление роутеру...")
                        if is_final_submit and not dry_run:
                            record_step(
                                step, thought, f"SUBMIT id={eid}", "REDIRECTED", "",
                                action_type="submit", url_before=step_url_before, url_after=active_page.url,
                                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                                element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                            )
                        return on_known_platform_redirect(active_page.url)
                except Exception as e_redir:
                    print(f"⚠️ [Universal Agent] Ошибка передачи редиректа в роутер: {e_redir}")

            if is_final_submit and not dry_run:
                print(f"📤 [Universal Agent] Клик по кнопке отправки [{eid}] выполнен. Ожидаем ответ сайта и запускаем Post-submit аудит...")
                update_stream(action="📤 Заявка отправлена — проверка подтверждения нейросетью...", url=active_page.url, page=active_page)
                active_page.wait_for_timeout(4000)
                wait_for_page_hydration(active_page, timeout_sec=8)

                if on_known_platform_redirect is not None:
                    try:
                        from platform_router import detect_platform
                        cur_plat = detect_platform(active_page.url)
                        if cur_plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max"):
                            print(f"🔀 [Universal Agent -> Router] После ожидания страница перешла на ({cur_plat}): {active_page.url}. Передаём управление роутеру...")
                            record_step(
                                step, thought, f"SUBMIT id={eid}", "REDIRECTED", "",
                                action_type="submit", url_before=step_url_before, url_after=active_page.url,
                                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                                element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                            )
                            return on_known_platform_redirect(active_page.url)
                    except Exception as e_redir:
                        print(f"⚠️ [Universal Agent] Ошибка передачи редиректа в роутер: {e_redir}")

                print("🔍 [Universal Agent] Запуск Post-submit визуального и DOM-аудита отправки...")
                audit_res = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
                if getattr(audit_res, "is_captcha", False):
                    print(f"🛑 [Universal Agent] Нейросеть обнаружила капчу ({getattr(audit_res, 'captcha_type', 'none')}): {audit_res.audit_reason}")
                    if check_and_solve_captcha(active_page, "Нейросеть зафиксировала капчу"):
                        active_page.wait_for_timeout(2000)
                        audit_res = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)

                is_confirmed = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
                proof_quote = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
                audit_reason = audit_res.audit_reason if hasattr(audit_res, "audit_reason") else audit_res[2]

                if (
                    not is_confirmed
                    and not getattr(audit_res, "is_captcha", False)
                    and not getattr(audit_res, "has_validation_errors", False)
                    and getattr(audit_res, "is_pending", False)
                ):
                    print("⏳ [Universal Agent] Форма в процессе отправки (спиннер/ожидание ответа сайта) — ждём ещё 5 сек и перепроверяем...")
                    update_stream(action="⏳ Ожидание завершения отправки формой...", url=active_page.url, page=active_page)
                    active_page.wait_for_timeout(5000)
                    wait_for_page_hydration(active_page, timeout_sec=8)
                    if on_known_platform_redirect is not None:
                        try:
                            from platform_router import detect_platform
                            cur_plat = detect_platform(active_page.url)
                            if cur_plat in ("hh", "habr", "getmatch", "linkedin", "hirify", "telegram", "email", "max"):
                                print(f"🔀 [Universal Agent -> Router] После ожидания страница перешла на ({cur_plat}): {active_page.url}. Передаём управление роутеру...")
                                record_step(
                                    step, thought, f"SUBMIT id={eid}", "REDIRECTED", "",
                                    action_type="submit", url_before=step_url_before, url_after=active_page.url,
                                    has_form_before=has_form_inputs, errors_before=cur_errors_count,
                                    element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                                )
                                return on_known_platform_redirect(active_page.url)
                        except Exception as e_redir:
                            print(f"⚠️ [Universal Agent] Ошибка передачи редиректа в роутер: {e_redir}")
                    audit_res = verify_submission_with_neural_proof(client, model_name, active_page, vision_model=vision_model)
                    is_confirmed = audit_res.is_confirmed if hasattr(audit_res, "is_confirmed") else audit_res[0]
                    proof_quote = audit_res.proof_quote if hasattr(audit_res, "proof_quote") else audit_res[1]
                    audit_reason = audit_res.audit_reason if hasattr(audit_res, "audit_reason") else audit_res[2]

                if is_confirmed and proof_quote.lower() != "none":
                    record_step(
                        step, thought, f"SUBMIT id={eid}", "CONFIRMED",
                        f"Confirmed: {proof_quote} ({audit_reason[:120]})",
                        action_type="submit", url_before=step_url_before, url_after=active_page.url,
                        has_form_before=has_form_inputs, errors_before=cur_errors_count,
                        element_meta=target_meta, step_success=True, opened_new_tab=opened_new_tab_this_step,
                        confirmed_submission=True,
                    )
                    trajectory_history[-1]["is_progress"] = True
                    _finalize_playbook_learning(
                        client=client, model_name=model_name,
                        entry_url=entry_url, final_url=active_page.url,
                        trajectory_history=trajectory_history, used_playbooks=used_playbooks,
                        is_confirmed=True, dry_run=dry_run, steps_taken=step,
                    )
                    update_stream(action=f"🎉 Подтверждено: {proof_quote[:60]}", url=active_page.url, page=active_page)
                    print(f"🎉 [Universal Agent LIVE] Отправка подтверждена нейросетью!\n   Доказательство: '{proof_quote}'")
                    return True, f"Отправлено и подтверждено нейросетью: {proof_quote}"
                else:
                    if audit_reason:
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
                step, thought, f"{action.upper()} id={eid}", f"FAILED: {err_msg}", latest_vision_observation,
                action_type=step_action_type, url_before=step_url_before, url_after=active_page.url,
                has_form_before=has_form_inputs, errors_before=cur_errors_count,
                element_meta=target_meta, step_success=False, opened_new_tab=opened_new_tab_this_step,
            )
            latest_vision_observation = ""
            last_action = action

        last_url = active_page.url

    _finalize_playbook_learning(
        client=client, model_name=model_name,
        entry_url=entry_url, final_url=active_page.url,
        trajectory_history=trajectory_history, used_playbooks=used_playbooks,
        is_confirmed=False, dry_run=dry_run, steps_taken=max_steps,
    )
    return False, f"Достигнут лимит шагов ({max_steps}) без подтверждения отправки"
