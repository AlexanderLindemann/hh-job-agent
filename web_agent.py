"""
Автономный двухмодельный веб-агент для заполнения и отправки откликов на неизвестных сайтах и ATS:
1. Qwen2.5-VL-7B-Instruct — «ГЛАЗА И НАВИГАЦИЯ» (анализирует визуальное состояние страницы,
   Set-of-Marks разметку кнопок/инпутов, выявляет оверлеи/модалки, принимает решение о клике/вводе/скролле).
2. qwen/qwen3.5-9b — «МОЗГ И СКРИНИНГ» (отвечает на нестандартные вопросы анкет, выбирает правильные
   варианты в радио-кнопках/чекбоксах/combobox на основе данных кандидата).
"""

import base64
import io
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from PIL import Image

from captcha_solver import check_and_solve_captcha, is_interactive_image_captcha_active
from llm import (
    answer_screening_question,
    pick_checkbox_options,
    get_llm_client,
    safe_chat_completion,
)

CONFIG_PATH = os.path.abspath("./config.json")

# ============================================================================
# JavaScript: извлечение интерактивных элементов + Set-of-Marks визуальная разметка
# ============================================================================
# ИЗМЕНЕНИЯ v2:
# 1. ВСЕ элементы попадают в items (включая offscreen) — у offscreen элементов ставится offscreen=true
# 2. Визуальные метки (красные бейджики) рисуются ТОЛЬКО для видимых элементов (в viewport)
# 3. Для radio/checkbox извлекается контекст группы: question (из fieldset/legend, aria-label, etc.)
# 4. Для combobox извлекается role="combobox" и связанный вопрос
# 5. Для select извлекаются options (до 20)
# ============================================================================

EXTRACT_FRAME_JS = """(startId) => {
    document.querySelectorAll('.__web_agent_mark').forEach(el => el.remove());
    document.querySelectorAll('[data-web-agent-id]').forEach(el => el.removeAttribute('data-web-agent-id'));

    const selector = [
        'a', 'button', 'input', 'textarea', 'select',
        '[role="button"]', '[role="tab"]', '[role="checkbox"]',
        '[role="radio"]', '[role="combobox"]', '[role="option"]',
        '[role="listbox"]', '[role="switch"]',
        '[contenteditable="true"]'
    ].join(', ');

    const all = Array.from(document.querySelectorAll(selector));
    const items = [];
    let idx = startId;

    // Функция для определения вопроса группы (radio/checkbox)
    function findGroupQuestion(el) {
        // 1. Ищем ближайший fieldset > legend
        const fieldset = el.closest('fieldset');
        if (fieldset) {
            const legend = fieldset.querySelector('legend');
            if (legend) return legend.innerText.trim().replace(/\\s+/g, ' ').slice(0, 120);
        }
        // 2. role="group" или role="radiogroup" с aria-labelledby/aria-label
        const group = el.closest('[role="group"], [role="radiogroup"]');
        if (group) {
            const lblId = group.getAttribute('aria-labelledby');
            if (lblId) {
                try {
                    const lblEl = document.getElementById(lblId);
                    if (lblEl) return lblEl.innerText.trim().replace(/\\s+/g, ' ').slice(0, 120);
                } catch(e) {}
            }
            const ariaLabel = group.getAttribute('aria-label');
            if (ariaLabel) return ariaLabel.trim().slice(0, 120);
        }
        // 3. Ближайший div/section с текстом-вопросом (эвристика)
        let parent = el.parentElement;
        for (let i = 0; i < 6 && parent; i++) {
            // Если это div/section/li с текстом перед нашими radio/checkbox
            const prevSibling = parent.previousElementSibling;
            if (prevSibling) {
                const txt = (prevSibling.innerText || '').trim();
                if (txt.length > 3 && txt.length < 200) return txt.replace(/\\s+/g, ' ').slice(0, 120);
            }
            // Проверяем label внутри самого parent
            const labels = parent.querySelectorAll('label, h3, h4, p, span');
            for (const lbl of labels) {
                if (lbl.contains(el)) continue;
                const txt = (lbl.innerText || '').trim();
                if (txt.length > 3 && txt.length < 200 && txt !== (el.innerText || '').trim()) {
                    return txt.replace(/\\s+/g, ' ').slice(0, 120);
                }
            }
            parent = parent.parentElement;
        }
        return '';
    }

    // Функция для сбора вариантов радио-группы
    function findRadioGroupOptions(el) {
        const name = el.getAttribute('name');
        if (!name) return [];
        const radios = document.querySelectorAll(`input[name="${CSS.escape(name)}"]`);
        const opts = [];
        for (const r of radios) {
            let optText = '';
            if (r.id) {
                try {
                    const lbl = document.querySelector(`label[for="${CSS.escape(r.id)}"]`);
                    if (lbl) optText = lbl.innerText.trim();
                } catch(e) {}
            }
            if (!optText) {
                const parentLabel = r.closest('label');
                if (parentLabel) optText = parentLabel.innerText.trim();
            }
            if (!optText) optText = r.value || '';
            if (optText) opts.push(optText.replace(/\\s+/g, ' ').slice(0, 80));
        }
        return opts;
    }

    for (const el of all) {
        const rect = el.getBoundingClientRect();
        const style = window.getComputedStyle(el);
        const isFile = el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'file';

        if (!isFile && (rect.width < 4 || rect.height < 4 || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0')) {
            continue;
        }

        const tag = el.tagName.toLowerCase();
        const type = (el.getAttribute('type') || el.getAttribute('role') || '').toLowerCase();
        if (type === 'hidden') continue;

        let text = (
            el.innerText ||
            el.getAttribute('aria-label') ||
            el.getAttribute('placeholder') ||
            el.getAttribute('name') ||
            ''
        ).trim().replace(/\\s+/g, ' ').slice(0, 80);

        let label = '';
        if (el.id) {
            try {
                const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                if (lbl) label = lbl.innerText.trim().replace(/\\s+/g, ' ').slice(0, 70);
            } catch (e) {}
        }
        if (!label) {
            const parentLabel = el.closest('label');
            if (parentLabel) {
                label = parentLabel.innerText.trim().replace(/\\s+/g, ' ').slice(0, 70);
            }
        }

        if (!text && !label && !isFile && tag !== 'input' && tag !== 'textarea' && tag !== 'select') {
            continue;
        }

        const id = idx++;
        el.setAttribute('data-web-agent-id', String(id));

        // Определяем, виден ли элемент на экране
        const inViewport = (rect.bottom >= 0 && rect.top <= window.innerHeight);

        // Рисуем компактную визуальную метку с номером (Set-of-Marks) ТОЛЬКО для видимых
        if (inViewport) {
            const badge = document.createElement('div');
            badge.className = '__web_agent_mark';
            badge.textContent = String(id);
            badge.style.cssText = [
                'position: fixed',
                `left: ${Math.max(0, rect.left)}px`,
                `top: ${Math.max(0, rect.top)}px`,
                'background: #d90429',
                'color: #ffffff',
                'font-size: 11px',
                'font-weight: 700',
                'padding: 1px 4px',
                'border-radius: 3px',
                'z-index: 2147483647',
                'pointer-events: none',
                'box-shadow: 0 1px 3px rgba(0,0,0,0.6)',
                'font-family: -apple-system, BlinkMacSystemFont, monospace'
            ].join(';');
            document.body.appendChild(badge);
        }

        const val = (tag === 'input' || tag === 'textarea' || tag === 'select')
            ? (el.value || '').trim().slice(0, 50)
            : '';

        const checked = (type === 'checkbox' || type === 'radio') ? Boolean(el.checked) : undefined;
        const required = el.hasAttribute('required') || el.getAttribute('aria-required') === 'true';
        const invalid = el.getAttribute('aria-invalid') === 'true' || (el.className || '').toString().toLowerCase().includes('invalid');

        // Сбор вариантов для select
        let options = undefined;
        if (tag === 'select') {
            options = Array.from(el.options || [])
                .map(o => (o.text || '').trim())
                .filter(Boolean)
                .slice(0, 20);
        }

        // Для radio и checkbox — определяем вопрос группы и варианты
        let groupQuestion = undefined;
        let groupOptions = undefined;
        if (type === 'radio' || type === 'checkbox') {
            groupQuestion = findGroupQuestion(el);
            if (type === 'radio') {
                groupOptions = findRadioGroupOptions(el);
            }
        }

        // Для combobox — определяем связанный вопрос
        let comboboxQuestion = undefined;
        const role = (el.getAttribute('role') || '').toLowerCase();
        if (role === 'combobox') {
            comboboxQuestion = findGroupQuestion(el);
            // Также ищем aria-labelledby
            if (!comboboxQuestion) {
                const lblId = el.getAttribute('aria-labelledby');
                if (lblId) {
                    try {
                        const lblEl = document.getElementById(lblId);
                        if (lblEl) comboboxQuestion = lblEl.innerText.trim().replace(/\\s+/g, ' ').slice(0, 120);
                    } catch(e) {}
                }
            }
        }

        const item = {
            id,
            tag,
            type,
            label,
            text,
            value: val,
            checked,
            required,
            invalid,
            options,
            offscreen: !inViewport || undefined
        };

        // Добавляем radio/checkbox контекст
        if (groupQuestion) item.groupQuestion = groupQuestion;
        if (groupOptions && groupOptions.length > 1) item.groupOptions = groupOptions;
        if (comboboxQuestion) item.comboboxQuestion = comboboxQuestion;

        items.push(item);
    }

    const errors = [];
    document.querySelectorAll('[aria-invalid="true"], .error, [class*="error" i], [role="alert"]').forEach(errEl => {
        const t = (errEl.innerText || '').trim().replace(/\\s+/g, ' ');
        if (t && t.length > 2 && t.length < 180 && !errors.includes(t)) {
            errors.push(t);
        }
    });

    const pageText = (document.body ? document.body.innerText : '').trim().replace(/\\s+/g, ' ').slice(0, 1000);
    return { items, nextId: idx, errors: errors.slice(0, 6), pageText };
}"""

UNMARK_JS = """() => {
    document.querySelectorAll('.__web_agent_mark').forEach(el => el.remove());
}"""


def _load_runtime_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _build_candidate_summary(candidate_cfg: dict, cover_letter: str, pdf_path: str, vacancy_title: str, company: str) -> str:
    c = candidate_cfg or {}
    lines = [
        f"Вакансия: {vacancy_title or 'Не указана'} | Компания: {company or 'Не указана'}",
        f"Имя (RU): {c.get('name', '')} | Name (EN): {c.get('name_en', '')}",
        f"Email: {c.get('email', '')}",
        f"Телефон (RU): {c.get('phone_ru', '')} | Phone (intl): {c.get('phone_international', c.get('phone', ''))}",
        f"Telegram: {c.get('telegram', '')} | LinkedIn: {c.get('linkedin', '')} | GitHub: {c.get('github', '')}",
        f"Локация (RU): {c.get('location_ru', '')} | Location (EN): {c.get('location', '')}",
        f"Гражданство: {c.get('citizenship', '')} | English: {c.get('english_level', 'B2/C1')} | Visa sponsorship required: {c.get('visa_sponsorship_required', 'No')}",
        f"Ожидания по ЗП: {c.get('salary_expectation_text', '')} ({c.get('salary_expectation_usd', '')} USD / {c.get('salary_expectation_rub', '')} RUB)",
        f"Текущая компания: {c.get('current_employer_en', c.get('current_employer', ''))} | Должность: {c.get('current_title_en', c.get('title', ''))}",
        f"Файл резюме (PDF): {'Доступен (' + os.path.basename(pdf_path) + ')' if pdf_path and os.path.exists(pdf_path) else 'Не задан'}",
        f"Готовность к релокации: {c.get('willing_to_relocate', 'Yes')}",
        f"Текущая виза/пермит: {c.get('current_visa', 'No work permit - need sponsorship')}",
    ]
    if cover_letter:
        lines.append(f"Сопроводительное письмо (фрагмент): {cover_letter[:400]}")
    return "\n".join(lines)


def _compress_screenshot_b64(raw_bytes: bytes, max_width: int = 960) -> str:
    """Уменьшает скриншот для быстрой обработки в Vision-модели (3-4 сек вместо 20+ сек)."""
    img = Image.open(io.BytesIO(raw_bytes))
    if img.width > max_width:
        ratio = max_width / float(img.width)
        new_height = int(float(img.height) * ratio)
        img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)
    
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _extract_page_state(page) -> Tuple[List[dict], Dict[int, Any], List[str], str]:
    all_items: List[dict] = []
    frame_map: Dict[int, Any] = {}
    all_errors: List[str] = []
    main_text = ""

    next_id = 1
    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]

    for idx, frame in enumerate(frames):
        try:
            res = frame.evaluate(EXTRACT_FRAME_JS, next_id)
            items = res.get("items", [])
            for item in items:
                frame_map[item["id"]] = frame
                all_items.append(item)
            next_id = res.get("nextId", next_id)
            for err in res.get("errors", []):
                if err not in all_errors:
                    all_errors.append(err)
            if idx == 0:
                main_text = res.get("pageText", "")
            elif not main_text and res.get("pageText"):
                main_text = res.get("pageText", "")
        except Exception:
            continue

    return all_items, frame_map, all_errors, main_text


def _format_elements_v2(elements: List[dict], filled_ids: List[int]) -> str:
    """Форматирует элементы для промпта Vision-модели с расширенной информацией."""
    lines = []
    for e in elements[:80]:
        eid = e["id"]
        parts = [f"[{eid}] <{e['tag']}>"]
        if e.get("type"):
            parts.append(f"type={e['type']}")
        if e.get("offscreen"):
            parts.append("OFFSCREEN")
        if e.get("required"):
            parts.append("*req")
        if e.get("invalid"):
            parts.append("INVALID")
        if e.get("label"):
            parts.append(f"label='{e['label']}'")
        if e.get("text") and e.get("text") != e.get("label"):
            parts.append(f"text='{e['text']}'")
        if e.get("value"):
            parts.append(f"val='{e['value']}'")
        if e.get("checked") is not None:
            parts.append(f"checked={e['checked']}")
        if e.get("options"):
            parts.append(f"options={e['options'][:8]}")
        if e.get("groupQuestion"):
            parts.append(f"question='{e['groupQuestion']}'")
        if e.get("groupOptions"):
            parts.append(f"radioOptions={e['groupOptions']}")
        if e.get("comboboxQuestion"):
            parts.append(f"comboQ='{e['comboboxQuestion']}'")
        if eid in filled_ids:
            parts.append("ALREADY_FILLED_DO_NOT_TOUCH")
        lines.append(" ".join(parts))
    return "\n".join(lines)


# ============================================================================
# Вспомогательные функции для Text-модели (выбор вариантов)
# ============================================================================

def _pick_radio_or_select_via_text_model(
    client, text_model: str, question: str, options: List[str],
    candidate_summary: str, qa_cfg: Optional[dict] = None, lang: str = "en"
) -> Optional[str]:
    """
    Делегирует выбор правильного варианта ответа текстовой модели (Qwen3.5-9B).
    Используется для radio-кнопок, select, combobox — когда нужно выбрать ОДИН вариант.
    """
    if not options:
        return None

    print(f"🧠 [TextBrain] Выбор варианта | Вопрос: '{question[:60]}' | Варианты: {options[:6]}")

    # Используем существующую функцию answer_screening_question — она уже умеет работать с options
    result = answer_screening_question(
        client=client,
        model_name=text_model,
        question_text=question,
        resume_text=candidate_summary,
        qa_cfg=qa_cfg,
        options=options,
        input_type="radio",
        lang=lang,
    )

    # Проверяем, что результат входит в список вариантов
    if result:
        result_clean = result.strip().strip('"').strip("'")
        # Точное совпадение
        for opt in options:
            if opt.strip().lower() == result_clean.lower():
                print(f"🧠 [TextBrain] Выбран вариант: '{opt}'")
                return opt
        # Частичное совпадение
        for opt in options:
            if result_clean.lower() in opt.lower() or opt.lower() in result_clean.lower():
                print(f"🧠 [TextBrain] Выбран вариант (частичное): '{opt}'")
                return opt

    # Без эвристических заглушек: при сбое LLM не гадаем и не жмём options[0]
    print(f"⚠️ [TextBrain] Не удалось сопоставить ответ '{result}' с вариантами, пропускаем без гадания")
    return None


def _pick_checkboxes_via_text_model(
    client, text_model: str, question: str, options: List[str],
    candidate_summary: str, qa_cfg: Optional[dict] = None, lang: str = "en"
) -> List[str]:
    """
    Делегирует выбор нескольких вариантов чекбоксов текстовой модели (Qwen3.5-9B).
    """
    if not options:
        return []

    print(f"🧠 [TextBrain] Выбор чекбоксов | Вопрос: '{question[:60]}' | Варианты: {options[:6]}")

    result = pick_checkbox_options(
        client=client,
        model_name=text_model,
        question_text=question,
        options=options,
        resume_text=candidate_summary,
        qa_cfg=qa_cfg,
        lang=lang,
    )

    print(f"🧠 [TextBrain] Чекбоксы: {result}")
    return result or []


# ============================================================================
# Обработка combobox (Ashby-style role="combobox")
# ============================================================================

def _handle_combobox(
    page, frame, loc, el_info: dict, client, text_model: str,
    candidate_summary: str, qa_cfg: Optional[dict] = None
) -> Tuple[bool, str]:
    """
    Обрабатывает кастомный combobox (Ashby, Greenhouse, Lever):
    1. Кликает на combobox/toggle чтобы раскрыть выпадающий список
    2. Ждет появления options
    3. Извлекает варианты
    4. Через Text-модель выбирает правильный
    5. Кликает выбранный option или вводит текст

    Returns: (success, description)
    """
    question = el_info.get("comboboxQuestion") or el_info.get("label") or el_info.get("text") or "Unknown field"

    try:
        # Шаг 1: Кликаем чтобы раскрыть combobox
        try:
            loc.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        loc.click(timeout=5000)
        page.wait_for_timeout(1000)

        # Шаг 2: Ищем toggle button рядом (для Ashby-стиля)
        eid = el_info.get("id")
        toggle_clicked = False
        try:
            # Ищем кнопку-стрелку рядом с combobox
            toggle = frame.locator(
                f'[data-web-agent-id="{eid}"] ~ button, '
                f'[data-web-agent-id="{eid}"] + button, '
                f'button._toggleButton'
            ).first
            if toggle.is_visible(timeout=1000):
                toggle.click(timeout=3000)
                page.wait_for_timeout(800)
                toggle_clicked = True
        except Exception:
            pass

        # Шаг 3: Извлекаем варианты из раскрытого списка
        options = []
        try:
            # Вариант 1: role="option" в listbox
            option_locs = frame.locator('[role="option"], [role="listbox"] li, .option, [class*="option"]')
            count = option_locs.count()
            for i in range(min(count, 25)):
                try:
                    txt = option_locs.nth(i).inner_text(timeout=500)
                    txt = txt.strip()
                    if txt and len(txt) < 120:
                        options.append(txt)
                except Exception:
                    continue
        except Exception:
            pass

        if not options:
            # Вариант 2: li внутри ul/div рядом
            try:
                list_items = frame.locator('[role="listbox"] [role="option"], ul[role="listbox"] li')
                count = list_items.count()
                for i in range(min(count, 25)):
                    try:
                        txt = list_items.nth(i).inner_text(timeout=500)
                        txt = txt.strip()
                        if txt and len(txt) < 120:
                            options.append(txt)
                    except Exception:
                        continue
            except Exception:
                pass

        if not options:
            # Combobox не раскрылся или нет вариантов — пробуем ввести текст напрямую
            answer = answer_screening_question(
                client=client,
                model_name=text_model,
                question_text=question,
                resume_text=candidate_summary,
                qa_cfg=qa_cfg,
                input_type="text",
            )
            if answer:
                try:
                    loc.fill(str(answer)[:100], timeout=5000)
                    page.wait_for_timeout(500)
                    # Нажимаем Enter чтобы подтвердить
                    loc.press("Enter", timeout=2000)
                    page.wait_for_timeout(500)
                except Exception:
                    pass
                return True, f"combobox({question[:40]}) -> filled text: {str(answer)[:30]}"
            return False, f"combobox({question[:40]}) -> no options found"

        # Шаг 4: Text-модель выбирает правильный вариант
        picked = _pick_radio_or_select_via_text_model(
            client, text_model, question, options, candidate_summary, qa_cfg
        )

        if picked:
            # Шаг 5: Кликаем выбранный option
            clicked_option = False
            for selector_tmpl in [
                f'[role="option"]:has-text("{picked}")',
                f'li:has-text("{picked}")',
                f'[class*="option"]:has-text("{picked}")',
            ]:
                try:
                    opt_loc = frame.locator(selector_tmpl).first
                    if opt_loc.is_visible(timeout=1000):
                        opt_loc.click(timeout=3000)
                        clicked_option = True
                        break
                except Exception:
                    continue

            if not clicked_option:
                # Fallback: вводим текст и жмём Enter
                try:
                    loc.fill("", timeout=2000)
                    loc.type(picked, timeout=5000)
                    page.wait_for_timeout(500)
                    # Ждём появления опции и кликаем
                    try:
                        first_opt = frame.locator('[role="option"]').first
                        first_opt.click(timeout=3000)
                        clicked_option = True
                    except Exception:
                        loc.press("Enter", timeout=2000)
                        clicked_option = True
                except Exception:
                    pass

            page.wait_for_timeout(500)
            return True, f"combobox({question[:40]}) -> '{picked}'"

        return False, f"combobox({question[:40]}) -> Text model failed to pick"

    except Exception as e:
        return False, f"combobox error: {str(e)[:60]}"


# ============================================================================
# Главная функция агента
# ============================================================================

def run_web_agent_apply(
    page,
    candidate_cfg: dict,
    cover_letter: str,
    pdf_path: str,
    qa_cfg: Optional[dict] = None,
    vacancy_title: str = "",
    company: str = "",
    max_steps: int = 25,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """
    Двухмодельный автономный агент:
    - Qwen2.5-VL-7B (Vision) видит разметку и принимает решения по действиям в браузере.
    - Qwen3.5-9B (Text Reasoning) отвечает на вопросы работодателей, выбирает варианты
      в radio/checkbox/combobox/select.
    """
    cfg = _load_runtime_config()
    base_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    vision_model = cfg.get("vision_model", "qwen2.5-vl-7b-instruct")
    text_model = cfg.get("model_name", "qwen/qwen3.5-9b")

    client = get_llm_client(base_url)
    candidate_summary = _build_candidate_summary(candidate_cfg, cover_letter, pdf_path, vacancy_title, company)

    context = page.context
    active_page = page
    tracked_tabs = []

    history_notes: List[str] = []
    filled_fields: List[str] = []
    filled_ids: List[int] = []
    last_action_sig: Optional[str] = None
    repeat_count = 0
    any_filled_or_uploaded = False

    dry_run_rule = (
        "РЕЖИМ ТЕСТИРОВАНИЯ (DRY RUN): НЕ нажимай финальную кнопку отправки (Submit)! "
        "Когда основные поля заполнены, вызови action='report_status' со status='success'.\n"
        if dry_run
        else ""
    )

    system_prompt = f"""Ты визуальный веб-агент с компьютерным зрением (Vision).
Твоя задача — подать резюме кандидата на сайте.
Ты видишь скриншот страницы с красными номерными плашками [1], [2], [3]... над интерактивными элементами.
Элементы с пометкой OFFSCREEN не видны на скриншоте, но существуют на странице ниже — используй scroll down чтобы до них добраться.

На каждом шаге верни СТРОГО один валидный JSON-объект без пояснений:
1. Клик: {{"action": "click", "element_id": <int>, "reason": "<кратко>"}}
2. Ввод текста: {{"action": "fill", "element_id": <int>, "text": "<значение>", "reason": "<кратко>"}}
3. Выбор из нативного select: {{"action": "select_option", "element_id": <int>, "option_text": "<текст опции>", "reason": "<кратко>"}}
4. Загрузка резюме: {{"action": "upload_file", "element_id": <int>, "reason": "Загружаю CV"}}
5. Скролл: {{"action": "scroll", "direction": "down" | "up", "reason": "<кратко>"}}
6. Ответ на открытый вопрос (text/textarea): {{"action": "ask_qa", "element_id": <int>, "question": "<текст вопроса>", "reason": "<кратко>"}}
7. Выбор radio/checkbox/combobox (делегирует Text-модели): {{"action": "pick_option", "element_id": <int>, "question": "<текст вопроса>", "options": ["вариант1", "вариант2", ...], "input_type": "radio"|"checkbox"|"combobox", "reason": "<кратко>"}}
8. Завершение: {{"action": "report_status", "status": "success" | "need_user_sms" | "need_user_captcha" | "geo_restricted" | "failed", "reason": "<кратко>"}}

ПРАВИЛА:
- Если виден cookie-баннер (Accept All / Allow) — нажми его первым.
- Если нужно открыть форму (Apply for this Job / Application) — нажми на нее.
- Заполняй поля данными кандидата. Не заполняй повторно поля из списка УЖЕ ЗАПОЛНЕННЫЕ ПОЛЯ.
- Для radio/checkbox/combobox используй ВСЕГДА action="pick_option" — это делегирует выбор умному текстовому мозгу. Передай question (текст вопроса) и options (все варианты ответов из списка элементов).
- Для элементов с type=combobox — используй action="pick_option" с input_type="combobox".
- ask_qa используй ТОЛЬКО для открытых текстовых вопросов в input/textarea БЕЗ вариантов ответов.
- Не нажимай кнопку Submit, пока есть обязательные незаполненные поля (*req) или ошибки валидации (INVALID).
- Если видишь элементы с пометкой OFFSCREEN — сначала прокрути вниз (scroll down) чтобы они стали видимыми.
{dry_run_rule}"""

    try:
        for step in range(1, max_steps + 1):
            t_step = time.time()

            if is_interactive_image_captcha_active(active_page):
                solved = check_and_solve_captcha(active_page, f"WebAgent шаг {step}")
                if not solved:
                    return False, "Требуется прохождение графической капчи пользователем"

            # 1. Извлекаем элементы и расставляем визуальные маркеры
            elements, frame_map, errors, page_text = _extract_page_state(active_page)
            elem_map = {e["id"]: e for e in elements}

            # 2. Делаем скриншот с маркерами и сжимаем его для быстрого Vision-инференса
            screenshot_bytes = active_page.screenshot(type="jpeg", quality=75)
            active_page.evaluate(UNMARK_JS)
            b64_img = _compress_screenshot_b64(screenshot_bytes, max_width=960)

            loop_warning = ""
            if repeat_count >= 1:
                loop_warning = (
                    "\n⚠️ ВНИМАНИЕ: Предыдущее действие уже выполнялось и не изменило ситуацию. "
                    "ОБЯЗАТЕЛЬНО выбери ДРУГОЙ element_id или scroll!"
                )

            err_block = ("\nОШИБКИ ВАЛИДАЦИИ НА СТРАНИЦЕ:\n- " + "\n- ".join(errors)) if errors else ""
            hist_block = "\n".join(history_notes[-12:]) if history_notes else "Нет"
            filled_block = (
                "\nУЖЕ ЗАПОЛНЕННЫЕ ПОЛЯ (НЕ ЗАПОЛНЯЙ ПОВТОРНО!): " + ", ".join(filled_fields)
                if filled_fields
                else ""
            )

            elem_formatted = _format_elements_v2(elements, filled_ids)

            # Подсчитываем offscreen и unfilled required
            offscreen_count = sum(1 for e in elements if e.get("offscreen"))
            unfilled_req = [e for e in elements if e.get("required") and not e.get("value") and e["id"] not in filled_ids]

            offscreen_hint = ""
            if offscreen_count > 0:
                offscreen_hint = f"\n⬇️ {offscreen_count} элементов НЕ ВИДНЫ на скриншоте (OFFSCREEN) — прокрути вниз!"

            unfilled_hint = ""
            if unfilled_req:
                labels = [e.get("label") or e.get("text") or f"id={e['id']}" for e in unfilled_req[:5]]
                unfilled_hint = f"\n❗ Незаполненные обязательные: {', '.join(labels)}"

            user_content = [
                {
                    "type": "text",
                    "text": (
                        f"ДАННЫЕ КАНДИДАТА:\n{candidate_summary}\n\n"
                        f"URL: {active_page.url}\n"
                        f"ШАГ {step}/{max_steps}\n"
                        f"ПРЕДЫДУЩИЕ ДЕЙСТВИЯ:\n{hist_block}{filled_block}{loop_warning}{err_block}"
                        f"{offscreen_hint}{unfilled_hint}\n\n"
                        f"ИНТЕРАКТИВНЫЕ ЭЛЕМЕНТЫ С НОМЕРАМИ НА СКРИНШОТЕ ({len(elements)} шт.):\n{elem_formatted}\n\n"
                        f"Посмотри на скриншот и верни JSON со следующим действием."
                    ),
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"},
                },
            ]

            # Запрос к Vision-модели (Qwen2.5-VL-7B)
            resp = safe_chat_completion(
                client,
                model=vision_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                temperature=0.1,
                max_tokens=400,
                task_name="Vision аудит страницы"
            )

            raw_reply = (resp.choices[0].message.content or "").strip()
            step_dur = round(time.time() - t_step, 2)

            # Извлекаем JSON
            decision = None
            try:
                clean_json = raw_reply
                if "```json" in clean_json:
                    clean_json = clean_json.split("```json")[1].split("```")[0].strip()
                elif "```" in clean_json:
                    clean_json = clean_json.split("```")[1].split("```")[0].strip()
                start_i = clean_json.find("{")
                end_i = clean_json.rfind("}")
                if start_i != -1 and end_i != -1:
                    decision = json.loads(clean_json[start_i:end_i + 1])
            except Exception:
                decision = None

            if not decision or "action" not in decision:
                print(f"⚠️ [VisionAgent] Шаг {step} ({step_dur}с): некорректный ответ модели: {raw_reply[:120]}")
                history_notes.append(f"Шаг {step}: без действия")
                continue

            action = decision.get("action")
            action_sig = f"{action}:{decision.get('element_id')}:{decision.get('text', '')}"
            if action_sig == last_action_sig:
                repeat_count += 1
            else:
                repeat_count = 0
                last_action_sig = action_sig

            if repeat_count >= 3:
                print(f"🛑 [VisionAgent] Зацикливание на {action_sig}, прерываем.")
                return False, "Веб-агент зациклился на одном действии без прогресса"

            eid = decision.get("element_id")
            el_info = elem_map.get(eid, {}) if eid is not None else {}
            el_desc = f"[{el_info.get('tag', '')}] '{el_info.get('label') or el_info.get('text') or ''}'" if el_info else ""
            print(f"👁️ [VisionAgent Qwen2.5-VL] Шаг {step} ({step_dur}с): {action}({decision}) {el_desc}")

            if action == "fill" and eid in filled_ids:
                print(f"⚠️ [VisionAgent] Поле [{eid}] уже заполнено — блокируем повторный ввод и скроллим вниз.")
                active_page.mouse.wheel(0, 450)
                active_page.wait_for_timeout(500)
                history_notes.append(f"Шаг {step}: поле {eid} уже заполнено, выполнен скролл вниз")
                continue

            if action == "report_status":
                status = decision.get("status", "failed")
                reason = decision.get("reason", "Завершено агентом")
                if status == "success":
                    if not dry_run and not any_filled_or_uploaded:
                        history_notes.append(f"Шаг {step}: отклонен success без заполнения формы")
                        continue
                    return True, reason
                return False, reason

            elif action == "pick_option":
                # ============================================================
                # НОВОЕ: делегирование выбора варианта текстовой модели
                # ============================================================
                q_text = decision.get("question", "") or el_info.get("groupQuestion") or el_info.get("comboboxQuestion") or el_info.get("label") or el_info.get("text") or ""
                opt_list = decision.get("options", []) or el_info.get("groupOptions") or el_info.get("options") or []
                input_type = decision.get("input_type", "radio")

                if input_type == "combobox" and eid in frame_map:
                    # Обработка combobox через специальную функцию
                    loc = frame_map[eid].locator(f'[data-web-agent-id="{eid}"]').first
                    ok, desc = _handle_combobox(
                        active_page, frame_map[eid], loc, el_info, client, text_model,
                        candidate_summary, qa_cfg
                    )
                    any_filled_or_uploaded = ok or any_filled_or_uploaded
                    fname = el_info.get("label") or el_info.get("text") or f"combobox(id={eid})"
                    if ok and fname not in filled_fields:
                        filled_fields.append(fname)
                    if eid not in filled_ids:
                        filled_ids.append(eid)
                    history_notes.append(f"Шаг {step}: {desc}")

                elif input_type == "checkbox":
                    # Множественный выбор чекбоксов
                    picks = _pick_checkboxes_via_text_model(
                        client, text_model, q_text, opt_list, candidate_summary, qa_cfg
                    )
                    clicked_any = False
                    for pick_text in picks:
                        # Ищем элемент checkbox с таким текстом/label
                        for e in elements:
                            if e.get("type") != "checkbox":
                                continue
                            e_label = (e.get("label") or e.get("text") or "").strip()
                            if pick_text.lower() in e_label.lower() or e_label.lower() in pick_text.lower():
                                if e["id"] in frame_map and not e.get("checked"):
                                    try:
                                        cb_loc = frame_map[e["id"]].locator(f'[data-web-agent-id="{e["id"]}"]').first
                                        cb_loc.scroll_into_view_if_needed(timeout=3000)
                                        cb_loc.click(timeout=5000)
                                        clicked_any = True
                                    except Exception:
                                        pass
                                break
                    any_filled_or_uploaded = clicked_any or any_filled_or_uploaded
                    history_notes.append(f"Шаг {step}: pick_checkbox({q_text[:40]}) -> {picks}")

                else:
                    # Radio — выбор одного варианта
                    if opt_list:
                        picked = _pick_radio_or_select_via_text_model(
                            client, text_model, q_text, opt_list, candidate_summary, qa_cfg
                        )
                    else:
                        picked = None

                    if picked and eid in frame_map:
                        # Ищем radio-кнопку с таким текстом
                        clicked_radio = False
                        for e in elements:
                            if e.get("type") not in ("radio",):
                                continue
                            e_label = (e.get("label") or e.get("text") or "").strip()
                            if picked.lower() in e_label.lower() or e_label.lower() in picked.lower():
                                if e["id"] in frame_map:
                                    try:
                                        r_loc = frame_map[e["id"]].locator(f'[data-web-agent-id="{e["id"]}"]').first
                                        r_loc.scroll_into_view_if_needed(timeout=3000)
                                        r_loc.click(timeout=5000)
                                        clicked_radio = True
                                        any_filled_or_uploaded = True
                                    except Exception:
                                        pass
                                break

                        if not clicked_radio:
                            # Fallback: select_option для <select> элементов
                            if el_info.get("tag") == "select":
                                try:
                                    s_loc = frame_map[eid].locator(f'[data-web-agent-id="{eid}"]').first
                                    s_loc.scroll_into_view_if_needed(timeout=3000)
                                    s_loc.select_option(label=picked, timeout=4000)
                                    clicked_radio = True
                                    any_filled_or_uploaded = True
                                except Exception:
                                    pass

                        fname = q_text[:40] or el_info.get("label") or f"id={eid}"
                        if clicked_radio and fname not in filled_fields:
                            filled_fields.append(fname)
                        if eid not in filled_ids:
                            filled_ids.append(eid)
                        history_notes.append(f"Шаг {step}: pick_radio({q_text[:40]}) -> '{picked}' {'✅' if clicked_radio else '❌'}")
                    else:
                        history_notes.append(f"Шаг {step}: pick_option — нет вариантов или элемент не найден")

            elif action == "ask_qa":
                # Обращение ко второй модели — Qwen3.5-9B (Текстовый мозг)
                q_text = decision.get("question") or el_info.get("label") or el_info.get("text") or ""
                print(f"🧠 [TextBrain Qwen3.5-9B] Ответ на вопрос: '{q_text[:60]}'")
                ans = answer_screening_question(
                    client=client,
                    model_name=text_model,
                    question_text=q_text,
                    resume_text=candidate_summary,
                    qa_cfg=qa_cfg,
                )
                if eid in frame_map and ans:
                    loc = frame_map[eid].locator(f'[data-web-agent-id="{eid}"]').first
                    loc.scroll_into_view_if_needed(timeout=3000)
                    loc.fill(str(ans)[:400], timeout=5000)
                    any_filled_or_uploaded = True
                    fname = el_info.get("label") or el_info.get("text") or f"id={eid}"
                    filled_fields.append(fname)
                    if eid not in filled_ids:
                        filled_ids.append(eid)
                    history_notes.append(f"Шаг {step}: ask_qa({eid}) -> заполнено ответом 9B мозга")
                else:
                    history_notes.append(f"Шаг {step}: ответ 9B: {str(ans)[:60]}")

            elif action == "scroll":
                direction = decision.get("direction", "down")
                delta = 550 if direction == "down" else -550
                active_page.mouse.wheel(0, delta)
                active_page.wait_for_timeout(600)
                history_notes.append(f"Шаг {step}: scroll({direction})")

            elif eid is not None and eid in frame_map:
                target_frame = frame_map[eid]
                loc = target_frame.locator(f'[data-web-agent-id="{eid}"]').first

                try:
                    if action == "click":
                        # Если модель по ошибке пытается сделать click на поле загрузки файла (input type=file),
                        # автоматически перенаправляем это действие в upload_file!
                        if el_info.get("tag") == "input" and (el_info.get("type") == "file" or "resume" in (el_info.get("text", "") + el_info.get("label", "")).lower()):
                            if pdf_path and os.path.exists(pdf_path):
                                loc.set_input_files(pdf_path, timeout=5000)
                                any_filled_or_uploaded = True
                                fname = el_info.get("label") or el_info.get("text") or f"Resume(id={eid})"
                                if fname not in filled_fields:
                                    filled_fields.append(fname)
                                if eid not in filled_ids:
                                    filled_ids.append(eid)
                                active_page.wait_for_timeout(1000)
                                history_notes.append(f"Шаг {step}: click({eid}) распознан как загрузка CV -> прикреплен {os.path.basename(pdf_path)}")
                                continue

                        # Если click на radio — автоматически делегируем через pick_option логику
                        if el_info.get("type") == "radio" and el_info.get("groupQuestion") and el_info.get("groupOptions"):
                            q_text = el_info["groupQuestion"]
                            opt_list = el_info["groupOptions"]
                            picked = _pick_radio_or_select_via_text_model(
                                client, text_model, q_text, opt_list, candidate_summary, qa_cfg
                            )
                            if picked:
                                for e in elements:
                                    if e.get("type") != "radio":
                                        continue
                                    e_label = (e.get("label") or e.get("text") or "").strip()
                                    if picked.lower() in e_label.lower() or e_label.lower() in picked.lower():
                                        if e["id"] in frame_map:
                                            try:
                                                r_loc = frame_map[e["id"]].locator(f'[data-web-agent-id="{e["id"]}"]').first
                                                r_loc.scroll_into_view_if_needed(timeout=3000)
                                                r_loc.click(timeout=5000)
                                                any_filled_or_uploaded = True
                                            except Exception:
                                                pass
                                        break
                            fname = q_text[:40]
                            if fname not in filled_fields:
                                filled_fields.append(fname)
                            if eid not in filled_ids:
                                filled_ids.append(eid)
                            history_notes.append(f"Шаг {step}: click→pick_radio({q_text[:40]}) -> '{picked}'")
                            continue

                        # Если click на combobox — делегируем через _handle_combobox
                        if (el_info.get("type") == "combobox" or
                            (el_info.get("tag") == "input" and
                             el_info.get("comboboxQuestion"))):
                            ok, desc = _handle_combobox(
                                active_page, target_frame, loc, el_info, client, text_model,
                                candidate_summary, qa_cfg
                            )
                            any_filled_or_uploaded = ok or any_filled_or_uploaded
                            fname = el_info.get("label") or el_info.get("text") or f"combobox(id={eid})"
                            if ok and fname not in filled_fields:
                                filled_fields.append(fname)
                            if eid not in filled_ids:
                                filled_ids.append(eid)
                            history_notes.append(f"Шаг {step}: click→combobox: {desc}")
                            continue

                        pages_before = list(context.pages)
                        try:
                            loc.scroll_into_view_if_needed(timeout=3000)
                            loc.click(timeout=5000)
                        except Exception:
                            loc.evaluate("e => e.click()")

                        active_page.wait_for_timeout(1200)
                        new_pages = [p for p in context.pages if p not in pages_before and not p.is_closed()]
                        if new_pages:
                            new_tab = new_pages[-1]
                            try:
                                new_tab.wait_for_load_state("domcontentloaded", timeout=8000)
                                new_tab.bring_to_front()
                            except Exception:
                                pass
                            tracked_tabs.append(new_tab)
                            active_page = new_tab
                        history_notes.append(f"Шаг {step}: click({eid}) {el_desc}")

                    elif action == "fill":
                        val = str(decision.get("text", ""))
                        loc.scroll_into_view_if_needed(timeout=3000)
                        loc.fill(val, timeout=5000)
                        any_filled_or_uploaded = True
                        if eid not in filled_ids:
                            filled_ids.append(eid)
                        fname = el_info.get("label") or el_info.get("text") or f"id={eid}"
                        if fname not in filled_fields:
                            filled_fields.append(fname)
                        active_page.wait_for_timeout(400)
                        history_notes.append(f"Шаг {step}: fill({eid}, '{val[:25]}') {el_desc}")

                    elif action == "select_option":
                        opt_text = str(decision.get("option_text", ""))
                        loc.scroll_into_view_if_needed(timeout=3000)
                        try:
                            loc.select_option(label=opt_text, timeout=4000)
                        except Exception:
                            opts = el_info.get("options") or []
                            matched = next((o for o in opts if opt_text.lower() in o.lower()), None)
                            if matched:
                                loc.select_option(label=matched, timeout=4000)
                            else:
                                loc.click(timeout=4000)
                        any_filled_or_uploaded = True
                        fname = el_info.get("label") or el_info.get("text") or f"id={eid}"
                        if fname not in filled_fields:
                            filled_fields.append(fname)
                        if eid not in filled_ids:
                            filled_ids.append(eid)
                        active_page.wait_for_timeout(400)
                        history_notes.append(f"Шаг {step}: select_option({eid}, '{opt_text}')")

                    elif action == "upload_file":
                        if not pdf_path or not os.path.exists(pdf_path):
                            history_notes.append(f"Шаг {step}: файл резюме не найден ({pdf_path})")
                        else:
                            loc.set_input_files(pdf_path, timeout=5000)
                            any_filled_or_uploaded = True
                            fname = el_info.get("label") or el_info.get("text") or f"Resume(id={eid})"
                            if fname not in filled_fields:
                                filled_fields.append(fname)
                            if eid not in filled_ids:
                                filled_ids.append(eid)
                            active_page.wait_for_timeout(1000)
                            history_notes.append(f"Шаг {step}: upload_file({eid}) -> {os.path.basename(pdf_path)}")

                except Exception as e_act:
                    history_notes.append(f"Шаг {step}: ошибка {action}({eid}): {str(e_act)[:80]}")
            else:
                history_notes.append(f"Шаг {step}: элемент {eid} не найден")

        return False, f"Веб-агент исчерпал лимит шагов ({max_steps}) без подтверждения отправки"

    except Exception as e:
        return False, f"Ошибка WebAgent: {str(e)[:120]}"

    finally:
        for t in tracked_tabs:
            try:
                if not t.is_closed() and t != page:
                    t.close()
            except Exception:
                pass
