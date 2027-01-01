import os
import sys
import select
import re
import time
import json
import hashlib
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Set

from core import llm as core_llm
from core.llm import (
    answer_screening_question,
    analyze_and_reply_hh_chat,
    generate_followup_reminder,
    load_qa_answers,
    get_qa_answers_hash,
)
from ats.captcha_solver import check_and_solve_captcha
from core.browser_streamer import update_stream, get_active_streamer
from core import browser_resilience
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")

MONTHS = {
    "янв": 1, "января": 1, "январь": 1,
    "фев": 2, "февраля": 2, "февраль": 2,
    "мар": 3, "марта": 3, "март": 3,
    "апр": 4, "апреля": 4, "апрель": 4,
    "май": 5, "мая": 5,
    "июн": 6, "июня": 6, "июнь": 6,
    "июл": 7, "июля": 7, "июль": 7,
    "авг": 8, "августа": 8, "август": 8,
    "сен": 9, "сентября": 9, "сентябрь": 9, "сент": 9,
    "окт": 10, "октября": 10, "октябрь": 10,
    "ноя": 11, "ноября": 11, "ноябрь": 11, "нояб": 11,
    "дек": 12, "декабря": 12, "декабрь": 12
}

def notify_user_macos(title: str, message: str):
    try:
        from ats.captcha_solver import notify_macos, alert_sound
        notify_macos(title, message, min_interval_sec=0.0)
        alert_sound(min_interval_sec=0.0)
    except Exception:
        pass

def load_json(path: str, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path: str, data: Any):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_chat_states() -> Dict[str, Dict[str, Any]]:
    return db.get_chat_states()

def save_chat_states(states: Dict[str, Dict[str, Any]]):
    db.save_chat_states(states)

def _normalize_snippet(text: Optional[str]) -> str:
    """Нормализует неразрывные пробелы и переносы в сниппете карточки чата."""
    if not text:
        return ""
    return " ".join(str(text).replace("\xa0", " ").strip().split())


_VOLATILE_CHAT_LINE_RE = re.compile(
    r"^(?:"
    r"непрочитанные\s+сообщения"
    r"|сегодня"
    r"|вчера"
    r"|\d{1,2}:\d{2}"
    r"|\d{1,2}\.\d{1,2}(?:\.\d{2,4})?"
    r"|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+\d{4})?"
    r")$",
    re.IGNORECASE,
)


def _clean_message_text_for_hash(text: Optional[str]) -> str:
    """
    Удаляет из текста сообщения волатильные элементы интерфейса hh.ru
    ('Сегодня', 'Вчера', 'Непрочитанные сообщения', отдельные даты и время),
    чтобы хэш не менялся на следующий день или после прочтения.
    """
    if not text:
        return ""
    cleaned_lines: List[str] = []
    for raw_line in str(text).replace("\xa0", " ").splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        if line == "---":
            cleaned_lines.append("---")
            continue
        if _VOLATILE_CHAT_LINE_RE.match(line):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def compute_message_hash(text: str) -> str:
    """Вычисляет детерминированный SHA-256 хэш текста сообщения с нормализацией пробелов."""
    if not text:
        return ""
    clean = " ".join(text.replace("\xa0", " ").strip().split())
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _is_same_incoming_message(
    curr_state: Optional[Dict[str, Any]],
    incoming_text: str,
    last_incoming_msg_id: str = "",
) -> bool:
    """
    Проверяет, совпадает ли текущий входящий блок с уже проанализированным ранее:
    1. По неизменяемому числовому ID последнего входящего сообщения hh.ru (last_incoming_msg_id).
    2. По сырому или очищенному от волатильных дат/баннеров SHA-256 хэшу.
    3. По очищенному тексту last_incoming_text (для обратной совместимости со старыми записями БД).
    """
    if not curr_state or not isinstance(curr_state, dict):
        return False

    if last_incoming_msg_id and curr_state.get("last_incoming_msg_id") == last_incoming_msg_id:
        return True

    raw_hash = compute_message_hash(incoming_text)
    clean_text = _clean_message_text_for_hash(incoming_text)
    clean_hash = compute_message_hash(clean_text)

    stored_hash = curr_state.get("last_incoming_hash") or ""
    stored_clean_hash = curr_state.get("last_incoming_clean_hash") or ""
    if raw_hash and stored_hash and stored_hash == raw_hash:
        return True
    if clean_hash and (stored_clean_hash == clean_hash or stored_hash == clean_hash):
        return True

    stored_text = curr_state.get("last_incoming_text") or ""
    if stored_text:
        stored_clean = _clean_message_text_for_hash(stored_text)
        if stored_clean and clean_text:
            if stored_clean == clean_text:
                return True
            norm_stored = " ".join(stored_clean.split())
            norm_cur = " ".join(clean_text.split())
            if len(norm_stored) >= 80 and norm_cur.startswith(norm_stored[:160]):
                return True

    return False

def find_chat_state(
    chat_states: Dict[str, Any],
    qa: Optional[str] = None,
    chat_id: Optional[str] = None,
    url: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None
) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """
    Универсальный поиск существующего состояния диалога в chat_states:
    1. По прямому совпадению ключа url или qa.
    2. По нормализованному URL вакансии.
    3. По qa атрибуту (chatik-open-chat-XXXXX).
    4. По числовому chat_id.
    5. По связке (Компания + Название вакансии).
    Возвращает (key, state_dict) или (None, None).
    """
    clean_url = normalize_hh_url(url) if url else ""
    if clean_url and clean_url in chat_states:
        return clean_url, chat_states[clean_url]
    if qa and qa in chat_states:
        return qa, chat_states[qa]

    for k, v in chat_states.items():
        if not isinstance(v, dict):
            continue
        v_url = normalize_hh_url(v.get("url"))
        if clean_url and v_url and v_url == clean_url:
            return k, v
        v_qa = v.get("qa") or ""
        if qa and v_qa and v_qa == qa:
            return k, v
        v_chat_id = v.get("chat_id") or ""
        if not v_chat_id and v_qa:
            m = re.search(r'\d+', v_qa)
            if m:
                v_chat_id = m.group(0)
        if chat_id and v_chat_id and v_chat_id == chat_id:
            return k, v
        if company and title and v.get("company") == company and v.get("title") == title:
            return k, v

    return None, None

def save_or_update_chat_state(
    chat_states: Dict[str, Any],
    key: str,
    url: Optional[str] = None,
    qa: Optional[str] = None,
    chat_id: Optional[str] = None,
    company: Optional[str] = None,
    title: Optional[str] = None,
    status: Optional[str] = None,
    last_incoming_hash: Optional[str] = None,
    last_incoming_text: Optional[str] = None,
    last_outgoing_text: Optional[str] = None,
    last_msg_snippet: Optional[str] = None,
    last_msg_time: Optional[str] = None,
    next_check_not_before: Optional[str] = None,
    remind_count: Optional[int] = None,
    applied_at: Optional[str] = None,
    reminded_at: Optional[str] = None,
    closed_at: Optional[str] = None,
    notes: Optional[str] = None,
    qa_hash: Optional[str] = None,
    last_card_snippet: Optional[str] = None,
    last_incoming_clean_hash: Optional[str] = None,
    last_incoming_msg_id: Optional[str] = None,
    last_msg_id: Optional[str] = None,
    has_unanswered_question: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Сохраняет или обновляет состояние чата в chat_states без потери ранее записанных полей.
    """
    ex_key, ex_data = find_chat_state(chat_states, qa=qa, chat_id=chat_id, url=url, company=company, title=title)
    entry = ex_data.copy() if ex_data else {}

    if url:
        entry["url"] = normalize_hh_url(url) or url
    if qa:
        entry["qa"] = qa
    if chat_id:
        entry["chat_id"] = chat_id
    elif qa:
        m = re.search(r'\d+', qa)
        if m:
            entry["chat_id"] = m.group(0)
    if company:
        entry["company"] = company
    if title:
        entry["title"] = title
    if status:
        entry["status"] = status
    if last_incoming_hash:
        entry["last_incoming_hash"] = last_incoming_hash
    if last_incoming_clean_hash:
        entry["last_incoming_clean_hash"] = last_incoming_clean_hash
    if last_incoming_msg_id:
        entry["last_incoming_msg_id"] = last_incoming_msg_id
    if last_msg_id:
        entry["last_msg_id"] = last_msg_id
    if last_incoming_text:
        entry["last_incoming_text"] = last_incoming_text[:300]
    if last_outgoing_text:
        entry["last_outgoing_text"] = last_outgoing_text[:300]
    if last_msg_snippet:
        entry["last_msg_snippet"] = _normalize_snippet(last_msg_snippet)[:150]
    if last_card_snippet is not None and _normalize_snippet(last_card_snippet):
        entry["last_card_snippet"] = _normalize_snippet(last_card_snippet)[:150]
    if last_msg_time:
        entry["last_msg_time"] = last_msg_time
    if next_check_not_before:
        entry["next_check_not_before"] = next_check_not_before
    if remind_count is not None:
        entry["remind_count"] = remind_count
    if applied_at:
        entry["applied_at"] = applied_at
    if reminded_at:
        entry["reminded_at"] = reminded_at
    if closed_at:
        entry["closed_at"] = closed_at
    if notes:
        entry["notes"] = notes
    if qa_hash is not None:
        entry["qa_hash"] = qa_hash
    if has_unanswered_question is not None:
        entry["has_unanswered_question"] = bool(has_unanswered_question)

    entry["last_checked_at"] = datetime.now().isoformat()

    final_key = entry.get("url") or key or qa or entry.get("qa")
    if ex_key and ex_key != final_key and ex_key in chat_states:
        del chat_states[ex_key]

    chat_states[final_key] = entry
    db.save_chat_state(final_key, entry)
    return entry

def parse_iso_date(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        clean = str(val).replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        return None

def normalize_hh_url(url: Optional[str]) -> str:
    if not url:
        return ""
    m = re.search(r'/vacancy/(\d+)', url)
    if m:
        return f"https://hh.ru/vacancy/{m.group(1)}"
    return ""

def parse_hh_russian_date(date_str: Optional[str], time_str: Optional[str] = None, ref_date: Optional[datetime] = None) -> Optional[datetime]:
    if not date_str:
        return None
    if ref_date is None:
        ref_date = datetime.now()
    t = date_str.lower().strip()
    if "сегодня" in t or re.match(r'^\d{1,2}:\d{2}$', t):
        return ref_date
    if "вчера" in t:
        return ref_date - timedelta(days=1)

    weekdays = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
    if t in weekdays:
        days_back = (ref_date.weekday() - weekdays[t]) % 7 or 7
        return ref_date - timedelta(days=days_back)

    m = re.search(r'(\d{1,2})\s+([а-яё]+)', t)
    if m:
        day = int(m.group(1))
        m_str = m.group(2)[:3]
        month = MONTHS.get(m_str) or MONTHS.get(m.group(2))
        if month:
            year = ref_date.year
            if month > ref_date.month:
                year -= 1
            try:
                return datetime(year, month, day)
            except ValueError:
                pass

    m_num = re.search(r'(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?', t)
    if m_num:
        day = int(m_num.group(1))
        month = int(m_num.group(2))
        year = int(m_num.group(3)) if m_num.group(3) else ref_date.year
        if year < 100:
            year += 2000
        try:
            return datetime(year, month, day)
        except ValueError:
            pass

    return None

def ensure_active_page(context, current_page=None):
    """
    Проверяет, жива ли текущая страница.
    Если страница закрыта или упала — находит открытую вкладку или создает новую.
    """
    try:
        if current_page and not current_page.is_closed():
            return current_page
    except Exception:
        pass

    try:
        if context:
            for p in context.pages:
                try:
                    if not p.is_closed():
                        streamer = get_active_streamer()
                        if streamer and streamer.active_page != p:
                            streamer.attach(p, context)
                        return p
                except Exception:
                    pass
            new_p = context.new_page()
            try:
                browser_resilience.apply_stealth(new_p)
            except Exception:
                pass
            streamer = get_active_streamer()
            if streamer:
                streamer.attach(new_p, context)
            return new_p
    except Exception as e:
        print(f"Не удалось восстановить страницу Playwright: {e}")

    return current_page

def save_to_interviews(company: str, vac_title: str, url: str, message: str, reason: str, chat_id: Optional[str] = None):
    """
    Сохраняет приглашение на интервью в базу данных SQLite (таблица bot_interviews).
    """
    clean_url = normalize_hh_url(url) if url else ""
    chat_url = f"https://hh.ru/chat/{chat_id}" if chat_id else ""

    record = {
        "company": company,
        "vacancy": vac_title,
        "url": clean_url or chat_url or "https://hh.ru/chat",
        "chat_url": chat_url,
        "chat_id": chat_id or "",
        "message": message.strip() if message else "",
        "reason": reason,
        "timestamp": datetime.now().isoformat()
    }

    db.add_bot_interview(record)

    print("\n" + "=" * 70)
    print("[ИНТЕРВЬЮ / ВСТРЕЧА / ТРЕБУЕТСЯ ВНИМАНИЕ СОИСКАТЕЛЯ]")
    print(f"   Компания: {company}")
    print(f"   Вакансия: {vac_title}")
    if clean_url:
        print(f"   Ссылка: {clean_url}")
    print(f"   Сообщение: \"{message.replace(chr(10), ' ')[:140]}...\"")
    print(f"   Причина: {reason}")
    print("   Сохранено во вкладке «Интервью» в интерфейсе!")
    print("=" * 70 + "\n")
    notify_user_macos("HH.ru Интервью / Согласование", f"{company}: {vac_title}")

_URL_IN_MESSAGE_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.IGNORECASE)

def enqueue_interview_form_for_autofill(
    analysis: Dict[str, Any],
    company: str,
    vac_title: str,
    vac_url: str,
    incoming_text: str,
) -> int:
    """
    Ставит ссылку на внешнюю форму/анкету из сообщения работодателя в отложенные сообщения
    (multichannel_queue, канал 'ats'), чтобы она была автоматически заполнена
    на следующем этапе отложенных отправок без участия пользователя.

    Ссылку извлекает нейросеть (поле `form_url` в результате анализа чата);
    если модель её не вернула, дополнительно извлекаются http(s)-ссылки из текста сообщения
    (механическая операция поиска ссылок, без семантических решений).
    """
    links: List[str] = []
    form_url = str(analysis.get("form_url") or "").strip().strip("'\"`<>")
    if form_url and form_url.lower() not in ("null", "none"):
        links.append(form_url.rstrip(".,;:!?"))
    elif analysis.get("is_interview_or_meeting"):
        for raw in _URL_IN_MESSAGE_RE.findall(incoming_text or ""):
            clean = raw.rstrip(".,;:!?)")
            if clean and clean not in links:
                links.append(clean)
    if not links:
        return 0

    queued = 0
    for link in links:
        try:
            queued += db.add_to_multichannel_queue(
                source="hh",
                channel_type="ats",
                target=link,
                title=vac_title or "",
                company=company or "",
                vac_url=vac_url or "",
                lang="ru",
            )
            print(f"   [Чат] Форма/ссылка добавлена в отложенные сообщения для автозаполнения ({company}): {link}")
        except Exception as e:
            print(f"   [Чат] Не удалось добавить форму в отложенные сообщения ({company}): {e}")
    return queued

def _read_hh_unread_filter_state(page) -> Dict[str, Any]:
    """Считывает актуальное DOM-состояние фильтра 'Только непрочитанные' на hh.ru/chat."""
    try:
        state = page.evaluate("""() => {
            // 1. Точный input Magritte на hh.ru/chat (не путать с внешним dummy-checkbox внутри magritte-card)
            const exactCb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
            if (exactCb) {
                const cls = typeof exactCb.className === 'string' ? exactCb.className : '';
                let isChecked;
                if (cls.includes('checkbox-input-unchecked')) {
                    isChecked = false;
                } else if (cls.includes('checkbox-input-checked')) {
                    isChecked = true;
                } else if (exactCb.hasAttribute('aria-checked')) {
                    isChecked = exactCb.getAttribute('aria-checked') === 'true';
                } else {
                    isChecked = Boolean(exactCb.checked);
                }
                const rect = exactCb.getBoundingClientRect();
                const vw = window.innerWidth || 0;
                const vh = window.innerHeight || 0;
                const inViewport = Boolean(
                    rect.width > 0 && rect.height > 0 &&
                    rect.right > 0 && rect.left < vw &&
                    rect.bottom > 0 && rect.top < vh
                );
                return {
                    found: true,
                    kind: 'chatik_checkbox',
                    isChecked: isChecked,
                    rawChecked: Boolean(exactCb.checked),
                    visible: rect.width > 0 && rect.height > 0,
                    inViewport: inViewport,
                    rect: {
                        x: Math.round(rect.x),
                        y: Math.round(rect.y),
                        width: Math.round(rect.width),
                        height: Math.round(rect.height),
                    },
                    viewportWidth: vw,
                    bodyWidth: document.body ? Math.round(document.body.getBoundingClientRect().width) : 0,
                    className: cls
                };
            }

            // 2. Fallback: самый внутренний label / checkbox с текстом 'непрочитан'
            const candidates = Array.from(document.querySelectorAll('label, [class*="checkbox"], [data-qa*="unread"]'));
            const matching = candidates.filter(el => (el.innerText || '').toLowerCase().includes('непрочитан'));
            for (const el of matching) {
                // Пропускаем внешнюю обёртку, если внутри неё есть более точный label или checkbox
                if (el.querySelector('label')) continue;
                const cb = el.querySelector('input[type="checkbox"]') || (el.tagName === 'INPUT' ? el : null);
                const cls = cb && typeof cb.className === 'string' ? cb.className : (typeof el.className === 'string' ? el.className : '');
                let isChecked;
                if (cls.includes('checkbox-input-unchecked')) {
                    isChecked = false;
                } else if (cls.includes('checkbox-input-checked')) {
                    isChecked = true;
                } else if (cb) {
                    isChecked = Boolean(cb.checked);
                } else {
                    isChecked = el.getAttribute('aria-checked') === 'true' || cls.includes('checked');
                }
                return {
                    found: true,
                    kind: 'inner_label',
                    isChecked: isChecked,
                    visible: true,
                    className: cls
                };
            }

            // 3. Вкладки / кнопки переключения
            const buttons = Array.from(document.querySelectorAll('button, [role="button"], [role="tab"], a'));
            for (const b of buttons) {
                const txt = (b.innerText || '').toLowerCase().trim();
                if (txt === 'только непрочитанные' || txt === 'непрочитанные') {
                    const cls = typeof b.className === 'string' ? b.className : '';
                    const isSelected = b.getAttribute('aria-selected') === 'true' || b.getAttribute('aria-pressed') === 'true' || cls.includes('active') || cls.includes('selected');
                    return { found: true, kind: 'tab', isChecked: isSelected, visible: true };
                }
            }
            return { found: false, kind: 'none', isChecked: null, visible: false };
        }""")
        return state if isinstance(state, dict) else {"found": False, "kind": "none", "isChecked": None}
    except Exception as e:
        return {"found": False, "kind": "error", "isChecked": None, "error": str(e)}


def _wait_chat_list_settled(page, enable: Optional[bool] = None, timeout_ms: int = 4000):
    """Ждёт завершения перерисовки/подгрузки списка чатов после переключения фильтра."""
    start = time.monotonic()
    deadline = start + (timeout_ms / 1000.0)
    saw_skeleton = False
    while time.monotonic() < deadline:
        try:
            status = page.evaluate("""() => {
                const sk = document.querySelector('[data-qa^="chatik-skeleton-chat"]');
                const skRect = sk ? sk.getBoundingClientRect() : null;
                const hasSkeleton = Boolean(skRect && skRect.width > 0 && skRect.height > 0);
                const chatCount = document.querySelectorAll('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]').length;
                return { hasSkeleton, chatCount };
            }""")
            has_sk = bool(status.get("hasSkeleton"))
            chat_cnt = int(status.get("chatCount") or 0)
            elapsed = time.monotonic() - start
            if has_sk:
                saw_skeleton = True
            elif enable is False and chat_cnt > 0:
                return
            elif enable is True and (saw_skeleton or chat_cnt > 0 or elapsed >= 1.2):
                page.wait_for_timeout(300)
                return
            elif enable is None and not has_sk:
                return
        except Exception:
            return
        try:
            page.wait_for_timeout(250)
        except Exception:
            return


def _ensure_hh_unread_filter_in_viewport(page) -> bool:
    """
    Гарантирует, что чекбокс «Только непрочитанные» реально попадает в видимый вьюпорт
    перед кликом и Vision-аудитом.
    Защищает от горизонтального улёта верстки (например, если сторонний скрипт
    проставил inline `document.body.style.width = '4000px'`, сдвинув центрированный
    интерфейс hh.ru/chat за правый край 1080px вьюпорта).
    Возвращает True, если состояние страницы было скорректировано.
    """
    try:
        adjusted = page.evaluate("""() => {
            let changed = false;
            const vw = window.innerWidth || 0;
            const vh = window.innerHeight || 0;
            if (document.body && vw > 0) {
                const inlineW = parseFloat(document.body.style.width || '0');
                if (inlineW && inlineW > vw * 1.5) {
                    document.body.style.removeProperty('width');
                    if (document.body.style.zoom === '1') {
                        document.body.style.removeProperty('zoom');
                    }
                    if (document.body.style.webkitTextSizeAdjust === 'none' || document.body.style.textSizeAdjust === 'none') {
                        document.body.style.removeProperty('text-size-adjust');
                        document.body.style.removeProperty('-webkit-text-size-adjust');
                    }
                    changed = true;
                }
            }
            if ((window.scrollX || 0) !== 0) {
                window.scrollTo(0, window.scrollY || 0);
                changed = true;
            }
            const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
            if (cb && vw > 0 && vh > 0) {
                const target = cb.closest('label') || cb;
                const r = target.getBoundingClientRect();
                const inVp = r.width > 0 && r.height > 0 && r.right > 0 && r.left < vw && r.bottom > 0 && r.top < vh;
                if (!inVp) {
                    window.scrollTo(0, 0);
                    try {
                        target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                    } catch (e) {}
                    changed = true;
                }
            }
            return changed;
        }""")
        return bool(adjusted)
    except Exception:
        return False


def _wait_hh_page_fully_loaded(page, timeout_sec: float = 8.0, min_text_len: int = 200) -> bool:
    """
    Ожидает полной загрузки и гидратации страницы через единый хелпер
    browser_resilience.wait_for_page_ready() (readyState, спиннеры SPA, объём контента).
    Нужен, чтобы клик по фильтру не попадал в период гидратации React
    (рассинхрон checked/className), а Vision-аудит не снимал пустой экран загрузки.
    """
    try:
        ok, reason = browser_resilience.wait_for_page_ready(
            page, timeout_sec=timeout_sec, min_text_len=min_text_len,
        )
        if not ok:
            print(f"[HH Chats] Страница ещё не догружена: {reason}")
        return ok
    except Exception as e:
        print(f"[HH Chats] Ошибка ожидания готовности страницы: {e}")
        return False


def _click_hh_unread_filter_control(page, enable: bool, attempt: int = 0) -> str:
    """
    Выполняет клик по элементу управления фильтром 'Только непрочитанные'.
    На Magritte (hh.ru/chat) input[data-qa="chatik-checkbox-only-unread"] обёрнут в двойной <label>,
    поэтому в первую очередь кликаем по текстовой части внутренней ячейки ([data-qa="cell-text-content"]),
    чтобы не вызывать двойного срабатывания или рассинхрона checked/className.
    """
    dismiss_cookies_banner(page)

    if attempt == 0:
        for sel in (
            'label[data-qa="cell"]:has(input[data-qa="chatik-checkbox-only-unread"]) [data-qa="cell-text-content"]',
            'label:has(input[data-qa="chatik-checkbox-only-unread"]):not(:has(label)) [data-qa="cell-text-content"]',
            'label:has(input[data-qa="chatik-checkbox-only-unread"]):not(:has(label))',
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=800):
                    loc.scroll_into_view_if_needed(timeout=1500)
                    loc.click(timeout=2500)
                    return f"playwright_click:{sel}"
            except Exception:
                continue

    if attempt == 1:
        # JS-клик по реальной ячейке чекбокса: обходит оверлеи (cookie-баннер, подсказки)
        # и не зависит от видимости/перехвата клика — эмпирически переключает класс
        # magritte-checkbox-input-checked надёжнее, чем force-click (прогон 20:30: force
        # клики по перекрытому элементу били в оверлей, класс не менялся).
        try:
            js_act = page.evaluate("""() => {
                const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
                if (!cb) return 'no_cb';
                const label = cb.closest('label');
                const ts = label ? label.querySelector('[data-qa="cell-text-content"]') : null;
                if (ts) { ts.click(); return 'js_cell_text'; }
                if (label) { label.click(); return 'js_label'; }
                cb.click(); return 'js_cb';
            }""")
            return f"js_click:{js_act}"
        except Exception:
            pass

    if attempt >= 2:
        for sel in (
            'label:has(input[data-qa="chatik-checkbox-only-unread"]):not(:has(label)) [data-qa="checkbox"]',
            'label:has(input[data-qa="chatik-checkbox-only-unread"]):not(:has(label))',
            'input[data-qa="chatik-checkbox-only-unread"]',
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    loc.scroll_into_view_if_needed(timeout=1500)
                    loc.click(timeout=2500, force=True)
                    return f"playwright_force_click:{sel}"
            except Exception:
                continue

    try:
        js_act = page.evaluate("""(targetUnread) => {
            const exactCb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
            if (exactCb) {
                const innerLabel = exactCb.closest('label');
                const textSpan = innerLabel ? innerLabel.querySelector('[data-qa="cell-text-content"]') : null;
                if (textSpan) {
                    textSpan.click();
                    return 'js_click_cell_text';
                }
                if (innerLabel) {
                    innerLabel.click();
                    return 'js_click_inner_label';
                }
                exactCb.click();
                return 'js_click_exact_cb';
            }

            const candidates = Array.from(document.querySelectorAll('label, [class*="checkbox"], [data-qa*="unread"]'));
            for (const el of candidates) {
                const text = (el.innerText || '').toLowerCase();
                if (!text.includes('непрочитан')) continue;
                if (el.querySelector('label')) continue;
                el.click();
                return 'js_click_fallback_label';
            }

            const buttons = Array.from(document.querySelectorAll('button, [role="button"], [role="tab"], a'));
            if (targetUnread) {
                for (const b of buttons) {
                    const txt = (b.innerText || '').toLowerCase().trim();
                    if (txt === 'только непрочитанные' || txt === 'непрочитанные') {
                        b.click();
                        return 'js_click_unread_tab';
                    }
                }
            } else {
                for (const b of buttons) {
                    const txt = (b.innerText || '').toLowerCase().trim();
                    if (txt.includes('показать прочитанные') || txt === 'все' || txt === 'все сообщения' || txt === 'все диалоги') {
                        b.click();
                        return 'js_click_show_all';
                    }
                }
            }
            return 'no_click_target';
        }""", enable)
        return str(js_act or "js_unknown")
    except Exception as e:
        return f"js_error:{e}"


def set_chats_unread_filter(
    page,
    enable: bool,
    llm_client=None,
    verify_with_vision: bool = True,
) -> Dict[str, Any]:
    """
    Управляет галочкой / фильтром 'Только непрочитанные' на hh.ru/chat,
    проверяет результат по DOM и Vision-модели (если передан llm_client)
    и при сбое немедленно регистрирует инцидент через error_reporter.
    """
    def _report_filter_failure(err_code: str, message: str, dom_state: Dict[str, Any], vision_res: Optional[Dict[str, Any]]):
        try:
            from core import error_reporter
            error_reporter.report_failure_incident(
                platform="HeadHunter",
                source_file="hh_chats_processor.py",
                function_name="set_chats_unread_filter",
                error_code=err_code,
                error_message=message,
                url=getattr(page, "url", "") or "https://hh.ru/chat",
                page=page,
                min_occurrences_for_report=1,
                extra={
                    "expected_enabled": enable,
                    "dom_state": dom_state,
                    "vision_result": vision_res,
                    "immediate_report": True,
                },
            )
        except Exception as e_rep:
            print(f"Не удалось зарегистрировать ошибку фильтра чатов: {e_rep}")

    try:
        _wait_hh_page_fully_loaded(page, timeout_sec=8.0)
        state = _read_hh_unread_filter_state(page)
        for _ in range(12):
            if state.get("found"):
                break
            page.wait_for_timeout(300)
            state = _read_hh_unread_filter_state(page)

        if not state.get("found"):
            msg = f"Не найден элемент фильтра 'Только непрочитанные' на странице {getattr(page, 'url', '')}"
            print(f"{msg}")
            _report_filter_failure("hh_unread_checkbox_not_found", msg, state, None)
            return {"action": "not_found", "confirmed": False, "dom_confirmed": False, "vision_confirmed": None}

        if _ensure_hh_unread_filter_in_viewport(page):
            page.wait_for_timeout(150)

        click_action = "already_correct"
        if state.get("isChecked") != enable:
            for attempt in range(3):
                click_action = _click_hh_unread_filter_control(page, enable=enable, attempt=attempt)
                for _ in range(10):
                    page.wait_for_timeout(250)
                    state = _read_hh_unread_filter_state(page)
                    if state.get("found") and state.get("isChecked") == enable:
                        break
                if state.get("found") and state.get("isChecked") == enable:
                    break

        _wait_chat_list_settled(page, enable=enable, timeout_ms=4000)
        page.wait_for_timeout(400)
        state = _read_hh_unread_filter_state(page)
        dom_confirmed = bool(state.get("found") and state.get("isChecked") == enable)

        vision_res = None
        vision_confirmed = None
        if verify_with_vision and llm_client is not None:
            try:
                from ats.vision_inspector import verify_hh_unread_filter_visually
                _wait_hh_page_fully_loaded(page, timeout_sec=6.0)
                if _ensure_hh_unread_filter_in_viewport(page):
                    page.wait_for_timeout(200)
                vision_res = verify_hh_unread_filter_visually(
                    page=page,
                    client=llm_client,
                    expected_enabled=enable,
                )
                if vision_res and vision_res.get("checked"):
                    vision_confirmed = bool(vision_res.get("confirmed"))
            except Exception as e_vis:
                print(f"Ошибка Vision-подтверждения фильтра чатов: {e_vis}")

        if vision_confirmed is False or not dom_confirmed:
            print(
                f"[HH Chats] Повторная попытка переключения 'Только непрочитанные' "
                f"(enable={enable}, dom_confirmed={dom_confirmed}, vision_confirmed={vision_confirmed})..."
            )
            vis_checkbox_visible = vision_res.get("checkbox_visible") if isinstance(vision_res, dict) else None
            vis_blocking_overlay = bool(vision_res.get("blocking_overlay")) if isinstance(vision_res, dict) else False
            vis_checked = vision_res.get("is_unread_checkbox_checked") if isinstance(vision_res, dict) else None

            if vis_blocking_overlay:
                dismiss_cookies_banner(page)
            if vis_checkbox_visible is False or not state.get("inViewport", True):
                if _ensure_hh_unread_filter_in_viewport(page):
                    page.wait_for_timeout(250)
                _wait_hh_page_fully_loaded(page, timeout_sec=6.0)
                state = _read_hh_unread_filter_state(page)
                dom_confirmed = bool(state.get("found") and state.get("isChecked") == enable)

            should_click_again = (
                not dom_confirmed
                or (vis_checkbox_visible is True and vis_checked is not None and vis_checked != enable)
            )
            if should_click_again:
                click_action = _click_hh_unread_filter_control(page, enable=enable, attempt=1)
                for _ in range(10):
                    page.wait_for_timeout(250)
                    state = _read_hh_unread_filter_state(page)
                    if state.get("found") and state.get("isChecked") == enable:
                        break
                _wait_chat_list_settled(page, enable=enable, timeout_ms=4000)
                page.wait_for_timeout(400)
                state = _read_hh_unread_filter_state(page)
                dom_confirmed = bool(state.get("found") and state.get("isChecked") == enable)
            else:
                print(
                    "[HH Chats] Чекбокс уже в нужном состоянии по DOM (dom_confirmed=True), "
                    "повторный клик пропущен (чтобы не снять галочку); перепроверяем экран..."
                )

            if verify_with_vision and llm_client is not None:
                try:
                    from ats.vision_inspector import verify_hh_unread_filter_visually
                    _wait_hh_page_fully_loaded(page, timeout_sec=6.0)
                    if _ensure_hh_unread_filter_in_viewport(page):
                        page.wait_for_timeout(200)
                    vision_res = verify_hh_unread_filter_visually(
                        page=page,
                        client=llm_client,
                        expected_enabled=enable,
                    )
                    if vision_res and vision_res.get("checked"):
                        vision_confirmed = bool(vision_res.get("confirmed"))
                except Exception:
                    pass

        overall_confirmed = bool(dom_confirmed and vision_confirmed) if vision_confirmed is not None else dom_confirmed

        if not overall_confirmed:
            err_msg = (
                f"Не удалось подтвердить переключение галочки 'Только непрочитанные' "
                f"(enable={enable}, dom_confirmed={dom_confirmed}, vision_confirmed={vision_confirmed}, "
                f"last_action={click_action}): {(vision_res or {}).get('reason') or state}"
            )
            print(f"[HH Chats] {err_msg}")
            _report_filter_failure("hh_unread_checkbox_toggle_failed", err_msg, state, vision_res)
        else:
            print(
                f"Фильтр 'Только непрочитанные' подтверждён: enable={enable} "
                f"(DOM={dom_confirmed}, Vision={vision_confirmed}, action={click_action})"
            )

        return {
            "action": click_action,
            "confirmed": overall_confirmed,
            "dom_confirmed": dom_confirmed,
            "vision_confirmed": vision_confirmed,
            "dom_state": state,
            "vision_result": vision_res,
        }
    except Exception as e:
        print(f"Ошибка переключения фильтра чатов: {e}")
        _report_filter_failure("hh_unread_checkbox_exception", str(e), {}, None)
        return {"action": "error", "error": str(e), "confirmed": False, "dom_confirmed": False, "vision_confirmed": None}

def get_chat_unread_count(chat_item) -> int:
    try:
        badge = chat_item.query_selector('[data-qa="chatik-info-badges"]')
        if badge and badge.is_visible():
            txt = badge.inner_text().strip()
            if txt.isdigit() and int(txt) > 0:
                return int(txt)
    except Exception:
        pass
    return 0

def extract_chat_messages(page) -> List[Dict[str, Any]]:
    """Извлекает сообщения из активного открытого окна чата hh.ru вместе с датами сообщений."""
    return page.evaluate('''() => {
        const container = document.querySelector('[data-qa="chatik-layout"]') || document.body;
        const allMsgEls = Array.from(container.querySelectorAll('div[data-qa^="chatik-chat-message-"]'));
        const topMsgEls = allMsgEls.filter(el => {
            let parent = el.parentElement;
            while (parent && parent !== container) {
                if (parent.getAttribute && parent.getAttribute('data-qa') && parent.getAttribute('data-qa').startsWith('chatik-chat-message-')) {
                    return false;
                }
                parent = parent.parentElement;
            }
            return true;
        });

        return topMsgEls.map(el => {
            const bubble = el.querySelector('[data-qa*="bubble"], [class*="bubble"]');
            const elCls = typeof el.className === 'string' ? el.className : '';
            const bubbleCls = bubble && typeof bubble.className === 'string' ? bubble.className : '';
            const isOutgoing = Boolean(
                elCls.includes('outgoing') ||
                bubbleCls.includes('outgoing') ||
                el.querySelector('[class*="outgoing"], [data-qa*="outgoing"], [data-qa="chat-bubble-icon-sent"]')
            );
            const isBot = Boolean(
                elCls.includes('bot') ||
                bubbleCls.includes('bot') ||
                el.querySelector('[class*="bot"], [data-qa*="bot"]')
            );
            const timeEl = el.querySelector('[data-qa*="time"], [class*="time"]');
            const dateEl = el.querySelector('[data-qa*="date"], [class*="date"]');
            const qaAttr = el.getAttribute('data-qa') || '';
            const mId = qaAttr.match(/chatik-chat-message-(\\d+)/);
            const msgId = mId ? mId[1] : '';
            const labelEl = el.querySelector('[data-qa="chat-bubble-label"]');
            const textNodes = Array.from(el.querySelectorAll('[data-qa="chat-bubble-text"]'));
            let cleanBubbleText = '';
            if (textNodes.length > 0) {
                const parts = textNodes.map(n => (n.innerText || '').trim()).filter(Boolean);
                const lbl = labelEl ? (labelEl.innerText || '').trim() : '';
                cleanBubbleText = [lbl, ...parts].filter(Boolean).join('\\n');
            }
            return {
                msg_id: msgId,
                isOutgoing: isOutgoing,
                isBot: isBot,
                text: cleanBubbleText || el.innerText.trim(),
                timeStr: timeEl ? timeEl.innerText.trim() : '',
                dateStr: dateEl ? dateEl.innerText.trim() : ''
            };
        });
    }''')


def build_chat_context(
    substantive: List[Dict[str, Any]],
    max_prior_messages: int = 12,
    max_chars: int = 3500,
) -> tuple[str, str]:
    """
    Разделяет сообщения открытого чата на:
    - incoming_text: текущий блок непрочитанных/последних входящих сообщений от работодателя;
    - prior_chat_text: хронологическая история переписки до этого блока (письмо кандидата, прежние вопросы и ответы).
    """
    incoming_block = []
    for m in reversed(substantive):
        if m.get("isOutgoing"):
            break
        incoming_block.append(m.get("text", ""))
    incoming_block.reverse()
    incoming_text = "\n---\n".join(incoming_block)

    prior_count = len(substantive) - len(incoming_block)
    if prior_count <= 0:
        return incoming_text, ""

    prior_msgs = substantive[:prior_count][-max_prior_messages:]
    formatted_lines = []
    for m in prior_msgs:
        raw = re.sub(r'\s+', ' ', (m.get("text") or "").strip())
        if not raw:
            continue
        if len(raw) > 800:
            raw = raw[:797].rstrip() + "..."
        role = "Вы (Кандидат)" if m.get("isOutgoing") else "Работодатель"
        dt_part = " ".join(p for p in (m.get("dateStr", "").strip(), m.get("timeStr", "").strip()) if p)
        prefix = f"[{role} | {dt_part}]" if dt_part else f"[{role}]"
        formatted_lines.append(f"{prefix}: {raw}")

    while len(formatted_lines) > 1 and sum(len(x) + 1 for x in formatted_lines) > max_chars:
        formatted_lines.pop(0)
    prior_chat_text = "\n".join(formatted_lines)
    if len(prior_chat_text) > max_chars:
        prior_chat_text = "..." + prior_chat_text[-(max_chars - 3):]

    return incoming_text, prior_chat_text

def scroll_conversation_down(page):
    try:
        page.evaluate('''() => {
            const containers = document.querySelectorAll('[data-qa="chatik-layout"] > div, [class*="chatik-layout"] > div, [data-qa^="chatik-chat-message-"]');
            for (const c of containers) {
                if (c.scrollHeight > c.clientHeight) {
                    c.scrollTop = c.scrollHeight;
                }
            }
        }''')
    except Exception:
        pass

def dismiss_cookies_banner(page):
    """Удаляет или закрывает баннер куки на hh.ru, перехватывающий клики."""
    if not page:
        return
    try:
        if page.is_closed():
            return
        try:
            accept_btn = page.query_selector('[data-qa="cookies-policy-informer"] button, [data-qa*="cookies-policy"] button, button:has-text("Понятно"), button:has-text("Принять")')
            if accept_btn and accept_btn.is_visible():
                accept_btn.click(timeout=1000, force=True)
                page.wait_for_timeout(300)
        except Exception:
            pass

        page.evaluate('''() => {
            const informers = document.querySelectorAll('[data-qa="cookies-policy-informer"], [class*="cookies-policy"], [data-qa*="cookies-policy"]');
            informers.forEach(el => el.remove());
        }''')
    except Exception:
        pass

def confirm_or_edit_chat_reply(
    reply_text: str,
    question_summary: str,
    company: str = "",
    timeout_sec: float = 15.0,
    action_type: str = "send_text",
    available_options: Optional[List[str]] = None
) -> tuple[bool, str]:
    """
    Запрашивает подтверждение отправки ответа через веб-терминал.
    - Нажатие [Enter] -> мгновенное подтверждение отправки сгенерированного ответа/выбора варианта.
    - Ввод своего текста -> выбор альтернативного варианта или отправка пользовательского текста.
    - Ввод 'пропустить' / 'отмена' / 'skip' / 'cancel' -> отмена отправки сообщения.
    - Таймаут (по умолчанию 15 сек) -> автоподтверждение сгенерированного ответа/варианта.
    """
    print("\n" + "=" * 70)
    print(f"ВОПРОС РАБОТОДАТЕЛЯ {f'({company})' if company else ''}: {question_summary}")
    if action_type == "click_option" and available_options:
        opts_str = ", ".join([f"[{opt}]" for opt in available_options])
        print(f"ДОСТУПНЫЕ ГОТОВЫЕ ВАРИАНТЫ В ЧАТЕ: {opts_str}")
        print(f"ВЫБРАННЫЙ НЕЙРОСЕТЬЮ ВАРИАНТ: \"{reply_text}\" (клик по кнопке)")
        print("-" * 70)
        print(f"Нажмите [Enter] в терминале для подтверждения выбора \"{reply_text}\",")
        print(f"   или введите другой вариант/текст (автоподтверждение через {int(timeout_sec)} сек):")
    else:
        print("СФОРМУЛИРОВАННЫЙ ОТВЕТ НЕЙРОСЕТИ:")
        print(f"\"{reply_text}\"")
        print("-" * 70)
        print(f"Нажмите [Enter] в терминале для подтверждения отправки ответа,")
        print(f"   или введите свой текст/правку (автоподтверждение через {int(timeout_sec)} сек):")
    print("=" * 70 + "\n")

    try:
        if sys.stdin and not getattr(sys.stdin, "closed", True):
            rlist, _, _ = select.select([sys.stdin], [], [], timeout_sec)
            if rlist:
                line = sys.stdin.readline()
                if line is not None:
                    user_val = line.strip()
                    if user_val:
                        if user_val.lower() in ("пропустить", "отмена", "отменить", "skip", "cancel"):
                            print("Отправка ответа отменена пользователем в терминале.\n")
                            return False, ""
                        print(f"[Терминал] Принят отредактированный пользователем ответ: \"{user_val}\"\n")
                        return True, user_val
                    else:
                        print("[Терминал] Ответ подтвержден пользователем [Enter].\n")
                        return True, reply_text
            else:
                print(f"Таймаут ({int(timeout_sec)} сек) — автоматически подтверждаем выбор нейросети.\n")
                return True, reply_text
    except KeyboardInterrupt:
        print("\n Отправка ответа прервана пользователем (Ctrl+C).\n")
        return False, ""
    except Exception as e:
        print(f"Автоподтверждение ответа ({e})\n")
        return True, reply_text

    return True, reply_text

def extract_chat_options(page) -> List[Dict[str, Any]]:
    """
    Извлекает доступные готовые варианты ответов (интерактивные кнопки/чипы) в активном чате hh.ru.
    Все извлеченные кнопки передаются целиком в нейросеть для семантического анализа без эвристических фильтраций.
    """
    dismiss_cookies_banner(page)
    try:
        return page.evaluate('''() => {
            const layout = document.querySelector('[data-qa="chatik-layout"]') || document.body;
            
            const ignoredQAs = [
                'chatik-support-chat-button', 'chatik-chat-menu', 'chatik-message-menu',
                'chatik-chat-scroll-down-button', 'upload-file-button', 'record-cancel',
                'record-complete', 'chatik-do-send-message', 'chatik-send-message', 'back-button'
            ];

            // 1. Поиск кнопок непосредственно внутри сообщений (кнопки чат-бота/рекрутера)
            const allMsgEls = Array.from(layout.querySelectorAll('div[data-qa^="chatik-chat-message-"]'));
            let candidateButtons = [];
            if (allMsgEls.length > 0) {
                const lastMsg = allMsgEls[allMsgEls.length - 1];
                const msgBtns = Array.from(lastMsg.querySelectorAll('button, [role="button"]'));
                for (const b of msgBtns) {
                    if (!candidateButtons.includes(b)) {
                        candidateButtons.push(b);
                    }
                }
            }

            // 2. Поиск в интерактивных контейнерах вариантов
            const optionContainers = Array.from(layout.querySelectorAll(
                '[class*="buttons-wrapper"], [class*="quick-repl"], [data-qa*="quick-repl"], [data-qa*="suggest"], [class*="suggest"], [class*="choice"]'
            ));

            for (const container of optionContainers) {
                const btns = Array.from(container.querySelectorAll('button, [role="button"]'));
                for (const b of btns) {
                    if (!candidateButtons.includes(b)) {
                        candidateButtons.push(b);
                    }
                }
            }

            const validOptions = [];
            for (let i = 0; i < candidateButtons.length; i++) {
                const b = candidateButtons[i];
                const qa = b.getAttribute('data-qa') || '';
                if (ignoredQAs.some(ign => qa.includes(ign))) continue;
                if (b.disabled) continue;
                if (b.offsetParent === null) continue; // скрытый элемент
                
                const txt = b.innerText.trim();
                if (!txt || txt.length < 1 || txt.length > 100) continue;
                
                validOptions.push({
                    text: txt,
                    qa: qa,
                    className: b.className,
                    index: i
                });
            }

            return validOptions;
        }''')
    except Exception as e:
        print(f"Ошибка извлечения вариантов ответов из чата: {e}")
        return []

def click_chat_option(page, option_text: str) -> tuple[bool, str]:
    """
    Нажимает на интерактивную кнопку с выбранным вариантом ответа в чате hh.ru.
    """
    dismiss_cookies_banner(page)
    try:
        success = page.evaluate('''(targetText) => {
            const layout = document.querySelector('[data-qa="chatik-layout"]') || document.body;
            const ignoredQAs = [
                'chatik-support-chat-button', 'chatik-chat-menu', 'chatik-message-menu',
                'chatik-chat-scroll-down-button', 'upload-file-button', 'record-cancel',
                'record-complete', 'chatik-do-send-message', 'chatik-send-message', 'back-button'
            ];
            
            const optionContainers = Array.from(layout.querySelectorAll(
                '[class*="buttons-wrapper"], [class*="quick-repl"], [data-qa*="quick-repl"], [data-qa*="suggest"], [class*="suggest"], [class*="choice"]'
            ));
            let candidateButtons = [];
            for (const container of optionContainers) {
                const btns = Array.from(container.querySelectorAll('button, [role="button"]'));
                for (const b of btns) {
                    if (!candidateButtons.includes(b)) candidateButtons.push(b);
                }
            }
            const allMsgEls = Array.from(layout.querySelectorAll('div[data-qa^="chatik-chat-message-"]'));
            if (allMsgEls.length > 0) {
                const lastMsg = allMsgEls[allMsgEls.length - 1];
                const msgBtns = Array.from(lastMsg.querySelectorAll('button, [role="button"]'));
                for (const b of msgBtns) {
                    if (!candidateButtons.includes(b)) candidateButtons.push(b);
                }
            }

            const cleanTarget = targetText.trim().toLowerCase();
            for (const b of candidateButtons) {
                const qa = b.getAttribute('data-qa') || '';
                if (ignoredQAs.some(ign => qa.includes(ign))) continue;
                if (b.disabled || b.offsetParent === null) continue;
                
                const bTxt = b.innerText.trim().toLowerCase();
                if (bTxt === cleanTarget || bTxt.startsWith(cleanTarget) || cleanTarget.startsWith(bTxt)) {
                    b.click();
                    return true;
                }
            }
            return false;
        }''', option_text)

        if success:
            page.wait_for_timeout(2000)
            return True, f"Успешно нажат вариант: {option_text}"
        else:
            return False, f"Кнопка с текстом '{option_text}' не найдена или неактивна"
    except Exception as e:
        return False, str(e)

CHAT_INPUT_SELECTOR = 'textarea[data-qa="text-input"], [data-qa="chatik-message-input"] textarea, textarea'


def get_chat_input_element(page):
    """Возвращает элемент textarea ввода активного чата hh.ru, если он видим и не заблокирован, иначе None."""
    ta = page.query_selector(CHAT_INPUT_SELECTOR)
    if not ta:
        return None
    try:
        if not ta.is_visible():
            return None
        if ta.get_attribute("disabled") is not None:
            return None
    except Exception:
        return None
    return ta


def check_chat_input_available(page) -> tuple[bool, str]:
    """
    Единая проверка доступности поля ввода активного чата hh.ru (видимость + атрибут disabled).
    Влияет ТОЛЬКО на отправку текста (ответ, follow-up напоминание) и НЕ блокирует анализ LLM:
    семантика входящего сообщения (отказ, интервью, контакты, ссылки) классифицируется нейросетью
    независимо от доступности поля ввода (AGENTS.md §1).
    Возвращает (доступно, причина недоступности).
    """
    dismiss_cookies_banner(page)
    if get_chat_input_element(page) is None:
        return False, "Поле ввода недоступно (не найдено, скрыто или заблокировано)"
    return True, ""


def send_chat_message(page, message_text: str) -> tuple[bool, str]:
    """Отправляет текст в активный чат hh.ru с защитой от перехвата клика баннерами."""
    dismiss_cookies_banner(page)

    ta = get_chat_input_element(page)
    if ta is None:
        return False, "Поле ввода недоступно (не найдено, скрыто или заблокировано)"

    try:
        ta.click(force=True, timeout=3000)
        ta.fill(message_text)
        page.wait_for_timeout(500)

        dismiss_cookies_banner(page)

        send_btn = page.query_selector('button[data-qa="chatik-do-send-message"], button[data-qa*="send-message"], button:has-text("Отправить")')
        sent = False
        if send_btn and send_btn.is_visible():
            try:
                send_btn.click(force=True, timeout=4000)
                sent = True
            except Exception:
                pass

        if not sent:
            try:
                ta.press("Enter")
                sent = True
            except Exception:
                pass

        if not sent:
            try:
                sent = bool(page.evaluate('''() => {
                    const btn = document.querySelector('button[data-qa="chatik-do-send-message"], button[data-qa*="send-message"], button[aria-label*="Отправить"]');
                    if (btn) {
                        btn.click();
                        return true;
                    }
                    return false;
                }'''))
            except Exception:
                pass

        if not sent:
            return False, "Не удалось нажать кнопку отправки или Enter"

        page.wait_for_timeout(2000)
        return True, "Отправлено"
    except Exception as e:
        return False, str(e)


def extract_chat_list_items(page) -> List[Dict[str, Any]]:
    """
    Быстрое извлечение списка всех видимых карточек чатов с их метаданными через JS.
    """
    try:
        return page.evaluate('''() => {
            const items = Array.from(document.querySelectorAll('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]'));
            return items.map(it => {
                const qa = it.getAttribute('data-qa') || '';
                const href = it.getAttribute('href') || '';
                const mId = qa.match(/\\d+/) || href.match(/\\/chat\\/(\\d+)/);
                const chatId = mId ? (mId[1] || mId[0]) : '';

                const titleEl = it.querySelector('[data-qa="chat-cell-title"]');
                const subEl = it.querySelector('[data-qa="chat-cell-subtitle"]');
                const timeEl = it.querySelector('[data-qa="chat-cell-creation-time"], [data-qa="chat-cell-meta"], [class*="time"]');
                const msgEl = it.querySelector('[data-qa="chat-cell-last-message"]');
                const badgeEl = it.querySelector('[data-qa="chatik-info-badges"]');
                const isDelivered = Boolean(it.querySelector('[data-qa*="delivered"], [class*="delivered"], [data-qa*="icon-sent"]'));

                let badgeNum = 0;
                if (badgeEl && badgeEl.innerText) {
                    const bTxt = badgeEl.innerText.trim();
                    if (/^\\d+$/.test(bTxt)) badgeNum = parseInt(bTxt, 10);
                }

                return {
                    qa: qa,
                    chat_id: chatId,
                    href: href,
                    title: titleEl ? titleEl.innerText.trim() : 'Вакансия',
                    company: subEl ? subEl.innerText.trim() : 'Работодатель',
                    date_str: timeEl ? timeEl.innerText.trim() : '',
                    last_msg_snippet: msgEl ? msgEl.innerText.trim() : '',
                    is_outgoing: isDelivered,
                    unread: badgeNum
                };
            });
        }''')
    except Exception as e:
        print(f"Ошибка извлечения списка карточек чатов: {e}")
        return []

def _get_chat_list_scroll_metrics(page) -> Dict[str, int]:
    """Возвращает текущие метрики скролл-контейнера списка диалогов."""
    try:
        return page.evaluate('''() => {
            const containers = document.querySelectorAll('[class*="magritte-scroll-container"], [class*="chats--"], [class*="chat-list"], [data-qa="chatik-chat-list"]');
            for (const c of containers) {
                if (c.scrollHeight > c.clientHeight && c.querySelector('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]')) {
                    return {
                        scrollTop: Math.round(c.scrollTop || 0),
                        scrollHeight: Math.round(c.scrollHeight || 0),
                        clientHeight: Math.round(c.clientHeight || 0)
                    };
                }
            }
            const firstChat = document.querySelector('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]');
            let p = firstChat ? firstChat.parentElement : null;
            while (p && p !== document.body) {
                if (p.scrollHeight > p.clientHeight + 20) {
                    return {
                        scrollTop: Math.round(p.scrollTop || 0),
                        scrollHeight: Math.round(p.scrollHeight || 0),
                        clientHeight: Math.round(p.clientHeight || 0)
                    };
                }
                p = p.parentElement;
            }
            return {scrollTop: 0, scrollHeight: 0, clientHeight: 0};
        }''')
    except Exception:
        return {"scrollTop": 0, "scrollHeight": 0, "clientHeight": 0}


def _scroll_chat_list_to(page, target_top: Optional[int] = None, delta_px: Optional[int] = None) -> Dict[str, int]:
    """Прокручивает контейнер списка диалогов на абсолютную позицию или вниз на delta_px."""
    try:
        return page.evaluate('''({targetTop, deltaPx}) => {
            const pickContainer = () => {
                const containers = document.querySelectorAll('[class*="magritte-scroll-container"], [class*="chats--"], [class*="chat-list"], [data-qa="chatik-chat-list"]');
                for (const c of containers) {
                    if (c.scrollHeight > c.clientHeight && c.querySelector('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]')) {
                        return c;
                    }
                }
                const firstChat = document.querySelector('a[data-qa^="chatik-open-chat-"], a[href*="/chat/"]');
                let p = firstChat ? firstChat.parentElement : null;
                while (p && p !== document.body) {
                    if (p.scrollHeight > p.clientHeight + 20) return p;
                    p = p.parentElement;
                }
                return null;
            };
            const c = pickContainer();
            if (!c) return {scrollTop: 0, scrollHeight: 0, clientHeight: 0};
            if (targetTop !== null && targetTop !== undefined) {
                c.scrollTop = targetTop;
            } else if (deltaPx !== null && deltaPx !== undefined) {
                c.scrollTop = Math.min(c.scrollHeight, (c.scrollTop || 0) + deltaPx);
            }
            return {
                scrollTop: Math.round(c.scrollTop || 0),
                scrollHeight: Math.round(c.scrollHeight || 0),
                clientHeight: Math.round(c.clientHeight || 0)
            };
        }''', {"targetTop": target_top, "deltaPx": delta_px})
    except Exception:
        return {"scrollTop": 0, "scrollHeight": 0, "clientHeight": 0}


def collect_chat_list_items_with_scroll(
    page,
    now: datetime,
    max_days: Optional[int] = None,
    max_scrolls: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Пошагово прокручивает виртуализированный список чатов сверху вниз и собирает
    все уникальные диалоги (без ограничения в 40 скроллов или 21 день по умолчанию),
    сохраняя scroll_top для повторного поиска в DOM.
    """
    cutoff_dt = (now - timedelta(days=max_days)) if (max_days is not None and max_days > 0) else None
    scroll_cap = int(max_scrolls) if (max_scrolls is not None and max_scrolls > 0) else 2000
    collected: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()
    no_progress_streak = 0
    old_tail_streak = 0

    _scroll_chat_list_to(page, target_top=0)
    page.wait_for_timeout(400)

    for _ in range(scroll_cap):
        metrics = _get_chat_list_scroll_metrics(page)
        cur_top = metrics.get("scrollTop", 0)
        client_h = metrics.get("clientHeight", 0)
        visible_items = extract_chat_list_items(page)

        added_here = 0
        for item in visible_items:
            item_key = item.get("qa") or item.get("chat_id") or item.get("href") or f"{item.get('company')}|{item.get('title')}"
            if item_key in seen_keys:
                continue
            seen_keys.add(item_key)
            item_copy = dict(item)
            item_copy["scroll_top"] = cur_top
            collected.append(item_copy)
            added_here += 1

            if cutoff_dt is not None:
                card_dt = parse_hh_russian_date(item.get("date_str", ""), ref_date=now)
                if card_dt and card_dt < cutoff_dt:
                    old_tail_streak += 1
                elif card_dt:
                    old_tail_streak = 0

        if cutoff_dt is not None and old_tail_streak >= 3:
            break

        step_px = max(350, int(client_h * 0.75)) if client_h > 0 else 600
        next_metrics = _scroll_chat_list_to(page, delta_px=step_px)
        page.wait_for_timeout(450)
        new_top = next_metrics.get("scrollTop", 0)

        if added_here == 0 and new_top <= cur_top:
            page.wait_for_timeout(500)
            after_wait_items = extract_chat_list_items(page)
            has_new_after_wait = any(
                (it.get("qa") or it.get("chat_id") or it.get("href") or f"{it.get('company')}|{it.get('title')}") not in seen_keys
                for it in after_wait_items
            )
            if has_new_after_wait:
                no_progress_streak = 0
                continue
            no_progress_streak += 1
            if no_progress_streak >= 4:
                break
        else:
            no_progress_streak = 0

    _scroll_chat_list_to(page, target_top=0)
    page.wait_for_timeout(300)
    return collected


def _find_or_scroll_to_chat_element(page, target_qa: str, chat_id: Optional[str], target_scroll_top: Optional[int] = None):
    """Находит карточку диалога в DOM, при необходимости прокручивая виртуализированный список к нужной позиции."""
    def _query():
        el = page.query_selector(f'a[data-qa="{target_qa}"]') if target_qa else None
        if not el and chat_id:
            el = page.query_selector(f'a[href*="{chat_id}"]')
        return el

    el = _query()
    if el:
        return el

    if target_scroll_top is not None:
        _scroll_chat_list_to(page, target_top=target_scroll_top)
        page.wait_for_timeout(350)
        el = _query()
        if el:
            return el

    metrics = _get_chat_list_scroll_metrics(page)
    scroll_h = metrics.get("scrollHeight", 0)
    client_h = metrics.get("clientHeight", 0) or 600
    step_px = max(350, int(client_h * 0.75))
    pos = 0
    while pos <= scroll_h and scroll_h > 0:
        _scroll_chat_list_to(page, target_top=pos)
        page.wait_for_timeout(250)
        el = _query()
        if el:
            return el
        pos += step_px
    return None


def _get_last_incoming_msg_id(substantive: List[Dict[str, Any]]) -> str:
    """Возвращает msg_id последнего входящего (не нашего) сообщения в текущем блоке."""
    for m in reversed(substantive):
        if m.get("isOutgoing"):
            break
        mid = str(m.get("msg_id") or "").strip()
        if mid:
            return mid
    return ""


def _should_skip_already_analyzed_incoming(
    curr_state: Optional[Dict[str, Any]],
    incoming_text: str,
    last_incoming_msg_id: str,
    curr_qa_hash: str,
) -> Optional[str]:
    """
    Возвращает сохранённый статус ('rejected'/'interview'/'waiting'/'reminded'),
    если входящее сообщение уже анализировалось LLM и не требует повторного анализа, либо None.
    """
    if not _is_same_incoming_message(curr_state, incoming_text, last_incoming_msg_id):
        return None
    prev_status = (curr_state or {}).get("status")
    if prev_status in ("rejected", "forgotten", "archived", "closed"):
        return prev_status
    if prev_status == "interview":
        if curr_state.get("has_unanswered_question") and curr_state.get("qa_hash") and curr_state.get("qa_hash") != curr_qa_hash:
            return None
        return "interview"
    if prev_status in ("waiting", "reminded"):
        if curr_state.get("has_unanswered_question") and curr_state.get("qa_hash") != curr_qa_hash:
            return None
        return prev_status
    return None


def _should_skip_chat_card_before_click(
    curr_state: Optional[Dict[str, Any]],
    card_snippet: str,
    is_card_outgoing: bool,
    unread_count: int,
    card_dt: Optional[datetime],
    now: datetime,
) -> Optional[str]:
    """
    Быстрая проверка карточки чата ДО клика в Phase 2:
    пропускает закрытые/отклонённые/интервью диалоги, а также ожидающие/напомненные
    диалоги до наступления next_check_not_before, если карточка не изменилась.
    """
    if not curr_state or unread_count > 0:
        return None
    curr_status = curr_state.get("status")
    if curr_status in ("rejected", "forgotten", "archived", "closed"):
        return f"Ранее зафиксирован статус: {curr_status}. Пропускаем."
    if curr_status == "interview":
        return "Статус: интервью / согласование. Напоминание не требуется. Пропускаем."
    if curr_status in ("waiting", "reminded"):
        next_check_dt = parse_iso_date(curr_state.get("next_check_not_before"))
        if not next_check_dt:
            if curr_status == "reminded":
                rem_dt = parse_iso_date(curr_state.get("reminded_at"))
                if rem_dt:
                    next_check_dt = rem_dt + timedelta(days=7)
            else:
                app_dt = parse_iso_date(curr_state.get("applied_at"))
                if app_dt and int(curr_state.get("remind_count") or 0) == 0:
                    next_check_dt = app_dt + timedelta(days=7)
        if next_check_dt and now < next_check_dt:
            norm_card = _normalize_snippet(card_snippet)
            norm_saved_card = _normalize_snippet(curr_state.get("last_card_snippet"))
            norm_saved_msg = _normalize_snippet(curr_state.get("last_msg_snippet"))
            card_unchanged = bool(
                is_card_outgoing
                or (norm_card and norm_card in (norm_saved_card, norm_saved_msg))
                or "отклик на" in norm_card.lower()
            )
            if card_unchanged:
                action_dt = parse_iso_date(curr_state.get("applied_at")) or parse_iso_date(curr_state.get("last_checked_at")) or card_dt or now
                return f"отправлено {action_dt.strftime('%d.%m.%Y')} — напоминать рано"
    return None


def process_unread_chats_phase(page, llm_client, model_name, resume_text, qa_cfg, candidate_cfg, history, history_urls, chat_states, now: datetime) -> tuple[int, Any]:
    """
    ЭТАП 1: Обработка только непрочитанных сообщений (с включенной галочкой 'Только непрочитанные').
    - Идем сверху вниз.
    - Отказ -> логируем и помечаем в chat_states как 'rejected', больше никогда не возвращаемся.
    - Встреча / звонок / неизвестный вопрос -> сохраняем в bot_interviews.json, помечаем 'interview'.
    - Понятный вопрос соискателю -> формируем ответ и отправляем.
    """
    print("\n" + "=" * 70)
    print("ЭТАП 1: ПРОВЕРКА НЕПРОЧИТАННЫХ ДИАЛОГОВ (ТОЛЬКО НЕПРОЧИТАННЫЕ)")
    print("=" * 70)

    print("Устанавливаем фильтр: 'Только непрочитанные'...")
    filter_res = set_chats_unread_filter(page, enable=True, llm_client=llm_client)
    filter_confirmed = bool(filter_res.get("confirmed", filter_res.get("ok", True))) if isinstance(filter_res, dict) else True
    page.wait_for_timeout(1200)
    update_stream(action="Фильтр: Только непрочитанные", url=page.url, page=page)

    if filter_confirmed:
        unread_targets = extract_chat_list_items(page)
        if len(unread_targets) >= 20:
            unread_targets = collect_chat_list_items_with_scroll(page, now=now, max_days=None, max_scrolls=100)
    else:
        print("Фильтр 'Только непрочитанные' не подтверждён (инцидент зарегистрирован) — отбираем последние чаты с непрочитанным бейджем вручную...")
        recent_items = collect_chat_list_items_with_scroll(page, now=now, max_days=14, max_scrolls=30)
        unread_targets = [t for t in recent_items if t.get("unread", 0) > 0]

    print(f"Обнаружено непрочитанных диалогов: {len(unread_targets)}")
    if not unread_targets:
        print("Непрочитанных сообщений от работодателей нет.")
        return 0, page

    answered_count = 0
    for i, t in enumerate(unread_targets):
        page = ensure_active_page(getattr(page, "context", None), page)
        try:
            if page.is_closed():
                print("Сессия браузера закрыта. Прерываем.")
                break
        except Exception:
            break

        co = t["company"]
        vt = t["title"]
        target_qa = t["qa"]
        chat_id = t.get("chat_id")
        unread_badge = t.get("unread", 0)
        is_outgoing_card = t.get("is_outgoing", False)
        card_snippet = t.get("last_msg_snippet", "")
        card_time = t.get("date_str", "")

        state_key, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, company=co, title=vt)
        if curr_state:
            curr_status = curr_state.get("status")
            if curr_status in ("rejected", "forgotten"):
                if unread_badge == 0:
                    print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")
                    print(f"   [{co}] Ранее зафиксирован статус: {curr_status}. Пропускаем.")
                    continue
            if is_outgoing_card and unread_badge == 0:
                print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")
                print(f"   [{co}] Наш ответ/отклик уже отправлен последним сообщением.")
                continue
            if unread_badge == 0 and curr_status in ("waiting", "reminded", "interview", "closed", "archived"):
                norm_card = _normalize_snippet(card_snippet)
                norm_saved = _normalize_snippet(curr_state.get("last_card_snippet") or curr_state.get("last_msg_snippet"))
                if norm_card and norm_saved and norm_card == norm_saved and not curr_state.get("has_unanswered_question"):
                    print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")
                    print(f"   [{co}] Диалог уже обработан ранее и не изменился ({curr_status}). Пропускаем.")
                    continue

        print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")

        try:
            chat_el = _find_or_scroll_to_chat_element(page, target_qa, chat_id, t.get("scroll_top"))
            if not chat_el:
                href = t.get("href") or ""
                if "/chat/" in href:
                    nav_url = f"https://hh.ru{href}" if href.startswith("/") else href
                    page.goto(nav_url, wait_until="domcontentloaded")
                else:
                    continue
            else:
                try:
                    dismiss_cookies_banner(page)
                    try:
                        chat_el.scroll_into_view_if_needed(timeout=2000)
                    except Exception:
                        pass
                    chat_el.click(force=True, timeout=3000)
                except Exception as e_click:
                    print(f"   Не удалось кликнуть диалог {co}: {e_click}")
                    continue

            try:
                page.wait_for_timeout(1800)
            except Exception:
                page = ensure_active_page(getattr(page, "context", None), page)

            scroll_conversation_down(page)
            try:
                page.wait_for_timeout(500)
            except Exception:
                pass
            update_stream(action=f"Диалог: {co} ({vt})", url=page.url, page=page)

            clean_vac_url = None
            vac_link_el = page.query_selector('a[data-qa="chatik-header-vacancy-link"], a[href*="/vacancy/"]')
            if vac_link_el:
                clean_vac_url = normalize_hh_url(vac_link_el.get_attribute("href") or "")

            state_key, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, url=clean_vac_url, company=co, title=vt)
            curr_state = curr_state or {}
            final_key = clean_vac_url or state_key or target_qa

            if curr_state.get("status") in ("rejected", "forgotten"):
                print(f"   [{co}] Ранее зафиксирован статус: {curr_state.get('status')}. Пропускаем.")
                continue

            input_ok, input_reason = check_chat_input_available(page)
            if not input_ok:
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                input_ok, input_reason = check_chat_input_available(page)
            if not input_ok:
                pre_options = extract_chat_options(page)
                if not pre_options:
                    print(f"   [{co}] {input_reason} — сообщение будет проанализировано нейросетью; при необходимости текстового ответа отправка повторится в следующий запуск.")
                else:
                    print(f"   [{co}] {input_reason}, но обнаружены готовые варианты ответов ({len(pre_options)}) — обработка продолжается через кнопки.")

            prev_turn_hash = None
            for dialog_step in range(4):
                scroll_conversation_down(page)
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    pass

                msgs = extract_chat_messages(page)
                substantive = [m for m in msgs if "присоединился к чату" not in m["text"] and "покинул чат" not in m["text"] and len(m["text"]) > 2]
                if not substantive:
                    if dialog_step == 0:
                        print(f"   [{co}] Содержательных сообщений в переписке нет.")
                    break

                last_msg = substantive[-1]
                if last_msg["isOutgoing"]:
                    if dialog_step == 0:
                        print(f"   [{co}] Наш ответ/отклик уже отправлен последним сообщением.")
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            last_msg_snippet=last_msg.get("text", "")[:100],
                            last_msg_time=card_time or last_msg.get("timeStr")
                        )
                    break

                incoming_text, prior_chat_text = build_chat_context(substantive)
                incoming_hash = compute_message_hash(incoming_text)
                incoming_clean_hash = compute_message_hash(_clean_message_text_for_hash(incoming_text))
                last_incoming_msg_id = _get_last_incoming_msg_id(substantive)

                if incoming_hash == prev_turn_hash:
                    break

                qa_cfg = load_qa_answers()
                curr_qa_hash = get_qa_answers_hash()
                if dialog_step == 0:
                    skip_status = _should_skip_already_analyzed_incoming(
                        curr_state=curr_state,
                        incoming_text=incoming_text,
                        last_incoming_msg_id=last_incoming_msg_id,
                        curr_qa_hash=curr_qa_hash,
                    )
                    if skip_status:
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            last_incoming_hash=incoming_hash,
                            last_incoming_clean_hash=incoming_clean_hash,
                            last_incoming_msg_id=last_incoming_msg_id,
                            last_msg_id=last_msg.get("msg_id"),
                            last_card_snippet=card_snippet,
                            last_msg_time=card_time,
                            qa_hash=curr_qa_hash,
                        )
                        if skip_status == "rejected":
                            print(f"   [Чат] Отказ ранее подтвержден нейросетью: {co}. Ответ не требуется.")
                        elif skip_status == "interview":
                            print(f"   [Чат] Интервью уже зафиксировано ({co}). Ответ не требуется.")
                        else:
                            print(f"   [Чат] Сообщение без изменений ({co}, статус={skip_status}) уже проверено нейросетью. Пропускаем.")
                        break

                chat_options = extract_chat_options(page)
                avail_options_texts = [opt["text"] for opt in chat_options]
                if avail_options_texts:
                    print(f"   Обнаружены готовые варианты ответов в чате ({len(avail_options_texts)}): {avail_options_texts}")

                step_suffix = f" (вопрос {dialog_step + 1})" if dialog_step > 0 else ""
                print(f"   [{co} | {vt}]{step_suffix} Входящее сообщение: \"{incoming_text.replace(chr(10), ' ')[:140]}...\"")
                print("   Анализируем сообщение через нейросеть...")
                update_stream(action=f"Анализ через LLM: {co}{step_suffix}", url=page.url, page=page)
                analysis = analyze_and_reply_hh_chat(
                    client=llm_client,
                    model_name=model_name,
                    vacancy_title=vt,
                    company=co,
                    incoming_messages_text=incoming_text,
                    full_chat_text=prior_chat_text,
                    resume_text=resume_text,
                    qa_cfg=qa_cfg,
                    candidate_cfg=candidate_cfg,
                    available_options=avail_options_texts,
                    auto_learn=False,
                )

                if analysis.get("llm_error") or "Сбой анализа LLM" in str(analysis.get("question_summary") or ""):
                    print(f"   [Чат] Сбой анализа LLM для {co} — оставляем диалог без кэширования для повторной проверки.")
                    break

                if analysis.get("is_rejection"):
                    print(f"   [Чат] Нейросеть определила отказ: {co}. Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="rejected",
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_msg_id=last_msg.get("msg_id"),
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_card_snippet=card_snippet,
                        last_msg_time=card_time,
                        notes="Отказ работодателя (LLM)",
                        qa_hash=curr_qa_hash,
                        has_unanswered_question=False,
                    )
                    if clean_vac_url:
                        hist_updated = False
                        for h in history:
                            if normalize_hh_url(h.get("url")) == clean_vac_url:
                                h["status"] = "ОТКАЗ_В_ЧАТЕ"
                                h["reason"] = f"Работодатель отклонил отклик в чате ({co})"
                                hist_updated = True
                        orig_dt = curr_state.get("applied_at")
                        if not orig_dt and card_time:
                            parsed_card_dt = parse_hh_russian_date(card_time)
                            if parsed_card_dt:
                                orig_dt = parsed_card_dt.isoformat()
                        db.update_vacancy_status(
                            url=clean_vac_url,
                            status="ОТКАЗ_В_ЧАТЕ",
                            reason=f"Работодатель отклонил отклик в чате ({co})",
                            platform="HeadHunter",
                            company=co,
                            title=vt,
                            keep_date=True,
                            fallback_date=orig_dt,
                        )
                    break

                if (analysis.get("is_interview_or_meeting") or analysis.get("is_unknown_question")) and not analysis.get("needs_reply"):
                    q_sum = analysis.get("question_summary")
                    reason = q_sum if q_sum else ("Согласование интервью" if analysis.get("is_interview_or_meeting") else "Вопрос, требующий личного ответа кандидата")
                    form_queued = enqueue_interview_form_for_autofill(analysis, co, vt, clean_vac_url, incoming_text)
                    if form_queued:
                        reason = f"{reason} | Внешняя форма добавлена в отложенные сообщения (автозаполнение)"
                    save_to_interviews(co, vt, clean_vac_url, incoming_text, reason, chat_id=chat_id)
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="interview",
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_msg_id=last_msg.get("msg_id"),
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_card_snippet=card_snippet,
                        last_msg_time=card_time,
                        notes=reason,
                        qa_hash=curr_qa_hash,
                        has_unanswered_question=bool(analysis.get("is_unknown_question") and not analysis.get("is_interview_or_meeting")),
                    )
                    break

                if analysis.get("is_canned_ack") and not analysis.get("has_question"):
                    print(f"   [Чат] Дежурное автоуведомление без вопросов ({co}). Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_msg_id=last_msg.get("msg_id"),
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_card_snippet=card_snippet,
                        last_msg_time=card_time,
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes="Дежурное подтверждение отклика",
                        qa_hash=curr_qa_hash,
                        has_unanswered_question=False,
                    )
                    break

                if analysis.get("needs_reply") and analysis.get("reply_text"):
                    action_type = analysis.get("action_type", "send_text")
                    selected_opt = analysis.get("selected_option")
                    reply_text = analysis["reply_text"].strip()
                    q_summary = analysis.get("question_summary") or "Вопрос рекрутера"

                    is_option_choice = (action_type == "click_option" and selected_opt) or (selected_opt in avail_options_texts)
                    chosen_val = selected_opt if is_option_choice else reply_text

                    print(f"   Вопрос работодателя: {q_summary}")
                    matched_rules = analysis.get("matched_qa_rules") or []
                    if isinstance(matched_rules, list) and matched_rules:
                        rules_preview = "; ".join(str(r)[:90] for r in matched_rules[:3])
                        print(f"   Применены правила БЗ: {rules_preview}")
                    if is_option_choice:
                        print(f"   Нейросеть выбрала вариант: \"{chosen_val}\" (из доступных: {avail_options_texts})")
                    else:
                        print(f"   Сформулирован ответ: \"{reply_text}\"")

                    send_input_ok, send_input_reason = check_chat_input_available(page)
                    if not send_input_ok and not is_option_choice:
                        print(f"   [{co}] {send_input_reason} — текстовый ответ не отправлен (сообщение проанализировано LLM; повторная отправка в следующий запуск).")
                        break

                    should_send, final_reply_text = confirm_or_edit_chat_reply(
                        reply_text=chosen_val,
                        question_summary=q_summary,
                        company=co,
                        timeout_sec=15.0,
                        action_type="click_option" if is_option_choice else "send_text",
                        available_options=avail_options_texts if is_option_choice else None
                    )
                    if not should_send:
                        print("   Отправка сообщения отменена пользователем.")
                        break

                    ok = False
                    msg_res = ""
                    if is_option_choice and (final_reply_text in avail_options_texts or any(opt.lower() == final_reply_text.lower() for opt in avail_options_texts)):
                        target_btn_text = next((opt for opt in avail_options_texts if opt.lower() == final_reply_text.lower()), final_reply_text)
                        print(f"   Нажимаем вариант ответа \"{target_btn_text}\" в чате...")
                        ok, msg_res = click_chat_option(page, target_btn_text)
                        if not ok:
                            print(f"   Не удалось нажать кнопку ({msg_res}), пробуем отправить текстом...")
                            ok, msg_res = send_chat_message(page, target_btn_text)
                    else:
                        ok, msg_res = send_chat_message(page, final_reply_text)

                    if ok:
                        answered_count += 1
                        msg_label = f"Выбран вариант: {final_reply_text}" if is_option_choice else f"Ответ отправлен: {final_reply_text[:60]}"
                        print(f"   ✉{msg_label}")
                        try:
                            core_llm.log_question_to_queue(incoming_text[:200], final_reply_text, source="hh_chat_reply")
                            user_edited_reply = (final_reply_text != chosen_val)
                            if user_edited_reply or analysis.get("covered_by_existing_qa") is not True:
                                q_for_learn = (q_summary or incoming_text[:300]).strip()
                                core_llm.auto_learn_and_save_qa_answer(
                                    llm_client,
                                    model_name,
                                    q_for_learn,
                                    final_reply_text,
                                    candidate_cfg=candidate_cfg,
                                    qa_cfg=qa_cfg,
                                    chosen_option=final_reply_text if is_option_choice else None,
                                )
                        except Exception:
                            pass
                        notify_user_macos("HH.ru ✉Ответ отправлен!", f"{co}: {final_reply_text[:60]}")
                        update_stream(action=f"Ответ отправлен: {co}", url=page.url, page=page)
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            status="waiting",
                            remind_count=0,
                            last_incoming_hash=incoming_hash,
                            last_incoming_clean_hash=incoming_clean_hash,
                            last_incoming_msg_id=last_incoming_msg_id,
                            last_outgoing_text=final_reply_text,
                            last_msg_snippet=final_reply_text[:100],
                            last_msg_time=now.strftime("%H:%M"),
                            next_check_not_before=(now + timedelta(days=7)).isoformat(),
                            notes=f"Ответили на вопрос ({'вариант: ' + final_reply_text if is_option_choice else 'текст'}): {q_summary}",
                            qa_hash=curr_qa_hash,
                            has_unanswered_question=False,
                        )
                        prev_turn_hash = incoming_hash
                        try:
                            page.wait_for_timeout(2500)
                        except Exception:
                            pass
                        continue
                    else:
                        print(f"   Не удалось отправить ответ: {msg_res}")
                        break
                else:
                    print("   Вопросов работодателя не обнаружено, ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_msg_id=last_msg.get("msg_id"),
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_card_snippet=card_snippet,
                        last_msg_time=card_time,
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes="Сообщение работодателя не требует ответа",
                        qa_hash=curr_qa_hash,
                        has_unanswered_question=False,
                    )
                    break

        except Exception as e_single:
            print(f"   Ошибка диалога {co}: {e_single}")
            try:
                page = ensure_active_page(getattr(page, "context", None), page)
                if not page.is_closed() and "chat" not in page.url:
                    page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)
            except Exception:
                pass
            continue

    return answered_count, page


def _handle_followup_for_chat(
    page,
    llm_client,
    model_name: str,
    chat_states: Dict[str, Any],
    final_key: str,
    clean_vac_url: Optional[str],
    target_qa: str,
    chat_id: Optional[str],
    co: str,
    vt: str,
    dt_label: str,
    last_msg: Dict[str, Any],
    curr_state: Dict[str, Any],
    history_map: Dict[str, Any],
    card_dt: Optional[datetime],
    now: datetime,
    card_snippet: str = "",
) -> bool:
    """
    Обрабатывает логику follow-up напоминания (7 дн. ожидания -> напоминание -> 7 дн. -> молчаливый отказ).
    Возвращает True, если в этом вызове было успешно отправлено follow-up напоминание.
    """
    msg_dt = parse_hh_russian_date(last_msg.get("dateStr"), ref_date=now)
    hist_item = history_map.get(clean_vac_url) if clean_vac_url else None
    hist_dt = parse_iso_date(hist_item.get("applied_at")) if hist_item else None
    state_dt = parse_iso_date(curr_state.get("applied_at"))
    state_checked_dt = parse_iso_date(curr_state.get("last_checked_at"))

    action_dt = msg_dt or card_dt or state_dt or hist_dt or state_checked_dt or now
    days_elapsed = (now - action_dt).days

    remind_count = curr_state.get("remind_count", 0)
    curr_qa_hash = get_qa_answers_hash()
    effective_card_snippet = card_snippet or curr_state.get("last_card_snippet") or last_msg.get("text", "")[:100]

    if days_elapsed < 7:
        next_date = action_dt + timedelta(days=7)
        print(f"   {co}: от {action_dt.strftime('%d.%m.%Y')} ({days_elapsed} дн.) — напоминать рано")
        save_or_update_chat_state(
            chat_states, final_key,
            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
            status="waiting",
            remind_count=remind_count,
            applied_at=action_dt.isoformat(),
            next_check_not_before=next_date.isoformat(),
            last_msg_snippet=last_msg.get("text", "")[:100],
            last_card_snippet=effective_card_snippet,
            last_msg_id=last_msg.get("msg_id"),
            last_msg_time=dt_label,
            qa_hash=curr_qa_hash,
            notes=f"Отклик {days_elapsed} дн. назад (< 7 дн.), ждем неделю"
        )
        return False

    if remind_count == 0:
        print(f"   [{co} | {vt}] {days_elapsed} дн. без прогресса (>= 7 дн.) — проверяем отправку напоминания...")
        input_ok, input_reason = check_chat_input_available(page)
        if not input_ok:
            print(f"   [{co}] Чат закрыт для ввода сообщения: {input_reason}")
            save_or_update_chat_state(
                chat_states, final_key,
                url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                status="closed",
                last_msg_snippet=last_msg.get("text", "")[:100],
                last_card_snippet=effective_card_snippet,
                last_msg_id=last_msg.get("msg_id"),
                last_msg_time=dt_label,
                qa_hash=curr_qa_hash,
                notes="Поле ввода заблокировано работодателем"
            )
            return False

        remind_text = generate_followup_reminder(
            client=llm_client,
            model_name=model_name,
            vacancy_title=vt,
            company=co,
            days_elapsed=days_elapsed
        )
        print(f"   Напоминание: \"{remind_text}\"")

        update_stream(action=f"Follow-up: {co}", url=page.url, page=page)
        ok, send_res = send_chat_message(page, remind_text)
        if ok:
            next_week = now + timedelta(days=7)
            print(f"   ✉Напоминание отправлено: {co}")
            notify_user_macos("HH.ru Напоминание отправлено!", f"{co}: {remind_text[:60]}")
            update_stream(action=f"Напоминание отправлено: {co}", url=page.url, page=page)
            save_or_update_chat_state(
                chat_states, final_key,
                url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                status="reminded",
                remind_count=1,
                applied_at=action_dt.isoformat(),
                reminded_at=now.isoformat(),
                last_outgoing_text=remind_text,
                last_msg_snippet=remind_text[:100],
                last_card_snippet=remind_text[:100],
                last_msg_time=now.strftime("%H:%M"),
                next_check_not_before=next_week.isoformat(),
                qa_hash=curr_qa_hash,
                notes=f"Отправлено напоминание о резюме (прошло {days_elapsed} дн.)"
            )
            return True
        print(f"   Ошибка отправки напоминания ({co}): {send_res}")
        return False

    reminded_at_dt = parse_iso_date(curr_state.get("reminded_at")) or action_dt
    days_since_remind = (now - reminded_at_dt).days

    if days_since_remind < 7:
        next_date = reminded_at_dt + timedelta(days=7)
        print(f"   [{co}] Напоминание отправлено {days_since_remind} дн. назад, ждём до {next_date.strftime('%d.%m.%Y')}.")
        save_or_update_chat_state(
            chat_states, final_key,
            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
            next_check_not_before=next_date.isoformat(),
            last_card_snippet=effective_card_snippet,
            qa_hash=curr_qa_hash,
        )
        return False

    print(f"   [{co} | {vt}] Нет ответа {days_since_remind} дн. после напоминания -> молчаливый отказ.")
    save_or_update_chat_state(
        chat_states, final_key,
        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
        status="forgotten",
        remind_count=remind_count,
        applied_at=action_dt.isoformat(),
        reminded_at=reminded_at_dt.isoformat(),
        closed_at=now.isoformat(),
        last_card_snippet=effective_card_snippet,
        qa_hash=curr_qa_hash,
        notes=f"Молчаливый отказ: нет ответа {days_since_remind} дн. после напоминания"
    )
    if clean_vac_url:
        db.update_vacancy_status(
            url=clean_vac_url,
            status="МОЛЧАЛИВЫЙ_ОТКАЗ",
            reason=f"Работодатель ({co}) не ответил на напоминание о резюме в течение недели",
            company=co,
            title=vt or None,
            keep_date=True,
            fallback_date=action_dt.isoformat(),
        )
    return False


def _process_single_reminder_chat(
    page,
    t: Dict[str, Any],
    llm_client,
    model_name: str,
    resume_text: str,
    candidate_cfg: Dict[str, Any],
    history_map: Dict[str, Any],
    chat_states: Dict[str, Any],
    now: datetime,
    saved_scroll_top: int,
) -> tuple[int, int, Any]:
    """
    Обрабатывает один диалог в рамках ЭТАПА 2 (follow-up напоминания / ответы).
    Возвращает (answered_delta, reminded_delta, page).
    """
    co = t["company"]
    vt = t["title"]
    target_qa = t["qa"]
    chat_id = t.get("chat_id")
    dt_label = t.get("date_str", "")
    card_snippet = t.get("last_msg_snippet", "")
    is_card_outgoing = t.get("is_outgoing", False)
    unread_count = t.get("unread", 0)
    card_dt = parse_hh_russian_date(dt_label, ref_date=now)

    _, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, company=co, title=vt)
    skip_reason = _should_skip_chat_card_before_click(
        curr_state=curr_state,
        card_snippet=card_snippet,
        is_card_outgoing=is_card_outgoing,
        unread_count=unread_count,
        card_dt=card_dt,
        now=now,
    )
    if skip_reason:
        print(f"   [{co} | {vt}] {skip_reason}")
        return 0, 0, page

    answered_delta = 0
    reminded_delta = 0

    try:
        chat_el = _find_or_scroll_to_chat_element(page, target_qa, chat_id, saved_scroll_top)
        if not chat_el:
            href = t.get("href") or ""
            if "/chat/" in href:
                nav_url = f"https://hh.ru{href}" if href.startswith("/") else href
                page.goto(nav_url, wait_until="domcontentloaded")
            else:
                return 0, 0, page
        else:
            try:
                dismiss_cookies_banner(page)
                try:
                    chat_el.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                chat_el.click(force=True, timeout=3000)
            except Exception as e_click:
                print(f"   Не удалось кликнуть диалог {co}: {e_click}")
                return 0, 0, page

        try:
            page.wait_for_timeout(1200)
        except Exception:
            page = ensure_active_page(getattr(page, "context", None), page)

        scroll_conversation_down(page)
        try:
            page.wait_for_timeout(350)
        except Exception:
            pass
        update_stream(action=f"Диалог: {co} ({vt})", url=page.url, page=page)

        clean_vac_url = None
        vac_link_el = page.query_selector('a[data-qa="chatik-header-vacancy-link"], a[href*="/vacancy/"]')
        if vac_link_el:
            clean_vac_url = normalize_hh_url(vac_link_el.get_attribute("href") or "")

        state_key, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, url=clean_vac_url, company=co, title=vt)
        curr_state = curr_state or {}
        final_key = clean_vac_url or state_key or target_qa

        if curr_state.get("status") in ("rejected", "forgotten", "archived", "closed"):
            print(f"   [{co}] Ранее зафиксирован статус: {curr_state.get('status')}. Пропускаем.")
            return 0, 0, page

        msgs = extract_chat_messages(page)
        substantive = [m for m in msgs if "присоединился к чату" not in m["text"] and "покинул чат" not in m["text"] and len(m["text"]) > 2]
        if not substantive:
            return 0, 0, page

        last_msg = substantive[-1]

        if not last_msg["isOutgoing"]:
            incoming_text, prior_chat_text = build_chat_context(substantive)
            incoming_hash = compute_message_hash(incoming_text)
            incoming_clean_hash = compute_message_hash(_clean_message_text_for_hash(incoming_text))
            last_incoming_msg_id = _get_last_incoming_msg_id(substantive)

            qa_cfg = load_qa_answers()
            curr_qa_hash = get_qa_answers_hash()
            skip_status = _should_skip_already_analyzed_incoming(
                curr_state=curr_state,
                incoming_text=incoming_text,
                last_incoming_msg_id=last_incoming_msg_id,
                curr_qa_hash=curr_qa_hash,
            )
            if skip_status:
                if skip_status in ("rejected", "forgotten", "archived", "closed"):
                    print(f"   [Чат] Статус '{skip_status}' ранее подтвержден: {co}. Пропускаем.")
                    return 0, 0, page
                elif skip_status == "interview":
                    print(f"   [Чат] Интервью уже зафиксировано: {co}. Пропускаем.")
                    return 0, 0, page
                else:
                    updated_entry = save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_msg_id=last_msg.get("msg_id"),
                        last_card_snippet=card_snippet,
                        last_msg_time=dt_label,
                        qa_hash=curr_qa_hash,
                    )
                    if _handle_followup_for_chat(
                        page=page, llm_client=llm_client, model_name=model_name,
                        chat_states=chat_states, final_key=final_key, clean_vac_url=clean_vac_url,
                        target_qa=target_qa, chat_id=chat_id, co=co, vt=vt, dt_label=dt_label,
                        last_msg=last_msg, curr_state=updated_entry, history_map=history_map,
                        card_dt=card_dt, now=now, card_snippet=card_snippet,
                    ):
                        reminded_delta += 1
                    return answered_delta, reminded_delta, page

            chat_options = extract_chat_options(page)
            avail_options_texts = [opt["text"] for opt in chat_options]
            if avail_options_texts:
                print(f"   Обнаружены готовые варианты ответов в чате ({len(avail_options_texts)}): {avail_options_texts}")

            input_ok, input_reason = check_chat_input_available(page)
            if not input_ok:
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    pass
                input_ok, input_reason = check_chat_input_available(page)
            if not input_ok:
                print(f"   [{co}] {input_reason} — сообщение будет проанализировано нейросетью; ответ через готовые кнопки, текстовый ответ — повтор в следующий запуск.")

            print(f"   [{co} | {vt}] Входящее сообщение в истории: \"{incoming_text.replace(chr(10), ' ')[:140]}...\"")
            print("   Анализируем сообщение через нейросеть...")
            update_stream(action=f"Анализ сообщений через LLM: {co}", url=page.url, page=page)
            analysis = analyze_and_reply_hh_chat(
                client=llm_client,
                model_name=model_name,
                vacancy_title=vt,
                company=co,
                incoming_messages_text=incoming_text,
                full_chat_text=prior_chat_text,
                resume_text=resume_text,
                qa_cfg=qa_cfg,
                candidate_cfg=candidate_cfg,
                available_options=avail_options_texts,
                auto_learn=False,
            )

            if analysis.get("llm_error") or "Сбой анализа LLM" in str(analysis.get("question_summary") or ""):
                print(f"   [Чат] Сбой анализа LLM для {co} — оставляем диалог без кэширования для повторной проверки.")
                return 0, 0, page

            if analysis.get("is_rejection"):
                print(f"   [Чат] Нейросеть определила отказ: {co}. Ответ не требуется.")
                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="rejected",
                    last_incoming_hash=incoming_hash,
                    last_incoming_clean_hash=incoming_clean_hash,
                    last_incoming_msg_id=last_incoming_msg_id,
                    last_msg_id=last_msg.get("msg_id"),
                    last_incoming_text=incoming_text,
                    last_msg_snippet=card_snippet,
                    last_card_snippet=card_snippet,
                    last_msg_time=dt_label,
                    notes="Отказ работодателя (LLM)",
                    qa_hash=curr_qa_hash,
                    has_unanswered_question=False,
                )
                if clean_vac_url:
                    orig_dt = curr_state.get("applied_at") or (card_dt.isoformat() if card_dt else None)
                    db.update_vacancy_status(
                        url=clean_vac_url,
                        status="ОТКАЗ_В_ЧАТЕ",
                        reason=f"Работодатель отклонил отклик в чате ({co})",
                        platform="HeadHunter",
                        company=co,
                        title=vt,
                        keep_date=True,
                        fallback_date=orig_dt,
                    )
                return 0, 0, page

            if (analysis.get("is_interview_or_meeting") or analysis.get("is_unknown_question")) and not analysis.get("needs_reply"):
                q_sum = analysis.get("question_summary")
                reason = q_sum if q_sum else ("Согласование интервью" if analysis.get("is_interview_or_meeting") else "Вопрос, требующий личного ответа кандидата")
                form_queued = enqueue_interview_form_for_autofill(analysis, co, vt, clean_vac_url, incoming_text)
                if form_queued:
                    reason = f"{reason} | Внешняя форма добавлена в отложенные сообщения (автозаполнение)"
                save_to_interviews(co, vt, clean_vac_url, incoming_text, reason, chat_id=chat_id)
                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="interview",
                    last_incoming_hash=incoming_hash,
                    last_incoming_clean_hash=incoming_clean_hash,
                    last_incoming_msg_id=last_incoming_msg_id,
                    last_msg_id=last_msg.get("msg_id"),
                    last_incoming_text=incoming_text,
                    last_msg_snippet=card_snippet,
                    last_card_snippet=card_snippet,
                    last_msg_time=dt_label,
                    notes=reason,
                    qa_hash=curr_qa_hash,
                    has_unanswered_question=bool(analysis.get("is_unknown_question") and not analysis.get("is_interview_or_meeting")),
                )
                return 0, 0, page

            if analysis.get("is_canned_ack") and not analysis.get("has_question"):
                print(f"   [Чат] Дежурное автоуведомление без вопросов ({co}).")
                msg_dt = parse_hh_russian_date(last_msg.get("dateStr"), ref_date=now)
                base_dt = msg_dt or card_dt or now
                updated_entry = save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="waiting",
                    remind_count=curr_state.get("remind_count", 0),
                    applied_at=curr_state.get("applied_at") or base_dt.isoformat(),
                    last_incoming_hash=incoming_hash,
                    last_incoming_clean_hash=incoming_clean_hash,
                    last_incoming_msg_id=last_incoming_msg_id,
                    last_msg_id=last_msg.get("msg_id"),
                    last_incoming_text=incoming_text,
                    last_msg_snippet=card_snippet,
                    last_card_snippet=card_snippet,
                    last_msg_time=dt_label,
                    next_check_not_before=(base_dt + timedelta(days=7)).isoformat(),
                    notes="Дежурное подтверждение отклика",
                    qa_hash=curr_qa_hash,
                    has_unanswered_question=False,
                )
                if (now - base_dt).days >= 7:
                    if _handle_followup_for_chat(
                        page=page, llm_client=llm_client, model_name=model_name,
                        chat_states=chat_states, final_key=final_key, clean_vac_url=clean_vac_url,
                        target_qa=target_qa, chat_id=chat_id, co=co, vt=vt, dt_label=dt_label,
                        last_msg=last_msg, curr_state=updated_entry, history_map=history_map,
                        card_dt=card_dt, now=now, card_snippet=card_snippet,
                    ):
                        reminded_delta += 1
                return answered_delta, reminded_delta, page

            if analysis.get("needs_reply") and analysis.get("reply_text"):
                action_type = analysis.get("action_type", "send_text")
                selected_opt = analysis.get("selected_option")
                reply_text = analysis["reply_text"].strip()
                q_summary = analysis.get("question_summary") or "Вопрос рекрутера"

                is_option_choice = (action_type == "click_option" and selected_opt) or (selected_opt in avail_options_texts)
                chosen_val = selected_opt if is_option_choice else reply_text

                print(f"   Вопрос работодателя: {q_summary}")
                matched_rules = analysis.get("matched_qa_rules") or []
                if isinstance(matched_rules, list) and matched_rules:
                    rules_preview = "; ".join(str(r)[:90] for r in matched_rules[:3])
                    print(f"   Применены правила БЗ: {rules_preview}")
                if is_option_choice:
                    print(f"   Нейросеть выбрала вариант: \"{chosen_val}\" (из доступных: {avail_options_texts})")
                else:
                    print(f"   Сформулирован ответ: \"{reply_text}\"")

                send_input_ok, send_input_reason = check_chat_input_available(page)
                if not send_input_ok and not is_option_choice:
                    print(f"   [{co}] {send_input_reason} — текстовый ответ не отправлен (сообщение проанализировано LLM; повторная отправка в следующий запуск).")
                    return answered_delta, reminded_delta, page

                should_send, final_reply_text = confirm_or_edit_chat_reply(
                    reply_text=chosen_val,
                    question_summary=q_summary,
                    company=co,
                    timeout_sec=15.0,
                    action_type="click_option" if is_option_choice else "send_text",
                    available_options=avail_options_texts if is_option_choice else None
                )
                if not should_send:
                    print("   Отправка сообщения отменена пользователем.")
                    return 0, 0, page

                ok = False
                msg_res = ""
                if is_option_choice and (final_reply_text in avail_options_texts or any(opt.lower() == final_reply_text.lower() for opt in avail_options_texts)):
                    target_btn_text = next((opt for opt in avail_options_texts if opt.lower() == final_reply_text.lower()), final_reply_text)
                    print(f"   Нажимаем вариант ответа \"{target_btn_text}\" в чате...")
                    ok, msg_res = click_chat_option(page, target_btn_text)
                    if not ok:
                        print(f"   Не удалось нажать кнопку ({msg_res}), пробуем отправить текстом...")
                        ok, msg_res = send_chat_message(page, target_btn_text)
                else:
                    ok, msg_res = send_chat_message(page, final_reply_text)

                if ok:
                    answered_delta += 1
                    msg_label = f"Выбран вариант: {final_reply_text}" if is_option_choice else f"Ответ отправлен: {final_reply_text[:60]}"
                    print(f"   ✉{msg_label}")
                    try:
                        core_llm.log_question_to_queue(incoming_text[:200], final_reply_text, source="hh_chat_reply")
                        user_edited_reply = (final_reply_text != chosen_val)
                        if user_edited_reply or analysis.get("covered_by_existing_qa") is not True:
                            q_for_learn = (q_summary or incoming_text[:300]).strip()
                            core_llm.auto_learn_and_save_qa_answer(
                                llm_client,
                                model_name,
                                q_for_learn,
                                final_reply_text,
                                candidate_cfg=candidate_cfg,
                                qa_cfg=qa_cfg,
                                chosen_option=final_reply_text if is_option_choice else None,
                            )
                    except Exception:
                        pass
                    notify_user_macos("HH.ru ✉Ответ отправлен!", f"{co}: {final_reply_text[:60]}")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_clean_hash=incoming_clean_hash,
                        last_incoming_msg_id=last_incoming_msg_id,
                        last_outgoing_text=final_reply_text,
                        last_msg_snippet=final_reply_text[:100],
                        last_card_snippet=final_reply_text[:100],
                        last_msg_time=now.strftime("%H:%M"),
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes=f"Ответили на вопрос ({'вариант: ' + final_reply_text if is_option_choice else 'текст'}): {q_summary}",
                        qa_hash=curr_qa_hash,
                        has_unanswered_question=False,
                    )
                else:
                    print(f"   Не удалось отправить ответ: {msg_res}")
                return answered_delta, reminded_delta, page

            msg_dt = parse_hh_russian_date(last_msg.get("dateStr"), ref_date=now)
            base_dt = msg_dt or card_dt or now
            updated_entry = save_or_update_chat_state(
                chat_states, final_key,
                url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                status="waiting",
                remind_count=curr_state.get("remind_count", 0),
                applied_at=curr_state.get("applied_at") or base_dt.isoformat(),
                last_incoming_hash=incoming_hash,
                last_incoming_clean_hash=incoming_clean_hash,
                last_incoming_msg_id=last_incoming_msg_id,
                last_msg_id=last_msg.get("msg_id"),
                last_incoming_text=incoming_text,
                last_msg_snippet=card_snippet,
                last_card_snippet=card_snippet,
                last_msg_time=dt_label,
                next_check_not_before=(base_dt + timedelta(days=7)).isoformat(),
                notes="Сообщение работодателя не требует ответа",
                qa_hash=curr_qa_hash,
                has_unanswered_question=False,
            )
            if (now - base_dt).days >= 7:
                if _handle_followup_for_chat(
                    page=page, llm_client=llm_client, model_name=model_name,
                    chat_states=chat_states, final_key=final_key, clean_vac_url=clean_vac_url,
                    target_qa=target_qa, chat_id=chat_id, co=co, vt=vt, dt_label=dt_label,
                    last_msg=last_msg, curr_state=updated_entry, history_map=history_map,
                    card_dt=card_dt, now=now, card_snippet=card_snippet,
                ):
                    reminded_delta += 1
            return answered_delta, reminded_delta, page

        if _handle_followup_for_chat(
            page=page, llm_client=llm_client, model_name=model_name,
            chat_states=chat_states, final_key=final_key, clean_vac_url=clean_vac_url,
            target_qa=target_qa, chat_id=chat_id, co=co, vt=vt, dt_label=dt_label,
            last_msg=last_msg, curr_state=curr_state, history_map=history_map,
            card_dt=card_dt, now=now, card_snippet=card_snippet,
        ):
            reminded_delta += 1
        return answered_delta, reminded_delta, page

    except Exception as e_proc:
        print(f"   Ошибка обработки напоминания {co}: {e_proc}")
        try:
            page = ensure_active_page(getattr(page, "context", None), page)
            if not page.is_closed() and "chat" not in page.url:
                page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
                page.wait_for_timeout(2000)
        except Exception:
            pass
        return 0, 0, page
    finally:
        try:
            after_metrics = _get_chat_list_scroll_metrics(page)
            if abs(after_metrics.get("scrollTop", 0) - saved_scroll_top) > 50:
                _scroll_chat_list_to(page, target_top=saved_scroll_top)
                page.wait_for_timeout(250)
        except Exception:
            pass


def process_reminders_phase(
    page,
    llm_client,
    model_name,
    resume_text,
    qa_cfg,
    candidate_cfg,
    history,
    history_map: Dict[str, Any],
    chat_states: Dict[str, Any],
    now: datetime,
    max_days: Optional[int] = 30,
    max_scrolls: Optional[int] = None,
) -> tuple[int, int, Any]:
    """
    ЭТАП 2: Потоковые напоминания по старым откликам без ответа (> 7 дней) (Follow-up):
    - Снимает галочку 'Только непрочитанные'.
    - Обрабатывает диалоги потоково по мере прокрутки списка (без длительного предскролла всей истории),
      ограничиваясь глубиной max_days (по умолчанию 30 дн.) и без лимита на количество напоминаний.
    - Для диалогов >= 7 дней без ответа (remind_count == 0) сразу отправляет напоминание о резюме;
      через 7 дней после напоминания без ответа переводит в 'forgotten' (МОЛЧАЛИВЫЙ_ОТКАЗ).
    """
    print("\n" + "=" * 70)
    print("ЭТАП 2: НАПОМИНАНИЯ ПО СТАРЫМ ОТКЛИКАМ БЕЗ ОТВЕТА > 7 ДНЕЙ (FOLLOW-UP)")
    print("=" * 70)

    print("Переключаем фильтр на показ всех диалогов...")
    set_chats_unread_filter(page, enable=False, llm_client=llm_client)
    page.wait_for_timeout(1200)
    update_stream(action="Проверка истории переписок (все диалоги)", url=page.url, page=page)

    show_read_btn = page.query_selector('text=Показать прочитанные')
    if show_read_btn and show_read_btn.is_visible():
        try:
            show_read_btn.click()
            page.wait_for_timeout(1500)
        except Exception:
            pass

    cutoff_dt = (now - timedelta(days=max_days)) if (max_days is not None and max_days > 0) else None
    scroll_cap = int(max_scrolls) if (max_scrolls is not None and max_scrolls > 0) else 2000
    seen_keys: Set[str] = set()
    no_progress_streak = 0
    old_tail_streak = 0
    reminded_count = 0
    answered_count = 0
    last_date_seen = ""

    _scroll_chat_list_to(page, target_top=0)
    page.wait_for_timeout(350)

    for scroll_step in range(scroll_cap):
        page = ensure_active_page(getattr(page, "context", None), page)
        try:
            if page.is_closed():
                print("Сессия браузера закрыта. Прерываем.")
                break
        except Exception:
            break

        metrics = _get_chat_list_scroll_metrics(page)
        cur_top = metrics.get("scrollTop", 0)
        client_h = metrics.get("clientHeight", 0)
        visible_items = extract_chat_list_items(page)

        if scroll_step == 0 and not visible_items:
            print("Диалогов в списке не обнаружено.")
            return 0, 0, page

        new_items: List[Dict[str, Any]] = []
        for item in visible_items:
            item_key = item.get("qa") or item.get("chat_id") or item.get("href") or f"{item.get('company')}|{item.get('title')}"
            if item_key in seen_keys:
                continue
            seen_keys.add(item_key)
            if item.get("date_str"):
                last_date_seen = item["date_str"]
            new_items.append(item)

        added_here = len(new_items)
        reached_cutoff = False
        for t in new_items:
            card_dt = parse_hh_russian_date(t.get("date_str", ""), ref_date=now)
            if cutoff_dt is not None:
                if card_dt and card_dt < cutoff_dt:
                    old_tail_streak += 1
                    if old_tail_streak >= 5:
                        reached_cutoff = True
                        break
                    continue
                elif card_dt:
                    old_tail_streak = 0

            ans_d, rem_d, page = _process_single_reminder_chat(
                page=page,
                t=t,
                llm_client=llm_client,
                model_name=model_name,
                resume_text=resume_text,
                candidate_cfg=candidate_cfg,
                history_map=history_map,
                chat_states=chat_states,
                now=now,
                saved_scroll_top=cur_top,
            )
            answered_count += ans_d
            reminded_count += rem_d

        if reached_cutoff:
            print(f"Достигнута граница истории диалогов (> {max_days} дн., дата ~{last_date_seen}). Проверено: {len(seen_keys)}.")
            break

        if added_here > 0 and (scroll_step == 0 or scroll_step % 5 == 0):
            print(f"[Follow-up] Просмотрено диалогов: {len(seen_keys)} (до ~{last_date_seen or '—'}) | Ответов: {answered_count} | Напоминаний: {reminded_count}")
            update_stream(action=f"Follow-up: {len(seen_keys)} чатов (~{last_date_seen or '—'})", url=page.url, page=page)

        step_px = max(350, int(client_h * 0.75)) if client_h > 0 else 600
        next_metrics = _scroll_chat_list_to(page, delta_px=step_px)
        page.wait_for_timeout(450)
        new_top = next_metrics.get("scrollTop", 0)

        if added_here == 0 and new_top <= cur_top:
            page.wait_for_timeout(500)
            after_wait_items = extract_chat_list_items(page)
            has_new_after_wait = any(
                (it.get("qa") or it.get("chat_id") or it.get("href") or f"{it.get('company')}|{it.get('title')}") not in seen_keys
                for it in after_wait_items
            )
            if has_new_after_wait:
                no_progress_streak = 0
                continue
            no_progress_streak += 1
            if no_progress_streak >= 4:
                break
        else:
            no_progress_streak = 0

    print(f"Итог обхода диалогов: просмотрено {len(seen_keys)}, ответов {answered_count}, напоминаний {reminded_count}.")
    return answered_count, reminded_count, page


def process_all_unread_chats(page, llm_client, model_name, resume_text, qa_cfg, applied_urls=None):
    """
    Основная точка входа обработки чатов HeadHunter:
    1. ЭТАП 1: Проверка и ответы на входящие сообщения (с галочкой 'Только непрочитанные').
       - Идем сверху вниз.
       - Отказ -> логируем и помечаем в chat_states, больше не возвращаемся.
       - Согласование встречи / звонка или неизвестный вопрос -> сохраняем в блок интервью в интерфейсе.
       - Вопрос соискателю -> нейросеть формулирует ответ и отправляет.
    2. ЭТАП 2: Напоминания об откликах за последние 3 недели (Follow-up):
       - Снимаем галочку 'Только непрочитанные' для сканирования всех диалогов.
       - Если неделя не прошла (< 7 дн.) -> логируем и не анализируем до конца недели.
       - Если неделя прошла (>= 7 дн.) -> формируем и отправляем корректное напоминание о резюме.
       - Если неделя после напоминания прошла без ответа -> помечаем как забытое (молчаливый отказ), больше не возвращаемся.
    """
    print("\n" + "=" * 70)
    print("ЗАПУСК КОМПЛЕКСНОЙ ОБРАБОТКИ ЧАТОВ HH.RU (НЕПРОЧИТАННЫЕ + FOLLOW-UP НАПОМИНАНИЯ)")
    print("=" * 70)

    if applied_urls is None:
        applied_urls = set()

    cfg = load_json(CONFIG_PATH)
    candidate_cfg = cfg.get("candidate", {})
    history = db.get_all_vacancies()
    history_urls = set(normalize_hh_url(item.get("url")) for item in history if item.get("url"))
    history_map = {normalize_hh_url(item.get("url")): item for item in history if item.get("url")}
    chat_states = load_chat_states()
    now = datetime.now()

    answered_count = 0
    reminded_count = 0

    page = ensure_active_page(getattr(page, "context", None), page)
    try:
        print("Открываем раздел чатов: https://hh.ru/chat...")
        update_stream(action="Открытие раздела чатов hh.ru", url="https://hh.ru/chat", page=page)
        page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        try:
            from auth.auth_verifier import check_hh_structure, AuthState
            hh_auth = check_hh_structure(page)
            if hh_auth and hh_auth.status == AuthState.LOGIN_REQUIRED:
                print("[AUTH_REQUIRED] hh")
                print("[HH.RU] Требуется авторизация на hh.ru — нажмите кнопку «Логин» рядом с этапом.")
                return {"answered": 0, "reminded": 0, "auth_required": True}
        except Exception:
            pass
        update_stream(action="Раздел чатов hh.ru загружен", url=page.url, page=page)
        check_and_solve_captcha(page, "Открытие чата")
    except Exception as e_nav:
        print(f"Ошибка перехода к чатам hh.ru: {e_nav}")
        page = ensure_active_page(getattr(page, "context", None), page)

    try:
        answered_count, page = process_unread_chats_phase(
            page=page,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            candidate_cfg=candidate_cfg,
            history=history,
            history_urls=history_urls,
            chat_states=chat_states,
            now=now
        )
    except Exception as e_phase1:
        print(f"Ошибка в этапе 1 (непрочитанные диалоги): {e_phase1}")
        page = ensure_active_page(getattr(page, "context", None), page)

    try:
        page = ensure_active_page(getattr(page, "context", None), page)
        phase2_answered, reminded_count, page = process_reminders_phase(
            page=page,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            qa_cfg=qa_cfg,
            candidate_cfg=candidate_cfg,
            history=history,
            history_map=history_map,
            chat_states=chat_states,
            now=now
        )
        answered_count += phase2_answered
    except Exception as e_phase2:
        print(f"Ошибка в этапе 2 (напоминания follow-up): {e_phase2}")
        page = ensure_active_page(getattr(page, "context", None), page)

    try:
        page = ensure_active_page(getattr(page, "context", None), page)
        if not page.is_closed():
            print("\n Проверяем раздел откликов на наличие системных отказов...")
            page.goto("https://hh.ru/applicant/negotiations", wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            discard_items = page.query_selector_all('[data-qa="negotiations-item-status_discard"]')
            if not discard_items:
                discard_items = page.query_selector_all(':text("Отказ")')
            for item in discard_items[:10]:
                try:
                    item.click()
                    page.wait_for_timeout(400)
                except Exception:
                    pass
    except Exception as e_neg:
        print(f"Пропуск сброса бейджей negotiations: {e_neg}")

    print("\n" + "=" * 70)
    print("ОБРАБОТКА ЧАТОВ И НАПОМИНАНИЙ HH.RU ПОЛНОСТЬЮ ЗАВЕРШЕНА!")
    print(f"   • Отправлено ответов на вопросы: {answered_count}")
    print(f"   • Отправлено напоминаний о резюме: {reminded_count}")
    print(f"   • Всего чатов на контроле: {len(chat_states)}")
    print("=" * 70 + "\n")
