"""
Staged LLM-First Dropdown & Combobox Handler for Universal Agent.

Выделенный модуль поэтапного выбора значений в любых выпадающих меню:
- нативные <select>;
- кастомные combobox / React-Select / Radix / MUI / HeadlessUI / Aria listbox;
- searchable autocomplete и выпадающие списки кодов стран телефона.

Стадии работы:
1. Inspect: определение контекста поля (label/вопрос) и текущего состояния триггера/chip.
2. Open & Isolate: открытие списка и изоляция именно того портала/контейнера, который
   относится к данному триггеру (по aria-controls, diff новых контейнеров и геометрии).
3. Collect: сбор реальных опций (с прокруткой внутреннего скролл-контейнера и React-совместимой
   очисткой поиска, если фильтр привёл к 'No options').
4. Resolve (LLM): семантический подбор лучшей опции через локальную LLM по вопросу,
   профилю кандидата и реальному списку доступных вариантов (без жёстких словарей синонимов).
5. Commit & Anti-Revert Verify: реальный клик по опции и двухфазная проверка фиксации
   значения (включая отложенную проверку против мгновенного сброса React/валидацией).
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from llm import parse_general_json, safe_chat_completion


_NO_OPTIONS_MARKERS = (
    "no options",
    "no results",
    "nothing found",
    "no matches",
    "loading...",
    "загрузка...",
    "нет вариантов",
    "ничего не найдено",
    "type to search",
)


def _is_placeholder_or_empty_marker(text: str) -> bool:
    low = re.sub(r"\s+", " ", (text or "").strip()).lower()
    if not low:
        return True
    return any(m == low or low.startswith(m) for m in _NO_OPTIONS_MARKERS)


def _norm_tokens(s: str) -> List[str]:
    return [t for t in re.sub(r"[()]+", " ", (s or "").lower()).split() if t]


def _llm_pick_dropdown_option(
    client,
    model_name: str,
    field_label: str,
    requested_value: str,
    options: List[str],
    candidate_context: str = "",
    qa_context: str = "",
) -> Dict[str, Any]:
    """
    Использует локальную LLM для семантического сопоставления вопроса формы и запрошенного значения
    с реальными доступными опциями в открытом выпадающем списке.
    """
    if not client or not options:
        return {"matched_index": None, "search_hint": None, "reasoning": "No LLM client or options"}

    numbered = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(options[:80]))
    cand_block = (candidate_context or "")[:1500]
    qa_block = (qa_context or "")[:1500]

    prompt = f"""You are a precise semantic form-filling assistant for a job application dropdown.
Select the SINGLE best matching option from the REAL AVAILABLE OPTIONS below.

FIELD / QUESTION CONTEXT:
- Field Label: "{field_label or 'Unknown dropdown'}"
- Agent Requested Value: "{requested_value}"

CANDIDATE PROFILE & Q&A CONTEXT:
{cand_block or '(not provided)'}
{qa_block}

REAL AVAILABLE OPTIONS IN THIS DROPDOWN:
{numbered}

RULES:
1. Match by SEMANTIC MEANING, not literal characters! Examples:
   - Requested "B2" for English level -> pick "Upper-Intermediate" or "B2 - Upper Intermediate" or "Professional working proficiency" if present.
   - Requested "Vietnam" for Phone Country Code -> pick "Vietnam (+84)" or "Viet Nam (+84)" or "+84".
   - Requested "5 years" -> pick "4-6 years" or "5+ years" if present.
   - If the field is a country/location dropdown and neither the preferred country nor Russia/Vietnam exists (e.g. EU-only list), return null unless the candidate context explicitly names a valid country in the list.
2. NEVER invent an index outside 0..{len(options[:80]) - 1}.
3. If NONE of the real options match the question/candidate at all, set "matched_index": null.
4. If the list looks like a partial/async search result and you suggest a better short search term (e.g. "Viet" or "Upper"), put it in "search_hint", otherwise null.

Respond strictly in valid JSON:
{{
  "matched_index": <int or null>,
  "matched_option": "<exact option text or null>",
  "search_hint": "<short alternative search query or null>",
  "reasoning": "<one short sentence>"
}}"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=300,
            reasoning_effort="none",
            task_name="dropdown_option_match",
        )
        raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
        parsed = parse_general_json(raw)
        if isinstance(parsed, dict):
            idx = parsed.get("matched_index")
            if isinstance(idx, int) and 0 <= idx < len(options):
                return {
                    "matched_index": idx,
                    "matched_option": options[idx],
                    "search_hint": parsed.get("search_hint"),
                    "reasoning": parsed.get("reasoning", ""),
                }
            return {
                "matched_index": None,
                "matched_option": None,
                "search_hint": parsed.get("search_hint"),
                "reasoning": parsed.get("reasoning", ""),
            }
    except Exception as e_llm:
        print(f"⚠️ [Dropdown LLM] Ошибка семантического подбора опции: {e_llm}")

    return {"matched_index": None, "search_hint": None, "reasoning": "LLM parse failed"}


def _llm_suggest_autocomplete_query(
    client,
    model_name: str,
    field_label: str,
    failed_query: str,
    candidate_context: str = "",
    qa_context: str = "",
) -> Optional[str]:
    """
    Когда асинхронный autocomplete не выдал ни одного варианта по failed_query
    (например, на ввод страны вместо города), просит LLM предложить альтернативный поисковый запрос.
    """
    if not client:
        return None

    cand_block = (candidate_context or "")[:1500]
    qa_block = (qa_context or "")[:1500]
    prompt = f"""You are helping fill an async autocomplete dropdown on a job application form.
Typing "{failed_query}" into the field "{field_label or 'Autocomplete field'}" returned 0 dropdown options.

CANDIDATE PROFILE & Q&A CONTEXT:
{cand_block or '(not provided)'}
{qa_block}

TASK:
Suggest ONE alternative short search query to type into this autocomplete field so real options appear.
Examples:
- If "{failed_query}" was a country name (e.g. "Vietnam", "Russia") and the location picker only lists cities, suggest the candidate's city name from the profile (e.g. "Da Nang", "Ho Chi Minh", "Hanoi", "Moscow") or "Remote".
- If "{failed_query}" was "City, Country", suggest just the city name without country.
- If no plausible alternative exists, return null.

Respond strictly in valid JSON:
{{
  "search_hint": "<alternative short search query or null>",
  "reasoning": "<one short sentence>"
}}"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=200,
            reasoning_effort="none",
            task_name="dropdown_option_match",
        )
        raw = (resp.choices[0].message.content or "") if resp and resp.choices else ""
        parsed = parse_general_json(raw)
        if isinstance(parsed, dict):
            hint = str(parsed.get("search_hint") or "").strip()
            if hint and hint.lower() != failed_query.strip().lower():
                return hint
    except Exception as e_llm:
        print(f"⚠️ [Dropdown LLM] Ошибка подбора поискового запроса autocomplete: {e_llm}")
    return None


def _fallback_match_index(options: List[str], target_val: str) -> Optional[int]:
    """Детерминированное точное/префиксное сопоставление, когда LLM-клиент не передан (оффлайн-тесты)."""
    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[()]+", " ", (s or "").lower())).strip()

    t_norm = _norm(target_val)
    if not t_norm:
        return None
    tokens = [t for t in t_norm.split(" ") if t]

    best_idx = None
    best_score = 0
    for idx, opt in enumerate(options):
        o_norm = _norm(opt)
        if not o_norm:
            continue
        score = 0
        if o_norm == t_norm:
            score = 4
        elif o_norm.startswith(t_norm):
            score = 3
        elif len(tokens) >= 2 and all(tok in o_norm for tok in tokens):
            score = 2
        elif t_norm in o_norm:
            score = 1
        if score > best_score:
            best_score = score
            best_idx = idx
            if score == 4:
                break
    return best_idx


def _find_exact_match_index(options: List[str], target_val: str) -> Optional[int]:
    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[()]+", " ", (s or "").lower())).strip()

    t_norm = _norm(target_val)
    if not t_norm:
        return None
    for idx, opt in enumerate(options):
        if _norm(opt) == t_norm:
            return idx
    return None


def _handle_native_select(
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    val_str: str,
    find_el_js: str,
    llm_client=None,
    model_name: str = "qwen/qwen3.5-9b",
    candidate_context: str = "",
    qa_context: str = "",
) -> Tuple[bool, str]:
    """Обработка нативного <select> с фолбэком в LLM-подбор опции по вопросу."""
    for try_val in (val_str, val_str.lower(), val_str.capitalize()):
        try:
            loc.select_option(label=try_val, timeout=1200)
            return True, f"Selected '{val_str}'"
        except Exception:
            try:
                loc.select_option(value=try_val, timeout=800)
                return True, f"Selected '{val_str}'"
            except Exception:
                pass

    info = target_frame.evaluate(
        """(id) => {
""" + find_el_js + """
        const sel = _findAgentEl(id);
        if (!sel || !sel.options) return {ok: false, options: [], selectedText: ''};
        const opts = Array.from(sel.options).map((o, idx) => ({
            idx,
            text: (o.text || o.value || '').trim().replace(/\\s+/g, ' '),
            value: (o.value || '').trim(),
            disabled: !!o.disabled,
        }));
        const cur = sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]
            ? (sel.options[sel.selectedIndex].text || sel.options[sel.selectedIndex].value || '').trim()
            : '';
        return {ok: true, options: opts, selectedText: cur};
    }""",
        eid,
    )
    if not isinstance(info, dict) or not info.get("ok"):
        return False, f"Option '{val_str}' not found in <select>."

    raw_opts = [o for o in (info.get("options") or []) if o.get("text") and not o.get("disabled")]
    opt_texts = [o["text"] for o in raw_opts]

    picked_pos = _find_exact_match_index(opt_texts, val_str)
    if picked_pos is None and llm_client is not None and opt_texts:
        llm_res = _llm_pick_dropdown_option(
            client=llm_client,
            model_name=model_name,
            field_label=target_el.get("label") or "",
            requested_value=val_str,
            options=opt_texts,
            candidate_context=candidate_context,
            qa_context=qa_context,
        )
        picked_pos = llm_res.get("matched_index")
    if picked_pos is None and llm_client is None:
        picked_pos = _fallback_match_index(opt_texts, val_str)

    if picked_pos is not None and 0 <= picked_pos < len(raw_opts):
        chosen = raw_opts[picked_pos]
        applied = target_frame.evaluate(
            """([id, optIdx]) => {
""" + find_el_js + """
            const sel = _findAgentEl(id);
            if (!sel || !sel.options || !sel.options[optIdx]) return false;
            sel.selectedIndex = optIdx;
            sel.value = sel.options[optIdx].value;
            sel.dispatchEvent(new Event('input', {bubbles: true}));
            sel.dispatchEvent(new Event('change', {bubbles: true}));
            return sel.selectedIndex === optIdx;
        }""",
            [eid, chosen["idx"]],
        )
        if applied:
            return True, f"Selected '{chosen['text']}'"

    sample_hint = f" Available options: {opt_texts[:25]}" if opt_texts else ""
    return False, f"Option '{val_str}' not found in <select>.{sample_hint}"


def select_dropdown_option(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    val_str: str,
    *,
    find_el_js: str,
    llm_client=None,
    model_name: str = "qwen/qwen3.5-9b",
    candidate_context: str = "",
    qa_context: str = "",
) -> Tuple[bool, str]:
    """
    Поэтапный универсальный выбор пункта в нативном <select> или кастомном выпадающем списке.
    """
    f_tag = (target_el.get("tag") or "").lower()
    val_str = str(val_str or "").strip()
    if not val_str:
        return False, "Empty option value"

    if f_tag == "select":
        return _handle_native_select(
            target_frame=target_frame,
            loc=loc,
            eid=eid,
            target_el=target_el,
            val_str=val_str,
            find_el_js=find_el_js,
            llm_client=llm_client,
            model_name=model_name,
            candidate_context=candidate_context,
            qa_context=qa_context,
        )

    field_label = (target_el.get("label") or target_el.get("placeholder") or "").strip()

    def _read_trigger_state() -> dict:
        try:
            st = target_frame.evaluate(
                """(id) => {
""" + find_el_js + """
                const el = _findAgentEl(id);
                if (!el) return {};
                const placeholderRe = /^(select|choose|none|--|no selection|bitte wahlen|bitte wählen|выберите|выбрать|wybierz|sélectionner|seleccionar|kies|\\?)/i;
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = window.getComputedStyle(n);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                const isFloatingList = (n) => {
                    if (!isVis(n) || n.closest('nav, header, footer')) return false;
                    const tag = (n.tagName || '').toLowerCase();
                    if (tag === 'ul') {
                        const pos = window.getComputedStyle(n).position;
                        const role = (n.getAttribute('role') || '').toLowerCase();
                        const cls = (typeof n.className === 'string' ? n.className : '').toLowerCase();
                        if (role === 'listbox' || role === 'menu' || cls.includes('listbox') || cls.includes('dropdown') || cls.includes('menu') || cls.includes('country-list')) {
                            return true;
                        }
                        return (pos === 'absolute' || pos === 'fixed') && !!n.querySelector('li, [role="option"]');
                    }
                    return true;
                };
                let txt = (el.innerText || el.textContent || el.value || '').trim().replace(/\\s+/g, ' ');
                // React-Select / custom wrapper chip: input.value часто пуст, а выбранное значение в соседнем singleValue
                let hasChip = false;
                const wrap = el.closest('[class*="control" i], [class*="select" i], [class*="combobox" i], [class*="dropdown" i], .iti, .react-tel-input, .PhoneInput') || el.parentElement;
                if (!txt && wrap) {
                    const chip = wrap.querySelector('[class*="single-value" i], [class*="singleValue" i], [class*="selected-value" i], [class*="selectedValue" i], .iti__selected-dial-code, .selected-flag[title]');
                    if (chip && isVis(chip)) {
                        const cTxt = (chip.innerText || chip.textContent || chip.getAttribute('title') || '').trim().replace(/\\s+/g, ' ');
                        if (cTxt && !placeholderRe.test(cTxt)) {
                            txt = cTxt;
                            hasChip = true;
                        }
                    }
                }
                if (!txt && el.getAttribute('title')) {
                    txt = (el.getAttribute('title') || '').trim();
                }
                const hasPh = el.hasAttribute('data-placeholder') || !!el.querySelector('[data-placeholder]') || !txt || placeholderRe.test(txt);
                const ctrlId = el.getAttribute('aria-controls') || el.getAttribute('aria-owns') || '';
                const ctrlEl = ctrlId ? _getByIdDeep(ctrlId, el.getRootNode ? el.getRootNode() : document) : null;
                const ctrlVis = !!(ctrlEl && ctrlEl.offsetWidth > 0 && ctrlEl.offsetHeight > 0);
                const anyListboxVisible = _queryAllDeep('[role="listbox"], [data-radix-select-viewport], [data-radix-popper-content-wrapper], .iti__country-list, .country-list, ul').some(isFloatingList);
                const expanded = el.getAttribute('aria-expanded') === 'true' || el.getAttribute('data-state') === 'open' || ctrlVis;
                const r = el.getBoundingClientRect();
                const isTextInput = (el.tagName.toLowerCase() === 'input' && (el.type || '').toLowerCase() !== 'button');
                return {
                    text: txt,
                    value: (el.value || '').trim(),
                    isPlaceholder: hasPh,
                    expanded: expanded,
                    anyListboxVisible: anyListboxVisible,
                    controlsId: ctrlId,
                    isTextInput: isTextInput,
                    hasChip: hasChip,
                    isAgentSelected: el.getAttribute('data-agent-selected') === '1',
                    rect: {left: r.left, top: r.top, right: r.right, bottom: r.bottom},
                };
            }""",
                eid,
            )
            return st if isinstance(st, dict) else {}
        except Exception:
            return {}

    before_st = _read_trigger_state()
    before_text = before_st.get("text", "")
    already_committed = (not before_st.get("isTextInput")) or before_st.get("hasChip") or before_st.get("isAgentSelected")
    if already_committed and before_text and not before_st.get("isPlaceholder") and before_text.lower() == val_str.lower():
        return True, f"Already selected '{val_str}'"

    def _clear_and_isolate_tags():
        try:
            target_frame.evaluate(
                """() => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-dd-pre], [data-agent-dd-active], [data-agent-search-target], [data-agent-select-target], [data-agent-opt-idx]')
                    .forEach(n => {
                        n.removeAttribute('data-agent-dd-pre');
                        n.removeAttribute('data-agent-dd-active');
                        n.removeAttribute('data-agent-search-target');
                        n.removeAttribute('data-agent-select-target');
                        n.removeAttribute('data-agent-opt-idx');
                    });
            }"""
            )
        except Exception:
            pass

    def _mark_pre_dropdowns():
        try:
            target_frame.evaluate(
                """() => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-dd-pre], [data-agent-dd-active]')
                    .forEach(n => { n.removeAttribute('data-agent-dd-pre'); n.removeAttribute('data-agent-dd-active'); });
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = window.getComputedStyle(n);
                    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05;
                };
                _queryAllDeep('[role="listbox"], [data-radix-select-viewport], [data-radix-popper-content-wrapper], [role="menu"], [class*="listbox" i], [class*="menu" i], [class*="dropdown" i], [class*="popover" i], .iti__country-list, .country-list, ul')
                    .forEach(c => { if (isVis(c)) c.setAttribute('data-agent-dd-pre', '1'); });
            }"""
            )
        except Exception:
            pass

    def _isolate_dropdown_container() -> bool:
        isolated = target_frame.evaluate(
            """([id, ctrlId]) => {
""" + find_el_js + """
            _queryAllDeep('[data-agent-dd-active]').forEach(n => n.removeAttribute('data-agent-dd-active'));
            const isVis = (n) => {
                if (!n) return false;
                const r = n.getBoundingClientRect();
                if (r.width < 24 || r.height < 16) return false;
                const st = window.getComputedStyle(n);
                return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
            };
            const el = _findAgentEl(id);
            const tRect = el ? el.getBoundingClientRect() : {left: 0, top: 0, right: 0, bottom: 0};

            if (ctrlId) {
                const ctrl = _getByIdDeep(ctrlId, el && el.getRootNode ? el.getRootNode() : document);
                if (ctrl && isVis(ctrl)) {
                    ctrl.setAttribute('data-agent-dd-active', '1');
                    return {ok: true, mode: 'aria-controls'};
                }
            }

            const optSel = '[role="option"], [role="menuitem"], li, [class*="option" i], [class*="country" i]';
            const candidates = _queryAllDeep(
                '[role="listbox"], [data-radix-select-viewport], [data-radix-popper-content-wrapper], [role="menu"], ' +
                '[class*="listbox" i], [class*="menu" i], [class*="dropdown" i], [class*="popover" i], [class*="popup" i], .iti__country-list, .country-list, ul'
            ).filter(c => {
                if (!isVis(c) || c.closest('nav, header, footer')) return false;
                if (el && c.contains(el) && !c.querySelector('[role="option"], [class*="option" i]')) return false;
                const tag = (c.tagName || '').toLowerCase();
                if (tag === 'ul') {
                    const role = (c.getAttribute('role') || '').toLowerCase();
                    const cls = (typeof c.className === 'string' ? c.className : '').toLowerCase();
                    const isExplicitDd = (
                        role === 'listbox' || role === 'menu' ||
                        cls.includes('listbox') || cls.includes('dropdown') || cls.includes('menu') ||
                        cls.includes('popover') || cls.includes('popup') || cls.includes('country-list')
                    );
                    if (!isExplicitDd) {
                        const pos = window.getComputedStyle(c).position;
                        const isFloating = (pos === 'absolute' || pos === 'fixed');
                        if (!isFloating && c.hasAttribute('data-agent-dd-pre')) return false;
                        // Для статических списков-тегов вне поля требуется позиция рядом/внутри или свежесть
                        if (!isFloating) return false;
                    }
                }
                return !!c.querySelector(optSel);
            });

            if (candidates.length === 0) return {ok: false};

            // Приоритет 1: вновь появившиеся после взаимодействия контейнеры
            const fresh = candidates.filter(c => !c.hasAttribute('data-agent-dd-pre'));
            const pool = fresh.length ? fresh : candidates;

            const distToTrigger = (c) => {
                const r = c.getBoundingClientRect();
                const dy = Math.min(Math.abs(r.top - tRect.bottom), Math.abs(tRect.top - r.bottom), Math.abs(r.top - tRect.top));
                const dx = Math.abs(r.left - tRect.left);
                const roleBonus = (c.getAttribute('role') === 'listbox' || c.hasAttribute('data-radix-select-viewport')) ? -200 : 0;
                return dy * 2 + dx + roleBonus;
            };
            pool.sort((a, b) => distToTrigger(a) - distToTrigger(b));
            pool[0].setAttribute('data-agent-dd-active', '1');
            return {ok: true, mode: fresh.length ? 'fresh' : 'proximity'};
        }""",
            [eid, before_st.get("controlsId", "")],
        )
        return isinstance(isolated, dict) and bool(isolated.get("ok"))

    def _open_and_isolate_dropdown(click_trigger: bool = True) -> bool:
        _mark_pre_dropdowns()
        if click_trigger:
            cur_st = _read_trigger_state()
            if not cur_st.get("expanded"):
                try:
                    loc.click(timeout=2000)
                except Exception:
                    try:
                        loc.click(timeout=1500, force=True)
                    except Exception:
                        target_frame.evaluate(
                            "(id) => {\n" + find_el_js + "\n_findAgentEl(id)?.click();\n}",
                            eid,
                        )
                active_page.wait_for_timeout(450)
        return _isolate_dropdown_container()

    def _find_search_input() -> bool:
        try:
            res = target_frame.evaluate(
                """([id, ctrlId]) => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-search-target]').forEach(n => n.removeAttribute('data-agent-search-target'));
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(n);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                };
                const el = _findAgentEl(id);
                if (el && ((el.tagName.toLowerCase() === 'input' && (el.type || '').toLowerCase() !== 'button') || el.isContentEditable)) {
                    el.setAttribute('data-agent-search-target', '1');
                    return true;
                }
                const activeBox = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                if (activeBox) {
                    const inp = activeBox.querySelector('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), [role="searchbox"]');
                    if (inp && isVis(inp)) {
                        inp.setAttribute('data-agent-search-target', '1');
                        return true;
                    }
                }
                if (el) {
                    const wrap = el.closest('[class*="control" i], [class*="select" i], [class*="combobox" i], [class*="dropdown" i]');
                    if (wrap) {
                        const wInp = wrap.querySelector('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), [role="searchbox"]');
                        if (wInp && isVis(wInp)) {
                            wInp.setAttribute('data-agent-search-target', '1');
                            return true;
                        }
                    }
                }
                let active = document.activeElement;
                while (active && active.shadowRoot && active.shadowRoot.activeElement) {
                    active = active.shadowRoot.activeElement;
                }
                if (active && active !== document.body && ((active.tagName || '').toLowerCase() === 'input' || active.getAttribute('role') === 'searchbox') && isVis(active)) {
                    active.setAttribute('data-agent-search-target', '1');
                    return true;
                }
                return false;
            }""",
                [eid, before_st.get("controlsId", "")],
            )
            return bool(res)
        except Exception:
            return False

    def _clear_search_input_react_safe():
        if not _find_search_input():
            return
        s_loc = target_frame.locator('[data-agent-search-target="1"]').first
        try:
            s_loc.click(timeout=1200)
            s_loc.press("ControlOrMeta+a")
            s_loc.press("Backspace")
            s_loc.fill("", timeout=1000)
        except Exception:
            pass
        try:
            target_frame.evaluate(
                """() => {
""" + find_el_js + """
                const inp = _queryAllDeep('[data-agent-search-target="1"]')[0];
                if (!inp) return;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
                if (setter) setter.call(inp, '');
                else inp.value = '';
                inp.dispatchEvent(new Event('input', {bubbles: true}));
                inp.dispatchEvent(new Event('change', {bubbles: true}));
            }"""
            )
        except Exception:
            pass
        active_page.wait_for_timeout(350)

    def _type_search_query(query_str: str) -> bool:
        if not _find_search_input():
            return False
        s_loc = target_frame.locator('[data-agent-search-target="1"]').first
        try:
            s_loc.click(timeout=1500)
            s_loc.fill("", timeout=1000)
            s_loc.type(query_str, delay=25, timeout=2500)
            active_page.wait_for_timeout(450)
            return True
        except Exception:
            return False

    def _collect_options_from_active_dropdown() -> List[str]:
        try:
            res = target_frame.evaluate(
                """() => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-opt-idx]').forEach(n => n.removeAttribute('data-agent-opt-idx'));
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(n);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                };
                const findScrollable = (root) => {
                    if (!root) return root;
                    if (root.scrollHeight > root.clientHeight + 4) {
                        const ov = window.getComputedStyle(root).overflowY;
                        if (ov === 'auto' || ov === 'scroll' || ov === 'overlay' || root.scrollTop > 0) return root;
                    }
                    const inner = Array.from(root.querySelectorAll('*')).find(n => {
                        if (n.scrollHeight <= n.clientHeight + 4) return false;
                        const ov = window.getComputedStyle(n).overflowY;
                        return ov === 'auto' || ov === 'scroll' || ov === 'overlay';
                    });
                    return inner || root;
                };

                let lb = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                if (!lb || !isVis(lb)) {
                    const fallbacks = _queryAllDeep('[role="listbox"], [data-radix-select-viewport], .iti__country-list, .country-list').filter(isVis);
                    lb = fallbacks.length ? fallbacks[fallbacks.length - 1] : null;
                }
                if (!lb) return [];

                const scroller = findScrollable(lb);
                if (scroller && scroller.scrollHeight > scroller.clientHeight + 4) {
                    scroller.scrollTop = 0;
                }

                const options = [];
                const seen = new Set();
                const optSel = '[role="option"], [role="menuitem"], li, button, [class*="option" i], [class*="country" i]';
                for (let step = 0; step < 60; step++) {
                    const nodes = Array.from(lb.querySelectorAll(optSel)).filter(n => {
                        if (!isVis(n)) return false;
                        if (n.tagName.toLowerCase() === 'input') return false;
                        // Исключаем обёртку, внутри которой лежат дочерние option-узлы
                        if (n.querySelector('[role="option"], [class*="option" i], li')) return false;
                        return true;
                    });
                    for (const node of nodes) {
                        const txt = (node.innerText || node.textContent || '').trim().replace(/\\s+/g, ' ');
                        if (!txt || txt.length > 120) continue;
                        if (!seen.has(txt)) {
                            seen.add(txt);
                            node.setAttribute('data-agent-opt-idx', String(options.length));
                            options.push(txt);
                            if (options.length >= 80) return options;
                        }
                    }
                    if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 4) break;
                    const prevTop = scroller.scrollTop;
                    const stepPx = Math.max(200, Math.floor((scroller.clientHeight || 250) * 0.8));
                    scroller.scrollTop = prevTop + stepPx;
                    if (scroller.scrollTop === prevTop) break;
                }
                return options;
            }"""
            )
            return res if isinstance(res, list) else []
        except Exception:
            return []

    def _is_verified(st_after: dict, chosen_text: str) -> bool:
        if not st_after:
            return True
        after_text = st_after.get("text", "")
        after_val = st_after.get("value", "")
        text_changed = (after_text != before_text) or (after_val != before_st.get("value", ""))
        after_tokens = set(_norm_tokens(f"{after_text} {after_val}"))
        val_tokens = _norm_tokens(val_str)
        chosen_tokens = _norm_tokens(chosen_text)
        matches_chosen = bool(chosen_tokens and all(t in after_tokens for t in chosen_tokens)) or bool(
            val_tokens and all(t in after_tokens for t in val_tokens)
        )
        closed_cleanly = (not st_after.get("expanded")) or (not st_after.get("anyListboxVisible"))
        if not st_after.get("isPlaceholder") and (matches_chosen or (text_changed and closed_cleanly)):
            return True
        if closed_cleanly and text_changed:
            return True
        return False

    def _click_and_verify_option(opt_idx: int, chosen_text: str) -> Tuple[bool, dict]:
        marked = target_frame.evaluate(
            """(idx) => {
""" + find_el_js + """
            _queryAllDeep('[data-agent-select-target]').forEach(n => n.removeAttribute('data-agent-select-target'));
            const node = _queryAllDeep(`[data-agent-opt-idx="${idx}"]`)[0];
            if (!node) return false;
            node.scrollIntoView({block: 'center'});
            node.setAttribute('data-agent-select-target', '1');
            return true;
        }""",
            opt_idx,
        )
        if not marked:
            return False, {}

        opt_loc = target_frame.locator('[data-agent-select-target="1"]').first
        try:
            opt_loc.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass

        click_ok = False
        for force_flag in (False, True):
            try:
                opt_loc.click(timeout=2000, force=force_flag)
                click_ok = True
                break
            except Exception:
                pass
        if not click_ok:
            try:
                target_frame.evaluate(
                    """() => {
""" + find_el_js + """
                    const o = _queryAllDeep('[data-agent-select-target="1"]')[0];
                    if (!o) return;
                    o.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new PointerEvent('pointerup', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                    o.click();
                }"""
                )
            except Exception:
                pass

        active_page.wait_for_timeout(350)
        after_st = _read_trigger_state()
        if not _is_verified(after_st, chosen_text):
            try:
                target_frame.evaluate(
                    """() => {
""" + find_el_js + """
                    const o = _queryAllDeep('[data-agent-select-target="1"]')[0];
                    if (!o) return;
                    o.focus && o.focus();
                    o.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new PointerEvent('pointerup', {bubbles: true, cancelable: true}));
                    o.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                    o.click();
                }"""
                )
                active_page.wait_for_timeout(200)
                after_st = _read_trigger_state()
                if not _is_verified(after_st, chosen_text):
                    active_page.keyboard.press("Enter")
                    active_page.wait_for_timeout(250)
                    after_st = _read_trigger_state()
            except Exception:
                pass

        if _is_verified(after_st, chosen_text):
            # Отложенная проверка против мгновенного сброса React/валидацией формы
            active_page.wait_for_timeout(450)
            settled_st = _read_trigger_state()
            if _is_verified(settled_st, chosen_text):
                try:
                    target_frame.evaluate(
                        "(id) => {\n" + find_el_js + "\n_findAgentEl(id)?.setAttribute('data-agent-selected', '1');\n}",
                        eid,
                    )
                except Exception:
                    pass
                return True, settled_st
            return False, settled_st
        return False, after_st

    def _search_and_collect(query_str: str) -> Tuple[bool, List[str], List[str]]:
        """Вводит поисковый запрос, ждёт появления асинхронного списка, изолирует его и собирает опции."""
        if not _type_search_query(query_str):
            return False, [], []
        for attempt in range(5):
            _isolate_dropdown_container()
            collected = _collect_options_from_active_dropdown()
            real = [o for o in collected if not _is_placeholder_or_empty_marker(o)]
            if real:
                return True, collected, real
            if attempt < 4:
                active_page.wait_for_timeout(250)
        return True, [], []

    try:
        # Стадия 1: Открываем и изолируем контейнер выпадающего списка
        _open_and_isolate_dropdown(click_trigger=True)

        # Стадия 2: Сначала читаем реальные опции без поиска (чтобы не сломать короткие списки вроде English Level)
        raw_collected = _collect_options_from_active_dropdown()
        real_options = [o for o in raw_collected if not _is_placeholder_or_empty_marker(o)]
        had_initial_options = bool(real_options)

        search_used = False
        exact_idx = _find_exact_match_index(raw_collected, val_str) if real_options else None

        # Если точного совпадения нет и список пуст либо очень длинный (>= 15, например Country / Phone code), пробуем поиск
        if exact_idx is None and (not real_options or len(real_options) >= 15):
            typed_ok, filtered_collected, filtered_real = _search_and_collect(val_str)
            if not typed_ok:
                filtered_collected, filtered_real = [], []
            else:
                search_used = True
            if filtered_real:
                raw_collected = filtered_collected
                real_options = filtered_real
                exact_idx = _find_exact_match_index(raw_collected, val_str)
            elif typed_ok:
                # Поиск дал 'No options' — сбрасываем React-safe способом, чтобы увидеть полный список (или попробовать city-хинт)
                _clear_search_input_react_safe()
                _isolate_dropdown_container()
                raw_collected = _collect_options_from_active_dropdown()
                real_options = [o for o in raw_collected if not _is_placeholder_or_empty_marker(o)]
                exact_idx = _find_exact_match_index(raw_collected, val_str)

                # Если поле — асинхронный autocomplete (изначально пустое) и по запросу (например, страна вместо города) 0 опций —
                # просим LLM предложить альтернативный поисковый запрос (например, город из профиля кандидата).
                if not real_options and before_st.get("isTextInput") and llm_client is not None:
                    alt_hint = _llm_suggest_autocomplete_query(
                        client=llm_client,
                        model_name=model_name,
                        field_label=field_label,
                        failed_query=val_str,
                        candidate_context=candidate_context,
                        qa_context=qa_context,
                    )
                    if alt_hint:
                        _, hint_collected, hint_real = _search_and_collect(alt_hint)
                        if hint_real:
                            raw_collected = hint_collected
                            real_options = hint_real
                            exact_idx = _find_exact_match_index(raw_collected, alt_hint)

        # Стадия 3: Семантический подбор опции (точное совпадение -> LLM -> оффлайн-фолбэк)
        chosen_raw_idx: Optional[int] = exact_idx
        if chosen_raw_idx is None and real_options:
            if llm_client is not None:
                llm_res = _llm_pick_dropdown_option(
                    client=llm_client,
                    model_name=model_name,
                    field_label=field_label,
                    requested_value=val_str,
                    options=real_options,
                    candidate_context=candidate_context,
                    qa_context=qa_context,
                )
                m_idx = llm_res.get("matched_index")
                if m_idx is not None:
                    chosen_raw_idx = raw_collected.index(real_options[m_idx])
                elif llm_res.get("search_hint") and not search_used:
                    hint_q = str(llm_res["search_hint"]).strip()
                    if hint_q:
                        _, hint_collected, hint_real = _search_and_collect(hint_q)
                        if hint_real:
                            raw_collected = hint_collected
                            real_options = hint_real
                            llm_res2 = _llm_pick_dropdown_option(
                                client=llm_client,
                                model_name=model_name,
                                field_label=field_label,
                                requested_value=val_str,
                                options=real_options,
                                candidate_context=candidate_context,
                                qa_context=qa_context,
                            )
                            m_idx2 = llm_res2.get("matched_index")
                            if m_idx2 is not None:
                                chosen_raw_idx = raw_collected.index(real_options[m_idx2])
            else:
                fb_idx = _fallback_match_index(real_options, val_str)
                if fb_idx is not None:
                    chosen_raw_idx = raw_collected.index(real_options[fb_idx])

        # Стадия 4: Клик и двухфазная анти-сброс верификация
        if chosen_raw_idx is not None and 0 <= chosen_raw_idx < len(raw_collected):
            chosen_text = raw_collected[chosen_raw_idx]
            ok_sel, after_st = _click_and_verify_option(chosen_raw_idx, chosen_text)
            if ok_sel:
                return True, f"Selected '{chosen_text}'"

            # Если выбор сбросился («через мгновение пропал») — одна повторная попытка переоткрыть и выбрать
            _open_and_isolate_dropdown(click_trigger=True)
            retry_collected = _collect_options_from_active_dropdown()
            retry_idx = _find_exact_match_index(retry_collected, chosen_text)
            if retry_idx is not None:
                ok_retry, after_st = _click_and_verify_option(retry_idx, retry_collected[retry_idx])
                if ok_retry:
                    return True, f"Selected '{retry_collected[retry_idx]}'"

            try:
                active_page.keyboard.press("Escape")
                active_page.wait_for_timeout(150)
            except Exception:
                pass
            opts_hint = f" Available options ({len(real_options)}): {real_options[:20]}" if real_options else ""
            return False, f"Clicked '{chosen_text}' but selection did not stick (field still shows '{after_st.get('text', '')}').{opts_hint}"

        # Опция не найдена
        try:
            active_page.keyboard.press("Escape")
            active_page.wait_for_timeout(150)
        except Exception:
            pass
        report_opts = real_options if real_options else raw_collected
        if search_used and not had_initial_options and not report_opts:
            return (
                False,
                f"Typed '{val_str}' into autocomplete field, but 0 dropdown options appeared. "
                f"Try searching by a specific city name from candidate profile (e.g. 'Da Nang', 'Ho Chi Minh', 'Hanoi') or 'Remote' instead.",
            )
        opts_hint = f" Available options ({len(report_opts)}): {report_opts[:25]}" if report_opts else ""
        return False, f"Option '{val_str}' not found in visible dropdown.{opts_hint}"
    finally:
        _clear_and_isolate_tags()
