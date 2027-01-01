

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import sys
import re
import json
import time
import argparse
import subprocess
from datetime import datetime
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from core.llm import get_llm_client, analyze_recruiter_chat_history, ensure_vacancy_in_cover_letter
from core.browser_streamer import update_stream, get_active_streamer, BrowserStreamer
from core.browser_resilience import is_renderer_crash_error
from auth.auth_verifier import launch_auth_browser
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
TG_USER_DATA_DIR = os.path.abspath("./telegram_browser_data")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def cleanup_stale_singleton_lock(user_data_dir: str):
    """Удаляет устаревший замок SingletonLock, если процесс Chromium уже завершился."""
    lock_path = os.path.join(user_data_dir, "SingletonLock")
    if os.path.islink(lock_path) or os.path.exists(lock_path):
        try:
            target = os.readlink(lock_path) if os.path.islink(lock_path) else ""
            parts = target.split("-")
            if parts and parts[-1].isdigit():
                pid = int(parts[-1])
                try:
                    os.kill(pid, 0)
                except OSError:
                    os.unlink(lock_path)
                    print(f"Удален устаревший замок сессии {lock_path} (PID {pid} мертв)")
        except Exception:
            pass

TG_ROOT_URL = "https://web.telegram.org/k/"

def page_renderer_is_crashed(page) -> bool:
    """Проверяет, жив ли рендерер Chromium-вкладки (краш рендерера обычно = OOM вкладки).
    На мёртвой странице любой evaluate падает с 'Target crashed' (ошибка пробрасывается
    патчем core.browser_resilience намеренно — иначе краш не чем и распознать)."""
    if page is None:
        return True
    try:
        page.evaluate("() => 1")
        return False
    except Exception as e:
        return is_renderer_crash_error(e)

def recover_page_after_renderer_crash(context, page, target_url: str = TG_ROOT_URL, streamer=None):
    """Восстанавливает страницу Telegram Web после падения рендерера.
    Экспериментально проверено: на крашнувшей вкладке goto/reload тоже падают ('Page crashed'),
    единственный способ — новая вкладка в том же браузер-контексте (сессия сохраняется).
    Возвращает живую страницу или None, если восстановление не удалось."""
    new_page = None
    try:
        try:
            setattr(context, "_recovering_page", True)
        except Exception:
            pass
        new_page = context.new_page()
        try:
            setattr(new_page, "_is_intentional", True)
        except Exception:
            pass
        try:
            Stealth(iframe_content_window=False).apply_stealth_sync(new_page)
        except Exception:
            pass
        new_page.goto(target_url, wait_until="domcontentloaded", timeout=40000)
        print(f"[Telegram Web] Рендерер упал — страница восстановлена новой вкладкой ({target_url}).")
    except Exception as e:
        print(f"[Telegram Web] Не удалось восстановить страницу после краша рендерера: {e}")
        if new_page is not None:
            try:
                new_page.close()
            except Exception:
                pass
        return None
    finally:
        try:
            setattr(context, "_recovering_page", False)
        except Exception:
            pass
    try:
        if page is not None:
            page.close()
    except Exception:
        pass
    if streamer is not None:
        try:
            streamer.attach(new_page, context)
            streamer.update(action="Telegram Web: страница восстановлена после краша рендерера", url=target_url)
        except Exception:
            pass
    return new_page

def extract_tg_username(contact_str: str) -> str:
    """Извлекает чистый юзернейм или короткую ссылку из строки контакта."""
    contact = contact_str.strip()
    m_url = re.search(r'(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([^?\s#]+)', contact, re.IGNORECASE)
    if m_url:
        raw_path = m_url.group(1).strip("/")
        if not raw_path or "/" in raw_path or raw_path.startswith("+") or raw_path.lower().startswith("joinchat"):
            return ""
        cand = raw_path.lstrip("@")
        return cand if re.match(r'^[a-zA-Z0-9_]{4,32}$', cand) else ""
    
    m_tg = re.search(r'tg://resolve\?domain=([a-zA-Z0-9_]+)', contact, re.IGNORECASE)
    if m_tg:
        return m_tg.group(1)

    m_prefix = re.search(r'(?:telegram|tg)\s*:\s*@?([a-zA-Z0-9_]+)', contact, re.IGNORECASE)
    if m_prefix:
        return m_prefix.group(1)

    clean = contact.replace("@", "").split("?")[0].strip()
    if "/" in clean:
        return ""
    if re.match(r'^[a-zA-Z0-9_]{4,32}$', clean):
        return clean

    return ""


def _normalize_private_peer_digits(raw_digits: str, allow_bot_prefix: bool = False) -> str:
    """Нормализует числовой ID приватного канала/супергруппы для Telegram Web K.

    В Bot API / Web A каналы часто имеют префикс -100 перед 10-значным ID (итого >= 12 цифр),
    тогда как Telegram Web K использует сырой отрицательный ID без -100 (например #-1511126068).
    """
    digits = re.sub(r"\D", "", raw_digits or "")
    if len(digits) < 5:
        return ""
    if allow_bot_prefix and len(digits) >= 12 and digits.startswith("100"):
        return digits[3:]
    return digits


def parse_telegram_channel_target(raw: str) -> dict:
    """Универсальный парсер ссылок, адресов и ID Telegram каналов и групп.

    Поддерживает публичные @username, t.me/s/..., инвайты t.me/+..., joinchat,
    приватные каналы/группы t.me/c/<id>(/<msg_id>), web.telegram.org/k/#-<id> и -<id>.
    """
    s = (raw or "").strip().strip("\"' ")
    if not s:
        return {}

    target = ""
    display_name = ""
    kind = ""
    private_id = ""
    peer_id = ""
    web_hash = ""
    post_url_prefix = ""
    message_id = ""

    def _make_private(pid: str, msg_id: str = "") -> dict:
        t = f"c_{pid}"
        return {
            "id": f"tg_{t}",
            "substage_id": t,
            "name": f"Канал/группа (t.me/c/{pid})",
            "channel_target": t,
            "target": t,
            "kind": "private",
            "private_id": pid,
            "peer_id": f"-{pid}",
            "web_hash": f"#-{pid}",
            "post_url_prefix": f"https://t.me/c/{pid}",
            "message_id": msg_id,
        }

    inv_m = re.search(
        r'(?:t\.me/(?:\+|joinchat/)|telegram\.me/(?:\+|joinchat/)|web\.telegram\.org/[ka]/#\+)([a-zA-Z0-9_\-]+)',
        s,
        re.IGNORECASE,
    )
    if inv_m:
        h = inv_m.group(1)
        target = f"+{h}"
        kind = "invite"
        web_hash = f"#+{h}"
        display_name = f"Группа (+{h[:6]}...)"
    elif s.startswith("+"):
        h = s.lstrip("+").strip()
        if h:
            target = f"+{h}"
            kind = "invite"
            web_hash = f"#+{h}"
            display_name = f"Группа (+{h[:6]}...)"
    else:
        priv_c_m = re.search(
            r'(?:^|(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/)c/(\d{5,})(?:/(\d+))?(?:[?#\s/]|$)',
            s,
            re.IGNORECASE,
        )
        if priv_c_m:
            pid = _normalize_private_peer_digits(priv_c_m.group(1), allow_bot_prefix=False)
            if pid:
                return _make_private(pid, priv_c_m.group(2) or "")

        canon_c_m = re.match(r'^@?c_(\d{5,})$', s, re.IGNORECASE)
        if canon_c_m:
            pid = _normalize_private_peer_digits(canon_c_m.group(1), allow_bot_prefix=False)
            if pid:
                return _make_private(pid)

        web_priv_m = re.search(r'web\.telegram\.org/([ka])/#-(\d{5,})', s, re.IGNORECASE)
        if web_priv_m:
            pid = _normalize_private_peer_digits(web_priv_m.group(2), allow_bot_prefix=True)
            if pid:
                return _make_private(pid)

        raw_priv_m = re.match(r'^#?-(\d{5,})$', s)
        if raw_priv_m:
            pid = _normalize_private_peer_digits(raw_priv_m.group(1), allow_bot_prefix=True)
            if pid:
                return _make_private(pid)

        if "web.telegram.org" in s.lower() and "#@" in s:
            u_m = re.search(r'#@([a-zA-Z0-9_]+)', s)
            if u_m:
                target = u_m.group(1)
        elif "tgaddr=" in s:
            import urllib.parse
            parsed_url = urllib.parse.urlparse(s)
            qs = urllib.parse.parse_qs(parsed_url.fragment or parsed_url.query)
            tgaddr = qs.get("tgaddr", [""])[0]
            unquoted = urllib.parse.unquote(tgaddr)
            d_m = re.search(r'domain=([a-zA-Z0-9_]+)', unquoted)
            if d_m:
                target = d_m.group(1)
        elif re.search(r'(?:t\.me|telegram\.me)/', s, re.IGNORECASE):
            clean = re.sub(r'^https?://(?:www\.)?(?:t\.me|telegram\.me)/', '', s, flags=re.IGNORECASE)
            parts = [p for p in clean.split("?")[0].split("#")[0].split("/") if p]
            if parts and parts[0].lower() == "s" and len(parts) >= 2:
                cand = parts[1].strip().lstrip("@")
            elif parts:
                cand = parts[0].strip().lstrip("@")
            else:
                cand = ""
            cand = re.sub(r'[^a-zA-Z0-9_]', '', cand)
            if cand:
                target = cand
        else:
            clean = s.lstrip("@").strip()
            if "/" in clean:
                clean = clean.split("?")[0].split("/")[0].strip()
            clean = re.sub(r'[^a-zA-Z0-9_]', '', clean)
            if clean:
                target = clean

        if target:
            kind = "public"
            web_hash = f"#@{target}"
            post_url_prefix = f"https://t.me/{target}"
            display_name = f"@{target}"

    if not target:
        return {}

    sub_id = f"tg_{target.lstrip('+').lower()}"
    return {
        "id": sub_id,
        "substage_id": target,
        "name": display_name,
        "channel_target": target,
        "target": target,
        "kind": kind,
        "private_id": private_id,
        "peer_id": peer_id,
        "web_hash": web_hash,
        "post_url_prefix": post_url_prefix,
        "message_id": message_id,
    }

def _get_active_chat_js() -> str:
    """Возвращает JS-выражение для получения активного контейнера чата в Telegram Web K."""
    return "(document.querySelector('.chat.active') || document.querySelector('.chat'))"

TG_MID_OFFSET = 4294967296


def _compute_real_tg_msg_id(mid: str) -> int:
    """Конвертирует Telegram Web K data-mid в реальный server message_id."""
    if not mid or not str(mid).lstrip("-").isdigit():
        return 0
    val = int(mid)
    if val <= 0:
        return 0
    if val > TG_MID_OFFSET:
        return val - TG_MID_OFFSET
    return val


def _format_tg_bubble_date(post: dict) -> str:
    """Формирует читаемую строку даты и времени для сообщения Telegram Web K."""
    ts = post.get("timestamp")
    if ts and str(ts).replace(".", "", 1).isdigit():
        try:
            ts_f = float(ts)
            if ts_f > 1e11:
                ts_f /= 1000.0
            return datetime.fromtimestamp(ts_f).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    parts = [p for p in (post.get("time_title") or "", post.get("group_date") or "", post.get("time_text") or "") if p]
    return " | ".join(dict.fromkeys(parts)) if parts else ""


def extract_telegram_chat_messages(page, max_messages: int = 50) -> list[dict]:
    """
    Извлекает структурированный список сообщений из активного чата/группы Telegram Web K
    с автором, флагом исходящего сообщения (is_out), цитатами/ответами (reply_to_*), датой и data-mid.
    """
    try:
        limit_val = max(1, int(max_messages or 50))
        js_code = """() => {
            const chat = document.querySelector('.chat.active') || document.querySelector('.chat.can-click-date') || document.querySelector('.chat');
            if (!chat) return [];
            const bubbles = chat.querySelectorAll('.bubble');
            let currentDateHeader = '';
            let lastInSender = '';
            const outMids = new Set();
            const outTexts = new Set();
            const res = [];

            for (let b of bubbles) {
                if (b.classList.contains('service')) {
                    if (b.classList.contains('is-date') || b.querySelector('.service-msg')) {
                        const dTxt = (b.innerText || '').trim();
                        if (dTxt) currentDateHeader = dTxt;
                    }
                    lastInSender = '';
                    continue;
                }

                const mid = (b.getAttribute('data-mid') || '').trim();
                if (mid && /^-?\\d+$/.test(mid) && parseInt(mid, 10) <= 0) continue;

                const isOut = b.classList.contains('is-out');

                let sender = '';
                if (!isOut) {
                    const senderEl = b.querySelector('.name .peer-title, .bubble-title .peer-title, .peer-title');
                    if (senderEl) {
                        sender = (senderEl.innerText || '').trim();
                        if (sender) lastInSender = sender;
                    } else if (!b.classList.contains('is-group-first') && lastInSender) {
                        sender = lastInSender;
                    }
                } else {
                    lastInSender = '';
                }

                let replyToAuthor = '';
                let replyToText = '';
                let replyToMid = '';
                const replyEl = b.querySelector('.reply');
                if (replyEl) {
                    const rTitle = replyEl.querySelector('.reply-title, .peer-title');
                    const rSub = replyEl.querySelector('.reply-subtitle');
                    replyToAuthor = rTitle ? (rTitle.innerText || '').trim() : '';
                    replyToText = rSub ? (rSub.innerText || '').trim() : '';
                    replyToMid = (replyEl.getAttribute('data-mid') || replyEl.getAttribute('data-reply-to-mid') || '').trim();
                }

                const textEl = b.querySelector('.message, .text-content, .bubble-content');
                let text = '';
                if (textEl) {
                    const clone = textEl.cloneNode(true);
                    clone.querySelectorAll('.time, .message-time, .bubble-time, .reactions, .replies, .reply-markup, .reply, .name, .bubble-title').forEach(n => n.remove());
                    text = (clone.innerText || '').trim();
                }

                const docEl = b.querySelector('.document-name, .document-filename, .attachment .document');
                const docName = docEl ? (docEl.innerText || '').replace(/\\s+/g, ' ').trim() : '';
                if (docName && !text.includes(docName)) {
                    text = text ? `${text} [Файл: ${docName}]` : `[Файл: ${docName}]`;
                } else if (!text && b.querySelector('.media-photo, .media-video, .audio')) {
                    text = '[Медиа-вложение]';
                }

                if (!text && !replyToText) continue;

                const timeEl = b.querySelector('.time, .message-time, .bubble-time');
                let timeText = '';
                let timeTitle = '';
                if (timeEl) {
                    timeTitle = (timeEl.getAttribute('title') || '').trim();
                    const tInner = timeEl.querySelector('.time-inner') || timeEl;
                    const tClone = tInner.cloneNode(true);
                    tClone.querySelectorAll('.post-views, .views, .tgico').forEach(n => n.remove());
                    timeText = (tClone.innerText || '').trim();
                }

                const ts = b.getAttribute('data-timestamp') || b.getAttribute('data-time') || '';

                if (isOut) {
                    if (mid) outMids.add(mid);
                    if (text) outTexts.add(text.toLowerCase());
                }

                const replyToMe = Boolean(
                    !isOut && replyEl && (
                        (replyToMid && outMids.has(replyToMid)) ||
                        (replyToText && outTexts.has(replyToText.toLowerCase()))
                    )
                );

                res.push({
                    mid: mid,
                    is_out: isOut,
                    sender: sender,
                    text: text,
                    reply_to_author: replyToAuthor,
                    reply_to_text: replyToText,
                    reply_to_mid: replyToMid,
                    reply_to_me: replyToMe,
                    time_text: timeText,
                    time_title: timeTitle,
                    group_date: currentDateHeader,
                    timestamp: ts
                });
            }
            return res.slice(-__MAX_MESSAGES__);
        }""".replace("__MAX_MESSAGES__", str(limit_val))
        raw_msgs = page.evaluate(js_code)

        for msg in (raw_msgs or []):
            is_out_val = bool(msg.get("is_out") if "is_out" in msg else msg.get("isOut"))
            msg["is_out"] = is_out_val
            msg["isOut"] = is_out_val
            msg["real_msg_id"] = _compute_real_tg_msg_id(msg.get("mid", ""))
            msg["date_label"] = _format_tg_bubble_date(msg)
        return raw_msgs or []
    except Exception as e:
        print(f"Не удалось извлечь сообщения чата Telegram: {e}")
        return []


def extract_chat_history(page) -> str:
    """Извлекает существующую историю сообщений с датами и вложениями из активного диалога Telegram Web."""
    raw_msgs = extract_telegram_chat_messages(page, max_messages=25)
    if not raw_msgs:
        return ""
    lines = []
    for m in raw_msgs:
        sender = "Соискатель (Вы)" if m.get("is_out") else (m.get("sender") or "Рекрутер")
        date_label = m.get("date_label") or _format_tg_bubble_date(m)
        reply_prefix = ""
        if m.get("reply_to_text"):
            r_who = "ваше сообщение" if m.get("reply_to_me") else (m.get("reply_to_author") or "сообщение")
            reply_prefix = f"[в ответ на {r_who}: «{m['reply_to_text'][:120]}»] "
        lines.append(f"[{sender} | {date_label}]: {reply_prefix}{m.get('text', '')}")
    return "\n".join(lines)

def load_telegram_contacts_cache() -> dict:
    """Загружает кеш контактов Telegram напрямую из SQLite."""
    try:
        return db.get_telegram_contacts()
    except Exception as e:
        print(f"Ошибка чтения telegram_contacts из SQLite: {e}")
        return {}

def update_telegram_contacts_cache(username: str, status: str, reason: str):
    """Обновляет запись о контакте Telegram в базе SQLite."""
    try:
        clean = (username or "").lower().lstrip("@").strip()
        if not clean:
            return
        db.save_telegram_contact(clean, status, reason)
    except Exception as e:
        print(f"Не удалось обновить telegram_contacts в SQLite: {e}")

def detect_telegram_chat_peer_type(page) -> tuple[str, str]:
    """
    Определяет тип открытого чата в Telegram Web K:
    - 'channel': публичный/приватный канал (кнопки Subscribe/Mute, peer_id < 0, "subscribers", .channel-post)
    - 'bot': бот (кнопка Start/Restart, subtitle "bot")
    - 'group': группа/супергруппа (кнопка Join, "members/участников", peer_id < 0 с полем ввода)
    - 'restricted': отправка сообщений запрещена или поле ввода недоступно для редактирования
    - 'user': личный контакт человека-рекрутера с активным полем ввода
    - 'unknown': не удалось определить
    """
    try:
        data = page.evaluate("""() => {
            const isVisible = (el) => {
                if (!el || el.offsetParent === null) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                if (parseFloat(st.opacity || '1') <= 0.05) return false;
                return true;
            };

            const chatEl = document.querySelector('.chat.active') || document.querySelector('.chat.can-click-date') || document.querySelector('.chat');
            const res = {
                hasActiveChat: Boolean(chatEl),
                peerId: '',
                subtitle: '',
                title: '',
                buttons: [],
                controlText: '',
                hasVisibleControl: false,
                isCenteringToControl: false,
                isBroadcast: false,
                hasEditableInput: false
            };
            if (!chatEl) return res;

            const peerAttrEl = chatEl.hasAttribute('data-peer-id')
                ? chatEl
                : chatEl.querySelector('.chat-info .peer-title[data-peer-id], .chat-info [data-peer-id], .peer-title[data-peer-id]');
            if (peerAttrEl) {
                res.peerId = peerAttrEl.getAttribute('data-peer-id') || '';
            }

            const titleEl = chatEl.querySelector('.chat-info .peer-title');
            if (titleEl) {
                res.title = titleEl.innerText.trim();
            }

            const subEl = chatEl.querySelector('.chat-info .bottom .info, .chat-info .info, .chat-info .chat-subtitle, .peer-title-subtitle, .user-status');
            if (subEl) {
                res.subtitle = subEl.innerText.trim().toLowerCase();
            }

            res.isCenteringToControl = Boolean(chatEl.querySelector('.rows-wrapper-wrapper.is-centering-to-control'));
            res.isBroadcast = Boolean(chatEl.querySelector('.bubble.channel-post, .bubbles-go-down.is-broadcast'));

            const controlPlates = chatEl.querySelectorAll('.bottom-fixed-plate, .chat-input-control');
            for (const plate of controlPlates) {
                if (!isVisible(plate)) continue;
                res.hasVisibleControl = true;
                const pt = (plate.innerText || '').trim().toLowerCase();
                if (pt) {
                    res.controlText = res.controlText ? (res.controlText + ' | ' + pt) : pt;
                }
                const btns = plate.querySelectorAll('button, .chat-input-control-button, .chat-input-plate-button');
                for (const b of btns) {
                    if (!isVisible(b) || b.classList.contains('hide')) continue;
                    const txt = (b.innerText || '').trim().toLowerCase();
                    if (txt) res.buttons.push(txt);
                }
            }

            const inpCandidates = chatEl.querySelectorAll('.input-message-input, div[contenteditable="true"], div.editable-message-text');
            for (const inp of inpCandidates) {
                const st = window.getComputedStyle(inp);
                const ceAttr = inp.getAttribute('contenteditable');
                if (
                    isVisible(inp) &&
                    inp.isContentEditable === true &&
                    ceAttr !== 'false' &&
                    st.pointerEvents !== 'none' &&
                    !res.isCenteringToControl &&
                    !res.hasVisibleControl
                ) {
                    res.hasEditableInput = true;
                    break;
                }
            }

            return res;
        }""")

        if not data.get("hasActiveChat"):
            return "unknown", "Активный чат не открыт"

        peer_id = data.get("peerId", "")
        subtitle = data.get("subtitle", "")
        buttons = data.get("buttons", [])
        control_text = data.get("controlText", "")
        has_visible_control = data.get("hasVisibleControl", False)
        is_centering_to_control = data.get("isCenteringToControl", False)
        is_broadcast = data.get("isBroadcast", False)
        has_editable_input = data.get("hasEditableInput", False)

        for b in buttons + ([control_text] if control_text else []):
            b_clean = b.strip()
            if not b_clean:
                continue
            if any(b_clean == k or b_clean.startswith(k) for k in ["subscribe", "подписаться", "подпишись", "mute", "unmute", "выключить уведомления", "включить уведомления"]):
                return "channel", f"Панель управления канала '{b_clean}'"
            if any(b_clean == k or b_clean.startswith(k) for k in ["start", "/start", "запустить", "старт", "restart", "перезапустить"]):
                return "bot", f"Кнопка '{b_clean}' (чат-бот)"
            if any(b_clean == k or b_clean.startswith(k) for k in ["join", "вступить", "присоединиться"]):
                return "group", f"Кнопка '{b_clean}' (группа/канал)"
            if any(k in b_clean for k in ["sending messages is not allowed", "writing messages is not allowed", "not allowed", "only premium", "только пользователи", "unblock", "разблокировать", "account is frozen", "запрещен", "нельзя отправлять"]):
                return "restricted", f"Отправка сообщений запрещена ('{b_clean}')"

        if re.search(r'\b(bot|бот)\b', subtitle) or re.search(r'\d+\s+(monthly\s+)?(users|пользовател)', subtitle):
            return "bot", f"Статус '{subtitle}' (бот)"
        if any(k in subtitle for k in ["subscriber", "подписчик"]):
            return "channel", f"Статус '{subtitle}' (канал)"
        if any(k in subtitle for k in ["member", "участник"]):
            return "group", f"Статус '{subtitle}' (группа)"

        if is_broadcast:
            return "channel", "Признак канала (.channel-post / .is-broadcast)"

        if peer_id and peer_id.startswith("-"):
            if not has_editable_input:
                return "channel", f"Отрицательный peer-id {peer_id} без поля ввода"
            return "group", f"Отрицательный peer-id {peer_id}"

        if not has_editable_input:
            if has_visible_control or is_centering_to_control:
                return "restricted", f"Поле ввода скрыто панелью управления ('{control_text or 'control'}')"
            return "restricted", "Поле ввода недоступно для редактирования (contenteditable=false или скрыто)"

        if has_editable_input and ((peer_id and not peer_id.startswith("-")) or any(k in subtitle for k in ["online", "last seen", "был", "была", "недавно", "в сети"])):
            return "user", "Личный контакт рекрутера"

        if has_editable_input:
            return "user", "Открыт чат с активным полем ввода"

        return "unknown", "Не удалось однозначно определить тип чата"
    except Exception as e:
        return "unknown", f"Ошибка проверки: {e}"


def find_writable_chat_input(page):
    """Возвращает активное редактируемое поле ввода сообщения в текущем чате Telegram Web K или None."""
    try:
        handle = page.evaluate_handle("""() => {
            const chatEl = document.querySelector('.chat.active') || document.querySelector('.chat');
            if (!chatEl) return null;
            if (chatEl.querySelector('.rows-wrapper-wrapper.is-centering-to-control')) return null;

            const controls = chatEl.querySelectorAll('.bottom-fixed-plate, .chat-input-control');
            for (const c of controls) {
                const cst = window.getComputedStyle(c);
                if (c.offsetParent !== null && cst.display !== 'none' && cst.visibility !== 'hidden' && parseFloat(cst.opacity || '1') > 0.05) {
                    return null;
                }
            }

            const candidates = chatEl.querySelectorAll('.input-message-input, div[contenteditable="true"], div.editable-message-text');
            for (const el of candidates) {
                const st = window.getComputedStyle(el);
                const ceAttr = el.getAttribute('contenteditable');
                if (
                    el.offsetParent !== null &&
                    el.isContentEditable === true &&
                    ceAttr !== 'false' &&
                    st.display !== 'none' &&
                    st.visibility !== 'hidden' &&
                    parseFloat(st.opacity || '1') > 0.05 &&
                    st.pointerEvents !== 'none'
                ) {
                    return el;
                }
            }
            return null;
        }""")
        elem = handle.as_element()
        if elem:
            return elem
        try:
            handle.dispose()
        except Exception:
            pass
        return None
    except Exception:
        return None


def _get_active_chat_send_state(page) -> dict:
    """Возвращает счетчик исходящих сообщений и текст в поле ввода активного чата."""
    try:
        return page.evaluate("""() => {
            const chatEl = document.querySelector('.chat.active') || document.querySelector('.chat');
            if (!chatEl) return { outCount: 0, inputText: '' };
            const outCount = chatEl.querySelectorAll('.bubble.is-out').length;
            const inp = chatEl.querySelector('.input-message-input[contenteditable="true"], div[contenteditable="true"]');
            const inputText = inp ? (inp.innerText || inp.textContent || '').trim() : '';
            return { outCount, inputText };
        }""")
    except Exception:
        return {"outCount": 0, "inputText": ""}


def _get_active_chat_header_meta(page) -> dict:
    """Возвращает peerId, title и число сообщений текущего активного чата."""
    try:
        return page.evaluate("""() => {
            const chat = document.querySelector('.chat.active') || document.querySelector('.chat');
            if (!chat) return { exists: false, peerId: '', title: '', bubbles: 0 };
            const peerEl = chat.hasAttribute('data-peer-id')
                ? chat
                : chat.querySelector('.chat-info .peer-title[data-peer-id], .chat-info [data-peer-id], .peer-title[data-peer-id]');
            const titleEl = chat.querySelector('.chat-info .peer-title');
            return {
                exists: true,
                peerId: peerEl ? (peerEl.getAttribute('data-peer-id') || '') : '',
                title: titleEl ? (titleEl.innerText || '').trim() : '',
                bubbles: chat.querySelectorAll('.bubble:not(.service)').length
            };
        }""")
    except Exception:
        return {"exists": False, "peerId": "", "title": "", "bubbles": 0}


def _fill_active_chat_input(page, input_field, message_text: str, target_label: str = "") -> tuple[bool, int, str]:
    """Вводит текст в активное поле сообщения Telegram Web K и возвращает (ok, outCount, error)."""
    try:
        input_field.click(timeout=3000)
    except Exception:
        try:
            input_field.click(force=True, timeout=3000)
        except Exception:
            try:
                input_field.focus()
            except Exception:
                pass

    try:
        input_field.fill(message_text)
    except Exception:
        try:
            input_field.evaluate(
                "(el, val) => { if (!el.isContentEditable) throw new Error('Not editable'); el.focus(); el.textContent = val; el.dispatchEvent(new Event('input', {bubbles: true})); }",
                message_text
            )
        except Exception:
            page.keyboard.insert_text(message_text)
    page.wait_for_timeout(1000)

    state_before_send = _get_active_chat_send_state(page)
    if not state_before_send.get("inputText"):
        label = target_label or "чата"
        return False, state_before_send.get("outCount", 0), f"Не удалось ввести текст сообщения в поле ввода для {label} (поле осталось пустым)"
    return True, state_before_send.get("outCount", 0), ""


def _dispatch_and_verify_active_chat_send(page, input_field, out_count_initial: int, file_sent: bool = False) -> bool:
    """Нажимает кнопку отправки (или Enter) и ждёт появления нового исходящего сообщения."""
    send_btn = (
        page.query_selector('.chat.active .btn-send') or
        page.query_selector('.chat.active button[title="Send Message"]') or
        page.query_selector('.btn-send') or
        page.query_selector('button[title="Send Message"]')
    )
    can_click_send = False
    if send_btn and send_btn.is_visible():
        try:
            is_record_mode = send_btn.evaluate("el => el.classList.contains('record')")
            can_click_send = not bool(is_record_mode)
        except Exception:
            can_click_send = False

    if can_click_send:
        try:
            send_btn.click(timeout=3000)
        except Exception:
            try:
                send_btn.click(force=True, timeout=3000)
            except Exception:
                input_field.press("Enter")
    else:
        input_field.press("Enter")

    for _ in range(10):
        page.wait_for_timeout(500)
        state_after = _get_active_chat_send_state(page)
        if state_after.get("outCount", 0) > out_count_initial:
            return True
        if file_sent and not state_after.get("inputText"):
            return True
    return False


def send_text_reply_on_active_telegram_chat(page, message_text: str, target_label: str = "") -> tuple[bool, str]:
    """Отправляет текстовый ответ в уже открытый активный чат/группу Telegram Web K и верифицирует доставку."""
    clean_text = (message_text or "").strip()
    if not clean_text:
        return False, "Пустой текст ответа"

    input_field = find_writable_chat_input(page)
    if not input_field:
        return False, f"Поле ввода сообщения Telegram Web недоступно для {target_label or 'текущего чата'}"

    ok_fill, out_count_initial, fill_err = _fill_active_chat_input(
        page, input_field, clean_text, target_label=target_label or "чата"
    )
    if not ok_fill:
        return False, fill_err

    if not _dispatch_and_verify_active_chat_send(page, input_field, out_count_initial, file_sent=False):
        return False, f"Отправка ответа в {target_label or 'чат'} не подтверждена (исходящее сообщение не появилось)"

    return True, f"Ответ успешно отправлен в {target_label or 'Telegram-чат'}"


def _execute_telegram_flow_on_page(
    page,
    username: str,
    message_text: str,
    cv_file: str = None,
    vacancy_title: str = "",
    company: str = "",
    llm_client = None,
    model_name: str = "qwen/qwen3.5-9b",
    skip_navigation: bool = False,
    outcome_meta: dict = None
) -> tuple[bool, str]:
    """Выполняет проверку диалога, истории и отправку сообщения рекрутеру на активной странице Telegram Web."""
    clean_u = username.lower().replace("@", "").strip()
    message_text = ensure_vacancy_in_cover_letter(message_text, vacancy_title)

    cached = load_telegram_contacts_cache().get(clean_u)
    if cached:
        c_status = cached.get("status", "")
        c_reason = cached.get("reason", "")
        if c_status in ["bot", "channel_or_group", "restricted"]:
            print(f"[Telegram Web] Контакт @{clean_u} уже известен в кеше как {c_status} ({c_reason}). Пропуск.")
            if outcome_meta is not None:
                outcome_meta["skipped"] = True
                outcome_meta["skip_reason"] = c_status
            return False, f"@{clean_u} является {c_status} ({c_reason})"
    try:
        already_tg, tg_hist_reason = db.check_applied_by_telegram(clean_u, days=365)
        if already_tg:
            print(f"[Telegram Web] По базе SQLite за последний год с @{clean_u} уже было взаимодействие: {tg_hist_reason}. Пропуск.")
            if outcome_meta is not None:
                outcome_meta["skipped"] = True
                outcome_meta["skip_reason"] = "already_applied"
            return False, f"Пропущено: {tg_hist_reason}"
    except Exception as e_db_tg:
        print(f"Ошибка проверки SQLite истории Telegram для @{clean_u}: {e_db_tg}")

    target_url = f"https://web.telegram.org/k/#@{clean_u}"
    if not skip_navigation:
        print(f"\n [Telegram Web] Открываем диалог с @{clean_u} в браузере...")
        update_stream(action=f"Открытие диалога в Telegram с @{clean_u}...", url=page.url, title=f"Telegram: @{clean_u}", page=page)

        qr_el = page.query_selector('.login-qr, .qr-container, button:has-text("Log in by phone Number"), button:has-text("Войти по номеру телефона")')
        if qr_el and ("login" in page.url or page.query_selector('.auth-image, .qr-container')):
            print("\n" + "" * 25)
            print("ДЛЯ ОТПРАВКИ ТРЕБУЕТСЯ АВТОРИЗАЦИЯ В TELEGRAM WEB!")
            print("Окно браузера открыто. Пожалуйста, отсканируйте QR-код в приложении Telegram!")
            print("   (Telegram -> Настройки -> Устройства -> Подключить устройство)")
            print("Ожидание авторизации (до 90 секунд)...")
            print("" * 25 + "\n")
            update_stream(action="Требуется авторизация в Telegram (отсканируйте QR-код)", url=page.url, page=page)

            logged_in = False
            for sec in range(90):
                if page.query_selector('.chat-list, .sidebar, .input-message-input'):
                    logged_in = True
                    print("Авторизация в Telegram Web успешно обнаружена!")
                    page.wait_for_timeout(2000)
                    break
                time.sleep(1)

            if not logged_in:
                return False, "Требуется авторизация в Telegram Web. Пожалуйста, войдите в аккаунт."

        prev_meta = _get_active_chat_header_meta(page)
        navigated = False
        exact_u_pat = re.compile(rf'(?:^|[^a-z0-9_])@?{re.escape(clean_u)}(?:$|[^a-z0-9_])', re.IGNORECASE)
        search_input = page.query_selector('input.input-search-input')
        if search_input and search_input.is_visible():
            try:
                update_stream(action=f"Поиск контакта @{clean_u} в Telegram...", page=page)
                search_input.click()
                search_input.fill('')
                page.keyboard.type(f"@{clean_u}", delay=20)
                page.wait_for_timeout(2000)
                results = page.query_selector_all('.search-super-content .chatlist-chat, .sidebar-header ~ div .chatlist-chat, .chatlist-chat')
                for r in results:
                    if not r.is_visible():
                        continue
                    r_txt = r.inner_text().lower().replace('\n', ' ')
                    r_href = (r.get_attribute('href') or '').lower()
                    if (
                        f"#{clean_u}" in r_href
                        or f"#@{clean_u}" in r_href
                        or f"@{clean_u}" in r_txt
                        or exact_u_pat.search(r_txt)
                    ):
                        print(f"[Telegram Web] Найден контакт @{clean_u} в поиске -> переключаемся...")
                        r.click()
                        page.wait_for_timeout(2000)
                        navigated = True
                        break
                clear_btn = page.query_selector('.input-search .input-search-clear, .sidebar-header .btn-icon.tgico-close')
                if clear_btn and clear_btn.is_visible():
                    try:
                        clear_btn.click()
                        page.wait_for_timeout(300)
                    except Exception:
                        pass
            except Exception as e_s:
                print(f"[Telegram Web] Поиск через строку поиска: {e_s}")

        cur_meta = _get_active_chat_header_meta(page) if navigated else {"exists": False}
        stuck_on_prev = (
            navigated
            and prev_meta.get("exists")
            and cur_meta.get("peerId") == prev_meta.get("peerId")
            and cur_meta.get("title") == prev_meta.get("title")
            and clean_u not in (cur_meta.get("title") or "").lower()
        )

        if not navigated or not cur_meta.get("exists") or stuck_on_prev:
            print(f"[Telegram Web] Чистая загрузка профиля @{clean_u} через URL...")
            update_stream(action=f"Загрузка профиля @{clean_u}...", page=page)
            try:
                page.goto("about:blank")
                page.goto(target_url, wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(3500)
            except Exception as e_nav:
                print(f"Ошибка навигации к @{clean_u}: {e_nav}")

    for _ in range(3):
        stay_btn = page.query_selector('button:has-text("Stay in Web"), button:has-text("Open in Web"), button:has-text("Cancel"), button:has-text("Отмена")')
        if stay_btn and stay_btn.is_visible():
            print("Закрываем диалог перехода в десктоп-приложение Telegram Web...")
            stay_btn.click()
            page.wait_for_timeout(600)

        send_msg_btn = (
            page.query_selector('button:has-text("Send Message")') or
            page.query_selector('button:has-text("Написать")') or
            page.query_selector('.profile-action-button')
        )
        if send_msg_btn and send_msg_btn.is_visible():
            print("Нажимаем кнопку 'Send Message' в профиле рекрутера...")
            send_msg_btn.click()
            page.wait_for_timeout(1000)

    input_field = None
    peer_type, peer_reason = "unknown", ""
    for attempt in range(12):
        peer_type, peer_reason = detect_telegram_chat_peer_type(page)
        if peer_type in ["channel", "bot", "group"]:
            break
        if peer_type == "restricted":
            is_hydration_ambiguous = peer_reason.startswith("Поле ввода недоступно")
            if not is_hydration_ambiguous or attempt >= 4:
                break
        input_field = find_writable_chat_input(page)
        if input_field:
            break
        page.wait_for_timeout(500)

    update_stream(action=f"Диалог с @{clean_u} активен", url=page.url, title=f"Telegram: @{clean_u}", page=page)

    peer_type, peer_reason = detect_telegram_chat_peer_type(page)
    if peer_type in ["channel", "bot", "group", "restricted"]:
        print(f"[Telegram Web] @{clean_u} — это {peer_type} ({peer_reason}), а не личный контакт рекрутера. Пропускаем.")
        cache_status = "bot" if peer_type == "bot" else ("restricted" if peer_type == "restricted" else "channel_or_group")
        update_telegram_contacts_cache(clean_u, cache_status, peer_reason)
        if outcome_meta is not None:
            outcome_meta["skipped"] = True
            outcome_meta["skip_reason"] = peer_type
        return False, f"@{clean_u} является {peer_type} ({peer_reason})"

    if not input_field:
        input_field = find_writable_chat_input(page)
    if not input_field:
        err_msg = f"Доступное поле ввода сообщения Telegram Web не найдено для @{username} ({peer_reason})"
        print(f"{err_msg}")
        return False, err_msg

    for _ in range(5):
        if _get_active_chat_header_meta(page).get("bubbles", 0) > 0:
            break
        page.wait_for_timeout(400)

    chat_history = extract_chat_history(page)
    if chat_history and chat_history.strip():
        print(f"[Telegram Web] Обнаружена существующая переписка с @{username} ({len(chat_history)} симв.). Анализируем через нейросеть...")
        update_stream(action=f"Анализ переписки с @{clean_u} через нейросеть...", page=page)
        if not llm_client:
            cfg = load_config()
            llm_client = get_llm_client(cfg.get("lm_studio_url"))
            model_name = cfg.get("model_name", model_name)

        analysis = analyze_recruiter_chat_history(
            client=llm_client,
            model_name=model_name,
            chat_history_text=chat_history,
            vacancy_title=vacancy_title,
            company=company
        )
        should_skip = analysis.get("should_skip", False)
        reason = analysis.get("reason", "")
        print(f"[Анализ переписки @{username}]: Пропустить={should_skip} | Причина: {reason}")
        if analysis.get("has_question") and analysis.get("reply_text"):
            print(f"[Telegram Web] Рекрутер задал вопрос! Формируем ответ из базы qa_answers.json: {analysis['reply_text']}")
            message_text = analysis["reply_text"]
            should_skip = False
        elif should_skip:
            if not analysis.get("is_error"):
                update_telegram_contacts_cache(username, "dialogue_exists", reason)
                if outcome_meta is not None:
                    outcome_meta["skipped"] = True
                    outcome_meta["skip_reason"] = "dialogue_exists"
            return False, f"Пропущено: {reason}"

    input_field = find_writable_chat_input(page)
    if not input_field:
        err_msg = f"Поле ввода сообщения Telegram Web не найдено или недоступно для @{username}"
        print(f"{err_msg}")
        return False, err_msg

    print(f"[Telegram Web] Вставляем сопроводительное письмо для @{username}...")
    update_stream(action=f"Ввод письма для @{clean_u}...", page=page)
    ok_fill, out_count_initial, fill_err = _fill_active_chat_input(
        page, input_field, message_text, target_label=f"@{username}"
    )
    if not ok_fill:
        print(f"{fill_err}")
        return False, fill_err
    update_stream(action=f"Письмо введено для @{clean_u}", page=page)

    file_sent = False

    if cv_file and os.path.exists(cv_file):
        file_input = page.query_selector('.chat.active input[type="file"]') or page.query_selector('input[type="file"]')
        if file_input:
            try:
                print(f"[Telegram Web] Прикрепляем файл резюме: {os.path.basename(cv_file)}...")
                update_stream(action=f"Прикрепление резюме для @{clean_u}...", page=page)
                file_input.set_input_files(cv_file)
                page.wait_for_timeout(2000)
                send_file_modal_btn = (
                    page.query_selector('.popup-send-document button.btn-primary') or
                    page.query_selector('.popup-send-document button:has-text("Send"), .popup-send-document button:has-text("Отправить")')
                )
                if send_file_modal_btn and send_file_modal_btn.is_visible():
                    try:
                        send_file_modal_btn.click(timeout=4000)
                    except Exception:
                        send_file_modal_btn.click(force=True, timeout=4000)
                    file_sent = True
                    page.wait_for_timeout(2000)
                    print("Файл резюме прикреплен и отправлен!")
                    update_stream(action=f"Резюме прикреплено для @{clean_u}", page=page)
                else:
                    print("Окно подтверждения отправки файла (.popup-send-document) не открылось.")
            except Exception as e_f:
                print(f"Не удалось прикрепить PDF: {e_f}")

    print(f"[Telegram Web] Отправляем сообщение для @{username}...")
    update_stream(action=f"Отправка сообщения для @{clean_u}...", page=page)
    confirmed_sent = _dispatch_and_verify_active_chat_send(page, input_field, out_count_initial, file_sent=file_sent)

    if not confirmed_sent:
        err_msg = f"Отправка сообщения для @{username} не подтверждена (исходящее сообщение не появилось в чате)"
        print(f"{err_msg}")
        return False, err_msg

    print(f"Сообщение успешно отправлено через Telegram Web (@{username})!")
    update_stream(action=f"Сообщение отправлено @{clean_u}!", page=page)
    update_telegram_contacts_cache(username, "applied", "Сообщение успешно отправлено в ЛС Telegram Web")
    return True, f"Сообщение успешно отправлено через Telegram Web (@{username})"

def _execute_telegram_web_flow(
    p,
    username: str,
    message_text: str,
    cv_file: str = None,
    vacancy_title: str = "",
    company: str = "",
    llm_client = None,
    model_name: str = "qwen/qwen3.5-9b",
    outcome_meta: dict = None
) -> tuple[bool, str]:
    """Выполняет вход, проверку истории диалога и отправку сообщения в Telegram Web."""
    cleanup_stale_singleton_lock(TG_USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"

    context = launch_auth_browser(
        p,
        user_data_dir=TG_USER_DATA_DIR,
        headless=is_headless,
        viewport={"width": 1080, "height": 1920},
        offscreen_mode=False,
        prefer_system_chrome=False,
        hide_window=True,
        )
    
    try:
        page = context.pages[0] if context.pages else context.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(page)
        from core.browser_streamer import BrowserStreamer, get_active_streamer
        streamer = get_active_streamer() or BrowserStreamer(stage_name="Telegram Web")
        streamer.stage_name = "Telegram Web"
        streamer.attach(page, context)
        streamer.update(action=f"Открытие диалога в Telegram с @{username}...", url="https://web.telegram.org")
        if page_renderer_is_crashed(page):
            print(f"[Telegram Web] Краш рендерера обнаружен перед диалогом @{username} — восстанавливаю страницу.")
            page = recover_page_after_renderer_crash(context, page, streamer=streamer)
            if page is None:
                return False, "Не удалось восстановить страницу после краша рендерера Telegram Web"
        try:
            return _execute_telegram_flow_on_page(
                page=page,
                username=username,
                message_text=message_text,
                cv_file=cv_file,
                vacancy_title=vacancy_title,
                company=company,
                llm_client=llm_client,
                model_name=model_name,
                outcome_meta=outcome_meta
            )
        except Exception as e:
            if is_renderer_crash_error(e):
                print(f"[Telegram Web] Краш рендерера во время диалога @{username} — восстанавливаю страницу и повторяю отправку.")
                page = recover_page_after_renderer_crash(context, page, streamer=streamer)
                if page is None:
                    return False, "Не удалось восстановить страницу после краша рендерера Telegram Web"
                return _execute_telegram_flow_on_page(
                    page=page,
                    username=username,
                    message_text=message_text,
                    cv_file=cv_file,
                    vacancy_title=vacancy_title,
                    company=company,
                    llm_client=llm_client,
                    model_name=model_name,
                    outcome_meta=outcome_meta
                )
            return False, f"Ошибка отправки в Telegram Web: {e}"
    finally:
        try:
            context.close()
        except Exception:
            pass

def _send_via_subprocess(
    username: str,
    message_text: str,
    cv_file: str = None,
    vacancy_title: str = "",
    company: str = "",
    outcome_meta: dict = None
) -> tuple[bool, str]:
    """Запускает отправку в изолированном Python-процессе для обхода конфликтов asyncio loop."""
    try:
        import tempfile
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".txt") as f:
            f.write(message_text)
            letter_path = f.name

        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--username", username,
            "--letter-file", letter_path,
            "--title", vacancy_title,
            "--company", company
        ]
        if cv_file and os.path.exists(cv_file):
            cmd.extend(["--cv-file", cv_file])

        run_kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 120,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(cmd, **run_kwargs)
        try:
            os.unlink(letter_path)
        except Exception:
            pass

        for line in res.stdout.strip().split("\n"):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if "ok" in data:
                        if outcome_meta is not None:
                            if data.get("skipped"):
                                outcome_meta["skipped"] = True
                            if data.get("skip_reason"):
                                outcome_meta["skip_reason"] = data["skip_reason"]
                        return data["ok"], data.get("reason", "")
                except Exception:
                    pass

        if res.returncode == 0:
            return True, f"Сообщение отправлено в Telegram Web (@{username})"
        return False, f"Ошибка подпроцесса Telegram ({res.returncode}): {res.stderr[:200]}"
    except Exception as e:
        return False, f"Ошибка вызова Telegram подпроцесса: {e}"

def send_telegram_message(
    contact_str: str,
    message_text: str,
    cv_file: str = None,
    playwright_instance = None,
    context = None,
    vacancy_title: str = "",
    company: str = "",
    llm_client = None,
    model_name: str = "qwen/qwen3.5-9b",
    outcome_meta: dict = None
) -> tuple[bool, str]:
    """
    Отправляет сопроводительное письмо и резюме рекрутеру через браузер Telegram Web:
    1. Проверяет историю переписки за последний год через LLM (чтобы не спамить).
    2. При отсутствии активного общения заполняет сообщение и прикрепляет файл CV.
    3. Отправляет сообщение напрямую в веб-интерфейсе Telegram.
    """
    username = extract_tg_username(contact_str)
    if not username:
        return False, f"Не удалось распознать Telegram контакт: {contact_str}"

    print(f"[Telegram] Подготовка к отправке отклика для: @{username}")

    if playwright_instance is not None:
        try:
            return _execute_telegram_web_flow(
                p=playwright_instance,
                username=username,
                message_text=message_text,
                cv_file=cv_file,
                vacancy_title=vacancy_title,
                company=company,
                llm_client=llm_client,
                model_name=model_name,
                outcome_meta=outcome_meta
            )
        except Exception as e:
            print(f"Ошибка выполнения Telegram Web: {e}")
            return False, f"Ошибка отправки Telegram Web: {e}"

    try:
        with sync_playwright() as p:
            return _execute_telegram_web_flow(
                p=p,
                username=username,
                message_text=message_text,
                cv_file=cv_file,
                vacancy_title=vacancy_title,
                company=company,
                llm_client=llm_client,
                model_name=model_name,
                outcome_meta=outcome_meta
            )
    except Exception as e_p:
        err_msg = str(e_p).lower()
        if "asyncio loop" in err_msg or "playwright" in err_msg:
            print("Запуск изолированного подпроцесса для Telegram Web...")
            return _send_via_subprocess(
                username=username,
                message_text=message_text,
                cv_file=cv_file,
                vacancy_title=vacancy_title,
                company=company,
                outcome_meta=outcome_meta
            )
        return False, f"Ошибка запуска Playwright для Telegram: {e_p}"

def batch_send_telegram_applications(
    tasks: list[dict],
    streamer = None,
    playwright_instance = None
) -> list[dict]:
    """
    Универсальная пакетная отправка откликов рекрутерам через единую браузерную сессию Telegram Web.
    tasks: список словарей с параметрами:
      - target: str (username @recruiter или t.me/...)
      - vacancy_title: str
      - company: str
      - message_text: str
      - cv_file: str (optional)
      - vac_url: str (optional)
      - score: float (optional)
      - lang: str (optional)
    """
    if not tasks:
        return []

    print("\n" + "=" * 65)
    print(f"[Telegram Web] Запуск пакетной отправки сообщений ({len(tasks)} контактов)")
    print("=" * 65)

    cleanup_stale_singleton_lock(TG_USER_DATA_DIR)
    cfg = load_config()
    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    def run_flow_with_p(p):
        is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
        ctx = launch_auth_browser(
            p,
            user_data_dir=TG_USER_DATA_DIR,
            headless=is_headless,
            viewport={"width": 1080, "height": 1920},
            offscreen_mode=False,
            prefer_system_chrome=False,
            hide_window=True,
            )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            Stealth(iframe_content_window=False).apply_stealth_sync(page)
            from core.browser_streamer import BrowserStreamer, get_active_streamer
            active_streamer = streamer or get_active_streamer() or BrowserStreamer(stage_name="Telegram Web")
            if active_streamer:
                active_streamer.stage_name = "Telegram Web"
                active_streamer.attach(page, ctx)
                active_streamer.update(action=f"Запуск Telegram Web ({len(tasks)} диалогов)...", url="https://web.telegram.org")

            def run_flow_once(page, username, message, cv_file, title, company, outcome_meta):
                return _execute_telegram_flow_on_page(
                    page=page,
                    username=username,
                    message_text=message,
                    cv_file=cv_file,
                    vacancy_title=title,
                    company=company,
                    llm_client=llm_client,
                    model_name=model_name,
                    outcome_meta=outcome_meta
                )

            sent_tgs_in_batch = set()
            for idx, task in enumerate(tasks, 1):
                raw_target = task.get("target") or task.get("username", "")
                username = extract_tg_username(raw_target)
                title = task.get("vacancy_title", "")
                company = task.get("company", "")
                message = ensure_vacancy_in_cover_letter(task.get("message_text", ""), title, lang=task.get("lang"))
                task["message_text"] = message
                cv_file = task.get("cv_file") or cfg.get("cv_files", {}).get("ru")
                vac_url = task.get("vac_url", "")
                score = task.get("score", 8)
                lang = task.get("lang", "RU")

                if not username:
                    task["success"] = False
                    task["skipped"] = False
                    task["reason"] = f"Некорректный контакт Telegram: {raw_target}"
                    continue

                u_low = username.lower()
                if u_low in sent_tgs_in_batch:
                    print(f"[Telegram Web] Контакт @{username} уже обработан в текущей пачке. Пропуск дубля.")
                    task["success"] = False
                    task["skipped"] = True
                    task["reason"] = "Пропущено: дубликат контакта в текущей пачке"
                    continue

                if page_renderer_is_crashed(page):
                    print(f"[Telegram Web] Краш рендерера обнаружен перед диалогом @{username} — восстанавливаю страницу.")
                    page = recover_page_after_renderer_crash(ctx, page, streamer=active_streamer)
                    if page is None:
                        task["success"] = False
                        task["skipped"] = False
                        task["reason"] = "Не удалось восстановить страницу после краша рендерера"
                        continue

                if active_streamer:
                    active_streamer.update(
                        action=f"[{idx}/{len(tasks)}] Диалог с @{username} ({company})...",
                        url=vac_url or page.url,
                        title=f"{title} - {company}"
                    )

                outcome_meta = {}
                try:
                    success, reason = run_flow_once(page, username, message, cv_file, title, company, outcome_meta)
                except Exception as e:
                    if is_renderer_crash_error(e):
                        print(f"[Telegram Web] Краш рендерера во время диалога @{username} — восстанавливаю страницу и повторяю отправку.")
                        page = recover_page_after_renderer_crash(ctx, page, streamer=active_streamer)
                        if page is None:
                            success, reason = False, "Не удалось восстановить страницу после краша рендерера"
                        else:
                            outcome_meta = {}
                            try:
                                success, reason = run_flow_once(page, username, message, cv_file, title, company, outcome_meta)
                            except Exception as e2:
                                success, reason = False, f"Ошибка отправки после восстановления страницы: {e2}"
                    else:
                        success, reason = False, f"Ошибка отправки: {e}"
                is_skipped = bool(outcome_meta.get("skipped"))
                task["success"] = success
                task["skipped"] = is_skipped
                task["reason"] = reason
                if success or is_skipped:
                    sent_tgs_in_batch.add(u_low)

                from core.logger import log_application
                log_status = "Успешно" if success else ("ПРОПУЩЕНО" if is_skipped else "Ошибка")
                log_application(
                    platform=task.get("platform", "Telegram"),
                    title=title,
                    company=company,
                    url=vac_url or f"https://t.me/{username.lstrip('@')}",
                    score=score,
                    lang=lang,
                    status=log_status,
                    reason=f"Telegram (@{username}): {reason}"
                )
                if page is not None:
                    try:
                        page.wait_for_timeout(2000)
                    except Exception:
                        time.sleep(2.0)

            return tasks
        finally:
            try:
                ctx.close()
            except Exception:
                pass

    if playwright_instance:
        return run_flow_with_p(playwright_instance)
    else:
        with sync_playwright() as p:
            return run_flow_with_p(p)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", required=True)
    parser.add_argument("--letter-file", required=True)
    parser.add_argument("--cv-file", default=None)
    parser.add_argument("--title", default="")
    parser.add_argument("--company", default="")
    args = parser.parse_args()

    letter = ""
    if os.path.exists(args.letter_file):
        with open(args.letter_file, "r", encoding="utf-8") as f:
            letter = f.read()

    cfg = load_config()
    client = get_llm_client(cfg.get("lm_studio_url"))
    model = cfg.get("model_name", "qwen/qwen3.5-9b")

    with sync_playwright() as p:
        meta = {}
        ok, reason = _execute_telegram_web_flow(
            p=p,
            username=args.username,
            message_text=letter,
            cv_file=args.cv_file,
            vacancy_title=args.title,
            company=args.company,
            llm_client=client,
            model_name=model,
            outcome_meta=meta
        )
        print(json.dumps({
            "ok": ok,
            "reason": reason,
            "skipped": bool(meta.get("skipped")),
            "skip_reason": meta.get("skip_reason", ""),
        }, ensure_ascii=False))
