import os
import sys
import select
import re
import time
import json
import hashlib
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Set

from llm import answer_screening_question, analyze_and_reply_hh_chat, generate_followup_reminder, load_qa_answers, get_qa_answers_hash
from captcha_solver import check_and_solve_captcha
from browser_streamer import update_stream, get_active_streamer
import browser_resilience
import db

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
        os.system(f'osascript -e \'display notification "{message}" with title "{title}"\'')
        os.system('osascript -e "beep 1"')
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

def compute_message_hash(text: str) -> str:
    """Вычисляет детерминированный SHA-256 хэш текста сообщения с нормализацией пробелов."""
    if not text:
        return ""
    clean = " ".join(text.strip().split())
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()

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
    qa_hash: Optional[str] = None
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
    if last_incoming_text:
        entry["last_incoming_text"] = last_incoming_text[:300]
    if last_outgoing_text:
        entry["last_outgoing_text"] = last_outgoing_text[:300]
    if last_msg_snippet:
        entry["last_msg_snippet"] = last_msg_snippet[:150]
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

    entry["last_checked_at"] = datetime.now().isoformat()

    final_key = entry.get("url") or key or qa or entry.get("qa")
    if ex_key and ex_key != final_key and ex_key in chat_states:
        del chat_states[ex_key]

    chat_states[final_key] = entry
    save_chat_states(chat_states)
    return entry

def parse_iso_date(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        clean = str(val).replace("Z", "+00:00")
        return datetime.fromisoformat(clean)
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
                from playwright_stealth import Stealth
                Stealth().apply_stealth_sync(new_p)
            except Exception:
                pass
            streamer = get_active_streamer()
            if streamer:
                streamer.attach(new_p, context)
            return new_p
    except Exception as e:
        print(f"⚠️ Не удалось восстановить страницу Playwright: {e}")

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
    print("📅 [ИНТЕРВЬЮ / ВСТРЕЧА / ТРЕБУЕТСЯ ВНИМАНИЕ СОИСКАТЕЛЯ]")
    print(f"   🏢 Компания: {company}")
    print(f"   💼 Вакансия: {vac_title}")
    if clean_url:
        print(f"   🔗 Ссылка: {clean_url}")
    print(f"   💬 Сообщение: \"{message.replace(chr(10), ' ')[:140]}...\"")
    print(f"   📌 Причина: {reason}")
    print("   ✅ Сохранено во вкладке «Интервью» в интерфейсе!")
    print("=" * 70 + "\n")
    notify_user_macos("HH.ru 📅 Интервью / Согласование", f"{company}: {vac_title}")

def set_chats_unread_filter(page, enable: bool) -> Dict[str, Any]:
    """
    Управляет галочкой / фильтром 'Только непрочитанные' на hh.ru/chat.
    enable=True: ставит галочку, чтобы получить только непрочитанные сообщения.
    enable=False: снимает галочку, чтобы видеть все сообщения за последние 3 недели.
    """
    try:
        res = page.evaluate("""(targetUnread) => {
            // 1. Ищем чекбокс с текстом 'Только непрочитанные'
            const labels = Array.from(document.querySelectorAll('label, [class*="checkbox"], [data-qa*="unread"]'));
            for (const el of labels) {
                const text = (el.innerText || '').toLowerCase();
                if (text.includes('непрочитан')) {
                    const cb = el.querySelector('input[type="checkbox"]') || (el.tagName === 'INPUT' ? el : null);
                    const isChecked = cb ? cb.checked : (el.getAttribute('aria-checked') === 'true' || el.className.includes('checked'));
                    if (targetUnread && !isChecked) {
                        el.click();
                        return { action: 'toggled_checkbox_on' };
                    } else if (!targetUnread && isChecked) {
                        el.click();
                        return { action: 'toggled_checkbox_off' };
                    }
                    return { action: 'checkbox_already_correct', isChecked: isChecked };
                }
            }

            // 2. Ищем кнопки/вкладки переключения
            const buttons = Array.from(document.querySelectorAll('button, [role="button"], [role="tab"], a'));
            if (targetUnread) {
                for (const b of buttons) {
                    const txt = (b.innerText || '').toLowerCase().trim();
                    if (txt === 'только непрочитанные' || txt === 'непрочитанные') {
                        const isSelected = b.getAttribute('aria-selected') === 'true' || b.getAttribute('aria-pressed') === 'true' || b.className.includes('active') || b.className.includes('selected');
                        if (!isSelected) {
                            b.click();
                            return { action: 'clicked_unread_tab' };
                        }
                        return { action: 'unread_tab_already_active' };
                    }
                }
            } else {
                for (const b of buttons) {
                    const txt = (b.innerText || '').toLowerCase().trim();
                    if (txt.includes('показать прочитанные') || txt === 'все' || txt === 'все сообщения' || txt === 'все диалоги') {
                        b.click();
                        return { action: 'clicked_show_all' };
                    }
                }
            }
            return { action: 'not_found' };
        }""", enable)

        page.wait_for_timeout(1500)
        return res
    except Exception as e:
        print(f"⚠️ Ошибка переключения фильтра чатов: {e}")
        return {"action": "error", "error": str(e)}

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
            return {
                isOutgoing: isOutgoing,
                isBot: isBot,
                text: el.innerText.trim(),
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

    # Укладываемся в бюджет символов, отбрасывая самые старые реплики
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
        # 1. Попытка нажать кнопку согласия на куки
        try:
            accept_btn = page.query_selector('[data-qa="cookies-policy-informer"] button, [data-qa*="cookies-policy"] button, button:has-text("Понятно"), button:has-text("Принять")')
            if accept_btn and accept_btn.is_visible():
                accept_btn.click(timeout=1000, force=True)
                page.wait_for_timeout(300)
        except Exception:
            pass

        # 2. Принудительное удаление оверлеев куки из DOM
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
    print(f"❓ ВОПРОС РАБОТОДАТЕЛЯ {f'({company})' if company else ''}: {question_summary}")
    if action_type == "click_option" and available_options:
        opts_str = ", ".join([f"[{opt}]" for opt in available_options])
        print(f"🔘 ДОСТУПНЫЕ ГОТОВЫЕ ВАРИАНТЫ В ЧАТЕ: {opts_str}")
        print(f"💡 ВЫБРАННЫЙ НЕЙРОСЕТЬЮ ВАРИАНТ: \"{reply_text}\" (клик по кнопке)")
        print("-" * 70)
        print(f"👉 Нажмите [Enter] в терминале для подтверждения выбора \"{reply_text}\",")
        print(f"   или введите другой вариант/текст (автоподтверждение через {int(timeout_sec)} сек):")
    else:
        print("💡 СФОРМУЛИРОВАННЫЙ ОТВЕТ НЕЙРОСЕТИ:")
        print(f"👉 \"{reply_text}\"")
        print("-" * 70)
        print(f"👉 Нажмите [Enter] в терминале для подтверждения отправки ответа,")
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
                            print("🚫 Отправка ответа отменена пользователем в терминале.\n")
                            return False, ""
                        print(f"✏️ [Терминал] Принят отредактированный пользователем ответ: \"{user_val}\"\n")
                        return True, user_val
                    else:
                        print("✅ [Терминал] Ответ подтвержден пользователем [Enter].\n")
                        return True, reply_text
            else:
                print(f"⏳ Таймаут ({int(timeout_sec)} сек) — автоматически подтверждаем выбор нейросети.\n")
                return True, reply_text
    except KeyboardInterrupt:
        print("\n🚫 Отправка ответа прервана пользователем (Ctrl+C).\n")
        return False, ""
    except Exception as e:
        print(f"ℹ️ Автоподтверждение ответа ({e})\n")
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
        print(f"⚠️ Ошибка извлечения вариантов ответов из чата: {e}")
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

def send_chat_message(page, message_text: str) -> tuple[bool, str]:
    """Отправляет текст в активный чат hh.ru с защитой от перехвата клика баннерами."""
    dismiss_cookies_banner(page)

    ta = page.query_selector('textarea[data-qa="text-input"], [data-qa="chatik-message-input"] textarea, textarea')
    if not ta or not ta.is_visible():
        return False, "Поле ввода не найдено или скрыто"

    try:
        is_disabled = ta.get_attribute("disabled") is not None
        if is_disabled:
            return False, "Поле ввода заблокировано"

        ta.click(force=True, timeout=3000)
        ta.fill(message_text)
        page.wait_for_timeout(500)

        dismiss_cookies_banner(page)

        # 1. Клик по кнопке отправки с force=True (игнорирует блокировки pointer events)
        send_btn = page.query_selector('button[data-qa="chatik-do-send-message"], button[data-qa*="send-message"], button:has-text("Отправить")')
        sent = False
        if send_btn and send_btn.is_visible():
            try:
                send_btn.click(force=True, timeout=4000)
                sent = True
            except Exception:
                pass

        # 2. Если кнопка не сработала, нажимаем Enter в поле ввода
        if not sent:
            try:
                ta.press("Enter")
                sent = True
            except Exception:
                pass

        # 3. Fallback через прямой JS клик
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
        print(f"⚠️ Ошибка извлечения списка карточек чатов: {e}")
        return []

def scroll_chat_list_to_load_more(page):
    """
    Прокручивает виртуализированный список диалогов, чтобы подгрузить переписки за 3 недели.
    """
    try:
        page.evaluate('''() => {
            const containers = document.querySelectorAll('[class*="magritte-scroll-container"], [class*="chats--"], [class*="chat-list"], [data-qa="chatik-chat-list"]');
            for (const c of containers) {
                if (c.scrollHeight > c.clientHeight) {
                    c.scrollTop = c.scrollHeight / 2;
                }
            }
        }''')
        page.wait_for_timeout(700)
        page.evaluate('''() => {
            const containers = document.querySelectorAll('[class*="magritte-scroll-container"], [class*="chats--"], [class*="chat-list"], [data-qa="chatik-chat-list"]');
            for (const c of containers) {
                if (c.scrollHeight > c.clientHeight) {
                    c.scrollTop = c.scrollHeight;
                }
            }
        }''')
        page.wait_for_timeout(700)
        page.evaluate('''() => {
            const containers = document.querySelectorAll('[class*="magritte-scroll-container"], [class*="chats--"], [class*="chat-list"], [data-qa="chatik-chat-list"]');
            for (const c of containers) {
                if (c.scrollHeight > c.clientHeight) {
                    c.scrollTop = 0;
                }
            }
        }''')
        page.wait_for_timeout(500)
    except Exception:
        pass


def process_unread_chats_phase(page, llm_client, model_name, resume_text, qa_cfg, candidate_cfg, history, history_urls, chat_states, now: datetime) -> tuple[int, Any]:
    """
    ЭТАП 1: Обработка только непрочитанных сообщений (с включенной галочкой 'Только непрочитанные').
    - Идем сверху вниз.
    - Отказ -> логируем и помечаем в chat_states как 'rejected', больше никогда не возвращаемся.
    - Встреча / звонок / неизвестный вопрос -> сохраняем в bot_interviews.json, помечаем 'interview'.
    - Понятный вопрос соискателю -> формируем ответ и отправляем.
    """
    print("\n" + "=" * 70)
    print("📬 ЭТАП 1: ПРОВЕРКА НЕПРОЧИТАННЫХ ДИАЛОГОВ (ТОЛЬКО НЕПРОЧИТАННЫЕ)")
    print("=" * 70)

    # 1. Включаем галочку 'Только непрочитанные'
    print("☑️ Устанавливаем фильтр: 'Только непрочитанные'...")
    set_chats_unread_filter(page, enable=True)
    page.wait_for_timeout(2000)
    update_stream(action="Фильтр: Только непрочитанные", url=page.url, page=page)

    unread_targets = extract_chat_list_items(page)
    print(f"📋 Обнаружено непрочитанных диалогов: {len(unread_targets)}")
    if not unread_targets:
        print("✨ Непрочитанных сообщений от работодателей нет.")
        return 0, page

    answered_count = 0
    for i, t in enumerate(unread_targets):
        page = ensure_active_page(getattr(page, "context", None), page)
        try:
            if page.is_closed():
                print("⚠️ Сессия браузера закрыта. Прерываем.")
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

        # Предварительная проверка состояния диалога ДО клика
        state_key, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, company=co, title=vt)
        if curr_state:
            curr_status = curr_state.get("status")
            if curr_status in ("rejected", "forgotten"):
                if unread_badge == 0:
                    print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")
                    print(f"   ℹ️ [{co}] Ранее зафиксирован статус: {curr_status}. Пропускаем.")
                    continue
            if is_outgoing_card and unread_badge == 0:
                print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")
                print(f"   ✅ [{co}] Наш ответ/отклик уже отправлен последним сообщением.")
                continue

        print(f"\n--- [{i + 1}/{len(unread_targets)}] Диалог: {vt} | {co} (Непрочитано: {unread_badge}) ---")

        try:
            chat_el = page.query_selector(f'a[data-qa="{target_qa}"]')
            if not chat_el and chat_id:
                chat_el = page.query_selector(f'a[href*="{chat_id}"]')
            if not chat_el:
                continue

            try:
                dismiss_cookies_banner(page)
                try:
                    chat_el.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                chat_el.click(force=True, timeout=3000)
            except Exception as e_click:
                print(f"   ⚠️ Не удалось кликнуть диалог {co}: {e_click}")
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

            # Если ранее уже был отказ или забыто -> проверяем
            if curr_state.get("status") in ("rejected", "forgotten"):
                print(f"   ℹ️ [{co}] Ранее зафиксирован статус: {curr_state.get('status')}. Пропускаем.")
                continue

            # Цикл последовательной обработки вопросов диалога (анкета / бот до 4 шагов подряд)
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
                        print(f"   ℹ️ [{co}] Содержательных сообщений в переписке нет.")
                    break

                last_msg = substantive[-1]
                if last_msg["isOutgoing"]:
                    if dialog_step == 0:
                        print(f"   ✅ [{co}] Наш ответ/отклик уже отправлен последним сообщением.")
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            last_msg_snippet=last_msg.get("text", "")[:100],
                            last_msg_time=card_time or last_msg.get("timeStr")
                        )
                    break

                # Собираем текущий блок входящих сообщений и предшествующую историю переписки
                incoming_text, prior_chat_text = build_chat_context(substantive)
                incoming_hash = compute_message_hash(incoming_text)

                if incoming_hash == prev_turn_hash:
                    # Сообщение не изменилось после нашего ответа
                    break

                # Проверка хэша входящего сообщения: если уже анализировалось через LLM и база Q&A не менялась -> не тратим время
                qa_cfg = load_qa_answers()
                curr_qa_hash = get_qa_answers_hash()
                if dialog_step == 0 and curr_state.get("last_incoming_hash") == incoming_hash:
                    prev_status = curr_state.get("status")
                    if prev_status == "rejected":
                        print(f"   🚫 [Чат] Отказ ранее подтвержден нейросетью: {co}. Ответ не требуется.")
                        break
                    elif prev_status == "waiting" and curr_state.get("qa_hash") == curr_qa_hash:
                        print(f"   ℹ️ [Чат] Дежурное автоуведомление без вопросов ({co}) уже проверено нейросетью. Ответ не требуется.")
                        break
                    elif prev_status == "interview":
                        print(f"   📅 [Чат] Интервью уже зафиксировано ({co}). Ответ не требуется.")
                        break

                # Извлекаем готовые варианты ответов (кнопки), если они есть в чате
                chat_options = extract_chat_options(page)
                avail_options_texts = [opt["text"] for opt in chat_options]
                if avail_options_texts:
                    print(f"   🔘 Обнаружены готовые варианты ответов в чате ({len(avail_options_texts)}): {avail_options_texts}")

                step_suffix = f" (вопрос {dialog_step + 1})" if dialog_step > 0 else ""
                print(f"   📩 [{co} | {vt}]{step_suffix} Входящее сообщение: \"{incoming_text.replace(chr(10), ' ')[:140]}...\"")
                print("   🧠 Анализируем сообщение через нейросеть...")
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
                    available_options=avail_options_texts
                )

                if analysis.get("is_rejection"):
                    print(f"   🚫 [Чат] Нейросеть определила отказ: {co}. Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="rejected",
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=card_time,
                        notes="Отказ работодателя (LLM)"
                    )
                    if clean_vac_url:
                        hist_updated = False
                        for h in history:
                            if normalize_hh_url(h.get("url")) == clean_vac_url:
                                h["status"] = "ОТКАЗ_В_ЧАТЕ"
                                h["reason"] = f"Работодатель отклонил отклик в чате ({co})"
                                hist_updated = True
                        db.update_vacancy_status(
                            url=clean_vac_url,
                            status="ОТКАЗ_В_ЧАТЕ",
                            reason=f"Работодатель отклонил отклик в чате ({co})",
                            platform="HeadHunter",
                            company=co,
                            title=vt
                        )
                    break

                if (analysis.get("is_interview_or_meeting") or analysis.get("is_unknown_question")) and not analysis.get("needs_reply"):
                    q_sum = analysis.get("question_summary")
                    reason = q_sum if q_sum else ("Согласование интервью" if analysis.get("is_interview_or_meeting") else "Вопрос, требующий личного ответа кандидата")
                    save_to_interviews(co, vt, clean_vac_url, incoming_text, reason, chat_id=chat_id)
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="interview",
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=card_time,
                        notes=reason
                    )
                    break

                if analysis.get("is_canned_ack") and not analysis.get("has_question"):
                    print(f"   ℹ️ [Чат] Дежурное автоуведомление без вопросов ({co}). Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=card_time,
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes="Дежурное подтверждение отклика",
                        qa_hash=curr_qa_hash
                    )
                    break

                if analysis.get("needs_reply") and analysis.get("reply_text"):
                    action_type = analysis.get("action_type", "send_text")
                    selected_opt = analysis.get("selected_option")
                    reply_text = analysis["reply_text"].strip()
                    q_summary = analysis.get("question_summary") or "Вопрос рекрутера"

                    is_option_choice = (action_type == "click_option" and selected_opt) or (selected_opt in avail_options_texts)
                    chosen_val = selected_opt if is_option_choice else reply_text

                    print(f"   ❓ Вопрос работодателя: {q_summary}")
                    if is_option_choice:
                        print(f"   💡 Нейросеть выбрала вариант: \"{chosen_val}\" (из доступных: {avail_options_texts})")
                    else:
                        print(f"   💡 Сформулирован ответ: \"{reply_text}\"")

                    should_send, final_reply_text = confirm_or_edit_chat_reply(
                        reply_text=chosen_val,
                        question_summary=q_summary,
                        company=co,
                        timeout_sec=15.0,
                        action_type="click_option" if is_option_choice else "send_text",
                        available_options=avail_options_texts if is_option_choice else None
                    )
                    if not should_send:
                        print("   ⏭️ Отправка сообщения отменена пользователем.")
                        break

                    ok = False
                    msg_res = ""
                    if is_option_choice and (final_reply_text in avail_options_texts or any(opt.lower() == final_reply_text.lower() for opt in avail_options_texts)):
                        target_btn_text = next((opt for opt in avail_options_texts if opt.lower() == final_reply_text.lower()), final_reply_text)
                        print(f"   🔘 Нажимаем вариант ответа \"{target_btn_text}\" в чате...")
                        ok, msg_res = click_chat_option(page, target_btn_text)
                        if not ok:
                            print(f"   ⚠️ Не удалось нажать кнопку ({msg_res}), пробуем отправить текстом...")
                            ok, msg_res = send_chat_message(page, target_btn_text)
                    else:
                        ok, msg_res = send_chat_message(page, final_reply_text)

                    if ok:
                        answered_count += 1
                        msg_label = f"Выбран вариант: {final_reply_text}" if is_option_choice else f"Ответ отправлен: {final_reply_text[:60]}"
                        print(f"   ✉️ {msg_label}")
                        notify_user_macos("HH.ru ✉️ Ответ отправлен!", f"{co}: {final_reply_text[:60]}")
                        update_stream(action=f"Ответ отправлен: {co}", url=page.url, page=page)
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            status="waiting",
                            remind_count=0,
                            last_incoming_hash=incoming_hash,
                            last_incoming_text=incoming_text,
                            last_outgoing_text=final_reply_text,
                            last_msg_snippet=final_reply_text[:100],
                            last_msg_time=now.strftime("%H:%M"),
                            next_check_not_before=(now + timedelta(days=7)).isoformat(),
                            notes=f"Ответили на вопрос ({'вариант: ' + final_reply_text if is_option_choice else 'текст'}): {q_summary}",
                            qa_hash=curr_qa_hash
                        )
                        prev_turn_hash = incoming_hash
                        # Ждем реакцию чата/бота на отправленный ответ
                        try:
                            page.wait_for_timeout(2500)
                        except Exception:
                            pass
                        continue
                    else:
                        print(f"   ⚠️ Не удалось отправить ответ: {msg_res}")
                        break
                else:
                    print("   ℹ️ Вопросов работодателя не обнаружено, ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=card_time,
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes="Сообщение работодателя не требует ответа",
                        qa_hash=curr_qa_hash
                    )
                    break

        except Exception as e_single:
            print(f"   ⚠️ Ошибка диалога {co}: {e_single}")
            try:
                page = ensure_active_page(getattr(page, "context", None), page)
                if not page.is_closed() and "chat" not in page.url:
                    page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)
            except Exception:
                pass
            continue

    return answered_count, page


def process_reminders_phase(page, llm_client, model_name, resume_text, qa_cfg, candidate_cfg, history, history_map: Dict[str, Any], chat_states: Dict[str, Any], now: datetime) -> tuple[int, int, Any]:
    """
    ЭТАП 2: Напоминания об откликах за последние 3 недели (Follow-up):
    - Снимаем галочку 'Только непрочитанные', чтобы сканировать все отправленные отклики.
    - Проверяем переписки за последние 3 недели (<= 21 день).
    - Если неделя не прошла (< 7 дней): логируем и не анализируем до истечения 7 дней.
    - Если неделя прошла (>= 7 дней) и напоминание еще не отправлялось:
      формируем вежливое напоминание о резюме через LLM, отправляем, логируем и ждем неделю.
    - Если неделя после напоминания прошла (>= 7 дней) и ответа нет:
      помечаем как забытое (молчаливый отказ), больше никогда не возвращаемся.
    """
    print("\n" + "=" * 70)
    print("🔔 ЭТАП 2: НАПОМИНАНИЯ ОБ ОТКЛИКАХ ЗА ПОСЛЕДНИЕ 3 НЕДЕЛИ (FOLLOW-UP)")
    print("=" * 70)

    # 1. Отключаем фильтр 'Только непрочитанные', чтобы показать все диалоги
    print("📋 Переключаем фильтр на показ всех диалогов...")
    set_chats_unread_filter(page, enable=False)
    page.wait_for_timeout(2000)
    update_stream(action="Проверка истории переписок (все диалоги)", url=page.url, page=page)

    show_read_btn = page.query_selector('text=Показать прочитанные')
    if show_read_btn and show_read_btn.is_visible():
        try:
            show_read_btn.click()
            page.wait_for_timeout(1500)
        except Exception:
            pass

    # 2. Прокручиваем список диалогов для подгрузки переписок за 3 недели
    scroll_chat_list_to_load_more(page)

    all_targets = extract_chat_list_items(page)
    print(f"📋 Всего диалогов в списке для анализа истории: {len(all_targets)}")
    if not all_targets:
        print("✨ Диалогов в списке не обнаружено.")
        return 0, 0, page

    reminded_count = 0
    answered_count = 0
    three_weeks_ago = now - timedelta(days=21)

    for i, t in enumerate(all_targets):
        page = ensure_active_page(getattr(page, "context", None), page)
        try:
            if page.is_closed():
                print("⚠️ Сессия браузера закрыта. Прерываем.")
                break
        except Exception:
            break

        co = t["company"]
        vt = t["title"]
        target_qa = t["qa"]
        chat_id = t.get("chat_id")
        dt_label = t.get("date_str", "")
        card_snippet = t.get("last_msg_snippet", "")
        is_card_outgoing = t.get("is_outgoing", False)
        unread_count = t.get("unread", 0)

        # Быстрая проверка даты по лейблу в карточке
        card_dt = parse_hh_russian_date(dt_label, ref_date=now)
        if card_dt and card_dt < three_weeks_ago:
            # Старше 3 недель
            continue

        # ПРЕДВАРИТЕЛЬНАЯ ПРОВЕРКА СОСТОЯНИЯ ДО КЛИКА И АНАЛИЗА
        state_key, curr_state = find_chat_state(chat_states, qa=target_qa, chat_id=chat_id, company=co, title=vt)
        if curr_state:
            curr_status = curr_state.get("status")

            # 1. Отказ, забыто, архив или закрыто -> напоминания категорически не требуются!
            if curr_status in ("rejected", "forgotten", "archived", "closed"):
                if unread_count == 0:
                    print(f"   ℹ️ [{co} | {vt}] Ранее зафиксирован статус: {curr_status}. Пропускаем.")
                    continue

            # 2. Согласование интервью / встречи -> напоминания о резюме не требуются!
            if curr_status == "interview":
                if unread_count == 0:
                    print(f"   📅 [{co} | {vt}] Статус: интервью / согласование. Напоминание не требуется. Пропускаем.")
                    continue

            # 3. В ожидании ответа (waiting или reminded): проверяем, не рано ли напоминать
            if curr_status in ("waiting", "reminded"):
                next_check_str = curr_state.get("next_check_not_before")
                next_check_dt = parse_iso_date(next_check_str)
                qa_changed = (curr_state.get("qa_hash") != get_qa_answers_hash())
                if next_check_dt and now < next_check_dt:
                    same_snippet = (card_snippet and card_snippet == curr_state.get("last_msg_snippet"))
                    if unread_count == 0 and (is_card_outgoing or (not qa_changed and (same_snippet or "Отклик на" in card_snippet))):
                        action_dt = parse_iso_date(curr_state.get("applied_at")) or parse_iso_date(curr_state.get("last_checked_at")) or card_dt or now
                        days_elapsed = (now - action_dt).days
                        action_date_str = action_dt.strftime('%d.%m.%Y')
                        print(f"   {co}: отправлено {action_date_str} — напоминать рано")
                        continue

        # Если не отфильтровано до клика — открываем диалог для проверки
        try:
            chat_el = page.query_selector(f'a[data-qa="{target_qa}"]')
            if not chat_el and chat_id:
                chat_el = page.query_selector(f'a[href*="{chat_id}"]')
            if not chat_el:
                continue

            try:
                dismiss_cookies_banner(page)
                try:
                    chat_el.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                chat_el.click(force=True, timeout=3000)
            except Exception as e_click:
                print(f"   ⚠️ Не удалось кликнуть диалог {co}: {e_click}")
                continue

            try:
                page.wait_for_timeout(1400)
            except Exception:
                page = ensure_active_page(getattr(page, "context", None), page)

            scroll_conversation_down(page)
            try:
                page.wait_for_timeout(400)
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

            # Если ранее уже был отказ или забыто -> пропускаем
            if curr_state.get("status") in ("rejected", "forgotten", "archived", "closed"):
                print(f"   ℹ️ [{co}] Ранее зафиксирован статус: {curr_state.get('status')}. Пропускаем.")
                continue

            msgs = extract_chat_messages(page)
            substantive = [m for m in msgs if "присоединился к чату" not in m["text"] and "покинул чат" not in m["text"] and len(m["text"]) > 2]
            if not substantive:
                continue

            last_msg = substantive[-1]

            # Если последнее сообщение от работодателя
            if not last_msg["isOutgoing"]:
                incoming_text, prior_chat_text = build_chat_context(substantive)
                incoming_hash = compute_message_hash(incoming_text)

                # Проверка хэша: если это входящее сообщение уже анализировалось моделью и Q&A не менялся
                qa_cfg = load_qa_answers()
                curr_qa_hash = get_qa_answers_hash()
                if curr_state.get("last_incoming_hash") == incoming_hash:
                    prev_status = curr_state.get("status")
                    if prev_status == "rejected":
                        print(f"   🚫 [Чат] Нейросеть ранее определила отказ: {co}. Ответ не требуется.")
                        continue
                    elif prev_status == "waiting" and curr_state.get("qa_hash") == curr_qa_hash:
                        print(f"   ℹ️ [Чат] Дежурное автоуведомление без вопросов ({co}) уже проверено нейросетью. Ответ не требуется.")
                        continue
                    elif prev_status == "interview":
                        print(f"   📅 [Чат] Интервью уже зафиксировано: {co}. Ответ не требуется.")
                        continue

                # Извлекаем готовые варианты ответов (кнопки), если они есть в чате
                chat_options = extract_chat_options(page)
                avail_options_texts = [opt["text"] for opt in chat_options]
                if avail_options_texts:
                    print(f"   🔘 Обнаружены готовые варианты ответов в чате ({len(avail_options_texts)}): {avail_options_texts}")

                print(f"   📩 [{co} | {vt}] Входящее сообщение в истории: \"{incoming_text.replace(chr(10), ' ')[:140]}...\"")
                print("   🧠 Анализируем сообщение через нейросеть...")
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
                    available_options=avail_options_texts
                )

                if analysis.get("is_rejection"):
                    print(f"   🚫 [Чат] Нейросеть определила отказ: {co}. Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="rejected",
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=dt_label,
                        notes="Отказ работодателя (LLM)"
                    )
                    if clean_vac_url:
                        db.update_vacancy_status(
                            url=clean_vac_url,
                            status="ОТКАЗ_В_ЧАТЕ",
                            reason=f"Работодатель отклонил отклик в чате ({co})",
                            platform="HeadHunter",
                            company=co,
                            title=vt
                        )
                    continue

                if (analysis.get("is_interview_or_meeting") or analysis.get("is_unknown_question")) and not analysis.get("needs_reply"):
                    q_sum = analysis.get("question_summary")
                    reason = q_sum if q_sum else ("Согласование интервью" if analysis.get("is_interview_or_meeting") else "Вопрос, требующий личного ответа кандидата")
                    save_to_interviews(co, vt, clean_vac_url, incoming_text, reason, chat_id=chat_id)
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="interview",
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=dt_label,
                        notes=reason
                    )
                    continue

                if analysis.get("is_canned_ack") and not analysis.get("has_question"):
                    print(f"   ℹ️ [Чат] Дежурное автоуведомление без вопросов ({co}). Ответ не требуется.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="waiting",
                        remind_count=0,
                        last_incoming_hash=incoming_hash,
                        last_incoming_text=incoming_text,
                        last_msg_snippet=card_snippet,
                        last_msg_time=dt_label,
                        next_check_not_before=(now + timedelta(days=7)).isoformat(),
                        notes="Дежурное подтверждение отклика",
                        qa_hash=curr_qa_hash
                    )
                    continue

                if analysis.get("needs_reply") and analysis.get("reply_text"):
                    action_type = analysis.get("action_type", "send_text")
                    selected_opt = analysis.get("selected_option")
                    reply_text = analysis["reply_text"].strip()
                    q_summary = analysis.get("question_summary") or "Вопрос рекрутера"

                    is_option_choice = (action_type == "click_option" and selected_opt) or (selected_opt in avail_options_texts)
                    chosen_val = selected_opt if is_option_choice else reply_text

                    print(f"   ❓ Вопрос работодателя: {q_summary}")
                    if is_option_choice:
                        print(f"   💡 Нейросеть выбрала вариант: \"{chosen_val}\" (из доступных: {avail_options_texts})")
                    else:
                        print(f"   💡 Сформулирован ответ: \"{reply_text}\"")

                    should_send, final_reply_text = confirm_or_edit_chat_reply(
                        reply_text=chosen_val,
                        question_summary=q_summary,
                        company=co,
                        timeout_sec=15.0,
                        action_type="click_option" if is_option_choice else "send_text",
                        available_options=avail_options_texts if is_option_choice else None
                    )
                    if not should_send:
                        print("   ⏭️ Отправка сообщения отменена пользователем.")
                        continue

                    ok = False
                    msg_res = ""
                    if is_option_choice and (final_reply_text in avail_options_texts or any(opt.lower() == final_reply_text.lower() for opt in avail_options_texts)):
                        target_btn_text = next((opt for opt in avail_options_texts if opt.lower() == final_reply_text.lower()), final_reply_text)
                        print(f"   🔘 Нажимаем вариант ответа \"{target_btn_text}\" в чате...")
                        ok, msg_res = click_chat_option(page, target_btn_text)
                        if not ok:
                            print(f"   ⚠️ Не удалось нажать кнопку ({msg_res}), пробуем отправить текстом...")
                            ok, msg_res = send_chat_message(page, target_btn_text)
                    else:
                        ok, msg_res = send_chat_message(page, final_reply_text)

                    if ok:
                        answered_count += 1
                        msg_label = f"Выбран вариант: {final_reply_text}" if is_option_choice else f"Ответ отправлен: {final_reply_text[:60]}"
                        print(f"   ✉️ {msg_label}")
                        notify_user_macos("HH.ru ✉️ Ответ отправлен!", f"{co}: {final_reply_text[:60]}")
                        save_or_update_chat_state(
                            chat_states, final_key,
                            url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                            status="waiting",
                            remind_count=0,
                            last_incoming_hash=incoming_hash,
                            last_incoming_text=incoming_text,
                            last_outgoing_text=final_reply_text,
                            last_msg_snippet=final_reply_text[:100],
                            last_msg_time=now.strftime("%H:%M"),
                            next_check_not_before=(now + timedelta(days=7)).isoformat(),
                            notes=f"Ответили на вопрос ({'вариант: ' + final_reply_text if is_option_choice else 'текст'}): {q_summary}",
                            qa_hash=curr_qa_hash
                        )
                    else:
                        print(f"   ⚠️ Не удалось отправить ответ: {msg_res}")
                    continue

                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="waiting",
                    remind_count=0,
                    last_incoming_hash=incoming_hash,
                    last_incoming_text=incoming_text,
                    last_msg_snippet=card_snippet,
                    last_msg_time=dt_label,
                    next_check_not_before=(now + timedelta(days=7)).isoformat(),
                    notes="Сообщение работодателя не требует ответа",
                    qa_hash=curr_qa_hash
                )
                continue

            # Последнее сообщение НАШЕ (отклик или наш предыдущий ответ). Работодатель пока не ответил.
            # Определяем дату отправки отклика / крайнего сообщения
            msg_dt = parse_hh_russian_date(last_msg.get("dateStr"), ref_date=now)
            hist_item = history_map.get(clean_vac_url) if clean_vac_url else None
            hist_dt = parse_iso_date(hist_item.get("applied_at")) if hist_item else None
            state_dt = parse_iso_date(curr_state.get("applied_at"))

            action_dt = msg_dt or hist_dt or state_dt or card_dt or now
            days_elapsed = (now - action_dt).days

            # Проверка лимита в 3 недели (21 день)
            if days_elapsed > 21:
                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="archived",
                    applied_at=action_dt.isoformat(),
                    last_msg_snippet=last_msg.get("text", "")[:100],
                    last_msg_time=dt_label,
                    notes=f"Переписка старше 3 недель ({days_elapsed} дн.)"
                )
                continue

            remind_count = curr_state.get("remind_count", 0)

            # ВАРИАНТ 1: Неделя еще НЕ прошла (< 7 дней)
            if days_elapsed < 7:
                next_date = action_dt + timedelta(days=7)
                action_date_str = action_dt.strftime('%d.%m.%Y')
                print(f"   {co}: отправлено {action_date_str} — напоминать рано")
                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    status="waiting",
                    remind_count=remind_count,
                    applied_at=action_dt.isoformat(),
                    next_check_not_before=next_date.isoformat(),
                    last_msg_snippet=last_msg.get("text", "")[:100],
                    last_msg_time=dt_label,
                    notes=f"Отклик {days_elapsed} дн. назад (< 7 дн.), ждем неделю"
                )
                continue

            # ВАРИАНТ 2: Прошла неделя (>= 7 дней) и напоминание еще НЕ отправлялось
            if remind_count == 0:
                print(f"\n   🔔 [{co} | {vt}] С момента отклика прошло {days_elapsed} дн. (>= 7 дн.). Проверяем возможность отправки напоминания...")
                ta = page.query_selector('textarea[data-qa="text-input"], [data-qa="chatik-message-input"] textarea, textarea')
                is_disabled = False
                if ta:
                    try:
                        is_disabled = ta.get_attribute("disabled") is not None
                    except Exception:
                        is_disabled = False

                if not ta or not ta.is_visible() or is_disabled:
                    print(f"   ⚠️ [{co}] Поле ввода сообщения в чате заблокировано работодателем.")
                    save_or_update_chat_state(
                        chat_states, final_key,
                        url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                        status="closed",
                        last_msg_snippet=last_msg.get("text", "")[:100],
                        last_msg_time=dt_label,
                        notes="Поле ввода заблокировано работодателем"
                    )
                    continue

                # Формируем корректное напоминание о резюме
                remind_text = generate_followup_reminder(
                    client=llm_client,
                    model_name=model_name,
                    vacancy_title=vt,
                    company=co,
                    days_elapsed=days_elapsed
                )
                print(f"   💡 Сформировано напоминание: \"{remind_text}\"")

                update_stream(action=f"Отправка follow-up напоминания: {co}", url=page.url, page=page)
                ok, send_res = send_chat_message(page, remind_text)
                if ok:
                    reminded_count += 1
                    next_week = now + timedelta(days=7)
                    print(f"   ✉️ Напоминание успешно отправлено работодателю {co}!")
                    notify_user_macos("HH.ru 🔔 Напоминание отправлено!", f"{co}: {remind_text[:60]}")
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
                        last_msg_time=now.strftime("%H:%M"),
                        next_check_not_before=next_week.isoformat(),
                        notes=f"Отправлено напоминание о резюме (прошло {days_elapsed} дн.)"
                    )
                else:
                    print(f"   ⚠️ Ошибка отправки напоминания: {send_res}")
                continue

            # ВАРИАНТ 3: Напоминание УЖЕ было отправлено ранее (remind_count >= 1)
            reminded_at_dt = parse_iso_date(curr_state.get("reminded_at")) or action_dt
            days_since_remind = (now - reminded_at_dt).days

            if days_since_remind < 7:
                next_date = reminded_at_dt + timedelta(days=7)
                print(f"   ⏳ [{co} | {vt}] Напоминание уже отправлено {days_since_remind} дн. назад (< 7 дн.). Ждем ответа до {next_date.strftime('%d.%m.%Y')}.")
                save_or_update_chat_state(
                    chat_states, final_key,
                    url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                    next_check_not_before=next_date.isoformat()
                )
                continue

            # Прошла неделя после напоминания, и работодатель так и не ответил -> ПОМЕЧАЕМ КАК ЗАБЫТОЕ (МОЛЧАЛИВЫЙ ОТКАЗ)
            print(f"   🚫 [{co} | {vt}] После отправки напоминания прошло {days_since_remind} дн. (>= 7 дн.) без ответа.")
            print(f"      Помечаем как забытое (молчаливый отказ), больше не возвращаемся!")
            save_or_update_chat_state(
                chat_states, final_key,
                url=clean_vac_url, qa=target_qa, chat_id=chat_id, company=co, title=vt,
                status="forgotten",
                remind_count=remind_count,
                applied_at=action_dt.isoformat(),
                reminded_at=reminded_at_dt.isoformat(),
                closed_at=now.isoformat(),
                notes=f"Молчаливый отказ: нет ответа {days_since_remind} дн. после напоминания"
            )

            # Фиксируем в SQLite молчаливый отказ
            if clean_vac_url:
                db.update_vacancy_status(
                    url=clean_vac_url,
                    status="МОЛЧАЛИВЫЙ_ОТКАЗ",
                    reason=f"Работодатель ({co}) не ответил на напоминание о резюме в течение недели",
                    company=co
                )

        except Exception as e_proc:
            print(f"   ⚠️ Ошибка обработки напоминания {co}: {e_proc}")
            try:
                page = ensure_active_page(getattr(page, "context", None), page)
                if not page.is_closed() and "chat" not in page.url:
                    page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)
            except Exception:
                pass
            continue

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
    print("📬 ЗАПУСК КОМПЛЕКСНОЙ ОБРАБОТКИ ЧАТОВ HH.RU (НЕПРОЧИТАННЫЕ + FOLLOW-UP НАПОМИНАНИЯ)")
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
        print("🌐 Открываем раздел чатов: https://hh.ru/chat...")
        update_stream(action="Открытие раздела чатов hh.ru", url="https://hh.ru/chat", page=page)
        page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        update_stream(action="Раздел чатов hh.ru загружен", url=page.url, page=page)
        check_and_solve_captcha(page, "Открытие чата")
    except Exception as e_nav:
        print(f"⚠️ Ошибка перехода к чатам hh.ru: {e_nav}")
        page = ensure_active_page(getattr(page, "context", None), page)

    # ЭТАП 1: Непрочитанные диалоги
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
        print(f"⚠️ Ошибка в этапе 1 (непрочитанные диалоги): {e_phase1}")
        page = ensure_active_page(getattr(page, "context", None), page)

    # ЭТАП 2: Напоминания об откликах за последние 3 недели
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
        print(f"⚠️ Ошибка в этапе 2 (напоминания follow-up): {e_phase2}")
        page = ensure_active_page(getattr(page, "context", None), page)

    # 3. Проверяем раздел negotiations для сброса бейджей отказов
    try:
        page = ensure_active_page(getattr(page, "context", None), page)
        if not page.is_closed():
            print("\n🔍 Проверяем раздел откликов на наличие системных отказов...")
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
        print(f"ℹ️ Пропуск сброса бейджей negotiations: {e_neg}")

    print("\n" + "=" * 70)
    print("🎉 ОБРАБОТКА ЧАТОВ И НАПОМИНАНИЙ HH.RU ПОЛНОСТЬЮ ЗАВЕРШЕНА!")
    print(f"   • Отправлено ответов на вопросы: {answered_count}")
    print(f"   • Отправлено напоминаний о резюме: {reminded_count}")
    print(f"   • Всего чатов на контроле: {len(chat_states)}")
    print("=" * 70 + "\n")
