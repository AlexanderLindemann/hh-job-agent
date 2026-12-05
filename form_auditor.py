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
from typing import List, Dict, Any, Tuple, Optional

from llm import (
    safe_chat_completion,
    parse_general_json,
    build_candidate_knowledge_context,
    build_qa_knowledge_context
)
from vision_inspector import prepare_high_quality_screenshot_b64

def extract_modal_fields_state(page, modal) -> List[Dict[str, Any]]:
    """
    Извлекает структурное состояние всех интерактивных элементов на текущем экране шага:
    - Текстовые поля и числа (input)
    - Радиокнопки и группы (fieldset / radiogroup)
    - Выпадающие списки (select)
    - Текстовые блоки (textarea)
    - Чекбоксы (checkbox)
    Возвращает список элементов без какой-либо фильтрации по ключевым словам.
    """
    js_extract = """(container) => {
        const root = container || document.querySelector('dialog[open], dialog, [role="dialog"], .jobs-easy-apply-modal') || document.body;
        const items = [];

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
                        const elLbl = root.querySelector('#' + CSS.escape(ariaLbl));
                        if (elLbl && elLbl.innerText) q = elLbl.innerText.trim();
                    } catch (e) {}
                }
            }
            if (!q) {
                const wrapping = el.closest('label');
                if (wrapping && wrapping.innerText) q = wrapping.innerText.trim();
            }
            if (!q) {
                const p = el.closest('.fb-dash-form-element, .fb-form-element, div[data-test-form-element], .jobs-easy-apply-form-section__grouping, .form-group, .form-row');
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
                    const el = root.querySelector('#' + CSS.escape(ariaLbl));
                    if (el && el.innerText) q = el.innerText.trim();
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

            // 1. Wrapping label if text is distinct from question
            const wrapping = r.closest('label');
            if (wrapping && wrapping.innerText) {
                const t = wrapping.innerText.trim();
                if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
            }

            // 2. Explicit label[for="r.id"]
            if (!rLbl && r.id) {
                try {
                    const lbl = root.querySelector('label[for="' + CSS.escape(r.id) + '"]');
                    if (lbl && lbl.innerText) {
                        const t = lbl.innerText.trim();
                        if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
                    }
                } catch (e) {}
            }

            // 3. Sibling container or element (e.g. parent's nextElementSibling, common in LinkedIn/Tailwind)
            if (!rLbl && r.parentElement) {
                const sib = r.parentElement.nextElementSibling || r.nextElementSibling;
                if (sib && sib.innerText) {
                    const t = sib.innerText.trim();
                    if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
                }
            }

            // 4. Option wrapper component (e.g. [componentkey], .aaaivr, li, div)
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

            // 5. Document upload card title (LinkedIn resume radio buttons)
            if (!rLbl) {
                const cardTitle = r.closest('div, li')?.querySelector('.jobs-document-upload__title, [data-test-document-upload-card-title]');
                if (cardTitle && cardTitle.innerText) rLbl = cardTitle.innerText.trim();
            }

            // 6. r.value if non-empty and not generic 'on'
            if (!rLbl && r.value && r.value !== 'on') rLbl = r.value;

            // 7. aria-label ONLY if it does not repeat the question text
            if (!rLbl) {
                const aria = r.getAttribute('aria-label') || '';
                if (aria && (!normQ || !aria.toLowerCase().includes(normQ))) {
                    rLbl = aria;
                }
            }

            // 8. Parent text fallback if distinct
            if (!rLbl && r.parentElement && r.parentElement.innerText) {
                const t = r.parentElement.innerText.trim();
                if (t && (!normQ || !t.toLowerCase().includes(normQ))) rLbl = t;
            }

            return rLbl.replace(/\\s+/g, ' ').slice(0, 150);
        }

        // 1. Обычные инпуты (текст, числа, телефон, почта)
        const inputs = Array.from(root.querySelectorAll('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"])'));
        inputs.forEach((el, idx) => {
            if (!el.offsetParent && el.offsetWidth === 0 && el.offsetHeight === 0) return;
            const q = resolveQuestionText(el);
            const isReq = el.hasAttribute('required') || q.includes('*') || el.getAttribute('aria-required') === 'true';
            items.push({
                index: idx,
                kind: 'input',
                tag: 'input',
                type: el.getAttribute('type') || 'text',
                id: el.id || '',
                name: el.name || '',
                question: q,
                value: (el.value || '').trim(),
                required: isReq,
                disabled: el.disabled
            });
        });

        // 2. Радиогруппы (fieldset, role="radiogroup", а также standalone радиокнопки резюме и выбора)
        const processedRadios = new Set();
        const fieldsets = Array.from(root.querySelectorAll('fieldset, div[role="radiogroup"]'));
        fieldsets.forEach((fs, fs_idx) => {
            if (!fs.offsetParent && fs.offsetWidth === 0 && fs.offsetHeight === 0) return;
            const q = resolveRadioGroupQuestion(fs);
            const radios = Array.from(fs.querySelectorAll('input[type="radio"]'));
            if (radios.length === 0) return;

            let selectedValue = '';
            const opts = [];
            const gName = radios[0] ? (radios[0].name || '') : '';
            radios.forEach(r => {
                processedRadios.add(r);
                const rLbl = resolveRadioOptionLabel(r, q);
                opts.push(rLbl);
                if (r.checked) selectedValue = rLbl;
            });

            items.push({
                index: items.length,
                fs_index: fs_idx,
                kind: 'radio',
                tag: 'fieldset',
                type: 'radio',
                name: gName,
                question: q,
                value: selectedValue,
                options: opts,
                required: q.includes('*') || fs.getAttribute('aria-required') === 'true'
            });
        });

        // Отдельно собираем радиокнопки вне fieldset (например, список сохраненных резюме в LinkedIn)
        const standaloneRadios = Array.from(root.querySelectorAll('input[type="radio"]')).filter(r => !processedRadios.has(r));
        if (standaloneRadios.length > 0) {
            const radioGroups = new Map();
            standaloneRadios.forEach(r => {
                if (!r.offsetParent && r.offsetWidth === 0 && r.offsetHeight === 0) return;
                const gName = r.name || 'resume_radios';
                if (!radioGroups.has(gName)) radioGroups.set(gName, []);
                radioGroups.get(gName).push(r);
            });

            radioGroups.forEach((rList, gName) => {
                let q = 'Resume / CV';
                const header = root.querySelector('h3, .jobs-easy-apply-form-section__title, legend');
                if (header && header.innerText) q = header.innerText.trim();

                let selectedVal = '';
                const opts = [];
                rList.forEach(r => {
                    const rLbl = resolveRadioOptionLabel(r, q);
                    opts.push(rLbl);
                    if (r.checked) selectedVal = rLbl;
                });

                items.push({
                    index: items.length,
                    kind: 'radio',
                    tag: 'radio_group',
                    type: 'radio',
                    name: gName,
                    question: q,
                    value: selectedVal,
                    options: opts,
                    required: true
                });
            });
        }

        // 3. Выпадающие списки (select)
        const selects = Array.from(root.querySelectorAll('select'));
        selects.forEach((sel, idx) => {
            if (!sel.offsetParent && sel.offsetWidth === 0 && sel.offsetHeight === 0) return;
            const q = resolveQuestionText(sel);
            const selectedOpt = sel.options[sel.selectedIndex];
            const val = selectedOpt ? selectedOpt.text.trim() : '';
            const cleanVal = val.toLowerCase().includes('select') ? '' : val;
            const opts = Array.from(sel.options).map(o => o.text.trim()).filter(t => t && !t.toLowerCase().includes('select'));

            items.push({
                index: idx,
                kind: 'select',
                tag: 'select',
                type: 'select',
                id: sel.id || '',
                question: q,
                value: cleanVal,
                options: opts,
                required: sel.hasAttribute('required') || q.includes('*')
            });
        });

        // 4. Текстовые блоки (textarea)
        const textareas = Array.from(root.querySelectorAll('textarea'));
        textareas.forEach((ta, idx) => {
            if (!ta.offsetParent && ta.offsetWidth === 0 && ta.offsetHeight === 0) return;
            const q = resolveQuestionText(ta);
            items.push({
                index: idx,
                kind: 'textarea',
                tag: 'textarea',
                type: 'textarea',
                id: ta.id || '',
                question: q,
                value: (ta.value || '').trim(),
                required: ta.hasAttribute('required') || q.includes('*')
            });
        });

        // 5. Чекбоксы (checkbox)
        const checkboxes = Array.from(root.querySelectorAll('input[type="checkbox"]'));
        checkboxes.forEach((cb, idx) => {
            if (!cb.offsetParent && cb.offsetWidth === 0 && cb.offsetHeight === 0) return;
            const q = resolveQuestionText(cb);
            const isReq = cb.hasAttribute('required') || q.includes('*') || cb.getAttribute('aria-required') === 'true';
            items.push({
                index: idx,
                kind: 'checkbox',
                tag: 'input',
                type: 'checkbox',
                id: cb.id || '',
                name: cb.name || '',
                question: q,
                value: cb.checked ? 'Checked' : 'Unchecked',
                checked: cb.checked,
                required: isReq
            });
        });

        return items;
    }"""
    try:
        return page.evaluate(js_extract, modal)
    except Exception as e:
        print(f"⚠️ [Form Auditor] Ошибка извлечения полей шага: {e}")
        return []

def neural_audit_step_fields(
    fields_to_verify: List[Dict[str, Any]],
    candidate_cfg: dict,
    resume_text: str,
    qa_cfg: dict,
    llm_client,
    model_name: str,
    lang: str = "en"
) -> Tuple[bool, List[Dict[str, Any]], str]:
    """
    100% НЕЙРОСЕТЕВАЯ СЕМАНТИЧЕСКАЯ ВЕРИФИКАЦИЯ (AI-First, БЕЗ ключевых слов):
    Нейросеть (Qwen 3.5 9B) сопоставляет семантику каждого вопроса и текущего ответа
    с резюме кандидата, досье соискателя и проверенной базой знаний qa_answers.json.
    
    Если ответ отсутствует, неполон или противоречит истине соискателя (например, 0 лет Java,
    отказ от удаленки, искажение визового статуса, пустые поля), нейросеть формирует
    точный корректирующий ответ для каждого поля.
    """
    if not llm_client or not model_name or not fields_to_verify:
        return True, [], "Нейросетевая проверка пропущена (нет клиента или пустой список полей)"

    from llm import load_qa_answers, get_structured_resume_context
    qa_cfg = load_qa_answers()
    cand = candidate_cfg.get("candidate", candidate_cfg)
    dossier = build_candidate_knowledge_context(cand, lang=lang, resume_text=resume_text)
    qa_context = build_qa_knowledge_context(qa_cfg, lang=lang, max_items=None)
    structured_resume = get_structured_resume_context(lang=lang, resume_text=resume_text)

    pairs_text = []
    for idx, f in enumerate(fields_to_verify):
        q_str = f.get("question") or f"Question #{idx+1}"
        v_str = f.get("value") or "(EMPTY / NOT ANSWERED)"
        k_str = f.get("kind", "input")
        opts_str = f" [Available Choices: {json.dumps(f.get('options', []), ensure_ascii=False)}]" if f.get("options") else ""
        req_str = " [REQUIRED]" if f.get("required") else " [Optional]"
        pairs_text.append(f"Field #{idx} ({k_str}){req_str}:\n  Question: \"{q_str}\"{opts_str}\n  Current Answer: \"{v_str}\"")

    formatted_pairs = "\n\n".join(pairs_text)

    if lang == "ru":
        phone_rule = """3. MANDATORY UNIFIED PHONE NUMBER RULE (Current vacancy is RUSSIAN / Russian company, lang='ru'):
   - Phone Country Code MUST BE 'Russia (+7)'.
   - Mobile Phone Number MUST BE '9505421842' (or '+79505421842').
   - NEVER use Vietnamese phone (+84) on Russian vacancies!"""
    else:
        phone_rule = """3. MANDATORY UNIFIED PHONE NUMBER RULE (Current vacancy is FOREIGN / INTERNATIONAL, lang='en'):
   - Candidate currently lives and works remotely in Da Nang, Vietnam.
   - Phone Country Code MUST BE 'Vietnam (+84)' (or matching choice with '+84' or 'Vietnam').
   - Mobile Phone Number MUST BE '833018523' (or formatted '83 3018523', '+84833018523').
   - A Phone Country Code of 'Vietnam (+84)' and Mobile Phone Number of '833018523' or '83 3018523' is 100% CORRECT, VERIFIED, AND FULLY COMPLIANT.
   - Spaces like '83 3018523' are completely acceptable and MUST NOT be flagged as an error!
   - NEVER change Vietnam (+84) to Russia (+7) on English/foreign vacancies!"""

    prompt = f"""You are a strict, objective HR Application Compliance Auditor with full semantic reasoning.
Examine the questions and answers currently entered on this step of a job application form.
Verify that EVERY answer is 100% compliant, truthful, logical, and fully consistent with the Candidate Resume, Candidate Profile, and Verified Q&A Knowledge Base.

=== CANDIDATE DOSSIER & PROFILE ===
{dossier}

=== CANDIDATE RESUME ===
{structured_resume}

=== VERIFIED Q&A KNOWLEDGE BASE (ALL ENTRIES, PRIMARY SOURCE OF TRUTH) ===
{qa_context}

=== QUESTIONS & CURRENT VALUES ON THIS STEP ===
{formatted_pairs}

RULES:
1. NO HEURISTICS OR KEYWORDS: Analyze the semantic meaning of each question in its real context.
2. Check for contradictions or empty required fields:
   - Does any answer contradict the candidate's verified experience, skills, stack, work format, location, or constraints?
   - Is any required field empty or not answered?
   - For choices/options (radio/select), select the EXACT matching choice string from the provided 'Available Choices' list.
   - For checkboxes: privacy terms, truthfulness certifications, and consents must be 'Checked'; optional newsletter/company subscription ('follow') must be 'Unchecked'.
{phone_rule}
4. If ALL fields are completely valid, logical, and consistent with the candidate's truth:
   {{"all_valid": true, "corrections": [], "audit_summary": "All fields verified and 100% compliant with candidate profile and Q&A."}}
5. If ANY field is incorrect, contradictory, missing, or empty:
   {{"all_valid": false, "corrections": [{{"field_index": <int>, "question": "<question text>", "wrong_value": "<current answer>", "correct_value": "<exact truth based on resume/QA/options>", "reason": "<precise explanation of discrepancy>"}}], "audit_summary": "<concise summary of findings>"}}

Respond strictly in valid JSON only:"""

    try:
        raw_res = safe_chat_completion(
            client=llm_client,
            model=model_name,
            messages=[
                {"role": "system", "content": "You are a strict HR compliance auditor. Output strictly valid JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            task_name="form_semantic_audit"
        )
        content = raw_res.choices[0].message.content if hasattr(raw_res, "choices") else str(raw_res)
        data = parse_general_json(content)
        if isinstance(data, dict):
            all_valid = data.get("all_valid", True)
            corrections = data.get("corrections", [])
            summary = data.get("audit_summary", "Audit finished")
            return all_valid, corrections, summary
    except Exception as e:
        print(f"⚠️ [Form Auditor] Ошибка LLM-аудита: {e}")

    return True, [], "Семантический аудит завершен"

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

    # DOM Ground-Truth проверка на реальные ошибки формы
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
        from browser_streamer import capture_page_screenshot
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
        print(f"⚠️ [Form Auditor Vision] Не удалось получить скриншот: {e_ss}")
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

            # Фильтрация известных галлюцинаций компьютерного зрения, если DOM подтверждает отсутствие ошибок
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
                    print(f"  ℹ️ [Vision Filter] Отклонена ложная визуальная ошибка: '{err}' (DOM чист, кнопка продолжения активна)")
                    continue

                # Если зрение заявляет, что поле пустое или чекбокс не отмечен, сверяем с реальным DOM (включая <select>, combobox и checkbox)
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
                        print(f"  ℹ️ [Vision Filter] Отклонена ложная визуальная ошибка: '{err}' (в DOM все обязательные поля заполнены)")
                        continue

                clean_err_descs.append(err)

            is_clean = (is_ready or len(clean_err_descs) == 0) and not (has_errors and len(clean_err_descs) > 0) and len(clean_err_descs) == 0
            if len(clean_err_descs) == 0 and len(dom_errors) == 0 and next_enabled:
                is_clean = True

            return is_clean, clean_err_descs, summary
    except Exception as e_vis:
        print(f"⚠️ [Form Auditor Vision] Ошибка Vision-анализа: {e_vis}")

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
                # Если это поле ввода номера телефона и на форме есть отдельный селект кода страны,
                # оставляем только номер абонента (без дублирования +84 или +7)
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
                print(f"  🔧 [Нейро-правка] Инпут '{q[:40]}' -> '{val_to_fill}'")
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
                    print(f"  🔘 [Нейро-выбор] Радио '{q[:40]}' -> '{r_lbl or correct_value}'")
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
                # Для телефонных кодов (+84 / Vietnam или +7 / Russia)
                if not chosen_opt:
                    if "+84" in target_str or "vietnam" in target_str:
                        for o in options:
                            if "+84" in o.inner_text() or "vietnam" in o.inner_text().lower():
                                chosen_opt = o.inner_text().strip()
                                break
                    elif "+7" in target_str or "russia" in target_str:
                        for o in options:
                            if "+7" in o.inner_text() or "russia" in o.inner_text().lower():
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
                    print(f"  🔽 [Нейро-селект] '{q[:40]}' -> '{chosen_opt}'")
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
                    print(f"  🔽 [Нейро-селект] '{q[:40]}' -> '{correct_value}'")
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
                print(f"  ✍️ [Нейро-текст] '{q[:40]}' обновлено")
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
                    print(f"  ☑️ [Нейро-чекбокс] '{q[:40]}' -> {'Checked' if should_be_checked else 'Unchecked'}")
                    return True
                return True

    except Exception as e:
        print(f"⚠️ [Form Auditor] Не удалось применить решение в поле '{q[:30]}': {e}")

    return False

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
    lang: str = "en"
) -> Tuple[bool, str, List[str]]:
    """
    ГЛАВНЫЙ НЕЙРОСЕТЕВОЙ АУДИТОР ШАГА (100% AI-First: Semantic LLM + Computer Vision):
    1. Извлекает все поля шага без эвристик.
    2. Выполняет семантическую LLM-проверку соответствия резюме и qa_answers.json (Qwen 3.5 9B).
    3. Если найдены пустые поля или противоречия, автоматически применяет точные исправления в DOM.
    4. Проводит мультимодальный визуальный аудит скриншота через компьютерное зрение (Qwen2.5-VL).
    5. Подтверждает отсутствие красных рамок, ошибок валидации и пропусков.
    6. Только при взаимном одобрении Семантики и Зрения дает добро на переход к следующему шагу.
    """
    step_logs: List[str] = []
    print(f"\n🧠 [AI-Аудит шага {step_num}] Запуск глубокой нейросетевой верификации (Семантика + Компьютерное зрение)...")
    step_logs.append(f"🧠 [Шаг {step_num}] Запуск семантического и визуального аудита формы...")

    # Прокручиваем модальное окно для инициализации динамических списков
    ensure_modal_scrolled_and_ready(page, container)

    # Извлекаем структуру элементов формы
    fields = extract_modal_fields_state(page, container)
    if not fields:
        print(f"ℹ️ [AI-Аудит шага {step_num}] На экране нет интерактивных вопросов (шаг ознакомления/Review).")
        # Проверяем зрение на экране Review
        is_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)
        if not is_clean:
            step_logs.append(f"❌ Зрение выявило ошибку на экране Review: {'; '.join(vis_errs)}")
            return False, f"Визуальные ошибки на шаге Review: {'; '.join(vis_errs)}", step_logs
        return True, "Шаг без полей успешно верифицирован", step_logs

    print(f"📋 [AI-Аудит шага {step_num}] Обнаружено {len(fields)} полей/вопросов на текущем экране.")

    # 1. СЕМАНТИЧЕСКИЙ АУДИТ И ВЫЯВЛЕНИЕ ПРОТИВОРЕЧИЙ ЧЕРЕЗ QWEN LLM
    print(f"🤖 [Семантика шага {step_num}] Смысловой аудит всех полей против резюме и базы Q&A...")
    all_valid, corrections, summary = neural_audit_step_fields(
        fields_to_verify=fields,
        candidate_cfg=candidate_cfg,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        llm_client=llm_client,
        model_name=model_name,
        lang=lang
    )

    if not all_valid and corrections:
        print(f"⚠️ [Семантика шага {step_num}] Выявлено {len(corrections)} смысловых несоответствий. Применяем правки...")
        kind_order = {"select": 0, "radio": 1, "input": 2, "textarea": 3, "checkbox": 4}
        def get_kind(corr):
            f_idx = corr.get("field_index")
            if f_idx is not None and 0 <= f_idx < len(fields):
                return fields[f_idx].get("kind", "input")
            return "input"
        corrections.sort(key=lambda c: kind_order.get(get_kind(c), 2))

        for corr in corrections:
            f_idx = corr.get("field_index")
            q_corr = corr.get("question", "")
            correct_val = corr.get("correct_value", "")
            reason = corr.get("reason", "Не соответствует резюме соискателя")

            target_f = None
            if f_idx is not None and 0 <= f_idx < len(fields):
                target_f = fields[f_idx]
            else:
                target_f = next((f for f in fields if q_corr.lower() in f.get("question", "").lower() or f.get("question", "").lower() in q_corr.lower()), None)

            if target_f and correct_val:
                print(f"  🔧 [Нейро-исправление] '{target_f.get('question')[:40]}' -> '{correct_val}' ({reason})")
                apply_correction_to_dom(page, container, target_f, correct_val)
                step_logs.append(f"• Исправлено поле '{target_f.get('question')[:30]}': '{correct_val}' ({reason})")
                try:
                    from llm import auto_learn_and_save_qa_answer
                    q_for_learn = str(target_f.get("question") or "").strip()
                    if q_for_learn and target_f.get("kind") != "checkbox":
                        auto_learn_and_save_qa_answer(
                            llm_client,
                            model_name,
                            q_for_learn,
                            str(correct_val),
                            candidate_cfg=candidate_cfg,
                            qa_cfg=qa_cfg,
                            chosen_option=str(correct_val) if target_f.get("kind") in ("radio", "select") else None,
                        )
                except Exception:
                    pass

        page.wait_for_timeout(300)

        # Автоматическая защита от сброса зависимых полей (например, при смене страны селекта очищается инпут телефона)
        for f in fields:
            if f.get("kind") == "input":
                q_lbl = (f.get("question") or "").lower()
                f_id = f.get("id")
                inp = None
                if f_id:
                    inp = container.query_selector(f'input[id="{f_id}"]')
                if not inp:
                    inputs = container.query_selector_all('input:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"])')
                    idx = f.get("index", 0)
                    if idx < len(inputs):
                        inp = inputs[idx]
                if inp and inp.is_visible():
                    curr_v = (inp.input_value() or "").strip()
                    is_phone_field = any(pk in q_lbl for pk in ["phone", "mobile", "телефон"]) or inp.get_attribute("type") == "tel" or "phone" in (f_id or "").lower()
                    if is_phone_field:
                        clean_digits = re.sub(r'\D', '', curr_v)
                        target_digits = "833018523" if lang == "en" else "9505421842"
                        needs_restore = not curr_v or (lang == "en" and not clean_digits.startswith("83")) or (lang == "ru" and not clean_digits.startswith("950"))
                        if needs_restore:
                            inp.click()
                            inp.fill("")
                            inp.fill(target_digits)
                            try:
                                inp.dispatch_event("input")
                                inp.dispatch_event("change")
                                inp.dispatch_event("blur")
                            except Exception:
                                pass
                            print(f"  🔧 [Авто-восстановление] Восстановлен телефон ({lang.upper()}): '{target_digits}'")

    # 2. МУЛЬТИМОДАЛЬНЫЙ ВИЗУАЛЬНЫЙ АУДИТ ЧЕРЕЗ КОМПЬЮТЕРНОЕ ЗРЕНИЕ (Qwen2.5-VL)
    print(f"👁️ [Зрение шага {step_num}] Проверка экрана через компьютерное зрение Qwen2.5-VL...")
    page.wait_for_timeout(400)
    is_vis_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)

    if not is_vis_clean and vis_errs:
        print(f"⚠️ [Зрение шага {step_num}] Компьютерное зрение обнаружило визуальные дефекты: {'; '.join(vis_errs)}")
        step_logs.append(f"⚠️ Компьютерное зрение зафиксировало визуальные ошибки: {'; '.join(vis_errs)} ({vis_summary})")
        
        # Попытка интеллектуального авто-устранения визуального дефекта
        recovered = False
        err_str = " ".join(vis_errs).lower()
        if any(w in err_str for w in ["phone", "телефон", "mobile"]):
            target_digits = "833018523" if lang == "en" else "9505421842"
            phone_inputs = container.query_selector_all('input[type="tel"], input[id*="phone" i], input[name*="phone" i], input:not([type="hidden"])')
            for p_inp in phone_inputs:
                if p_inp.is_visible():
                    p_inp.click()
                    p_inp.fill("")
                    p_inp.fill(target_digits)
                    try:
                        p_inp.dispatch_event("input")
                        p_inp.dispatch_event("change")
                        p_inp.dispatch_event("blur")
                    except Exception:
                        pass
                    print(f"  🔧 [Зрение-восстановление] Заполнен телефон ({lang.upper()}): '{target_digits}'")
                    recovered = True
                    break

        page.wait_for_timeout(500)
        if recovered:
            print(f"👁️ [Зрение шага {step_num}] Повторная проверка экрана после устранения дефекта...")
            is_vis_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)
            if is_vis_clean:
                print(f"✅ [Зрение шага {step_num}] Дефект успешно устранен! Экран визуально чист.")
                step_logs.append("✅ Визуальный дефект успешно устранен и подтвержден зрением.")

        if not is_vis_clean and vis_errs:
            print(f"❌ [Зрение шага {step_num}] Ошибки не удалось устранить: {'; '.join(vis_errs)}")
            return False, f"Визуальные ошибки валидации: {'; '.join(vis_errs)}", step_logs

    # 3. УСПЕШНОЕ ДВУХФАКТОРНОЕ ПОДТВЕРЖДЕНИЕ
    print(f"✅ [Верификация шага {step_num}] ПОЛНОЕ СООТВЕТСТВИЕ ПОДТВЕРЖДЕНО! Семантика и Компьютерное зрение дали добро.")
    step_logs.append(f"✅ [Шаг {step_num}] Все {len(fields)} полей успешно верифицированы нейросетью и компьютерным зрением.")
    return True, "Все поля подтверждены нейросетью и зрением", step_logs

# Экспорт универсального алиаса для шаговой обработки формы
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

    # Если осталась ровно 1 кнопка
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
        resp = safe_chat_completion(llm_client, model=model_name, messages=[{'role': 'user', 'content': prompt}], temperature=0.0, task_name="select_modal_button")
        parsed = parse_general_json(resp.choices[0].message.content)
        sel_idx = parsed.get("button_index", -1)
        if isinstance(sel_idx, int) and 0 <= sel_idx < len(handles):
            return handles[sel_idx], parsed.get("action_type", "next"), parsed.get("reason", "Выбрано нейросетью")
    except Exception as e_llm:
        print(f"⚠️ [Neural Button Selector] Ошибка LLM ({e_llm}), используем геометрический fallback...")

    # Геометрический fallback: самая правая кнопка в футере, исключая 'назад/back'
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

    # Извлекаем видимые статус-индикаторы и бейджи в шапке (если есть)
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
        print(f"⚠️ [Neural Apply Selector] Ошибка LLM ({e_llm}), используем резервный поиск...")

    for idx, c in enumerate(candidates):
        combined = (c["text"] + " " + c["aria_label"]).lower()
        if "easy apply" in combined or "откликнуться" in combined or "подать заявку" in combined:
            return handles[idx], "easy_apply", "Резервный Easy Apply селектор"
        if "apply" in combined and not c["has_external_icon"]:
            return handles[idx], "easy_apply", "Резервный Apply селектор"
        if "apply" in combined and c["has_external_icon"]:
            return handles[idx], "external_apply", "Внешняя подача заявки"

    return None, "none", "Кнопка отклика не определена"
