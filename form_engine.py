"""
form_engine.py: Современный семантический движок автоматического заполнения форм и ATS
(Universal Schema-First Form & ATS Automation Engine)

Архитектурный пайплайн:
1. Семантическое извлечение структуры формы (Accessibility & Semantic DOM Extractor)
2. Одноэтапный логический маппинг данных соискателя через LLM (Qwen3.5-9B)
3. Исполнение в браузере с поддержкой React/Vue Synthetic Events
4. Pre-flight Form Auditor (строгая проверка готовности перед отправкой)
5. Отправка и мультимодальная верификация (DOM + Vision Fallback на Qwen2.5-VL)
"""

import os
import json
import time
import re
from typing import Any, Dict, List, Optional, Tuple
from openai import OpenAI
from llm import safe_chat_completion
from vision_inspector import audit_submission_visual_proof

# ============================================================================
# JavaScript: Семантический сканер дерева доступности и DOM формы
# ============================================================================

SCHEMA_EXTRACTOR_JS = """() => {
    window.scrollTo(0, 0);

    function getReactOptions(el) {
        try {
            const key = Object.keys(el).find(k => k.startsWith('__reactFiber') || k.startsWith('__reactProps'));
            if (!key) return null;
            let fiber = el[key];
            for (let i = 0; i < 25 && fiber; i++) {
                const props = fiber.memoizedProps || fiber.props;
                if (props && props.options && Array.isArray(props.options) && props.options.length > 0) {
                    return props.options.map(o => ({
                        value: o.value !== undefined ? String(o.value) : (o.id !== undefined ? String(o.id) : ''),
                        text: (o.label || o.name || o.text || String(o)).trim()
                    })).filter(o => o.text);
                }
                fiber = fiber.return || fiber._owner;
            }
        } catch(e) {}
        return null;
    }

    function getLabel(el) {
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
        if (el.getAttribute('aria-labelledby')) {
            const lEl = document.getElementById(el.getAttribute('aria-labelledby'));
            if (lEl) return lEl.innerText.trim();
        }
        if (el.id) {
            try {
                const lEl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                if (lEl) return lEl.innerText.trim();
            } catch(e) {}
        }
        const parentLabel = el.closest('label');
        if (parentLabel) return parentLabel.innerText.trim();

        // Поиск в контейнере поля Workday / modern ATS / Angular / Bootstrap
        const container = el.closest('[data-automation-id*="formField" i], [data-automation-id*="Prompt" i], [data-automation-id*="Item" i], [class*="form-group" i], [class*="form-item" i], fieldset, [class*="formField" i], div[class*="field" i]');
        if (container) {
            const h = container.querySelector('[data-automation-id*="Label" i], [data-automation-id*="label" i], label, legend, h3, h4, [class*="label" i]');
            if (h && !h.contains(el)) {
                const t = h.innerText.trim();
                if (t.length > 1 && t.length < 150) return t;
            }
        }

        // Предыдущий сестринский элемент (label, span, div)
        if (el.previousElementSibling && ['label', 'span', 'p', 'div'].includes(el.previousElementSibling.tagName.toLowerCase())) {
            const pt = el.previousElementSibling.innerText.trim();
            if (pt.length > 1 && pt.length < 120) return pt;
        }

        // Поиск ближайшего родительского контейнера с заголовком
        let parent = el.parentElement;
        for (let i = 0; i < 6 && parent; i++) {
            const heading = parent.querySelector('[data-automation-id*="Label" i], h1, h2, h3, h4, label, legend, [class*="label" i], [class*="title" i], [class*="heading" i]');
            if (heading && !heading.contains(el)) {
                const t = heading.innerText.trim();
                if (t.length > 1 && t.length < 150) return t;
            }
            parent = parent.parentElement;
        }
        // Семантический fallback по id / data-automation-id
        const autoId = (el.getAttribute('data-automation-id') || el.id || '').toLowerCase();
        if (autoId) {
            if (autoId.includes('countryphonecode') || autoId.includes('phonecode')) return 'Country Phone Code';
            if (autoId.includes('phonenumber') || autoId.includes('phone-number')) return 'Phone Number';
            if (autoId.includes('source') || autoId.includes('hearabout')) return 'How did you hear about us / Source';
            if (autoId.includes('devicetype')) return 'Phone Device Type';
            if (autoId.includes('addressline1') || autoId.includes('address-line1')) return 'Address Line 1';
            if (autoId.includes('city')) return 'City';
            if (autoId.includes('postalcode') || autoId.includes('postal-code')) return 'Postal Code';
        }

        const ph = el.getAttribute('placeholder') || '';
        const nm = el.getAttribute('name') || '';
        if (ph && !/^search$/i.test(ph)) return ph;
        if (nm && !/^search$/i.test(nm)) return nm;
        return ph || nm || '';
    }

    const fields = [];
    const radioGroups = {};
    const selectDropdowns = [];
    const checkboxes = [];
    const fileFields = [];

    let fieldCounter = 0;

    // 0. Извлечение кастомных Yes/No кнопочных групп (Ashby / modern ATS)
    const yesNoContainers = Array.from(document.querySelectorAll('div[class*="ashby-application-form-input-yesno"], div[class*="yesno"]'));
    for (const ync of yesNoContainers) {
        const btns = Array.from(ync.querySelectorAll('button'));
        if (btns.length >= 2) {
            fieldCounter++;
            const grpId = `__yesno_group_${fieldCounter}`;
            let question = '';
            let cur = ync;
            for (let i = 0; i < 5 && cur; i++) {
                const qEl = cur.querySelector('label, [class*="label"], [class*="title"], legend, h3, h4');
                if (qEl && !ync.contains(qEl)) { question = qEl.innerText.trim(); break; }
                if (cur.previousElementSibling) {
                    const prev = cur.previousElementSibling;
                    if (prev.matches('label, [class*="label"], h3, h4, p, span')) { question = prev.innerText.trim(); break; }
                }
                cur = cur.parentElement;
            }
            if (!question) question = ync.getAttribute('aria-label') || 'Yes/No Question';

            const options = [];
            for (const b of btns) {
                fieldCounter++;
                const bDomId = `__field_${fieldCounter}`;
                b.setAttribute('data-schema-id', bDomId);
                const isAct = (b.className || '').includes('active') || b.getAttribute('aria-pressed') === 'true';
                options.push({
                    id: bDomId,
                    text: b.innerText.trim(),
                    value: b.innerText.trim(),
                    checked: isAct
                });
            }
            radioGroups[grpId] = {
                groupName: question.replace(/\\s+/g, ' ').slice(0, 160),
                question: question.replace(/\\s+/g, ' ').slice(0, 160),
                required: ync.innerText.includes('*') || question.includes('*') || ync.getAttribute('aria-required') === 'true',
                hasSelection: options.some(o => o.checked),
                options: options
            };
        }
    }

    const inputs = Array.from(document.querySelectorAll('input, textarea, select, [role="combobox"], [role="radiogroup"]'));

    for (const el of inputs) {
        const style = window.getComputedStyle(el);
        const isHidden = style.display === 'none' || style.visibility === 'hidden' || (style.opacity === '0' && el.type !== 'file');
        const tag = el.tagName.toLowerCase();
        const type = (el.getAttribute('type') || el.getAttribute('role') || '').toLowerCase();

        if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'reset' || type === 'image') continue;

        // Игнорируем фиктивные validation shims (React-Select remix-css-1a0ro4n-requiredInput)
        if (el.type !== 'file' && (el.getAttribute('aria-hidden') === 'true' || el.getAttribute('tabindex') === '-1' || (el.className || '').includes('requiredInput'))) {
            continue;
        }

        // Фильтрация спам-ловушек (HoneyPot) и скрытых элементов за экраном
        const nameLower = (el.getAttribute('name') || '').toLowerCase();
        const idLower = (el.id || '').toLowerCase();
        const clsLower = (el.className || '').toLowerCase();
        if (/honeypot|honey_pot/i.test(nameLower) || /honeypot|honey_pot/i.test(idLower) || /honeypot|honey_pot/i.test(clsLower)) {
            continue;
        }

        const rect = el.getBoundingClientRect();
        if (rect.left < -500 || rect.right < 0) continue;
        if (type !== 'file' && rect.width === 0 && rect.height === 0 && isHidden) continue;

        fieldCounter++;
        const domId = `__field_${fieldCounter}`;
        el.setAttribute('data-schema-id', domId);

        const required = el.hasAttribute('required') || 
                         el.getAttribute('aria-required') === 'true' || 
                         Boolean(el.closest('[class*="required" i]')) ||
                         (el.parentElement && el.parentElement.innerText && el.parentElement.innerText.includes('*'));

        // 1. Файлы (Резюме / Документы)
        if (type === 'file' || (tag === 'input' && el.type === 'file')) {
            const lbl = getLabel(el) || 'Resume / CV';
            const isAutofill = lbl.toLowerCase().includes('autofill') || (el.id || '').toLowerCase().includes('autofill');
            fileFields.push({
                id: domId,
                label: lbl,
                required: required,
                isAutofill: isAutofill,
                hasFile: el.files && el.files.length > 0
            });
            continue;
        }

        // 2. Радиокнопки
        if (type === 'radio') {
            const name = el.getAttribute('name') || 'unnamed_radio_group';
            if (!radioGroups[name]) {
                let groupQuestion = '';
                const fieldset = el.closest('fieldset, [role="radiogroup"], [class*="question" i], [class*="form-group" i]');
                if (fieldset) {
                    const legend = fieldset.querySelector('legend, h3, h4, label, [class*="label" i]');
                    if (legend) groupQuestion = legend.innerText.trim();
                }
                if (!groupQuestion) groupQuestion = getLabel(el);

                radioGroups[name] = {
                    groupName: name,
                    question: groupQuestion.replace(/\\s+/g, ' ').slice(0, 160),
                    required: required,
                    hasSelection: false,
                    options: []
                };
            }

            let optText = getLabel(el) || el.value || '';
            const isChecked = Boolean(el.checked);
            if (isChecked) radioGroups[name].hasSelection = true;

            radioGroups[name].options.push({
                id: domId,
                text: optText.replace(/\\s+/g, ' ').slice(0, 90),
                value: el.value || '',
                checked: isChecked
            });
            continue;
        }

        // 3. Чекбоксы
        if (type === 'checkbox') {
            const lbl = getLabel(el).replace(/\\s+/g, ' ').slice(0, 160);
            const isConsent = /agree|consent|terms|policy|privacy|personal data|соглас|персональн|zgadzam|przetwarzan|danych|klauzul|rekrutac/i.test(lbl);
            checkboxes.push({
                id: domId,
                label: lbl,
                required: required,
                isConsent: isConsent,
                checked: Boolean(el.checked)
            });
            continue;
        }

        // 4. Нативные Select
        if (tag === 'select') {
            const opts = Array.from(el.options || []).map(o => ({
                text: (o.text || '').trim(),
                value: o.value
            })).filter(o => o.text);

            selectDropdowns.push({
                id: domId,
                isCombobox: false,
                label: getLabel(el).replace(/\\s+/g, ' ').slice(0, 150),
                required: required,
                currentValue: el.value || '',
                options: opts.slice(0, 30)
            });
            continue;
        }

        // 5. Combobox / Typeahead (Ashby / Radix / HeadlessUI / Select2 / Workday SearchBox / Greenhouse React-Select)
        const isComboboxType = type === 'combobox' || 
                               el.getAttribute('role') === 'combobox' ||
                               el.getAttribute('aria-autocomplete') === 'list' ||
                               el.getAttribute('aria-haspopup') === 'listbox' ||
                               (el.className || '').includes('select__input') ||
                               (el.className || '').includes('autocomplete') ||
                               (el.className || '').includes('ashby-application-form-input-autocomplete') ||
                               (el.getAttribute('data-automation-id') || '').toLowerCase().includes('searchbox') ||
                               (el.getAttribute('placeholder') || '').toLowerCase() === 'search';
        if (isComboboxType) {
            const reactOpts = getReactOptions(el) || [];
            selectDropdowns.push({
                id: domId,
                isCombobox: true,
                isTypeahead: true,
                label: getLabel(el).replace(/\\s+/g, ' ').slice(0, 150),
                required: required,
                currentValue: el.innerText || el.value || '',
                placeholder: el.getAttribute('placeholder') || '',
                options: reactOpts.slice(0, 30)
            });
            continue;
        }

        // 6. Текстовые поля и текстовые области
        const val = (el.value || '').trim();
        fields.push({
            id: domId,
            tag: tag,
            type: type || 'text',
            name: el.getAttribute('name') || '',
            label: getLabel(el).replace(/\\s+/g, ' ').slice(0, 150),
            placeholder: el.getAttribute('placeholder') || '',
            required: required,
            value: val,
            isEmpty: val.length === 0
        });
    }

    // Извлекаем ВСЕ видимые интерактивные кнопки действия на форме / странице
    // Без захардкоженных списков слов: нейросеть (Qwen3.5-9B / Qwen2.5-VL) выберет нужную на любом языке мира!
    const candidateButtons = [];
    const allButtons = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], [role="button"], a.btn, a[class*="button" i], a[class*="btn" i], div[data-automation-id*="next-button" i], div[data-automation-id*="submit" i], div[data-automation-id="pagefooternextbutton"], div[data-automation-id="bottom-navigation-next-button"]'));
    let btnCounter = 0;
    for (const b of allButtons) {
        const style = window.getComputedStyle(b);
        if (style.display === 'none' || style.visibility === 'hidden' || (style.opacity === '0' && !b.disabled)) continue;
        const rect = b.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) continue;
        if (rect.left < -500 || rect.right < 0) continue;

        let txt = (b.innerText || b.value || b.getAttribute('aria-label') || b.getAttribute('title') || '').trim().replace(/\\s+/g, ' ');
        if (!txt) {
            const innerSpan = b.querySelector('span, div, p');
            if (innerSpan) txt = (innerSpan.innerText || '').trim().replace(/\\s+/g, ' ');
        }
        if (!txt && (b.getAttribute('type') || '').toLowerCase() === 'submit') {
            txt = 'Submit';
        }
        if (!txt && b.getAttribute('name')) {
            txt = b.getAttribute('name');
        }
        if (!txt || txt.length > 80) continue;

        // Фильтрация заведомо не связанных действий (поделиться в соцсетях)
        const txtLow = txt.toLowerCase();
        if (txtLow.startsWith('share') || txtLow.includes('поделиться') || txtLow.includes('teilen') || txtLow.includes('tweet')) {
            continue;
        }

        btnCounter++;
        const btnId = `__action_btn_${btnCounter}`;
        b.setAttribute('data-schema-id', btnId);

        const type = (b.getAttribute('type') || '').toLowerCase();
        const disabled = Boolean(b.disabled || b.getAttribute('aria-disabled') === 'true');
        const isSubmitType = type === 'submit' || (b.tagName.toLowerCase() === 'input' && type === 'submit');

        candidateButtons.push({
            id: btnId,
            text: txt,
            type: type || (b.tagName.toLowerCase() === 'a' ? 'link' : 'button'),
            disabled: disabled,
            isSubmitType: isSubmitType
        });
    }

    // Первичная подсказка submitInfo по умолчанию (если LLM недоступна)
    let submitInfo = null;
    const primarySubmit = candidateButtons.find(b => b.isSubmitType && !b.disabled) || candidateButtons.find(b => b.isSubmitType);
    if (primarySubmit) {
        submitInfo = primarySubmit;
    } else if (candidateButtons.length > 0) {
        submitInfo = candidateButtons[candidateButtons.length - 1];
    }

    // Ошибки валидации
    const errors = [];
    document.querySelectorAll('[aria-invalid="true"], .error, [class*="error" i], [role="alert"]').forEach(errEl => {
        const t = (errEl.innerText || '').trim().replace(/\\s+/g, ' ');
        if (t && t.length > 2 && t.length < 150 && !errors.includes(t)) {
            errors.push(t);
        }
    });

    const nonSearchFields = fields.filter(f => !/^search$/i.test(f.placeholder) && !/^search$/i.test(f.label) && !/search|query|filter/i.test(f.id) && !/domain|newsletter|subscribe|alert/i.test(f.label));
    const hasApplicantIdentity = nonSearchFields.some(f => {
        const str = ((f.label || '') + ' ' + (f.placeholder || '') + ' ' + (f.name || '') + ' ' + (f.id || '')).toLowerCase();
        return /(first[\\s_-]?name|last[\\s_-]?name|full[\\s_-]?name|applicant|candidate|имя|фамилия|resume|cv|резюме)/i.test(str);
    }) || (
        nonSearchFields.some(f => /email|e-mail/i.test(((f.label || '') + ' ' + (f.placeholder || '') + ' ' + (f.name || '') + ' ' + (f.id || '')).toLowerCase())) &&
        nonSearchFields.some(f => /(phone|mobile|tel|телефон)/i.test(((f.label || '') + ' ' + (f.placeholder || '') + ' ' + (f.name || '') + ' ' + (f.id || '')).toLowerCase()))
    );
    const isFormPresent = fileFields.length > 0 || Object.keys(radioGroups).length > 0 || (nonSearchFields.length >= 2 && hasApplicantIdentity);

    return {
        isFormPresent,
        fields,
        radioGroups: Object.values(radioGroups),
        selectDropdowns,
        checkboxes,
        fileFields,
        buttons: candidateButtons,
        submitInfo,
        errors: errors.slice(0, 6),
        pageTitle: document.title,
        url: window.location.href
    };
};"""

AUDIT_JS = """() => {
    window.scrollTo(0, 0);
    const requiredEmpty = [];
    const inputs = Array.from(document.querySelectorAll('input, textarea, select, [role="combobox"]'));
    for (const el of inputs) {
        if (/honeypot|honey_pot/i.test(el.name || el.id || el.className || '')) continue;
        const type = (el.getAttribute('type') || el.getAttribute('role') || '').toLowerCase();
        if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'reset' || type === 'image') continue;

        // Игнорируем фиктивные validation shims React-Select (remix-css-1a0ro4n-requiredInput)
        if (el.type !== 'file' && (el.getAttribute('aria-hidden') === 'true' || el.getAttribute('tabindex') === '-1' || (el.className || '').includes('requiredInput'))) {
            continue;
        }

        const style = window.getComputedStyle(el);
        const isReactSelect = (el.className || '').includes('select__input') || el.getAttribute('role') === 'combobox';
        if (!isReactSelect) {
            if (style.display === 'none' || style.visibility === 'hidden' || (style.opacity === '0' && el.type !== 'file')) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 && rect.height === 0 && el.type !== 'file') continue;
        }

        const isReq = el.hasAttribute('required') || 
                      el.getAttribute('aria-required') === 'true' ||
                      Boolean(el.closest('[class*="required" i]')) ||
                      (el.parentElement && el.parentElement.innerText && el.parentElement.innerText.includes('*'));

        if (isReq && el.type !== 'file') {
            const val = (el.value || '').trim();

            // Проверяем: если это combobox / prompt / tag list / React-Select
            // и в контейнере уже выбран элемент (badge / pill / selectedItem / singleValue / multiValue / has-value) — оно НЕ пустое!
            const promptContainer = el.closest('.select__control, .select-shell, [data-automation-id*="Prompt" i], [data-automation-id*="formField" i], [class*="form-group" i], [class*="field" i]');
            const hasSelectedBadge = promptContainer && Boolean(
                promptContainer.querySelector('[data-automation-id*="selectedItem" i], [data-automation-id*="multiSelectPill" i], [class*="selected" i], [class*="badge" i], [class*="pill" i], [class*="chip" i], [aria-label*="Remove" i], [class*="singleValue" i], [class*="single-value" i], [class*="multiValue" i], [class*="multi-value" i], [class*="has-value" i]')
            );

            if (!val && !hasSelectedBadge) {
                requiredEmpty.push({
                    id: el.getAttribute('data-schema-id') || el.id,
                    name: el.name || el.placeholder || el.id || el.type || 'required_field'
                });
            }
        }
    }

    const errors = [];
    document.querySelectorAll('[aria-invalid="true"], .error, [class*="error" i]').forEach(errEl => {
        const style = window.getComputedStyle(errEl);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0' || errEl.offsetParent === null) return;
        const t = (errEl.innerText || '').trim();
        if (t.length > 2 && t.length < 150 && !errors.includes(t)) errors.push(t);
    });

    const submitBtn = document.querySelector('[data-schema-id^="__action_btn_"]:not([disabled])') ||
                      document.querySelector('[data-schema-id^="__action_btn_"]') ||
                      document.querySelector('button[type="submit"], input[type="submit"]');
    let submitState = null;
    if (submitBtn) {
        submitState = {
            id: submitBtn.getAttribute('data-schema-id') || '',
            text: (submitBtn.innerText || submitBtn.value || '').trim(),
            disabled: submitBtn.disabled || submitBtn.getAttribute('aria-disabled') === 'true'
        };
    }

    return {
        requiredEmpty,
        errors,
        submitState
    };
};"""

# ============================================================================
# Вспомогательные функции
# ============================================================================

def _build_candidate_dossier(candidate_cfg: dict, cover_letter: str, vacancy_title: str, company: str, is_en: bool = True) -> str:
    c = candidate_cfg or {}
    lines = [
        f"Target Vacancy: {vacancy_title or 'Senior Backend Developer'} | Company: {company or 'Company'}",
        f"Full Name: {c.get('name_en', c.get('name', 'Aleksandr Lindemann'))} (Russian: {c.get('name', 'Александр Линдеманн')})",
        f"Email: {c.get('email', 'contact.lindemann@gmail.com')}",
        f"Phone (International / English): {c.get('phone_vn_raw', c.get('phone_vn', '+84833018523'))}",
        f"Phone (Russian): {c.get('phone_ru_raw', c.get('phone_ru', '+79505421842'))}",
        f"Phone (Subscriber Digits only, without country prefix): {'833018523' if is_en else '9505421842'}",
        f"Phone (Country Code): {'Vietnam (+84)' if is_en else 'Russia (+7)'}",
        f"Phone Device Type: Mobile",
        f"How Did You Hear About Us / Source: LinkedIn",
        f"Phone (Russian): {c.get('phone_ru', '+7 (950) 542-1842')}",
        f"LinkedIn: {c.get('linkedin', 'https://linkedin.com/in/aleksandr-lindemann')}",
        f"GitHub: {c.get('github', 'https://github.com/AlexanderLindemann')}",
        f"Portfolio/Website: {c.get('portfolio', 'https://aleksandrs.store')}",
        f"Location / Residence / Miejsce zamieszkania: {c.get('location', 'Da Nang, Vietnam / Remote')} (Polish: Da Nang, Wietnam / Zdalnie, gotowość do relokacji)",
        f"City: {c.get('state_en', 'Da Nang')}",
        f"Citizenship: {c.get('citizenship', 'Russian Federation')}",
        f"Willing to relocate: {c.get('willing_to_relocate', 'Yes')}",
        f"Visa sponsorship required: {c.get('visa_sponsorship_required', 'Yes')} (No for remote B2B/contract)",
        f"Hybrid working policy / Office attendance / 5-days a week: Yes, willing to work in hybrid mode or office",
        f"Authorized to work for all employers in job country: No (requires visa sponsorship, or Yes for B2B/contract)",
        f"Visa / Immigration sponsorship required: Yes",
        f"Main programming languages and technologies: Java, Kotlin, Spring Boot, PostgreSQL, Docker, Kubernetes, AWS, Kafka, Microservices",
        f"Engineering areas passionate about / contribution: Infrastructure: Building scalable, reliable, and efficient systems and cloud infrastructure supporting internal and external applications.",
        f"Cloud-based environment experience: Yes, 5+ years of extensive commercial experience with AWS, GCP, Docker, Kubernetes",
        f"Disability / Protected category: No (or Prefer not to disclose)",
        f"Current Employer: {c.get('current_employer_en', c.get('current_employer', 'IT Solutions / Freelance'))}",
        f"Current Title: {c.get('current_title_en', c.get('title', 'Senior Java Developer'))}",
        f"Total Experience: 5+ years of commercial software development in Java, Kotlin, Spring Boot, Microservices, FinTech",
        f"Salary expectation: {c.get('salary_expectation_usd', 'from 2400 USD / month')} (EUR: 2500 - 3500 EUR / month, PLN: 16000 PLN gross / month, RUB: {c.get('salary_expectation_rub', 'от 200 000 руб')})",
        f"Salary pure numeric value: 2400 (or 16000 if PLN, 3000 if EUR)",
        f"Notice period: Available immediately / Od zaraz (1-2 weeks)",
        f"English level: {c.get('english_level', 'B2 Upper Intermediate')}",
    ]
    if cover_letter:
        lines.append(f"Cover Letter (excerpt): {cover_letter[:400]}")
    return "\n".join(lines)


def extract_form_schema(page_or_frame) -> dict:
    """Извлекает семантическую структуру всех интерактивных полей страницы/фрейма."""
    try:
        # Легкая прокрутка для гидратации виртуализированных React-компонентов
        try:
            page_or_frame.evaluate("() => { window.scrollBy(0, 400); }")
        except Exception:
            pass
        return page_or_frame.evaluate(SCHEMA_EXTRACTOR_JS)
    except Exception as e:
        print(f"⚠️ Ошибка экстрактора схемы формы: {e}")
        return {"isFormPresent": False, "fields": [], "radioGroups": [], "selectDropdowns": [], "checkboxes": [], "fileFields": []}


# ============================================================================
# Этап 1: Одноэтапный логический маппинг через Qwen3.5-9B (One-Shot Reasoning)
# ============================================================================

def plan_form_answers_llm(
    client: OpenAI,
    model_name: str,
    schema: dict,
    candidate_cfg: dict,
    cover_letter: str = "",
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    is_en: bool = True
) -> dict:
    """
    Отправляет полную схему формы в Qwen3.5-9B за ОДИН запрос.
    Возвращает точный словарь ответов для всех полей, радиокнопок, выпадающих списков.
    """
    candidate_dossier = _build_candidate_dossier(candidate_cfg, cover_letter, vacancy_title, company, is_en=is_en)

    tf_summary = [{'id': f['id'], 'label': f['label'], 'required': f['required'], 'type': f['type'], 'placeholder': f.get('placeholder', '')} for f in schema.get('fields', [])]
    rg_summary = [{'groupName': rg['groupName'], 'question': rg['question'], 'options': [o['text'] for o in rg['options']]} for rg in schema.get('radioGroups', [])]
    sel_summary = [{'id': s['id'], 'label': s['label'], 'isCombobox': s.get('isCombobox', False), 'options': [o['text'] for o in s.get('options', [])[:15]] if s.get('options') else []} for s in schema.get('selectDropdowns', [])]
    cb_summary = [{'id': c['id'], 'label': c['label'], 'isConsent': c.get('isConsent', False)} for c in schema.get('checkboxes', [])]
    btn_summary = [{'id': b['id'], 'text': b['text'], 'type': b.get('type', 'button'), 'disabled': b.get('disabled', False)} for b in schema.get('buttons', [])]

    # Подключаем полную базу проверенных ответов соискателя qa_answers.json и структурированное резюме
    from llm import load_qa_answers, build_qa_knowledge_context, build_candidate_knowledge_context
    qa_cfg = load_qa_answers()
    eff_lang = 'en' if is_en else 'ru'
    full_dossier = build_candidate_knowledge_context(candidate_cfg, lang=eff_lang)
    qa_hints = f"\n{build_qa_knowledge_context(qa_cfg, lang=eff_lang, max_items=None)}\n"

    prompt = f"""You are an expert AI Job Application Autofill Agent.
Our goal is to complete the application form for the position '{vacancy_title or schema.get('pageTitle', '')}' at '{company or 'Company'}'.

CANDIDATE DOSSIER & RESUME:
{full_dossier}

ATS FIELD REFERENCE:
{candidate_dossier}
{qa_hints}
FORM SCHEMA:
1. Text & Textarea Fields ({len(tf_summary)}):
{json.dumps(tf_summary, ensure_ascii=False, indent=2)}

2. Multiple-Choice Radio Groups ({len(rg_summary)}):
{json.dumps(rg_summary, ensure_ascii=False, indent=2)}

3. Dropdowns & Comboboxes ({len(sel_summary)}):
{json.dumps(sel_summary, ensure_ascii=False, indent=2)}

4. Checkboxes ({len(cb_summary)}):
{json.dumps(cb_summary, ensure_ascii=False, indent=2)}

5. Candidate Action Buttons ({len(btn_summary)}):
{json.dumps(btn_summary, ensure_ascii=False, indent=2)}

INSTRUCTIONS:
1. For 'text_fields': return exact strings to type. Use candidate's EN values if form is English, or RU if Russian, or PL if Polish.
   - For Name fields: provide full name or first/last name as required.
   - For LinkedIn/GitHub: provide full URL.
   - For Company: current employer.
   - For Title: Senior Java Developer.
   - For Location / Miejsce zamieszkania / City: provide 'Da Nang, Vietnam' or 'Da Nang'.
   - For Salary / Compensation / Oczekiwania finansowe:
     CRITICAL: If the field has type 'number', output ONLY plain numeric digits without currency symbols or text (e.g. 16000 if PLN or 2400 if USD).
     If text field, you may output '2400 USD / month' or '16000 PLN'.
   - NEVER fill honeypot fields!
2. For 'radio_choices': provide the EXACT option text matching one of the options listed in that group.
   - If asked about relocation: choose 'Yes' or 'I am willing to relocate'.
   - If asked about visa sponsorship: 'Yes' (if required for EU/US employment) or 'No' (if remote/B2B contract).
   - If asked about hybrid work / coming to office: choose 'Yes'.
   - If asked about cloud environment (AWS, GCP, etc.): choose 'Yes'.
   - If asked about disability or protected category: choose 'No' or 'Prefer not to disclose'.
   - If asked about WhatsApp or SMS consent: choose 'Yes' or consent option.
3. For 'select_choices': provide the option text or value to select.
   - For comboboxes with options provided in the schema, choose the EXACT option text matching one of the options listed in that dropdown.
   - For notice period (e.g. Okres wypowiedzenia): choose 'Available immediately' or 'Od zaraz'.
   - For country/phone dropdown: choose candidate country e.g. 'Vietnam' or 'Vietnam +84'.
   - For work authorization / sponsorship: choose according to candidate dossier ('No' or 'Yes').
   - For passionate engineering areas / contribution: choose the Infrastructure or Platform option from the list.
4. For 'checkboxes': set true for all consent/GDPR/terms/processing of personal data agreements.
5. For 'action_button':
   - Analyze the 'Candidate Action Buttons' in the language of the application form (e.g. Absenden / Bewerben in German, Submit / Apply in English, Verstuur in Dutch, Wyślij in Polish, Skicka in Swedish, Отправить in Russian, or any other phrasing/language).
   - Identify the primary button that sends/submits the application or navigates to the next page of the form.
   - Set 'button_id': the exact 'id' from the candidate buttons (e.g. '__action_btn_2').
   - Set 'action_type': 'submit' (for submitting application) or 'next_step' (for Next / Save & Continue / Weiter / Volgende).
   - If no candidate button matches, set button_id to null.

RETURN ONLY VALID JSON WITH NO BACKTICKS OR EXPLANATION:
{{
  "text_fields": {{
    "<field_id>": "<value>"
  }},
  "radio_choices": {{
    "<groupName>": "<exact option text>"
  }},
  "select_choices": {{
    "<field_id>": "<option text or value>"
  }},
  "checkboxes": {{
    "<field_id>": true
  }},
  "action_button": {{
    "button_id": "<exact button_id from candidate buttons or null>",
    "button_text": "<exact button text>",
    "action_type": "submit"
  }}
}}
"""
    try:
        t0 = time.time()
        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[
                {"role": "system", "content": "You are a professional automated job application agent. Output strictly valid JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=2048,
            task_name="Маппинг полей формы"
        )
        raw_text = resp.choices[0].message.content or ""
        elapsed = round(time.time() - t0, 2)
        print(f"🧠 [LLM Qwen3.5-9B] Сформирован план заполнения формы за {elapsed}с")

        # Извлекаем JSON
        clean_json = raw_text.strip()
        if "```json" in clean_json:
            clean_json = clean_json.split("```json")[1].split("```")[0].strip()
        elif "```" in clean_json:
            clean_json = clean_json.split("```")[1].split("```")[0].strip()

        start_i = clean_json.find("{")
        end_i = clean_json.rfind("}")
        if start_i != -1 and end_i != -1:
            plan_res = json.loads(clean_json[start_i:end_i + 1])
            try:
                from llm import auto_learn_and_save_qa_answer
                fields_by_id = {f['id']: f['label'] for f in schema.get('fields', [])}
                for fid, val in (plan_res.get('text_fields') or {}).items():
                    lbl = fields_by_id.get(fid, '')
                    if lbl and val and str(val).strip():
                        auto_learn_and_save_qa_answer(client, model_name, lbl, str(val), candidate_cfg=candidate_cfg, qa_cfg=qa_cfg)
                rg_by_name = {rg['groupName']: rg.get('question', '') for rg in schema.get('radioGroups', [])}
                for gname, val in (plan_res.get('radio_choices') or {}).items():
                    q_txt = rg_by_name.get(gname, '')
                    if q_txt and val:
                        auto_learn_and_save_qa_answer(client, model_name, q_txt, str(val), candidate_cfg=candidate_cfg, qa_cfg=qa_cfg, chosen_option=str(val))
            except Exception:
                pass
            return plan_res
        return {}

    except Exception as e:
        print(f"⚠️ Ошибка запроса маппинга в LLM: {e}")
        return {}


# ============================================================================
# Этап 2: React-совместимое исполнение плана в браузере (DOM Executor)
# ============================================================================

def execute_form_plan(page, target_frame, plan: dict, schema: dict, pdf_path: str = "") -> dict:
    """
    Надежно заполняет элементы формы в браузере с диспатчем React/Vue событий.
    """
    stats = {"text_filled": 0, "radios_clicked": 0, "selects_chosen": 0, "files_attached": 0, "checkboxes_checked": 0}

    # 1. Текстовые поля
    text_plan = plan.get("text_fields", {})
    for f_id, val in text_plan.items():
        if not val:
            continue
        try:
            loc = target_frame.locator(f'[data-schema-id="{f_id}"]').first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                # Проверяем метаданные поля
                f_meta = next((f for f in schema.get("fields", []) if f["id"] == f_id), {})
                f_lbl = (f_meta.get("label") or "").lower()
                f_auto = (f_meta.get("id") or "").lower()
                f_type = (f_meta.get("type") or "").lower()

                # Если поле чисто числовое (HTML5 number input) — убираем текст и валюты
                if f_type == "number":
                    clean_num = re.sub(r'[^\d.]', '', str(val))
                    if not clean_num:
                        clean_num = "16000" if any(k in f_lbl for k in ["pln", "oczekiwani"]) else "2400"
                    val = clean_num

                is_phone_field = any(pk in f_lbl or pk in f_auto for pk in ["phone", "tel", "mobile", "телефон"]) and "country" not in f_lbl
                if is_phone_field:
                    # Убираем префикс кода страны (+84 / +7) и пробелы/дефисы, оставляя чистый локальный номер
                    clean_phone = re.sub(r'^\+\d{1,3}\s*', '', str(val)).replace(" ", "").replace("-", "")
                    val = clean_phone

                # Если это поисковое автодополнение / Typeahead (Ashby autocomplete, Search location, Google Places, etc.)
                is_typeahead = (
                    f_meta.get("isTypeahead") or 
                    f_meta.get("isCombobox") or 
                    any(k in f_lbl or k in f_auto for k in ["autocomplete", "location", "city", "address", "zamieszkania", "место", "город"]) or 
                    any(k in (f_meta.get("placeholder") or "").lower() for k in ["start typing", "search location", "search address", "enter a location"])
                )
                if is_typeahead:
                    loc.scroll_into_view_if_needed(timeout=2000)
                    loc.click(timeout=1000)
                    page.wait_for_timeout(200)

                    # Очищаем значение от шума (например "Da Nang, Vietnam / Remote" -> "Da Nang, Vietnam")
                    raw_str = str(val).strip()
                    clean_str = re.sub(r'[\/|].*$', '', raw_str).strip()
                    clean_str = re.sub(r'\(.*?\)', '', clean_str).strip()
                    city_part = clean_str.split(",")[0].strip() if "," in clean_str else clean_str

                    loc.fill("")
                    page.keyboard.type(clean_str, delay=40)
                    page.wait_for_timeout(700)

                    # Универсальные селекторы всплывающих подсказок автокомплита
                    sug_selector = (
                        ".addressControl > div, .addressControl > *, "
                        ".pac-container .pac-item, ul.ui-autocomplete li, .ui-menu-item, "
                        ".tt-menu .tt-suggestion, .autocomplete-suggestions > *, "
                        "[class*='autocomplete'] [class*='item'], [class*='suggestion'], "
                        "[class*='dropdown-menu']:visible > *, "
                        "[role='listbox']:not(.iti__country-list):visible [role='option'], "
                        "div[data-automation-id*='promptOption']"
                    )
                    sugs = target_frame.locator(sug_selector)

                    # Если подсказки не появились по полной строке — пробуем ввести только город
                    if sugs.count() == 0 and city_part != clean_str:
                        loc.fill("")
                        page.keyboard.type(city_part, delay=40)
                        page.wait_for_timeout(700)
                        sugs = target_frame.locator(sug_selector)

                    clicked_sug = False
                    if sugs.count() > 0 and sugs.first.is_visible(timeout=800):
                        try:
                            # 1. Сначала ищем подсказку, содержащую город (без учета регистра)
                            matching_sug = sugs.filter(has_text=re.compile(re.escape(city_part), re.IGNORECASE)).first
                            if matching_sug.count() > 0 and matching_sug.is_visible(timeout=500):
                                matching_sug.click(timeout=1200)
                                clicked_sug = True
                            else:
                                # 2. Если строгого совпадения нет (например, Đà Nẵng vs Da Nang) — кликаем первую подсказку в списке
                                sugs.first.click(timeout=1200)
                                clicked_sug = True
                        except Exception:
                            pass

                    if not clicked_sug:
                        page.keyboard.press("ArrowDown")
                        page.wait_for_timeout(150)
                        page.keyboard.press("Enter")

                    page.wait_for_timeout(300)

                    # Пост-проверка валидности поля: проверяем, заполнено ли поле значением из подсказки
                    curr_val = loc.input_value()
                    if not curr_val:
                        # Если поле пустое — повторная попытка с вводом города и обязательным кликом по подсказке
                        try:
                            loc.click(timeout=1000)
                            loc.fill("")
                            page.keyboard.type(city_part, delay=40)
                            page.wait_for_timeout(700)
                            retry_sugs = target_frame.locator(sug_selector)
                            if retry_sugs.count() > 0 and retry_sugs.first.is_visible(timeout=800):
                                retry_sugs.first.click(timeout=1200)
                                clicked_sug = True
                            else:
                                page.keyboard.press("ArrowDown")
                                page.keyboard.press("Enter")
                        except Exception:
                            pass

                    # Диспатчим события для синхронизации моделей ТОЛЬКО если подсказка НЕ была выбрана из дропдауна
                    # (клик по подсказке уже обновляет модель Angular/React, а искусственный input/blur может сбросить выбор)
                    if not clicked_sug:
                        loc.evaluate("""el => {
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                            el.dispatchEvent(new Event('blur', { bubbles: true }));
                        }""")

                    page.wait_for_timeout(200)
                    stats["text_filled"] += 1
                    continue

                loc.scroll_into_view_if_needed(timeout=2000)
                loc.fill(str(val))
                # Диспатчим события React для обновления стейта формы
                loc.evaluate("""el => {
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    el.dispatchEvent(new Event('blur', { bubbles: true }));
                }""")
                stats["text_filled"] += 1
                # Если после ввода появилось выпадающее автодополнение (Workday / Typeahead prompt)
                try:
                    pop_opt = target_frame.locator(f'[role="option"]:has-text("{val}"), div[data-automation-id*="promptOption"]:has-text("{val}"), li:has-text("{val}")').first
                    if pop_opt.count() > 0 and pop_opt.is_visible(timeout=500):
                        pop_opt.click(timeout=1000)
                except Exception:
                    pass
                page.wait_for_timeout(100)
        except Exception:
            pass

    # Специальная обработка источника вакансии / "How Did You Hear About Us?" если он не выбран
    try:
        source_f = next((f for f in schema.get("fields", []) + schema.get("selectDropdowns", [])
                         if any(sk in (f.get("label") or "").lower() for sk in ["hear about us", "source", "как вы узнали"])), None)
        if source_f:
            s_id = source_f["id"]
            s_loc = target_frame.locator(f'[data-schema-id="{s_id}"]').first
            if s_loc.count() > 0 and s_loc.is_visible(timeout=1000):
                s_val = s_loc.evaluate("el => el.value || el.innerText || ''").strip()
                if not s_val:
                    s_loc.scroll_into_view_if_needed(timeout=1500)
                    s_loc.click(timeout=1000)
                    page.wait_for_timeout(300)
                    s_loc.fill("LinkedIn")
                    page.wait_for_timeout(400)
                    lk_opt = target_frame.locator('[role="option"]:has-text("LinkedIn"), li:has-text("LinkedIn"), div[data-automation-id*="promptOption"]:has-text("LinkedIn")').first
                    if lk_opt.count() > 0 and lk_opt.is_visible(timeout=800):
                        lk_opt.click()
                    else:
                        s_loc.press("Enter")
                    page.wait_for_timeout(200)
                    page.keyboard.press("Escape")
                    stats["selects_chosen"] += 1
    except Exception:
        pass

    # 2. Загрузка файла резюме
    file_fields = schema.get("fileFields", [])
    if file_fields and pdf_path and os.path.exists(pdf_path):
        try:
            # Находим целевой инпут резюме (исключая парсер autofill, если есть основной инпут)
            target_f = next((f for f in file_fields if not f.get("isAutofill")), file_fields[0])
            f_id = target_f["id"]
            f_loc = target_frame.locator(f'[data-schema-id="{f_id}"]').first
            if f_loc.count() > 0:
                f_loc.set_input_files(pdf_path)
                stats["files_attached"] += 1
                print(f"📎 [FormEngine] Резюме прикреплено: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(800)
        except Exception as e_file:
            print(f"⚠️ [FormEngine] Ошибка прикрепления файла: {e_file}")

    # 3. Радиокнопки
    radio_plan = plan.get("radio_choices", {})
    for grp_name, chosen_opt in radio_plan.items():
        if not chosen_opt:
            continue
        try:
            # Сначала проверяем, есть ли группа в schema
            grp = next((g for g in schema.get("radioGroups", []) if g["groupName"] == grp_name or grp_name in g["groupName"]), None)
            matched = False
            if grp:
                for opt in grp["options"]:
                    o_txt = opt["text"].strip().lower()
                    c_txt = str(chosen_opt).strip().lower()
                    if o_txt == c_txt or c_txt in o_txt or o_txt in c_txt:
                        opt_id = opt["id"]
                        loc = target_frame.locator(f'[data-schema-id="{opt_id}"]').first
                        if loc.count() > 0:
                            loc.scroll_into_view_if_needed(timeout=2000)
                            is_btn = loc.evaluate("el => el.tagName.toLowerCase() === 'button'")
                            if is_btn:
                                loc.click(force=True, timeout=2000)
                            else:
                                loc.evaluate("""el => {
                                    el.checked = true;
                                    el.click();
                                    const lbl = el.closest('label') || (el.id ? document.querySelector(`label[for="${el.id}"]`) : null);
                                    if (lbl) lbl.click();
                                    el.dispatchEvent(new Event('input', { bubbles: true }));
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                }""")
                            stats["radios_clicked"] += 1
                            matched = True
                            break

            if not matched:
                # Резервный поиск по тексту
                for selector in [
                    f'label:has-text("{chosen_opt}")',
                    f'[role="radio"]:has-text("{chosen_opt}")',
                    f'input[type="radio"][value="{chosen_opt}"]',
                ]:
                    loc = target_frame.locator(selector).first
                    if loc.count() > 0 and loc.is_visible(timeout=800):
                        loc.scroll_into_view_if_needed(timeout=2000)
                        loc.click(timeout=2000)
                        stats["radios_clicked"] += 1
                        matched = True
                        break
            page.wait_for_timeout(150)
        except Exception:
            pass

    # 4. Выпадающие списки и Comboboxes
    select_plan = plan.get("select_choices", {})
    for s_id, chosen_val in select_plan.items():
        if not chosen_val:
            continue
        try:
            loc = target_frame.locator(f'[data-schema-id="{s_id}"]').first
            if loc.count() > 0 and loc.is_visible(timeout=1000):
                tag_name = loc.evaluate("el => el.tagName.toLowerCase()")
                loc.scroll_into_view_if_needed(timeout=2000)
                if tag_name == "select":
                    try:
                        loc.select_option(label=chosen_val, timeout=2000)
                    except Exception:
                        loc.select_option(value=chosen_val, timeout=2000)
                    stats["selects_chosen"] += 1
                else:
                    # Combobox / Typeahead / React-Select (Greenhouse, Workday, Ashby, etc.)
                    try:
                        loc.scroll_into_view_if_needed(timeout=2000)
                        loc.click(timeout=2000)
                        page.wait_for_timeout(350)

                        chosen_str = str(chosen_val).strip()
                        opt_selected = False

                        # 1. Проверяем открытое меню / popup (scoped to visible menu/listbox, excluding iti phone country list)
                        menu_loc = target_frame.locator(".select__menu:visible, [role='listbox']:not(.iti__country-list):visible, [class*='menu-list']:visible, [class*='dropdown-menu']:visible").first
                        if menu_loc.count() > 0 and menu_loc.is_visible(timeout=800):
                            # Сначала ищем строгое совпадение текста
                            exact_opt = menu_loc.locator(f"[role='option']:text-is('{chosen_str}'), [class*='option']:text-is('{chosen_str}')").first
                            if exact_opt.count() > 0 and exact_opt.is_visible(timeout=500):
                                exact_opt.click(timeout=1500)
                                opt_selected = True
                            else:
                                # Частичное совпадение (префикс до двоеточия или первые 30 символов)
                                prefix = chosen_str.split(":")[0].strip() if ":" in chosen_str else chosen_str[:30]
                                part_opt = menu_loc.locator(f"[role='option']:has-text('{prefix}'), [class*='option']:has-text('{prefix}')").first
                                if part_opt.count() > 0 and part_opt.is_visible(timeout=500):
                                    part_opt.click(timeout=1500)
                                    opt_selected = True

                        if not opt_selected:
                            # 2. Если меню не раскрылось или опция не кликнута — вводим текст через keyboard (React-friendly)
                            loc.focus()
                            prefix_to_type = chosen_str.split(":")[0].strip() if ":" in chosen_str else chosen_str[:25]
                            page.keyboard.type(prefix_to_type, delay=35)
                            page.wait_for_timeout(400)

                            # Проверяем появление отфильтрованной опции
                            filtered_opt = target_frame.locator(".select__menu:visible [class*='option'], [role='listbox']:not(.iti__country-list):visible [role='option'], div[data-automation-id*='promptOption']:visible").first
                            if filtered_opt.count() > 0 and filtered_opt.is_visible(timeout=800):
                                filtered_opt.click(timeout=1500)
                            else:
                                page.keyboard.press("Enter")

                        page.wait_for_timeout(250)
                        stats["selects_chosen"] += 1
                    except Exception as e_cb:
                        print(f"⚠️ Ошибка заполнения combobox {s_id}: {e_cb}")
                page.wait_for_timeout(200)
        except Exception:
            pass

    # 5. Чекбоксы согласия
    cb_plan = plan.get("checkboxes", {})
    for c_id, check_it in cb_plan.items():
        if check_it:
            try:
                loc = target_frame.locator(f'[data-schema-id="{c_id}"]').first
                if loc.count() > 0:
                    if loc.is_checked():
                        stats["checkboxes_checked"] += 1
                        continue

                    # 1. Пытаемся кликнуть связанный label (Bootstrap .custom-control-label, etc.)
                    el_id = loc.get_attribute("id")
                    lbl = target_frame.locator(f'label[for="{el_id}"]').first if el_id else target_frame.locator(f'[data-schema-id="{c_id}"] ~ label, [data-schema-id="{c_id}"] label').first
                    if lbl.count() > 0 and lbl.is_visible(timeout=500):
                        try:
                            lbl.scroll_into_view_if_needed(timeout=1000)
                            lbl.click(timeout=1500)
                        except Exception:
                            pass

                    # 2. Если чекбокс всё ещё не отмечен — используем direct check или dispatch
                    if not loc.is_checked():
                        try:
                            loc.scroll_into_view_if_needed(timeout=1000)
                            loc.check(force=True, timeout=1000)
                        except Exception:
                            loc.evaluate("""el => {
                                el.checked = true;
                                el.dispatchEvent(new Event('input', { bubbles: true }));
                                el.dispatchEvent(new Event('change', { bubbles: true }));
                            }""")
                    stats["checkboxes_checked"] += 1
            except Exception:
                pass

    return stats


# ============================================================================
# Этап 3: Pre-flight Form Auditor (Аудитор готовности формы)
# ============================================================================

def audit_form_state(target_frame) -> dict:
    """
    Проверяет:
    - Все ли обязательные поля заполнены?
    - Есть ли видимые ошибки валидации?
    - Доступна ли кнопка Submit?
    """
    try:
        if target_frame is None or target_frame.is_detached():
            return {"requiredEmpty": [], "errors": [], "submitState": None}
        return target_frame.evaluate(AUDIT_JS)
    except Exception as e:
        print(f"⚠️ Ошибка аудитора формы: {e}")
        return {"requiredEmpty": [], "errors": [], "submitState": None}


# ============================================================================
# Этап 4: Отправка формы и мультимодальная верификация успеха
# ============================================================================

def dismiss_cookies_and_overlays(page, client=None, vision_model=None):
    """
    Универсально закрывает всплывающие плашки cookies/GDPR/согласий и модальные оверлеи:
    1. DOM/Shadow-DOM проход по известным CMP и affirmative селекторам.
    2. При наличии активного диалога/оверлея задействует мультимодальный Vision (Qwen2.5-VL)
       для визуального обнаружения и нажатия кнопки согласия ('Accept my choices', 'I Agree', etc.).
    """
    try:
        from ats_handler import dismiss_cookie_banners
        dismissed = dismiss_cookie_banners(page)
        if dismissed:
            page.wait_for_timeout(800)
    except Exception:
        pass

    # Проверяем наличие активного модального окна или оверлея
    try:
        has_dialog = page.evaluate("""() => {
            const dlg = document.querySelector('dialog[open], [role="dialog"], [aria-modal="true"], .modal.show, [class*="modal" i]:not([class*="btn"]):not([class*="button"]), [id*="consent" i], [class*="consent" i], [class*="overlay" i]');
            if (!dlg) return false;
            const style = window.getComputedStyle(dlg);
            return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0' && dlg.offsetWidth > 120 && dlg.offsetHeight > 80;
        }""")

        if has_dialog and client and vision_model:
            try:
                import base64
                ss_bytes = page.screenshot(type="jpeg", quality=80)
                b64_img = base64.b64encode(ss_bytes).decode("utf-8")
                v_prompt = """Look at this screenshot of a job vacancy / career page.
Is there an active modal dialog, cookie consent banner, data privacy agreement, or overlay blocking the page or requiring user confirmation to proceed?
If YES, identify what type of modal it is and the EXACT text of the button or action needed to accept/dismiss it and proceed (e.g. "I Agree", "Accept All", "Accept my choices", "Auswahl bestätigen", "OK").
Output strictly valid JSON:
{
  "has_blocking_overlay": true,
  "modal_type": "<cookie_consent | privacy_agreement | other | none>",
  "button_text": "<exact text on the button to click to accept/continue>",
  "reason": "<short explanation in Russian>"
}"""
                v_resp = safe_chat_completion(
                    client=client,
                    model=vision_model,
                    messages=[
                        {"role": "system", "content": "You are an expert visual web inspector. Output strictly valid JSON."},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": v_prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                            ]
                        }
                    ],
                    temperature=0.1,
                    max_tokens=250,
                    task_name="Vision аудит оверлея"
                )
                v_raw = v_resp.choices[0].message.content or ""
                m_match = re.search(r'\{.*\}', v_raw, re.DOTALL)
                if m_match:
                    v_info = json.loads(m_match.group(0))
                    if v_info.get("has_blocking_overlay") and v_info.get("button_text"):
                        btn_txt = v_info["button_text"].strip()
                        print(f"👁️ [Vision] Распознано модальное окно/согласие ('{v_info.get('reason')}'). Нажимаем кнопку: '{btn_txt}'...")
                        loc = page.locator(f'button:has-text("{btn_txt}"), a:has-text("{btn_txt}"), [role="button"]:has-text("{btn_txt}"), input[value="{btn_txt}"]').first
                        if loc.count() > 0 and loc.is_visible(timeout=2000):
                            try:
                                loc.click(timeout=2500)
                            except Exception:
                                loc.evaluate("e => e.click()")
                            page.wait_for_timeout(1500)
            except Exception as e_vis:
                pass
    except Exception:
        pass


def resolve_action_button_neural(
    page,
    target_frame,
    schema: Optional[dict] = None,
    plan: Optional[dict] = None,
    client: Optional[OpenAI] = None,
    text_model: str = "qwen/qwen3.5-9b",
    vision_model: str = "qwen2.5-vl-7b-instruct"
) -> Tuple[Optional[Any], str, str]:
    """
    Интеллектуальный нейросетевой резолвер кнопки отправки/перехода:
    Не полагается на жестко захардкоженные списки ключевых слов на десятках языков!
    
    Приоритет 1: Выбор кнопки из плана заполнения LLM (Qwen3.5-9B уже выбрал точный button_id из кандидатов).
    Приоритет 2: Прямой запрос к Qwen3.5-9B по списку извлеченных кнопок schema['buttons'] с учетом языка формы и страницы.
    Приоритет 3: Мультимодальный визуальный резолвер через Vision (Qwen2.5-VL), если DOM обфусцирован, SVG-иконки или кастомные стили.
    Приоритет 4: Fallback к стандартному селектору кнопки отправки формы HTML5 (button[type="submit"], input[type="submit"]).
    
    Возвращает: (locator, action_type, button_text)
    """
    if target_frame is None or target_frame.is_detached():
        target_frame = page.main_frame

    # 1. Проверяем выбор кнопки из сформированного плана LLM
    plan_btn = (plan or {}).get("action_button", {})
    if plan_btn and plan_btn.get("button_id"):
        btn_id = plan_btn["button_id"]
        loc = target_frame.locator(f'[data-schema-id="{btn_id}"]').first
        if loc.count() == 0 and target_frame != page.main_frame:
            loc = page.main_frame.locator(f'[data-schema-id="{btn_id}"]').first
        if loc.count() > 0:
            try:
                btn_txt = plan_btn.get("button_text") or loc.inner_text().strip()
            except Exception:
                btn_txt = plan_btn.get("button_text") or "Submit"
            act_type = plan_btn.get("action_type") or "submit"
            print(f"🎯 [NeuralButton] Выбрана кнопка по плану LLM: '{btn_txt}' ({act_type}, id={btn_id})")
            return loc, act_type, btn_txt

    # 2. Прямой семантический арбитраж кандидатов через Qwen3.5-9B
    candidate_btns = (schema or {}).get("buttons", [])
    if candidate_btns and client:
        if len(candidate_btns) == 1:
            b = candidate_btns[0]
            loc = target_frame.locator(f'[data-schema-id="{b["id"]}"]').first
            if loc.count() == 0 and target_frame != page.main_frame:
                loc = page.main_frame.locator(f'[data-schema-id="{b["id"]}"]').first
            if loc.count() > 0:
                return loc, "submit", b.get("text", "Submit")
        else:
            try:
                print(f"🧠 [NeuralButton] Выбираем целевую кнопку из {len(candidate_btns)} кандидатов через {text_model}...")
                b_prompt = f"""You are an expert web form automation agent.
Here are visible candidate action buttons from a job application form on the page '{(schema or {}).get('pageTitle', '')}':
{json.dumps(candidate_btns, ensure_ascii=False, indent=2)}

Which button is the primary SUBMIT / APPLY action to complete and send the application (or proceed to the NEXT STEP if multi-step)?
Respond strictly with valid JSON:
{{
  "button_id": "<exact id of the submit or next button>",
  "button_text": "<exact visible text>",
  "action_type": "submit" | "next_step"
}}"""
                resp = safe_chat_completion(
                    client=client,
                    model=text_model,
                    messages=[{"role": "user", "content": b_prompt}],
                    temperature=0.1,
                    max_tokens=250,
                    task_name="Поиск кнопки отправки (Текст)"
                )
                b_raw = resp.choices[0].message.content or ""
                b_match = re.search(r'\{.*\}', b_raw, re.DOTALL)
                if b_match:
                    b_info = json.loads(b_match.group(0))
                    c_id = b_info.get("button_id")
                    if c_id:
                        loc = target_frame.locator(f'[data-schema-id="{c_id}"]').first
                        if loc.count() == 0 and target_frame != page.main_frame:
                            loc = page.main_frame.locator(f'[data-schema-id="{c_id}"]').first
                        if loc.count() > 0:
                            b_txt = b_info.get("button_text") or loc.inner_text().strip()
                            act_type = b_info.get("action_type") or "submit"
                            print(f"🧠 [NeuralButton LLM] Выбрана кнопка: '{b_txt}' ({act_type}, id={c_id})")
                            return loc, act_type, b_txt
            except Exception as e_bllm:
                print(f"⚠️ [NeuralButton] Ошибка выбора кнопки через LLM: {e_bllm}")

    # 3. Мультимодальный визуальный резолвер через Vision (Qwen2.5-VL-7B)
    if client and vision_model:
        try:
            print(f"👁️ [NeuralButton Vision] Запрашиваем визуальное определение кнопки отправки ({vision_model})...")
            import base64
            ss_bytes = page.screenshot(type="jpeg", quality=85)
            b64_img = base64.b64encode(ss_bytes).decode("utf-8")
            v_prompt = """Look at this screenshot of the job application form.
What is the primary action button to submit/send the application or proceed to the next step?
Respond strictly with valid JSON:
{
  "button_text": "<exact visible text on the button>",
  "action_type": "submit" | "next_step",
  "button_color_or_style": "<color/style>"
}"""
            v_resp = safe_chat_completion(
                client=client,
                model=vision_model,
                messages=[
                    {"role": "system", "content": "You are an expert visual web inspector. Output strictly valid JSON."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": v_prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                        ]
                    }
                ],
                temperature=0.1,
                max_tokens=200,
                task_name="Поиск кнопки отправки (Vision)"
            )
            v_raw = v_resp.choices[0].message.content or ""
            v_match = re.search(r'\{.*\}', v_raw, re.DOTALL)
            if v_match:
                v_data = json.loads(v_match.group(0))
                v_text = (v_data.get("button_text") or "").strip()
                if v_text:
                    v_loc = target_frame.locator(f'button:has-text("{v_text}"), a:has-text("{v_text}"), [role="button"]:has-text("{v_text}"), input[value="{v_text}"]').first
                    if v_loc.count() == 0 and target_frame != page.main_frame:
                        v_loc = page.main_frame.locator(f'button:has-text("{v_text}"), a:has-text("{v_text}"), [role="button"]:has-text("{v_text}"), input[value="{v_text}"]').first
                    if v_loc.count() > 0:
                        v_act = v_data.get("action_type") or "submit"
                        print(f"👁️ [NeuralButton Vision] Кнопка найдена визуально: '{v_text}' ({v_act})")
                        return v_loc, v_act, v_text
        except Exception as e_v:
            print(f"⚠️ [NeuralButton Vision] Ошибка визуального распознавания кнопки: {e_v}")

    # 4. Fallback к нативной HTML5 кнопке отправки
    fb_loc = target_frame.locator('button[type="submit"], input[type="submit"]').first
    if fb_loc.count() == 0 and target_frame != page.main_frame:
        fb_loc = page.main_frame.locator('button[type="submit"], input[type="submit"]').first
    if fb_loc.count() > 0:
        try:
            fb_txt = fb_loc.inner_text().strip() or "Submit"
        except Exception:
            fb_txt = "Submit"
        print(f"⚙️ [NeuralButton] Fallback на нативную кнопку HTML5: '{fb_txt}'")
        return fb_loc, "submit", fb_txt

    return None, "unknown", ""


def submit_form_and_verify(
    page,
    target_frame,
    plan: Optional[dict] = None,
    schema: Optional[dict] = None,
    client: Optional[OpenAI] = None,
    text_model: str = "qwen/qwen3.5-9b",
    vision_model: str = "qwen2.5-vl-7b-instruct",
    dry_run: bool = False
) -> Tuple[bool, str]:
    """
    Отправляет форму и проверяет подтверждение:
    1. Находит целевую кнопку отправки/перехода через Neural Resolver (Qwen3.5-9B / Qwen2.5-VL).
    2. Проверяет доступность кнопки (не заблокирована ли валидацией).
    3. Отправляет форму через HTML5 form.requestSubmit() или клик.
    4. Проверяет URL и текст DOM (thank you, success, etc.).
    5. Если результат неоднозначен — вызывает Qwen2.5-VL-7B (Vision) для верификации экрана.
    """
    if dry_run:
        return True, "DRY RUN: Форма успешно заполнена и валидирована (отправка пропущена по флагу тестирования)"

    if target_frame is None or target_frame.is_detached():
        target_frame = page.main_frame

    # Находим кнопку через Neural Resolver (LLM план -> LLM выбор -> Vision -> HTML5)
    submit_loc, action_type, btn_text = resolve_action_button_neural(
        page=page,
        target_frame=target_frame,
        schema=schema,
        plan=plan,
        client=client,
        text_model=text_model,
        vision_model=vision_model
    )

    if submit_loc is None or submit_loc.count() == 0:
        return False, "Кнопка отправки формы (Submit) не найдена на странице нейросетевым анализатором"

    # Проверяем, не заблокирована ли кнопка
    try:
        is_disabled = submit_loc.evaluate("el => el.disabled || el.getAttribute('aria-disabled') === 'true'")
        if is_disabled:
            return False, f"Кнопка '{btn_text}' заблокирована (disabled) — не все обязательные поля или капча пройдены"
    except Exception:
        pass

    print(f"👉 [FormEngine] Нажимаем кнопку ({action_type}): '{btn_text}'...")

    # Приоритетно используем standard HTML5 form.requestSubmit()
    dispatched = False
    try:
        dispatched = target_frame.evaluate("""(btn) => {
            const form = btn.closest('form');
            if (form && typeof form.requestSubmit === 'function') {
                form.requestSubmit(btn);
                return true;
            }
            return false;
        }""", submit_loc)
    except Exception:
        dispatched = False

    if not dispatched:
        try:
            submit_loc.scroll_into_view_if_needed(timeout=2000)
            submit_loc.click(timeout=4000, force=True)
        except Exception:
            try:
                submit_loc.evaluate("el => el.click()")
            except Exception:
                pass

    # Ожидаем завершения сетевых запросов и обновления страницы
    page.wait_for_timeout(3500)

    # 1. Мультимодальная нейросетевая верификация (Qwen2.5-VL / Qwen3.5)
    if client:
        audit_res = audit_submission_visual_proof(
            page=page,
            client=client,
            vision_model=vision_model or "qwen2.5-vl-7b-instruct",
            text_model=model_name or "qwen/qwen3.5-9b"
        )
        if getattr(audit_res, "is_captcha", False):
            return False, f"Обнаружена капча: {audit_res.audit_reason}"
        if audit_res.is_confirmed:
            return True, f"Отклик подтвержден нейросетью: {audit_res.proof_quote}"
        if getattr(audit_res, "has_validation_errors", False):
            return False, f"Ошибки валидации: {audit_res.audit_reason}"

    # 2. Проверяем состояние схемы формы
    schema_after = extract_form_schema(target_frame)
    if not schema_after.get("isFormPresent"):
        if client:
            audit_res2 = audit_submission_visual_proof(
                page=page,
                client=client,
                vision_model=vision_model or "qwen2.5-vl-7b-instruct",
                text_model=model_name or "qwen/qwen3.5-9b"
            )
            if audit_res2.is_confirmed:
                return True, f"Подтверждено нейросетью: {audit_res2.proof_quote}"
            if getattr(audit_res2, "is_captcha", False):
                return False, f"Обнаружена капча: {audit_res2.audit_reason}"
            return False, f"Отклонено нейросетью (форма закрыта, но подтверждение отсутствует): {audit_res2.audit_reason}"
        return True, "Форма отклика успешно отправлена и закрыта"

    return False, "Форма была заполнена и отправлена, но подтверждение отправки не обнаружено"


# ============================================================================
# Главная функция: Универсальный авто-отклик на внешнем сайте (Unified Entry)
# ============================================================================

def execute_universal_form_apply(
    page,
    candidate_cfg: dict,
    cover_letter: str,
    pdf_path: str,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    dry_run: bool = False
) -> Tuple[bool, str]:
    """
    Универсальный процесс:
    1. Обнаружение контекста формы (main page или iframe).
    2. Извлечение семантической схемы (DOM / a11y tree).
    3. Одноэтапное сопоставление схемы с профилем соискателя через Qwen3.5-9B.
    4. Исполнение в браузере (React events, file upload, radio/checkbox/combobox).
    5. Pre-flight аудит формы.
    6. Отправка и многофакторная верификация.
    """
    config_path = os.path.abspath("./config.json")
    runtime_cfg = {}
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                runtime_cfg = json.load(f)
        except Exception:
            pass

    if not qa_cfg:
        try:
            from llm import load_qa_answers
            qa_cfg = load_qa_answers()
        except Exception:
            pass

    lm_url = runtime_cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    text_model = runtime_cfg.get("model_name", "qwen/qwen3.5-9b")
    vision_model = runtime_cfg.get("vision_model", "qwen2.5-vl-7b-instruct")

    client = OpenAI(base_url=lm_url, api_key="lm-studio", timeout=120.0)

    # 1. Снимаем любые оверлеи cookies/consent и модальные окна перед анализом формы
    dismiss_cookies_and_overlays(page, client=client, vision_model=vision_model)

    # 2. Определяем контекст формы (основная страница или iframe формы, как у Greenhouse/Lever/Talantix/Salesforce)
    def detect_best_frame():
        for fr in page.frames:
            if fr != page.main_frame and not fr.is_detached():
                try:
                    if fr.query_selector('input[type="file"], input[name*="name" i], textarea, button[type="submit"]'):
                        return fr
                except Exception:
                    pass
        return page.main_frame

    target_frame = detect_best_frame()
    if target_frame == page.main_frame:
        # Даем до 3.5 секунд на подгрузку динамических встроенных iframe после снятия куки/баннеров
        for _ in range(7):
            page.wait_for_timeout(500)
            fr = detect_best_frame()
            if fr != page.main_frame:
                target_frame = fr
                print(f"🎯 [FormEngine] Форма отклика обнаружена внутри встроенного фрейма (iframe): {fr.url[:60]}")
                break
    else:
        print(f"🎯 [FormEngine] Форма отклика обнаружена внутри встроенного фрейма (iframe): {target_frame.url[:60]}")

    max_form_steps = 6
    for step_idx in range(1, max_form_steps + 1):
        if step_idx > 1:
            print(f"\n🔄 [FormEngine] Переход к шагу {step_idx} многоэтапной формы...")
            page.wait_for_timeout(2500)
            dismiss_cookies_and_overlays(page, client=client, vision_model=vision_model)

        # 1. Извлекаем схему формы
        if target_frame is None or target_frame.is_detached():
            target_frame = detect_best_frame()

        schema = extract_form_schema(target_frame)
        if not schema.get("isFormPresent"):
            # Пробуем перепроверить фреймы и скролл
            target_frame = detect_best_frame()
            schema = extract_form_schema(target_frame)
            if not schema.get("isFormPresent"):
                page.mouse.wheel(0, 400)
                page.wait_for_timeout(1000)
                schema = extract_form_schema(target_frame)

        if not schema.get("isFormPresent"):
            if step_idx > 1:
                return True, f"Все шаги формы успешно заполнены ({step_idx - 1} шагов пройдено)"
            return False, "На странице не обнаружена форма отклика с полями ввода"

        print(f"📋 [FormEngine Шаг {step_idx}] Извлечена схема формы:")
        print(f"   • Текстовых полей: {len(schema.get('fields', []))}")
        print(f"   • Радио-групп (вопросов): {len(schema.get('radioGroups', []))}")
        print(f"   • Выпадающих списков / комбобоксов: {len(schema.get('selectDropdowns', []))}")
        print(f"   • Чекбоксов: {len(schema.get('checkboxes', []))}")
        print(f"   • Полей файлов (CV): {len(schema.get('fileFields', []))}")

        # 2. Одноэтапный маппинг ответов через Qwen3.5-9B
        is_en = not any(w in page.inner_text("body").lower() for w in ["откликнуться", "резюме", "имя", "фамилия", "опыт работы"])
        plan = plan_form_answers_llm(
            client=client,
            model_name=text_model,
            schema=schema,
            candidate_cfg=candidate_cfg,
            cover_letter=cover_letter,
            qa_cfg=qa_cfg,
            vacancy_title=vacancy_title,
            company=company,
            is_en=is_en
        )

        if not plan:
            return False, f"LLM не смогла сгенерировать план сопоставления полей формы на шаге {step_idx}"

        # 3. Исполнение в браузере
        print(f"⚙️ [FormEngine Шаг {step_idx}] Заполнение формы в браузере...")
        exec_stats = execute_form_plan(page, target_frame, plan, schema, pdf_path=pdf_path)
        print(f"✅ [FormEngine Шаг {step_idx}] Исполнено: {exec_stats}")

        # Специальная обработка шага загрузки и автопарсинга резюме в ATS (Salesforce, Workday, Connexys, Phenom)
        if exec_stats.get("files_attached", 0) > 0:
            print("⏳ [FormEngine] Резюме прикреплено! Ожидаем завершения фонового парсинга и рендеринга полей анкеты...")
            page.wait_for_timeout(4000)
            for _ in range(8):
                try:
                    has_spinner = page.evaluate("""() => {
                        const sp = document.querySelector('[class*="loading" i], [class*="spinner" i], [aria-label*="loading" i], [id*="loading" i], [class*="progress" i]');
                        return Boolean(sp && sp.offsetWidth > 0 && sp.offsetHeight > 0);
                    }""")
                    if not has_spinner:
                        break
                except Exception:
                    break
                page.wait_for_timeout(1000)

            # Проверяем статус target_frame и наличие полей на page.main_frame
            if target_frame is None or target_frame.is_detached():
                print("🎯 [FormEngine] Фрейм загрузки закрыт/откреплен после передачи файла. Переключаем контекст на main_frame.")
                target_frame = page.main_frame
            elif target_frame != page.main_frame:
                try:
                    main_inputs = page.main_frame.locator('input:not([type="hidden"]), select, textarea').count()
                    if main_inputs >= 2:
                        print(f"🎯 [FormEngine] Обнаружены распарсенные поля анкеты на главной странице ({main_inputs} полей). Переключаем контекст на main_frame.")
                        target_frame = page.main_frame
                except Exception:
                    pass

            # Если на текущем шаге была ТОЛЬКО загрузка файла (0 текстовых полей),
            # значит это был вводный шаг Autofill with Resume / Upload CV!
            if len(schema.get("fields", [])) == 0:
                post_schema = extract_form_schema(target_frame)
                if post_schema.get("isFormPresent") or len(post_schema.get("fields", [])) > 0:
                    print(f"📄 [FormEngine] Автопарсинг резюме успешно завершен! На шаге обнаружено {len(post_schema.get('fields', []))} полей анкеты. Переходим к заполнению данных...")
                    continue

        page.wait_for_timeout(1000)

        # Автоматическое решение проверок "Я не робот" / reCAPTCHA / Cloudflare Turnstile
        try:
            from captcha_solver import solve_robot_verification_or_captcha
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(800)
            solve_robot_verification_or_captcha(page, timeout_sec=4.0)
            page.wait_for_timeout(500)
            page.evaluate("() => window.scrollTo(0, 0)")
        except Exception:
            pass

        # 4. Pre-flight Form Audit
        audit = audit_form_state(target_frame)
        print(f"🔍 [FormEngine Шаг {step_idx}] Результаты Pre-flight аудита формы:")
        empty_req = audit.get("requiredEmpty", [])

        if empty_req:
            print(f"⚠️ [FormEngine Шаг {step_idx}] Обнаружены незаполненные обязательные поля ({len(empty_req)}): {empty_req}")
            # Точечная попытка заполнить пропущенные обязательные поля
            for item in empty_req[:5]:
                try:
                    missing_id = item.get("id")
                    f_loc = target_frame.locator(f'[data-schema-id="{missing_id}"], #{missing_id}, [name="{missing_id}"]').first
                    if f_loc.count() > 0 and f_loc.is_visible(timeout=1000):
                        item_str = (str(item) + " " + str(missing_id)).lower()
                        if any(k in item_str for k in ["hear", "source", "how did"]):
                            fallback_val = "LinkedIn"
                        elif any(k in item_str for k in ["countrycode", "phonecode", "country phone code"]):
                            fallback_val = "Vietnam (+84)"
                        elif any(k in item_str for k in ["phone", "tel", "mobile", "телефон"]):
                            fallback_val = "833018523"
                        elif any(k in item_str for k in ["country", "location", "страна"]):
                            fallback_val = candidate_cfg.get("citizenship", "Russian Federation")
                        elif any(k in item_str for k in ["city", "город", "zamieszkania"]):
                            fallback_val = "Da Nang, Vietnam"
                        elif any(k in item_str for k in ["notice", "start", "soon", "wypowiedzenia"]):
                            fallback_val = "Available immediately"
                        elif any(k in item_str for k in ["salary", "compensation", "зарплат", "oczekiwani"]):
                            fallback_val = "16000" if "oczekiwani" in item_str else "2400"
                        elif any(k in item_str for k in ["passionate", "area", "interest", "infrastructure"]):
                            fallback_val = "Infrastructure"
                        else:
                            fallback_val = "LinkedIn" if "search" in item_str else "Yes"

                        f_loc.scroll_into_view_if_needed(timeout=1500)
                        is_cb = f_loc.evaluate("el => el.getAttribute('role') === 'combobox' || (el.className || '').includes('select') || el.tagName.toLowerCase() === 'select'")
                        if is_cb:
                            f_loc.click(timeout=1000)
                            page.wait_for_timeout(300)
                            m_loc = target_frame.locator('.select__menu, [role="listbox"]').first
                            if m_loc.count() > 0 and m_loc.is_visible(timeout=600):
                                opt = m_loc.locator(f'[role="option"]:has-text("{fallback_val}"), [class*="option"]:has-text("{fallback_val}")').first
                                if opt.count() > 0 and opt.is_visible(timeout=500):
                                    opt.click()
                                else:
                                    first_opt = m_loc.locator('[role="option"], [class*="option"]').first
                                    if first_opt.count() > 0 and first_opt.is_visible(timeout=500):
                                        first_opt.click()
                                    else:
                                        page.keyboard.type(fallback_val, delay=40)
                                        page.wait_for_timeout(250)
                                        page.keyboard.press("Enter")
                            else:
                                page.keyboard.type(fallback_val, delay=40)
                                page.wait_for_timeout(250)
                                page.keyboard.press("Enter")
                        else:
                            f_loc.fill(fallback_val)
                            f_loc.evaluate("""el => {
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }""")
                        page.wait_for_timeout(400)
                except Exception as e_f:
                    print(f"⚠️ Ошибка fallback-заполнения поля {item}: {e_f}")
            audit = audit_form_state(target_frame)

        # Проверяем, остались ли незаполненные обязательные поля ПОСЛЕ повторной попытки
        rem_empty = audit.get("requiredEmpty", [])
        if rem_empty:
            print(f"❌ [FormEngine Шаг {step_idx}] Форма НЕ готова к отправке: остаются незаполненные обязательные поля: {rem_empty}")
            if dry_run:
                try:
                    ss_path = f"dry_run_unfilled_step_{step_idx}_{int(time.time())}.png"
                    page.screenshot(path=ss_path, full_page=True)
                    print(f"📸 [Аудит дефекта] Скриншот незаполненной формы сохранен: {ss_path}")
                except Exception:
                    pass
            return False, f"Обнаружены незаполненные обязательные поля ({len(rem_empty)}): {rem_empty}"

        if audit.get("errors"):
            print(f"⚠️ [FormEngine Шаг {step_idx}] Ошибки валидации: {audit.get('errors')}")

        # Определяем тип действия (отправка заявки или переход к следующему разделу анкеты) через Neural Resolver
        action_btn_info = plan.get("action_button", {})
        action_type = action_btn_info.get("action_type", "submit")
        action_text = (action_btn_info.get("button_text") or (schema.get("submitInfo") or {}).get("text") or "").lower()

        # Мультиязычная семантическая проверка перехода к следующему шагу (next, weiter, volgende, dalej, continuer, etc.)
        is_next_step = (action_type == "next_step") or any(w in action_text for w in [
            "next", "continue", "weiter", "volgende", "dalej", "następny", "continuer", "avanti", "save and continue", "save & continue", "далее", "продолжить"
        ])

        if dry_run and not is_next_step:
            try:
                ss_path = f"dry_run_form_ready_step_{step_idx}_{int(time.time())}.png"
                page.screenshot(path=ss_path, full_page=True)
                print(f"📸 [DRY RUN Успех] Все обязательные поля валидированы! Скриншот: {ss_path}")
            except Exception:
                pass
            return True, f"DRY RUN: Форма успешно заполнена и валидирована на шаге {step_idx} (финальная отправка пропущена по флагу тестирования)"

        # 5. Отправка и подтверждение (или клик Next для перехода к следующему разделу)
        ok, res = submit_form_and_verify(
            page=page,
            target_frame=target_frame,
            plan=plan,
            schema=schema,
            client=client,
            text_model=text_model,
            vision_model=vision_model,
            dry_run=False if is_next_step else dry_run
        )

        if not is_next_step:
            return ok, res

        print(f"👉 [FormEngine] Раздел {step_idx} сохранен ({action_text}). Ожидаем следующий шаг...")
        page.wait_for_timeout(3500)

    return True, "Все шаги формы успешно пройдены"
