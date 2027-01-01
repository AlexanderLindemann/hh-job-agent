#!/Users/aleksandrlindemann/Projects/hh-job-agent/.venv/bin/python
# -*- coding: utf-8 -*-
"""
telegram_job_agent.py - Сканер каналов и групп Telegram (Telegram Web K).

Работает по архитектуре этапа-сборщика (аналогично Hirify / LinkedIn):
1. Надёжно переключается на каждый канал/группу (поиск / список чатов / about:blank -> URL)
   и проверяет, что активный чат (.chat.active) действительно сменился на целевой.
2. Извлекает посты строго из .chat.active с датами из сервисных разделителей (.bubble.service.is-date),
   автором сообщения (для групп), кнопками и ссылками.
3. Пакетно классифицирует сообщения через LLM (llm_triage_telegram_posts) без эвристик.
4. Оценивает вакансии через analyze_vacancy() (короткие анонсы со ссылкой помечает для оценки на ATS),
   извлекает контакты через llm_extract_recruiter_contacts() и сохраняет все каналы
   (Telegram, Email, ATS) в multichannel_queue (source='telegram') для отправки через deferred_agent.py.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import re
import json
import time
import hashlib
import argparse
from datetime import datetime
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

from core import db
from core import llm as core_llm
from core.logger import log_application
from core import browser_resilience
from core.browser_streamer import BrowserStreamer, get_active_streamer
from core.llm import (
    get_llm_client,
    analyze_vacancy,
    llm_triage_telegram_posts,
    llm_extract_recruiter_contacts,
    organize_extracted_contacts,
    analyze_and_reply_telegram_chat,
    load_qa_answers,
    format_custom_cover_letter,
    ensure_vacancy_in_cover_letter,
    get_qa_answers_hash,
)
from auth.auth_verifier import launch_auth_browser
from agents.telegram_sender import (
    TG_ROOT_URL,
    cleanup_stale_singleton_lock,
    extract_tg_username,
    parse_telegram_channel_target,
    load_telegram_contacts_cache,
    detect_telegram_chat_peer_type,
    find_writable_chat_input,
    extract_telegram_chat_messages,
    send_text_reply_on_active_telegram_chat,
    page_renderer_is_crashed,
    recover_page_after_renderer_crash,
)

browser_resilience.patch_playwright_resilience()

CONFIG_PATH = os.path.abspath("./config.json")
TG_USER_DATA_DIR = os.path.abspath("./telegram_browser_data")
TG_MID_OFFSET = 4294967296
TRIAGE_BATCH_SIZE = 8


def ensure_active_page(context, page=None, streamer=None):
    """Гарантирует наличие живой активной страницы (не закрытой и без краша рендерера)."""
    try:
        if page and not page.is_closed():
            if not page_renderer_is_crashed(page):
                return page
            print("[Telegram Web] Обнаружен краш рендерера активной вкладки — восстанавливаю новой вкладкой.")
            return recover_page_after_renderer_crash(context, page, target_url=TG_ROOT_URL, streamer=streamer)
    except Exception:
        pass

    try:
        if context:
            for tab in list(getattr(context, "pages", []) or []):
                try:
                    if not tab.is_closed() and not page_renderer_is_crashed(tab):
                        return tab
                except Exception:
                    pass

            return recover_page_after_renderer_crash(context, page, target_url=TG_ROOT_URL, streamer=streamer)
    except Exception as e:
        print(f"[ensure_active_page] Ошибка восстановления страницы: {e}")
    return None


def load_json(path: str, default=None):
    """Загружает JSON-файл с безопасным значением по умолчанию."""
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def detect_language(text: str) -> str:
    """Определяет преобладающий язык текста (ru / en) по соотношению символов."""
    cyrillic = len(re.findall(r"[а-яА-ЯёЁ]", text or ""))
    latin = len(re.findall(r"[a-zA-Z]", text or ""))
    if latin > 0 and (cyrillic / (cyrillic + latin)) < 0.25:
        return "en"
    return "ru"


def extract_contacts(
    text: str,
    buttons: list,
    client=None,
    model_name: str = None,
    candidate_cfg: dict = None,
    title: str = "",
    company: str = "",
    sender: str = "",
    post_url: str = "",
) -> dict:
    """
    Нейросетевое извлечение контактов рекрутера из поста и кнопок Telegram.
    Работает строго через LLM без эвристических фолбэков.
    """
    if candidate_cfg is None or client is None or model_name is None:
        cfg = load_json(CONFIG_PATH, {})
        if candidate_cfg is None:
            candidate_cfg = cfg.get("candidate", {})
        if client is None:
            client = get_llm_client(cfg.get("lm_studio_url"))
        if model_name is None:
            model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    links = []
    for btn in (buttons or []):
        href = (btn.get("href") or "").strip()
        txt = (btn.get("text") or "").strip()
        if href:
            links.append({"text": txt, "href": href})

    content_with_sender = text or ""
    if sender:
        content_with_sender = f"Автор сообщения в группе: {sender}\n\n{content_with_sender}"

    contacts_data = {}
    if client:
        try:
            contacts_data = llm_extract_recruiter_contacts(
                client=client,
                model_name=model_name,
                page_url=post_url,
                page_title=title,
                content_text=content_with_sender,
                links=links,
                candidate_cfg=candidate_cfg,
                vacancy_title=title,
                company=company,
            )
        except Exception as e_llm:
            print(f"Ошибка LLM при поиске контактов в посте: {e_llm}")
            return {"is_error": True, "tg_contacts": [], "emails": [], "ext_urls": []}

    organized = organize_extracted_contacts(contacts_data, candidate_cfg=candidate_cfg)

    formatted_ext_urls = []
    for u in organized.get("external_urls", []):
        if not u:
            continue
        u_low = u.lower()
        if "max.ru" in u_low or "t.me/" in u_low or "telegram.me/" in u_low:
            continue
        if not any(u == existing[1] for existing in formatted_ext_urls):
            formatted_ext_urls.append(("Внешняя ссылка", u))

    return {
        "is_error": False,
        "tg_contacts": organized.get("telegrams", []),
        "emails": organized.get("emails", []),
        "ext_urls": formatted_ext_urls,
        "other": organized.get("other", []),
    }


def filter_and_dedupe_contacts(
    contacts: dict,
    clean_target: str,
    ch_label: str,
    contacts_cache: dict,
    contacted_tgs: set,
    contacted_emails: set,
    contacted_ext_urls: set,
) -> tuple[dict, str]:
    """
    Фильтрует самоссылки канала, ботов/каналы из кеша и уже отработанные контакты.
    Возвращает (ready_contacts, skip_reason_if_all_already_contacted).
    """
    ch_clean = re.sub(r"[^a-zA-Z0-9_]", "", (clean_target or ch_label).lower())
    ready_tgs = []
    ready_emails = []
    ready_ext = []
    already_reasons = []

    for raw_tg in contacts.get("tg_contacts", []):
        u_clean = extract_tg_username(raw_tg) or raw_tg.lstrip("@").strip()
        u_low = u_clean.lower()
        if not u_clean or u_low == ch_clean or (ch_clean and len(ch_clean) >= 5 and u_low == ch_clean):
            continue
        c_info = contacts_cache.get(u_low) or {}
        c_status = c_info.get("status", "")
        if c_status in ["bot", "channel_or_group", "restricted"]:
            continue
        if u_low in contacted_tgs or c_status in ["applied", "dialogue_exists"]:
            already_reasons.append(f"Контакт @{u_clean} уже обработан ({c_info.get('reason') or c_status})")
            continue
        norm_tg = f"@{u_clean}"
        if norm_tg not in ready_tgs:
            ready_tgs.append(norm_tg)

    for raw_em in contacts.get("emails", []):
        em = (raw_em or "").strip().lower()
        if not em:
            continue
        if em in contacted_emails or db.check_applied_by_email(em):
            already_reasons.append(f"Email {em} уже есть в истории обращений")
            continue
        if em not in ready_emails:
            ready_emails.append(em)

    for _, raw_u in contacts.get("ext_urls", []):
        u = (raw_u or "").strip()
        if not u:
            continue
        u_norm = u.lower().rstrip("/")
        if u_norm in contacted_ext_urls:
            already_reasons.append(f"Внешняя ссылка {u} уже отработана ранее")
            continue
        if u not in ready_ext:
            ready_ext.append(u)

    ready = {"tg_contacts": ready_tgs, "emails": ready_emails, "ext_urls": ready_ext}
    has_any_ready = bool(ready_tgs or ready_emails or ready_ext)
    skip_reason = already_reasons[0] if (not has_any_ready and already_reasons) else ""
    return ready, skip_reason


def _parse_date_string(date_str: str, now: datetime) -> datetime | None:
    """Парсит дату из заголовка Telegram Web K или атрибута title."""
    s = (date_str or "").lower().strip()
    if not s:
        return None

    if "сегодня" in s or "today" in s:
        return datetime(now.year, now.month, now.day)
    if "вчера" in s or "yesterday" in s:
        return datetime.fromtimestamp(now.timestamp() - 86400)

    m_iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    if m_iso:
        try:
            return datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    m_dot = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b", s)
    if m_dot:
        try:
            y = int(m_dot.group(3))
            if y < 100:
                y += 2000
            return datetime(y, int(m_dot.group(2)), int(m_dot.group(1)))
        except ValueError:
            pass

    month_map = {
        "янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5, "июн": 6,
        "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    m1 = re.search(r"\b(\d{1,2})\s+([а-яa-z]{3,12})(?:\s+(\d{4}))?", s)
    m2 = re.search(r"\b([а-яa-z]{3,12})\s+(\d{1,2})(?:,?\s+(\d{4}))?", s)

    day, month, year = None, None, now.year
    if m1 and m1.group(2)[:3] in month_map:
        day = int(m1.group(1))
        month = month_map[m1.group(2)[:3]]
        if m1.group(3):
            year = int(m1.group(3))
    elif m2 and m2.group(1)[:3] in month_map:
        day = int(m2.group(2))
        month = month_map[m2.group(1)[:3]]
        if m2.group(3):
            year = int(m2.group(3))

    if day and month:
        try:
            if not (m1 and m1.group(3)) and not (m2 and m2.group(3)):
                if month > now.month + 1:
                    year -= 1
            return datetime(year, month, day)
        except ValueError:
            pass

    return None


def is_telegram_post_within_period(post: dict, period: str) -> bool:
    """
    Проверяет, попадает ли пост Telegram в заданный период (в днях).
    Приоритет: data-timestamp -> time_title -> group_date -> time_text (HH:MM).
    """
    p_str = str(period).lower().strip()
    if p_str in ["all", "inf", "infinite", "none"]:
        return True
    try:
        max_days = float(p_str)
    except Exception:
        return True

    now = datetime.now()

    ts = post.get("timestamp")
    if ts and str(ts).isdigit():
        try:
            ts_f = float(ts)
            if ts_f > 1e11:
                ts_f /= 1000.0
            age_days = (time.time() - ts_f) / 86400.0
            return age_days <= max_days
        except Exception:
            pass

    for candidate_str in (post.get("time_title") or "", post.get("group_date") or ""):
        dt = _parse_date_string(candidate_str, now)
        if dt is not None:
            age_days = (now - dt).total_seconds() / 86400.0
            return age_days <= max_days

    t_text = (post.get("time_text") or "").lower().strip()
    dt_text = _parse_date_string(t_text, now)
    if dt_text is not None:
        age_days = (now - dt_text).total_seconds() / 86400.0
        return age_days <= max_days

    if re.search(r"\b\d{1,2}:\d{2}\b", t_text):
        return True

    return True


def _get_active_chat_meta(page) -> dict:
    """Возвращает метаданные текущего открытого чата (.chat.active) в Telegram Web K."""
    try:
        return page.evaluate("""() => {
            const chat = document.querySelector('.chat.active') || document.querySelector('.chat.can-click-date') || document.querySelector('.chat');
            if (!chat) return { exists: false, peerId: '', title: '', hash: window.location.hash || '' };
            const titleEl = chat.querySelector('.chat-info .peer-title');
            const peerEl = chat.hasAttribute('data-peer-id')
                ? chat
                : chat.querySelector('.chat-info .peer-title[data-peer-id], .chat-info [data-peer-id]');
            const bubblesCount = chat.querySelectorAll('.bubble:not(.service)').length;
            return {
                exists: true,
                peerId: peerEl ? (peerEl.getAttribute('data-peer-id') || '') : '',
                title: titleEl ? titleEl.innerText.trim() : '',
                hash: window.location.hash || '',
                bubblesCount: bubblesCount
            };
        }""")
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise
        return {"exists": False, "peerId": "", "title": "", "hash": "", "bubblesCount": 0}


def _dismiss_telegram_prompts(page):
    """Закрывает модалки перехода в десктоп-клиент и нажимает View/Join если требуется."""
    try:
        cancel_btn = page.query_selector(
            'button:has-text("Stay in Web"), button:has-text("Open in Web"), '
            'button:has-text("Cancel"), button:has-text("Отмена")'
        )
        if cancel_btn and cancel_btn.is_visible():
            cancel_btn.click()
            page.wait_for_timeout(800)
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise

    try:
        join_btn = page.query_selector(
            '.chat.active button:has-text("View Channel"), .chat.active button:has-text("Просмотреть"), '
            '.chat.active button:has-text("Join"), .chat.active button:has-text("Вступить"), '
            '.chat.active button:has-text("Subscribe"), .chat.active button:has-text("Подписаться")'
        )
        if join_btn and join_btn.is_visible():
            join_btn.click()
            page.wait_for_timeout(1800)
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise

    try:
        if not find_writable_chat_input(page):
            send_msg_btn = (
                page.query_selector('button:has-text("Send Message")')
                or page.query_selector('button:has-text("Написать")')
                or page.query_selector('.profile-action-button')
            )
            if send_msg_btn and send_msg_btn.is_visible():
                send_msg_btn.click()
                page.wait_for_timeout(1200)
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise


def open_telegram_channel(page, clean_target: str, ch_label: str) -> tuple[bool, str]:
    """
    Надёжно открывает нужный канал/группу в Telegram Web K (публичный, инвайт или приватный t.me/c/<id>)
    и проверяет, что активный чат (.chat.active) действительно переключился.
    """
    prev_meta = _get_active_chat_meta(page)
    prev_peer = prev_meta.get("peerId", "")
    prev_title = prev_meta.get("title", "")

    target_info = parse_telegram_channel_target(clean_target)
    kind = target_info.get("kind") or ("invite" if clean_target.startswith("+") else "public")
    norm_target = target_info.get("channel_target") or target_info.get("target") or clean_target
    target_low = norm_target.lower()
    is_invite = kind == "invite"
    is_private = kind == "private"
    peer_id_target = target_info.get("peer_id", "")
    web_hash = target_info.get("web_hash") or (
        f"#{norm_target}" if is_invite else f"#@{norm_target}"
    )
    display_target = (
        f"t.me/c/{target_info.get('private_id')}"
        if is_private and target_info.get("private_id")
        else (norm_target if is_invite else f"@{norm_target}")
    )

    switched = False

    if kind == "public":
        search_input = page.query_selector("input.input-search-input")
        if search_input and search_input.is_visible():
            try:
                search_input.click()
                search_input.fill("")
                page.keyboard.type(f"@{norm_target}", delay=20)
                page.wait_for_timeout(2000)

                results = page.query_selector_all(
                    ".search-super-content .chatlist-chat, .sidebar-header ~ div .chatlist-chat, .chatlist-chat"
                )
                for res in results:
                    if not res.is_visible():
                        continue
                    r_txt = res.inner_text().lower().replace("\n", " ")
                    r_href = (res.get_attribute("href") or "").lower()
                    if target_low in r_txt or target_low in r_href:
                        res.click()
                        page.wait_for_timeout(2200)
                        _dismiss_telegram_prompts(page)
                        switched = True
                        break

                clear_btn = page.query_selector(".input-search .input-search-clear, .sidebar-header .btn-icon.tgico-close")
                if clear_btn and clear_btn.is_visible():
                    try:
                        clear_btn.click()
                        page.wait_for_timeout(300)
                    except Exception:
                        pass
            except Exception as e_search:
                if browser_resilience.is_renderer_crash_error(e_search):
                    raise
                print(f"Поиск @{norm_target} через строку поиска: {e_search}")

    if not switched:
        if is_private and peer_id_target:
            ch_el = (
                page.query_selector(f'.chatlist-chat[data-peer-id="{peer_id_target}"]')
                or page.query_selector(f'.chatlist-chat[href="{web_hash}"]')
            )
        else:
            ch_el = (
                page.query_selector(f'.chatlist-chat:has-text("{norm_target}")')
                or page.query_selector(f'.chatlist-chat:has-text("{ch_label}")')
            )
        if ch_el and ch_el.is_visible():
            try:
                ch_el.click()
                page.wait_for_timeout(2200)
                _dismiss_telegram_prompts(page)
                switched = True
            except Exception as e_click:
                if browser_resilience.is_renderer_crash_error(e_click):
                    raise
                switched = False

    cur_meta = _get_active_chat_meta(page)
    if is_private:
        still_same_chat = (
            switched
            and prev_meta.get("exists")
            and bool(prev_peer)
            and cur_meta.get("peerId") == prev_peer
            and prev_peer != peer_id_target
        )
    else:
        still_same_chat = (
            switched
            and prev_meta.get("exists")
            and cur_meta.get("peerId") == prev_peer
            and cur_meta.get("title") == prev_title
            and target_low not in (prev_title or "").lower()
            and target_low not in (cur_meta.get("hash") or "").lower()
        )

    if not switched or not cur_meta.get("exists") or still_same_chat:
        tg_url = f"https://web.telegram.org/k/{web_hash}"
        print(f"Чистый переход по ссылке: {tg_url}")
        try:
            page.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
            page.goto(tg_url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(3500)
            _dismiss_telegram_prompts(page)
        except Exception as e_nav:
            if browser_resilience.is_renderer_crash_error(e_nav):
                raise
            return False, f"Ошибка перехода к {tg_url}: {e_nav}"

    for _ in range(8):
        cur_meta = _get_active_chat_meta(page)
        if cur_meta.get("exists") and (
            cur_meta.get("bubblesCount", 0) > 0
            or cur_meta.get("title")
            or (is_private and peer_id_target and cur_meta.get("peerId") == peer_id_target)
        ):
            break
        page.wait_for_timeout(600)

    if not cur_meta.get("exists"):
        return False, f"Активный чат для {display_target} не открылся в Telegram Web"

    if (
        is_private
        and not cur_meta.get("title")
        and cur_meta.get("bubblesCount", 0) == 0
        and cur_meta.get("peerId") != peer_id_target
    ):
        return False, f"Приватный канал/группа {display_target} не найден(а) в Telegram Web (проверьте подписку)"

    toast_el = page.query_selector(".toast")
    if toast_el and toast_el.is_visible():
        toast_txt = (toast_el.inner_text() or "").strip()
        if any(err_w in toast_txt.lower() for err_w in ["not found", "не найден", "invalid", "expired"]):
            return False, f"Telegram вернул ошибку: {toast_txt}"

    if is_private:
        if (
            prev_meta.get("exists")
            and prev_peer
            and cur_meta.get("peerId") == prev_peer
            and cur_meta.get("peerId") != peer_id_target
        ):
            return False, f"Не удалось переключиться со старого чата '{prev_title}' на {display_target}"
    elif (
        prev_meta.get("exists")
        and prev_peer
        and cur_meta.get("peerId") == prev_peer
        and cur_meta.get("title") == prev_title
        and not is_invite
        and f"@{target_low}" not in (cur_meta.get("hash") or "").lower()
        and target_low not in (cur_meta.get("title") or "").lower()
    ):
        return False, f"Не удалось переключиться со старого чата '{prev_title}' на @{norm_target}"

    return True, cur_meta.get("title") or ch_label


def _scroll_to_bottom_and_load_period(page, tg_period: str, max_scroll_ups: int = 4):
    """Прокручивает активный чат вниз к свежим постам и при необходимости подгружает чуть вверх."""
    try:
        go_down = page.query_selector(".chat.active .bubbles-go-down")
        if go_down and go_down.is_visible():
            go_down.click()
            page.wait_for_timeout(1200)
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise

    try:
        page.evaluate("""() => {
            const chat = document.querySelector('.chat.active') || document.querySelector('.chat');
            if (!chat) return;
            const scroller = chat.querySelector('.bubbles .scrollable, .bubbles-inner');
            if (scroller) scroller.scrollTop = scroller.scrollHeight;
        }""")
        page.wait_for_timeout(1200)
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            raise

    p_str = str(tg_period).lower().strip()
    want_more = p_str == "all" or (p_str.replace(".", "", 1).isdigit() and float(p_str) >= 1)
    if not want_more:
        return

    for _ in range(max_scroll_ups):
        try:
            oldest_info = page.evaluate("""() => {
                const chat = document.querySelector('.chat.active') || document.querySelector('.chat');
                if (!chat) return null;
                const scroller = chat.querySelector('.bubbles .scrollable');
                if (!scroller || scroller.scrollTop <= 5) return { atTop: true };
                const firstDate = chat.querySelector('.bubble.service.is-date');
                const firstBubble = chat.querySelector('.bubble:not(.service)');
                return {
                    atTop: false,
                    group_date: firstDate ? firstDate.innerText.trim() : '',
                    timestamp: firstBubble ? (firstBubble.getAttribute('data-timestamp') || '') : '',
                    time_title: firstBubble && firstBubble.querySelector('.time') ? (firstBubble.querySelector('.time').getAttribute('title') || '') : ''
                };
            }""")
            if not oldest_info or oldest_info.get("atTop"):
                break
            if not is_telegram_post_within_period(oldest_info, tg_period):
                break
            page.evaluate("""() => {
                const chat = document.querySelector('.chat.active') || document.querySelector('.chat');
                const scroller = chat ? chat.querySelector('.bubbles .scrollable') : null;
                if (scroller) scroller.scrollTop = Math.max(0, scroller.scrollTop - 1800);
            }""")
            page.wait_for_timeout(1000)
        except Exception as e:
            if browser_resilience.is_renderer_crash_error(e):
                raise
            break


def _compute_real_msg_id(mid: str) -> int:
    """Конвертирует Telegram Web K data-mid в реальный server message_id."""
    if not mid or not str(mid).lstrip("-").isdigit():
        return 0
    val = int(mid)
    if val <= 0:
        return 0
    if val > TG_MID_OFFSET:
        return val - TG_MID_OFFSET
    return val


def extract_channel_posts(page, clean_target: str, max_posts: int = 80) -> list[dict]:
    """Извлекает посты строго из .chat.active с датами из разделителей, автором и ссылками."""
    raw_posts = page.evaluate("""(maxPosts) => {
        const chat = document.querySelector('.chat.active') || document.querySelector('.chat.can-click-date') || document.querySelector('.chat');
        if (!chat) return [];

        chat.querySelectorAll('a[href^="mailto:"]').forEach(a => {
            a.onclick = (e) => { e.preventDefault(); e.stopPropagation(); return false; };
        });

        const bubbles = chat.querySelectorAll('.bubble');
        let currentDateHeader = '';
        const results = [];

        for (const b of bubbles) {
            if (b.classList.contains('service')) {
                if (b.classList.contains('is-date') || b.querySelector('.service-msg')) {
                    const dTxt = (b.innerText || '').trim();
                    if (dTxt) currentDateHeader = dTxt;
                }
                continue;
            }
            if (b.classList.contains('is-out')) continue;

            const textEl = b.querySelector('.bubble-content') || b.querySelector('.message, .text-content');
            if (!textEl) continue;

            // Клонируем всю карточку сообщения без служебных блоков времени, реакций и кнопок
            const clone = textEl.cloneNode(true);
            clone.querySelectorAll('.time, .message-time, .bubble-time, .reactions, .replies, .reply-markup').forEach(n => n.remove());
            const text = (clone.innerText || '').trim();

            const btns = Array.from(b.querySelectorAll('button, a.reply-markup-button, a[href]'))
                .map(a => ({
                    text: (a.innerText || '').trim(),
                    href: a.getAttribute('href') || ''
                }))
                .filter(item => item.href && !item.href.startsWith('tg://search_hashtag'));

            const hasExternalLink = btns.some(item => item.href.startsWith('http') || item.href.startsWith('mailto:'));
            if (text.length < 15 && !hasExternalLink) continue;

            const timeEl = b.querySelector('.time, .message-time, .bubble-time');
            let timeText = '';
            let timeTitle = '';
            if (timeEl) {
                timeTitle = timeEl.getAttribute('title') || '';
                const tInner = timeEl.querySelector('.time-inner');
                if (tInner) {
                    const tClone = tInner.cloneNode(true);
                    tClone.querySelectorAll('.post-views, .views, .tgico').forEach(n => n.remove());
                    timeText = (tClone.innerText || '').trim();
                } else {
                    const tClone = timeEl.cloneNode(true);
                    tClone.querySelectorAll('.post-views, .views, .tgico').forEach(n => n.remove());
                    timeText = (tClone.innerText || '').trim();
                }
            }

            const ts = b.getAttribute('data-timestamp') || b.getAttribute('data-time') || '';
            const mid = b.getAttribute('data-mid') || '';
            if (mid && /^-?\\d+$/.test(mid) && parseInt(mid, 10) <= 0) continue;

            let sender = '';
            const senderEl = b.querySelector('.name .peer-title, .bubble-title .peer-title, .peer-title');
            if (senderEl) {
                sender = (senderEl.innerText || '').trim();
            }

            results.push({
                mid: mid,
                text: text,
                time_text: timeText,
                time_title: timeTitle,
                group_date: currentDateHeader,
                timestamp: ts,
                sender: sender,
                buttons: btns
            });
        }
        return results.slice(-maxPosts);
    }""", max_posts)

    target_info = parse_telegram_channel_target(clean_target)
    norm_target = target_info.get("channel_target") or target_info.get("target") or clean_target
    post_url_prefix = target_info.get("post_url_prefix")
    if post_url_prefix is None:
        is_invite = norm_target.startswith("+")
        post_url_prefix = "" if is_invite else f"https://t.me/{norm_target}"

    for post in raw_posts:
        mid = str(post.get("mid") or "").strip()
        real_id = _compute_real_msg_id(mid)
        post["real_msg_id"] = real_id
        post["post_hash"] = (
            f"tg://@{norm_target}/{mid}"
            if mid
            else f"tg://@{norm_target}/{hashlib.md5((post.get('text') or '')[:120].encode()).hexdigest()}"
        )
        post["post_link"] = (
            f"{post_url_prefix}/{real_id}"
            if (post_url_prefix and real_id > 0)
            else post["post_hash"]
        )
    return raw_posts


def _enqueue_and_log_vacancy(
    post: dict,
    clean_target: str,
    ch_label: str,
    title: str,
    company: str,
    score: int,
    lang: str,
    verdict: str,
    cover_letter: str,
    pdf_path: str,
    ready_contacts: dict,
    skip_reason: str,
    raw_contacts: dict,
    applied_hashes: set,
    queued_vac_urls: set,
    contacted_tgs: set,
    contacted_emails: set,
    contacted_ext_urls: set,
    processed_vacancies: set,
) -> tuple[bool, bool]:
    """Сохраняет контакты вакансии в multichannel_queue (source='telegram') или фиксирует причину пропуска."""
    post_hash = post["post_hash"]
    post_link = post["post_link"]
    c_norm = company.lower().strip()
    t_norm = title.lower().strip()

    tgs = ready_contacts.get("tg_contacts", [])
    ems = ready_contacts.get("emails", [])
    exts = ready_contacts.get("ext_urls", [])

    if tgs or ems or exts:
        queued_item = {
            "vac_url": post_link,
            "title": title,
            "company": company,
            "score": score,
            "lang": lang,
            "verdict": verdict,
            "cover_letter": cover_letter,
            "pdf_path": pdf_path,
            "telegrams": tgs,
            "emails": ems,
            "external_urls": exts,
        }
        try:
            inserted = db.enqueue_multichannel_items([queued_item], source="telegram")
            for u in exts:
                contacted_ext_urls.add(u.lower().rstrip("/"))
            for tg in tgs:
                contacted_tgs.add(tg.lower().lstrip("@"))
            for em in ems:
                contacted_emails.add(em.lower().strip())
            applied_hashes.add(post_hash)
            applied_hashes.add(post_link)
            queued_vac_urls.add(post_link)
            if c_norm and t_norm:
                processed_vacancies.add((c_norm, t_norm))

            print(
                f"[Очередь Отложенных] '{title}' ({company}) сохранено (записей: {inserted}): "
                f"Telegram={len(tgs)}, Email={len(ems)}, ATS={len(exts)} | {post_link}"
            )
            streamer = get_active_streamer()
            if streamer:
                streamer.update(
                    action=f"В отложенные: {title[:32]} ({company[:20]})",
                    url=post_link,
                    title=f"{title} - {company}",
                    score=score if score > 0 else None,
                )
            return True, False
        except Exception as e_q:
            print(f"Ошибка добавления '{title}' в multichannel_queue: {e_q}")
            return False, False

    if skip_reason:
        print(f"[Пропуск отклика]: {skip_reason}")
        applied_hashes.add(post_hash)
        applied_hashes.add(post_link)
        if c_norm and t_norm:
            processed_vacancies.add((c_norm, t_norm))
        db.mark_telegram_posts_seen([{
            "post_key": post_hash,
            "channel": clean_target,
            "post_link": post_link,
            "reason": f"already_contacted:{skip_reason}",
        }])
        log_application(
            platform=f"Telegram (@{clean_target})",
            title=title,
            company=company,
            url=post_link,
            score=score,
            lang=lang,
            status="ПРОПУЩЕНО",
            reason=f"Пропуск отклика: {skip_reason}",
            verdict=verdict,
        )
        return False, True

    has_max = (
        any("max.ru" in str(u).lower() for u in (raw_contacts.get("other") or []))
        or "мессенджер max" in (post.get("text") or "").lower()
    )
    reason_key = "max_messenger" if has_max else "no_contacts"
    applied_hashes.add(post_hash)
    applied_hashes.add(post_link)
    db.mark_telegram_posts_seen([{
        "post_key": post_hash,
        "channel": clean_target,
        "post_link": post_link,
        "reason": reason_key,
    }])
    log_application(
        platform=f"Telegram (@{clean_target})",
        title=title,
        company=company,
        url=post_link,
        score=score,
        lang=lang,
        status="ПРОПУЩЕНО",
        reason="Мессенджер MAX недоступен соискателю" if has_max else "Контакты рекрутера не найдены",
        verdict=verdict,
    )
    return False, has_max


def get_telegram_substages_config() -> tuple[list, list]:
    """Читает сохранённый порядок и список подэтапов-каналов Telegram из stages_settings.json.

    Дефолтных каналов нет: у нового пользователя список пуст, пока каналы не добавлены
    вручную через интерфейс (POST /api/stages/telegram/substage).
    """
    try:
        settings_path = os.path.abspath("./stages_settings.json")
        if os.path.exists(settings_path):
            with open(settings_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            tg_conf = st.get("telegram", {})
            raw_subs = tg_conf.get("substages")
            if isinstance(raw_subs, list) and raw_subs:
                clean_subs = [
                    s for s in raw_subs
                    if s.get("id") != "telegram_ats" and s.get("channel_type") != "ats"
                ]
                order = tg_conf.get("substages_order") or [
                    s.get("substage_id") or s.get("id") for s in clean_subs
                ]
                return order, clean_subs
    except Exception:
        pass
    return [], []


def _notify_telegram_event(title: str, message: str):
    """Отправляет нативное уведомление ОС о важном событии в Telegram-чате."""
    try:
        from ats.captcha_solver import notify_macos
        notify_macos(title, message, min_interval_sec=0.0)
    except Exception:
        pass


def _compute_chat_block_hash(text: str) -> str:
    """Вычисляет детерминированный SHA-256 хэш текста блока сообщений."""
    clean = " ".join((text or "").replace("\xa0", " ").strip().split())
    return hashlib.sha256(clean.encode("utf-8")).hexdigest() if clean else ""


def _resolve_telegram_peer_type_with_hydration(page) -> tuple[str, str]:
    """Определяет тип чата, при гидратации поля ввода даёт Telegram Web K до 2 сек."""
    peer_type, peer_reason = detect_telegram_chat_peer_type(page)
    if peer_type == "restricted" and peer_reason.startswith("Поле ввода недоступно"):
        try:
            has_hydrating_input = page.evaluate("""() => {
                const chat = document.querySelector('.chat.active') || document.querySelector('.chat');
                if (!chat) return false;
                const inp = chat.querySelector('.input-message-input, div.editable-message-text');
                if (!inp) return false;
                const plates = chat.querySelectorAll('.bottom-fixed-plate, .chat-input-control');
                for (const p of plates) {
                    const st = window.getComputedStyle(p);
                    if (p.offsetParent !== null && st.display !== 'none' && st.visibility !== 'hidden') return false;
                }
                return true;
            }""")
        except Exception as e:
            if browser_resilience.is_renderer_crash_error(e):
                raise
            has_hydrating_input = False

        if has_hydrating_input:
            for _ in range(4):
                page.wait_for_timeout(500)
                peer_type, peer_reason = detect_telegram_chat_peer_type(page)
                if peer_type != "restricted" or not peer_reason.startswith("Поле ввода недоступно"):
                    break
                if find_writable_chat_input(page):
                    break
    return peer_type, peer_reason


def _format_telegram_messages_for_llm(msgs: list[dict], chat_title: str, include_mid: bool = False) -> str:
    """Форматирует сообщения Telegram для промпта анализатора диалога с отметками [Вы] и цитатами."""
    lines = []
    for m in msgs:
        date_label = m.get("date_label") or ""
        mid = str(m.get("mid") or "").strip()
        if m.get("is_out"):
            header = f"[Вы | {date_label}]" if date_label else "[Вы]"
        else:
            sender = (m.get("sender") or chat_title or "Собеседник").strip()
            parts = [sender]
            if date_label:
                parts.append(date_label)
            if include_mid and mid:
                parts.append(f"mid={mid}")
            header = "[" + " | ".join(parts) + "]"

        reply_prefix = ""
        if m.get("reply_to_text") or m.get("reply_to_author"):
            r_who = "ваше сообщение" if m.get("reply_to_me") else (m.get("reply_to_author") or "сообщение")
            r_snip = (m.get("reply_to_text") or "").replace("\n", " ")[:120]
            reply_prefix = f"[в ответ на {r_who}: «{r_snip}»] "

        lines.append(f"{header}: {reply_prefix}{(m.get('text') or '').strip()}")
    return "\n".join(lines)


def _filter_unhandled_incoming_messages(
    messages: list[dict],
    tg_period: str,
    curr_state: dict,
    curr_qa_hash: str,
) -> tuple[list[dict], int]:
    """
    Возвращает (new_incoming_messages, last_out_idx).
    Берёт только входящие сообщения после последнего исходящего [Вы] (и новее уже обработанного mid).
    """
    last_out_idx = -1
    for i, m in enumerate(messages):
        if m.get("is_out"):
            last_out_idx = i

    if last_out_idx == len(messages) - 1:
        return [], last_out_idx

    tail = messages[last_out_idx + 1 :]
    tail_incoming = [
        m for m in tail
        if not m.get("is_out") and is_telegram_post_within_period(m, tg_period)
    ]
    if not tail_incoming:
        return [], last_out_idx

    stored_mid = str((curr_state or {}).get("last_incoming_mid") or "").strip()
    stored_hash = str((curr_state or {}).get("last_incoming_hash") or "").strip()
    is_llm_err = bool((curr_state or {}).get("llm_error"))
    qa_changed_pending = (
        bool(curr_qa_hash)
        and curr_qa_hash != (curr_state or {}).get("qa_hash")
        and (curr_state or {}).get("status") in ("unknown_question", "interview")
    )

    if stored_mid and not is_llm_err and not qa_changed_pending:
        mids_in_tail = [str(m.get("mid") or "").strip() for m in tail_incoming]
        if stored_mid in mids_in_tail:
            pos = len(mids_in_tail) - 1 - mids_in_tail[::-1].index(stored_mid)
            tail_incoming = tail_incoming[pos + 1 :]
        elif stored_mid.lstrip("-").isdigit():
            stored_mid_int = int(stored_mid)
            filtered = []
            for m in tail_incoming:
                m_mid = str(m.get("mid") or "").strip()
                if m_mid.lstrip("-").isdigit():
                    if int(m_mid) > stored_mid_int:
                        filtered.append(m)
                else:
                    filtered.append(m)
            tail_incoming = filtered

    if not tail_incoming:
        return [], last_out_idx

    if stored_hash and not is_llm_err and not qa_changed_pending:
        block_hash = _compute_chat_block_hash("\n".join(m.get("text") or "" for m in tail_incoming))
        if block_hash and block_hash == stored_hash:
            return [], last_out_idx

    return tail_incoming, last_out_idx


def _process_telegram_chat_dialogue(
    page,
    clean_target: str,
    open_info: str,
    peer_type: str,
    tg_period: str,
    streamer,
    llm_client,
    model_name: str,
    resume_text: str,
    candidate_cfg: dict,
    chat_states: dict,
) -> dict:
    """
    Анализирует личный чат или группу Telegram на предмет личного рабочего обращения с вопросом.
    При необходимости формирует ответ по резюме и qa_answers.json (без повтора прошлых фраз) и отправляет его.
    """
    if not find_writable_chat_input(page):
        return {"handled": False, "replied": False, "status": "read_only"}

    messages = extract_telegram_chat_messages(page, max_messages=50)
    if not messages:
        return {"handled": False, "replied": False, "status": "empty"}

    cand_aliases = {
        str(candidate_cfg.get(k) or "").strip().lower().lstrip("@")
        for k in ("name", "name_en", "telegram")
        if candidate_cfg.get(k)
    } - {""}
    for m in messages:
        r_auth = (m.get("reply_to_author") or "").strip().lower().lstrip("@")
        if r_auth and any(alias in r_auth or r_auth in alias for alias in cand_aliases if len(alias) >= 3):
            m["reply_to_me"] = True

    state_key = f"tg_chat:@{clean_target.lower()}"
    curr_state = chat_states.get(state_key) or {}
    qa_cfg = load_qa_answers()
    curr_qa_hash = get_qa_answers_hash()

    new_incoming, last_out_idx = _filter_unhandled_incoming_messages(
        messages=messages,
        tg_period=tg_period,
        curr_state=curr_state,
        curr_qa_hash=curr_qa_hash,
    )
    if not new_incoming:
        print(f"[@{clean_target}] Новых неотвеченных сообщений для диалога нет.")
        return {"handled": True, "replied": False, "status": "unchanged"}

    new_incoming = new_incoming[-12:]
    first_new_idx = messages.index(new_incoming[0])
    prior_messages = messages[max(0, first_new_idx - 25) : first_new_idx]

    prior_chat_text = _format_telegram_messages_for_llm(prior_messages, chat_title=open_info, include_mid=False)
    incoming_text = _format_telegram_messages_for_llm(new_incoming, chat_title=open_info, include_mid=True)
    last_in_msg = new_incoming[-1]
    last_in_mid = str(last_in_msg.get("mid") or "").strip()
    incoming_hash = _compute_chat_block_hash("\n".join(m.get("text") or "" for m in new_incoming))
    last_snippet = (last_in_msg.get("text") or "").replace("\n", " ")[:180]
    now_iso = datetime.now().isoformat()

    print(f"[@{clean_target}] Анализ диалога ({peer_type}, новых сообщений: {len(new_incoming)})...")
    if streamer:
        streamer.update(action=f"Анализ чата @{clean_target}", url=page.url, title=f"Telegram: {open_info}")

    analysis = analyze_and_reply_telegram_chat(
        client=llm_client,
        model_name=model_name,
        chat_title=open_info,
        chat_handle=clean_target,
        peer_type=peer_type,
        incoming_messages_text=incoming_text,
        full_chat_text=prior_chat_text,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
        candidate_cfg=candidate_cfg,
        auto_learn=False,
    )

    if analysis.get("llm_error"):
        print(f"[Сбой LLM] Диалог @{clean_target} оставлен для повторной проверки: {analysis.get('reason')}")
        return {"handled": False, "replied": False, "status": "llm_error"}

    base_state = {
        "url": state_key,
        "chat_id": clean_target,
        "platform": "Telegram",
        "company": open_info or f"@{clean_target}",
        "title": f"Telegram ({peer_type}): @{clean_target}",
        "last_checked_at": now_iso,
        "last_incoming_hash": incoming_hash,
        "last_incoming_text": last_snippet,
        "last_msg_snippet": last_snippet,
        "last_msg_time": last_in_msg.get("date_label") or "",
        "last_incoming_mid": last_in_mid,
        "qa_hash": curr_qa_hash,
        "llm_error": False,
        "chat_type": peer_type,
    }

    if not analysis.get("is_work_related"):
        reason = analysis.get("reason") or "сообщения не относятся к рабочим вопросам"
        print(f"[@{clean_target}] Не относится к работе ({reason}) — пропускаем.")
        base_state.update({"status": "ignored_non_work", "notes": reason})
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": False, "status": "ignored_non_work"}

    if not analysis.get("is_addressed_to_me"):
        reason = analysis.get("reason") or "нет личного обращения к кандидату"
        print(f"[@{clean_target}] Личного обращения к кандидату нет ({reason}).")
        base_state.update({"status": "ignored_not_addressed", "notes": reason})
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": False, "status": "ignored_not_addressed"}

    if analysis.get("is_rejection"):
        reason = analysis.get("reason") or "отказ в переписке"
        print(f"[@{clean_target}] Определён отказ: {reason}")
        base_state.update({"status": "rejected", "notes": reason})
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": False, "status": "rejected"}

    if (analysis.get("is_interview_or_meeting") or analysis.get("is_unknown_question")) and not analysis.get("needs_reply"):
        q_sum = analysis.get("question_summary") or analysis.get("reason") or "Требуется внимание кандидата"
        st_name = "interview" if analysis.get("is_interview_or_meeting") else "unknown_question"
        t_info = parse_telegram_channel_target(clean_target)
        tg_url = t_info.get("post_url_prefix") or f"https://t.me/{clean_target}"
        chat_web_hash = t_info.get("web_hash") or f"#@{clean_target}"
        db.add_bot_interview({
            "company": open_info or f"@{clean_target}",
            "vacancy": f"Telegram ({peer_type}): @{clean_target}",
            "url": tg_url,
            "chat_url": f"https://web.telegram.org/k/{chat_web_hash}",
            "chat_id": clean_target,
            "message": last_in_msg.get("text") or "",
            "reason": q_sum,
            "timestamp": now_iso,
        })
        print(f"[@{clean_target}] Сохранено во вкладку «Интервью»: {q_sum}")
        _notify_telegram_event("Telegram Требуется внимание", f"{open_info}: {q_sum[:70]}")
        base_state.update({"status": st_name, "notes": q_sum})
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": False, "status": st_name}

    if analysis.get("is_canned_ack") and not analysis.get("has_question"):
        reason = analysis.get("reason") or "сообщение без вопроса"
        print(f"[@{clean_target}] Вопросов нет ({reason}) — ответ не требуется.")
        base_state.update({"status": "waiting", "notes": reason})
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": False, "status": "waiting"}

    if analysis.get("needs_reply") and (analysis.get("reply_text") or "").strip():
        reply_text = analysis["reply_text"].strip()
        q_summary = (analysis.get("question_summary") or "Вопрос HR в Telegram").strip()
        prev_out_text = (messages[last_out_idx].get("text") or "").strip() if last_out_idx >= 0 else ""
        stored_out_text = (curr_state.get("last_outgoing_text") or "").strip()
        if reply_text == prev_out_text or reply_text == stored_out_text:
            print(f"[@{clean_target}] Сформированный ответ совпал с уже отправленным — пропуск повтора.")
            base_state.update({"status": "replied", "notes": q_summary, "last_outgoing_text": reply_text})
            db.save_chat_state(state_key, base_state)
            chat_states[state_key] = base_state
            return {"handled": True, "replied": False, "status": "duplicate_reply_skipped"}

        print(f"[@{clean_target}] Вопрос: {q_summary}")
        print(f"[@{clean_target}] Отправляем ответ: \"{reply_text}\"")
        if streamer:
            streamer.update(action=f"Ответ в @{clean_target}", url=page.url, title=f"Telegram: {open_info}")

        ok_send, send_msg = send_text_reply_on_active_telegram_chat(page, reply_text, target_label=f"@{clean_target}")
        if not ok_send:
            print(f"[@{clean_target}] Не удалось отправить ответ: {send_msg}")
            return {"handled": False, "replied": False, "status": "send_failed"}

        print(f"[@{clean_target}] Ответ отправлен и подтверждён в чате!")
        db.log_employer_question(q_summary, reply_text, source="telegram_chat")
        if analysis.get("covered_by_existing_qa") is not True:
            try:
                core_llm.auto_learn_and_save_qa_answer(
                    llm_client,
                    model_name,
                    q_summary,
                    reply_text,
                    candidate_cfg=candidate_cfg,
                    qa_cfg=qa_cfg,
                )
            except Exception:
                pass
        _notify_telegram_event("Telegram Ответ отправлен", f"{open_info}: {q_summary[:70]}")
        base_state.update({
            "status": "replied",
            "notes": q_summary,
            "last_outgoing_text": reply_text,
        })
        db.save_chat_state(state_key, base_state)
        chat_states[state_key] = base_state
        return {"handled": True, "replied": True, "status": "replied"}

    reason = analysis.get("reason") or "ответ не требуется"
    base_state.update({"status": "waiting", "notes": reason})
    db.save_chat_state(state_key, base_state)
    chat_states[state_key] = base_state
    return {"handled": True, "replied": False, "status": "waiting"}


def process_telegram_channel(
    page,
    context,
    ch_target: str,
    ch_label: str,
    tg_period: str,
    streamer,
    cfg: dict,
    applied_hashes: set,
    queued_vac_urls: set,
    contacted_tgs: set,
    contacted_emails: set,
    contacted_ext_urls: set,
    processed_vacancies: set,
    contacts_cache: dict,
    llm_client,
    model_name: str,
    resume_text: str,
    candidate_cfg: dict,
    min_score: int,
    default_pdf_ru: str,
    default_pdf_en: str,
    chat_states: dict | None = None,
    reply_stats: dict | None = None,
) -> tuple[int, int, int]:
    """Обрабатывает канал/группу/личный чат Telegram: отвечает на личные рабочие вопросы и собирает вакансии."""
    print("\n" + "=" * 65)
    print(f"Обработка канала/группы Telegram: {ch_label} ({ch_target})")
    print("=" * 65)

    queued_cnt, skp_cnt, prc_cnt = 0, 0, 0
    target_info = parse_telegram_channel_target(ch_target)
    clean_target = target_info.get("channel_target") or target_info.get("target") or ""
    if not clean_target:
        return 0, 0, 0

    page = ensure_active_page(context, page, streamer=streamer)
    if not page:
        return 0, 0, 0

    ok_open, open_info = open_telegram_channel(page, clean_target, ch_label)
    if not ok_open:
        print(f"Пропуск {ch_label}: {open_info}")
        return 0, 0, 0

    print(f"Открыт чат: '{open_info}' (@{clean_target})")
    if streamer:
        streamer.update(action=f"Просмотр: {ch_label}", url=page.url, title=f"Telegram: {open_info}")

    _scroll_to_bottom_and_load_period(page, tg_period)

    peer_type, _ = _resolve_telegram_peer_type_with_hydration(page)
    if peer_type in ("user", "group") and find_writable_chat_input(page):
        states_map = chat_states if chat_states is not None else db.get_chat_states()
        dialogue_res = _process_telegram_chat_dialogue(
            page=page,
            clean_target=clean_target,
            open_info=open_info,
            peer_type=peer_type,
            tg_period=tg_period,
            streamer=streamer,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            candidate_cfg=candidate_cfg,
            chat_states=states_map,
        )
        if reply_stats is not None and dialogue_res.get("replied"):
            reply_stats["replied"] = reply_stats.get("replied", 0) + 1
        if peer_type == "user":
            return queued_cnt, skp_cnt, prc_cnt

    posts = extract_channel_posts(page, clean_target)
    print(f"Извлечено {len(posts)} сообщений из @{clean_target}.")

    fresh_unseen = []
    old_cnt = 0
    already_seen_cnt = 0
    for post in reversed(posts):
        if not is_telegram_post_within_period(post, tg_period):
            skp_cnt += 1
            old_cnt += 1
            continue

        p_hash = post["post_hash"]
        p_link = post["post_link"]
        if p_hash in applied_hashes or p_link in applied_hashes or p_link in queued_vac_urls:
            already_seen_cnt += 1
            continue

        fresh_unseen.append(post)

    print(f"@{clean_target}: извлечено {len(posts)} (новых: {len(fresh_unseen)}, в истории: {already_seen_cnt}, старше {tg_period} дн.: {old_cnt})")
    if not fresh_unseen:
        return queued_cnt, skp_cnt, prc_cnt

    for batch_start in range(0, len(fresh_unseen), TRIAGE_BATCH_SIZE):
        batch = fresh_unseen[batch_start : batch_start + TRIAGE_BATCH_SIZE]
        triage_payload = [
            {
                "index": idx,
                "text": p.get("text", ""),
                "links": p.get("buttons", []),
                "sender": p.get("sender", ""),
            }
            for idx, p in enumerate(batch)
        ]

        print(f"[Пакетный LLM-фильтр] Классифицируем пачку из {len(batch)} сообщений...")
        triage_res = llm_triage_telegram_posts(
            client=llm_client,
            model_name=model_name,
            posts_batch=triage_payload,
            channel_label=ch_label,
        )

        if triage_res.get("is_error"):
            print(f"[Сбой LLM] Пакетная классификация не выполнена: {triage_res.get('error')}. Сообщения не помечаются отклонёнными.")
            continue

        triage_by_idx = {}
        for item in triage_res.get("items", []):
            if isinstance(item, dict) and item.get("index") is not None:
                try:
                    triage_by_idx[int(item["index"])] = item
                except Exception:
                    pass

        seen_to_persist = []
        for idx, post in enumerate(batch):
            t_item = triage_by_idx.get(idx)
            if not t_item:
                continue

            if not t_item.get("is_vacancy"):
                applied_hashes.add(post["post_hash"])
                applied_hashes.add(post["post_link"])
                seen_to_persist.append({
                    "post_key": post["post_hash"],
                    "channel": clean_target,
                    "post_link": post["post_link"],
                    "reason": (t_item.get("reason") or "not_vacancy"),
                })
                continue

            prc_cnt += 1
            title = (t_item.get("title") or "").strip() or "Вакансия"
            company = (t_item.get("company") or "").strip() or ch_label
            needs_external_fetch = bool(t_item.get("needs_external_fetch"))

            c_norm = company.lower().strip()
            t_norm = title.lower().strip()
            if c_norm and t_norm and company != ch_label and (c_norm, t_norm) in processed_vacancies:
                print(f"[Дубль] '{title}' ({company}) — уже обработана ранее.")
                applied_hashes.add(post["post_hash"])
                applied_hashes.add(post["post_link"])
                seen_to_persist.append({
                    "post_key": post["post_hash"],
                    "channel": clean_target,
                    "post_link": post["post_link"],
                    "reason": f"duplicate:{company}:{title}",
                })
                skp_cnt += 1
                continue

            btn_urls = [
                (b.get("href") or "").lower().rstrip("/")
                for b in post.get("buttons", [])
                if (b.get("href") or "").startswith("http")
            ]

            print("-" * 55)
            print(f"[@{clean_target}] Вакансия: {title} ({company}) | {post['post_link']}")

            social_skip = ("t.me/", "telegram.me/", "max.ru", "vk.com/", "youtube.com/", "instagram.com/", "ok.ru/", "dzen.ru/")
            if needs_external_fetch and any(
                (b.get("href") or "").startswith("http")
                and not any(sd in (b.get("href") or "").lower() for sd in social_skip)
                for b in post.get("buttons", [])
            ):
                print("[Короткий анонс со ссылкой] Извлекаем внешние ссылки для оценки и отклика в очереди ATS...")
                raw_contacts = extract_contacts(
                    text=post.get("text", ""),
                    buttons=post.get("buttons", []),
                    client=llm_client,
                    model_name=model_name,
                    candidate_cfg=candidate_cfg,
                    title=title,
                    company=company,
                    sender=post.get("sender", ""),
                    post_url=post["post_link"],
                )
                if raw_contacts.get("is_error"):
                    continue

                ready_contacts, skip_reason = filter_and_dedupe_contacts(
                    contacts=raw_contacts,
                    clean_target=clean_target,
                    ch_label=ch_label,
                    contacts_cache=contacts_cache,
                    contacted_tgs=contacted_tgs,
                    contacted_emails=contacted_emails,
                    contacted_ext_urls=contacted_ext_urls,
                )
                if ready_contacts["ext_urls"]:
                    lang = detect_language(post.get("text", ""))
                    pdf_path = default_pdf_en if lang == "en" else default_pdf_ru
                    ok_q, skp_q = _enqueue_and_log_vacancy(
                        post=post,
                        clean_target=clean_target,
                        ch_label=ch_label,
                        title=title,
                        company=company,
                        score=0,
                        lang=lang,
                        verdict="Короткий Telegram-анонс: оценка будет выполнена при открытии внешней ссылки",
                        cover_letter="",
                        pdf_path=pdf_path,
                        ready_contacts={"tg_contacts": [], "emails": [], "ext_urls": ready_contacts["ext_urls"]},
                        skip_reason=skip_reason,
                        raw_contacts=raw_contacts,
                        applied_hashes=applied_hashes,
                        queued_vac_urls=queued_vac_urls,
                        contacted_tgs=contacted_tgs,
                        contacted_emails=contacted_emails,
                        contacted_ext_urls=contacted_ext_urls,
                        processed_vacancies=processed_vacancies,
                    )
                    if ok_q:
                        queued_cnt += 1
                    elif skp_q:
                        skp_cnt += 1
                    continue

            analysis = analyze_vacancy(llm_client, model_name, title, company, post.get("text", ""), resume_text)
            score = analysis.get("fit_score")
            verdict = analysis.get("verdict", "")
            lang = analysis.get("language") or detect_language(post.get("text", ""))

            if analysis.get("is_error") or score is None:
                print(f"[Сбой нейросети] Вакансия '{title}' не проанализирована: {verdict}. Инцидент зарегистрирован в реестре ошибок.")
                continue

            print(f"Оценка: {score}/10 | Вердикт: {verdict} | Язык: {lang.upper()}")

            if score < min_score:
                print(f"Пропуск (скор {score} < {min_score})")
                applied_hashes.add(post["post_hash"])
                applied_hashes.add(post["post_link"])
                if c_norm and t_norm and company != ch_label:
                    processed_vacancies.add((c_norm, t_norm))
                seen_to_persist.append({
                    "post_key": post["post_hash"],
                    "channel": clean_target,
                    "post_link": post["post_link"],
                    "reason": f"low_score:{score}/10_min_{min_score}",
                })
                log_application(
                    platform=f"Telegram (@{clean_target})",
                    title=title,
                    company=company,
                    url=post["post_link"],
                    score=score,
                    lang=lang,
                    status="ПРОПУЩЕНО",
                    reason=f"Скор {score}/10 < {min_score}",
                    verdict=verdict,
                )
                skp_cnt += 1
                continue

            print("Вакансия подходит! Извлекаем контакты рекрутера через LLM...")
            raw_contacts = extract_contacts(
                text=post.get("text", ""),
                buttons=post.get("buttons", []),
                client=llm_client,
                model_name=model_name,
                candidate_cfg=candidate_cfg,
                title=title,
                company=company,
                sender=post.get("sender", ""),
                post_url=post["post_link"],
            )
            if raw_contacts.get("is_error"):
                print("[Сбой нейросети] Не удалось извлечь контакты — пропускаем без записи отказа.")
                continue

            ready_contacts, skip_reason = filter_and_dedupe_contacts(
                contacts=raw_contacts,
                clean_target=clean_target,
                ch_label=ch_label,
                contacts_cache=contacts_cache,
                contacted_tgs=contacted_tgs,
                contacted_emails=contacted_emails,
                contacted_ext_urls=contacted_ext_urls,
            )

            ai_letter = (analysis.get("cover_letter") or "").strip()
            if ai_letter and len(ai_letter) > 25:
                chosen_letter = ensure_vacancy_in_cover_letter(ai_letter, title, lang=lang)
            else:
                fallback_letter = cfg.get("cover_letters", {}).get(lang, cfg.get("cover_letters", {}).get("ru", ""))
                chosen_letter = format_custom_cover_letter(fallback_letter, lang=lang, vacancy_title=title)
            pdf_path = default_pdf_en if lang == "en" else default_pdf_ru

            ok_q, skp_q = _enqueue_and_log_vacancy(
                post=post,
                clean_target=clean_target,
                ch_label=ch_label,
                title=title,
                company=company,
                score=score,
                lang=lang,
                verdict=verdict,
                cover_letter=chosen_letter,
                pdf_path=pdf_path,
                ready_contacts=ready_contacts,
                skip_reason=skip_reason,
                raw_contacts=raw_contacts,
                applied_hashes=applied_hashes,
                queued_vac_urls=queued_vac_urls,
                contacted_tgs=contacted_tgs,
                contacted_emails=contacted_emails,
                contacted_ext_urls=contacted_ext_urls,
                processed_vacancies=processed_vacancies,
            )
            if ok_q:
                queued_cnt += 1
            elif skp_q:
                skp_cnt += 1

        if seen_to_persist:
            db.mark_telegram_posts_seen(seen_to_persist)

    return queued_cnt, skp_cnt, prc_cnt


def run_telegram_channel_with_recovery(
    page,
    context,
    *,
    ch_target: str,
    ch_label: str,
    tg_period: str,
    streamer,
    cfg: dict,
    applied_hashes: set,
    queued_vac_urls: set,
    contacted_tgs: set,
    contacted_emails: set,
    contacted_ext_urls: set,
    processed_vacancies: set,
    contacts_cache: dict,
    llm_client,
    model_name: str,
    resume_text: str,
    candidate_cfg: dict,
    min_score: int,
    default_pdf_ru: str,
    default_pdf_en: str,
    chat_states: dict | None = None,
    reply_stats: dict | None = None,
):
    """Запускает обработку канала/чата с зондом живости и восстановлением вкладки при краше рендерера."""
    if page is None or page.is_closed() or page_renderer_is_crashed(page):
        print(f"[Telegram Web] Вкладка недоступна перед {ch_label} — восстанавливаю новой вкладкой.")
        page = ensure_active_page(context, page, streamer=streamer)
        if page is None:
            print(f"[Telegram Web] Не удалось восстановить вкладку для {ch_label} — пропускаю канал.")
            return None, 0, 0, 0
        try:
            page.wait_for_selector(".chatlist-chat, a.chatlist-chat", timeout=15000)
        except Exception:
            pass

    def _run_once(active_page):
        return process_telegram_channel(
            page=active_page,
            context=context,
            ch_target=ch_target,
            ch_label=ch_label,
            tg_period=tg_period,
            streamer=streamer,
            cfg=cfg,
            applied_hashes=applied_hashes,
            queued_vac_urls=queued_vac_urls,
            contacted_tgs=contacted_tgs,
            contacted_emails=contacted_emails,
            contacted_ext_urls=contacted_ext_urls,
            processed_vacancies=processed_vacancies,
            contacts_cache=contacts_cache,
            llm_client=llm_client,
            model_name=model_name,
            resume_text=resume_text,
            candidate_cfg=candidate_cfg,
            min_score=min_score,
            default_pdf_ru=default_pdf_ru,
            default_pdf_en=default_pdf_en,
            chat_states=chat_states,
            reply_stats=reply_stats,
        )

    try:
        q, s, p_cnt = _run_once(page)
        return page, q, s, p_cnt
    except Exception as e:
        if browser_resilience.is_renderer_crash_error(e):
            print(f"[Telegram Web] Краш рендерера при обработке {ch_label} — восстанавливаю вкладку и повторяю канал.")
            page = recover_page_after_renderer_crash(context, page, target_url=TG_ROOT_URL, streamer=streamer)
            if page is None:
                print(f"[Telegram Web] Не удалось восстановить вкладку после краша на {ch_label}.")
                return None, 0, 0, 0
            try:
                page.wait_for_selector(".chatlist-chat, a.chatlist-chat", timeout=15000)
            except Exception:
                pass
            try:
                q, s, p_cnt = _run_once(page)
                return page, q, s, p_cnt
            except Exception as e_retry:
                print(f"[Telegram Web] Повторная ошибка на {ch_label} после восстановления: {e_retry}")
                if browser_resilience.is_renderer_crash_error(e_retry):
                    page = recover_page_after_renderer_crash(context, page, target_url=TG_ROOT_URL, streamer=streamer)
                return page, 0, 0, 0

        print(f"[Telegram Web] Ошибка обработки {ch_label}: {e}")
        page = ensure_active_page(context, page, streamer=streamer)
        return page, 0, 0, 0


def load_telegram_seen_hashes(history: list, queued_vac_urls: set) -> set:
    """Собирает единое множество обработанных постов Telegram из истории, очереди и таблицы telegram_seen_posts."""
    hashes = set(
        item.get("url") for item in history
        if isinstance(item, dict) and item.get("url")
    )
    hashes |= set(queued_vac_urls or set())
    hashes |= db.get_seen_telegram_post_keys()
    return hashes


def run_telegram_job_agent():
    parser = argparse.ArgumentParser(description="Сканер вакансий в каналах и группах Telegram.")
    parser.add_argument("--period", type=str, default="3", help="Период поиска сообщений в днях или 'all'")
    parser.add_argument("--channel", type=str, default=None, help="Запуск одного канала/группы")
    parser.add_argument("--dry-run", action="store_true", help="Режим проверки без закрытия браузера")
    parser.add_argument("--headless", action="store_true", default=None, help="Запуск в headless-режиме")
    parser.add_argument("--headful", action="store_true", help="Запуск с видимым окном")
    args, _ = parser.parse_known_args()

    tg_period = args.period
    print("=" * 70)
    print("ЗАПУСК СКАНЕРА TELEGRAM (Пакетный LLM-анализ -> Отложенные сообщения)")
    print(f"Период поиска сообщений: {tg_period} (дней/режим)")
    print("=" * 70)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Telegram каналы")

    cfg = load_json(CONFIG_PATH)
    if args.dry_run:
        cfg["dry_run"] = True

    history = db.get_all_vacancies()
    contacts_cache = load_telegram_contacts_cache()
    queued_vac_urls = db.get_queued_vac_urls("telegram")

    applied_hashes = load_telegram_seen_hashes(history, queued_vac_urls)

    contacted_tgs = set()
    contacted_emails = set()
    contacted_ext_urls = set()
    processed_vacancies = set()

    for item in history:
        if not isinstance(item, dict):
            continue
        st = (item.get("status") or "").lower()
        rs = (item.get("reason") or "").lower()

        c = (item.get("company") or "").lower().strip()
        t = (item.get("title") or "").lower().strip()
        if c and t:
            processed_vacancies.add((c, t))

        is_real_application = (
            any(k in st for k in ["успешно", "applied", "сообщение отправлено", "отправлен"])
            or any(k in rs for k in ["сообщение успешно отправлено", "ранее успешно отправлен"])
        )
        if is_real_application:
            for tg in (item.get("tg_contacts") or []):
                if tg:
                    contacted_tgs.add(tg.lower().lstrip("@"))
            for em in (item.get("emails") or []):
                if em:
                    contacted_emails.add(em.lower())
            for eu in (item.get("ext_urls") or []):
                if eu:
                    val = eu[1] if isinstance(eu, (list, tuple)) and len(eu) > 1 else str(eu)
                    contacted_ext_urls.add(val.lower().rstrip("/"))

    for handle, c_val in contacts_cache.items():
        if isinstance(c_val, dict) and c_val.get("status") in ["applied", "dialogue_exists"]:
            contacted_tgs.add(handle.lower().lstrip("@"))

    active_q_targets = db.get_active_queue_targets()
    contacted_tgs |= active_q_targets.get("telegram", set())
    contacted_emails |= active_q_targets.get("email", set())
    contacted_ext_urls |= active_q_targets.get("ats", set())

    print(
        f"История: {len(applied_hashes)} постов/очереди, {len(contacted_tgs)} контактов TG, "
        f"{len(contacted_emails)} emails, {len(processed_vacancies)} вакансий"
    )

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
    resume_text = cfg.get("resume", "")
    candidate_cfg = cfg.get("candidate", {})
    min_score = cfg.get("min_fit_score", 7)

    from core.llm import get_candidate_cv_path
    default_pdf_ru = get_candidate_cv_path("ru", cfg)
    default_pdf_en = get_candidate_cv_path("en", cfg)

    processed_count = 0
    queued_count = 0
    skipped_count = 0
    chat_states = db.get_chat_states()
    reply_stats = {"replied": 0}

    enabled_channels: list = []
    if not args.channel:
        _, sub_channels = get_telegram_substages_config()
        enabled_channels = [c for c in sub_channels if c.get("enabled", True)]
        if not enabled_channels:
            print("[Telegram] Список каналов пуст — добавьте каналы через интерфейс. Этап пропущен.")
            sys.exit(0)

    cleanup_stale_singleton_lock(TG_USER_DATA_DIR)
    if args.headful:
        is_headless = False
    elif args.headless is True:
        is_headless = True
    else:
        is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"

    with sync_playwright() as p:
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
            context.route("mailto:*", lambda route: route.abort())
        except Exception:
            pass
        page = context.pages[0] if context.pages else context.new_page()
        active_page_ref = {"page": page}

        try:
            from auth.auth_verifier import inject_platform_cookies
            inject_platform_cookies(context)
        except Exception:
            pass

        def on_extra_page(p_extra):
            if getattr(context, "_recovering_page", False) or getattr(p_extra, "_is_intentional", False):
                return
            try:
                curr = getattr(p_extra, "url", "") or ""
                if "telegram.org" in curr:
                    return
            except Exception:
                pass
            if p_extra != active_page_ref["page"] and not p_extra.is_closed():
                try:
                    p_extra.close()
                except Exception:
                    pass

        context.on("page", on_extra_page)

        Stealth(iframe_content_window=False).apply_stealth_sync(page)
        streamer = BrowserStreamer(stage_name="Telegram Web")
        streamer.attach(page, context)
        streamer.update(action="Загрузка Telegram Web K...", url="https://web.telegram.org/k/")

        print("\n Загрузка Telegram Web K...")
        page.goto("https://web.telegram.org/k/", wait_until="domcontentloaded", timeout=40000)
        time.sleep(3)

        try:
            page.wait_for_selector(
                ".chatlist-chat, a.chatlist-chat, .login_form, .auth-form, #auth-pages, .qr-container, .login-qr",
                timeout=15000,
            )
        except Exception:
            pass

        chats = page.query_selector_all(".chatlist-chat, a.chatlist-chat")
        if not chats:
            qr_or_login = page.query_selector(".login_form, .auth-form, #auth-pages, .qr-container, .login-qr")
            if qr_or_login:
                streamer.update(action="Требуется авторизация в Telegram Web (отсканируйте QR-код справа)", url=page.url)
                print("[Telegram Web] Требуется авторизация! Отсканируйте QR-код справа (ожидание до 60 сек)...")
                for _ in range(60):
                    time.sleep(1)
                    chats = page.query_selector_all(".chatlist-chat, a.chatlist-chat")
                    if chats:
                        print("Авторизация в Telegram Web успешно выполнена!")
                        break

            if not chats:
                print("[AUTH_REQUIRED] telegram")
                print("Чаты не обнаружены. Требуется авторизация в Telegram Web — нажмите «Логин» рядом с этапом!")
                context.close()
                sys.exit(3)

        print("Telegram Web успешно подключен!")

        if args.channel:
            ch_target = args.channel.strip()
            print(f"\n [Одиночный запуск канала] Обработка: {ch_target}")
            page, q, s, p_cnt = run_telegram_channel_with_recovery(
                page=page,
                context=context,
                ch_target=ch_target,
                ch_label=ch_target,
                tg_period=tg_period,
                streamer=streamer,
                cfg=cfg,
                applied_hashes=applied_hashes,
                queued_vac_urls=queued_vac_urls,
                contacted_tgs=contacted_tgs,
                contacted_emails=contacted_emails,
                contacted_ext_urls=contacted_ext_urls,
                processed_vacancies=processed_vacancies,
                contacts_cache=contacts_cache,
                llm_client=llm_client,
                model_name=model_name,
                resume_text=resume_text,
                candidate_cfg=candidate_cfg,
                min_score=min_score,
                default_pdf_ru=default_pdf_ru,
                default_pdf_en=default_pdf_en,
                chat_states=chat_states,
                reply_stats=reply_stats,
            )
            active_page_ref["page"] = page
            queued_count += q
            skipped_count += s
            processed_count += p_cnt
        else:
            for ch_info in enabled_channels:
                ch_target = ch_info.get("channel_target") or ch_info.get("substage_id") or ch_info.get("id", "")
                ch_label = ch_info.get("name") or ch_target
                if not ch_target:
                    continue

                page, q, s, p_cnt = run_telegram_channel_with_recovery(
                    page=page,
                    context=context,
                    ch_target=ch_target,
                    ch_label=ch_label,
                    tg_period=tg_period,
                    streamer=streamer,
                    cfg=cfg,
                    applied_hashes=applied_hashes,
                    queued_vac_urls=queued_vac_urls,
                    contacted_tgs=contacted_tgs,
                    contacted_emails=contacted_emails,
                    contacted_ext_urls=contacted_ext_urls,
                    processed_vacancies=processed_vacancies,
                    contacts_cache=contacts_cache,
                    llm_client=llm_client,
                    model_name=model_name,
                    resume_text=resume_text,
                    candidate_cfg=candidate_cfg,
                    min_score=min_score,
                    default_pdf_ru=default_pdf_ru,
                    default_pdf_en=default_pdf_en,
                    chat_states=chat_states,
                    reply_stats=reply_stats,
                )
                active_page_ref["page"] = page
                queued_count += q
                skipped_count += s
                processed_count += p_cnt

        if cfg.get("dry_run", False) and not is_headless and sys.stdin.isatty():
            print("\n [DRY RUN] Браузер сохранён открытым. Нажмите [Enter] для закрытия...")
            try:
                input()
            except (EOFError, KeyboardInterrupt):
                pass

        try:
            context.close()
        except Exception:
            pass

    counts_tg = db.get_queue_counts("telegram")
    replied_count = reply_stats.get("replied", 0)
    print("\n" + "=" * 70)
    print("ЗАВЕРШЕН СБОР ВАКАНСИЙ И ОБРАБОТКА ЧАТОВ В TELEGRAM")
    print(
        f"Проверено вакансий: {processed_count} | Добавлено в отложенные: {queued_count} "
        f"| Ответов в чатах: {replied_count} | Пропущено: {skipped_count}"
    )
    print(
        f"[Отложенные сообщения] Всего ожидает по источнику Telegram: "
        f"Telegram={counts_tg.get('telegram', 0)}, Email={counts_tg.get('email', 0)}, ATS={counts_tg.get('ats', 0)}."
    )
    print("=" * 70)


if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        run_telegram_job_agent()
