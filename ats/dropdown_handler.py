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
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from core.llm import parse_general_json, safe_chat_completion


_NO_OPTIONS_MARKERS = (
    "no options",
    "no results",
    "nothing found",
    "no matches",
    "loading",
    "searching",
    "загрузка",
    "поиск",
    "нет вариантов",
    "ничего не найдено",
    "type to search",
)


def _is_placeholder_or_empty_marker(text: str) -> bool:
    low = re.sub(r"\s+", " ", (text or "").replace("\u2026", "...").strip()).lower()
    if not low:
        return True
    return any(m == low or low.startswith(m) for m in _NO_OPTIONS_MARKERS)


def _norm_tokens(s: str) -> List[str]:
    return [t for t in re.sub(r"[()]+", " ", (s or "").lower()).split() if t]


_LLM_OPTIONS_CHUNK_SIZE = 150
_LLM_OPTIONS_MAX_SCAN = 600
_EXTRA_CHAR_FOLD = str.maketrans({
    "đ": "d",
    "Đ": "d",
    "ø": "o",
    "Ø": "o",
    "ł": "l",
    "Ł": "l",
    "ß": "ss",
    "æ": "ae",
    "Æ": "ae",
    "œ": "oe",
    "Œ": "oe",
})


def _normalize_option_text(s: str) -> str:
    """Нормализует текст опции со снятием диакритики (Đà Nẵng -> da nang, São Paulo -> sao paulo)."""
    raw = (s or "").translate(_EXTRA_CHAR_FOLD)
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", re.sub(r"[()]+", " ", stripped.lower())).strip()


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
    Для длинных списков (>150 опций) сканирует чанками, не отбрасывая хвост списка.
    """
    if not client or not options:
        return {"matched_index": None, "search_hint": None, "reasoning": "No LLM client or options"}

    cand_block = (candidate_context or "")[:1500]
    qa_block = (qa_context or "")[:1500]
    scan_opts = options[:_LLM_OPTIONS_MAX_SCAN]
    last_result: Dict[str, Any] = {"matched_index": None, "search_hint": None, "reasoning": "No match found"}

    for chunk_start in range(0, len(scan_opts), _LLM_OPTIONS_CHUNK_SIZE):
        chunk = scan_opts[chunk_start:chunk_start + _LLM_OPTIONS_CHUNK_SIZE]
        numbered = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(chunk))
        chunk_note = (
            f" (part {chunk_start // _LLM_OPTIONS_CHUNK_SIZE + 1}/"
            f"{(len(scan_opts) + _LLM_OPTIONS_CHUNK_SIZE - 1) // _LLM_OPTIONS_CHUNK_SIZE}, "
            f"if none in this slice match, return matched_index: null so the next slice is checked)"
            if len(scan_opts) > _LLM_OPTIONS_CHUNK_SIZE
            else ""
        )

        prompt = f"""You are a precise semantic form-filling assistant for a job application dropdown.
Select the SINGLE best matching option from the REAL AVAILABLE OPTIONS below{chunk_note}.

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
   - Requested a country name for Phone Country Code -> pick the matching option with its country name and/or dial code (e.g. "Country (+CC)").
   - Requested "5 years" -> pick "4-6 years" or "5+ years" if present.
   - If the field is a country/location dropdown and the candidate's preferred country does not exist (e.g. EU-only list), return null unless the candidate context explicitly names a valid country in the list.
2. NEVER invent an index outside 0..{len(chunk) - 1}.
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
                if isinstance(idx, int) and 0 <= idx < len(chunk):
                    global_idx = chunk_start + idx
                    return {
                        "matched_index": global_idx,
                        "matched_option": options[global_idx],
                        "search_hint": parsed.get("search_hint"),
                        "reasoning": parsed.get("reasoning", ""),
                    }
                last_result = {
                    "matched_index": None,
                    "matched_option": None,
                    "search_hint": parsed.get("search_hint"),
                    "reasoning": parsed.get("reasoning", ""),
                }
        except Exception as e_llm:
            print(f"[Dropdown LLM] Ошибка семантического подбора опции: {e_llm}")
            return {"matched_index": None, "search_hint": None, "reasoning": "LLM parse failed"}

    return last_result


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
- If "{failed_query}" was a country name and the location picker only lists cities, suggest the candidate's city name from the profile or "Remote".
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
        print(f"[Dropdown LLM] Ошибка подбора поискового запроса autocomplete: {e_llm}")
    return None


def _fallback_match_index(options: List[str], target_val: str) -> Optional[int]:
    """Детерминированное точное/префиксное сопоставление, когда LLM-клиент не передан (оффлайн-тесты)."""
    t_norm = _normalize_option_text(target_val)
    if not t_norm:
        return None
    tokens = [t for t in t_norm.split(" ") if t]

    best_idx = None
    best_score = 0
    for idx, opt in enumerate(options):
        o_norm = _normalize_option_text(opt)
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
    t_norm = _normalize_option_text(target_val)
    if not t_norm:
        return None
    for idx, opt in enumerate(options):
        if _normalize_option_text(opt) == t_norm:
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
    preferred_strategies: Optional[List[str]] = None,
    keep_open_on_in_progress: bool = False,
    meta_out: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """
    Поэтапный универсальный выбор пункта в нативном <select> или кастомном выпадающем списке.
    При передаче meta_out заполняет метаданные выбранной стратегии и промежуточного состояния.
    """
    f_tag = (target_el.get("tag") or "").lower()
    val_str = str(val_str or "").strip()
    if not val_str:
        if isinstance(meta_out, dict):
            meta_out.update({"strategy_id": "none", "in_progress": False, "opened_options": []})
        return False, "Empty option value"

    if f_tag == "select":
        ok_nat, msg_nat = _handle_native_select(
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
        if isinstance(meta_out, dict):
            meta_out.update({"strategy_id": "S1_native_select", "in_progress": False, "opened_options": []})
        return ok_nat, msg_nat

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
                // React-Select / custom wrapper chip: input.value часто пуст, а singleValue лежит на 1-3 уровня выше
                // (.select__value-container / .select__control), а не внутри .select__input-container.
                let hasChip = false;
                // Multi-select (react-select / select2): выбор рендерится чипами .multi-value / .select2-selection__choice, input.value остаётся пустым
                const chipSel = '[class*="single-value" i], [class*="singleValue" i], [class*="selected-value" i], [class*="selectedValue" i], [class*="multi-value" i], [class*="multiValue" i], .select2-selection__choice, .iti__selected-dial-code, .selected-flag[title]';
                const controlRoots = [];
                const explicitCtrl = el.closest('[class*="value-container" i], [class*="control" i], .select2-selection, .select2-container, .iti, .react-tel-input, .PhoneInput');
                if (explicitCtrl) controlRoots.push(explicitCtrl);
                let anc = el.parentElement;
                for (let depth = 0; depth < 4 && anc && anc !== document.body; depth++) {
                    controlRoots.push(anc);
                    anc = anc.parentElement;
                }
                // Чипы читаются ВСЕГДА: у multi-select (react-select / select2) выбор виден только по чипам,
                // а input.value и innerText триггера могут оставаться пустыми/плейсхолдером
                {
                    for (const root of controlRoots) {
                        // Корень с другими полями формы (несколько [data-agent-id]) — чипы в нём
                        // принадлежат чужим полям: не читаем (защита от подмены текста триггера
                        // чипами соседнего select, напр. у phone country-code picker).
                        // Исключение: Select2-обёртка (.select2-selection / .select2-container),
                        // внутри которой span[role=combobox] и input.select2-search__field — один контрол.
                        const isSelfSelect2 = root.matches && root.matches('.select2-selection, .select2-container');
                        const otherIds = new Set(Array.from(root.querySelectorAll('[data-agent-id]')).map(n => n.getAttribute('data-agent-id')));
                        if (otherIds.size > 1 && !isSelfSelect2) continue;
                        const seen = new Set();
                        const chipTexts = [];
                        for (const chip of root.querySelectorAll(chipSel)) {
                            if (!isVis(chip)) continue;
                            const cTxt = (chip.innerText || chip.textContent || chip.getAttribute('title') || '').replace(/^[×x\u00d7]\\s*/, '').trim().replace(/\\s+/g, ' ');
                            if (!cTxt || placeholderRe.test(cTxt) || seen.has(cTxt)) continue;
                            seen.add(cTxt);
                            chipTexts.push(cTxt);
                        }
                        if (chipTexts.length) {
                            // Мульти-select: склеиваем все чипы выбранных значений
                            txt = chipTexts.join(', ');
                            hasChip = true;
                            break;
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
        if isinstance(meta_out, dict):
            meta_out.update({"strategy_id": "S0_already_selected", "in_progress": False, "opened_options": []})
        return True, f"Already selected '{val_str}'"

    def _clear_and_isolate_tags():
        try:
            target_frame.evaluate(
                """() => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-dd-pre], [data-agent-dd-active], [data-agent-search-target], [data-agent-select-target], [data-agent-opt-idx], [data-agent-dd-scroller]')
                    .forEach(n => {
                        n.removeAttribute('data-agent-dd-pre');
                        n.removeAttribute('data-agent-dd-active');
                        n.removeAttribute('data-agent-search-target');
                        n.removeAttribute('data-agent-select-target');
                        n.removeAttribute('data-agent-opt-idx');
                        n.removeAttribute('data-agent-dd-scroller');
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

    def _dismiss_open_list() -> str:
        """Закрывает открытый список опций безопасно для модальных окон.

        Gotcha EPAM ApplyWizardModal: bare Escape внутри модала (dialog[open] /
        [aria-modal="true"] / [role="dialog"]) закрывает ВЕСЬ модал — форма теряется
        на этапе выбора в дропдауне. Внутри модала bare Escape НЕ жмётся: вместо него
        синтетические pointerdown/mousedown/pointerup/mouseup/click диспатчатся СТРОГО
        внутри модала — на нейтральный неинтерактивный элемент (структурное определение
        по tag/role/атрибутам, не по ключевым словам). События всплывают до document,
        outside-click-хендлер react-select закрывает список, а «клик по бэкдропу»
        хендлер модала не срабатывает (клик приходится на панель, а не на бэкдроп).
        Вне модала — прежнее поведение: keyboard.press("Escape").
        Возвращает пройденный путь: "escape" | "modal-click" | "modal-no-target".
        """
        path = "escape"
        try:
            res = target_frame.evaluate(
                """([id]) => {
""" + find_el_js + """
                    const isVis = (n) => {
                        if (!n) return false;
                        const r = n.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const s = window.getComputedStyle(n);
                        return s.display !== 'none' && s.visibility !== 'hidden';
                    };
                    const isInteractive = (n) => {
                        const tag = (n.tagName || '').toLowerCase();
                        const role = (n.getAttribute('role') || '').toLowerCase();
                        const type = (n.getAttribute('type') || '').toLowerCase();
                        return ['button', 'a', 'input', 'textarea', 'select', 'label', 'summary'].includes(tag)
                            || ['button', 'link', 'checkbox', 'radio', 'switch', 'tab', 'option', 'combobox'].includes(role)
                            || n.isContentEditable
                            || (tag === 'input' && ['checkbox', 'radio', 'submit', 'button', 'file'].includes(type));
                    };
                    const panelish = (n) => ['div', 'section', 'main', 'article', 'form'].includes((n.tagName || '').toLowerCase());
                    const anchors = [];
                    const dd = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                    const el = _findAgentEl(id);
                    if (dd) anchors.push(dd);
                    if (el) anchors.push(el);
                    let modal = null;
                    for (const a of anchors) {
                        modal = a && a.closest('dialog[open], [aria-modal="true"], [role="dialog"]');
                        if (modal) break;
                    }
                    if (!modal) return {path: 'escape'};
                    let clickTarget = null;
                    if (modal.tagName === 'DIALOG') {
                        // Нативный <dialog> не закрывается кликом внутри себя — корень безопасен
                        clickTarget = modal;
                    } else {
                        const r = modal.getBoundingClientRect();
                        const coversViewport = r.width >= 0.9 * window.innerWidth && r.height >= 0.9 * window.innerHeight;
                        if (!coversViewport) {
                            clickTarget = modal;
                        } else {
                            // role=dialog на весь вьюпорт = оверлей/бэкдроп: кликаем только во внутреннюю панель,
                            // НИКОГДА на сам оверлей (хендлер «закрытия по клику на фон» сработает иначе)
                            clickTarget = Array.from(modal.children).find(n => panelish(n) && !isInteractive(n) && isVis(n)) || null;
                            if (!clickTarget) {
                                // Первый безопасный неинтерактивный предок между якорем дропдауна и корнем модала
                                for (const a of anchors) {
                                    let p = a && a.parentElement;
                                    while (p && p !== modal) {
                                        if (!isInteractive(p) && isVis(p)) { clickTarget = p; break; }
                                        p = p.parentElement;
                                    }
                                    if (clickTarget) break;
                                }
                            }
                        }
                    }
                    if (!clickTarget) return {path: 'modal-no-target'};
                    const opts = {bubbles: true, cancelable: true};
                    clickTarget.dispatchEvent(new PointerEvent('pointerdown', opts));
                    clickTarget.dispatchEvent(new MouseEvent('mousedown', opts));
                    clickTarget.dispatchEvent(new PointerEvent('pointerup', opts));
                    clickTarget.dispatchEvent(new MouseEvent('mouseup', opts));
                    clickTarget.dispatchEvent(new MouseEvent('click', opts));
                    return {path: 'modal-click'};
                }""",
                [eid],
            )
            if isinstance(res, dict) and res.get("path"):
                path = str(res.get("path"))
        except Exception:
            path = "escape"
        if path == "escape":
            try:
                active_page.keyboard.press("Escape")
            except Exception:
                pass
        elif path == "modal-no-target":
            print("[Dropdown] Модал найден, безопасная цель клика не найдена — bare Escape пропущен, список мог остаться открытым")
        else:
            print("[Dropdown] Список закрыт синтетическим кликом внутри модала — модал не затронут")
        if isinstance(meta_out, dict):
            meta_out["dismiss_path"] = path
        try:
            active_page.wait_for_timeout(150)
        except Exception:
            pass
        return path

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

    def _detect_dropdown_profile() -> Dict[str, Any]:
        """
        Определяет тип открытого выпадающего меню по реальному DOM:
        - 'scrollable_long_list': опции не влазят в отведённый экран — внутри контейнера есть
          скроллящийся список (такие списки нужно прокручивать ВНУТРИ контейнера опций);
        - 'searchable_combobox': список сопровождается поисковым полем (фильтр по вводу);
        - 'short_static_list': все опции умещаются в контейнере, прокрутка не нужна.
        Возвращает профиль для meta_out: тип, скроллящийся ли список, число опций и видимых опций.
        """
        try:
            res = target_frame.evaluate(
                """() => {
""" + find_el_js + """
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(n);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                };
                // Скроллер может быть сам список, его потомок ИЛИ его предок-обёртка (например .dropdown__menu)
                const findScrollable = (root) => {
                    if (!root) return null;
                    const isScrollable = (n) => {
                        if (n.scrollHeight <= n.clientHeight + 4) return false;
                        const ov = window.getComputedStyle(n).overflowY;
                        return ov === 'auto' || ov === 'scroll' || ov === 'overlay' || n.scrollTop > 0;
                    };
                    let cur = root;
                    while (cur && cur !== document.body && cur.nodeType === 1 && cur.clientHeight <= window.innerHeight * 0.95) {
                        if (isScrollable(cur)) return cur;
                        cur = cur.parentElement;
                    }
                    return Array.from(root.querySelectorAll('*')).find(isScrollable) || null;
                };
                let lb = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                if (!lb || !isVis(lb)) {
                    const fb = _queryAllDeep('[role="listbox"], [data-radix-select-viewport], [role="menu"], .iti__country-list, .country-list').filter(isVis);
                    lb = fb.length ? fb[fb.length - 1] : null;
                }
                if (!lb) return {type: 'unknown', scrollable: false, options_total: 0, visible_options: 0, has_search: false};
                const scroller = findScrollable(lb);
                const scrollable = !!scroller;
                const optNodes = Array.from(lb.querySelectorAll('[role="option"], [role="menuitem"], li, [class*="option" i]')).filter(isVis);
                const lbRect = lb.getBoundingClientRect();
                const visibleOptions = optNodes.filter(n => {
                    const r = n.getBoundingClientRect();
                    return r.top >= lbRect.top - 4 && r.bottom <= lbRect.bottom + 4;
                }).length;
                const hasSearch = !!lb.querySelector('input:not([type="hidden"]), [role="searchbox"]');
                let type = 'short_static_list';
                if (scrollable) type = 'scrollable_long_list';
                else if (hasSearch) type = 'searchable_combobox';
                return {
                    type,
                    scrollable,
                    options_total: optNodes.length,
                    visible_options: visibleOptions,
                    has_search: hasSearch,
                    scroller_top: scroller ? Math.round(scroller.scrollTop || 0) : 0,
                    scroller_height: scroller ? Math.round(scroller.scrollHeight || 0) : 0,
                    viewport_height: scroller ? Math.round(scroller.clientHeight || 0) : 0,
                };
            }"""
            )
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _publish_profile_to_meta(profile: Dict[str, Any]) -> None:
        if isinstance(meta_out, dict) and profile:
            meta_out.update({
                "dropdown_type": profile.get("type", "unknown"),
                "dropdown_scrollable": bool(profile.get("scrollable")),
                "dropdown_options_total": profile.get("options_total", 0),
            })

    def _collect_options_from_active_dropdown() -> List[str]:
        """
        Собирает опции открытого дропдауна итеративно на стороне Python: после каждого шага
        скролла внутри контейнера ждём перерендер DOM (виртуализованные/async-списки,
        напр. react-select на EPAM, рендерят новые опции медленно). Один синхронный
        page.evaluate собирает только начальный видимый подсписок (4 из ~200 стран),
        поэтому шаги скролла/сбора теперь чередуются с wait_for_timeout(150).
        """
        init_js = """() => {
""" + find_el_js + """
                _queryAllDeep('[data-agent-opt-idx]').forEach(n => n.removeAttribute('data-agent-opt-idx'));
                _queryAllDeep('[data-agent-dd-scroller]').forEach(n => n.removeAttribute('data-agent-dd-scroller'));
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(n);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                };
                const isScrollable = (n) => {
                    if (!n || n.scrollHeight <= n.clientHeight + 4) return false;
                    const ov = window.getComputedStyle(n).overflowY;
                    return ov === 'auto' || ov === 'scroll' || ov === 'overlay' || n.scrollTop > 0;
                };
                // Скроллер может быть сам список, его потомок ИЛИ его предок-обёртка (напр. .dropdown__menu)
                const findScrollable = (root) => {
                    if (!root) return null;
                    if (isScrollable(root)) return root;
                    let cur = root.parentElement;
                    while (cur && cur !== document.body && cur.nodeType === 1 && cur.clientHeight <= window.innerHeight * 0.95) {
                        if (isScrollable(cur)) return cur;
                        cur = cur.parentElement;
                    }
                    return Array.from(root.querySelectorAll('*')).find(isScrollable) || null;
                };
                let lb = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                if (!lb || !isVis(lb)) {
                    const fallbacks = _queryAllDeep('[role="listbox"], [data-radix-select-viewport], .iti__country-list, .country-list').filter(isVis);
                    lb = fallbacks.length ? fallbacks[fallbacks.length - 1] : null;
                }
                if (!lb) return {options: [], has_scroller: false};
                const scroller = findScrollable(lb);
                if (scroller) {
                    scroller.setAttribute('data-agent-dd-scroller', '1');
                    scroller.scrollTop = 0;
                }
                const optSel = '[role="option"], [role="menuitem"], li, button, [class*="option" i], [class*="country" i]';
                const nodes = Array.from(lb.querySelectorAll(optSel)).filter(n => {
                    if (!isVis(n)) return false;
                    if (n.tagName.toLowerCase() === 'input') return false;
                    // Исключаем обёртку, внутри которой лежат дочерние option-узлы
                    if (n.querySelector('[role="option"], [class*="option" i], li')) return false;
                    return true;
                });
                const options = [];
                const seen = new Set();
                for (const node of nodes) {
                    const txt = (node.innerText || node.textContent || '').trim().replace(/\\s+/g, ' ');
                    if (!txt || txt.length > 120 || seen.has(txt)) continue;
                    seen.add(txt);
                    node.setAttribute('data-agent-opt-idx', String(options.length));
                    options.push(txt);
                }
                return {
                    options,
                    has_scroller: !!scroller,
                    scroll_top: scroller ? Math.round(scroller.scrollTop || 0) : 0,
                    scroll_height: scroller ? Math.round(scroller.scrollHeight || 0) : 0,
                    client_height: scroller ? Math.round(scroller.clientHeight || 0) : 0,
                };
            }"""
        step_js = """([seenArr, startIdx]) => {
            const activeBox = document.querySelector('[data-agent-dd-active="1"]');
            if (!activeBox) return null;
            const isVis = (n) => {
                if (!n) return false;
                const r = n.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const st = window.getComputedStyle(n);
                return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
            };
            const optSel = '[role="option"], [role="menuitem"], li, button, [class*="option" i], [class*="country" i]';
            const seen = new Set(seenArr);
            const fresh = [];
            const nodes = Array.from(activeBox.querySelectorAll(optSel));
            for (const node of nodes) {
                if (!isVis(node)) continue;
                if (node.tagName.toLowerCase() === 'input') continue;
                if (node.querySelector('[role="option"], [class*="option" i], li')) continue;
                const txt = (node.innerText || node.textContent || '').trim().replace(/\\s+/g, ' ');
                if (!txt || txt.length > 120 || seen.has(txt)) continue;
                seen.add(txt);
                node.setAttribute('data-agent-opt-idx', String(startIdx + fresh.length));
                fresh.push(txt);
            }
            const sc = document.querySelector('[data-agent-dd-scroller]');
            return {
                options: fresh,
                has_scroller: !!sc,
                scroll_top: sc ? Math.round(sc.scrollTop || 0) : 0,
                scroll_height: sc ? Math.round(sc.scrollHeight || 0) : 0,
                client_height: sc ? Math.round(sc.clientHeight || 0) : 0,
            };
        }"""
        scroll_js = """() => {
            const sc = document.querySelector('[data-agent-dd-scroller]');
            if (!sc) return false;
            const prev = sc.scrollTop;
            const stepPx = Math.max(200, Math.floor((sc.clientHeight || 250) * 0.8));
            sc.scrollTop = prev + stepPx;
            return sc.scrollTop !== prev;
        }"""
        try:
            init = target_frame.evaluate(init_js)
            if not isinstance(init, dict):
                return []
            collected: List[str] = list(init.get("options") or [])
            seen = set(collected)
            if not init.get("has_scroller") or (init.get("scroll_height", 0) - init.get("client_height", 0) <= 4):
                return collected
            for _ in range(60):
                if not target_frame.evaluate(scroll_js):
                    break
                active_page.wait_for_timeout(150)
                res = target_frame.evaluate(step_js, [sorted(seen), len(collected)])
                if not isinstance(res, dict):
                    break
                for t in (res.get("options") or []):
                    if t not in seen:
                        seen.add(t)
                        collected.append(t)
                        if len(collected) >= 80:
                            return collected
                if not res.get("has_scroller"):
                    break
                if res.get("scroll_top", 0) + res.get("client_height", 0) >= res.get("scroll_height", 0) - 4:
                    break
            return collected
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
        overlap_pool = set(chosen_tokens) | set(val_tokens)
        has_token_overlap = bool(overlap_pool and (after_tokens & overlap_pool))
        closed_cleanly = (not st_after.get("expanded")) or (not st_after.get("anyListboxVisible"))
        if not st_after.get("isPlaceholder"):
            if matches_chosen:
                return True
            if text_changed and closed_cleanly and (has_token_overlap or not after_text):
                return True
        if closed_cleanly and text_changed and (has_token_overlap or not after_text):
            return True
        return False

    def _scroll_option_into_view(chosen_text: str) -> bool:
        """
        Виртуализованные списки размонтируют узлы опций при прокрутке, поэтому вместо поиска
        по data-agent-opt-idx итеративно скроллим контейнер опций ([data-agent-dd-scroller]),
        пока не появится узел с текстом выбранной опции; находим — скроллим его в центр
        и помечаем data-agent-select-target для клика.
        """
        target_norm = " ".join(_norm_tokens(chosen_text)).strip()
        if not target_norm:
            return False
        for _ in range(40):
            found = target_frame.evaluate(
                """([targetNorm]) => {
""" + find_el_js + """
                const activeBox = _queryAllDeep('[data-agent-dd-active="1"]')[0];
                if (!activeBox) return false;
                _queryAllDeep('[data-agent-select-target]').forEach(n => n.removeAttribute('data-agent-select-target'));
                const isVis = (n) => {
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const st = window.getComputedStyle(n);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                };
                const norm = (t) => (t || '').toLowerCase().replace(/[()]+/g, ' ').replace(/[^a-z0-9а-яё+]+/gi, ' ').replace(/\\s+/g, ' ').trim();
                const nodes = Array.from(activeBox.querySelectorAll('[role="option"], [role="menuitem"], li, [class*="option" i], [class*="country" i]')).filter(isVis);
                let node = nodes.find(n => norm(n.innerText || n.textContent || '') === targetNorm);
                if (!node) {
                    node = nodes.find(n => {
                        const txt = norm(n.innerText || n.textContent || '');
                        return txt && txt.startsWith(targetNorm) && txt.length <= targetNorm.length + 40;
                    });
                }
                if (!node) return false;
                node.scrollIntoView({block: 'center'});
                node.setAttribute('data-agent-select-target', '1');
                return true;
            }""",
                [target_norm],
            )
            if found:
                return True
            moved = target_frame.evaluate(
                """() => {
                    const sc = document.querySelector('[data-agent-dd-scroller]');
                    if (!sc) return false;
                    const prev = sc.scrollTop;
                    sc.scrollTop = prev + Math.max(200, Math.floor((sc.clientHeight || 250) * 0.8));
                    return sc.scrollTop !== prev;
                }"""
            )
            if not moved:
                return False
            active_page.wait_for_timeout(150)
        return False

    def _click_and_verify_option(opt_idx: int, chosen_text: str) -> Tuple[bool, dict, str]:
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
            if _scroll_option_into_view(chosen_text):
                marked = True
        if not marked:
            return False, {}, "S1_click_option"

        opt_loc = target_frame.locator('[data-agent-select-target="1"]').first
        try:
            opt_loc.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass

        def _try_s1_click() -> bool:
            for force_flag in (False, True):
                try:
                    opt_loc.click(timeout=2000, force=force_flag)
                    return True
                except Exception:
                    pass
            return False

        def _try_s2_pointer() -> bool:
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
                return True
            except Exception:
                return False

        def _try_s3_keyboard_enter() -> bool:
            try:
                if _find_search_input():
                    s_loc = target_frame.locator('[data-agent-search-target="1"]').first
                    try:
                        s_loc.focus(timeout=800)
                    except Exception:
                        pass
                else:
                    try:
                        loc.focus(timeout=800)
                    except Exception:
                        pass

                try:
                    opt_loc.hover(timeout=800)
                    active_page.wait_for_timeout(60)
                except Exception:
                    pass

                max_arrows = min(max(opt_idx + 2, 3), 18)
                norm_chosen = " ".join(_norm_tokens(chosen_text))
                matched_focus = False
                for _ in range(max_arrows):
                    focused_match = target_frame.evaluate(
                        """(targetNorm) => {
""" + find_el_js + """
                        const activeBox = _queryAllDeep('[data-agent-dd-active="1"]')[0] || document;
                        const cur = activeBox.querySelector('[aria-selected="true"], [data-highlighted], [class*="is-focused" i], [class*="focused" i], [class*="active" i]');
                        if (!cur) return false;
                        const txt = (cur.innerText || cur.textContent || '').trim().toLowerCase().replace(/[^a-z0-9а-яё+]+/gi, ' ').trim();
                        return !!txt && txt === targetNorm;
                    }""",
                        norm_chosen,
                    )
                    if focused_match:
                        matched_focus = True
                        break
                    active_page.keyboard.press("ArrowDown")
                    active_page.wait_for_timeout(80)

                if not matched_focus:
                    return False

                active_page.keyboard.press("Enter")
                return True
            except Exception:
                return False

        default_strats = ["S1_click_option", "S2_pointer_dispatch", "S3_keyboard_enter"]
        strat_order = list(preferred_strategies or []) + [s for s in default_strats if s not in (preferred_strategies or [])]
        strat_order = [s for s in strat_order if s in default_strats] or default_strats

        last_st: dict = {}
        last_sid = strat_order[0]
        for sid in strat_order:
            last_sid = sid
            ran = False
            if sid == "S1_click_option":
                ran = _try_s1_click()
            elif sid == "S2_pointer_dispatch":
                ran = _try_s2_pointer()
            elif sid == "S3_keyboard_enter":
                ran = _try_s3_keyboard_enter()
            if not ran:
                continue

            active_page.wait_for_timeout(350)
            after_st = _read_trigger_state()
            last_st = after_st
            if _is_verified(after_st, chosen_text):
                active_page.wait_for_timeout(450)
                settled_st = _read_trigger_state()
                if _is_verified(settled_st, chosen_text):
                    try:
                        target_frame.evaluate(
                            """(id) => {
""" + find_el_js + """
                            const el = _findAgentEl(id);
                            if (el) {
                                el.setAttribute('data-agent-selected', '1');
                                if (typeof el.blur === 'function') el.blur();
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                                el.dispatchEvent(new FocusEvent('blur', {bubbles: true}));
                            }
                        }""",
                            eid,
                        )
                    except Exception:
                        pass
                    return True, settled_st, sid
                last_st = settled_st
        return False, last_st, last_sid

    def _search_and_collect(query_str: str) -> Tuple[bool, List[str], List[str]]:
        """Вводит поисковый запрос, ждёт появления асинхронного списка, изолирует его и собирает опции."""
        if not _type_search_query(query_str):
            return False, [], []
        for attempt in range(8):
            _isolate_dropdown_container()
            collected = _collect_options_from_active_dropdown()
            real = [o for o in collected if not _is_placeholder_or_empty_marker(o)]
            if real:
                return True, collected, real
            if attempt < 7:
                active_page.wait_for_timeout(300)
        return True, [], []

    try:
        _open_and_isolate_dropdown(click_trigger=True)
        dd_profile = _detect_dropdown_profile()
        _publish_profile_to_meta(dd_profile)

        raw_collected = _collect_options_from_active_dropdown()
        real_options = [o for o in raw_collected if not _is_placeholder_or_empty_marker(o)]
        had_initial_options = bool(real_options)

        search_used = False
        exact_idx = _find_exact_match_index(raw_collected, val_str) if real_options else None

        if exact_idx is None and (not real_options or len(real_options) >= 15 or dd_profile.get("scrollable") or _find_search_input()):
            typed_ok, filtered_collected, filtered_real = _search_and_collect(val_str)
            if not typed_ok:
                filtered_collected, filtered_real = [], []
            else:
                search_used = True
            if not filtered_real and typed_ok:
                clean_q = re.sub(r"\s*\(?\+\d+\)?\s*$", "", val_str).strip()
                if clean_q and clean_q.lower() != val_str.lower():
                    _, clean_col, clean_real = _search_and_collect(clean_q)
                    if clean_real:
                        filtered_collected, filtered_real = clean_col, clean_real
            if filtered_real:
                raw_collected = filtered_collected
                real_options = filtered_real
                exact_idx = _find_exact_match_index(raw_collected, val_str)
            elif typed_ok:
                _clear_search_input_react_safe()
                raw_collected, real_options = [], []
                for _clr_try in range(6):
                    _isolate_dropdown_container()
                    raw_collected = _collect_options_from_active_dropdown()
                    real_options = [o for o in raw_collected if not _is_placeholder_or_empty_marker(o)]
                    if real_options:
                        break
                    if _clr_try < 5:
                        active_page.wait_for_timeout(250)
                exact_idx = _find_exact_match_index(raw_collected, val_str)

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

        if chosen_raw_idx is not None and 0 <= chosen_raw_idx < len(raw_collected):
            chosen_text = raw_collected[chosen_raw_idx]
            ok_sel, after_st, used_strat = _click_and_verify_option(chosen_raw_idx, chosen_text)
            if ok_sel:
                if (after_st or {}).get("expanded") or (after_st or {}).get("anyListboxVisible"):
                    _dismiss_open_list()
                if isinstance(meta_out, dict):
                    meta_out.update({"strategy_id": used_strat, "in_progress": False, "opened_options": real_options[:15]})
                return True, f"Selected '{chosen_text}'"

            _open_and_isolate_dropdown(click_trigger=True)
            retry_collected = _collect_options_from_active_dropdown()
            retry_idx = _find_exact_match_index(retry_collected, chosen_text)
            if retry_idx is not None:
                ok_retry, after_st, used_strat_retry = _click_and_verify_option(retry_idx, retry_collected[retry_idx])
                if ok_retry:
                    if (after_st or {}).get("expanded") or (after_st or {}).get("anyListboxVisible"):
                        _dismiss_open_list()
                    if isinstance(meta_out, dict):
                        meta_out.update({"strategy_id": used_strat_retry, "in_progress": False, "opened_options": real_options[:15]})
                    return True, f"Selected '{retry_collected[retry_idx]}'"
                used_strat = used_strat_retry

            still_open = bool((after_st or {}).get("anyListboxVisible") or (after_st or {}).get("expanded"))
            if keep_open_on_in_progress and still_open and real_options:
                if isinstance(meta_out, dict):
                    meta_out.update({
                        "strategy_id": used_strat,
                        "in_progress": True,
                        "opened_options": real_options[:20],
                    })
                opts_hint = f" Available options ({len(real_options)}): {real_options[:20]}"
                scroll_hint = (
                    " [Scrollable option list: options do not fit the container — scroll INSIDE the dropdown options container (scope='dropdown'), never the page.]"
                    if dd_profile.get("scrollable") else ""
                )
                return False, f"Dropdown open with options, awaiting pick/confirm.{opts_hint}{scroll_hint}"

            _dismiss_open_list()
            if isinstance(meta_out, dict):
                meta_out.update({"strategy_id": used_strat, "in_progress": False, "opened_options": real_options[:20]})
            opts_hint = f" Available options ({len(real_options)}): {real_options[:20]}" if real_options else ""
            return False, f"Clicked '{chosen_text}' but selection did not stick (field still shows '{after_st.get('text', '')}').{opts_hint}"

        report_opts = real_options if real_options else raw_collected
        if keep_open_on_in_progress and report_opts:
            if isinstance(meta_out, dict):
                meta_out.update({
                    "strategy_id": "S1_search_open",
                    "in_progress": True,
                    "opened_options": report_opts[:25],
                })
            opts_hint = f" Available options ({len(report_opts)}): {report_opts[:25]}"
            scroll_hint = (
                " [Scrollable option list: scroll INSIDE the dropdown options container (scope='dropdown'), never the page.]"
                if dd_profile.get("scrollable") else ""
            )
            return False, f"Option '{val_str}' not matched directly, dropdown stays open.{opts_hint}{scroll_hint}"
        _dismiss_open_list()
        if isinstance(meta_out, dict):
            meta_out.update({"strategy_id": "S1_search_open", "in_progress": False, "opened_options": report_opts[:25]})
        if search_used and not had_initial_options and not report_opts:
            return (
                False,
                f"Typed '{val_str}' into autocomplete field, but 0 dropdown options appeared. "
                f"Try searching by a specific city name from the candidate profile or 'Remote' instead.",
            )
        opts_hint = f" Available options ({len(report_opts)}): {report_opts[:25]}" if report_opts else ""
        return False, f"Option '{val_str}' not found in visible dropdown.{opts_hint}"
    finally:
        _clear_and_isolate_tags()
