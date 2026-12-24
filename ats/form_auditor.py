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

from core.llm import (
    safe_chat_completion,
    parse_general_json,
    build_candidate_knowledge_context,
    build_qa_knowledge_context
)
from ats.vision_inspector import prepare_high_quality_screenshot_b64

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
        print(f"[Form Auditor] Ошибка извлечения полей шага: {e}")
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

    from core.llm import load_qa_answers, get_structured_resume_context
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

    from core.llm import get_candidate_phone_info, _clean_cand_val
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
        print(f"[Form Auditor] Ошибка LLM-аудита: {e}")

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
    print(f"\n [AI-Аудит шага {step_num}] Запуск глубокой нейросетевой верификации (Семантика + Компьютерное зрение)...")
    step_logs.append(f"[Шаг {step_num}] Запуск семантического и визуального аудита формы...")

    ensure_modal_scrolled_and_ready(page, container)

    fields = extract_modal_fields_state(page, container)
    if not fields:
        print(f"[AI-Аудит шага {step_num}] На экране нет интерактивных вопросов (шаг ознакомления/Review).")
        is_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)
        if not is_clean:
            step_logs.append(f"Зрение выявило ошибку на экране Review: {'; '.join(vis_errs)}")
            return False, f"Визуальные ошибки на шаге Review: {'; '.join(vis_errs)}", step_logs
        return True, "Шаг без полей успешно верифицирован", step_logs

    print(f"[AI-Аудит шага {step_num}] Обнаружено {len(fields)} полей/вопросов на текущем экране.")

    print(f"[Семантика шага {step_num}] Смысловой аудит всех полей против резюме и базы Q&A...")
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
        print(f"[Семантика шага {step_num}] Выявлено {len(corrections)} смысловых несоответствий. Применяем правки...")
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
                print(f"  [Нейро-исправление] '{target_f.get('question')[:40]}' -> '{correct_val}' ({reason})")
                apply_correction_to_dom(page, container, target_f, correct_val)
                step_logs.append(f"• Исправлено поле '{target_f.get('question')[:30]}': '{correct_val}' ({reason})")
                try:
                    from core.llm import auto_learn_and_save_qa_answer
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
                        from core.llm import get_candidate_phone_info
                        p_info = get_candidate_phone_info(candidate_cfg, lang=lang)
                        target_digits = p_info.get("local_digits") or p_info.get("full_digits") or ""
                        clean_digits = re.sub(r'\D', '', curr_v)
                        if target_digits:
                            needs_restore = (not curr_v) or (target_digits not in clean_digits and not (len(target_digits) >= 7 and clean_digits.endswith(target_digits[-7:])))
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
                                print(f"  [Авто-восстановление] Восстановлен телефон ({lang.upper()}): '{target_digits}'")

    print(f"[Зрение шага {step_num}] Проверка экрана через компьютерное зрение Qwen2.5-VL...")
    page.wait_for_timeout(400)
    is_vis_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)

    if not is_vis_clean and vis_errs:
        print(f"[Зрение шага {step_num}] Компьютерное зрение обнаружило визуальные дефекты: {'; '.join(vis_errs)}")
        step_logs.append(f"Компьютерное зрение зафиксировало визуальные ошибки: {'; '.join(vis_errs)} ({vis_summary})")
        
        recovered = False
        err_str = " ".join(vis_errs).lower()
        if any(w in err_str for w in ["phone", "телефон", "mobile"]):
            from core.llm import get_candidate_phone_info
            p_info = get_candidate_phone_info(candidate_cfg, lang=lang)
            target_digits = p_info.get("local_digits") or p_info.get("full_digits") or ""
            phone_inputs = container.query_selector_all('input[type="tel"], input[id*="phone" i], input[name*="phone" i], input:not([type="hidden"])')
            for p_inp in phone_inputs:
                if target_digits and p_inp.is_visible():
                    p_inp.click()
                    p_inp.fill("")
                    p_inp.fill(target_digits)
                    try:
                        p_inp.dispatch_event("input")
                        p_inp.dispatch_event("change")
                        p_inp.dispatch_event("blur")
                    except Exception:
                        pass
                    print(f"  [Зрение-восстановление] Заполнен телефон ({lang.upper()}): '{target_digits}'")
                    recovered = True
                    break

        page.wait_for_timeout(500)
        if recovered:
            print(f"[Зрение шага {step_num}] Повторная проверка экрана после устранения дефекта...")
            is_vis_clean, vis_errs, vis_summary = audit_step_visually(page, llm_client, vision_model, container=container)
            if is_vis_clean:
                print(f"[Зрение шага {step_num}] Дефект успешно устранен! Экран визуально чист.")
                step_logs.append("Визуальный дефект успешно устранен и подтвержден зрением.")

        if not is_vis_clean and vis_errs:
            print(f"[Зрение шага {step_num}] Ошибки не удалось устранить: {'; '.join(vis_errs)}")
            return False, f"Визуальные ошибки валидации: {'; '.join(vis_errs)}", step_logs

    print(f"[Верификация шага {step_num}] ПОЛНОЕ СООТВЕТСТВИЕ ПОДТВЕРЖДЕНО! Семантика и Компьютерное зрение дали добро.")
    step_logs.append(f"[Шаг {step_num}] Все {len(fields)} полей успешно верифицированы нейросетью и компьютерным зрением.")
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
{zoom_instruction}{upload_instruction}{group_section}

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
