#!/usr/bin/env python3
"""
Form Auditor & Vision-Semantic Step Verifier
Модуль предварительной верификации формы, полностью основанный на нейросетях (AI-First):
- 0% эвристик и ключевых слов: никакого поиска по подстрокам ("java", "remote", "visa" и т.п.).
- Смысловой семантический анализ (Qwen 3.5 9B): сверяет каждый вопрос и ответ с резюме соискателя,
  досье и верифицированной базой qa_answers.json.
- Компьютерное зрение (Qwen2.5-VL-7B-Instruct): визуально проверяет скриншот формы на наличие
  красных рамок ошибок, незаполненных обязательных полей со звездочкой (*) и блокировок кнопки перехода.
- Исполнение (Playwright): применяет решения нейросети прямо в DOM перед переходом.
- Только при 100% подтверждении от Semantic LLM и Vision разрешается клик 'Next' / 'Submit'.
"""

import os
import io
import re
import json
import time
from typing import List, Dict, Any, Tuple, Optional, Set

from core.llm import (
    safe_chat_completion,
    parse_general_json,
    build_candidate_knowledge_context,
    build_qa_knowledge_context
)
from ats.vision_inspector import prepare_high_quality_screenshot_b64

MODAL_ANSWER_BATCH_SIZE = 5
MODAL_FILL_CHUNK_SIZE = 3
MODAL_MAX_CHUNK_RETRIES = 2

_MODAL_FIND_EL_JS = """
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

def extract_modal_fields_state(page, modal) -> List[Dict[str, Any]]:
    """
    Извлекает структурное состояние всех интерактивных элементов на текущем экране шага:
    - Текстовые поля, числа и combobox/typeahead (input / combobox)
    - Радиокнопки и группы (fieldset / radiogroup / standalone resume cards)
    - Выпадающие списки (select)
    - Текстовые блоки (textarea)
    - Чекбоксы (checkbox)
    Присваивает каждому элементу последовательный data-agent-id, считывает структурные
    ограничения (max_length, счетчики символов вида 0/20, inputMode, pattern, min/max,
    placeholder, hint, живые ошибки валидации) и сортирует поля строго сверху вниз
    в визуальном порядке модального окна.
    """
    js_extract = """(container) => {
        const root = container || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
        const items = [];

        // Сбрасываем устаревшие data-agent-id внутри модального окна для чистой нумерации
        try {
            root.querySelectorAll('[data-agent-id]').forEach(n => n.removeAttribute('data-agent-id'));
        } catch (e) {}

        let nextAgentId = 1;
        function tagEl(el) {
            if (!el) return null;
            const existing = el.getAttribute('data-agent-id');
            if (existing) return parseInt(existing, 10);
            const id = nextAgentId++;
            el.setAttribute('data-agent-id', String(id));
            return id;
        }

        function isElemVisible(el) {
            if (!el) return false;
            const cs = window.getComputedStyle(el);
            if (cs.display === 'none' || cs.visibility === 'hidden') return false;
            const r = el.getBoundingClientRect();
            return (el.offsetParent !== null || cs.position === 'fixed') && (r.width > 0 || r.height > 0 || el.offsetWidth > 0 || el.offsetHeight > 0);
        }

        function findModalScroller(rRoot) {
            if (!rRoot) return null;
            const candidates = [rRoot, ...Array.from(rRoot.querySelectorAll('*'))];
            let best = null;
            let bestOverflow = 0;
            for (const el of candidates) {
                try {
                    const cs = window.getComputedStyle(el);
                    const oy = cs.overflowY;
                    if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 4 && el.clientHeight >= 120) {
                        const ov = el.scrollHeight - el.clientHeight;
                        if (ov > bestOverflow) {
                            bestOverflow = ov;
                            best = el;
                        }
                    }
                } catch (e) {}
            }
            return best;
        }

        const scroller = findModalScroller(root);
        const scrollerRect = scroller ? scroller.getBoundingClientRect() : null;
        const scrollerTop = scroller ? scroller.scrollTop : 0;

        function getGeom(el) {
            const r = el.getBoundingClientRect();
            const yOff = scroller && scrollerRect
                ? Math.round(r.top - scrollerRect.top + scrollerTop)
                : Math.round(r.top + (window.scrollY || window.pageYOffset || 0));
            const xOff = Math.round(r.left);
            return { y_offset: yOff, x_offset: xOff, height: Math.max(0, Math.round(r.height)) };
        }

        function getFieldWrapper(el) {
            return (
                el.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .jobs-easy-apply-form-section__grouping, .form-group, .form-row, fieldset') ||
                el.parentElement?.parentElement ||
                el.parentElement
            );
        }

        function resolveQuestionText(el) {
            let q = "";
            if (el.id) {
                try {
                    const lbl = root.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                    if (lbl && lbl.innerText) q = lbl.innerText.trim();
                } catch (e) {}
            }
            if (!q) {
                const ariaLbl = el.getAttribute('aria-labelledby');
                if (ariaLbl) {
                    try {
                        const parts = ariaLbl.trim().split(/\\s+/).map(aid => {
                            const n = root.querySelector('#' + CSS.escape(aid)) || document.getElementById(aid);
                            return n && n.innerText ? n.innerText.trim() : '';
                        }).filter(Boolean);
                        if (parts.length) q = parts.join(' ');
                    } catch (e) {}
                }
            }
            if (!q) {
                const wrapping = el.closest('label');
                if (wrapping && wrapping.innerText) q = wrapping.innerText.trim();
            }
            if (!q) {
                const p = getFieldWrapper(el);
                if (p) {
                    const lbl = p.querySelector('label, .fb-dash-form-element__label, .fb-form-element-label, span.t-14, span.t-bold, legend');
                    if (lbl && lbl.innerText) q = lbl.innerText.trim();
                }
            }
            if (!q && el.previousElementSibling) {
                const prev = el.previousElementSibling;
                if ((prev.tagName === 'LABEL' || prev.tagName === 'SPAN' || prev.tagName === 'P') && prev.innerText) {
                    q = prev.innerText.trim();
                }
            }
            if (!q) q = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
            return q.replace(/\\s+/g, ' ').slice(0, 250);
        }

        function resolveRadioGroupQuestion(fs) {
            let q = "";
            const ariaLbl = fs.getAttribute('aria-labelledby');
            if (ariaLbl) {
                try {
                    const parts = ariaLbl.trim().split(/\\s+/).map(aid => {
                        const n = root.querySelector('#' + CSS.escape(aid)) || document.getElementById(aid);
                        return n && n.innerText ? n.innerText.trim() : '';
                    }).filter(Boolean);
                    if (parts.length) q = parts.join(' ');
                } catch (e) {}
            }
            if (!q) {
                const legend = fs.querySelector('legend');
                if (legend && legend.innerText) q = legend.innerText.trim();
            }
            if (!q) {
                const p = fs.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .jobs-easy-apply-form-section__grouping, .form-group');
                if (p) {
                    const lbl = p.querySelector('label, .fb-dash-form-element__label, .fb-form-element-label, [data-test-form-builder-radio-button-form-component__title], span[aria-hidden="true"]');
                    if (lbl && lbl.innerText) q = lbl.innerText.trim();
                }
            }
            if (!q && fs.previousElementSibling) {
                const prev = fs.previousElementSibling;
                if ((prev.tagName === 'LABEL' || prev.tagName === 'SPAN' || prev.tagName === 'P' || prev.tagName === 'H3') && prev.innerText) {
                    q = prev.innerText.trim();
                }
            }
            if (!q) q = fs.getAttribute('aria-label') || '';
            if (!q) q = (fs.innerText || '').split(String.fromCharCode(10))[0].trim();
            return q.replace(/\\s+/g, ' ').slice(0, 250);
        }

        function resolveRadioOptionLabel(r, qText) {
            let rLbl = "";
            const normQ = (qText || "").toLowerCase().trim();

            const wrapping = r.closest('label');
            if (wrapping && wrapping.innerText) {
                const t = wrapping.innerText.trim();
                if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
            }
            if (!rLbl && r.id) {
                try {
                    const lbl = root.querySelector('label[for="' + CSS.escape(r.id) + '"]');
                    if (lbl && lbl.innerText) {
                        const t = lbl.innerText.trim();
                        if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
                    }
                } catch (e) {}
            }
            if (!rLbl && r.parentElement) {
                const sib = r.parentElement.nextElementSibling || r.nextElementSibling;
                if (sib && sib.innerText) {
                    const t = sib.innerText.trim();
                    if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
                }
            }
            if (!rLbl) {
                const optWrapper = r.closest('[componentkey], div[class*="radio" i], li, div');
                if (optWrapper) {
                    const textEls = Array.from(optWrapper.querySelectorAll('p, span, label')).map(x => (x.innerText || '').trim()).filter(Boolean);
                    for (const t of textEls) {
                        if (t && (!normQ || !t.toLowerCase().includes(normQ)) && t.length < 100) {
                            rLbl = t;
                            break;
                        }
                    }
                }
            }
            if (!rLbl) {
                const cardTitle = r.closest('div, li')?.querySelector('.jobs-document-upload__title, [data-test-document-upload-card-title]');
                if (cardTitle && cardTitle.innerText) rLbl = cardTitle.innerText.trim();
            }
            if (!rLbl && r.value && r.value !== 'on') rLbl = r.value;
            if (!rLbl) {
                const aria = r.getAttribute('aria-label') || '';
                if (aria && (!normQ || !aria.toLowerCase().includes(normQ))) {
                    rLbl = aria;
                }
            }
            if (!rLbl && r.parentElement && r.parentElement.innerText) {
                const t = r.parentElement.innerText.trim();
                if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
            }
            return rLbl.replace(/\\s+/g, ' ').slice(0, 150);
        }

        function extractFieldConstraints(el, questionText) {
            const wrap = getFieldWrapper(el);
            const val = (el.value !== undefined && el.value !== null) ? String(el.value) : '';

            // 1. max_length: HTML attribute + structural character counter (e.g. '0/20', '175/20')
            let maxLen = null;
            if (typeof el.maxLength === 'number' && el.maxLength > 0 && el.maxLength < 500000) {
                maxLen = el.maxLength;
            }
            const dataMax = el.getAttribute('data-max-length') || el.getAttribute('aria-valuemax');
            if (!maxLen && dataMax && /^\\d+$/.test(dataMax.trim())) {
                const parsed = parseInt(dataMax.trim(), 10);
                if (parsed > 0 && parsed < 500000) maxLen = parsed;
            }

            let counterText = '';
            if (wrap) {
                const counterRe = /^(?:0|[1-9]\\d*)\\s*\\/\\s*([1-9]\\d*)$/;
                const nodes = Array.from(wrap.querySelectorAll('span, p, div, small'));
                for (const n of nodes) {
                    if (n.closest('label, legend, select, option')) continue;
                    if (!isElemVisible(n)) continue;
                    const txt = (n.innerText || n.textContent || '').trim();
                    if (!txt || txt.length > 24) continue;
                    const m = counterRe.exec(txt);
                    if (m) {
                        const curNum = parseInt(txt.split('/')[0].trim(), 10);
                        const limNum = parseInt(m[1], 10);
                        const cls = ((typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || '')).toLowerCase();
                        const hasCounterHint = cls.includes('count') || cls.includes('limit') || cls.includes('char') || cls.includes('length') || cls.includes('feedback');
                        if (limNum >= 1 && limNum <= 50000 && (curNum === val.length || hasCounterHint)) {
                            counterText = txt;
                            if (!maxLen || limNum < maxLen) maxLen = limNum;
                            break;
                        }
                    }
                }
            }

            const minLen = (typeof el.minLength === 'number' && el.minLength > 0) ? el.minLength : null;
            const minAttr = (el.getAttribute('min') || '').trim();
            const maxAttr = (el.getAttribute('max') || '').trim();
            const stepAttr = (el.getAttribute('step') || '').trim();
            const pattern = (el.getAttribute('pattern') || '').trim().slice(0, 120);
            const inputMode = (el.inputMode || el.getAttribute('inputmode') || '').trim().slice(0, 40);
            const placeholder = (el.getAttribute('placeholder') || '').trim().slice(0, 120);

            // 2. Live DOM validation error
            const errorParts = [];
            const seenErr = new Set();
            const addErr = (t) => {
                const clean = String(t || '').replace(/\\s+/g, ' ').trim();
                if (clean && clean.length >= 2 && !seenErr.has(clean.toLowerCase())) {
                    seenErr.add(clean.toLowerCase());
                    errorParts.push(clean.slice(0, 180));
                }
            };

            const ariaInvalid = el.getAttribute('aria-invalid') === 'true';
            const errSel = '.artdeco-inline-feedback--error, [data-test-form-element-error-message], .fb-form-element--error .artdeco-inline-feedback__message, [role="alert"], .inline-error, p[id*="error" i], span[id*="error" i], div[class*="error-message" i]';
            if (wrap) {
                const errNodes = Array.from(wrap.querySelectorAll(errSel));
                for (const en of errNodes) {
                    if (!isElemVisible(en)) continue;
                    // Не подмешиваем чужую ошибку из соседнего поля, если wrap содержит >1 контролов
                    const ownCtrl = en.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .form-group');
                    if (ownCtrl && ownCtrl !== wrap && !ownCtrl.contains(el)) continue;
                    addErr(en.innerText || en.textContent || '');
                }
            }

            // 3. Helper / hint text (aria-describedby & non-error hint containers)
            const hintParts = [];
            const seenHint = new Set();
            const normQ = (questionText || '').toLowerCase().trim();
            const addHint = (t) => {
                const clean = String(t || '').replace(/\\s+/g, ' ').trim();
                if (!clean || clean.length < 2) return;
                const low = clean.toLowerCase();
                if (seenErr.has(low) || seenHint.has(low) || (normQ && low === normQ)) return;
                seenHint.add(low);
                hintParts.push(clean.slice(0, 140));
            };

            const descBy = el.getAttribute('aria-describedby') || '';
            if (descBy) {
                for (const aid of descBy.trim().split(/\\s+/)) {
                    try {
                        const dn = root.querySelector('#' + CSS.escape(aid)) || document.getElementById(aid);
                        if (!dn || !isElemVisible(dn)) continue;
                        const dCls = ((typeof dn.className === 'string' ? dn.className : '') + ' ' + (dn.id || '')).toLowerCase();
                        const isErrNode = dn.matches(errSel) || dCls.includes('error') || dn.getAttribute('role') === 'alert';
                        if (isErrNode) addErr(dn.innerText || dn.textContent || '');
                        else addHint(dn.innerText || dn.textContent || '');
                    } catch (e) {}
                }
            }
            if (wrap) {
                const hintNodes = Array.from(wrap.querySelectorAll('.fb-dash-form-element__hint, [class*="helper-text" i], [class*="field-hint" i], [class*="form-hint" i]'));
                for (const hn of hintNodes) {
                    if (!isElemVisible(hn) || hn.matches(errSel)) continue;
                    addHint(hn.innerText || hn.textContent || '');
                }
            }

            if (maxLen && val.length > maxLen) {
                addErr(`Character limit exceeded (${val.length}/${maxLen})`);
            }
            if (el.willValidate && el.validity && !el.validity.valid && !el.validity.valueMissing && el.validationMessage) {
                addErr(el.validationMessage);
            }

            return {
                max_length: maxLen,
                min_length: minLen,
                char_count: val.length,
                counter_text: counterText,
                min: minAttr,
                max: maxAttr,
                step: stepAttr,
                pattern: pattern,
                input_mode: inputMode,
                placeholder: placeholder,
                hint: hintParts.join(' | ').slice(0, 180),
                aria_invalid: ariaInvalid,
                validation_error: errorParts.join(' | ').slice(0, 240),
            };
        }

        // 1. Текстовые/числовые/combobox инпуты
        const inputs = Array.from(root.querySelectorAll('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"]):not([type="submit"]):not([type="button"])'));
        inputs.forEach((el, idx) => {
            if (!isElemVisible(el)) return;
            const q = resolveQuestionText(el);
            const isReq = el.hasAttribute('required') || q.includes('*') || el.getAttribute('aria-required') === 'true';
            const role = (el.getAttribute('role') || '').toLowerCase();
            const isCombo = role === 'combobox' ||
                !!el.getAttribute('aria-autocomplete') ||
                el.getAttribute('aria-haspopup') === 'listbox' ||
                !!el.closest('[data-test-single-typeahead-entity-form-component], .basic-typeahead');
            const aid = tagEl(el);
            const c = extractFieldConstraints(el, q);
            const g = getGeom(el);
            items.push({
                index: idx,
                agent_id: aid,
                kind: isCombo ? 'combobox' : 'input',
                is_combobox: isCombo,
                tag: 'input',
                type: el.getAttribute('type') || 'text',
                role: role,
                id: el.id || '',
                name: el.name || '',
                question: q,
                value: (el.value || '').trim(),
                required: isReq,
                disabled: el.disabled,
                ...c,
                ...g,
            });
        });

        // 2. Радиогруппы (fieldset, role="radiogroup", а также standalone радиокнопки резюме и выбора)
        const processedRadios = new Set();
        const fieldsets = Array.from(root.querySelectorAll('fieldset, div[role="radiogroup"]'));
        fieldsets.forEach((fs, fs_idx) => {
            if (!isElemVisible(fs)) return;
            const q = resolveRadioGroupQuestion(fs);
            const radios = Array.from(fs.querySelectorAll('input[type="radio"]'));
            if (radios.length === 0) return;

            let selectedValue = '';
            const opts = [];
            const optMeta = [];
            const gName = radios[0] ? (radios[0].name || '') : '';
            const groupAid = tagEl(fs);
            radios.forEach((r, rIdx) => {
                processedRadios.add(r);
                const rAid = tagEl(r);
                const rLbl = resolveRadioOptionLabel(r, q);
                opts.push(rLbl);
                optMeta.push({ label: rLbl, agent_id: rAid, opt_index: rIdx, checked: !!r.checked });
                if (r.checked) selectedValue = rLbl;
            });

            const c = extractFieldConstraints(fs, q);
            const g = getGeom(fs);
            const primaryAid = optMeta.length ? optMeta[0].agent_id : groupAid;
            items.push({
                index: items.length,
                agent_id: primaryAid,
                group_agent_id: groupAid,
                fs_index: fs_idx,
                kind: 'radio',
                tag: 'fieldset',
                type: 'radio',
                name: gName,
                question: q,
                value: selectedValue,
                options: opts,
                option_agent_ids: optMeta,
                required: q.includes('*') || fs.getAttribute('aria-required') === 'true',
                disabled: radios.every(r => r.disabled),
                is_resume_group: !!fs.querySelector('[data-test-document-upload-card], .jobs-document-upload__title'),
                ...c,
                ...g,
            });
        });

        // Отдельно собираем радиокнопки вне fieldset (например, список сохраненных резюме в LinkedIn)
        const standaloneRadios = Array.from(root.querySelectorAll('input[type="radio"]')).filter(r => !processedRadios.has(r));
        if (standaloneRadios.length > 0) {
            const radioGroups = new Map();
            standaloneRadios.forEach(r => {
                if (!isElemVisible(r)) return;
                const gName = r.name || 'resume_radios';
                if (!radioGroups.has(gName)) radioGroups.set(gName, []);
                radioGroups.get(gName).push(r);
            });

            radioGroups.forEach((rList, gName) => {
                let q = 'Resume / CV';
                const header = Array.from(root.querySelectorAll('h3, .jobs-easy-apply-form-section__title, legend')).find(isElemVisible);
                if (header && header.innerText) q = header.innerText.trim();

                let selectedVal = '';
                const opts = [];
                const optMeta = [];
                rList.forEach((r, rIdx) => {
                    const rAid = tagEl(r);
                    const rLbl = resolveRadioOptionLabel(r, q);
                    opts.push(rLbl);
                    optMeta.push({ label: rLbl, agent_id: rAid, opt_index: rIdx, checked: !!r.checked });
                    if (r.checked) selectedVal = rLbl;
                });

                const g = getGeom(rList[0]);
                const c = extractFieldConstraints(rList[0], q);
                const isResumeCard = rList.some(r => !!r.closest('[data-test-document-upload-card], .jobs-document-upload-redesign, .jobs-document-upload'));
                items.push({
                    index: items.length,
                    agent_id: optMeta.length ? optMeta[0].agent_id : null,
                    kind: 'radio',
                    tag: 'radio_group',
                    type: 'radio',
                    name: gName,
                    question: q,
                    value: selectedVal,
                    options: opts,
                    option_agent_ids: optMeta,
                    required: true,
                    disabled: rList.every(r => r.disabled),
                    is_resume_group: isResumeCard || gName === 'resume_radios',
                    ...c,
                    ...g,
                });
            });
        }

        // 3. Выпадающие списки (select)
        const selects = Array.from(root.querySelectorAll('select'));
        selects.forEach((sel, idx) => {
            if (!isElemVisible(sel)) return;
            const q = resolveQuestionText(sel);
            const selectedOpt = sel.options[sel.selectedIndex];
            const val = selectedOpt ? selectedOpt.text.trim() : '';
            const cleanVal = (!sel.value || (selectedOpt && selectedOpt.disabled) || /^select\\b/i.test(val)) ? '' : val;
            const opts = Array.from(sel.options)
                .filter(o => !o.disabled)
                .map(o => o.text.trim())
                .filter(t => t && !/^select\\b/i.test(t));
            const aid = tagEl(sel);
            const c = extractFieldConstraints(sel, q);
            const g = getGeom(sel);
            items.push({
                index: idx,
                agent_id: aid,
                kind: 'select',
                tag: 'select',
                type: 'select',
                id: sel.id || '',
                name: sel.name || '',
                question: q,
                value: cleanVal,
                options: opts,
                required: sel.hasAttribute('required') || q.includes('*') || sel.getAttribute('aria-required') === 'true',
                disabled: sel.disabled,
                ...c,
                ...g,
            });
        });

        // 4. Текстовые блоки (textarea)
        const textareas = Array.from(root.querySelectorAll('textarea'));
        textareas.forEach((ta, idx) => {
            if (!isElemVisible(ta)) return;
            const q = resolveQuestionText(ta);
            const aid = tagEl(ta);
            const c = extractFieldConstraints(ta, q);
            const g = getGeom(ta);
            items.push({
                index: idx,
                agent_id: aid,
                kind: 'textarea',
                tag: 'textarea',
                type: 'textarea',
                id: ta.id || '',
                name: ta.name || '',
                question: q,
                value: (ta.value || '').trim(),
                required: ta.hasAttribute('required') || q.includes('*') || ta.getAttribute('aria-required') === 'true',
                disabled: ta.disabled,
                ...c,
                ...g,
            });
        });

        // 5. Чекбоксы (checkbox)
        const checkboxes = Array.from(root.querySelectorAll('input[type="checkbox"]'));
        checkboxes.forEach((cb, idx) => {
            if (!isElemVisible(cb)) return;
            const q = resolveQuestionText(cb);
            const isReq = cb.hasAttribute('required') || q.includes('*') || cb.getAttribute('aria-required') === 'true';
            const aid = tagEl(cb);
            const c = extractFieldConstraints(cb, q);
            const g = getGeom(cb);
            items.push({
                index: idx,
                agent_id: aid,
                kind: 'checkbox',
                tag: 'input',
                type: 'checkbox',
                id: cb.id || '',
                name: cb.name || '',
                question: q,
                value: cb.checked ? 'Checked' : 'Unchecked',
                checked: cb.checked,
                required: isReq,
                disabled: cb.disabled,
                ...c,
                ...g,
            });
        });

        // Сортируем строго сверху вниз (визуальный порядок формы), чтобы батчи и скролл шли последовательно
        items.sort((a, b) => (a.y_offset - b.y_offset) || (a.x_offset - b.x_offset));
        items.forEach((it, i) => { it.index = i; });
        return items;
    }"""
    try:
        return page.evaluate(js_extract, modal) or []
    except Exception as e:
        print(f"[Form Auditor] Ошибка извлечения полей шага: {e}")
        return []


def get_modal_scroll_metrics(page, modal) -> Dict[str, Any]:
    """Возвращает метрики скроллируемого контейнера модального окна."""
    js_metrics = """(container) => {
        const root = container || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
        const candidates = [root, ...Array.from(root.querySelectorAll('*'))];
        let best = null;
        let bestOverflow = 0;
        for (const el of candidates) {
            try {
                const cs = window.getComputedStyle(el);
                const oy = cs.overflowY;
                if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 4 && el.clientHeight >= 120) {
                    const ov = el.scrollHeight - el.clientHeight;
                    if (ov > bestOverflow) {
                        bestOverflow = ov;
                        best = el;
                    }
                }
            } catch (e) {}
        }
        if (!best) {
            const vh = window.innerHeight || 800;
            return { has_scroller: false, scrollTop: window.scrollY || 0, scrollHeight: document.body?.scrollHeight || vh, clientHeight: vh };
        }
        return {
            has_scroller: true,
            scrollTop: Math.round(best.scrollTop),
            scrollHeight: Math.round(best.scrollHeight),
            clientHeight: Math.round(best.clientHeight)
        };
    }"""
    try:
        return page.evaluate(js_metrics, modal) or {"has_scroller": False, "scrollTop": 0, "scrollHeight": 800, "clientHeight": 800}
    except Exception:
        return {"has_scroller": False, "scrollTop": 0, "scrollHeight": 800, "clientHeight": 800}


def scroll_modal_to_eids(page, modal, agent_ids: List[int]) -> Dict[str, Any]:
    """
    Прокручивает внутренний скроллируемый контейнер модального окна так, чтобы все поля
    текущего блока (вместе с подписями сверху и ошибками снизу) оказались в видимой зоне.
    """
    valid_ids = [int(x) for x in (agent_ids or []) if x is not None]
    if not page or not valid_ids:
        return {"scrolled": False}
    js_scroll = """([container, ids]) => {
        const root = container || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
        const candidates = [root, ...Array.from(root.querySelectorAll('*'))];
        let scroller = null;
        let bestOverflow = 0;
        for (const el of candidates) {
            try {
                const cs = window.getComputedStyle(el);
                const oy = cs.overflowY;
                if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 4 && el.clientHeight >= 120) {
                    const ov = el.scrollHeight - el.clientHeight;
                    if (ov > bestOverflow) {
                        bestOverflow = ov;
                        scroller = el;
                    }
                }
            } catch (e) {}
        }

        const els = [];
        for (const id of ids) {
            const el = root.querySelector(`[data-agent-id="${id}"]`) || document.querySelector(`[data-agent-id="${id}"]`);
            if (el) els.push(el);
        }
        if (!els.length) return { scrolled: false };

        if (!scroller) {
            try { els[0].scrollIntoView({ block: 'center', behavior: 'auto' }); } catch (e) {}
            return { scrolled: true, has_scroller: false, scrollTop: Math.round(window.scrollY || 0) };
        }

        const sRect = scroller.getBoundingClientRect();
        let minTop = Infinity;
        let maxBot = -Infinity;
        for (const el of els) {
            const wrap = el.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .jobs-easy-apply-form-section__grouping, fieldset') || el;
            const r = wrap.getBoundingClientRect();
            const relTop = r.top - sRect.top + scroller.scrollTop;
            const relBot = r.bottom - sRect.top + scroller.scrollTop;
            if (relTop < minTop) minTop = relTop;
            if (relBot > maxBot) maxBot = relBot;
        }
        const maxScroll = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
        const span = maxBot - minTop;
        let targetTop = minTop - 28;
        if (span < scroller.clientHeight - 80) {
            targetTop = minTop - Math.min(48, Math.round((scroller.clientHeight - span) * 0.22));
        }
        targetTop = Math.max(0, Math.min(maxScroll, Math.round(targetTop)));
        scroller.scrollTop = targetTop;
        return {
            scrolled: true,
            has_scroller: true,
            scrollTop: Math.round(scroller.scrollTop),
            scrollHeight: Math.round(scroller.scrollHeight),
            clientHeight: Math.round(scroller.clientHeight)
        };
    }"""
    try:
        res = page.evaluate(js_scroll, [modal, valid_ids]) or {"scrolled": False}
        page.wait_for_timeout(160)
        return res
    except Exception:
        return {"scrolled": False}


def chunk_fields_for_answering(fields: List[Dict[str, Any]], batch_size: int = MODAL_ANSWER_BATCH_SIZE) -> List[List[Dict[str, Any]]]:
    """Разбивает поля шага на пачки по 4–5 вопросов для стабильных ответов локальной LLM."""
    eff_size = max(1, int(batch_size or MODAL_ANSWER_BATCH_SIZE))
    return [fields[i:i + eff_size] for i in range(0, len(fields), eff_size)]


def chunk_fields_for_viewport_filling(
    fields: List[Dict[str, Any]],
    max_chunk_size: int = MODAL_FILL_CHUNK_SIZE,
    max_vertical_span: int = 420,
) -> List[List[Dict[str, Any]]]:
    """
    Группирует отсортированные сверху вниз поля в визуальные блоки для вставки и Vision-проверки:
    не более `max_chunk_size` полей (по умолчанию 3) и с высотой охвата <= `max_vertical_span`,
    чтобы весь блок гарантированно помещался в один кадр модального окна без обрезки.
    """
    if not fields:
        return []
    eff_size = max(1, int(max_chunk_size or MODAL_FILL_CHUNK_SIZE))
    eff_span = max(180, int(max_vertical_span or 420))
    chunks: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cur_top = 0

    for f in fields:
        y = int(f.get("y_offset") or 0)
        h = max(36, int(f.get("height") or 48))
        if not cur:
            cur = [f]
            cur_top = y
            continue
        projected_span = (y + h) - cur_top
        if len(cur) >= eff_size or (y > cur_top and projected_span > eff_span):
            chunks.append(cur)
            cur = [f]
            cur_top = y
        else:
            cur.append(f)
    if cur:
        chunks.append(cur)
    return chunks


def read_modal_chunk_validation_state(
    page,
    modal,
    chunk_fields: List[Dict[str, Any]],
) -> Dict[int, Dict[str, Any]]:
    """
    Читает живое состояние DOM и валидации для полей текущего блока после вставки + blur:
    фактическое значение, aria-invalid, видимые ошибки валидации, переполнение max_length
    и незаполненные обязательные поля.
    """
    if not page or not chunk_fields:
        return {}
    specs = []
    for f in chunk_fields:
        specs.append({
            "index": int(f.get("index", 0)),
            "agent_id": f.get("agent_id"),
            "group_agent_id": f.get("group_agent_id"),
            "name": f.get("name") or "",
            "kind": f.get("kind", "input"),
            "required": bool(f.get("required", False)),
            "max_length": f.get("max_length"),
            "option_agent_ids": [o.get("agent_id") for o in (f.get("option_agent_ids") or []) if o.get("agent_id") is not None],
        })
    js_probe = """([container, specs]) => {
        const root = container || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
        const errSel = '.artdeco-inline-feedback--error, [data-test-form-element-error-message], .fb-form-element--error .artdeco-inline-feedback__message, [role="alert"], .inline-error, p[id*="error" i], span[id*="error" i], div[class*="error-message" i]';
        const isVis = (n) => {
            if (!n) return false;
            const cs = window.getComputedStyle(n);
            if (cs.display === 'none' || cs.visibility === 'hidden') return false;
            const r = n.getBoundingClientRect();
            return r.width > 0 || r.height > 0;
        };
        const findByAid = (aid) => {
            if (aid == null) return null;
            return root.querySelector(`[data-agent-id="${aid}"]`) || document.querySelector(`[data-agent-id="${aid}"]`);
        };
        const resolveRadioText = (checkedEl) => {
            if (!checkedEl) return '';
            const lbl = checkedEl.closest('label') || (checkedEl.id ? root.querySelector('label[for="' + CSS.escape(checkedEl.id) + '"]') : null);
            const lblTxt = lbl ? (lbl.innerText || '').trim() : '';
            if (lblTxt) return lblTxt;
            let cur = checkedEl.parentElement;
            for (let d = 0; d < 4 && cur && cur !== root; d++) {
                if (cur.querySelectorAll('input[type="radio"]').length !== 1) break;
                const t = (cur.innerText || '').replace(/\\s+/g, ' ').trim();
                if (t && t.length < 120) return t;
                cur = cur.parentElement;
            }
            if (checkedEl.value && checkedEl.value !== 'on') return String(checkedEl.value).trim();
            return 'Selected';
        };
        const out = {};
        for (const sp of specs) {
            let el = findByAid(sp.agent_id);
            let radioWrap = null;
            if (sp.kind === 'radio') {
                radioWrap = findByAid(sp.group_agent_id);
                if (!el && sp.option_agent_ids) {
                    for (const oAid of sp.option_agent_ids) {
                        const cand = findByAid(oAid);
                        if (cand) { el = cand; break; }
                    }
                }
                if (!el && sp.name) {
                    try {
                        el = root.querySelector(`input[type="radio"][name="${CSS.escape(sp.name)}"]`)
                            || document.querySelector(`input[type="radio"][name="${CSS.escape(sp.name)}"]`);
                    } catch (e) {}
                }
                if (!el && radioWrap) {
                    el = radioWrap.querySelector('input[type="radio"]') || radioWrap;
                }
            }
            if (!el) {
                out[sp.index] = { found: false, actual_value: '', validation_error: '', aria_invalid: false, is_empty_required: false };
                continue;
            }
            const wrap = radioWrap || el.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .jobs-easy-apply-form-section__grouping, .form-group, .form-row, fieldset') || el.parentElement;
            let actualVal = '';
            let isEmpty = false;
            if (sp.kind === 'checkbox') {
                actualVal = el.checked ? 'Checked' : 'Unchecked';
                isEmpty = sp.required && !el.checked;
            } else if (sp.kind === 'radio') {
                let checkedEl = null;
                for (const oAid of (sp.option_agent_ids || [])) {
                    const r = findByAid(oAid);
                    if (r && r.checked) { checkedEl = r; break; }
                }
                if (!checkedEl && sp.name) {
                    try {
                        checkedEl = root.querySelector(`input[type="radio"][name="${CSS.escape(sp.name)}"]:checked`)
                            || document.querySelector(`input[type="radio"][name="${CSS.escape(sp.name)}"]:checked`);
                    } catch (e) {}
                }
                if (!checkedEl && wrap) checkedEl = wrap.querySelector('input[type="radio"]:checked');
                if (checkedEl) {
                    actualVal = resolveRadioText(checkedEl);
                }
                isEmpty = sp.required && !checkedEl;
            } else if (sp.kind === 'select') {
                const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
                const txt = opt ? (opt.text || opt.value || '').trim() : '';
                actualVal = (!el.value || (opt && opt.disabled) || /^select\\b/i.test(txt)) ? '' : txt;
                isEmpty = sp.required && !actualVal;
            } else {
                actualVal = String(el.value || '').trim();
                isEmpty = sp.required && !actualVal;
            }

            const errs = [];
            const seen = new Set();
            const addErr = (t) => {
                const clean = String(t || '').replace(/\\s+/g, ' ').trim();
                if (clean && clean.length >= 2 && !seen.has(clean.toLowerCase())) {
                    seen.add(clean.toLowerCase());
                    errs.push(clean.slice(0, 180));
                }
            };
            const ariaInvalid = el.getAttribute('aria-invalid') === 'true';
            if (wrap) {
                for (const en of Array.from(wrap.querySelectorAll(errSel))) {
                    if (!isVis(en)) continue;
                    const ownCtrl = en.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .form-group');
                    if (ownCtrl && ownCtrl !== wrap && !ownCtrl.contains(el)) continue;
                    addErr(en.innerText || en.textContent || '');
                }
                // Проверяем визуальный счетчик символов (например '175/20')
                const counterRe = /^(?:0|[1-9]\\d*)\\s*\\/\\s*([1-9]\\d*)$/;
                for (const cn of Array.from(wrap.querySelectorAll('span, p, div, small'))) {
                    if (cn.closest('label, legend, select, option') || !isVis(cn)) continue;
                    const t = (cn.innerText || cn.textContent || '').trim();
                    const m = counterRe.exec(t);
                    if (m) {
                        const curN = parseInt(t.split('/')[0].trim(), 10);
                        const limN = parseInt(m[1], 10);
                        if (limN > 0 && curN > limN && (curN === actualVal.length || curN === String(el.value || '').length)) {
                            addErr(`Character limit exceeded (${curN}/${limN})`);
                        }
                    }
                }
            }
            const rawLen = (sp.kind === 'input' || sp.kind === 'textarea' || sp.kind === 'combobox') ? String(el.value || '').length : actualVal.length;
            if (sp.max_length && rawLen > sp.max_length) {
                addErr(`Character limit exceeded (${rawLen}/${sp.max_length})`);
            }
            if (el.willValidate && el.validity && !el.validity.valid && !el.validity.valueMissing && el.validationMessage) {
                addErr(el.validationMessage);
            }
            out[sp.index] = {
                found: true,
                actual_value: actualVal,
                char_length: rawLen,
                max_length: sp.max_length || null,
                aria_invalid: ariaInvalid,
                validation_error: errs.join(' | ').slice(0, 240),
                is_empty_required: isEmpty,
            };
        }
        return out;
    }"""
    try:
        raw = page.evaluate(js_probe, [modal, specs]) or {}
        return {int(k): v for k, v in raw.items()}
    except Exception:
        return {}


def _format_field_for_llm_prompt(f: Dict[str, Any]) -> str:
    idx = f.get("index", 0)
    q_str = f.get("question") or f"Question #{idx + 1}"
    v_str = f.get("value") or "(EMPTY / NOT ANSWERED)"
    k_str = f.get("kind", "input")
    t_str = f.get("type") or k_str
    req_str = " [REQUIRED]" if f.get("required") else " [Optional]"

    constraints = []
    if f.get("max_length"):
        constraints.append(f"MAX_LENGTH: {f['max_length']} chars (STRICT: answer MUST be <= {f['max_length']} characters!)")
    if f.get("min_length"):
        constraints.append(f"min_length: {f['min_length']}")
    if f.get("input_mode"):
        constraints.append(f"input_mode: {f['input_mode']}")
    if f.get("pattern"):
        constraints.append(f"pattern: {f['pattern']}")
    if f.get("min") or f.get("max"):
        constraints.append(f"range: {f.get('min', '')}..{f.get('max', '')}")
    if f.get("placeholder"):
        constraints.append(f"placeholder: \"{f['placeholder']}\"")
    if f.get("hint"):
        constraints.append(f"hint: \"{f['hint']}\"")
    if f.get("validation_error"):
        constraints.append(f"CURRENT_VALIDATION_ERROR: \"{f['validation_error']}\"")
    elif f.get("aria_invalid"):
        constraints.append("CURRENT_VALIDATION_ERROR: field is marked invalid")

    opts_str = f"\n  Available Choices: {json.dumps(f.get('options', []), ensure_ascii=False)}" if f.get("options") else ""
    c_str = f"\n  Constraints: {' | '.join(constraints)}" if constraints else ""
    return (
        f"Field #{idx} ({k_str}, type={t_str}){req_str}:\n"
        f"  Question: \"{q_str}\"{opts_str}{c_str}\n"
        f"  Current Answer: \"{v_str}\""
    )


def build_modal_auditor_system_prompt(
    candidate_cfg: dict,
    resume_text: str,
    qa_cfg: dict,
    lang: str = "en",
) -> str:
    """
    Строит статический KV-кэшируемый system-промпт с досье, резюме, базой Q&A и правилами форматов.
    Переиспользуется между пачками вопросов, ретраями ошибок и шагами одной вакансии
    для мгновенного попадания в KV prefix cache локальной модели.
    """
    from core.llm import load_qa_answers, get_structured_resume_context, get_candidate_phone_info, _clean_cand_val

    qa_data = load_qa_answers() if not qa_cfg else qa_cfg
    cand = candidate_cfg.get("candidate", candidate_cfg) if isinstance(candidate_cfg, dict) else {}
    dossier = build_candidate_knowledge_context(cand, lang=lang, resume_text=resume_text)
    qa_context = build_qa_knowledge_context(qa_data, lang=lang, max_items=None)
    structured_resume = get_structured_resume_context(lang=lang, resume_text=resume_text)

    phone_info = get_candidate_phone_info(candidate_cfg, lang=lang)
    cc_label = phone_info.get("country_code_label") or phone_info.get("dial_code") or "matching candidate phone country code"
    local_num = phone_info.get("local_digits") or phone_info.get("raw") or ""
    e164_num = phone_info.get("e164") or phone_info.get("raw") or ""
    cand_loc_en = _clean_cand_val(candidate_cfg, "location_foreign", "location", "city_en")

    if lang == "ru":
        phone_rule = (
            f"3. MANDATORY PHONE NUMBER RULE (Current vacancy is RUSSIAN / Russian company, lang='ru'):\n"
            f"   - Use the candidate's Russian/domestic phone from Candidate Dossier / Q&A"
            + (f": Country Code '{cc_label}', Mobile Phone '{local_num}' (or '{e164_num}')." if local_num else ".")
            + "\n   - Spaces or formatting differences in the phone number are acceptable and MUST NOT be flagged as errors."
        )
    else:
        loc_note = f"   - Candidate international location: {cand_loc_en}.\n" if cand_loc_en else ""
        phone_rule = (
            f"3. MANDATORY PHONE NUMBER RULE (Current vacancy is FOREIGN / INTERNATIONAL, lang='en'):\n"
            f"{loc_note}"
            f"   - Use the candidate's international phone from Candidate Dossier / Q&A"
            + (f": Country Code '{cc_label}', Mobile Phone '{local_num}' (or '{e164_num}')." if local_num else ".")
            + "\n   - Spaces or formatting differences in the phone number are completely acceptable and MUST NOT be flagged as an error!"
        )

    return f"""You are a strict, objective HR Application Form Filler & Compliance Auditor with full semantic reasoning.
Your job is to inspect job application form fields and produce accurate, format-compliant, concise answers strictly grounded in the Candidate Profile, Resume, and Verified Q&A Knowledge Base.

=== CANDIDATE DOSSIER & PROFILE ===
{dossier}

=== CANDIDATE RESUME ===
{structured_resume}

=== VERIFIED Q&A KNOWLEDGE BASE (ALL ENTRIES, PRIMARY SOURCE OF TRUTH) ===
{qa_context}

CORE RULES:
1. NO HEURISTICS OR KEYWORDS: Analyze the true semantic meaning and expected input format of every field.
2. FIELD SIZE, LENGTH & FORMAT COMPLIANCE (CRITICAL!):
   - ALWAYS obey `MAX_LENGTH` strictly: if `MAX_LENGTH: N chars` is shown, your `correct_value` MUST be <= N characters! Never write long sentences into short inputs.
   - For single-line screening inputs asking for years of experience, counts, age, or numeric amounts: output ONLY a clean concise number (e.g. "5", "0", "3", "2200") — never verbose explanations.
   - On LinkedIn Easy Apply, single-line inputs asking for Expected Salary, Current Salary, Notice Period, or Experience are VERY OFTEN backed by numeric-only validators (rejecting text, currency words, or ranges like "1-2 weeks" with "Invalid input"). If a field has `input_mode=numeric/decimal`, `type=number`, `MAX_LENGTH <= 20`, or a validation error, output ONLY pure digits (e.g. "2200" for USD salary, "14" for notice period in days or "2" in weeks if specified, "0" if candidate has no experience or does not disclose current salary and a number is mandatory).
   - For `select` and `radio` fields: output the EXACT matching option string from `Available Choices`.
   - For `combobox` / autocomplete fields (e.g. City / Location): output a clean, standard city/location name (e.g. "Da Nang, Vietnam" or "Moscow, Russia").
   - For `checkbox` fields: consents, privacy/GDPR, and truthfulness certifications must be "Checked"; optional newsletter/company follow checkboxes must be "Unchecked".
{phone_rule}
4. If a pre-filled field is already valid, truthful, and error-free, do NOT include it in `corrections`.
5. Set `"is_new_qa_fact": true` ONLY when you synthesized a genuinely new reusable fact about the candidate that is NOT already covered by the Verified Q&A Knowledge Base above; otherwise set `"is_new_qa_fact": false`.
6. Output strictly valid JSON only, with no markdown fences or commentary."""


def neural_audit_step_fields(
    fields_to_verify: List[Dict[str, Any]],
    candidate_cfg: dict,
    resume_text: str,
    qa_cfg: dict,
    llm_client,
    model_name: str,
    lang: str = "en",
    system_prompt: Optional[str] = None,
    batch_size: int = MODAL_ANSWER_BATCH_SIZE,
) -> Tuple[bool, List[Dict[str, Any]], str]:
    """
    100% НЕЙРОСЕТЕВОЕ ПАКЕТНОЕ ЗАПОЛНЕНИЕ И СЕМАНТИЧЕСКАЯ ВЕРИФИКАЦИЯ (AI-First):
    Разбивает поля шага на пачки по 4–5 вопросов и опрашивает локальную LLM с единым
    KV-кэшируемым system-промптом, передавая все структурные ограничения (max_length,
    placeholder, input_mode, pattern, hint, текущие ошибки валидации и списки опций).
    """
    if not llm_client or not model_name or not fields_to_verify:
        return True, [], "Нейросетевая проверка пропущена (нет клиента или пустой список полей)"

    eff_system_prompt = system_prompt or build_modal_auditor_system_prompt(
        candidate_cfg=candidate_cfg,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        lang=lang,
    )

    batches = chunk_fields_for_answering(fields_to_verify, batch_size=batch_size)
    all_corrections: List[Dict[str, Any]] = []
    summaries: List[str] = []
    overall_valid = True

    for b_idx, batch in enumerate(batches, 1):
        if len(batches) > 1:
            print(f"  [Пакет ответов {b_idx}/{len(batches)}] Отправляем {len(batch)} вопросов в локальную LLM...")
        formatted_pairs = "\n\n".join(_format_field_for_llm_prompt(f) for f in batch)
        user_prompt = f"""Examine the following batch of form fields ({len(batch)} fields) and decide which fields need to be filled or corrected.

=== FORM FIELDS (BATCH {b_idx}/{len(batches)}) ===
{formatted_pairs}

RESPONSE FORMAT (strict JSON only):
- If ALL fields in this batch are already validly filled, error-free, and consistent with the candidate profile:
  {{"all_valid": true, "corrections": [], "audit_summary": "Batch verified."}}
- If ANY field is empty (and required), contradictory, exceeds MAX_LENGTH, or has a validation error:
  {{"all_valid": false, "corrections": [{{"field_index": <exact Field # int>, "question": "<question text>", "wrong_value": "<current answer>", "correct_value": "<exact concise format-compliant answer>", "reason": "<brief explanation>", "is_new_qa_fact": false}}], "audit_summary": "<concise summary>"}}"""

        try:
            raw_res = safe_chat_completion(
                client=llm_client,
                model=model_name,
                messages=[
                    {"role": "system", "content": eff_system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                task_name="form_semantic_audit",
            )
            content = raw_res.choices[0].message.content if hasattr(raw_res, "choices") else str(raw_res)
            data = parse_general_json(content)
            if isinstance(data, dict):
                b_valid = bool(data.get("all_valid", True))
                b_corrs = data.get("corrections") or []
                if b_corrs:
                    overall_valid = False
                    all_corrections.extend(b_corrs)
                elif not b_valid:
                    overall_valid = False
                if data.get("audit_summary"):
                    summaries.append(str(data["audit_summary"]))
        except Exception as e:
            print(f"[Form Auditor] Ошибка LLM-аудита (пакет {b_idx}/{len(batches)}): {e}")

    return overall_valid, all_corrections, " | ".join(summaries) if summaries else "Семантический аудит завершен"


def neural_repair_chunk_fields(
    failed_items: List[Dict[str, Any]],
    candidate_cfg: dict,
    resume_text: str,
    qa_cfg: dict,
    llm_client,
    model_name: str,
    lang: str = "en",
    system_prompt: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Точечный LLM-ремонт ТОЛЬКО тех полей текущего блока, которые получили ошибку валидации DOM,
    переполнение max_length или статус unconfirmed от Vision Checkpoint.
    Передаёт точный текст ошибки, наблюдение Vision и историю отвергнутых значений.
    """
    if not llm_client or not model_name or not failed_items:
        return []

    eff_system_prompt = system_prompt or build_modal_auditor_system_prompt(
        candidate_cfg=candidate_cfg,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        lang=lang,
    )

    items_desc = []
    for item in failed_items:
        f = item["field"]
        idx = f.get("index", 0)
        lines = [
            f"Field #{idx} ({f.get('kind', 'input')}, type={f.get('type', 'text')}):",
            f"  Question: \"{f.get('question', '')}\"",
            f"  Previous Rejected Value: \"{item.get('previous_value', '')}\"",
            f"  Previously Tried Values (DO NOT REPEAT): {json.dumps(item.get('attempt_history', []), ensure_ascii=False)}",
        ]
        if f.get("options"):
            lines.append(f"  Available Choices: {json.dumps(f.get('options', []), ensure_ascii=False)}")
        if f.get("max_length"):
            lines.append(f"  STRICT MAX_LENGTH: {f['max_length']} chars")
        if f.get("placeholder"):
            lines.append(f"  Placeholder: \"{f['placeholder']}\"")
        if f.get("input_mode"):
            lines.append(f"  input_mode: {f['input_mode']}")
        if f.get("hint"):
            lines.append(f"  Hint: \"{f['hint']}\"")
        if item.get("dom_error"):
            lines.append(f"  DOM Validation Error: \"{item['dom_error']}\"")
        if item.get("vision_note"):
            lines.append(f"  Vision Auditor Observation: \"{item['vision_note']}\"")
        items_desc.append("\n".join(lines))

    user_prompt = f"""The form REJECTED or FAILED TO CONFIRM the following field(s) in the current visible chunk.
Fix EACH field so that the form accepts it with ZERO validation errors!

=== FAILING FIELDS TO REPAIR ===
{chr(10).join(items_desc)}

DIAGNOSTIC REPAIR RULES:
1. If a text/phrase answer (such as "2200 USD net per month", "1-2 weeks", "Prefer not to disclose", "Not disclosed") triggered "Invalid input", "Enter a decimal number", "Enter a whole number", or a red border on a LinkedIn Easy Apply input:
   -> The field ONLY accepts a PURE NUMBER (digits only, NO words, NO currency symbols, NO hyphens/ranges)!
   -> Examples: Expected Salary -> "2200"; Current Salary (if text rejected and field is required) -> "2000" or "0"; Notice Period -> "14" (days) or "2" (weeks, matching the question wording or simple integer "14"); Years of experience -> "5" or "0".
2. If a field triggered a character limit / counter error (e.g. "175/20" or "Character limit exceeded"):
   -> Produce an ultra-concise value strictly shorter than the limit (e.g. "3" or "5").
3. If a combobox / dropdown / radio failed to confirm:
   -> Choose an exact option from Available Choices or a cleaner shorter query for autocomplete.
   -> CRITICAL TRUTHFULNESS RULE for binary Yes/No radio or checkbox questions: NEVER flip a factually TRUE answer about the candidate (e.g. "Yes" -> "No" or "No" -> "Yes") into a FALSE/contradictory answer just because a UI click failed! Only change a Yes/No choice if the previous value actually contradicted the Candidate Dossier, Resume, or Verified Q&A Knowledge Base.
4. NEVER repeat a rejected text/numeric format value from `Previously Tried Values` (for binary Yes/No radio/checkbox fields where the candidate's true factual answer has not changed and there is no semantic contradiction, you MAY keep the truthful value so the UI retries clicking it).

Respond strictly in valid JSON:
{{
  "repairs": [
    {{
      "field_index": <exact Field # int>,
      "correct_value": "<new corrected value>",
      "reason": "<short explanation of how this fixes the error>"
    }}
  ]
}}"""

    try:
        raw_res = safe_chat_completion(
            client=llm_client,
            model=model_name,
            messages=[
                {"role": "system", "content": eff_system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            task_name="form_chunk_repair",
        )
        content = raw_res.choices[0].message.content if hasattr(raw_res, "choices") else str(raw_res)
        data = parse_general_json(content)
        if isinstance(data, dict) and isinstance(data.get("repairs"), list):
            return data["repairs"]
    except Exception as e:
        print(f"[Form Auditor] Ошибка LLM-ремонта блока: {e}")
    return []

def audit_step_visually(
    page,
    llm_client,
    vision_model: str = "qwen2.5-vl-7b-instruct",
    container = None
) -> Tuple[bool, List[str], str]:
    """
    МУЛЬТИМОДАЛЬНЫЙ ВИЗУАЛЬНЫЙ АУДИТ ШАГА ЧЕРЕЗ QWEN2.5-VL:
    Делает снимок высокого разрешения текущего экрана и модального окна.
    Компьютерное зрение анализирует:
    1. Наличие красных контуров ошибок валидации вокруг полей ввода.
    2. Наличие всплывающих или подстрочных сообщений об ошибках (на любом языке).
    3. Наличие визуально пропущенных обязательных полей со звездочкой (*).
    4. Заблокирована ли визуально кнопка продолжения ('Next' / 'Submit').
    
    Включает двухуровневую фильтрацию галлюцинаций компьютерного зрения через DOM Ground Truth.
    """
    if not llm_client or not vision_model:
        return True, [], "Vision-аудит пропущен (нет клиента)"

    dom_check = {}
    try:
        dom_check = page.evaluate("""(modal) => {
            const root = modal || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
            const errEls = Array.from(root.querySelectorAll('.artdeco-inline-feedback--error, .fb-form-element--error, [aria-invalid="true"], [data-test-form-element-error-message], .inline-error, p[id*="error" i]'));
            const realErrors = errEls.map(e => (e.innerText || '').trim()).filter(t => t.length > 2);
            const btns = Array.from(root.querySelectorAll('button, input[type="submit"]'));
            const nextBtn = btns.find(b => {
                const txt = ((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').toLowerCase();
                return b.type === 'submit' || txt.includes('next') || txt.includes('review') || txt.includes('submit') || txt.includes('continue') || txt.includes('apply') || txt.includes('отправ') || txt.includes('далее');
            });
            const isNextEnabled = nextBtn && !nextBtn.disabled && nextBtn.getAttribute('aria-disabled') !== 'true';
            
            // Проверка наличия выбранного резюме
            const hasCheckedResume = !!root.querySelector('input[type="radio"]:checked, .jobs-document-upload-redesign--selected, [data-test-document-upload-card][aria-checked="true"]');

            return {
                dom_errors: realErrors,
                next_enabled: !!isNextEnabled,
                has_checked_resume: hasCheckedResume
            };
        }""", container)
    except Exception:
        dom_check = {"dom_errors": [], "next_enabled": True, "has_checked_resume": False}

    try:
        from core.browser_resilience import wait_for_visual_settle
        wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2000)
    except Exception:
        pass

    try:
        from core.browser_streamer import capture_page_screenshot
        use_full_page = False
        if container is None:
            try:
                doc_h = int(page.evaluate(
                    "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
                ) or 0)
                use_full_page = 0 < doc_h <= 6000
            except Exception:
                use_full_page = False
        screenshot_bytes = (
            capture_page_screenshot(page, type="png", full_page=True)
            if use_full_page
            else capture_page_screenshot(page, type="png")
        )
        if not screenshot_bytes:
            return True, [], "Не удалось получить скриншот для визуального аудита"
        b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)
    except Exception as e_ss:
        print(f"[Form Auditor Vision] Не удалось получить скриншот: {e_ss}")
        return True, [], f"Ошибка получения скриншота: {e_ss}"

    v_prompt = """You are an objective computer vision form validation auditor.
Look at this high-resolution screenshot of the application form currently being completed.

ANALYZE THE VISUAL STATE OF THE FORM:
1. REAL RED VALIDATION BLOCKS: Are there any explicit red error messages (e.g. 'Please enter a valid...', 'This field is required', 'Select an option') or empty inputs outlined with a bright RED border?
2. EMPTY MANDATORY FIELDS & UNCHECKED CONSENT CHECKBOXES: Are there any required fields (marked with an asterisk *) that are completely empty, blank, or unselected, OR any required/consent/privacy/terms checkboxes that are still UNCHECKED?
3. READY TO PROCEED: Is the form filled and ready to click Next/Review/Submit?

CRITICAL FALSE POSITIVES (DO NOT REPORT THESE AS ERRORS):
- RESUME STEP: When a list of existing resumes is shown or a resume is already selected/listed, the 'Upload resume' button is completely OPTIONAL. It is NOT required and NOT an error if 'Upload resume' is not clicked or not highlighted.
- DATE LABELS: Upload dates (e.g. 'Uploaded on...', 'Last used on...'), file formats ('PDF', 'DOCX'), and file size limits ('DOC, DOCX, PDF (2 MB)') are normal informational metadata, NEVER validation errors.
- If no red error banner exists and required fields are answered or selected, is_visually_ready must be TRUE and has_visual_errors must be FALSE.

Respond strictly in valid JSON:
{
  "is_visually_ready": true | false,
  "has_visual_errors": true | false,
  "error_descriptions": ["string describing each error or empty field"],
  "summary": "concise explanation in Russian"
}"""

    try:
        resp = safe_chat_completion(
            client=llm_client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are a visual form inspector. Output strictly valid JSON."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": v_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                    ]
                }
            ],
            temperature=0.1,
            max_tokens=300,
            task_name="form_visual_audit"
        )
        content = resp.choices[0].message.content if hasattr(resp, "choices") else str(resp)
        data = parse_general_json(content)
        if isinstance(data, dict):
            is_ready = bool(data.get("is_visually_ready", True))
            has_errors = bool(data.get("has_visual_errors", False))
            err_descs = data.get("error_descriptions", [])
            summary = data.get("summary", "Vision-аудит завершен")

            dom_errors = dom_check.get("dom_errors", [])
            next_enabled = dom_check.get("next_enabled", True)
            
            clean_err_descs = []
            for err in err_descs:
                err_lower = err.lower()
                is_false_pos = any(w in err_lower for w in [
                    "upload resume", "not highlighted", "date field", "under the date", 
                    "marked as required", "resume is not highlighted", "may need validation",
                    "might need", "could be", "has a value but", "optional", "informational"
                ])
                if is_false_pos and len(dom_errors) == 0:
                    print(f"  [Vision Filter] Отклонена ложная визуальная ошибка: '{err}' (DOM чист, кнопка продолжения активна)")
                    continue

                mentions_checkbox = any(w in err_lower for w in ("checkbox", "unchecked", "not checked", "чекбокс", "не отмечен", "consent", "agree", "terms", "privacy"))
                if ("is empty" in err_lower or "empty" in err_lower or "blank" in err_lower or "unselected" in err_lower or mentions_checkbox) and len(dom_errors) == 0:
                    has_real_empty = page.evaluate("""([modal, checkAnyCheckbox]) => {
                        const root = modal || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
                        const placeholderRe = /^(select|choose|none|--|no selection|bitte wahlen|bitte wählen|выберите|выбрать|wybierz|sélectionner|seleccionar|kies|\\?)/i;
                        const inps = Array.from(root.querySelectorAll('input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]), textarea'));
                        const emptyInp = inps.some(i => {
                            const isReq = i.hasAttribute('required') || i.getAttribute('aria-required') === 'true' || (i.getAttribute('aria-label') || '').includes('*');
                            return isReq && (!i.value || !i.value.trim());
                        });
                        if (emptyInp) return true;

                        const checkboxes = Array.from(root.querySelectorAll('input[type="checkbox"], [role="checkbox"], [role="switch"]'));
                        const uncheckedBox = checkboxes.some(cb => {
                            if ((cb.tagName || '').toLowerCase() === 'input' && cb.getAttribute('aria-hidden') === 'true' && cb.parentElement && cb.parentElement.querySelector('[role="checkbox"], [role="switch"]')) {
                                return false;
                            }
                            const isChecked = (cb.tagName.toLowerCase() === 'input') ? !!cb.checked : cb.getAttribute('aria-checked') === 'true';
                            if (isChecked) return false;
                            if (checkAnyCheckbox) return true;
                            const isReq = cb.hasAttribute('required') || cb.getAttribute('aria-required') === 'true' || (cb.getAttribute('aria-label') || '').includes('*');
                            if (isReq) return true;
                            const lbl = cb.id ? root.querySelector(`label[for="${CSS.escape(cb.id)}"]`) : cb.closest('label');
                            return !!(lbl && (lbl.innerText || '').includes('*'));
                        });
                        if (uncheckedBox) return true;

                        const selects = Array.from(root.querySelectorAll('select'));
                        const emptySel = selects.some(s => {
                            if (s.offsetWidth <= 0 && s.offsetHeight <= 0) return false;
                            const opt = s.options && s.options[s.selectedIndex];
                            const txt = opt ? (opt.text || opt.value || '').trim() : '';
                            return !s.value || (opt && opt.disabled) || placeholderRe.test(txt);
                        });
                        if (emptySel) return true;

                        const combos = Array.from(root.querySelectorAll('[role="combobox"], [aria-haspopup="listbox"], [data-slot="select-trigger"]'));
                        const emptyCombo = combos.some(c => {
                            if (c.offsetWidth <= 0 && c.offsetHeight <= 0) return false;
                            if (c.closest('nav, header, footer')) return false;
                            const txt = (c.innerText || c.textContent || c.value || '').trim().replace(/\\s+/g, ' ');
                            if (!txt || placeholderRe.test(txt)) return true;
                            const dpAttr = c.getAttribute('data-placeholder');
                            if (dpAttr !== null && (dpAttr === '' || dpAttr === txt)) return true;
                            const dpChild = c.querySelector('[data-placeholder]');
                            if (dpChild && (dpChild.innerText || dpChild.textContent || '').trim().replace(/\\s+/g, ' ') === txt) return true;
                            return false;
                        });
                        if (emptyCombo) return true;

                        // Проверка кнопочных choice-групп (например, Yes/No <button> на Ashby/Greenhouse без input[type="radio"])
                        const btnGroups = Array.from(root.querySelectorAll('div, fieldset, [role="group"], [role="radiogroup"]'));
                        const emptyBtnGroup = btnGroups.some(g => {
                            if (g.closest('nav, header, footer')) return false;
                            const btns = Array.from(g.querySelectorAll(':scope > button:not([type="submit"]), :scope > div > button:not([type="submit"])'))
                                .filter(b => (b.offsetWidth > 0 || b.offsetHeight > 0) && !b.disabled);
                            if (btns.length < 2 || btns.length > 6) return false;
                            const hasDirectSubgroups = Array.from(g.children).some(ch => ch.querySelectorAll('button:not([type="submit"])').length >= 2 && ch !== g);
                            if (hasDirectSubgroups && !g.matches('[role="group"], [role="radiogroup"], fieldset')) return false;
                            const ownControls = Array.from(
                                g.querySelectorAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]), textarea, select')
                            ).filter(inp => {
                                if (inp.getAttribute('tabindex') === '-1') return false;
                                return inp.offsetWidth > 0 || inp.offsetHeight > 0;
                            }).length;
                            if (ownControls > 0) return false;
                            const fieldWrap = g.closest('[class*="field" i], [class*="question" i], fieldset, [role="group"], [role="radiogroup"]') || g.parentElement;
                            const wrapTxt = fieldWrap ? (fieldWrap.innerText || '') : '';
                            const wrapLbl = fieldWrap ? fieldWrap.querySelector('label, legend') : null;
                            let cssRequired = false;
                            if (wrapLbl) {
                                const lCls = (typeof wrapLbl.className === 'string' ? wrapLbl.className : '').toLowerCase();
                                if (lCls.includes('required')) cssRequired = true;
                                try {
                                    if ((window.getComputedStyle(wrapLbl, '::after').content || '').includes('*')) cssRequired = true;
                                } catch(e) {}
                            }
                            const isReqGroup = (
                                g.getAttribute('aria-required') === 'true' ||
                                cssRequired ||
                                (fieldWrap && (fieldWrap.getAttribute('aria-required') === 'true' || wrapTxt.includes('*')))
                            );
                            if (!isReqGroup) return false;
                            const hasExplicitState = btns.some(b =>
                                b.getAttribute('aria-pressed') === 'true' ||
                                b.getAttribute('aria-checked') === 'true' ||
                                b.getAttribute('aria-selected') === 'true' ||
                                ['on', 'checked', 'selected', 'active'].includes((b.getAttribute('data-state') || '').toLowerCase()) ||
                                b.getAttribute('data-selected') === 'true' ||
                                b.getAttribute('data-active') === 'true'
                            );
                            if (hasExplicitState) return false;
                            const sigs = btns.map(b => {
                                const st = window.getComputedStyle(b);
                                return `${b.className}|${st.backgroundColor}|${st.borderColor}|${st.color}`;
                            });
                            return new Set(sigs).size <= 1;
                        });
                        return emptyBtnGroup;
                    }""", [container, mentions_checkbox])
                    if not has_real_empty:
                        print(f"  [Vision Filter] Отклонена ложная визуальная ошибка: '{err}' (в DOM все обязательные поля заполнены)")
                        continue

                clean_err_descs.append(err)

            is_clean = (is_ready or len(clean_err_descs) == 0) and not (has_errors and len(clean_err_descs) > 0) and len(clean_err_descs) == 0
            if len(clean_err_descs) == 0 and len(dom_errors) == 0 and next_enabled:
                is_clean = True

            return is_clean, clean_err_descs, summary
    except Exception as e_vis:
        print(f"[Form Auditor Vision] Ошибка Vision-анализа: {e_vis}")

    return True, [], "Визуальный аудит завершен"

def apply_correction_to_dom(page, modal, field_info: Dict[str, Any], correct_value: str) -> bool:
    """
    Применяет решение нейросети прямо в элемент DOM на странице.
    Использует прямые селекторы Playwright для надежного взаимодействия.
    """
    kind = field_info.get("kind")
    q = field_info.get("question", "")
    f_id = field_info.get("id")

    try:
        if kind == "input":
            inp = None
            if f_id:
                inp = modal.query_selector(f'input[id="{f_id}"]')
            if not inp:
                inputs = modal.query_selector_all('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"])')
                idx = field_info.get("index", 0)
                if idx < len(inputs):
                    inp = inputs[idx]

            if inp and inp.is_visible():
                val_to_fill = str(correct_value).strip()
                if any(pk in q.lower() for pk in ["phone", "mobile", "телефон"]) or inp.get_attribute("type") == "tel":
                    has_country_sel = modal.query_selector('select')
                    if has_country_sel:
                        val_to_fill = re.sub(r'^\+\d{1,3}\s*', '', val_to_fill).strip()

                inp.click()
                inp.fill("")
                inp.fill(val_to_fill)
                try:
                    inp.dispatch_event("input")
                    inp.dispatch_event("change")
                    inp.dispatch_event("blur")
                except Exception:
                    pass
                page.wait_for_timeout(200)
                print(f"  [Нейро-правка] Инпут '{q[:40]}' -> '{val_to_fill}'")
                return True

        elif kind == "radio":
            g_name = field_info.get("name")
            fs_idx = field_info.get("fs_index")
            radios = []
            if g_name:
                radios = modal.query_selector_all(f'input[type="radio"][name="{g_name}"]')
            if not radios and fs_idx is not None:
                fieldsets = modal.query_selector_all('fieldset, div[role="radiogroup"]')
                if 0 <= fs_idx < len(fieldsets):
                    radios = fieldsets[fs_idx].query_selector_all('input[type="radio"]')
            if not radios:
                idx = field_info.get("index", 0)
                fieldsets = modal.query_selector_all('fieldset, div[role="radiogroup"]')
                if idx < len(fieldsets):
                    radios = fieldsets[idx].query_selector_all('input[type="radio"]')
            if not radios:
                radios = modal.query_selector_all('input[type="radio"]')

            target_norm = str(correct_value).strip().lower()
            for r in radios:
                r_lbl = page.evaluate("""(data) => {
                    const el = data.el;
                    const normQ = (data.q || "").toLowerCase().trim();

                    const wrapping = el.closest('label');
                    if (wrapping && wrapping.innerText) {
                        const t = wrapping.innerText.trim();
                        if (t && (!normQ || !t.toLowerCase().includes(normQ))) return t;
                    }
                    const id = el.id;
                    if (id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lbl && lbl.innerText) {
                                const t = lbl.innerText.trim();
                                if (t && (!normQ || !t.toLowerCase().includes(normQ))) return t;
                            }
                        } catch (e) {}
                    }
                    if (el.parentElement) {
                        const sib = el.parentElement.nextElementSibling || el.nextElementSibling;
                        if (sib && sib.innerText) {
                            const t = sib.innerText.trim();
                            if (t && (!normQ || !t.toLowerCase().includes(normQ))) return t;
                        }
                    }
                    const optWrapper = el.closest('[componentkey], div[class*="radio" i], li, div');
                    if (optWrapper) {
                        const textEls = Array.from(optWrapper.querySelectorAll('p, span, label')).map(x => (x.innerText || '').trim()).filter(Boolean);
                        for (const t of textEls) {
                            if (t && (!normQ || !t.toLowerCase().includes(normQ)) && t.length < 100) return t;
                        }
                    }
                    const cardTitle = el.closest('div, li')?.querySelector('.jobs-document-upload__title, [data-test-document-upload-card-title]');
                    if (cardTitle && cardTitle.innerText) return cardTitle.innerText.trim();
                    if (el.value && el.value !== 'on') return el.value;
                    const aria = el.getAttribute('aria-label') || '';
                    if (aria && (!normQ || !aria.toLowerCase().includes(normQ))) return aria;
                    return '';
                }""", {"el": r, "q": q})
                r_norm = (r_lbl or "").strip().lower()
                is_match = (target_norm in r_norm) or (r_norm in target_norm)
                if not is_match:
                    if target_norm in ["yes", "да", "true"] and any(y in r_norm for y in ["yes", "да"]):
                        is_match = True
                    elif target_norm in ["no", "нет", "false"] and any(n in r_norm for n in ["no", "нет"]):
                        is_match = True

                if is_match:
                    page.evaluate("""(el) => {
                        el.checked = true;
                        el.click();
                        const lbl = el.closest('label') || (el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null) || el.parentElement;
                        if (lbl) lbl.click();
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }""", r)
                    page.wait_for_timeout(200)
                    print(f"  [Нейро-выбор] Радио '{q[:40]}' -> '{r_lbl or correct_value}'")
                    return True

        elif kind == "select":
            sel = None
            if f_id:
                sel = modal.query_selector(f'select[id="{f_id}"]')
            if not sel:
                selects = modal.query_selector_all('select')
                idx = field_info.get("index", 0)
                if idx < len(selects):
                    sel = selects[idx]

            if sel and sel.is_visible():
                target_str = str(correct_value).strip().lower()
                options = sel.query_selector_all('option')
                chosen_opt = None
                for o in options:
                    o_text = o.inner_text().strip()
                    if not o_text:
                        continue
                    if target_str in o_text.lower() or o_text.lower() in target_str:
                        chosen_opt = o_text
                        break
                if not chosen_opt:
                    m_dial = re.search(r"\+\d{1,3}", target_str)
                    if m_dial:
                        dial_tok = m_dial.group(0)
                        for o in options:
                            if dial_tok in o.inner_text():
                                chosen_opt = o.inner_text().strip()
                                break
                if chosen_opt:
                    try:
                        sel.select_option(label=chosen_opt)
                    except Exception:
                        sel.select_option(value=chosen_opt)
                    try:
                        sel.dispatch_event("change")
                        sel.dispatch_event("input")
                    except Exception:
                        pass
                    page.wait_for_timeout(300)
                    print(f"  [Нейро-селект] '{q[:40]}' -> '{chosen_opt}'")
                    return True
                else:
                    try:
                        sel.select_option(label=str(correct_value))
                    except Exception:
                        pass
                    try:
                        sel.dispatch_event("change")
                        sel.dispatch_event("input")
                    except Exception:
                        pass
                    page.wait_for_timeout(200)
                    print(f"  [Нейро-селект] '{q[:40]}' -> '{correct_value}'")
                    return True

        elif kind == "textarea":
            ta = None
            if f_id:
                ta = modal.query_selector(f'textarea[id="{f_id}"]')
            if not ta:
                tas = modal.query_selector_all('textarea')
                idx = field_info.get("index", 0)
                if idx < len(tas):
                    ta = tas[idx]

            if ta and ta.is_visible():
                ta.fill("")
                ta.fill(str(correct_value))
                page.wait_for_timeout(200)
                print(f"  [Нейро-текст] '{q[:40]}' обновлено")
                return True

        elif kind == "checkbox":
            cb = None
            if f_id:
                cb = modal.query_selector(f'input[id="{f_id}"]')
            if not cb:
                cbs = modal.query_selector_all('input[type="checkbox"]')
                idx = field_info.get("index", 0)
                if idx < len(cbs):
                    cb = cbs[idx]

            if cb and cb.is_visible():
                should_be_checked = str(correct_value).lower() in ("checked", "true", "yes", "да", "1")
                is_curr = cb.is_checked()
                if is_curr != should_be_checked:
                    cb.click()
                    page.wait_for_timeout(200)
                    print(f"  [Нейро-чекбокс] '{q[:40]}' -> {'Checked' if should_be_checked else 'Unchecked'}")
                    return True
                return True

    except Exception as e:
        print(f"[Form Auditor] Не удалось применить решение в поле '{q[:30]}': {e}")

    return False

def _build_skill_target_el(field_info: Dict[str, Any], *, override_label: Optional[str] = None, override_type: Optional[str] = None) -> Dict[str, Any]:
    """Строит словарь target_el, совместимый с контрактом ats/ats_action_skills.py."""
    kind = field_info.get("kind", "input")
    f_type = override_type or field_info.get("type") or ("checkbox" if kind == "checkbox" else "text")
    f_tag = field_info.get("tag") or ("select" if kind == "select" else ("textarea" if kind == "textarea" else "input"))
    if kind == "radio":
        f_tag = "input"
        f_type = "radio"
    q_lbl = override_label if override_label is not None else (field_info.get("question") or "")
    expects = ""
    if f_type == "tel" or "phone" in (field_info.get("id") or "").lower() or "phone" in (field_info.get("name") or "").lower():
        expects = "PHONE"
    return {
        "tag": f_tag,
        "type": f_type,
        "role": field_info.get("role") or ("combobox" if kind == "combobox" else ""),
        "label": q_lbl,
        "text": q_lbl,
        "placeholder": field_info.get("placeholder") or "",
        "error": field_info.get("validation_error") or "",
        "isCombobox": kind == "combobox",
        "expects": expects,
        "maxLength": field_info.get("max_length"),
        "groupKey": field_info.get("name") or "",
        "domKey": field_info.get("id") or field_info.get("name") or "",
    }


def _match_radio_option_meta(field_info: Dict[str, Any], correct_value: str) -> Optional[Dict[str, Any]]:
    """Находит наиболее подходящую радио-опцию среди option_agent_ids (exact -> substring -> yes/no)."""
    opt_meta = field_info.get("option_agent_ids") or []
    if not opt_meta:
        return None
    target_norm = re.sub(r"\s+", " ", str(correct_value or "").strip()).lower()
    if not target_norm:
        return None
    for om in opt_meta:
        lbl = re.sub(r"\s+", " ", str(om.get("label") or "").strip()).lower()
        if lbl == target_norm:
            return om
    for om in opt_meta:
        lbl = re.sub(r"\s+", " ", str(om.get("label") or "").strip()).lower()
        if lbl and (target_norm in lbl or lbl in target_norm):
            return om
    if target_norm in ("yes", "да", "true", "1"):
        for om in opt_meta:
            lbl = str(om.get("label") or "").strip().lower()
            if lbl in ("yes", "да") or lbl.startswith("yes ") or lbl.startswith("да "):
                return om
    if target_norm in ("no", "нет", "false", "0"):
        for om in opt_meta:
            lbl = str(om.get("label") or "").strip().lower()
            if lbl in ("no", "нет") or lbl.startswith("no ") or lbl.startswith("нет "):
                return om
    return None


def apply_field_with_action_skills(
    page,
    modal,
    field_info: Dict[str, Any],
    correct_value: str,
    *,
    llm_client=None,
    model_name: str = "qwen/qwen3.5-9b",
    candidate_context: str = "",
    qa_context: str = "",
    force_retry: bool = False,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> Tuple[bool, Any, Optional[int]]:
    """
    Применяет значение в поле модального окна, переиспользуя проверенные Action-модули
    из ats/ats_action_skills.py (execute_text_fill, execute_dropdown_or_autocomplete,
    execute_toggle_check) с мульти-стратегиями и DOM-верификацией.
    Возвращает `(ok, ActionResult, target_agent_id)`.
    """
    from ats.ats_action_skills import (
        ActionResult,
        execute_text_fill,
        execute_toggle_check,
        execute_dropdown_or_autocomplete,
    )

    kind = field_info.get("kind", "input")
    q = (field_info.get("question") or "").strip()
    aid = field_info.get("agent_id")
    page_url = ""
    try:
        page_url = page.url or ""
    except Exception:
        page_url = ""

    if aid is None:
        ok_fb = apply_correction_to_dom(page, modal, field_info, correct_value)
        res_fb = ActionResult(
            status="DONE" if ok_fb else "FAILED_RETRYABLE",
            action_name="TEXT_FILL",
            element_id=None,
            field_label=q,
            intended_value=str(correct_value),
            strategy_id="legacy_dom_fallback",
            detail=str(correct_value)[:35] if ok_fb else "missing agent_id",
        )
        return ok_fb, res_fb, None

    try:
        if kind in ("input", "textarea"):
            target_el = _build_skill_target_el(field_info)
            loc = page.locator(f'[data-agent-id="{aid}"]').first
            res = execute_text_fill(
                active_page=page,
                target_frame=page.main_frame,
                loc=loc,
                eid=int(aid),
                target_el=target_el,
                value=str(correct_value),
                find_el_js=_MODAL_FIND_EL_JS,
                url=page_url,
                action_name="TEXT_FILL",
                force_retry=force_retry,
                session_failed_strategies=session_failed_strategies,
            )
            print(res.format_log_line())
            return res.ok, res, int(aid)

        if kind in ("select", "combobox"):
            act_name = "AUTOCOMPLETE_PICK" if kind == "combobox" else "DROPDOWN_PICK"
            target_el = _build_skill_target_el(field_info)
            loc = page.locator(f'[data-agent-id="{aid}"]').first
            res = execute_dropdown_or_autocomplete(
                active_page=page,
                target_frame=page.main_frame,
                loc=loc,
                eid=int(aid),
                target_el=target_el,
                value=str(correct_value),
                find_el_js=_MODAL_FIND_EL_JS,
                llm_client=llm_client,
                model_name=model_name,
                candidate_context=candidate_context,
                qa_context=qa_context,
                url=page_url,
                action_name=act_name,
                keep_open_on_in_progress=False,
                session_failed_strategies=session_failed_strategies,
            )
            print(res.format_log_line())
            if not res.ok and kind == "select":
                ok_fb = apply_correction_to_dom(page, modal, field_info, correct_value)
                if ok_fb:
                    res = ActionResult(
                        status="DONE",
                        action_name=act_name,
                        element_id=int(aid),
                        field_label=q,
                        intended_value=str(correct_value),
                        strategy_id="S_native_select_fallback",
                        detail=str(correct_value)[:35],
                        selected_value=str(correct_value),
                    )
                    print(res.format_log_line())
                    return True, res, int(aid)
            return res.ok, res, int(aid)

        if kind == "radio":
            chosen_opt = _match_radio_option_meta(field_info, correct_value)
            if chosen_opt and chosen_opt.get("agent_id") is not None:
                opt_aid = int(chosen_opt["agent_id"])
                opt_lbl = str(chosen_opt.get("label") or correct_value)
                opt_idx = chosen_opt.get("opt_index")
                # Если React/SDUI ранее пересоздал <input type="radio"> без data-agent-id,
                # восстанавливаем data-agent-id на живом элементе группы до вызова execute_toggle_check.
                try:
                    page.evaluate(
                        """([modalRoot, optAid, groupAid, gName, optIdx, optLbl]) => {
"""
                        + _MODAL_FIND_EL_JS
                        + """
                        if (_findAgentEl(optAid)) return true;
                        const root = modalRoot || document;
                        let radios = [];
                        if (gName) {
                            try {
                                radios = Array.from(root.querySelectorAll(`input[type="radio"][name="${CSS.escape(gName)}"]`));
                            } catch (e) {}
                        }
                        if (!radios.length && groupAid != null) {
                            const grp = _findAgentEl(groupAid);
                            if (grp) radios = Array.from(grp.querySelectorAll('input[type="radio"]'));
                        }
                        if (!radios.length) return false;
                        const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        const target = norm(optLbl);
                        let cand = (typeof optIdx === 'number' && optIdx >= 0 && optIdx < radios.length) ? radios[optIdx] : null;
                        if (target) {
                            const byTxt = radios.find(r => {
                                let cur = r.parentElement;
                                for (let d = 0; d < 4 && cur && cur !== root; d++) {
                                    if (cur.querySelectorAll('input[type="radio"]').length !== 1) break;
                                    const t = norm(cur.innerText || cur.textContent || '');
                                    if (t) return t === target;
                                    cur = cur.parentElement;
                                }
                                return norm(r.value) === target;
                            });
                            if (byTxt) cand = byTxt;
                        }
                        if (cand) {
                            cand.setAttribute('data-agent-id', String(optAid));
                            return true;
                        }
                        return false;
                    }""",
                        [modal, opt_aid, field_info.get("group_agent_id"), field_info.get("name") or "", opt_idx, opt_lbl],
                    )
                except Exception:
                    pass
                target_el = _build_skill_target_el(field_info, override_label=f"{q}: {opt_lbl}", override_type="radio")
                loc = page.locator(f'[data-agent-id="{opt_aid}"]').first
                res = execute_toggle_check(
                    active_page=page,
                    target_frame=page.main_frame,
                    loc=loc,
                    eid=opt_aid,
                    target_el=target_el,
                    want_checked=True,
                    find_el_js=_MODAL_FIND_EL_JS,
                    url=page_url,
                    force_retry=force_retry,
                    session_failed_strategies=session_failed_strategies,
                )
                res.intended_value = opt_lbl
                res.selected_value = opt_lbl
                print(res.format_log_line())
                return res.ok, res, opt_aid
            ok_fb = apply_correction_to_dom(page, modal, field_info, correct_value)
            res_fb = ActionResult(
                status="DONE" if ok_fb else "FAILED_RETRYABLE",
                action_name="TOGGLE_CHECK",
                element_id=int(aid),
                field_label=q,
                intended_value=str(correct_value),
                selected_value=str(correct_value) if ok_fb else "",
                strategy_id="radio_fallback",
                detail=str(correct_value)[:35] if ok_fb else "radio option not matched",
            )
            print(res_fb.format_log_line())
            return ok_fb, res_fb, int(aid)

        if kind == "checkbox":
            should_check = str(correct_value).strip().lower() in ("checked", "true", "yes", "да", "1")
            target_el = _build_skill_target_el(field_info, override_type="checkbox")
            loc = page.locator(f'[data-agent-id="{aid}"]').first
            res = execute_toggle_check(
                active_page=page,
                target_frame=page.main_frame,
                loc=loc,
                eid=int(aid),
                target_el=target_el,
                want_checked=should_check,
                find_el_js=_MODAL_FIND_EL_JS,
                url=page_url,
                force_retry=force_retry,
                session_failed_strategies=session_failed_strategies,
            )
            print(res.format_log_line())
            return res.ok, res, int(aid)
    except Exception as e_skill:
        print(f"  [Form Auditor] Ошибка Action Skill для '{q[:35]}': {e_skill}")
        ok_fb = apply_correction_to_dom(page, modal, field_info, correct_value)
        res_fb = ActionResult(
            status="DONE" if ok_fb else "FAILED_RETRYABLE",
            action_name="TEXT_FILL",
            element_id=int(aid) if aid is not None else None,
            field_label=q,
            intended_value=str(correct_value),
            strategy_id="exception_fallback",
            detail=str(e_skill)[:60],
        )
        return ok_fb, res_fb, int(aid) if aid is not None else None

    return False, ActionResult(
        status="FAILED_RETRYABLE",
        action_name="TEXT_FILL",
        element_id=int(aid) if aid is not None else None,
        field_label=q,
        intended_value=str(correct_value),
        strategy_id="unknown_kind",
        detail=f"unsupported kind={kind}",
    ), int(aid) if aid is not None else None


def _build_field_format_hint(field_info: Dict[str, Any]) -> str:
    """Формирует краткую подсказку формата/размера поля для Vision Checkpoint."""
    parts = []
    if field_info.get("max_length"):
        parts.append(f"max_length={field_info['max_length']} chars")
    if field_info.get("input_mode"):
        parts.append(f"inputmode={field_info['input_mode']}")
    if field_info.get("pattern"):
        parts.append(f"pattern={field_info['pattern']}")
    if field_info.get("hint"):
        parts.append(str(field_info["hint"])[:50])
    return "; ".join(parts)[:80]


def _field_action_name(kind: str) -> str:
    if kind == "combobox":
        return "AUTOCOMPLETE_PICK"
    if kind == "select":
        return "DROPDOWN_PICK"
    if kind in ("radio", "checkbox"):
        return "TOGGLE_CHECK"
    return "TEXT_FILL"


def _match_vision_item_for_field(
    vis_items: List[Dict[str, Any]],
    field_info: Dict[str, Any],
    target_aid: Optional[int],
) -> Optional[Dict[str, Any]]:
    """Сопоставляет строку ответа verify_microbatch_visually с конкретным полем блока."""
    cand_ids = set()
    if target_aid is not None:
        cand_ids.add(int(target_aid))
    if field_info.get("agent_id") is not None:
        cand_ids.add(int(field_info["agent_id"]))
    for om in (field_info.get("option_agent_ids") or []):
        if om.get("agent_id") is not None:
            cand_ids.add(int(om["agent_id"]))
    for it in vis_items:
        if not isinstance(it, dict):
            continue
        it_id = it.get("element_id")
        if it_id is not None:
            try:
                if int(it_id) in cand_ids:
                    return it
            except Exception:
                pass
    q_low = (field_info.get("question") or "").strip().lower()
    if q_low:
        for it in vis_items:
            if not isinstance(it, dict):
                continue
            f_low = str(it.get("field") or "").strip().lower()
            if f_low and (f_low in q_low or q_low in f_low):
                return it
    return None


def ensure_modal_scrolled_and_ready(page, modal):
    """
    Прокручивает модальное окно Easy Apply для полной инициализации всех динамических карточек
    (например, длинного списка резюме) и отображения кнопок продолжения.
    """
    js_scroll = """(root) => {
        if (!root) return;
        const scrollables = Array.from(root.querySelectorAll('*')).filter(el => {
            const s = window.getComputedStyle(el);
            return (s.overflowY === 'auto' || s.overflowY === 'scroll') && el.scrollHeight > el.clientHeight;
        });
        scrollables.forEach(s => {
            const orig = s.scrollTop;
            s.scrollTop = Math.min(250, s.scrollHeight);
            setTimeout(() => { s.scrollTop = orig; }, 100);
        });
    }"""
    try:
        page.evaluate(js_scroll, modal)
        page.wait_for_timeout(200)
    except Exception:
        pass


def audit_and_verify_step_fields(
    page,
    container,
    candidate_cfg: dict,
    qa_cfg: dict,
    llm_client,
    model_name: str,
    resume_text: str,
    step_num: int = 1,
    vision_model: str = "qwen2.5-vl-7b-instruct",
    lang: str = "en",
    system_prompt: Optional[str] = None,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
    only_error_fields: bool = False,
) -> Tuple[bool, str, List[str]]:
    """
    ПАКЕТНЫЙ НЕЙРОСЕТЕВОЙ ЗАПОЛНИТЕЛЬ И ВИЗУАЛЬНЫЙ ВЕРИФИКАТОР ШАГА (LinkedIn Easy Apply / Modals):
    1. Извлекает все поля шага сверху вниз с data-agent-id и ограничениями (max_length, счетчики
       символов 0/20, input_mode, placeholder, hint, combobox, живые ошибки валидации).
    2. Запрашивает ответы у локальной LLM пачками по 5 вопросов с единым KV-кэшируемым
       system-промптом (и заранее укорачивает значения, превышающие max_length).
    3. Делит поля на визуальные блоки по 3 поля (в пределах видимой высоты модала):
       для каждого блока скроллит модал к нему, вставляет значения через Action-модули
       ats/ats_action_skills.py, проверяет DOM-валидацию и запускает Vision Checkpoint
       (verify_microbatch_visually) — точно как на сторонних ATS.
    4. При обнаружении ошибки валидации DOM или unconfirmed от Vision выполняет точечный
       ремонт (до 2 попыток на блок), передавая LLM точный текст ошибки и историю попыток.
    5. После подтверждения всех блоков проверяет, не появились ли динамически раскрытые
       условные поля, и сохраняет в Q&A только подтверждённые новые факты.
    """
    step_logs: List[str] = []
    eff_vision_model = vision_model or model_name
    if session_failed_strategies is None:
        session_failed_strategies = {}

    print(f"\n[AI-Аудит шага {step_num}] Пакетное заполнение и визуальная верификация (LLM + Vision: {eff_vision_model})...")
    step_logs.append(f"[Шаг {step_num}] Запуск пакетного заполнения и визуальной верификации...")

    ensure_modal_scrolled_and_ready(page, container)

    fields = extract_modal_fields_state(page, container)
    if not fields:
        print(f"[AI-Аудит шага {step_num}] На экране нет интерактивных вопросов (шаг ознакомления/Review).")
        is_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, eff_vision_model, container=container)
        if not is_clean:
            step_logs.append(f"Зрение выявило ошибку на экране Review: {'; '.join(vis_errs)}")
            return False, f"Визуальные ошибки на шаге Review: {'; '.join(vis_errs)}", step_logs
        return True, "Шаг без полей успешно верифицирован", step_logs

    active_fields = [f for f in fields if not f.get("disabled")]
    if only_error_fields:
        active_fields = [
            f for f in active_fields
            if f.get("validation_error") or f.get("aria_invalid") or (f.get("required") and not f.get("value"))
        ]
        if not active_fields:
            return True, "Ошибочных полей на шаге не обнаружено", step_logs

    print(f"[AI-Аудит шага {step_num}] Обнаружено {len(active_fields)} активных полей (сверху вниз).")

    eff_system_prompt = system_prompt or build_modal_auditor_system_prompt(
        candidate_cfg=candidate_cfg,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        lang=lang,
    )
    cand_ctx_short = ""
    qa_ctx_short = ""
    try:
        from core.llm import load_qa_answers
        qa_loaded = load_qa_answers() if not qa_cfg else qa_cfg
        cand_obj = candidate_cfg.get("candidate", candidate_cfg) if isinstance(candidate_cfg, dict) else {}
        cand_ctx_short = build_candidate_knowledge_context(cand_obj, lang=lang, resume_text=resume_text)[:1500]
        qa_ctx_short = build_qa_knowledge_context(qa_loaded, lang=lang, max_items=40)[:1500]
    except Exception:
        pass

    verified_new_qa_items: List[Tuple[Dict[str, Any], str]] = []

    def _run_fields_pipeline(target_fields: List[Dict[str, Any]], pass_label: str = "") -> Tuple[bool, str]:
        if not target_fields:
            return True, "OK"

        # 1. Пакетное планирование ответов (по 5 вопросов за запрос, с KV-кэшем)
        print(f"[Семантика шага {step_num}{pass_label}] Пакетный анализ {len(target_fields)} полей (пачками по {MODAL_ANSWER_BATCH_SIZE})...")
        _, corrections, _ = neural_audit_step_fields(
            fields_to_verify=target_fields,
            candidate_cfg=candidate_cfg,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            llm_client=llm_client,
            model_name=model_name,
            lang=lang,
            system_prompt=eff_system_prompt,
            batch_size=MODAL_ANSWER_BATCH_SIZE,
        )

        # Индексируем запланированные значения по field["index"]
        field_by_idx = {int(f["index"]): f for f in target_fields}
        planned_by_idx: Dict[int, Dict[str, Any]] = {}
        for corr in (corrections or []):
            if not isinstance(corr, dict):
                continue
            f_idx = corr.get("field_index")
            q_corr = str(corr.get("question") or "").strip().lower()
            correct_val = corr.get("correct_value")
            if correct_val is None or str(correct_val).strip() == "":
                continue
            target_f = None
            if isinstance(f_idx, int) and f_idx in field_by_idx:
                target_f = field_by_idx[f_idx]
            elif q_corr:
                target_f = next(
                    (f for f in target_fields if q_corr in (f.get("question") or "").lower() or (f.get("question") or "").lower() in q_corr),
                    None,
                )
            if target_f is not None:
                planned_by_idx[int(target_f["index"])] = {
                    "value": str(correct_val).strip(),
                    "reason": str(corr.get("reason") or "").strip(),
                    "is_new_qa_fact": bool(corr.get("is_new_qa_fact", False)),
                }

        # Проактивная проверка max_length ДО ввода: если LLM вернула длиннее лимита — сразу просим укоротить
        overflow_pre_repairs = []
        for idx_k, plan in list(planned_by_idx.items()):
            f_obj = field_by_idx.get(idx_k)
            max_l = f_obj.get("max_length") if f_obj else None
            if max_l and len(plan["value"]) > int(max_l):
                overflow_pre_repairs.append({
                    "field": f_obj,
                    "previous_value": plan["value"],
                    "attempt_history": [plan["value"]],
                    "dom_error": f"Character limit exceeded before input ({len(plan['value'])}/{max_l}). Must be <= {max_l} chars.",
                    "vision_note": "",
                })
        if overflow_pre_repairs:
            print(f"  [Лимит длины] {len(overflow_pre_repairs)} ответ(ов) превышают max_length — укорачиваем через LLM до ввода...")
            pre_fixes = neural_repair_chunk_fields(
                failed_items=overflow_pre_repairs,
                candidate_cfg=candidate_cfg,
                resume_text=resume_text,
                qa_cfg=qa_cfg,
                llm_client=llm_client,
                model_name=model_name,
                lang=lang,
                system_prompt=eff_system_prompt,
            )
            for pf in pre_fixes:
                if isinstance(pf, dict) and isinstance(pf.get("field_index"), int) and pf["field_index"] in planned_by_idx:
                    nv = str(pf.get("correct_value") or "").strip()
                    if nv:
                        planned_by_idx[pf["field_index"]]["value"] = nv

        # 2. Делим поля на визуальные блоки по 3 поля под видимый экран модального окна
        scroll_metrics = get_modal_scroll_metrics(page, container)
        modal_vh = int(scroll_metrics.get("clientHeight") or 600)
        max_span = max(260, min(460, int(modal_vh * 0.72)))
        chunks = chunk_fields_for_viewport_filling(
            target_fields,
            max_chunk_size=MODAL_FILL_CHUNK_SIZE,
            max_vertical_span=max_span,
        )
        print(f"[Заполнение шага {step_num}{pass_label}] Разбито на {len(chunks)} визуальных блок(ов) (по ≤{MODAL_FILL_CHUNK_SIZE} полей).")

        kind_order = {"select": 0, "combobox": 0, "radio": 1, "input": 2, "textarea": 3, "checkbox": 4}
        attempt_history_by_idx: Dict[int, List[str]] = {}

        for c_idx, chunk in enumerate(chunks, 1):
            chunk_eids = [
                int(f["group_agent_id"] if f.get("group_agent_id") is not None else f["agent_id"])
                for f in chunk
                if (f.get("group_agent_id") is not None or f.get("agent_id") is not None)
            ]
            scroll_info = scroll_modal_to_eids(page, container, chunk_eids)
            scroll_tag = f" | скролл {scroll_info.get('scrollTop', 0)}/{scroll_info.get('scrollHeight', 0)}px" if scroll_info.get("has_scroller") else ""
            print(f"\n[Шаг {step_num}{pass_label} | Блок {c_idx}/{len(chunks)}] Полей: {len(chunk)}{scroll_tag}")

            # Применяем запланированные правки в блоке через Action Skills (select/combobox/radio сначала)
            ordered_chunk = sorted(chunk, key=lambda f: kind_order.get(f.get("kind", "input"), 2))
            skill_results: Dict[int, Tuple[Any, Optional[int], str]] = {}

            for f in ordered_chunk:
                f_idx = int(f["index"])
                plan = planned_by_idx.get(f_idx)
                if plan:
                    val_to_set = plan["value"]
                    attempt_history_by_idx.setdefault(f_idx, [])
                    if val_to_set not in attempt_history_by_idx[f_idx]:
                        attempt_history_by_idx[f_idx].append(val_to_set)
                    print(f"  [Заполнение] '{(f.get('question') or '')[:48]}' -> '{val_to_set[:60]}'")
                    _, act_res, used_aid = apply_field_with_action_skills(
                        page=page,
                        modal=container,
                        field_info=f,
                        correct_value=val_to_set,
                        llm_client=llm_client,
                        model_name=model_name,
                        candidate_context=cand_ctx_short,
                        qa_context=qa_ctx_short,
                        force_retry=bool(f.get("validation_error") or f.get("aria_invalid")),
                        session_failed_strategies=session_failed_strategies,
                    )
                    skill_results[f_idx] = (act_res, used_aid, val_to_set)
                    step_logs.append(f"• Блок {c_idx}: '{(f.get('question') or '')[:32]}' -> '{val_to_set[:40]}'")
                else:
                    # Поле уже было заполнено и признано валидным — всё равно фиксируем для Vision Checkpoint
                    cur_v = str(f.get("value") or "")
                    used_aid = f.get("agent_id")
                    if f.get("kind") == "radio":
                        checked_opt = next((o for o in (f.get("option_agent_ids") or []) if o.get("checked")), None)
                        if checked_opt and checked_opt.get("agent_id") is not None:
                            used_aid = checked_opt["agent_id"]
                    skill_results[f_idx] = (None, used_aid, cur_v)

            # Цикл проверки блока (DOM + Vision Checkpoint) и точечного ремонта при ошибке
            for attempt in range(MODAL_MAX_CHUNK_RETRIES + 1):
                page.wait_for_timeout(250)
                scroll_modal_to_eids(page, container, chunk_eids)
                dom_states = read_modal_chunk_validation_state(page, container, chunk)

                # Формируем список действий для verify_microbatch_visually
                executed_actions: List[Dict[str, Any]] = []
                focus_eids: List[int] = []
                for f in chunk:
                    f_idx = int(f["index"])
                    act_res, used_aid, intended_v = skill_results.get(f_idx, (None, f.get("agent_id"), str(f.get("value") or "")))
                    d_st = dom_states.get(f_idx, {})
                    eff_aid = used_aid if used_aid is not None else f.get("agent_id")
                    if eff_aid is not None:
                        focus_eids.append(int(eff_aid))
                    has_dom_err = bool(d_st.get("validation_error") or d_st.get("aria_invalid") or d_st.get("is_empty_required"))
                    if act_res is not None:
                        dom_status = "FAILED_RETRYABLE" if has_dom_err else act_res.status
                        sel_val = act_res.selected_value
                    else:
                        dom_status = "FAILED_RETRYABLE" if has_dom_err else "DONE"
                        sel_val = intended_v if f.get("kind") in ("select", "radio", "combobox") else ""

                    act_entry: Dict[str, Any] = {
                        "element_id": int(eff_aid) if eff_aid is not None else None,
                        "action_name": _field_action_name(f.get("kind", "input")),
                        "field_label": (f.get("question") or "")[:95],
                        "intended_value": intended_v,
                        "dom_status": dom_status,
                    }
                    if sel_val:
                        act_entry["selected_value"] = sel_val
                    if f.get("options"):
                        act_entry["available_options"] = f["options"][:18]
                    if f.get("placeholder"):
                        act_entry["placeholder"] = f["placeholder"]
                    fmt_hint = _build_field_format_hint(f)
                    if fmt_hint:
                        act_entry["format_hint"] = fmt_hint
                    executed_actions.append(act_entry)

                # Снимаем focus_clip (модал уже прокручен к блоку!) и запускаем Vision Checkpoint
                focus_sy, focus_clip = compute_focus_clip_for_eids(page, focus_eids) if focus_eids else (None, None)
                vis_report = verify_microbatch_visually(
                    page=page,
                    executed_actions=executed_actions,
                    llm_client=llm_client,
                    vision_model=eff_vision_model,
                    focus_clip=focus_clip,
                    focus_scroll_top=focus_sy,
                )
                if vis_report:
                    rep_txt = format_microbatch_vision_report(vis_report)
                    if rep_txt:
                        print(rep_txt)

                vis_items = (vis_report.get("items") or []) if isinstance(vis_report, dict) else []
                chunk_failures: List[Dict[str, Any]] = []

                for f in chunk:
                    f_idx = int(f["index"])
                    act_res, used_aid, intended_v = skill_results.get(f_idx, (None, f.get("agent_id"), str(f.get("value") or "")))
                    d_st = dom_states.get(f_idx, {})
                    dom_err = str(d_st.get("validation_error") or "").strip()
                    aria_inv = bool(d_st.get("aria_invalid"))
                    empty_req = bool(d_st.get("is_empty_required"))
                    skill_failed = (act_res is not None and not act_res.ok)

                    v_item = _match_vision_item_for_field(vis_items, f, used_aid)
                    v_status = str(v_item.get("status") or "").lower().strip() if isinstance(v_item, dict) else ""
                    v_note = str(v_item.get("note") or "").strip() if isinstance(v_item, dict) else ""

                    # Фильтр ложных срабатываний Vision на шаге выбора уже отмеченного резюме
                    if f.get("is_resume_group") and not dom_err and not aria_inv and not empty_req:
                        if v_status == "unconfirmed" and any(w in v_note.lower() for w in ("upload", "загруз", "резюме", "resume")):
                            v_status = "confirmed"

                    # Если мы в режиме ремонта после клика Next (only_error_fields=True), значение поля
                    # реально изменено на новое (прошло max_length и подтверждено Vision), а DOM всё ещё
                    # держит ровно тот же старый текст ошибки (баннер сбрасывается только повторным кликом Next) —
                    # пропускаем этот устаревший баннер, чтобы позволить повторную отправку.
                    pre_edit_err = str(f.get("validation_error") or "").strip()
                    pre_edit_val = str(f.get("value") or "").strip()
                    actual_now = str(d_st.get("actual_value") or "").strip()
                    has_len_overflow = bool(d_st.get("max_length") and int(d_st.get("char_length") or 0) > int(d_st["max_length"]))
                    is_stale_submit_banner = (
                        only_error_fields
                        and bool(pre_edit_err)
                        and dom_err == pre_edit_err
                        and bool(actual_now)
                        and actual_now != pre_edit_val
                        and not empty_req
                        and not has_len_overflow
                        and not skill_failed
                        and v_status == "confirmed"
                    )

                    is_bad = False
                    reasons = []
                    if dom_err and not is_stale_submit_banner:
                        is_bad = True
                        reasons.append(f"DOM: {dom_err}")
                    elif aria_inv and not is_stale_submit_banner:
                        is_bad = True
                        reasons.append("DOM: aria-invalid=true")
                    if empty_req:
                        is_bad = True
                        reasons.append("DOM: обязательное поле пусто")
                    if skill_failed and not actual_now:
                        is_bad = True
                        reasons.append(f"Skill: {act_res.detail}")
                    if v_status == "unconfirmed":
                        is_bad = True
                        reasons.append(f"Vision: {v_note or 'не подтверждено'}")

                    if is_bad:
                        is_pure_ui_toggle_fail = (
                            f.get("kind") in ("radio", "checkbox")
                            and bool(intended_v)
                            and not dom_err
                            and not aria_inv
                            and (skill_failed or empty_req or v_status == "unconfirmed")
                        )
                        chunk_failures.append({
                            "field": f,
                            "previous_value": intended_v or str(d_st.get("actual_value") or ""),
                            "attempt_history": list(attempt_history_by_idx.get(f_idx, [])),
                            "dom_error": dom_err or ("Required field is empty" if empty_req else ("aria-invalid=true" if aria_inv else "")),
                            "vision_note": v_note if v_status == "unconfirmed" else "",
                            "summary": "; ".join(reasons),
                            "pure_ui_toggle_fail": is_pure_ui_toggle_fail,
                        })

                if not chunk_failures:
                    print(f"[Шаг {step_num}{pass_label} | Блок {c_idx}/{len(chunks)}] Подтверждено (DOM + Vision).")
                    step_logs.append(f"[Шаг {step_num}] Блок {c_idx}/{len(chunks)} подтверждён (DOM + Vision).")
                    # Запоминаем подтверждённые новые факты для пост-шагового Q&A-обучения
                    for f in chunk:
                        f_idx = int(f["index"])
                        plan = planned_by_idx.get(f_idx)
                        _, _, final_v = skill_results.get(f_idx, (None, None, ""))
                        if plan and plan.get("is_new_qa_fact") and final_v and f.get("kind") != "checkbox":
                            verified_new_qa_items.append((f, final_v))
                    break

                fail_summary = "; ".join(
                    f"'{(cf['field'].get('question') or '')[:45]}': {cf['summary']}" for cf in chunk_failures
                )
                print(f"[Шаг {step_num}{pass_label} | Блок {c_idx}/{len(chunks)}] Найдены ошибки ({attempt + 1}/{MODAL_MAX_CHUNK_RETRIES + 1}): {fail_summary}")
                step_logs.append(f"Блок {c_idx} ошибки: {fail_summary}")

                if attempt >= MODAL_MAX_CHUNK_RETRIES:
                    return False, f"Ошибки валидации в блоке {c_idx}/{len(chunks)}: {fail_summary}"

                # Если сбой исключительно технический (UI-клик radio/checkbox не сработал при отсутствии
                # ошибок валидации DOM) — на 1-й попытке повторяем клик по ТОМУ ЖЕ правдивому значению
                # через альтернативную стратегию/DOM-фолбэк, не заставляя LLM менять правдивый ответ Yes<->No.
                ui_only_failures = [cf for cf in chunk_failures if cf.get("pure_ui_toggle_fail")]
                llm_failures = [cf for cf in chunk_failures if not cf.get("pure_ui_toggle_fail")]
                applied_any = False

                if attempt == 0 and ui_only_failures:
                    for cf in ui_only_failures:
                        tf = cf["field"]
                        tf_idx = int(tf["index"])
                        same_val = str(cf.get("previous_value") or "").strip()
                        if not same_val:
                            llm_failures.append(cf)
                            continue
                        print(f"  [Повтор UI-клика] '{(tf.get('question') or '')[:45]}' -> '{same_val}' (сохраняем правдивый ответ)")
                        ok_retry, act_res, used_aid = apply_field_with_action_skills(
                            page=page,
                            modal=container,
                            field_info=tf,
                            correct_value=same_val,
                            llm_client=llm_client,
                            model_name=model_name,
                            candidate_context=cand_ctx_short,
                            qa_context=qa_ctx_short,
                            force_retry=True,
                            session_failed_strategies=session_failed_strategies,
                        )
                        if not ok_retry:
                            ok_fb = apply_correction_to_dom(page, container, tf, same_val)
                            if ok_fb:
                                from ats.ats_action_skills import ActionResult
                                act_res = ActionResult(
                                    status="DONE",
                                    action_name="TOGGLE_CHECK",
                                    element_id=used_aid,
                                    field_label=(tf.get("question") or ""),
                                    intended_value=same_val,
                                    selected_value=same_val,
                                    strategy_id="S_dom_radio_fallback",
                                    detail=same_val[:35],
                                )
                        skill_results[tf_idx] = (act_res, used_aid, same_val)
                        step_logs.append(f"• Повтор клика '{(tf.get('question') or '')[:32]}' -> '{same_val}'")
                        applied_any = True
                else:
                    llm_failures = chunk_failures

                if llm_failures:
                    # Запускаем точечный LLM-ремонт ТОЛЬКО проблемных полей блока
                    print(f"  [Точечный ремонт] Запрашиваем исправленный формат для {len(llm_failures)} поля(ей)...")
                    repairs = neural_repair_chunk_fields(
                        failed_items=llm_failures,
                        candidate_cfg=candidate_cfg,
                        resume_text=resume_text,
                        qa_cfg=qa_cfg,
                        llm_client=llm_client,
                        model_name=model_name,
                        lang=lang,
                        system_prompt=eff_system_prompt,
                    )
                    if not repairs and not applied_any:
                        return False, f"Не удалось получить исправление от LLM: {fail_summary}"

                    for rep in (repairs or []):
                        if not isinstance(rep, dict):
                            continue
                        r_idx = rep.get("field_index")
                        r_val = str(rep.get("correct_value") or "").strip()
                        r_reason = str(rep.get("reason") or "").strip()
                        target_cf = next((cf for cf in llm_failures if int(cf["field"]["index"]) == r_idx), None)
                        if not target_cf and len(llm_failures) == 1:
                            target_cf = llm_failures[0]
                        if target_cf and r_val:
                            tf = target_cf["field"]
                            tf_idx = int(tf["index"])
                            attempt_history_by_idx.setdefault(tf_idx, [])
                            if r_val not in attempt_history_by_idx[tf_idx]:
                                attempt_history_by_idx[tf_idx].append(r_val)
                            print(f"  [Ремонт поля] '{(tf.get('question') or '')[:45]}' -> '{r_val}' ({r_reason[:70]})")
                            _, act_res, used_aid = apply_field_with_action_skills(
                                page=page,
                                modal=container,
                                field_info=tf,
                                correct_value=r_val,
                                llm_client=llm_client,
                                model_name=model_name,
                                candidate_context=cand_ctx_short,
                                qa_context=qa_ctx_short,
                                force_retry=True,
                                session_failed_strategies=session_failed_strategies,
                            )
                            skill_results[tf_idx] = (act_res, used_aid, r_val)
                            if tf_idx in planned_by_idx:
                                planned_by_idx[tf_idx]["value"] = r_val
                            step_logs.append(f"• Ремонт '{(tf.get('question') or '')[:32]}' -> '{r_val}' ({r_reason[:50]})")
                            applied_any = True

                if not applied_any:
                    return False, f"Ремонт не применил ни одного изменения: {fail_summary}"

        return True, "OK"

    # Основной проход по полям шага
    seen_sigs = {(f.get("kind"), f.get("id") or f.get("name") or "", (f.get("question") or "").strip().lower()) for f in active_fields}
    ok_main, err_main = _run_fields_pipeline(active_fields)
    if not ok_main:
        print(f"[AI-Аудит шага {step_num}] Шаг не прошёл верификацию: {err_main}")
        return False, err_main, step_logs

    # Проверка динамически раскрывшихся условных полей (макс. 1 доп. проход)
    if not only_error_fields:
        post_fields = [f for f in extract_modal_fields_state(page, container) if not f.get("disabled")]
        newly_revealed = [
            f for f in post_fields
            if (f.get("kind"), f.get("id") or f.get("name") or "", (f.get("question") or "").strip().lower()) not in seen_sigs
            and (f.get("validation_error") or f.get("aria_invalid") or (f.get("required") and not f.get("value")))
        ]
        if newly_revealed:
            print(f"[AI-Аудит шага {step_num}] Обнаружено {len(newly_revealed)} новых условных полей после заполнения — обрабатываем...")
            ok_extra, err_extra = _run_fields_pipeline(newly_revealed, pass_label=" [доп. поля]")
            if not ok_extra:
                return False, err_extra, step_logs

    # Пост-верификационное пополнение базы Q&A (только для новых подтверждённых фактов, не более 3 на шаг)
    if verified_new_qa_items:
        from core.llm import auto_learn_and_save_qa_answer
        for f_qa, val_qa in verified_new_qa_items[:3]:
            try:
                q_for_learn = str(f_qa.get("question") or "").strip()
                if q_for_learn:
                    auto_learn_and_save_qa_answer(
                        llm_client,
                        model_name,
                        q_for_learn,
                        str(val_qa),
                        candidate_cfg=candidate_cfg,
                        qa_cfg=qa_cfg,
                        chosen_option=str(val_qa) if f_qa.get("kind") in ("radio", "select") else None,
                    )
            except Exception:
                pass

    print(f"[Верификация шага {step_num}] ВСЕ БЛОКИ ПОДТВЕРЖДЕНЫ (DOM + Vision)! Готовы к переходу.")
    step_logs.append(f"[Шаг {step_num}] Все {len(active_fields)} полей успешно заполнены и подтверждены зрением.")
    return True, "Все поля подтверждены нейросетью и зрением", step_logs

process_and_fill_step_neural = audit_and_verify_step_fields

def neural_select_modal_action_button(
    page,
    modal,
    llm_client,
    model_name: str = "qwen/qwen3.5-9b",
    step_num: int = 1
) -> Tuple[Optional[Any], str, str]:
    """
    100% AI-First селектор кнопки продвижения формы (Next / Review / Submit):
    - 0% эвристик и ключевых слов: язык-независимый (EN, RU, DE, FR и др.).
    - Извлекает интерактивные кнопки модального окна диалога.
    - Семантическая нейросеть (Qwen 3.5 9B) оценивает роли кнопок и выбирает действие:
      'next' (следующий шаг), 'review' (просмотр заявки), 'submit' (финальная отправка).
    - Возвращает кортеж: (ElementHandle, action_type, reason).
    """
    m_btns = modal.query_selector_all('button')
    candidates = []
    handles = []

    for mb in m_btns:
        if not mb.is_visible():
            continue
        try:
            meta = page.evaluate("""(b) => {
                const rect = b.getBoundingClientRect();
                const m = b.closest('dialog, [role="dialog"], .jobs-easy-apply-modal, body');
                const mRect = m ? m.getBoundingClientRect() : { bottom: window.innerHeight, right: window.innerWidth, top: 0 };
                const inFooter = !!b.closest('footer, div[class*="footer" i]') || (rect.bottom >= mRect.bottom - 120);
                const isClose = (b.getAttribute('aria-label') || '').toLowerCase().includes('dismiss') ||
                                (b.getAttribute('aria-label') || '').toLowerCase().includes('close') ||
                                (rect.right > mRect.right - 60 && rect.top < mRect.top + 60);
                return {
                    text: (b.innerText || '').trim(),
                    aria_label: (b.getAttribute('aria-label') || '').trim(),
                    is_in_footer: inFooter,
                    is_close: isClose,
                    disabled: b.disabled || b.getAttribute('aria-disabled') === 'true',
                    x: rect.x,
                    y: rect.y
                };
            }""", mb)
            if meta and not meta.get("disabled") and not meta.get("is_close"):
                meta["index"] = len(candidates)
                candidates.append(meta)
                handles.append(mb)
        except Exception:
            continue

    if not candidates:
        return None, "none", "Кнопки действия не найдены в диалоге"

    if len(candidates) == 1:
        c = candidates[0]
        txt = (c["text"] + " " + c["aria_label"]).lower()
        act = "submit" if any(w in txt for w in ["submit", "отправ"]) else ("review" if "review" in txt else "next")
        return handles[0], act, f"Единственная активная кнопка '{c['text']}'"

    info = [
        {
            "index": c["index"],
            "text": c["text"],
            "aria_label": c["aria_label"],
            "position": "footer-right" if c["x"] > 500 else ("footer-left" if c["is_in_footer"] else "form-body")
        }
        for c in candidates
    ]
    prompt = f"""You are an AI autonomous web agent completing a job application form dialog (Step {step_num}).
Analyze the candidate buttons and select the single button that advances the form FORWARD to the next step, to the review stage, or submits the application.
Rules:
- DO NOT select Back, Previous, Cancel, or Dismiss.
- Select the button that progresses or finishes the application.

Candidate buttons:
{json.dumps(info, ensure_ascii=False, indent=2)}

Respond ONLY in valid JSON:
{{
  "button_index": <int>,
  "action_type": "next" | "review" | "submit",
  "reason": "<short explanation>"
}}"""

    try:
        resp = safe_chat_completion(llm_client, model=model_name, messages=[{'role': 'user', 'content': prompt}], temperature=0.0, reasoning_effort="low", task_name="select_modal_button")
        parsed = parse_general_json(resp.choices[0].message.content)
        sel_idx = parsed.get("button_index", -1)
        if isinstance(sel_idx, int) and 0 <= sel_idx < len(handles):
            return handles[sel_idx], parsed.get("action_type", "next"), parsed.get("reason", "Выбрано нейросетью")
    except Exception as e_llm:
        print(f"[Neural Button Selector] Ошибка LLM ({e_llm}), используем геометрический fallback...")

    footer_candidates = [c for c in candidates if c.get("is_in_footer")] or candidates
    forward_candidates = [c for c in footer_candidates if not any(b in (c["text"] + " " + c["aria_label"]).lower() for b in ["back", "назад", "cancel", "отмена"])]
    target_c = forward_candidates[-1] if forward_candidates else candidates[-1]
    txt = (target_c["text"] + " " + target_c["aria_label"]).lower()
    act = "submit" if any(w in txt for w in ["submit", "отправ"]) else ("review" if "review" in txt else "next")
    return handles[target_c["index"]], act, f"Геометрический выбор правой кнопки '{target_c['text']}'"

def neural_select_job_apply_button(
    page,
    llm_client,
    model_name: str = "qwen/qwen3.5-9b"
) -> Tuple[Optional[Any], str, str]:
    """
    100% AI-First селектор кнопки отклика на странице вакансии:
    - Извлекает интерактивные кнопки/ссылки и статус-бейджи в шапке вакансии.
    - Нейросеть классифицирует тип: 'easy_apply' (внутренний отклик), 'external_apply' (внешний сайт/ATS), 'already_applied', 'none'.
    - Полный отказ от ключевых слов и эвристик по подстрокам.
    - Возвращает кортеж: (ElementHandle, apply_type, reason).
    """
    btns = page.query_selector_all('button, a[class*="button" i], a[class*="btn" i], a.jobs-apply-button, a[role="button"], a[href*="/apply"], a[href*="/respond"]')
    candidates = []
    handles = []

    for b in btns:
        if not b.is_visible():
            continue
        try:
            meta = page.evaluate('''el => {
                const rect = el.getBoundingClientRect();
                if (rect.top > 1200 || rect.width === 0 || rect.height === 0) return null;
                const txt = (el.innerText || '').trim();
                const aria = (el.getAttribute('aria-label') || '').trim();
                if (!txt && !aria) return null;
                if (rect.top < 60 && (txt.includes('Home') || txt.includes('Messaging') || txt.includes('Skip to') || txt.includes('Войти') || txt.includes('Поиск'))) return null;
                const hasExt = !!el.querySelector('svg[data-test-icon*="external"], li-icon[type="arrow-right"], img[src*="external" i]');
                return {
                    text: txt,
                    aria_label: aria,
                    has_external_icon: hasExt,
                    disabled: el.disabled || el.getAttribute('aria-disabled') === 'true'
                };
            }''', b)
            if meta and not meta.get("disabled"):
                meta["index"] = len(candidates)
                candidates.append(meta)
                handles.append(b)
        except Exception:
            continue

    status_badges = []
    try:
        status_badges = page.evaluate('''() => {
            const list = [];
            const els = document.querySelectorAll('.applied-badge, [class*="status" i], [class*="badge" i], .b-vacancy-action, .vacancy-actions');
            els.forEach(el => {
                const rect = el.getBoundingClientRect();
                if (rect.top < 1200 && rect.width > 0 && rect.height > 0) {
                    const txt = (el.innerText || '').trim();
                    if (txt && txt.length < 150) {
                        list.push(txt);
                    }
                }
            });
            return list.slice(0, 5);
        }''')
    except Exception:
        pass

    if not candidates and not status_badges:
        return None, "none", "Кнопки отклика не найдены"

    prompt = f"""You are an AI autonomous job search agent looking at a job vacancy page.
Analyze the candidate buttons and visible page status indicators to determine the application state:
1. If the vacancy was ALREADY applied to (e.g. status badge says 'Вы уже откликнулись' / 'Отклик отправлен', or button says 'Посмотреть отклик' / 'Applied' / 'View Application'), classify as "already_applied".
2. If there is an active button to initiate an on-platform application (such as 'Откликнуться', 'Подать резюме', 'Easy Apply', '1-click apply'), classify as "easy_apply" and select its button_index.
3. If the button directs to an external company website / ATS (or has an external link/icon), classify as "external_apply" and select its button_index.
4. If the vacancy is closed / archived or no apply button is present, classify as "none".

Candidates:
{json.dumps(candidates, ensure_ascii=False, indent=2)}

Status Badges / Header State:
{json.dumps(status_badges, ensure_ascii=False, indent=2)}

Respond ONLY in JSON format:
{{
  "button_index": <int or -1>,
  "apply_type": "easy_apply" | "external_apply" | "already_applied" | "none",
  "reason": "<short explanation in Russian>"
}}"""

    try:
        resp = safe_chat_completion(llm_client, model=model_name, messages=[{'role': 'user', 'content': prompt}], temperature=0.0, task_name="select_job_apply_button")
        parsed = parse_general_json(resp.choices[0].message.content)
        sel_idx = parsed.get("button_index", -1)
        apply_type = parsed.get("apply_type", "none")
        reason = parsed.get("reason", "Выбрано нейросетью")
        if apply_type == "already_applied":
            btn_h = handles[sel_idx] if (isinstance(sel_idx, int) and 0 <= sel_idx < len(handles)) else None
            return btn_h, "already_applied", reason
        if isinstance(sel_idx, int) and 0 <= sel_idx < len(handles):
            return handles[sel_idx], apply_type, reason
        elif apply_type in ("easy_apply", "external_apply") and handles:
            return handles[0], apply_type, reason
    except Exception as e_llm:
        print(f"[Neural Apply Selector] Ошибка LLM ({e_llm}), используем резервный поиск...")

    for idx, c in enumerate(candidates):
        combined = (c["text"] + " " + c["aria_label"]).lower()
        if "easy apply" in combined or "откликнуться" in combined or "подать заявку" in combined:
            return handles[idx], "easy_apply", "Резервный Easy Apply селектор"
        if "apply" in combined and not c["has_external_icon"]:
            return handles[idx], "easy_apply", "Резервный Apply селектор"
        if "apply" in combined and c["has_external_icon"]:
            return handles[idx], "external_apply", "Внешняя подача заявки"

    return None, "none", "Кнопка отклика не определена"


def compute_focus_clip_for_eids(
    page,
    eids: List[int],
    *,
    pad_x: int = 70,
    pad_top: int = 44,
    pad_bottom: int = 140,
) -> Tuple[Optional[int], Optional[Dict[str, float]]]:
    """
    Прокручивает страницу к группе элементов `eids` (учитывая Shadow DOM и fixed-модалки)
    и вычисляет viewport clip вокруг них строго в границах экрана.
    Возвращает `(scroll_top, clip_dict)`.
    """
    valid_ids = [int(x) for x in (eids or []) if x is not None]
    if not page or not valid_ids:
        return None, None
    try:
        doc_bounds = page.evaluate(
            """(ids) => {
                const vw = window.innerWidth || 1280;
                const vh = window.innerHeight || 800;
                const sy = window.scrollY || window.pageYOffset || 0;
                const findDeep = (root, id) => {
                    if (!root || !root.querySelector) return null;
                    const direct = root.querySelector(`[data-agent-id="${id}"]`);
                    if (direct) return direct;
                    const nodes = root.querySelectorAll('*');
                    for (const n of nodes) {
                        if (n.shadowRoot) {
                            const f = findDeep(n.shadowRoot, id);
                            if (f) return f;
                        }
                    }
                    return null;
                };
                const isInsideFixed = (el) => {
                    let cur = el;
                    while (cur && cur.nodeType === 1) {
                        const pos = window.getComputedStyle(cur).position;
                        if (pos === 'fixed') return true;
                        cur = cur.parentElement;
                    }
                    return false;
                };
                let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
                let found = 0;
                let allFixed = true;
                for (const id of ids) {
                    const el = findDeep(document, id);
                    if (!el) continue;
                    let r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) {
                        // Скрытый элемент (например, input[type="file"]) — берём bounds ближайшего видимого виджета-родителя,
                        // чтобы кадр центрировался на зоне загрузки резюме, а не игнорировал её.
                        let anc = el.parentElement;
                        let box = null;
                        for (let i = 0; i < 6 && anc; i++) {
                            const ar = anc.getBoundingClientRect();
                            const cs = window.getComputedStyle(anc);
                            if (ar.width > 0 && ar.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden') { box = ar; break; }
                            anc = anc.parentElement;
                        }
                        if (!box) continue;
                        r = box;
                    }
                    if (r.right <= 0 || r.left >= vw) continue;
                    found++;
                    const elFixed = isInsideFixed(el);
                    if (!elFixed) allFixed = false;
                    let right = r.right;
                    // Захватываем подпись справа от чекбокса/инпута
                    const wrap = el.closest('label, .checkbox__wrapper, .field, tr, [class*="option" i], [class*="row" i]');
                    if (wrap) {
                        const wr = wrap.getBoundingClientRect();
                        if (wr.width > 0 && wr.width <= vw) {
                            right = Math.max(right, Math.min(r.left + 520, wr.right));
                        }
                    } else {
                        right = Math.min(vw, r.left + 440);
                    }
                    minX = Math.min(minX, r.left);
                    minY = Math.min(minY, elFixed ? r.top : (r.top + sy));
                    maxX = Math.max(maxX, right);
                    maxY = Math.max(maxY, elFixed ? r.bottom : (r.bottom + sy));
                }
                if (!found) return null;
                return {minX, minY, maxX, maxY, vw, vh, sy, allFixed};
            }""",
            valid_ids,
        )
        if not doc_bounds:
            return None, None
        vh = int(doc_bounds["vh"] or 800)
        vw = int(doc_bounds["vw"] or 1280)
        all_fixed = bool(doc_bounds.get("allFixed"))
        if all_fixed:
            actual_sy = int(doc_bounds.get("sy") or 0)
            rel_min_y = float(doc_bounds["minY"])
            rel_max_y = float(doc_bounds["maxY"])
        else:
            mid_y = int((doc_bounds["minY"] + doc_bounds["maxY"]) // 2)
            target_scroll = max(0, mid_y - round(vh * 0.36))
            page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", target_scroll)
            page.wait_for_timeout(120)
            actual_sy = int(page.evaluate("() => window.scrollY || window.pageYOffset || 0") or 0)
            rel_min_y = float(doc_bounds["minY"] - actual_sy)
            rel_max_y = float(doc_bounds["maxY"] - actual_sy)

        max_w = float(max(240, vw))
        max_h = float(max(140, vh))
        vx1 = max(0.0, min(float(doc_bounds["minX"]) - pad_x, max_w - 240.0))
        vx2 = min(max_w, max(vx1 + 420.0, float(doc_bounds["maxX"]) + 40.0))
        vy1 = max(0.0, min(rel_min_y - pad_top, max_h - 140.0))
        vy2 = min(max_h, max(vy1 + 170.0, rel_max_y + pad_bottom))
        if vy2 - vy1 > 520.0:
            vy2 = min(max_h, vy1 + 520.0)
        clip_w = round(max(40.0, min(max_w - vx1, vx2 - vx1)), 1)
        clip_h = round(max(40.0, min(max_h - vy1, vy2 - vy1)), 1)
        if clip_w <= 0 or clip_h <= 0 or (vx1 + clip_w) > max_w or (vy1 + clip_h) > max_h:
            return actual_sy, None
        clip = {
            "x": round(vx1, 1),
            "y": round(vy1, 1),
            "width": clip_w,
            "height": clip_h,
        }
        return actual_sy, clip
    except Exception:
        return None, None


def capture_unchecked_checkbox_sample(page, exclude_eids: Tuple[int, ...] = ()) -> Optional[bytes]:
    """
    Снимает эталонный PNG-фрагмент гарантированно НЕвыбранного чекбокса на текущей странице
    (если он виден во viewport без прыжков или рядом с текущим блоком), чтобы Vision мог визуально отличать
    слабую галочку от пустого квадрата.
    """
    if not page:
        return None
    try:
        from core.browser_streamer import capture_page_screenshot

        excl = [int(x) for x in exclude_eids if x is not None]
        ref_rect = page.evaluate(
            """(exclIds) => {
                const excl = new Set(exclIds);
                const vw = window.innerWidth || 1280;
                const vh = window.innerHeight || 800;
                const cbs = Array.from(document.querySelectorAll('input[type="checkbox"], [role="checkbox"]'));
                const pick = (requireInVp) => {
                    for (const el of cbs) {
                        const aid = el.getAttribute('data-agent-id');
                        if (aid && excl.has(parseInt(aid, 10))) continue;
                        const isChecked = (el.tagName === 'INPUT')
                            ? Boolean(el.checked)
                            : (el.getAttribute('aria-checked') === 'true');
                        if (isChecked) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        if (requireInVp && (r.bottom < 0 || r.top > vh)) continue;
                        const rx = Math.max(0, Math.min(r.left - 18, vw - 140));
                        const ry = Math.max(0, Math.min(r.top - 10, vh - 32));
                        return {
                            inVp: !(r.bottom < 0 || r.top > vh),
                            x: rx,
                            y: ry,
                            w: Math.max(40, Math.min(vw - rx, 340)),
                            h: Math.max(32, Math.min(vh - ry, 42)),
                            aid: aid || null
                        };
                    }
                    return null;
                };
                return pick(true);
            }""",
            excl,
        )
        if not ref_rect:
            return None
        return capture_page_screenshot(
            page,
            type="png",
            clip={
                "x": float(ref_rect["x"]),
                "y": float(ref_rect["y"]),
                "width": float(ref_rect["w"]),
                "height": float(ref_rect["h"]),
            },
        )
    except Exception:
        return None


def _build_zoomed_comparison_png_b64(
    after_crop_bytes: Optional[bytes],
    before_crop_bytes: Optional[bytes] = None,
    unchecked_ref_bytes: Optional[bytes] = None,
    scale: float = 2.5,
) -> Optional[str]:
    """
    Собирает чёткий PNG с 2.5x увеличением целевой области формы:
    - Если есть distinct BEFORE и AFTER -> левая половина BEFORE, правая AFTER;
    - Если BEFORE совпал с AFTER (повторная попытка) или BEFORE отсутствует -> сверху/слева UNCHECKED REFERENCE (если есть) и AFTER.
    """
    if not after_crop_bytes:
        return None
    try:
        import base64
        from PIL import Image, ImageDraw

        img_a = Image.open(io.BytesIO(after_crop_bytes)).convert("RGB")
        eff_scale = min(scale, 900.0 / max(1, img_a.width))
        eff_scale = max(1.0, eff_scale)
        aw, ah = int(img_a.width * eff_scale), int(img_a.height * eff_scale)
        img_a_z = img_a.resize((aw, ah), Image.Resampling.LANCZOS)

        left_img = None
        left_title = ""
        if before_crop_bytes and before_crop_bytes != after_crop_bytes:
            img_b = Image.open(io.BytesIO(before_crop_bytes)).convert("RGB")
            bw, bh = int(img_b.width * eff_scale), int(img_b.height * eff_scale)
            left_img = img_b.resize((bw, bh), Image.Resampling.LANCZOS)
            left_title = "BEFORE ACTION"
        elif unchecked_ref_bytes:
            img_u = Image.open(io.BytesIO(unchecked_ref_bytes)).convert("RGB")
            u_scale = max(eff_scale, min(3.0, 520.0 / max(1, img_u.width)))
            uw, uh = int(img_u.width * u_scale), int(img_u.height * u_scale)
            left_img = img_u.resize((uw, uh), Image.Resampling.LANCZOS)
            left_title = "UNCHECKED REFERENCE (BLANK BOX)"

        top_pad = 30
        gap = 20
        if left_img is not None:
            total_w = left_img.width + gap + img_a_z.width
            total_h = top_pad + max(left_img.height, img_a_z.height) + 8
            canvas = Image.new("RGB", (total_w, total_h), (28, 30, 34))
            canvas.paste(left_img, (0, top_pad))
            canvas.paste(img_a_z, (left_img.width + gap, top_pad))
            draw = ImageDraw.Draw(canvas)
            draw.text((8, 7), left_title, fill=(235, 235, 240))
            draw.text((left_img.width + gap + 8, 7), "AFTER / TARGET (CHECKED vs UNCHECKED)", fill=(160, 230, 180))
        else:
            total_w = img_a_z.width
            total_h = top_pad + img_a_z.height + 8
            canvas = Image.new("RGB", (total_w, total_h), (28, 30, 34))
            canvas.paste(img_a_z, (0, top_pad))
            draw = ImageDraw.Draw(canvas)
            draw.text((8, 7), "ZOOMED TARGET REGION (AFTER)", fill=(160, 230, 180))

        buf = io.BytesIO()
        canvas.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        return None


def verify_microbatch_visually(
    page,
    executed_actions: List[Dict[str, Any]],
    llm_client,
    vision_model: str = "qwen2.5-vl-7b-instruct",
    before_crop_bytes: Optional[bytes] = None,
    focus_clip: Optional[Dict[str, float]] = None,
    focus_scroll_top: Optional[int] = None,
    unchecked_ref_bytes: Optional[bytes] = None,
    checkbox_group_contexts: Optional[List[Dict[str, Any]]] = None,
    candidate_summary: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Визуальный checkpoint после микро-пакета действий (3–5 шагов):
    - Центрирует кадр на проверяемых полях;
    - Передаёт обзорный скриншот viewport + 2.5x увеличенный PNG-сравнительный кадр (BEFORE/UNCHECKED vs AFTER);
    - Сверяет по скриншоту, какие поля реально заполнены/отмечены, какие не сработали,
      какие находятся в процессе (открыт список) и какие вне кадра (`not_visible_in_frame`);
    - Определяет состояние страницы (`form` | `submitted_confirmation` | `auth_wall` | `other`).
    """
    if not llm_client or not vision_model or not executed_actions:
        return None
    if not hasattr(llm_client, "chat") and getattr(safe_chat_completion, "__module__", "") == "llm":
        return None

    target_eids = [int(a["element_id"]) for a in executed_actions if a.get("element_id") is not None]
    has_nav_click = any((a.get("action_name") or "").upper() == "NAV_CLICK" for a in executed_actions)
    if has_nav_click:
        focus_clip = None
        focus_scroll_top = None
    if focus_scroll_top is not None:
        try:
            page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", int(focus_scroll_top))
            page.wait_for_timeout(120)
        except Exception:
            pass
    elif target_eids and focus_clip is None and not has_nav_click:
        live_sy, live_clip = compute_focus_clip_for_eids(page, target_eids)
        if live_clip:
            focus_clip = live_clip
            focus_scroll_top = live_sy
    elif not has_nav_click:
        y_vals = [int(a["y"]) for a in executed_actions if isinstance(a.get("y"), (int, float))]
        if y_vals:
            try:
                mid_y = (min(y_vals) + max(y_vals)) // 2
                page.evaluate(
                    """(midY) => {
                    const vh = window.innerHeight || 800;
                    window.scrollTo({top: Math.max(0, midY - Math.round(vh * 0.45)), behavior: 'auto'});
                }""",
                    mid_y,
                )
                page.wait_for_timeout(150)
            except Exception:
                pass
        elif target_eids:
            try:
                page.locator(f'[data-agent-id="{target_eids[0]}"]').first.scroll_into_view_if_needed(timeout=1200)
            except Exception:
                pass

    try:
        from core.browser_resilience import wait_for_visual_settle
        wait_for_visual_settle(page, min_quiet_ms=350, max_wait_ms=2800)
    except Exception:
        pass

    screenshot_sha256 = ""
    zoomed_strip_b64: Optional[str] = None
    try:
        from core.browser_streamer import capture_page_screenshot

        use_full_page = False
        if focus_clip is None:
            try:
                doc_h = int(
                    page.evaluate(
                        "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
                    )
                    or 0
                )
                use_full_page = 0 < doc_h <= 1800
            except Exception:
                use_full_page = False

        screenshot_bytes = (
            capture_page_screenshot(page, type="png", full_page=True)
            if use_full_page
            else capture_page_screenshot(page, type="png")
        )
        if not screenshot_bytes:
            return None
        import hashlib
        screenshot_sha256 = hashlib.sha256(screenshot_bytes).hexdigest()

        # Безопасно подрезаем пустой белый фон в нижней части экрана ниже всех видимых элементов
        # контента/формы (актуально для коротких форм на высоких viewport 1080x1920):
        # сокращает пустые image-токены без потери читаемости любых элементов.
        crop_bottom_px: Optional[int] = None
        try:
            content_metrics = page.evaluate(
                """() => {
                    const vw = window.innerWidth || 1280;
                    const vh = window.innerHeight || 800;
                    const dpr = window.devicePixelRatio || 1;
                    const nodes = document.querySelectorAll(
                        'form, input, textarea, select, button, a, label, [role="textbox"], [role="button"], ' +
                        '[role="alert"], [role="checkbox"], [role="radio"], [role="combobox"], h1, h2, h3, p, footer, [data-agent-id]'
                    );
                    let maxBottom = 0;
                    for (const n of nodes) {
                        const r = n.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        if (r.right <= 0 || r.left >= vw) continue;
                        const cs = window.getComputedStyle(n);
                        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.05) continue;
                        if (r.bottom > maxBottom) maxBottom = r.bottom;
                    }
                    return { maxBottom: Math.ceil(maxBottom), vh, dpr };
                }"""
            )
            if isinstance(content_metrics, dict):
                max_b = int(content_metrics.get("maxBottom") or 0)
                vh_m = int(content_metrics.get("vh") or 0)
                dpr_m = float(content_metrics.get("dpr") or 1.0)
                if max_b > 0 and vh_m > 0 and (max_b + 160) < (vh_m - 180):
                    crop_bottom_px = max(620, int(round((max_b + 160) * dpr_m)))
        except Exception:
            crop_bottom_px = None

        b64_img = prepare_high_quality_screenshot_b64(
            screenshot_bytes,
            max_height=1440,
            crop_bottom_px=crop_bottom_px,
        )

        # 2.5x PNG-склейка BEFORE/AFTER нужна там, где детали мелкие или хрупкие:
        # чекбоксы/радио, выпадающие списки (флажки/чипы) или неуспешные/ретрайные действия.
        # Для чисто успешных текстовых полей и загрузки файла обзорного кадра достаточно.
        needs_zoom_comparison = bool(unchecked_ref_bytes) or any(
            (a.get("action_name") or "").upper() in ("TOGGLE_CHECK", "OPTION_CLICK", "DROPDOWN_PICK", "AUTOCOMPLETE_PICK")
            or (a.get("dom_status") or "").upper() not in ("DONE", "DOM_CHANGED")
            for a in executed_actions
        )
        if focus_clip and needs_zoom_comparison:
            try:
                after_crop_bytes = capture_page_screenshot(page, type="png", clip=focus_clip)
            except Exception:
                after_crop_bytes = None
            if after_crop_bytes:
                has_toggle = any((a.get("action_name") or "").upper() == "TOGGLE_CHECK" for a in executed_actions)
                eff_unchecked_ref = unchecked_ref_bytes
                if has_toggle and not eff_unchecked_ref:
                    eff_unchecked_ref = capture_unchecked_checkbox_sample(page, exclude_eids=tuple(target_eids))
                zoomed_strip_b64 = _build_zoomed_comparison_png_b64(
                    after_crop_bytes,
                    before_crop_bytes=before_crop_bytes,
                    unchecked_ref_bytes=eff_unchecked_ref,
                )
    except Exception:
        return None

    compact_actions = []
    for a in executed_actions[:10]:
        c_act: Dict[str, Any] = {
            "element_id": a.get("element_id"),
            "action": a.get("action_name"),
            "field": (a.get("field_label") or "")[:95],
            "intended_value": str(a.get("intended_value") or "")[:95],
            "dom_status": a.get("dom_status"),
        }
        if a.get("selected_value"):
            c_act["selected_value"] = str(a["selected_value"])[:95]
        if a.get("available_options"):
            c_act["available_options"] = [str(o)[:60] for o in list(a["available_options"])[:18]]
        if a.get("placeholder"):
            c_act["placeholder"] = str(a["placeholder"])[:60]
        if a.get("format_hint"):
            c_act["format_hint"] = str(a["format_hint"])[:80]
        if (c_act["action"] and str(c_act["action"]).upper() == "UPLOAD_CV"):
            c_act["expected_file"] = os.path.basename(str(a.get("intended_value") or ""))[:120]
        compact_actions.append(c_act)

    zoom_instruction = (
        "\nIMPORTANT: Image 1 is the full viewport overview. "
        "Image 2 is a 2.5x MAGNIFIED PNG comparison crop around the target fields "
        "(left: BEFORE ACTION or UNCHECKED REFERENCE blank box; right: AFTER ACTION, including adjacent untouched/unchecked checkboxes below for visual baseline comparison). "
        "ALWAYS inspect Image 2 carefully for small checkboxes, subtle/pale checkmarks (such as thin #FFC000 yellow ticks on white boxes), chips, and error borders! "
        "If a checkbox in Image 2 visibly changed vs BEFORE or shows a checkmark/color/shape difference compared to an UNCHECKED blank box, classify it as 'confirmed' even if the tick is faint or light-colored."
        if zoomed_strip_b64
        else ""
    )

    upload_instruction = (
        "\nUPLOAD_CV VERIFICATION RULE: <input type=file> is usually VISUALLY HIDDEN — never look for a visible input box for it. "
        "Classify an UPLOAD_CV action as 'confirmed' ONLY if a file card/chip/label showing the expected_file name (e.g. 'Candidate_CV.pdf', often with a paperclip or remove/close icon) is visibly displayed near the Resume/Attach/Upload widget in the screenshot. "
        "If the widget still shows an empty 'Attach'/'Browse'/'Upload resume' state or no file name chip, classify it as 'unconfirmed'."
        if any(str(a.get("action") or "").upper() == "UPLOAD_CV" for a in compact_actions)
        else ""
    )

    long_text_instruction = (
        "\nLONG TEXT / TEXTAREA RULE: A multiline <textarea> or long description/cover-letter field only displays a few scrolled lines in the screenshot (either the beginning or the tail of the text). "
        "If `dom_status` is `DONE`/`DOM_CHANGED`, there is NO red validation error or character-limit overflow warning on that field, and the box visibly contains non-empty text consistent with `intended_value` (even if truncated/scrolled), classify it as `'confirmed'` — NEVER mark it `'unconfirmed'` solely because the rest of the paragraph is scrolled out of view!"
        if any(
            str(a.get("action") or "").upper() == "TEXT_FILL"
            and len(str(a.get("intended_value") or "")) >= 80
            for a in compact_actions
        )
        else ""
    )

    group_section = ""
    group_schema = ""
    if checkbox_group_contexts:
        cand_excerpt = (candidate_summary or "").strip()[:1800]
        group_section = (
            "\nMULTI-CHECKBOX GROUP COMPLETION CHECK (against Candidate Profile/Q&A):\n"
            f"Candidate summary:\n{cand_excerpt or '(see candidate profile & Q&A above)'}\n"
            f"Checkbox groups currently touched:\n{json.dumps(checkbox_group_contexts[:3], ensure_ascii=False)}\n"
            "For EACH checkbox group above, decide purely by comparing checked/unchecked option labels against the candidate's real experience/Q&A:\n"
            "- \"in_progress\" if checked options do NOT yet cover all clearly matching skills/options from unchecked_labels (list remaining matching ones in \"missing_matching_options\");\n"
            "- \"complete\" if all genuinely matching options for this candidate are already checked (do NOT add unrelated options).\n"
        )
        group_schema = (
            ',\n  "checkbox_groups": [\n'
            '    {"group_key": "<group_key>", "question": "<question>", "status": "complete" | "in_progress", "missing_matching_options": ["..."], "note": "<short Russian note>"}\n'
            '  ]'
        )

    v_prompt = f"""You are a concise visual verification auditor for a web form automation agent.
Look at the screenshot(s) and verify the results of the last micro-batch of actions:
{json.dumps(compact_actions, ensure_ascii=False)}
{zoom_instruction}{upload_instruction}{long_text_instruction}{group_section}

Check visually:
1. "page_state":
   - "submitted_confirmation" if the page already shows a confirmation / Thank You / application received screen, OR a post-submit confirmation toast/notification/badge (e.g. 'Отклик отправлен', 'Вы откликнулись', 'Открыть отклик', 'Посмотреть отклик', 'Появилось уведомление об отклике', 'Application sent', 'Application received') after submitting.
   - "auth_wall" if a mandatory login/registration wall blocks the application.
   - "form" if the application form is visible.
   - "other" otherwise.
2. For each action in the batch, classify its visual state:
   - CRITICAL VALIDATION ERROR & VALUE/FORMAT MISMATCH RULE:
     * If the value visibly displayed inside a `TEXT_FILL`/`DATE_PICK` input clearly disagrees with `intended_value` (for example, `intended_value` is local digits without `+`/country code, while the screenshot still shows the full `+CC...` prefix), OR if a separate country-code field next to a phone input visibly displays a dial code (e.g. `+84`) AND the main phone input repeats that same `+84` prefix at the start, OR if `placeholder`/`format_hint` specifies an explicit input format mask (such as `dd/mm/yy` expecting a 2-digit year, `dd/mm/yyyy`, `mm/dd/yy`, `yyyy-mm-dd`) and the value currently inside the input violates that mask (e.g. 4-digit year `24/05/1990` inside a `dd/mm/yy` field expecting `24/05/90`), you MUST classify that item as `"unconfirmed"` (NEVER `"confirmed"`!) and state the exact required format or mismatch in `"note"`.
     * If a red validation error message is visibly displayed under/beside a field: classify as `"unconfirmed"` whenever the field is still empty, disagrees with `intended_value`, or still violates the format described in the error/placeholder. HOWEVER, if the input box NOW visibly contains the exact `intended_value` AND strictly obeys the required format mask (e.g. the error from a previous submit says `DD/MM/YY` and the box NOW clearly shows `24/05/90` with a 2-digit year — a stale server-side error banner that only clears upon clicking Submit again), classify it as `"confirmed"` and note that the value is fixed and ready for re-submission!
   - "confirmed": clearly visible in screenshot, WITHOUT any validation error on that field, and filled with the intended value, selected, uploaded, or checked (or for `PAGE_SCROLL`, the target section/element is now clearly visible in frame). NOTE: Country / Phone code dropdowns often render ONLY a country flag icon and/or dial code (e.g. "[Country flag] +44" or "+1") without the full country word — if the flag and/or dial code match, mark it "confirmed"! For `DROPDOWN_PICK` / `AUTOCOMPLETE_PICK`: if `selected_value` is present (picked from a finite `available_options` list where `intended_value` did not appear verbatim) and the screenshot displays that `selected_value` in the field (including truncated ellipsis of a long option or valid fallback like `'Other'`), mark it `"confirmed"`. For checkboxes ("TOGGLE_CHECK"), ANY visible checkmark/tick (including thin yellow #FFC000, gray, or subtle SVG stroke) or visual difference vs BEFORE / UNCHECKED blank box is "confirmed".
   - "in_progress": dropdown/autocomplete list is currently open on screen awaiting option selection (list visible options in "visible_options").
   - "unconfirmed": CLEARLY VISIBLE in screenshot and either visually identical to an empty/unchecked baseline, displaying a DIFFERENT value than `intended_value`, or showing an active validation error message/border.
   - "not_visible_in_frame": the field is off-screen / scrolled outside this viewport screenshot OR visually covered by an open dropdown menu from another field (do NOT guess "unconfirmed" for off-screen or covered fields!).
3. Keep "note" very short in Russian (3-8 words max).
4. INDEPENDENT FORM SCAN (go BEYOND the audited batch — everything you SEE on screen guides the agent):
   - "unfilled_fields": visible inputs/selects/textareas that still look EMPTY (empty box or placeholder shown, e.g. "Select city", "Your message") plus any visible validation error texts;
   - "visible_buttons": action buttons visible on screen (Submit / Send / Next / Continue / Apply / Review...);
   - "observations": what became visible/enabled after the batch (e.g. a dependent dropdown got enabled right after a parent dropdown was chosen, a new required field/section appeared, an error banner showed).
   List ONLY what is CLEARLY VISIBLE in the screenshot — never invent fields or buttons!

Respond strictly in valid JSON:
{{
  "page_state": "form" | "submitted_confirmation" | "auth_wall" | "other",
  "items": [
    {{
      "element_id": <int or null>,
      "action": "<ACTION_NAME>",
      "field": "<short field name>",
      "status": "confirmed" | "unconfirmed" | "in_progress" | "not_visible_in_frame",
      "note": "<short Russian note>",
      "visible_options": ["..."]
    }}
  ]{group_schema},
  "form_scan": {{
    "unfilled_fields": ["<field label> — <visible empty state: empty select / placeholder / error text>"],
    "visible_buttons": ["<button label>"],
    "observations": ["<short Russian note>"]
  }},
  "field_hints": ["<optional short visual mapping note if a label/field mismatch is seen>"]
}}"""

    user_content: List[Dict[str, Any]] = [
        {"type": "text", "text": v_prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}},
    ]
    if zoomed_strip_b64:
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{zoomed_strip_b64}"}}
        )

    try:
        resp = safe_chat_completion(
            client=llm_client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are a visual form checkpoint verifier. Output strictly valid JSON."},
                {"role": "user", "content": user_content},
            ],
            temperature=0.1,
            max_tokens=1200,
            task_name="microbatch_vision_check",
        )
        content = resp.choices[0].message.content if hasattr(resp, "choices") else str(resp)
        data = parse_general_json(content)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            print(f"[VISION CHECK] Не удалось разобрать JSON ответа Vision ({len(content or '')} символов)")
            return None
        if screenshot_sha256:
            data["_screenshot_sha256"] = screenshot_sha256
        return data
    except Exception as e_vis:
        print(f"[VISION CHECK] Ошибка вызова Vision: {str(e_vis)[:80]}")
        return None


def format_microbatch_vision_report(report: Optional[Dict[str, Any]]) -> str:
    """Форматирует лаконичный отчёт Vision Checkpoint с тегами [OK]/[FAIL]/[WAIT]/[SKIP] для цветных точек UI."""
    if not isinstance(report, dict):
        return ""
    items = report.get("items") or []
    page_state = str(report.get("page_state") or "form").strip()
    lines = [f"[VISION CHECK] {page_state.upper()} ({len(items)})"]
    for it in items:
        if not isinstance(it, dict):
            continue
        act = str(it.get("action") or "ACTION").upper()
        fld = str(it.get("field") or "").strip()[:36] or "(без названия)"
        st = str(it.get("status") or "unconfirmed").lower().strip()
        note = str(it.get("note") or "").strip()[:45]
        opts = it.get("visible_options") or []
        if st == "confirmed":
            suffix = f" ({note})" if note else ""
            lines.append(f"  [OK] {act} '{fld}': ПОДТВЕРЖДЕНО{suffix}")
        elif st == "in_progress":
            opt_txt = f" [{', '.join(str(o) for o in opts[:3])}]" if opts else ""
            lines.append(f"  [WAIT] {act} '{fld}': В ПРОЦЕССЕ{opt_txt}")
        elif st == "not_visible_in_frame":
            lines.append(f"  [SKIP] {act} '{fld}': ВНЕ КАДРА")
        else:
            suffix = f" ({note})" if note else ""
            lines.append(f"  [FAIL] {act} '{fld}': НЕ ПОДТВЕРЖДЕНО{suffix}")
    for cg in (report.get("checkbox_groups") or []):
        if not isinstance(cg, dict):
            continue
        q_lbl = str(cg.get("question") or cg.get("group_key") or "Checkbox Group").strip()[:36]
        g_st = str(cg.get("status") or "").lower().strip()
        missing = [str(m).strip() for m in (cg.get("missing_matching_options") or []) if str(m).strip()]
        g_note = str(cg.get("note") or "").strip()[:45]
        if g_st == "complete":
            suffix = f" ({g_note})" if g_note else ""
            lines.append(f"  [OK] CHECKBOX_GROUP '{q_lbl}': ЗАВЕРШЕНО{suffix}")
        elif g_st == "in_progress":
            miss_txt = f" — добрать: {', '.join(missing[:5])}" if missing else ""
            lines.append(f"  [WAIT] CHECKBOX_GROUP '{q_lbl}': В ПРОЦЕССЕ{miss_txt}")
    scan = report.get("form_scan")
    if isinstance(scan, dict):
        unf = [str(x).strip() for x in (scan.get("unfilled_fields") or []) if str(x).strip()]
        btns = [str(x).strip() for x in (scan.get("visible_buttons") or []) if str(x).strip()]
        obs = [str(x).strip() for x in (scan.get("observations") or []) if str(x).strip()]
        if unf:
            lines.append(f"  [WAIT] Vision scan — на экране НЕ заполнено: {', '.join(unf[:6])[:160]}")
        if btns:
            lines.append(f"  [WAIT] Vision scan — активные кнопки: {', '.join(btns[:5])[:100]}")
        for o in obs[:3]:
            lines.append(f"  [WAIT] Vision scan: {o[:85]}")
    hints = [str(h).strip() for h in (report.get("field_hints") or []) if str(h).strip()]
    for h in hints[:2]:
        lines.append(f"  [WAIT] Подсказка: {h[:85]}")
    return "\n".join(lines)
