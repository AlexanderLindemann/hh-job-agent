"""
ats_action_skills.py: Модульный реестр типизированных действий (Action Skills)
для заполнения и навигации по сторонним сайтам и ATS.

Принципы:
1. Каждое действие инкапсулировано в отдельный модуль (TEXT_FILL, AUTOCOMPLETE_PICK,
   DROPDOWN_PICK, TOGGLE_CHECK, OPTION_CLICK, DATE_PICK, UPLOAD_CV, NAV_CLICK,
   PAGE_BACK, PAGE_REFRESH).
2. Каждый модуль владеет набором стратегий (S1, S2, ...), ранжируемых по накопленной
   телеметрии сайта/ATS (db.get_preferred_strategies_for_domain) и истории неудач
   текущей сессии (session_failed_strategies), чтобы не повторять сломанный способ.
3. Контракт результата (ActionResult) явно различает:
   - DONE: выполнено и подтверждено
   - SKIPPED: уже в нужном состоянии / необязательный N/A
   - IN_PROGRESS: действие на полпути (например, открыт autocomplete-список)
   - FAILED_RETRYABLE: перебраны стратегии, требуется смена подхода / помощь Vision
   - DOM_CHANGED: действие перестроило форму или открыло новую вкладку/URL
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from core import db
from ats.dropdown_handler import select_dropdown_option

MAX_MICROBATCH_ACTIONS = 8
MAX_CHECKBOX_MICROBATCH = 10

STRATEGY_DEFAULTS: Dict[str, List[str]] = {
    "TEXT_FILL": ["S1_playwright_fill", "S2_click_type", "S3_react_setter"],
    "DATE_PICK": ["S1_playwright_fill", "S2_click_type", "S3_react_setter"],
    "TOGGLE_CHECK": [
        "S1_peer_radix",
        "S2_playwright_check",
        "S3_js_click",
        "S4_label_corner",
        "S5_focus_space",
        "S6_bbox_click",
        "S7_wrapper_visual_click",
    ],
    "DROPDOWN_PICK": ["S1_click_option", "S2_pointer_dispatch", "S3_keyboard_enter"],
    "AUTOCOMPLETE_PICK": ["S3_keyboard_enter", "S1_click_option", "S2_pointer_dispatch"],
    "OPTION_CLICK": ["S1_playwright_click", "S2_force_click", "S3_js_click"],
    "UPLOAD_CV": ["S1_set_input_files", "S2_ancestor_input", "S3_file_chooser", "S4_input_by_anchor"],
    "NAV_CLICK": ["S1_playwright_click", "S2_force_click", "S3_js_click"],
    "SUBMIT_CLICK": [
        "S1_playwright_click",
        "S2_js_click",
        "S3_pointer_mouse_click",
        "S4_form_request_submit",
        "S5_force_click",
    ],
    "PAGE_SCROLL": [
        "S0_target_container_scroll",
        "S1_element_scroll",
        "S2_window_scroll",
        "S3_inner_container_scroll",
        "S4_wheel_or_page_key",
        "S5_hover_wheel_scroll",
    ],
}


@dataclass
class ActionResult:
    """Унифицированный итог выполнения одного Action-модуля."""

    status: str
    action_name: str
    element_id: Optional[int]
    field_label: str
    intended_value: str = ""
    strategy_id: str = ""
    detail: str = ""
    opened_options: List[str] = field(default_factory=list)
    selected_value: str = ""
    dom_changed: bool = False
    soft_attached: bool = False

    @property
    def ok(self) -> bool:
        return self.status in ("DONE", "SKIPPED", "DOM_CHANGED")

    @property
    def modified(self) -> bool:
        return self.status in ("DONE", "DOM_CHANGED")

    def format_log_line(self) -> str:
        """Лаконичный формат строки лога: статус-тег (для цветной точки UI), крупное действие и поле."""
        act = (self.action_name or "ACTION").upper()
        lbl = (self.field_label or "").strip().replace("\n", " ")[:42] or "(без подписи)"
        strat_part = f" | {self.strategy_id}" if self.strategy_id else ""

        if self.status == "DONE":
            suffix = f": {self.detail[:45]}" if self.detail else ""
            return f"  [OK] {act} '{lbl}'{strat_part}{suffix}"
        if self.status == "DOM_CHANGED":
            suffix = f": {self.detail[:45]}" if self.detail else ""
            return f"  [OK] {act} '{lbl}'{strat_part} [DOM]{suffix}"
        if self.status == "SKIPPED":
            suffix = f": {self.detail[:35]}" if self.detail else ""
            return f"  [SKIP] {act} '{lbl}'{strat_part}{suffix}"
        if self.status == "IN_PROGRESS":
            opts_preview = ", ".join(self.opened_options[:4]) if self.opened_options else ""
            extra = f": [{opts_preview}]" if opts_preview else ""
            return f"  [WAIT] {act} '{lbl}'{strat_part} -> В ПРОЦЕССЕ{extra}"
        return f"  [FAIL] {act} '{lbl}'{strat_part}: {self.detail[:65]}"


def build_element_signature(el: Optional[dict]) -> str:
    """Стабильная сигнатура поля формы в рамках прогона для отслеживания неудачных стратегий."""
    if not isinstance(el, dict):
        return "unknown"
    tag = (el.get("tag") or "").lower()
    ftype = (el.get("type") or "").lower()
    role = (el.get("role") or "").lower()
    gkey = (el.get("groupKey") or "").strip().lower()[:60]
    if not gkey and (ftype in ("checkbox", "radio") or role in ("checkbox", "radio", "switch")):
        gkey = (el.get("domKey") or "").strip().lower()[:60]
    label = (el.get("label") or el.get("text") or el.get("placeholder") or "").strip().lower()[:120]
    return f"{tag}:{ftype}:{role}:{gkey}:{label}" if gkey else f"{tag}:{ftype}:{role}:{label}"


def classify_action_module(raw_action: str, target_el: Optional[dict]) -> str:
    """Определяет имя специализированного Action-модуля по типу действия и DOM-элемента."""
    act = (raw_action or "").strip().lower()
    el = target_el if isinstance(target_el, dict) else {}
    f_tag = (el.get("tag") or "").lower()
    f_type = (el.get("type") or "").lower()
    f_role = (el.get("role") or "").lower()
    f_expects = (el.get("expects") or "").upper()

    if act == "back":
        return "PAGE_BACK"
    if act == "refresh":
        return "PAGE_REFRESH"
    if act == "confirm_submitted":
        return "CONFIRM_SUBMITTED"
    if act == "upload" or f_type == "file" or f_expects == "RESUME_FILE":
        return "UPLOAD_CV"
    if el.get("isCombobox") or f_tag in ("select", "combobox") or f_role == "combobox":
        if f_tag == "input" and f_type not in ("button", "submit"):
            return "AUTOCOMPLETE_PICK"
        return "DROPDOWN_PICK"
    if act == "check" or f_type in ("checkbox", "radio") or f_role in ("checkbox", "radio", "switch"):
        return "TOGGLE_CHECK"
    if act == "select":
        return "DROPDOWN_PICK"
    if el.get("isOptionButton"):
        return "OPTION_CLICK"
    if act == "click" or (f_tag == "button" and f_type != "submit" and not el.get("isCombobox")) or f_tag == "a":
        return "NAV_CLICK"
    if f_type in ("date", "datetime-local", "month"):
        return "DATE_PICK"
    return "TEXT_FILL"


def is_barrier_action(action_name: str, target_el: Optional[dict] = None) -> bool:
    """
    Действия-барьеры могут перестроить DOM (автопарсинг резюме, каскадные поля страны/навигация),
    поэтому после них микро-пакет немедленно завершается для обновления карты элементов.
    """
    if action_name in ("UPLOAD_CV", "NAV_CLICK", "PAGE_BACK", "PAGE_REFRESH"):
        return True
    if action_name == "AUTOCOMPLETE_PICK":
        return True
    return False


def resolve_strategy_order(
    url: str,
    action_name: str,
    element_sig: str,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> List[str]:
    """
    Составляет порядок стратегий:
    1) Запрашивает рейтинг по домену/ATS из SQLite;
    2) Переносит в конец стратегии, уже провалившиеся на этом поле в текущей сессии.
    """
    defaults = STRATEGY_DEFAULTS.get(action_name, ["S1_default"])
    ranked = db.get_preferred_strategies_for_domain(url, action_name, defaults) or list(defaults)
    failed_set = (session_failed_strategies or {}).get((element_sig, action_name), set())
    if not failed_set:
        return ranked
    fresh = [s for s in ranked if s not in failed_set]
    tried = [s for s in ranked if s in failed_set]
    return fresh + tried


def _record_strategy_outcome(
    url: str,
    action_name: str,
    strategy_id: str,
    element_sig: str,
    success: bool,
    error_text: str = "",
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> None:
    if not success and session_failed_strategies is not None and strategy_id:
        session_failed_strategies.setdefault((element_sig, action_name), set()).add(strategy_id)
    try:
        db.record_action_strategy_outcome(url, action_name, strategy_id, success=success, error_text=error_text)
    except Exception:
        pass


def _is_toggle_checked_in_dom(target_frame, eid: int, find_el_js: str) -> Optional[bool]:
    try:
        return target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const el = _findAgentEl(id);
            if (!el) return null;
            if (typeof el.checked === 'boolean' && (el.tagName || '').toLowerCase() === 'input') {
                return el.checked;
            }
            if (el.getAttribute('aria-checked') === 'true') return true;
            if (el.getAttribute('aria-checked') === 'false') return false;
            const ds = (el.getAttribute('data-state') || '').toLowerCase();
            if (ds === 'checked' || ds === 'on') return true;
            if (el.getAttribute('data-checked') === 'true') return true;
            return false;
        }""",
            eid,
        )
    except Exception:
        return None


def _capture_toggle_fingerprint(target_frame, eid: int, find_el_js: str) -> Optional[dict]:
    """Снимает структурный отпечаток toggle-элемента ДО клика и помечает стабильного предка,
    чтобы после клика восстановить data-agent-id, если React/SDUI пересоздаст <input>
    с новым динамическим id (например, LinkedIn Easy Apply radio useId() _r_2u_ -> _r_37_).
    """
    try:
        fp = target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const el = _findAgentEl(id);
            if (!el) return null;
            const tag = (el.tagName || '').toLowerCase();
            const type = (el.getAttribute('type') || '').toLowerCase();
            const role = (el.getAttribute('role') || '').toLowerCase();
            const name = el.getAttribute('name') || '';

            const toggleSel = (tag === 'input' && (type === 'radio' || type === 'checkbox'))
                ? `input[type="${type}"]`
                : (role ? `[role="${role}"]` : 'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"], [role="switch"]');

            let nameIndex = -1;
            if (tag === 'input' && name && (type === 'radio' || type === 'checkbox')) {
                try {
                    const sameName = _queryAllDeep(`input[type="${type}"][name="${CSS.escape(name)}"]`);
                    nameIndex = sameName.indexOf(el);
                } catch (e) {}
            }

            const groupContainer = el.closest(
                'fieldset, [role="radiogroup"], [role="group"], .fb-dash-form-element, .fb-form-element, div[data-test-form-element], .form-group'
            );
            let groupMarker = '';
            let groupIndex = -1;
            if (groupContainer) {
                groupMarker = groupContainer.getAttribute('data-agent-toggle-group') || ('tg_' + id + '_' + Date.now());
                groupContainer.setAttribute('data-agent-toggle-group', groupMarker);
                const inGroup = Array.from(groupContainer.querySelectorAll(toggleSel));
                groupIndex = inGroup.indexOf(el);
            }

            // Ищем минимальный контейнер именно этой опции (содержит только этот toggle, без соседей по группе)
            let optContainer = null;
            let cur = el.parentElement;
            for (let depth = 0; depth < 5 && cur && cur !== groupContainer && cur !== document.body; depth++) {
                const countInCur = cur.querySelectorAll(toggleSel).length;
                if (countInCur === 1) {
                    optContainer = cur;
                    const txt = (cur.innerText || cur.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (txt && txt.length <= 120) break;
                } else {
                    break;
                }
                cur = cur.parentElement;
            }
            let optMarker = '';
            let optText = '';
            if (optContainer) {
                optMarker = optContainer.getAttribute('data-agent-toggle-opt') || ('to_' + id + '_' + Date.now());
                optContainer.setAttribute('data-agent-toggle-opt', optMarker);
                optText = (optContainer.innerText || optContainer.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
            }
            if (!optText && el.id) {
                try {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl) optText = (lbl.innerText || lbl.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
                } catch (e) {}
            }

            return {
                tag,
                type,
                role,
                name,
                name_index: nameIndex,
                group_marker: groupMarker,
                group_index: groupIndex,
                opt_marker: optMarker,
                opt_text: optText,
            };
        }""",
            eid,
        )
        return fp if isinstance(fp, dict) else None
    except Exception:
        return None


def _rebind_remounted_toggle_in_dom(target_frame, eid: int, fp: Optional[dict], find_el_js: str) -> bool:
    """Если после клика React/SDUI размонтировал <input> и смонтировал новый узел без data-agent-id,
    структурно находит заменённый контрол (по контейнеру опции, name+индексу или группе) и
    повторно вешает data-agent-id=eid, чтобы DOM-проверка и повторные действия видели актуальный узел.
    """
    if not fp:
        return False
    try:
        return bool(
            target_frame.evaluate(
                """([id, fp]) => {
"""
                + find_el_js
                + """
                if (_findAgentEl(id)) return true;

                const tag = fp.tag || '';
                const type = fp.type || '';
                const role = fp.role || '';
                const toggleSel = (tag === 'input' && (type === 'radio' || type === 'checkbox'))
                    ? `input[type="${type}"]`
                    : (role ? `[role="${role}"]` : 'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"], [role="switch"]');

                const normTxt = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const targetTxt = normTxt(fp.opt_text);

                const extractOptText = (cand) => {
                    let cur = cand.parentElement;
                    for (let d = 0; d < 4 && cur && cur !== document.body; d++) {
                        if (cur.querySelectorAll(toggleSel).length !== 1) break;
                        const t = normTxt(cur.innerText || cur.textContent || '');
                        if (t && t.length <= 120) return t;
                        cur = cur.parentElement;
                    }
                    if (cand.id) {
                        try {
                            const lbl = document.querySelector(`label[for="${CSS.escape(cand.id)}"]`);
                            if (lbl) return normTxt(lbl.innerText || lbl.textContent || '');
                        } catch (e) {}
                    }
                    return normTxt(cand.value !== 'on' ? cand.value : '');
                };

                const pickCandidate = (list, expectedIdx) => {
                    if (!list || !list.length) return null;
                    if (expectedIdx >= 0 && expectedIdx < list.length) {
                        const byIdx = list[expectedIdx];
                        if (!targetTxt) return byIdx;
                        const idxTxt = extractOptText(byIdx);
                        if (!idxTxt || idxTxt === targetTxt) return byIdx;
                    }
                    if (targetTxt) {
                        const byTxt = list.find(c => extractOptText(c) === targetTxt);
                        if (byTxt) return byTxt;
                    }
                    if (expectedIdx >= 0 && expectedIdx < list.length) return list[expectedIdx];
                    return list.length === 1 ? list[0] : null;
                };

                let found = null;

                // 1. Стабильный контейнер самой опции
                if (!found && fp.opt_marker) {
                    const optRoots = _queryAllDeep(`[data-agent-toggle-opt="${CSS.escape(fp.opt_marker)}"]`);
                    if (optRoots.length) {
                        const cands = Array.from(optRoots[0].querySelectorAll(toggleSel));
                        if (cands.length === 1) found = cands[0];
                    }
                }

                // 2. Группа по HTML-атрибуту name + индекс/текст опции
                if (!found && tag === 'input' && fp.name && (type === 'radio' || type === 'checkbox')) {
                    try {
                        const sameName = _queryAllDeep(`input[type="${type}"][name="${CSS.escape(fp.name)}"]`);
                        found = pickCandidate(sameName, fp.name_index);
                    } catch (e) {}
                }

                // 3. Стабильный контейнер группы (fieldset / radiogroup / form-element)
                if (!found && fp.group_marker) {
                    const grpRoots = _queryAllDeep(`[data-agent-toggle-group="${CSS.escape(fp.group_marker)}"]`);
                    if (grpRoots.length) {
                        const inGroup = Array.from(grpRoots[0].querySelectorAll(toggleSel));
                        found = pickCandidate(inGroup, fp.group_index);
                    }
                }

                if (found) {
                    found.setAttribute('data-agent-id', String(id));
                    return true;
                }
                return false;
            }""",
                [eid, fp],
            )
        )
    except Exception:
        return False


def _cleanup_toggle_markers(target_frame, fp: Optional[dict], find_el_js: str) -> None:
    if not fp or (not fp.get("group_marker") and not fp.get("opt_marker")):
        return
    try:
        target_frame.evaluate(
            """(fp) => {
"""
            + find_el_js
            + """
            if (fp.opt_marker) {
                for (const n of _queryAllDeep(`[data-agent-toggle-opt="${CSS.escape(fp.opt_marker)}"]`)) {
                    n.removeAttribute('data-agent-toggle-opt');
                }
            }
            if (fp.group_marker) {
                for (const n of _queryAllDeep(`[data-agent-toggle-group="${CSS.escape(fp.group_marker)}"]`)) {
                    n.removeAttribute('data-agent-toggle-group');
                }
            }
        }""",
            fp,
        )
    except Exception:
        pass


def _read_text_value_in_dom(target_frame, eid: int, find_el_js: str) -> Optional[str]:
    try:
        val = target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const el = _findAgentEl(id);
            if (!el) return null;
            if (el.isContentEditable) return (el.innerText || el.textContent || '').trim();
            return String(el.value ?? '').trim();
        }""",
            eid,
        )
        return val
    except Exception:
        return None


def _dismiss_datepicker_popup_if_open(active_page, target_frame, eid: int, find_el_js: str) -> None:
    """Закрывает всплывающий календарь (jQuery UI #ui-datepicker-div, flatpickr, react-datepicker и др.)
    после ввода даты, чтобы попап не перекрывал поля ниже и не засорял DOM ссылками дней месяца.
    Внутри модального окна bare Escape не нажимается (чтобы не закрыть модал) — кликаем по безопасной
    неинтерактивной области панели модала."""
    if not active_page:
        return
    try:
        try:
            active_page.wait_for_timeout(120)
        except Exception:
            pass
        dp_state = target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const isVis = (n) => {
                if (!n) return false;
                const r = n.getBoundingClientRect();
                if (r.width < 40 || r.height < 40) return false;
                const cs = window.getComputedStyle(n);
                return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05;
            };
            const el = _findAgentEl(id);
            const popups = _queryAllDeep(
                '#ui-datepicker-div, .ui-datepicker, [class*="datepicker" i], ' +
                '[class*="flatpickr-calendar" i], [class*="daypicker" i], [class*="calendar-popup" i]'
            ).filter(n => {
                if (!n || n === el || (el && n.contains(el))) return false;
                const tag = (n.tagName || '').toLowerCase();
                if (tag === 'input' || tag === 'textarea' || tag === 'select' || tag === 'form') return false;
                if (!isVis(n)) return false;
                const pos = window.getComputedStyle(n).position;
                return pos === 'absolute' || pos === 'fixed' || n.id === 'ui-datepicker-div' || n.classList.contains('open');
            });
            const hasDpClass = !!(el && (el.classList.contains('hasDatepicker') || (el.getAttribute('type') || '').toLowerCase() === 'date'));
            if (!popups.length && !hasDpClass) return {open: false};
            if (el && window.jQuery && typeof window.jQuery(el).datepicker === 'function') {
                try { window.jQuery(el).datepicker('hide'); } catch (e) {}
            }
            if (!popups.length) return {open: false};
            const inModal = !!(el && el.closest('dialog[open], [aria-modal="true"], [role="dialog"]'));
            if (inModal) {
                const modal = el.closest('dialog[open], [aria-modal="true"], [role="dialog"]');
                let clickTarget = el.parentElement;
                while (clickTarget && clickTarget !== modal && clickTarget !== document.body) {
                    const tag = (clickTarget.tagName || '').toLowerCase();
                    if (['div', 'section', 'form', 'fieldset'].includes(tag)) break;
                    clickTarget = clickTarget.parentElement;
                }
                if (clickTarget && clickTarget !== document.body) {
                    const opts = {bubbles: true, cancelable: true};
                    clickTarget.dispatchEvent(new MouseEvent('mousedown', opts));
                    clickTarget.dispatchEvent(new MouseEvent('mouseup', opts));
                    clickTarget.dispatchEvent(new MouseEvent('click', opts));
                }
                return {open: true, mode: 'modal-click'};
            }
            return {open: true, mode: 'escape'};
        }""",
            eid,
        )
        if isinstance(dp_state, dict) and dp_state.get("open") and dp_state.get("mode") == "escape":
            # Нажимаем Escape ДО blur(), пока фокус на поле ввода (jQuery UI Datepicker слушает keydown на input),
            # а если календарь остался открыт (например, сторонний виджет), закрываем безопасным кликом по body.
            active_page.keyboard.press("Escape")
            try:
                active_page.wait_for_timeout(80)
                still_open = target_frame.evaluate(
                    """() => {
                        const d = document.getElementById('ui-datepicker-div');
                        if (!d) return false;
                        const cs = window.getComputedStyle(d);
                        return cs.display !== 'none' && cs.visibility !== 'hidden';
                    }"""
                )
                if still_open:
                    target_frame.evaluate(
                        """() => {
                            const opts = {bubbles: true, cancelable: true};
                            document.body.dispatchEvent(new MouseEvent('mousedown', opts));
                            document.body.dispatchEvent(new MouseEvent('mouseup', opts));
                            document.body.dispatchEvent(new MouseEvent('click', opts));
                        }"""
                    )
                    active_page.wait_for_timeout(60)
            except Exception:
                pass
    except Exception:
        pass


def _safe_blur_element(target_frame, eid: int, find_el_js: str) -> None:
    """Безопасно снимает фокус с поля (change + blur) без кликов по другим частям страницы.

    Для toggle-контролов (checkbox/radio/switch) синтетический 'change' НЕ диспатчится:
    ряд фреймворков (Vue/React) трактуют его как пользовательское действие и откатывают
    реально достигнутое состояние чекбокса (gotcha: Holyweb/Huntflow consent — форма
    отклонялась с 'заполните все обязательные поля', хотя el.checked=true сразу после клика).
    Определение toggle — структурное (type/role атрибут), не по ключевым словам.
    """
    try:
        target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const el = _findAgentEl(id);
            if (!el) return;
            const tag = (el.tagName || '').toLowerCase();
            const type = (el.getAttribute('type') || '').toLowerCase();
            const role = (el.getAttribute('role') || '').toLowerCase();
            const isToggle = (tag === 'input' && (type === 'checkbox' || type === 'radio'))
                || role === 'checkbox' || role === 'radio' || role === 'switch';
            if (!isToggle) {
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }
            if (typeof el.blur === 'function') el.blur();
            el.dispatchEvent(new FocusEvent('blur', {bubbles: true}));
        }""",
            eid,
        )
    except Exception:
        pass


_DIAL_CODE_EXTRACT_RE = re.compile(r"(?:^|[\s(])(\+\d{1,4})(?=[\s)\-:]|$)")


def _strip_redundant_dial_code(phone_val: str, dial_code: str) -> str:
    """Убирает дублирующий международный префикс (+CC) из номера телефона,
    если такой же код страны уже отображается в отдельном поле/префиксе кода страны."""
    raw = str(phone_val or "").strip()
    code_digits = re.sub(r"\D+", "", str(dial_code or ""))
    if not raw or not code_digits or len(code_digits) > 4:
        return raw
    # Снимаем только явный международный префикс '+CC...' — локальные номера без '+' не трогаем
    # (локальный номер может законно начинаться с тех же цифр, напр. 84... во Вьетнаме).
    m = re.match(rf"^\+\s*\(?{re.escape(code_digits)}\)?[\s\-]*", raw)
    if not m:
        return raw
    stripped = raw[m.end():].strip()
    if len(re.sub(r"\D+", "", stripped)) < 5:
        return raw
    return stripped


def _read_paired_phone_prefix_code(target_frame, eid: int, find_el_js: str) -> str:
    """Читает текущий отображаемый код страны (например, '+84') из отдельного поля/префикса
    рядом с целевым телефонным полем в живом DOM. Возвращает '' если отдельного кода нет."""
    if not target_frame:
        return ""
    try:
        raw_code = target_frame.evaluate(
            """(id) => {
"""
            + find_el_js
            + """
            const el = _findAgentEl(id);
            if (!el) return '';
            const isVis = (n) => {
                if (!n) return false;
                try {
                    if (typeof n.checkVisibility === 'function') {
                        return n.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
                    }
                } catch (e) {}
                const r = n.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) return false;
                const cs = window.getComputedStyle(n);
                return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05;
            };
            const isHiddenComp = (n) => {
                if (!n) return false;
                if (n.getAttribute('aria-hidden') === 'true') return true;
                const cls = (typeof n.className === 'string' ? n.className : '').toLowerCase();
                return cls.includes('requiredinput');
            };
            const countCtrls = (node) => {
                if (!node) return 0;
                const ns = Array.from(node.querySelectorAll(
                    'input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]), textarea, select, [role="combobox"]'
                ));
                return ns.filter(n => !isHiddenComp(n)).length;
            };
            const dialRe = /(?:^|[\\s(])(\\+\\d{1,4})(?=[\\s)\\-:]|$)/;
            const exactDialRe = /^\\+\\d{1,4}$/;
            const phoneWrapSel = '.iti, .react-tel-input, .PhoneInput, [class*="phone-input" i], [class*="tel-input" i], [class*="phone" i]';

            let cur = el.parentElement;
            for (let d = 0; d < 12 && cur && cur !== document.body && cur !== document.documentElement; d++) {
                const cTag = (cur.tagName || '').toLowerCase();
                if (cTag === 'form' || cTag === 'main') break;
                const cCnt = countCtrls(cur);
                if (cCnt > 4) break;

                const isExplicitPhoneBox = cur.matches(phoneWrapSel);

                // 1. Видимые <select> с диал-кодами
                const selects = Array.from(cur.querySelectorAll('select')).filter(s => s !== el && isVis(s));
                for (const s of selects) {
                    const opts = Array.from(s.options || []);
                    const hasDialOpts = isExplicitPhoneBox || opts.filter(o => dialRe.test((o.text || o.value || '').trim())).length >= 2;
                    if (!hasDialOpts) continue;
                    const selOpt = s.options[s.selectedIndex];
                    if (selOpt && !selOpt.disabled && s.value) {
                        const txt = (selOpt.text || selOpt.value || '').trim();
                        const m = dialRe.exec(txt);
                        if (m) return m[1];
                    }
                }

                // 2. Видимые комбобоксы / чипы / индикаторы выбранного кода страны
                const chipNodes = Array.from(cur.querySelectorAll(
                    '[class*="single-value" i], [class*="singleValue" i], [class*="selected-value" i], ' +
                    '[class*="selectedValue" i], .iti__selected-dial-code, .iti__selected-country, ' +
                    '.iti__selected-flag, [class*="dial-code" i], [class*="country-code" i], ' +
                    '[role="combobox"], [aria-haspopup="listbox"]'
                ));
                for (const cn of chipNodes) {
                    if (cn === el || cn.contains(el) || el.contains(cn)) continue;
                    if (cn.closest('[role="listbox"], [role="option"], ul.iti__country-list')) continue;
                    if (!isVis(cn)) continue;
                    const cands = [
                        (cn.value || ''),
                        (cn.innerText || cn.textContent || ''),
                        (cn.getAttribute('title') || ''),
                        (cn.getAttribute('aria-label') || '')
                    ];
                    for (const rawT of cands) {
                        const t = String(rawT || '').trim().replace(/\\s+/g, ' ');
                        if (!t || t.length > 80) continue;
                        const m = dialRe.exec(t);
                        if (m) return m[1];
                    }
                }

                // 3. Статический видимый префикс (+84) в ближайшей обёртке
                if (cCnt <= 2 || isExplicitPhoneBox) {
                    const addonNodes = cur.querySelectorAll('span, div, p, label');
                    for (const an of addonNodes) {
                        if (an === el || an.contains(el) || el.contains(an)) continue;
                        if (an.closest('[role="listbox"], [role="option"], ul.iti__country-list')) continue;
                        if (an.children && an.children.length > 0) continue;
                        if (!isVis(an)) continue;
                        const t = (an.innerText || an.textContent || '').trim();
                        if (exactDialRe.test(t)) return t;
                    }
                }

                cur = cur.parentElement;
            }
            return '';
        }""",
            eid,
        )
        m = _DIAL_CODE_EXTRACT_RE.search(str(raw_code or "").strip())
        return m.group(1) if m else ""
    except Exception:
        return ""


def _exact_already_filled_match(target_el: dict, actual: Optional[str], expected: str) -> bool:
    """Строгая проверка ДО ввода (S0_already_filled): не допускает нечёткого phone endswith,
    чтобы модель могла переписать телефон (например '+15551234567' -> '5551234567') при ошибке валидации."""
    if actual is None or target_el.get("error"):
        return False
    exp_s = expected.strip()
    act_s = actual.strip()
    if not exp_s:
        return act_s == ""
    if target_el.get("contenteditable"):
        return re.sub(r"\s+", " ", act_s).strip() == re.sub(r"\s+", " ", exp_s).strip()
    return act_s == exp_s


def _values_match(target_el: dict, action_name: str, actual: Optional[str], expected: str) -> bool:
    if actual is None:
        return True
    exp_s = expected.strip()
    act_s = actual.strip()
    if action_name == "DATE_PICK" and exp_s:
        return bool(act_s)
    is_phone = (target_el.get("type") or "").lower() == "tel" or (target_el.get("expects") or "").upper() == "PHONE"
    if is_phone and exp_s:
        d_act = re.sub(r"\D+", "", act_s)
        d_exp = re.sub(r"\D+", "", exp_s)
        if d_act and d_exp and (d_act == d_exp or d_act.endswith(d_exp) or d_exp.endswith(d_act)):
            return True
    if not exp_s:
        return act_s == ""
    if target_el.get("contenteditable"):
        norm_act = re.sub(r"\s+", " ", act_s).strip()
        norm_exp = re.sub(r"\s+", " ", exp_s).strip()
        if norm_act == norm_exp:
            return True
    return act_s == exp_s


def execute_text_fill(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    value: str,
    *,
    find_el_js: str,
    url: str = "",
    action_name: str = "TEXT_FILL",
    force_retry: bool = False,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> ActionResult:
    """Заполняет текстовое/датовое поле с перебором стратегий и проверкой сохранения значения."""
    label = (target_el.get("label") or target_el.get("placeholder") or "").strip()
    sig = build_element_signature(target_el)
    f_tag = (target_el.get("tag") or "").lower()
    new_val = str(value or "")
    new_stripped = new_val.strip()

    if f_tag not in ("input", "textarea") and not target_el.get("contenteditable"):
        return ActionResult(
            status="FAILED_RETRYABLE",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=new_val,
            strategy_id="guard",
            detail=f"Cannot fill <{f_tag}> (use click/select/check)",
        )

    is_phone_field = (
        (target_el.get("type") or "").lower() == "tel"
        or (target_el.get("expects") or "").upper() == "PHONE"
    )
    raw_orig_val = new_val
    stripped_dial_code = ""
    if is_phone_field and new_stripped.startswith("+"):
        live_dial = _read_paired_phone_prefix_code(target_frame, eid, find_el_js) or str(
            target_el.get("phonePrefixDialCode") or ""
        ).strip()
        if live_dial:
            cand_local = _strip_redundant_dial_code(new_val, live_dial)
            if cand_local != new_stripped:
                new_val = cand_local
                new_stripped = cand_local
                stripped_dial_code = live_dial

    cur_dom_val = _read_text_value_in_dom(target_frame, eid, find_el_js)
    if not force_retry and cur_dom_val is not None and cur_dom_val and new_stripped and _exact_already_filled_match(target_el, cur_dom_val, new_stripped):
        _safe_blur_element(target_frame, eid, find_el_js)
        return ActionResult(
            status="SKIPPED",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=new_val,
            strategy_id="S0_already_filled",
            detail="already has value",
        )

    def _apply_fill_strategy(strat_id: str, val_to_write: str) -> None:
        if strat_id == "S1_playwright_fill":
            loc.fill(val_to_write, timeout=3000)
        elif strat_id == "S2_click_type":
            loc.click(timeout=2000)
            try:
                loc.press("ControlOrMeta+a")
                loc.press("Backspace")
            except Exception:
                pass
            if len(val_to_write) > 120 or target_el.get("contenteditable"):
                active_page.keyboard.insert_text(val_to_write)
            else:
                loc.type(val_to_write, delay=15, timeout=5000)
            try:
                target_frame.evaluate(
                    "(id) => {\n" + find_el_js + "\n_findAgentEl(id)?.dispatchEvent(new Event('change', {bubbles: true}));\n}",
                    eid,
                )
            except Exception:
                pass
        elif strat_id == "S3_react_setter":
            target_frame.evaluate(
                """([id, v]) => {
"""
                + find_el_js
                + """
                const el = _findAgentEl(id);
                if (!el) return;
                if (el.isContentEditable) {
                    el.focus();
                    el.innerText = v;
                } else {
                    const proto = (el.tagName || '').toLowerCase() === 'textarea'
                        ? window.HTMLTextAreaElement?.prototype
                        : window.HTMLInputElement?.prototype;
                    const setter = proto && Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                    if (setter) setter.call(el, v);
                    else el.value = v;
                }
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""",
                [eid, val_to_write],
            )

    strategies = resolve_strategy_order(url, action_name, sig, session_failed_strategies)
    last_err = ""
    last_strat = strategies[0] if strategies else "S1_playwright_fill"

    for sid in strategies:
        last_strat = sid
        try:
            _apply_fill_strategy(sid, new_val)
        except Exception as e_fill:
            last_err = str(e_fill)[:80]
            _record_strategy_outcome(
                url, action_name, sid, sig, False, last_err, session_failed_strategies
            )
            continue

        _dismiss_datepicker_popup_if_open(active_page, target_frame, eid, find_el_js)
        _safe_blur_element(target_frame, eid, find_el_js)
        try:
            active_page.wait_for_timeout(100)
        except Exception:
            pass
        after_val = _read_text_value_in_dom(target_frame, eid, find_el_js)

        if is_phone_field:
            if stripped_dial_code:
                # Защита от виджетов, которые сбрасывают отдельный код страны при вводе без '+CC'
                post_dial_check = _read_paired_phone_prefix_code(target_frame, eid, find_el_js)
                if not post_dial_check:
                    try:
                        _apply_fill_strategy(sid, raw_orig_val)
                        _safe_blur_element(target_frame, eid, find_el_js)
                        active_page.wait_for_timeout(100)
                        after_val = _read_text_value_in_dom(target_frame, eid, find_el_js)
                        new_val = raw_orig_val
                        new_stripped = raw_orig_val.strip()
                        stripped_dial_code = ""
                    except Exception:
                        pass
            elif after_val and after_val.lstrip().startswith("+"):
                # Кейс Greenhouse / intl-tel-input: ввод '+84833018523' автоматически заполнил
                # отдельное поле Country кодом '+84', оставив дублирующий '+84' в основном поле Phone.
                post_dial = _read_paired_phone_prefix_code(target_frame, eid, find_el_js)
                if post_dial:
                    dedup_local = _strip_redundant_dial_code(new_val, post_dial)
                    if dedup_local == new_stripped:
                        dedup_local = _strip_redundant_dial_code(after_val, post_dial)
                    if dedup_local != new_stripped and dedup_local != after_val.strip():
                        try:
                            _apply_fill_strategy(sid, dedup_local)
                            _safe_blur_element(target_frame, eid, find_el_js)
                            active_page.wait_for_timeout(120)
                            after_val2 = _read_text_value_in_dom(target_frame, eid, find_el_js)
                            post_dial2 = _read_paired_phone_prefix_code(target_frame, eid, find_el_js)
                            if (
                                post_dial2 == post_dial
                                and after_val2
                                and not after_val2.lstrip().startswith("+")
                                and _values_match(target_el, action_name, after_val2, dedup_local)
                            ):
                                new_val = dedup_local
                                new_stripped = dedup_local
                                after_val = after_val2
                                stripped_dial_code = post_dial
                            else:
                                _apply_fill_strategy(sid, new_val)
                                _safe_blur_element(target_frame, eid, find_el_js)
                                active_page.wait_for_timeout(100)
                                after_val = _read_text_value_in_dom(target_frame, eid, find_el_js)
                        except Exception:
                            pass

        ok_match = _values_match(target_el, action_name, after_val, new_stripped)
        if ok_match:
            _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
            done_detail = (
                f"{new_stripped[:24]} (без дубля {stripped_dial_code})"
                if stripped_dial_code
                else new_stripped[:35]
            )
            return ActionResult(
                status="DONE",
                action_name=action_name,
                element_id=eid,
                field_label=label,
                intended_value=new_val,
                strategy_id=sid,
                detail=done_detail,
            )
        last_err = f"value after fill was '{(after_val or '')[:30]}'"
        _record_strategy_outcome(url, action_name, sid, sig, False, last_err, session_failed_strategies)

    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name=action_name,
        element_id=eid,
        field_label=label,
        intended_value=new_val,
        strategy_id=last_strat,
        detail=last_err or "fill did not stick",
    )


def execute_toggle_check(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    want_checked: bool = True,
    *,
    find_el_js: str,
    url: str = "",
    force_retry: bool = False,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> ActionResult:
    """Переключает checkbox / radio / switch с перебором стратегий, поддержкой force_retry и DOM-верификацией."""
    label = (target_el.get("label") or target_el.get("text") or "").strip()
    sig = build_element_signature(target_el)
    action_name = "TOGGLE_CHECK"

    cur_state = _is_toggle_checked_in_dom(target_frame, eid, find_el_js)
    if not force_retry and cur_state is not None and cur_state == want_checked:
        return ActionResult(
            status="SKIPPED",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=str(want_checked),
            strategy_id="S0_already_checked",
            detail="already checked" if want_checked else "already unchecked",
        )

    toggle_fp = _capture_toggle_fingerprint(target_frame, eid, find_el_js)

    def _read_state() -> Optional[bool]:
        st = _is_toggle_checked_in_dom(target_frame, eid, find_el_js)
        if st is None and toggle_fp and _rebind_remounted_toggle_in_dom(target_frame, eid, toggle_fp, find_el_js):
            st = _is_toggle_checked_in_dom(target_frame, eid, find_el_js)
        return st

    strategies = resolve_strategy_order(url, action_name, sig, session_failed_strategies)
    last_strat = strategies[0] if strategies else "S1_peer_radix"
    recheck_via_toggle = bool(force_retry and cur_state is not None and cur_state == want_checked)

    def _run_toggle_attempt(sid: str) -> bool:
        if toggle_fp:
            _rebind_remounted_toggle_in_dom(target_frame, eid, toggle_fp, find_el_js)

        if sid == "S1_peer_radix":
            return bool(
                target_frame.evaluate(
                    """(id) => {
"""
                    + find_el_js
                    + """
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
                }""",
                    eid,
                )
            )
        if sid == "S2_playwright_check":
            # Скрытые 0x0 / opacity:0 / pointer-events:none инпуты (LinkedIn SDUI radio и аналоги)
            # приводят к пустому таймауту Playwright loc.check — пропускаем сразу в пользу S3/S4.
            is_zero_or_hidden = False
            try:
                is_zero_or_hidden = bool(
                    target_frame.evaluate(
                        """(id) => {
"""
                        + find_el_js
                        + """
                        const el = _findAgentEl(id);
                        if (!el) return true;
                        const r = el.getBoundingClientRect();
                        const st = window.getComputedStyle(el);
                        return (r.width <= 0 && r.height <= 0)
                            || st.display === 'none'
                            || st.visibility === 'hidden';
                    }""",
                        eid,
                    )
                )
            except Exception:
                is_zero_or_hidden = False
            if is_zero_or_hidden:
                return False
            if _read_state() is True and want_checked:
                loc.uncheck(timeout=1500, force=True)
                if active_page:
                    active_page.wait_for_timeout(50)
            if want_checked:
                loc.check(timeout=1500, force=True)
            else:
                loc.uncheck(timeout=1500, force=True)
            return True
        if sid == "S3_js_click":
            return bool(
                target_frame.evaluate(
                    """(id) => {
"""
                    + find_el_js
                    + """
                    const el = _findAgentEl(id);
                    if (!el) return false;
                    el.scrollIntoView({block: 'center'});
                    el.click();
                    return true;
                }""",
                    eid,
                )
            )
        if sid == "S4_label_corner":
            el_id = target_frame.evaluate(
                "(id) => {\n" + find_el_js + "\nreturn _findAgentEl(id)?.id || '';\n}",
                eid,
            )
            label_candidates = []
            if el_id:
                label_candidates.append(target_frame.locator(f'label[for="{el_id}"]').first)
            label_candidates.append(loc.locator("xpath=ancestor::label[1]").first)
            label_candidates.append(loc.locator("xpath=following-sibling::label[1]").first)
            label_candidates.append(loc.locator("xpath=preceding-sibling::label[1]").first)
            before_st = _read_state()
            for lbl_loc in label_candidates:
                try:
                    if lbl_loc and lbl_loc.count() > 0:
                        try:
                            lbl_loc.scroll_into_view_if_needed(timeout=1000)
                        except Exception:
                            pass
                        clicked_lbl = False
                        try:
                            lbl_loc.click(position={"x": 6, "y": 6}, timeout=1500, force=True)
                            clicked_lbl = True
                        except Exception:
                            try:
                                lbl_loc.click(timeout=1500, force=True)
                                clicked_lbl = True
                            except Exception:
                                try:
                                    lbl_loc.evaluate("e => e.click()")
                                    clicked_lbl = True
                                except Exception:
                                    pass
                        if not clicked_lbl:
                            continue
                        if active_page:
                            active_page.wait_for_timeout(80)
                        after_st = _read_state()
                        if after_st is not None and after_st != before_st:
                            return True
                except Exception:
                    pass
            return False
        if sid == "S5_focus_space":
            focused = bool(
                target_frame.evaluate(
                    "(id) => {\n" + find_el_js + "\nconst el = _findAgentEl(id); if (!el) return false; el.scrollIntoView({block:'center'}); el.focus(); return true;\n}",
                    eid,
                )
            )
            if not focused:
                return False
            active_page.keyboard.press("Space")
            return True
        if sid == "S6_bbox_click":
            try:
                loc.scroll_into_view_if_needed(timeout=1000)
            except Exception:
                pass
            box = loc.bounding_box(timeout=1000)
            if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                active_page.mouse.click(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
                return True
            return False
        if sid == "S7_wrapper_visual_click":
            return bool(
                target_frame.evaluate(
                    """(id) => {
"""
                    + find_el_js
                    + """
                    const el = _findAgentEl(id);
                    if (!el) return false;
                    const roots = [el.parentElement, el.closest('[class*="checkbox" i], [class*="consent" i], [class*="field" i], label')].filter(Boolean);
                    for (const r of roots) {
                        const candidates = Array.from(r.querySelectorAll('svg, [class*="box" i], [class*="check" i], [class*="indicator" i], span'))
                            .filter(n => n !== el && !n.closest('a'));
                        for (const c of candidates) {
                            const cr = c.getBoundingClientRect();
                            if (cr.width >= 10 && cr.width <= 40 && cr.height >= 10 && cr.height <= 40) {
                                c.scrollIntoView({block: 'center'});
                                c.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                                return true;
                            }
                        }
                    }
                    return false;
                }""",
                    eid,
                )
            )
        return False

    try:
        for sid in strategies:
            last_strat = sid
            try:
                ran = _run_toggle_attempt(sid)
            except Exception:
                ran = False

            if not ran:
                continue

            if active_page:
                try:
                    active_page.wait_for_timeout(80)
                except Exception:
                    pass
            now_state = _read_state()
            if recheck_via_toggle:
                if sid != "S2_playwright_check" and now_state == cur_state:
                    continue
                if now_state is not None and now_state != want_checked:
                    try:
                        _run_toggle_attempt(sid)
                        if active_page:
                            active_page.wait_for_timeout(80)
                        now_state = _read_state()
                    except Exception:
                        pass

            if now_state == want_checked:
                _safe_blur_element(target_frame, eid, find_el_js)
                _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                return ActionResult(
                    status="DONE",
                    action_name=action_name,
                    element_id=eid,
                    field_label=label,
                    intended_value=str(want_checked),
                    strategy_id=sid,
                    detail="checked" if want_checked else "unchecked",
                )
            _record_strategy_outcome(
                url, action_name, sid, sig, False, f"remained not {want_checked}", session_failed_strategies
            )

        if recheck_via_toggle and _read_state() != want_checked:
            try:
                if want_checked:
                    loc.check(timeout=1500, force=True)
                else:
                    loc.uncheck(timeout=1500, force=True)
            except Exception:
                pass

        final_state = _read_state()
        diag = ""
        try:
            d = target_frame.evaluate(
                """(id) => {
"""
                + find_el_js
                + """
                const el = _findAgentEl(id);
                if (!el) return '';
                const r = el.getBoundingClientRect();
                return `${el.tagName.toLowerCase()}[${el.type||''}] dis=${!!el.disabled} ro=${!!el.readOnly} rect=${Math.round(r.width)}x${Math.round(r.height)}`;
            }""",
                eid,
            )
            if d:
                diag = f" [{d}]"
        except Exception:
            pass
        return ActionResult(
            status="FAILED_RETRYABLE",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=str(want_checked),
            strategy_id=last_strat,
            detail=f"Checkbox state remained {final_state} (wanted {want_checked}){diag}",
        )
    finally:
        _cleanup_toggle_markers(target_frame, toggle_fp, find_el_js)


def execute_dropdown_or_autocomplete(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    value: str,
    *,
    find_el_js: str,
    llm_client=None,
    model_name: str = "qwen/qwen3.5-9b",
    candidate_context: str = "",
    qa_context: str = "",
    url: str = "",
    action_name: str = "DROPDOWN_PICK",
    keep_open_on_in_progress: bool = True,
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> ActionResult:
    """Выбор из выпадающего списка или автокомплита с поддержкой стратегий и IN_PROGRESS."""
    label = (target_el.get("label") or target_el.get("placeholder") or "").strip()
    sig = build_element_signature(target_el)
    preferred = resolve_strategy_order(url, action_name, sig, session_failed_strategies)

    meta_out: Dict[str, Any] = {}
    ok, msg = select_dropdown_option(
        active_page=active_page,
        target_frame=target_frame,
        loc=loc,
        eid=eid,
        target_el=target_el,
        val_str=str(value or ""),
        find_el_js=find_el_js,
        llm_client=llm_client,
        model_name=model_name,
        candidate_context=candidate_context,
        qa_context=qa_context,
        preferred_strategies=preferred,
        keep_open_on_in_progress=keep_open_on_in_progress,
        meta_out=meta_out,
    )

    strat = str(meta_out.get("strategy_id") or (preferred[0] if preferred else "S1_click_option"))
    opened_opts = list(meta_out.get("opened_options") or [])

    if ok:
        picked_m = re.match(r"^(?:Already selected|Selected)\s+'([^']+)'", msg or "")
        picked_val = picked_m.group(1) if picked_m else ""
        if msg.startswith("Already selected"):
            return ActionResult(
                status="SKIPPED",
                action_name=action_name,
                element_id=eid,
                field_label=label,
                intended_value=str(value),
                strategy_id=strat,
                detail=msg,
                opened_options=opened_opts,
                selected_value=picked_val,
            )
        _record_strategy_outcome(url, action_name, strat, sig, True, "", session_failed_strategies)
        return ActionResult(
            status="DONE",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=str(value),
            strategy_id=strat,
            detail=msg,
            opened_options=opened_opts,
            selected_value=picked_val,
            dom_changed=(action_name == "AUTOCOMPLETE_PICK"),
        )

    _record_strategy_outcome(url, action_name, strat, sig, False, msg, session_failed_strategies)
    if meta_out.get("in_progress"):
        dd_detail = msg
        dd_type = str(meta_out.get("dropdown_type") or "")
        if dd_type and dd_type not in ("unknown", "") and "Dropdown type" not in dd_detail:
            dd_detail += f" [Dropdown type: {dd_type}]"
        return ActionResult(
            status="IN_PROGRESS",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=str(value),
            strategy_id=strat,
            detail=dd_detail,
            opened_options=opened_opts,
        )

    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name=action_name,
        element_id=eid,
        field_label=label,
        intended_value=str(value),
        strategy_id=strat,
        detail=msg,
        opened_options=opened_opts,
    )


def human_mouse_approach(page, loc) -> None:
    """
    Подводит курсор к элементу «как человек» перед кликом: подъезд с расстояния 40–100px
    шагами с микро-паузами. DataDome и другие антиботы записывают динамику мыши: мгновенный
    телепорт курсора к кнопке Apply сразу после загрузки страницы — типичный бот-сигнал.
    Любые ошибки проглатывает: лучше пропустить подъезд, чем сломать сам клик.
    """
    import random as _rnd
    try:
        bbox = loc.bounding_box()
        if not bbox or bbox.get("width", 0) <= 0:
            return
        target_x = bbox["x"] + bbox["width"] * (0.35 + _rnd.random() * 0.3)
        target_y = bbox["y"] + bbox["height"] * (0.35 + _rnd.random() * 0.3)
        origin_x = target_x - (40 + _rnd.random() * 60)
        origin_y = target_y + (_rnd.random() * 2 - 1) * (30 + _rnd.random() * 60)
        page.mouse.move(origin_x, origin_y, steps=8)
        page.wait_for_timeout(int(60 + _rnd.random() * 150))
        page.mouse.move(target_x, target_y, steps=12)
        page.wait_for_timeout(int(40 + _rnd.random() * 120))
    except Exception:
        pass


def execute_option_or_nav_click(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    value: str = "",
    *,
    find_el_js: str,
    url: str = "",
    action_name: str = "NAV_CLICK",
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
    defer_telemetry: bool = False,
) -> ActionResult:
    """Кликает по option-кнопке (Yes/No), навигационной кнопке или кнопке Submit с перебором стратегий."""
    label = (target_el.get("label") or target_el.get("text") or "").strip()
    sig = build_element_signature(target_el)

    if target_el.get("isOptionButton") and target_el.get("checked"):
        return ActionResult(
            status="SKIPPED",
            action_name=action_name,
            element_id=eid,
            field_label=label,
            intended_value=value,
            strategy_id="S0_already_selected",
            detail="already selected",
        )

    strategies = resolve_strategy_order(url, action_name, sig, session_failed_strategies)
    last_err = ""
    last_strat = strategies[0] if strategies else "S1_playwright_click"

    for sid in strategies:
        last_strat = sid
        try:
            if sid == "S1_playwright_click":
                human_mouse_approach(active_page, loc)
                loc.click(timeout=3000)
            elif sid in ("S2_force_click", "S5_force_click"):
                loc.click(timeout=2000, force=True)
            elif sid in ("S2_js_click", "S3_js_click"):
                target_frame.evaluate(
                    """(id) => {
"""
                    + find_el_js
                    + """
                    const el = _findAgentEl(id);
                    if (el) {
                        el.scrollIntoView({block: 'center', inline: 'center'});
                        el.click();
                    }
                }""",
                    eid,
                )
            elif sid == "S3_pointer_mouse_click":
                try:
                    loc.scroll_into_view_if_needed(timeout=1500)
                except Exception:
                    pass
                box = None
                try:
                    box = loc.bounding_box(timeout=1500)
                except Exception:
                    box = None
                if box and box.get("width", 0) > 0 and box.get("height", 0) > 0 and active_page is not None:
                    active_page.mouse.click(
                        box["x"] + box["width"] / 2.0,
                        box["y"] + box["height"] / 2.0,
                    )
                else:
                    target_frame.evaluate(
                        """(id) => {
"""
                        + find_el_js
                        + """
                        const el = _findAgentEl(id);
                        if (!el) return;
                        el.scrollIntoView({block: 'center', inline: 'center'});
                        for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                            el.dispatchEvent(new MouseEvent(evType, {bubbles: true, cancelable: true, view: window}));
                        }
                    }""",
                        eid,
                    )
            elif sid == "S4_form_request_submit":
                submitted_via_form = bool(
                    target_frame.evaluate(
                        """(id) => {
"""
                        + find_el_js
                        + """
                        const el = _findAgentEl(id);
                        if (!el) return false;
                        el.scrollIntoView({block: 'center', inline: 'center'});
                        const form = el.form || el.closest('form');
                        if (form && typeof form.requestSubmit === 'function') {
                            try {
                                form.requestSubmit(el);
                                return true;
                            } catch (e) {
                                form.requestSubmit();
                                return true;
                            }
                        }
                        if (form && typeof form.submit === 'function') {
                            form.submit();
                            return true;
                        }
                        return false;
                    }""",
                        eid,
                    )
                )
                if not submitted_via_form:
                    loc.focus(timeout=1500)
                    loc.press("Enter", timeout=1500)
            if not defer_telemetry:
                _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
            opt_txt = (target_el.get("text") or value or label)[:30]
            return ActionResult(
                status="DONE",
                action_name=action_name,
                element_id=eid,
                field_label=label,
                intended_value=value,
                strategy_id=sid,
                detail=opt_txt,
                dom_changed=(action_name in ("NAV_CLICK", "SUBMIT_CLICK")),
            )
        except Exception as e_clk:
            last_err = str(e_clk)[:80]
            _record_strategy_outcome(url, action_name, sid, sig, False, last_err, session_failed_strategies)

    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name=action_name,
        element_id=eid,
        field_label=label,
        intended_value=value,
        strategy_id=last_strat,
        detail=last_err or "click failed",
    )


_FILE_WIDGET_RECT_HELPER_JS = """
const _fileWidgetRect = (el) => {
    if (!el || !el.getBoundingClientRect) return null;
    const toAbs = (r) => ({
        x: Math.round(r.x + window.scrollX),
        y: Math.round(r.y + window.scrollY),
        w: Math.round(r.width || 0),
        h: Math.round(r.height || 0),
    });
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return toAbs(r);
    if (el.id) {
        try {
            const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
            if (lbl) {
                const lr = lbl.getBoundingClientRect();
                const lcs = window.getComputedStyle(lbl);
                if (lr.width > 0 && lr.height > 0 && lcs.display !== 'none' && lcs.visibility !== 'hidden') {
                    return toAbs(lr);
                }
            }
        } catch (_) {}
    }
    let anc = el.parentElement;
    for (let i = 0; i < 6 && anc && anc !== document.body && anc !== document.documentElement; i++) {
        if ((anc.tagName || '').toLowerCase() === 'form') break;
        const ar = anc.getBoundingClientRect();
        const cs = window.getComputedStyle(anc);
        if (ar.width > 0 && ar.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden') {
            return toAbs(ar);
        }
        anc = anc.parentElement;
    }
    return null;
};
"""


def _capture_file_input_rect(loc) -> Optional[Dict[str, int]]:
    """Абсолютная позиция виджета загрузки на странице — якорь для верификации чипа после attach.

    Для скрытых `input[type="file"]` (`display: none` / `0x0`, как в Phenom/Clarivate и React dropzone)
    поднимается к видимому `label[for=id]` или ближайшему видимому контейнеру-виджету (до 6 предков),
    а при отсутствии видимого прямоугольника возвращает None (никогда не `{x: 0, y: 0}`).
    """
    try:
        rect = loc.evaluate(
            f"el => {{{_FILE_WIDGET_RECT_HELPER_JS} return _fileWidgetRect(el); }}",
            timeout=1500,
        )
        if isinstance(rect, dict) and rect.get("y") is not None:
            return {
                "x": int(rect["x"]),
                "y": int(rect["y"]),
                "w": int(rect.get("w") or 0),
                "h": int(rect.get("h") or 0),
            }
    except Exception:
        pass
    return None


def _chip_rect_for(page, basename: str):
    """Абсолютный rect самого глубокого узла с точным именем файла (или None)."""
    try:
        return page.evaluate(
            """(name) => {
                let deepest = null;
                for (const n of document.querySelectorAll('div, span, p, li, strong, b, em, a, label, td')) {
                    if ((n.innerText || '').includes(name)) {
                        if (!deepest || deepest.contains(n)) deepest = n;
                    }
                }
                if (!deepest) return null;
                const r = deepest.getBoundingClientRect();
                return { x: Math.round(r.x + window.scrollX), y: Math.round(r.y + window.scrollY) };
            }""",
            basename,
        )
    except Exception:
        return None


def _file_input_near_scan_y(active_page, target_el: dict):
    """Ближайший input[type=file] к scan-time позиции целевого элемента (геометрический fallback,
    когда data-agent-id locator устарел после React re-render и loc не разрешается).
    Возвращает Locator или None; лимит 400px по Y — только структурная геометрия."""
    y = target_el.get("y")
    if y is None:
        return None
    try:
        idx = active_page.evaluate(
            f"""(scanY) => {{
                {_FILE_WIDGET_RECT_HELPER_JS}
                const inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                let best = -1, bestDist = Infinity;
                inputs.forEach((el, i) => {{
                    const wr = _fileWidgetRect(el);
                    const ry = wr ? wr.y : (el.getBoundingClientRect().y + window.scrollY);
                    const dist = Math.abs(ry - scanY);
                    if (dist < bestDist) {{ bestDist = dist; best = i; }}
                }});
                return bestDist <= 400 ? best : -1;
            }}""",
            int(y),
        )
    except Exception:
        return None
    if idx is None or int(idx) < 0:
        return None
    return active_page.locator('input[type="file"]').nth(int(idx))


def _page_upload_progress_active(page) -> bool:
    """Структурный DOM-сигнал хода загрузки: индикатор прогресса/spinner присутствует на странице.

    Используется только как DOM-сигнал состояния загрузки (продление дедлайна верификации и
    диагностика зависшей выгрузки), никогда — как семантическое решение по ключевым словам.
    """
    try:
        n = page.evaluate(
            """() => document.querySelectorAll(
                '[role="progressbar"], [class*="progress"], [class*="spinner"], [class*="uploading"]'
            ).length"""
        )
        return int(n or 0) > 0
    except Exception:
        return False


def _await_upload_dom_confirmation(
    page,
    input_locator,
    upload_path: str,
    timeout_ms: int = 9000,
    poll_ms: int = 300,
    anchor_rect: Optional[Dict[str, int]] = None,
    extend_while_progress_ms: int = 15000,
    chip_grace_ms: int = 4000,
) -> Tuple[bool, str, bool]:
    """
    Ожидание ЗАВЕРШЕНИЯ прикрепления резюме через структурные DOM-сигналы (без ключевых слов):
    оба сигнала опрашиваются ПАРАЛЛЕЛЬНО на каждом тике:
    Сигнал A: input.files содержит ожидаемый файл (evaluate с таймаутом — React может detach'нуть
      input; input_locator=None -> верификация только по чипу — например, после file chooser,
      либо для сайтов вроде Greenhouse, которые очищают input сразу после успешной выгрузки);
    Сигнал B: чип с именем файла ищется через page.evaluate в месте ОРИГИНАЛЬНОГО поля (anchor rect),
      а не обходом родителей вверх — иначе чип соседнего виджета (например, cover letter) ложно
      подтверждает resume-upload. Дедлайны по реальному времени (time.monotonic), чтобы отсоединённый
      элемент не вешал poll-цикл на минуты.
    Адаптивный дедлайн: если во время опроса на странице виден индикатор хода загрузки
    (progressbar/spinner), дедлайн продлевается на extend_while_progress_ms — медленная серверная
    выгрузка (presigned S3 на Greenhouse) не обрывается преждевременно; при исчезновении индикатора
    без чипа верификация завершается сразу. Возвращает (confirmed, detail).
    """
    basename = os.path.basename(upload_path)
    if anchor_rect is None and input_locator is not None:
        anchor_rect = _capture_file_input_rect(input_locator)

    file_inputs_count = 0
    try:
        file_inputs_count = int(
            page.evaluate("() => document.querySelectorAll('input[type=\"file\"]').length") or 0
        )
    except Exception:
        file_inputs_count = 0

    def _chip_state():
        chip = _chip_rect_for(page, basename)
        if not isinstance(chip, dict):
            return "missing", None
        if anchor_rect is None:
            return "ok", chip
        dx = abs(chip["x"] - anchor_rect["x"])
        dy = abs(chip["y"] - anchor_rect["y"])
        # На широких dropzone-карточках кнопка загрузки может стоять справа (x≈713), а чип имени файла —
        # слева в той же горизонтальной полосе (x≈84), поэтому по X допускаем ширину контейнера (≤950px),
        # сохраняя жёсткую вертикальную изоляцию между соседними виджетами (Resume vs Cover Letter: |dy|≤300px).
        near = dx <= 950 and dy <= 300
        # Если на странице ровно один input[type="file"], чип с точным basename не может принадлежать
        # другому виджету загрузки — допускаем увеличенный вертикальный отступ (например, список загруженных файлов ниже карточки).
        if not near and file_inputs_count == 1 and dy <= 650:
            near = True
        return ("ok" if near else "far"), chip

    def _files_ok(timeout: int = 1500):
        if input_locator is None:
            return False
        try:
            file_state = input_locator.evaluate(
                "el => ({ n: el.files ? el.files.length : 0, name: (el.files && el.files[0]) ? el.files[0].name : '' })",
                timeout=timeout,
            )
            return isinstance(file_state, dict) and int(file_state.get("n") or 0) > 0 \
                and str(file_state.get("name") or "") == basename
        except Exception:
            return False

    in_file_ok = False
    chip_state, chip_rect = "missing", None
    saw_progress = False
    file_deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < file_deadline:
        chip_state, chip_rect = _chip_state()
        if chip_state == "ok":
            # Уточнить вердикт: чип мог появиться рядом с всё ещё заполненным input.files.
            if _files_ok(timeout=400):
                in_file_ok = True
            break
        if _files_ok():
            in_file_ok = True
            break
        if not saw_progress and _page_upload_progress_active(page):
            saw_progress = True
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:
            break

    # Grace-окно: input.files подтверждён, но чип ещё не виден — виджет может дорендерить чип
    # после серверного ответа (Greenhouse чип появляется лишь после 201 от S3). Короткое дедлайн-
    # окно на чип защищает от преждевременного вердикта по files_ok.
    if in_file_ok and chip_state != "ok" and chip_grace_ms > 0:
        grace_deadline = time.monotonic() + chip_grace_ms / 1000.0
        while time.monotonic() < grace_deadline:
            chip_state, chip_rect = _chip_state()
            if chip_state in ("ok", "far"):
                break
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                break

    # Адаптивное продление: индикатор хода загрузки активен — серверная выгрузка может идти долго
    # (Greenhouse грузит файл на presigned S3; чип появляется только после успешного ответа).
    if not in_file_ok and chip_state != "ok" and saw_progress and extend_while_progress_ms > 0:
        ext_deadline = time.monotonic() + extend_while_progress_ms / 1000.0
        while time.monotonic() < ext_deadline:
            chip_state, chip_rect = _chip_state()
            if chip_state == "ok":
                break
            if _files_ok():
                in_file_ok = True
                break
            if not _page_upload_progress_active(page):
                break  # индикатор исчез без чипа — выгрузка оборвалась, дальше ждать нечего
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                break

    if in_file_ok:
        if chip_state == "ok":
            return True, "input.files подтверждён + чип с именем файла на месте поля", False
        if chip_state == "far":
            return False, (
                f"input.files заполнен, но чип с именем файла далеко от поля (chip={chip_rect}) — "
                "attach мог уйти в другой виджет"
            ), False
        # input.files заполнен, но чип не появился даже после grace-окна: виджет мог проигнорировать
        # синтетическое событие (React требует нативный file chooser). Стратегия НЕ считает успех —
        # soft_attached позволяет execute_upload_cv попробовать следующую стратегию.
        return False, "input.files заполнен, но чип с именем файла не появился — виджет мог проигнорировать синтетическое событие", True
    if chip_state == "ok":
        return True, "input был заменён React; чип с именем файла на месте оригинального поля", False
    if chip_state == "far":
        return False, (
            f"input.files пуст; чип с именем файла далеко от поля (chip={chip_rect}) — "
            "attach ушёл в другой виджет"
        ), False
    return False, f"input.files пуст после {timeout_ms} мс и чип с именем файла не найден — прикрепление не состоялось", False


def _upload_result_after_verify(
    active_page,
    confirmed: bool,
    confirm_detail: str,
    eid: int,
    label: str,
    upload_path: str,
    strategy_id: str,
    soft: bool = False,
) -> ActionResult:
    """Вердикт UPLOAD_CV по факту DOM-верификации прикрепления (DOM_CHANGED либо FAILED_RETRYABLE).
    soft=True: файл установлен в input, но чип не подтверждён — стратегия не засчитывает успех,
    execute_upload_cv пробует следующую стратегию (sites без чипа верифицируются в конце перебора)."""
    basename = os.path.basename(upload_path)
    if confirmed:
        try:
            from core.browser_streamer import update_stream
            update_stream(action=f"Резюме прикреплено: {basename}", url=active_page.url, page=active_page)
        except Exception:
            pass
        return ActionResult(
            status="DOM_CHANGED",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label=label,
            intended_value=upload_path,
            strategy_id=strategy_id,
            detail=f"CV attached: {basename} ({confirm_detail})",
            dom_changed=True,
        )
    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name="UPLOAD_CV",
        element_id=eid,
        field_label=label,
        intended_value=upload_path,
        strategy_id=strategy_id,
        detail=f"DOM НЕ подтвердил прикрепление: {confirm_detail}",
        dom_changed=False,
        soft_attached=soft,
    )


def _upload_result_after_set(
    active_page,
    input_locator,
    eid: int,
    label: str,
    upload_path: str,
    strategy_id: str,
    anchor_rect: Optional[Dict[str, int]] = None,
) -> ActionResult:
    """Вердикт UPLOAD_CV после DOM-верификации прикрепления (для стратегий с Direct set_input_files)."""
    confirmed, confirm_detail, soft = _await_upload_dom_confirmation(
        active_page, input_locator, upload_path, anchor_rect=anchor_rect
    )
    return _upload_result_after_verify(
        active_page, confirmed, confirm_detail, eid, label, upload_path, strategy_id, soft=soft
    )


def _upload_fail(eid, label, upload_path, sid, detail):
    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name="UPLOAD_CV",
        element_id=eid,
        field_label=label,
        intended_value=upload_path,
        strategy_id=sid,
        detail=detail[:150],
        dom_changed=False,
    )


def _upload_strategy_s1(active_page, target_frame, loc, eid, target_el, upload_path, label):
    """S1: прямой file input — целевой элемент или единственный input[type=file] на странице."""
    f_tag = (target_el.get("tag") or "").lower()
    f_type = (target_el.get("type") or "").lower()
    candidate = None
    if f_tag == "input" and f_type == "file":
        candidate = loc
        try:
            if target_el.get("label"):
                target_frame.locator(f'label:has-text("{target_el["label"][:30]}")').first.scroll_into_view_if_needed(timeout=1000)
        except Exception:
            pass
    else:
        file_input = target_frame.locator('input[type="file"]')
        if file_input.count() == 1:
            candidate = file_input.first
    if candidate is None:
        candidate = _file_input_near_scan_y(active_page, target_el)
    if candidate is None:
        return None
    anchor = _capture_file_input_rect(candidate)
    try:
        candidate.set_input_files(upload_path, timeout=5000)
    except Exception as e:
        # loc устарел — повторить через геометрический fallback на ближайший file input.
        fallback = _file_input_near_scan_y(active_page, target_el)
        if fallback is not None and fallback is not candidate:
            try:
                fallback.set_input_files(upload_path, timeout=5000)
                anchor = _capture_file_input_rect(fallback) or anchor
                candidate = fallback
            except Exception:
                return _upload_fail(eid, label, upload_path, "S1_set_input_files", f"set_input_files failed: {str(e)[:80]}")
        else:
            return _upload_fail(eid, label, upload_path, "S1_set_input_files", f"set_input_files failed: {str(e)[:80]}")
    return _upload_result_after_set(
        active_page, candidate, eid, label, upload_path, "S1_set_input_files", anchor_rect=anchor
    )


def _upload_strategy_s2(active_page, target_frame, loc, eid, target_el, upload_path, label):
    """S2: ancestor-поиск input[type=file] рядом с целевым элементом (виджет-обёртка)."""
    for ancestor_depth in (1, 2, 3):
        try:
            scoped = loc.locator(f'xpath={"../" * ancestor_depth}input[@type="file"]').first
            if scoped.count() > 0:
                anchor = _capture_file_input_rect(scoped)
                scoped.set_input_files(upload_path, timeout=5000)
                return _upload_result_after_set(
                    active_page, scoped, eid, label, upload_path, "S2_ancestor_input", anchor_rect=anchor
                )
        except Exception:
            continue
    return None


# Структурный триггер file chooser для скрытого file-input: label[for=id] (видимый) либо ближайшая
# кнопка внутри виджета (до 5 родителей вверх). Никаких ключевых слов — только DOM-структура.
_UPLOAD_TRIGGER_JS = """(el) => {
    let trig = null;
    if (el.id) {
        try { trig = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); } catch (_) {}
        if (trig && !(trig.offsetWidth || trig.offsetHeight || trig.getClientRects().length)) trig = null;
    }
    if (!trig) {
        let node = el;
        for (let d = 0; d < 5 && node; d++) {
            node = node.parentElement;
            if (node) { const b = node.querySelector('button'); if (b) { trig = b; break; } }
        }
    }
    if (!trig) return false;
    trig.click();
    return true;
}"""


def _upload_strategy_s3(active_page, target_frame, loc, eid, target_el, upload_path, label):
    """S3: нативный file chooser — клик по виджету/элементу, перехват системного диалога выбора файла.

    Универсальный путь для виджетов, где целевой элемент не является file-input (кнопка «Attach», label,
    контейнер). Если целевой элемент САМ является file-input и сайт блокирует нативный пикер на нём
    (Greenhouse скрывает input за виджетом), клик выполняется по структурному триггеру: label[for=id]
    либо ближайшая button внутри виджета. Верификация чипом на месте виджета; input_locator=None —
    сайт может очистить input сразу после выгрузки файла на сервер (Greenhouse).
    """
    anchor = _capture_file_input_rect(loc)
    is_file_input = False
    try:
        is_file_input = bool(loc.evaluate("el => el.tagName === 'INPUT' && el.type === 'file'"))
    except Exception:
        pass
    try:
        with active_page.expect_file_chooser(timeout=6000) as fc_info:
            triggered = False
            if is_file_input:
                # Нативный пикер на самом input может быть заблокирован виджетом —
                # кликаем структурный триггер (label/кнопка), он откроет chooser.
                try:
                    triggered = bool(loc.evaluate(_UPLOAD_TRIGGER_JS))
                except Exception:
                    triggered = False
            if not triggered:
                try:
                    loc.click(force=True, timeout=3000)
                except Exception:
                    # нативный клик заблокирован (overlay/скрытый элемент) — JS-клик по элементу.
                    loc.evaluate("el => el.click()", timeout=2000)
        fc_info.value.set_files(upload_path)
    except Exception as e:
        return _upload_fail(eid, label, upload_path, "S3_file_chooser", f"file chooser failed: {str(e)[:80]}")
    confirmed, detail, soft = _await_upload_dom_confirmation(active_page, None, upload_path, anchor_rect=anchor)
    return _upload_result_after_verify(active_page, confirmed, detail, eid, label, upload_path, "S3_file_chooser", soft=soft)


def _upload_strategy_s4(active_page, target_frame, loc, eid, target_el, upload_path, label):
    """S4: file-input ближайший к позиции целевого элемента (после React re-render input мог быть заменён/перестроен)."""
    anchor = _capture_file_input_rect(loc)
    if anchor is None:
        return None
    try:
        idx = active_page.evaluate(
            f"""(anchor) => {{
                {_FILE_WIDGET_RECT_HELPER_JS}
                const inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                let best = -1, bestDist = Infinity;
                inputs.forEach((el, i) => {{
                    const wr = _fileWidgetRect(el);
                    const r = el.getBoundingClientRect();
                    const x = wr ? wr.x : (r.x + window.scrollX);
                    const y = wr ? wr.y : (r.y + window.scrollY);
                    const dist = Math.hypot(x - anchor.x, y - anchor.y);
                    if (dist < bestDist) {{ bestDist = dist; best = i; }}
                }});
                return best;
            }}""",
            anchor,
        )
    except Exception:
        return None
    if idx is None or int(idx) < 0:
        return None
    candidate = active_page.locator('input[type="file"]').nth(int(idx))
    anchor2 = _capture_file_input_rect(candidate)
    try:
        candidate.set_input_files(upload_path, timeout=5000)
    except Exception as e:
        return _upload_fail(eid, label, upload_path, "S4_input_by_anchor", f"set_input_files failed: {str(e)[:80]}")
    return _upload_result_after_set(
        active_page, candidate, eid, label, upload_path, "S4_input_by_anchor", anchor_rect=anchor2
    )


UPLOAD_STRATEGIES = {
    "S1_set_input_files": _upload_strategy_s1,
    "S2_ancestor_input": _upload_strategy_s2,
    "S3_file_chooser": _upload_strategy_s3,
    "S4_input_by_anchor": _upload_strategy_s4,
}


def execute_upload_cv(
    active_page,
    target_frame,
    loc,
    eid: int,
    target_el: dict,
    upload_path: str,
    url: str = "",
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
) -> ActionResult:
    """
    Универсальная загрузка файла резюме с перебором стратегий (S1..S4). Порядок стратегий ранжируется
    телеметрией домена (resolve_strategy_order) и историей неудач текущей сессии; каждая стратегия
    верифицируется DOM-подтверждением прикрепления, провал одной не блокирует остальные — агент
    пробует следующий способ вставки файла, даже если первый не сработал.
    """
    label = (target_el.get("label") or target_el.get("text") or "Resume").strip()
    if not upload_path or not os.path.exists(upload_path):
        return ActionResult(
            status="FAILED_RETRYABLE",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label=label,
            intended_value=str(upload_path),
            strategy_id="guard",
            detail=f"Resume file not found: {upload_path}",
        )

    f_tag = (target_el.get("tag") or "").lower()
    f_type = (target_el.get("type") or "").lower()
    f_href = (target_el.get("href") or "").strip()

    if f_tag == "a" and f_href and not f_href.startswith("#"):
        return ActionResult(
            status="FAILED_RETRYABLE",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label=label,
            intended_value=upload_path,
            strategy_id="guard",
            detail=f"Element is a navigation link (href='{f_href}'), not a file upload trigger",
        )
    if f_type == "submit":
        return ActionResult(
            status="FAILED_RETRYABLE",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label=label,
            intended_value=upload_path,
            strategy_id="guard",
            detail="Element is a submit button, not a file upload trigger",
        )

    # Структурная защита от повторной привязки: если чип с этим именем файла уже находится рядом
    # с целевым элементом (scan-time Y) — прикрепление уже состоялось; не перезаписывать его
    # в соседний виджет (например, cover letter рядом с resume).
    try:
        scan_y = target_el.get("y")
        chip = _chip_rect_for(active_page, os.path.basename(upload_path)) if scan_y is not None else None
        if isinstance(chip, dict) and abs(int(chip["y"]) - int(scan_y)) <= 300:
            return ActionResult(
                status="DOM_CHANGED",
                action_name="UPLOAD_CV",
                element_id=eid,
                field_label=label,
                intended_value=upload_path,
                strategy_id="guard",
                detail=f"Файл уже прикреплён рядом с целевым полем ({os.path.basename(upload_path)})",
                dom_changed=True,
            )
    except Exception:
        pass

    sig = build_element_signature(target_el)
    strategies = resolve_strategy_order(url, "UPLOAD_CV", sig, session_failed_strategies)
    attempts: List[str] = []
    last_res = None
    soft_seen = False
    for sid in strategies:
        fn = UPLOAD_STRATEGIES.get(sid)
        if fn is None:
            continue
        try:
            res = fn(active_page, target_frame, loc, eid, target_el, upload_path, label)
        except Exception as e:
            res = _upload_fail(eid, label, upload_path, sid, f"strategy exception: {str(e)[:80]}")
        if res is None:
            attempts.append(f"{sid}: не применима")
            continue
        if res.ok:
            _record_strategy_outcome(url, "UPLOAD_CV", sid, sig, True, "", session_failed_strategies)
            return res
        if res.soft_attached:
            # Файл лёг в input, но чип не подтверждён — виджет мог проигнорировать синтетику;
            # запоминаем и продолжаем перебор: следующая стратегия (напр. S3 file chooser)
            # может выгрузить файл по-настоящему.
            soft_seen = True
        attempts.append(f"{sid}: {res.detail}")
        _record_strategy_outcome(url, "UPLOAD_CV", sid, sig, False, res.detail, session_failed_strategies)
        last_res = res

    if soft_seen and last_res is not None:
        sid = last_res.strategy_id or "soft"
        # Фактический исход — успех (файл в input, чип не рендерится на сайтах без чипа):
        # исправляем телеметрию и ранг стратегий домена.
        if session_failed_strategies is not None:
            session_failed_strategies.get((sig, "UPLOAD_CV"), set()).discard(sid)
        _record_strategy_outcome(url, "UPLOAD_CV", sid, sig, True, "", session_failed_strategies)
        return ActionResult(
            status="DOM_CHANGED",
            action_name="UPLOAD_CV",
            element_id=eid,
            field_label=label,
            intended_value=upload_path,
            strategy_id=sid,
            detail=f"Файл установлен в input[type=file], чип подтверждения не отрендерился ({os.path.basename(upload_path)})",
            dom_changed=True,
        )

    # Инвентарь file-инпутов страницы — структурная подсказка для самокоррекции LLM (id/name полей).
    file_inputs_hint = ""
    try:
        inv = active_page.evaluate(
            """() => Array.from(document.querySelectorAll('input[type=file]'))
                .map(el => `${el.id || el.name || '(anon)'}`).join(', ')"""
        )
        if inv:
            file_inputs_hint = f" | file inputs на странице: {str(inv)[:80]}"
    except Exception:
        pass

    detail = "; ".join(attempts)[:220] + file_inputs_hint
    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name="UPLOAD_CV",
        element_id=eid,
        field_label=label,
        intended_value=upload_path,
        strategy_id=(last_res.strategy_id if last_res else "all"),
        detail=detail,
        dom_changed=False,
    )


def execute_page_scroll(
    active_page,
    *,
    target_frame=None,
    loc=None,
    eid: Optional[int] = None,
    target_el: Optional[dict] = None,
    direction: str = "down",
    cur_y: int = 0,
    find_el_js: str = "",
    url: str = "",
    session_failed_strategies: Optional[Dict[Tuple[str, str], Set[str]]] = None,
    scroll_scope: str = "auto",
) -> ActionResult:
    """
    Универсальный Action-модуль скролла с динамически выбираемой тактикой (scroll_scope) и
    перебором стратегий с проверкой реального сдвига:
    - S0_target_container_scroll: точечная прокрутка целевого скроллящегося контейнера:
      открытого списка выпадающего меню (опции не влазят в экран -> скроллим список, а не страницу),
      ближайшего скроллящегося предка целевого элемента либо крупнейшего overflow-y контейнера;
    - S1_element_scroll: прокрутка к конкретному element_id (если задан);
    - S2_window_scroll: прокрутка window.scrollTo / window.scrollBy;
    - S3_inner_container_scroll: прокрутка крупнейшего overflow-y контейнера;
    - S4_wheel_or_page_key: колёсико мыши / PageDown / PageUp;
    - S5_hover_wheel_scroll: наведение мыши на открытый выпадающий список + mouse.wheel —
      единственный тактикой скроллит именно контейнер опций (колёсико под курсором);
      контейнер помечается [data-agent-dd-scroller], дельта scrollTop проверяется по тегу.

    scroll_scope выбирает тактики:
    - "auto" (по умолчанию): сначала контейнерные (S0: открытый дропдаун -> скроллящийся
      предок target element_id -> крупнейший контейнер; S5: hover-wheel), затем page-тактики;
    - "dropdown": ТОЛЬКО контейнерные тактики (S0 + S5); page-тактики исключены —
      страница не должна скроллиться под открытым дропдауном;
    - "element": только скроллящийся предок целевого элемента (eid);
    - "container": крупнейший overflow-y контейнер;
    - "page": S0 и S5 исключаются — прокручивается вся страница.
    """
    action_name = "PAGE_SCROLL"
    scroll_dir = str(direction or "down").lower().strip()
    scope = str(scroll_scope or "auto").lower().strip()
    if scope not in ("auto", "page", "dropdown", "element", "container"):
        scope = "auto"
    label = (target_el.get("label") or target_el.get("text") or scroll_dir).strip() if isinstance(target_el, dict) else scroll_dir
    sig = f"scroll:{scroll_dir}:{scope if scope != 'auto' else ('el' if eid else 'auto')}"

    strategies = resolve_strategy_order(url, action_name, sig, session_failed_strategies)
    container_first = ["S0_target_container_scroll", "S5_hover_wheel_scroll"]
    if scope == "dropdown":
        strategies = list(container_first)
    elif scope == "page":
        strategies = [s for s in strategies if s not in container_first]
    else:
        head = container_first if scope == "auto" else ["S0_target_container_scroll"]
        strategies = head + [s for s in strategies if s not in head]
    if eid is None or loc is None:
        strategies = [s for s in strategies if s != "S1_element_scroll"]
        if scope == "element":
            scope = "auto"
    elif "S1_element_scroll" in strategies:
        strategies = ["S1_element_scroll"] + [s for s in strategies if s != "S1_element_scroll"]

    def _read_scroll_pos() -> Tuple[int, int]:
        try:
            res = active_page.evaluate(
                """() => {
                const winY = Math.round(window.scrollY || window.pageYOffset || 0);
                const maxY = Math.round(Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0));
                return [winY, maxY];
            }"""
            )
            return int(res[0]), int(res[1])
        except Exception:
            return cur_y, 0

    start_y, max_y = _read_scroll_pos()
    last_strat = strategies[0] if strategies else "S2_window_scroll"

    for sid in strategies:
        last_strat = sid
        try:
            if sid == "S0_target_container_scroll":
                js_scope_order = ("element", "dropdown", "container") if eid is not None else (
                    ("dropdown", "element", "container") if scope == "auto" else (scope,)
                )
                container_scrolled = active_page.evaluate(
                    """([dir, eid, scopeOrder]) => {
                    const isVis = (n) => {
                        if (!n) return false;
                        const r = n.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const st = window.getComputedStyle(n);
                        return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                    };
                    const isScrollable = (n) => {
                        if (n.scrollHeight <= n.clientHeight + 4) return false;
                        const ov = window.getComputedStyle(n).overflowY;
                        return ov === 'auto' || ov === 'scroll' || ov === 'overlay' || n.scrollTop > 0;
                    };
                    // Скроллер может быть сам список, его потомок ИЛИ его предок-обёртка
                    const findScrollable = (root) => {
                        if (isScrollable(root)) return root;
                        let cur = root.parentElement;
                        while (cur && cur !== document.body && cur.nodeType === 1 && cur.clientHeight <= window.innerHeight * 0.95) {
                            if (isScrollable(cur)) return cur;
                            cur = cur.parentElement;
                        }
                        return Array.from(root.querySelectorAll('*')).find(isScrollable) || null;
                    };
                    const adjust = (box) => {
                        const prev = box.scrollTop;
                        if (dir === 'bottom' || dir === 'end') box.scrollTop = box.scrollHeight;
                        else if (dir === 'top' || dir === 'start') box.scrollTop = 0;
                        else if (dir === 'up') box.scrollTop -= Math.round(box.clientHeight * 0.75);
                        else box.scrollTop += Math.round(box.clientHeight * 0.75);
                        return Math.abs(box.scrollTop - prev) >= 10 ? {top: Math.round(box.scrollTop), max: Math.round(box.scrollHeight)} : null;
                    };
                    let box = null;
                    let kind = '';
                    for (const want of scopeOrder) {
                        if (want === 'dropdown') {
                            let dd = document.querySelector('[data-agent-dd-active="1"]');
                            if (!dd || !isVis(dd)) {
                                dd = Array.from(document.querySelectorAll('[role="listbox"], [role="menu"], [data-radix-select-viewport], [class*="dropdown" i], [class*="popover" i], [class*="popup" i], .iti__country-list'))
                                    .filter(isVis)
                                    .find(c => c.querySelector('[role="option"], [role="menuitem"], li, [class*="option" i]'));
                            }
                            if (dd) {
                                const sc = findScrollable(dd);
                                if (sc) { box = sc; kind = 'dropdown'; break; }
                            }
                        } else if (want === 'element' && eid != null) {
                            const el = document.querySelector(`[data-agent-id="${eid}"]`);
                            if (el) {
                                let anc = el.parentElement;
                                while (anc && anc !== document.body) {
                                    if (isScrollable(anc)) { box = anc; kind = 'element'; break; }
                                    anc = anc.parentElement;
                                }
                            }
                            if (box) break;
                        } else if (want === 'container') {
                            const scrollers = Array.from(document.querySelectorAll('*')).filter(el => {
                                if (el === document.body || el === document.documentElement) return false;
                                if (el.scrollHeight <= el.clientHeight + 50) return false;
                                const ov = window.getComputedStyle(el).overflowY;
                                return ov === 'auto' || ov === 'scroll' || ov === 'overlay';
                            }).sort((a, b) => (b.clientHeight * b.clientWidth) - (a.clientHeight * a.clientWidth));
                            if (scrollers[0]) { box = scrollers[0]; kind = 'container'; break; }
                        }
                    }
                    if (!box) return null;
                    const r = adjust(box);
                    return r ? Object.assign(r, {kind: kind}) : null;
                }""",
                    [scroll_dir, eid, list(js_scope_order)],
                )
                if container_scrolled:
                    active_page.wait_for_timeout(300)
                    _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                    return ActionResult(
                        status="DONE",
                        action_name=action_name,
                        element_id=eid,
                        field_label=label,
                        intended_value=scroll_dir,
                        strategy_id=sid,
                        detail=f"{container_scrolled['kind']} container {container_scrolled['top']}/{container_scrolled['max']}px",
                    )
            elif sid == "S1_element_scroll" and eid is not None and loc is not None:
                loc.scroll_into_view_if_needed(timeout=2000)
                if target_frame and find_el_js:
                    try:
                        target_frame.evaluate(
                            "(id) => {\n" + find_el_js + "\n_findAgentEl(id)?.scrollIntoView({block: 'center'});\n}",
                            eid,
                        )
                    except Exception:
                        pass
                active_page.wait_for_timeout(300)
                in_view = False
                try:
                    box = loc.bounding_box(timeout=800)
                    vh = active_page.evaluate("() => window.innerHeight || 800") or 800
                    in_view = bool(box and box["y"] >= -40 and box["y"] <= vh + 40)
                except Exception:
                    in_view = True
                if in_view:
                    _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                    return ActionResult(
                        status="DONE",
                        action_name=action_name,
                        element_id=eid,
                        field_label=label,
                        intended_value=scroll_dir,
                        strategy_id=sid,
                        detail=f"element id={eid} in view",
                    )
            elif sid == "S2_window_scroll":
                if scroll_dir in ("bottom", "end"):
                    active_page.evaluate("() => window.scrollTo({top: document.body.scrollHeight, behavior: 'auto'})")
                elif scroll_dir in ("top", "start"):
                    active_page.evaluate("() => window.scrollTo({top: 0, behavior: 'auto'})")
                elif scroll_dir == "up":
                    active_page.evaluate("() => window.scrollBy({top: -Math.round(window.innerHeight * 0.75), behavior: 'auto'})")
                else:
                    active_page.evaluate("() => window.scrollBy({top: Math.round(window.innerHeight * 0.75), behavior: 'auto'})")
                active_page.wait_for_timeout(450)
                new_y, new_max = _read_scroll_pos()
                if abs(new_y - start_y) >= 10:
                    _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                    return ActionResult(
                        status="DONE",
                        action_name=action_name,
                        element_id=eid,
                        field_label=label,
                        intended_value=scroll_dir,
                        strategy_id=sid,
                        detail=f"{new_y}/{new_max or max_y}px",
                    )
            elif sid == "S3_inner_container_scroll":
                container_scrolled = active_page.evaluate(
                    """(dir) => {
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
                }""",
                    scroll_dir,
                )
                if container_scrolled:
                    active_page.wait_for_timeout(300)
                    _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                    return ActionResult(
                        status="DONE",
                        action_name=action_name,
                        element_id=eid,
                        field_label=label,
                        intended_value=scroll_dir,
                        strategy_id=sid,
                        detail=f"container {container_scrolled['top']}/{container_scrolled['max']}px",
                    )
            elif sid == "S4_wheel_or_page_key":
                dy = -550 if scroll_dir in ("up", "top", "start") else 550
                active_page.mouse.wheel(0, dy)
                active_page.wait_for_timeout(350)
                new_y, new_max = _read_scroll_pos()
                if abs(new_y - start_y) < 10:
                    key_name = "PageUp" if scroll_dir in ("up", "top", "start") else "PageDown"
                    active_page.keyboard.press(key_name)
                    active_page.wait_for_timeout(350)
                    new_y, new_max = _read_scroll_pos()
                if abs(new_y - start_y) >= 10:
                    _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                    return ActionResult(
                        status="DONE",
                        action_name=action_name,
                        element_id=eid,
                        field_label=label,
                        intended_value=scroll_dir,
                        strategy_id=sid,
                        detail=f"{new_y}/{new_max or max_y}px",
                    )
            elif sid == "S5_hover_wheel_scroll":
                center = active_page.evaluate(
                    """(dir) => {
                    const isVis = (n) => {
                        if (!n) return false;
                        const r = n.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const st = window.getComputedStyle(n);
                        return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05;
                    };
                    const isScrollable = (n) => {
                        if (n.scrollHeight <= n.clientHeight + 4) return false;
                        const ov = window.getComputedStyle(n).overflowY;
                        return ov === 'auto' || ov === 'scroll' || ov === 'overlay' || n.scrollTop > 0;
                    };
                    const findScrollable = (root) => {
                        if (isScrollable(root)) return root;
                        let cur = root.parentElement;
                        while (cur && cur !== document.body && cur.nodeType === 1 && cur.clientHeight <= window.innerHeight * 0.95) {
                            if (isScrollable(cur)) return cur;
                            cur = cur.parentElement;
                        }
                        return Array.from(root.querySelectorAll('*')).find(isScrollable) || null;
                    };
                    let dd = document.querySelector('[data-agent-dd-active="1"]');
                    if (!dd || !isVis(dd)) {
                        dd = Array.from(document.querySelectorAll('[role="listbox"], [role="menu"], [data-radix-select-viewport], [class*="dropdown" i], [class*="popover" i], [class*="popup" i], .iti__country-list'))
                            .filter(isVis)
                            .find(c => c.querySelector('[role="option"], [role="menuitem"], li, [class*="option" i]'));
                    }
                    if (!dd) return null;
                    const sc = findScrollable(dd);
                    if (!sc) return null;
                    document.querySelectorAll('[data-agent-dd-scroller]').forEach(n => n.removeAttribute('data-agent-dd-scroller'));
                    sc.setAttribute('data-agent-dd-scroller', '1');
                    const r = sc.getBoundingClientRect();
                    return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), top: Math.round(sc.scrollTop || 0), max: Math.round(sc.scrollHeight || 0)};
                }""",
                    scroll_dir,
                )
                if center:
                    active_page.mouse.move(int(center["x"]), int(center["y"]))
                    active_page.wait_for_timeout(80)
                    if scroll_dir in ("top", "start"):
                        dy = -3000
                    elif scroll_dir in ("bottom", "end"):
                        dy = 3000
                    elif scroll_dir == "up":
                        dy = -400
                    else:
                        dy = 400
                    active_page.mouse.wheel(0, dy)
                    active_page.wait_for_timeout(350)
                    new_top = active_page.evaluate(
                        """() => {
                        const sc = document.querySelector('[data-agent-dd-scroller]');
                        return sc ? Math.round(sc.scrollTop || 0) : -1;
                    }"""
                    )
                    if int(new_top) >= 0 and abs(int(new_top) - int(center["top"])) >= 10:
                        _record_strategy_outcome(url, action_name, sid, sig, True, "", session_failed_strategies)
                        return ActionResult(
                            status="DONE",
                            action_name=action_name,
                            element_id=eid,
                            field_label=label,
                            intended_value=scroll_dir,
                            strategy_id=sid,
                            detail=f"hover-wheel dropdown list {new_top}/{center['max']}px",
                        )
        except Exception:
            pass
        _record_strategy_outcome(url, action_name, sid, sig, False, "no scroll delta", session_failed_strategies)

    fail_detail = (
        f"scroll {scroll_dir}: no scrollable dropdown container found — page scroll excluded for scope='dropdown'"
        if scope == "dropdown"
        else f"scroll {scroll_dir} did not change position ({start_y}/{max_y}px)"
    )
    return ActionResult(
        status="FAILED_RETRYABLE",
        action_name=action_name,
        element_id=eid,
        field_label=label,
        intended_value=scroll_dir,
        strategy_id=last_strat,
        detail=fail_detail,
    )
