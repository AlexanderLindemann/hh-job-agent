#!/usr/bin/env python3
"""
gmail_inbox_agent.py — Автономный агент обработки почты Gmail соискателя:
1. ВХОДЯЩИЕ (Inbox):
   - Анализирует каждое входящее письмо через LLM (qwen/qwen3.5-9b).
   - Если отказ по вакансии -> перемещает на ярлык "Отказ" и архивирует (удаляет из Входящих).
   - Если автоподтверждение получения отклика -> перемещает на ярлык "Ожидание" (не оставляя во Входящих).
   - Если просят резюме / стандартный вопрос -> отвечает с CV (PDF) и перемещает в "Ожидание".
   - Если нейросеть не уверена / нестандартный вопрос / выбор слотов на интервью ->
     перемещает на ярлык "Внимание" и отправляет macOS уведомление.

2. ИСХОДЯЩИЕ И НАПОМИНАНИЯ (Follow-up & Silent Rejection):
   - Проверяет отправленные отклики:
     * Если прошло 5-7 дней без ответа -> отправляет ровно 1 тактичный Follow-up в ту же ветку и присваивает ярлык "Ожидание".
     * Если прошло >= 14 дней (или 7 дней после Follow-up) в тишине ->
       автоматически присваивает ярлык "Отказ" как молчаливый отказ (Ghosting).
"""

import os
import sys
import re
import json
import time
import hashlib
import argparse
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.llm import get_llm_client, safe_chat_completion, parse_general_json
from ats.captcha_solver import notify_macos
from core.browser_streamer import BrowserStreamer, update_stream, get_active_streamer
from core.browser_resilience import patch_playwright_resilience
from auth.auth_verifier import (
    launch_auth_browser,
    inject_platform_cookies,
    auto_handle_google_account_chooser,
    cleanup_stale_singleton_lock as auth_cleanup_lock
)
from core import db

patch_playwright_resilience()

CONFIG_PATH = os.path.abspath("./config.json")

LABEL_REJECTION = "Отказ"
LABEL_ATTENTION = "Внимание"
LABEL_WAITING = "Ожидание"

MONTH_MAP = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "май": 5, "мая": 5, "июн": 6,
    "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12
}

def load_json(path, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения {path}: {e}")

def load_processed_threads() -> dict:
    """Загружает обработанные цепочки писем из SQLite."""
    try:
        return db.get_gmail_threads()
    except Exception as e:
        print(f"Ошибка чтения gmail_threads из SQLite: {e}")
        return {}

def save_processed_thread(thread_id: str, entry: dict):
    """Сохраняет состояние одной цепочки писем в SQLite."""
    try:
        db.save_gmail_thread(thread_id, entry)
    except Exception as e:
        print(f"Ошибка сохранения цепочки {thread_id} в SQLite: {e}")

def save_processed_threads(cache: dict):
    """Массово сохраняет словарь обработанных цепочек писем в SQLite."""
    try:
        db.save_gmail_threads(cache)
    except Exception as e:
        print(f"Ошибка сохранения gmail_threads в SQLite: {e}")

def _normalize_gmail_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())

def _compute_row_signatures(sender: str, subject: str, snippet: str) -> tuple[str, str]:
    s_norm = _normalize_gmail_text(sender).lower()
    subj_norm = _normalize_gmail_text(subject).lower()
    snip_norm = _normalize_gmail_text(snippet).lower()
    row_sig = "row_" + hashlib.md5(f"{s_norm}|{subj_norm}|{snip_norm}".encode("utf-8")).hexdigest()[:16]
    content_sig = "cnt_" + hashlib.md5(f"{s_norm}|{subj_norm}".encode("utf-8")).hexdigest()[:16]
    return row_sig, content_sig

def _get_own_emails(cfg: dict = None) -> set:
    from core.llm import get_candidate_own_identifiers
    own_ids = get_candidate_own_identifiers(cfg=cfg)
    return set(own_ids.get("emails") or set())


def _is_own_sender(sender_str: str, cfg: dict = None) -> bool:
    s_low = (sender_str or "").strip().lower()
    if not s_low:
        return False
    own_emails = _get_own_emails(cfg)
    if any(em in s_low for em in own_emails):
        return True
    return s_low in {"я", "me"}

def _build_gmail_cache_index(cache: dict) -> dict:
    """Строит индекс быстрого поиска по row_thread_id, last_msg_id и row_sig до открытия письма."""
    index = {
        "by_row_tid": {},
        "by_last_msg_id": {},
        "by_row_sig": {},
        "by_content_sig": {},
    }
    for tid, data in (cache or {}).items():
        _index_cache_entry(index, tid, data)
    return index

def _index_cache_entry(index: dict, tid: str, data: dict):
    if not tid or not isinstance(data, dict):
        return
    rtids = []
    if data.get("row_thread_id"):
        rtids.append(str(data["row_thread_id"]).strip())
    for item in (data.get("row_thread_ids") or []):
        s = str(item or "").strip()
        if s and s not in rtids:
            rtids.append(s)
    for rtid in rtids:
        index["by_row_tid"][rtid] = tid
    if data.get("last_msg_id"):
        index["by_last_msg_id"][str(data["last_msg_id"]).strip()] = tid
    if data.get("row_sig"):
        index["by_row_sig"][str(data["row_sig"]).strip()] = tid
    if data.get("content_sig") and (
        data.get("is_ephemeral_ad") or str(tid).isdigit() or str(tid).startswith("ad_")
    ):
        index["by_content_sig"][str(data["content_sig"]).strip()] = tid

def _lookup_cached_thread(cache: dict, index: dict, row_info: dict) -> tuple[str | None, dict | None]:
    for rtid in (row_info.get("row_thread_ids") or []):
        if rtid in cache:
            return rtid, cache[rtid]
        mapped = index["by_row_tid"].get(rtid)
        if mapped and mapped in cache:
            return mapped, cache[mapped]
    lmid = row_info.get("last_msg_id") or ""
    if lmid:
        mapped = index["by_last_msg_id"].get(lmid)
        if mapped and mapped in cache:
            return mapped, cache[mapped]
    rsig = row_info.get("row_sig") or ""
    if rsig:
        mapped = index["by_row_sig"].get(rsig)
        if mapped and mapped in cache:
            return mapped, cache[mapped]
    if not row_info.get("row_thread_ids"):
        csig = row_info.get("content_sig") or ""
        if csig:
            mapped = index["by_content_sig"].get(csig)
            if mapped and mapped in cache:
                return mapped, cache[mapped]
    return None, None

def _update_cache_entry(cache: dict, index: dict, thread_id: str, updates: dict, persist: bool = True) -> dict:
    existing = dict(cache.get(thread_id) or {})
    merged_rtids = []
    for val in (
        list(existing.get("row_thread_ids") or [])
        + ([existing.get("row_thread_id")] if existing.get("row_thread_id") else [])
        + list(updates.get("row_thread_ids") or [])
        + ([updates.get("row_thread_id")] if updates.get("row_thread_id") else [])
    ):
        s = str(val or "").strip()
        if s and s not in merged_rtids:
            merged_rtids.append(s)
    existing.update(updates)
    if merged_rtids:
        existing["row_thread_ids"] = merged_rtids
        existing["row_thread_id"] = merged_rtids[0]
    if not existing.get("processed_at"):
        existing["processed_at"] = datetime.now().isoformat()
    cache[thread_id] = existing
    _index_cache_entry(index, thread_id, existing)
    if persist:
        save_processed_thread(thread_id, existing)
    return existing

def _row_metadata_updates(row_info: dict, num_msgs: int = None, last_sender: str = None, body_hash: str = None, is_unread: bool = False) -> dict:
    upd = {
        "sender": row_info.get("sender_name") or "",
        "subject": row_info.get("subject") or "",
        "snippet": row_info.get("snippet") or "",
        "date_title": row_info.get("date_title") or "",
        "msg_count": int(row_info.get("msg_count") or 1),
        "is_unread": bool(is_unread),
        "row_sig": row_info.get("row_sig") or "",
        "content_sig": row_info.get("content_sig") or "",
    }
    if row_info.get("row_thread_ids"):
        upd["row_thread_ids"] = list(row_info["row_thread_ids"])
        upd["row_thread_id"] = row_info["row_thread_ids"][0]
    if row_info.get("last_msg_id"):
        upd["last_msg_id"] = row_info["last_msg_id"]
    if num_msgs is not None:
        upd["num_msgs"] = int(num_msgs)
        upd["msg_count"] = max(upd["msg_count"], int(num_msgs))
    if last_sender:
        upd["last_sender"] = last_sender
    if body_hash:
        upd["body_hash"] = body_hash
    return upd

def extract_gmail_row_info(row) -> dict:
    """Извлекает идентификаторы цепочки и сигналы активности из строки Gmail tr.zA за один evaluate."""
    info = row.evaluate("""(tr) => {
        const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
        const rowThreadIds = [];
        const seenTid = new Set();
        const addTid = (v) => {
            const s = (v || '').trim();
            if (s && !seenTid.has(s)) {
                seenTid.add(s);
                rowThreadIds.push(s);
            }
        };
        const tidAttrs = ['data-legacy-thread-id', 'data-thread-perm-id', 'data-thread-id'];
        for (const attr of tidAttrs) {
            addTid(tr.getAttribute(attr));
            tr.querySelectorAll('[' + attr + ']').forEach(el => addTid(el.getAttribute(attr)));
        }

        let lastMsgId = '';
        const msgAttrs = ['data-legacy-last-message-id', 'data-last-message-id', 'data-legacy-message-id', 'data-message-id'];
        for (const attr of msgAttrs) {
            const v = (tr.getAttribute(attr) || '').trim();
            if (v) { lastMsgId = v; break; }
            const sub = tr.querySelector('[' + attr + ']');
            if (sub) {
                const sv = (sub.getAttribute(attr) || '').trim();
                if (sv) { lastMsgId = sv; break; }
            }
        }

        const isUnread = tr.classList.contains('zE');

        const senderParts = [];
        const seenSender = new Set();
        tr.querySelectorAll('.yW .zF, .yW .yP, .yW span[email]').forEach(el => {
            const t = norm(el.innerText || el.textContent);
            if (t && !seenSender.has(t)) {
                seenSender.add(t);
                senderParts.push(t);
            }
        });
        if (!senderParts.length) {
            tr.querySelectorAll('.zF, .bA4 span').forEach(el => {
                const t = norm(el.innerText || el.textContent);
                if (t && !seenSender.has(t)) {
                    seenSender.add(t);
                    senderParts.push(t);
                }
            });
        }
        let senderName = senderParts.join(', ');
        if (!senderName) {
            const yw = tr.querySelector('.yW');
            senderName = yw ? norm(yw.innerText || yw.textContent) : '';
        }
        if (!senderName) senderName = 'Unknown';

        const senderEmails = [];
        const seenEmails = new Set();
        tr.querySelectorAll('span[email]').forEach(el => {
            const em = (el.getAttribute('email') || '').trim().toLowerCase();
            if (em && !seenEmails.has(em)) {
                seenEmails.add(em);
                senderEmails.push(em);
            }
        });

        let msgCount = 1;
        const cntEl = tr.querySelector('.bx0');
        if (cntEl) {
            const digits = (cntEl.innerText || cntEl.textContent || '').replace(/\\D+/g, '');
            if (digits) {
                const parsed = parseInt(digits, 10);
                if (!Number.isNaN(parsed) && parsed > 0) msgCount = parsed;
            }
        }

        const subjEl = tr.querySelector('.bog') || tr.querySelector('.bqe') || tr.querySelector('.y6');
        const subject = subjEl ? norm(subjEl.innerText || subjEl.textContent) : '';

        const snipEl = tr.querySelector('.y2');
        const snippet = snipEl ? norm(snipEl.innerText || snipEl.textContent) : '';

        const dateEl = tr.querySelector('.xW.xY') || tr.querySelector('.xW') || tr.querySelector('td.xW span');
        const dateStr = dateEl ? norm(dateEl.innerText || dateEl.textContent) : '';

        const dateTitleEl = tr.querySelector('td.xW span[title], td.xW [aria-label], .xW[title]');
        const dateTitle = dateTitleEl ? norm(dateTitleEl.getAttribute('title') || dateTitleEl.getAttribute('aria-label')) : '';

        const isAd = Boolean(
            tr.querySelector('.ast, .aRv, [data-ad-id]') ||
            /^(Реклама|Ad)\\s*[·•]/i.test(subject)
        );

        return {
            row_thread_ids: rowThreadIds,
            row_thread_id: rowThreadIds[0] || '',
            last_msg_id: lastMsgId,
            is_unread: isUnread,
            sender_name: senderName,
            sender_emails: senderEmails,
            msg_count: msgCount,
            subject: subject,
            snippet: snippet,
            date_str: dateStr,
            date_title: dateTitle,
            is_ad: isAd,
        };
    }""")
    row_sig, content_sig = _compute_row_signatures(
        info.get("sender_name", ""),
        info.get("subject", ""),
        info.get("snippet", ""),
    )
    info["row_sig"] = row_sig
    info["content_sig"] = content_sig
    return info

def _has_thread_new_activity(row_info: dict, cached: dict) -> tuple[bool, bool]:
    """
    Определяет, появился ли новый ответ в уже учтённой цепочке.
    Возвращает (has_new_activity, should_sync_own_reply).
    """
    if not cached:
        return True, False

    if cached.get("awaiting_post_reply_sync"):
        expected_cnt = int(cached.get("msg_count") or 1)
        cur_cnt = int(row_info.get("msg_count") or 1)
        if row_info.get("is_unread") or cur_cnt > expected_cnt:
            return True, False
        own_prefix = _normalize_gmail_text(cached.get("own_reply_text") or "").lower()
        snip_norm = _normalize_gmail_text(row_info.get("snippet") or "").lower()
        snip_clean = re.sub(r"^[-—–:\s]+", "", snip_norm)
        if not own_prefix or not snip_clean or own_prefix[:25] in snip_clean or snip_clean[:25] in own_prefix:
            return False, True
        return True, False

    if row_info.get("last_msg_id") and cached.get("last_msg_id"):
        if str(row_info["last_msg_id"]) != str(cached["last_msg_id"]):
            return True, False

    if cached.get("msg_count") is not None and row_info.get("msg_count") is not None:
        if int(row_info["msg_count"]) > int(cached["msg_count"]):
            return True, False

    if row_info.get("is_unread") is True and cached.get("is_unread") is False:
        return True, False

    if row_info.get("snippet") and cached.get("snippet"):
        if _normalize_gmail_text(row_info["snippet"]) != _normalize_gmail_text(cached["snippet"]):
            return True, False

    if row_info.get("date_title") and cached.get("date_title"):
        if row_info["date_title"] != cached["date_title"]:
            return True, False

    return False, False

def _has_opened_thread_new_activity(
    row_info: dict,
    num_msgs: int,
    last_sender: str,
    body_hash: str,
    cached: dict,
    cfg: dict = None,
) -> bool:
    """Проверяет после открытия письма, появились ли новые сообщения по сравнению с кэшем (в т.ч. для старых записей БД)."""
    if not cached:
        return True
    if cached.get("body_hash"):
        if body_hash and body_hash != cached["body_hash"]:
            return True
        if cached.get("num_msgs") is not None and num_msgs > int(cached["num_msgs"]):
            return True
        return False

    status = cached.get("status")
    if status == "not_job_related":
        return bool(row_info.get("is_unread") and num_msgs > 1)
    if num_msgs > 1 and _is_own_sender(last_sender, cfg):
        return False
    if row_info.get("is_unread") or (num_msgs > 1 and status in ("waiting", "waiting_reply", "followed_up")):
        return True
    return False

def notify_user_macos(title, message):
    try:
        notify_macos(title, message)
    except Exception:
        pass

def cleanup_stale_singleton_lock(data_dir):
    for fname in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
        lock_file = os.path.join(data_dir, fname)
        if os.path.exists(lock_file) or os.path.islink(lock_file):
            try:
                os.remove(lock_file)
            except Exception:
                pass

def resolve_gmail_data_dir():
    """Определяет директорию профиля Chromium с активной сессией Gmail."""
    gm_dir = os.path.abspath("./gmail_browser_data")
    os.makedirs(gm_dir, exist_ok=True)
    return gm_dir

def extract_thread_id(url: str) -> str:
    """Извлекает уникальный thread ID из URL Gmail (например, FMfcgzQjgqT...)."""
    if not url:
        return ""
    if "#" in url:
        fragment = url.split("#")[-1]
        parts = [p for p in fragment.split("/") if p]
        if parts:
            last_part = parts[-1].split("?")[0]
            if (
                len(parts) >= 2
                and last_part.lower() not in ["inbox", "sent", "all", "starred", "trash", "spam"]
                and not re.match(r"^p\d+$", last_part.lower())
            ):
                return last_part
    return ""

def is_context_alive(context) -> bool:
    """Проверяет реальную доступность контекста Chromium через активный RPC-запрос."""
    if not context:
        return False
    try:
        context.cookies()
        return True
    except Exception:
        return False

def ensure_active_page(context, current_page=None):
    """
    Гарантирует наличие живой активной страницы Gmail,
    создавая новую при падении или закрытии страницы.
    """
    if not is_context_alive(context):
        return None

    try:
        if current_page and not current_page.is_closed():
            curr_u = getattr(current_page, "url", "") or ""
            if any(d in curr_u for d in ["mail.google.com", "accounts.google.com"]):
                streamer = get_active_streamer()
                if streamer and streamer.active_page != current_page:
                    streamer.attach(current_page, context)
                return current_page
            try:
                current_page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=25000)
                streamer = get_active_streamer()
                if streamer and streamer.active_page != current_page:
                    streamer.attach(current_page, context)
                return current_page
            except Exception:
                pass
    except Exception:
        pass

    try:
        for tab in context.pages:
            try:
                if not tab.is_closed() and any(d in getattr(tab, "url", "") for d in ["mail.google.com", "accounts.google.com"]):
                    streamer = get_active_streamer()
                    if streamer and streamer.active_page != tab:
                        streamer.attach(tab, context)
                    return tab
            except Exception:
                pass

        new_p = context.new_page()
        try:
            Stealth(iframe_content_window=False).apply_stealth_sync(new_p)
        except Exception:
            pass
        streamer = get_active_streamer()
        if streamer:
            streamer.attach(new_p, context)
        return new_p
    except Exception as e:
        print(f"[ensure_active_page] Ошибка восстановления страницы: {e}")
        return None

def respawn_gmail_session(p, data_dir, headless, streamer, target_hash="#inbox", old_context=None):
    """
    Выполняет полный перезапуск новой сессии браузера Gmail при сбое или падении процесса.
    """
    print(f"[Gmail Agent] Автовосстановление сессии браузера (цель: {target_hash})...")
    if old_context is not None:
        try:
            old_context.close()
        except Exception:
            pass
        time.sleep(0.8)

    try:
        auth_cleanup_lock(data_dir)
        cleanup_stale_singleton_lock(data_dir)
        new_ctx = launch_auth_browser(
            p,
            user_data_dir=data_dir,
            headless=headless,
            viewport={"width": 1080, "height": 1920},
            offscreen_mode=headless,
            prefer_system_chrome=True,
        )
        inject_platform_cookies(new_ctx, "https://mail.google.com")
        new_p = new_ctx.pages[0] if (new_ctx.pages and not new_ctx.pages[0].is_closed()) else new_ctx.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(new_p)
        if streamer:
            streamer.attach(new_p, new_ctx)
        target_url = f"https://mail.google.com/mail/u/0/{target_hash}"
        new_p.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        new_p.wait_for_timeout(2500)
        auto_handle_google_account_chooser(new_p)
        for _ in range(12):
            if _query_first_visible(new_p, ["div.D.E.G-atb", "h2.hP", "div.a3s.aiL", "tr.zA"]):
                break
            new_p.wait_for_timeout(500)
        if not is_context_alive(new_ctx) or new_p.is_closed():
            try:
                new_ctx.close()
            except Exception:
                pass
            return None, None
        return new_ctx, new_p
    except Exception as e_respawn:
        print(f"[Gmail Agent] Не удалось перезапустить сессию браузера: {e_respawn}")
        return None, None

def _query_first_visible(page, selectors: list, root=None):
    """Возвращает первый реально видимый элемент из списка селекторов (защита от скрытых дублей Gmail SPA)."""
    target = root or page
    if not target:
        return None
    for sel in selectors:
        try:
            els = target.query_selector_all(sel)
            for el in els:
                try:
                    if el.is_visible():
                        return el
                except Exception:
                    continue
        except Exception:
            continue
    return None

def _is_folder_list_url(curr_url: str, folder_hash: str) -> bool:
    """Проверяет, находится ли Gmail в списке писем папки (включая страницы пагинации /p2, /p3)."""
    if not curr_url or folder_hash not in curr_url:
        return False
    tail = curr_url.split(folder_hash, 1)[-1].split("?")[0].strip()
    return tail == "" or bool(re.match(r"^/p\d+$", tail))

def _ensure_gmail_folder_view(context, page, folder_hash: str, back_selectors: list):
    """Гарантирует возврат к указанному разделу Gmail (#inbox или #sent) и живую страницу."""
    page = ensure_active_page(context, page)
    if not page or page.is_closed() or not is_context_alive(context):
        return None

    try:
        curr_url = getattr(page, "url", "") or ""
        if _is_folder_list_url(curr_url, folder_hash):
            return page

        back_btn = _query_first_visible(page, back_selectors)
        if back_btn:
            try:
                back_btn.click()
                for _ in range(12):
                    page.wait_for_timeout(200)
                    curr_url = getattr(page, "url", "") or ""
                    if _is_folder_list_url(curr_url, folder_hash):
                        return page
            except Exception:
                pass

        if not page.is_closed():
            page.goto(f"https://mail.google.com/mail/u/0/{folder_hash}", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1000)
    except Exception as e:
        print(f"[ensure_{folder_hash.lstrip('#')}_view]: {e}")

    if not page or page.is_closed() or not is_context_alive(context):
        return None
    return page

def ensure_inbox_view(context, page):
    """Гарантирует возврат к списку писем во входящих."""
    return _ensure_gmail_folder_view(
        context,
        page,
        "#inbox",
        [
            ".G-atb [act='19']",
            "div[act='19'][role='button']",
            "div[title*='Назад к входящим' i]",
            "div[aria-label*='Назад к входящим' i]",
            "[data-tooltip*='Назад' i]",
        ],
    )

def ensure_sent_view(context, page):
    """Гарантирует возврат к разделу Отправленные."""
    return _ensure_gmail_folder_view(
        context,
        page,
        "#sent",
        [
            ".G-atb [act='19']",
            "div[act='19'][role='button']",
            "div[title*='Назад к' i]",
        ],
    )

def ensure_gmail_rows_with_recovery(
    p,
    context,
    page,
    data_dir: str,
    headless: bool,
    streamer,
    row_selector: str,
    target_hash: str = "#inbox",
    wait_polls: int = 8,
    max_respawns: int = 2,
):
    """
    Гарантирует живую сессию Gmail на целевой вкладке и безопасно получает список строк писем.
    При падении страницы/контекста (TargetClosedError) автоматически перезапускает сессию.
    Возвращает (context, page, rows, session_ok).
    """
    ensure_view_fn = ensure_sent_view if str(target_hash or "").startswith("#sent") else ensure_inbox_view

    for respawn_try in range(max_respawns + 1):
        page = ensure_view_fn(context, page)
        if not page or page.is_closed() or not is_context_alive(context):
            if respawn_try >= max_respawns or not p or not data_dir:
                return context, None, [], False
            print(f"[Gmail Agent] Обнаружен сбой сессии браузера ({target_hash}). Выполняем автовосстановление...")
            context, page = respawn_gmail_session(
                p, data_dir, headless, streamer, target_hash=target_hash, old_context=context
            )
            if not context or not page:
                return None, None, [], False
            continue

        if streamer:
            try:
                streamer.process_interactions(page)
            except Exception:
                pass

        rows = []
        session_broken = False
        try:
            raw_rows = page.query_selector_all(row_selector)
            rows = [r for r in raw_rows if r.is_visible()]
        except Exception as e_q:
            print(f"[Gmail Agent] Ошибка чтения списка писем ({target_hash}): {e_q}")
            session_broken = True

        if session_broken or not page or page.is_closed() or not is_context_alive(context):
            if respawn_try >= max_respawns or not p or not data_dir:
                return context, None, [], False
            print(f"[Gmail Agent] Страница/контекст закрыты при чтении {target_hash}. Перезапуск сессии...")
            context, page = respawn_gmail_session(
                p, data_dir, headless, streamer, target_hash=target_hash, old_context=context
            )
            if not context or not page:
                return None, None, [], False
            continue

        if not rows and wait_polls > 0:
            for _ in range(wait_polls):
                time.sleep(0.5)
                if not page or page.is_closed() or not is_context_alive(context):
                    session_broken = True
                    break
                try:
                    raw_rows = page.query_selector_all(row_selector)
                    rows = [r for r in raw_rows if r.is_visible()]
                    if rows:
                        break
                except Exception:
                    session_broken = True
                    break

            if session_broken:
                if respawn_try >= max_respawns or not p or not data_dir:
                    return context, None, [], False
                context, page = respawn_gmail_session(
                    p, data_dir, headless, streamer, target_hash=target_hash, old_context=context
                )
                if not context or not page:
                    return None, None, [], False
                continue

        return context, page, rows, True

    return context, page, [], False

def parse_gmail_date(txt: str, current_year: int = None) -> datetime:
    """Парсит дату из Gmail интерфейса (русский/английский форматы)."""
    if not txt:
        return None
    if current_year is None:
        current_year = datetime.now().year
    txt_low = txt.lower().strip()
    if re.match(r"^\d{1,2}:\d{2}(?:\s*[ap]m)?$", txt_low):
        return datetime.now()
    if "вчера" in txt_low or "yesterday" in txt_low:
        return datetime.now() - timedelta(days=1)
    m = re.search(r"(\d{1,2})\s+([а-яa-z]{3,4})\.?(?:\s+(\d{4}))?", txt_low)
    if m:
        day = int(m.group(1))
        mon_str = m.group(2)[:3]
        month = MONTH_MAP.get(mon_str, datetime.now().month)
        year = int(m.group(3)) if m.group(3) else current_year
        try:
            return datetime(year, month, day)
        except Exception:
            return None
    m_us = re.search(r"\b([a-z]{3,4})\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?", txt_low)
    if m_us and m_us.group(1)[:3] in MONTH_MAP:
        month = MONTH_MAP[m_us.group(1)[:3]]
        day = int(m_us.group(2))
        year = int(m_us.group(3)) if m_us.group(3) else current_year
        try:
            return datetime(year, month, day)
        except Exception:
            return None
    return None

def is_no_reply_email(email_str: str) -> bool:
    """Проверяет, является ли email служебным роботом, куда нельзя писать."""
    if not email_str:
        return True
    e_low = email_str.lower().strip()
    no_reply_keywords = [
        "no-reply", "noreply", "donotreply", "do-not-reply", "automated",
        "mailer-daemon", "bounce", "system", "notification", "security",
        "postmaster", "auto-reply", "autoreply", "google", "sentry", "vercel"
    ]
    return any(k in e_low for k in no_reply_keywords)

def build_followup_message(company: str, vacancy_title: str, is_en: bool = False) -> str:
    """Генерирует тактичное вежливое напоминание в ветку переписки по данным текущего кандидата."""
    from core.llm import get_candidate_own_identifiers
    own_ids = get_candidate_own_identifiers()
    clean_vac = vacancy_title.replace("Отклик на вакансию:", "").strip()
    clean_comp = f" в {company}" if company and company.lower() not in clean_vac.lower() else ""
    cand_name = (own_ids["name_en"] if is_en else own_ids["name_ru"]) or own_ids["name_en"] or own_ids["name_ru"]
    cand_role = own_ids["title"]
    sig_lines = []
    if cand_name:
        sig_lines.append(cand_name)
    if own_ids["telegram"]:
        sig_lines.append(f"Telegram: {own_ids['telegram']}")
    if own_ids["cv_url"]:
        sig_lines.append(f"{'Resume' if is_en else 'Резюме'}: {own_ids['cv_url']}")
    if own_ids["email"]:
        sig_lines.append(f"Email: {own_ids['email']}")
    sig_block = "\n".join(sig_lines)

    if is_en:
        role_clause = f" as a {cand_role}" if cand_role else ""
        return (
            "Hello!\n\n"
            f"I wanted to politely follow up on my application for the {clean_vac} position"
            + (f" at {company}" if company else "")
            + ".\n\n"
            "Please let me know if you need any additional details, references, or code samples. "
            f"I would be glad to arrange a brief call to discuss how my background{role_clause} "
            "fits your team.\n\n"
            "Best regards" + (f",\n{sig_block}" if sig_block else ".")
        )
    else:
        role_clause = f" ({cand_role})" if cand_role else ""
        return (
            "Добрый день!\n\n"
            f"Хотел тактично поинтересоваться, удалось ли ознакомиться с моим откликом и резюме на позицию {clean_vac}{clean_comp}?\n\n"
            f"С удовольствием отвечу на любые уточняющие вопросы и готов подробнее рассказать о своем коммерческом опыте{role_clause} "
            "на кратком онлайн-созвоне.\n\n"
            "С уважением" + (f",\n{sig_block}" if sig_block else ".")
        )

def find_recipient_email_for_thread(subj: str, company: str, page, applied_history: list) -> str:
    """
    Определяет точный email получателя отклика:
    1. По базе откликов в SQLite (job_agent.db)
    2. По заголовкам сообщения в интерфейсе Gmail
    """
    own_emails = _get_own_emails()
    comp_low = company.lower().strip() if company else ""
    subj_low = subj.lower().strip() if subj else ""

    for h in applied_history:
        h_comp = str(h.get("company", "")).lower()
        h_title = str(h.get("title", "")).lower()
        if (comp_low and len(comp_low) > 2 and comp_low in h_comp) or (h_title and len(h_title) > 4 and h_title in subj_low):
            m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', str(h.get("reason", "")) + " " + str(h.get("url", "")))
            if m:
                found_em = m.group(0).lower()
                if found_em not in own_emails:
                    return found_em

    try:
        spans = page.query_selector_all("div[role='main'] span[email]")
        for s in spans:
            em = (s.get_attribute("email") or "").lower().strip()
            if not em or em in own_emails:
                continue
            if any(ign in em for ign in ["sentry", "google", "vercel", "github", "render", "service"]):
                continue
            return em
    except Exception:
        pass

    return ""

def _classify_email_stage1(client, model_name: str, sender: str, subj: str, clean_body: str):
    """Стадия 1: компактная классификация письма без Q&A-базы и досье кандидата.

    Статические правила классификации вынесены в начало промпта (для KV Prefix Cache),
    а текст письма — в конец. Для Muse safe_chat_completion автоматически маппит
    reasoning_effort='none' -> 'low', избегая отката в xhigh и обрезки по лимиту.
    Возвращает dict или None.
    """
    def _fit(text: str, max_chars: int) -> str:
        if len(text) <= max_chars:
            return text
        if "\n---\n" in text:
            head_budget = min(1000, max_chars // 4)
            tail_budget = max_chars - head_budget - 30
            return text[:head_budget].rstrip() + "\n\n[...]\n\n" + text[-tail_budget:].lstrip()
        return text[:max_chars]

    stage1_system = '''Ты классификатор деловой переписки. Отвечай строго валидным JSON, не рассуждая.
НЕ ДУМАЙ И НЕ РАССУЖДАЙ: сразу верни только валидный JSON, без <think> и пояснений.

Категории:
- "other" (is_job_related: false) — рассылки, дайджесты, алерты вакансий с бирж/сервисов, сервисные уведомления, реклама. НЕ персональный ответ работодателя.
- "confirmation" (is_job_related: true) — авто-уведомление о получении отклика/резюме ("application received", "отклик получен", no-reply). Интервью НЕ предлагают, действий не требуется.
- "rejection" (is_job_related: true) — прямой или вежливый отказ работодателя по кандидатуре.
- "requires_action" (is_job_related: true) — ТОЛЬКО живой рекрутер приглашает на интервью/скрининг (Zoom/Meet/Teams/Calendly), прислал тестовое/оффер, или задал конкретные вопросы по опыту/зарплате/стеку/контактам.

JSON: {"is_job_related": true, "classification": "other" | "confirmation" | "rejection" | "requires_action", "company": "Название компании или сервиса", "reason": "Краткая причина одним предложением"}'''

    for attempt in range(3):
        if attempt > 0:
            pause = attempt * 2.0
            print(f"[Gmail] Стадия 1: ожидание Metal-памяти перед повтором ({pause}с, попытка {attempt + 1}/3)...")
            time.sleep(pause)
        user_msg = f'''От: {sender}
Тема: {subj}
Текст:
{_fit(clean_body, 4000 if attempt == 0 else 2500)}'''
        try:
            resp = safe_chat_completion(
                client,
                model=model_name,
                messages=[
                    {"role": "system", "content": stage1_system},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.0,
                max_tokens=800,
                task_name="gmail-stage1",
            )
            msg = resp.choices[0].message
            parsed = parse_general_json(msg.content or "") or parse_general_json(getattr(msg, "reasoning_content", "") or "")
            if parsed and isinstance(parsed, dict) and parsed.get("classification") in ("other", "confirmation", "rejection", "requires_action"):
                return parsed
            raw_preview = ((msg.content or "") or getattr(msg, "reasoning_content", "") or "")[:150].replace("\n", " ")
            print(f"[Gmail] Стадия 1: ответ без валидной классификации (попытка {attempt + 1}/3): {raw_preview}")
        except Exception as e:
            print(f"[Gmail] Стадия 1: ошибка вызова LLM (попытка {attempt + 1}/3): {e}")
    return None


def _analyze_email_stage2(client, model_name: str, cfg: dict, email_data: dict, qa_cfg: dict = None,
                            sender: str = "", subj: str = "", clean_body: str = "", stage1_reason: str = "") -> dict | None:
    """Стадия 2: полный промпт с Q&A-базой и досье кандидата — только для requires_action.

    max_tokens=4096 с первой попытки: генерация с thinking у Muse требует
    >2048 токенов, иначе safe_chat_completion перегенерирует ответ целиком.
    Q&A-контекст ограничен топ-20 по релевантности (ранжирование по ключевым
    словам), а не всей базой из 96 записей — это сокращает префилл.
    Возвращает dict или None при недоступности LLM.
    """
    candidate = cfg.get("candidate", {})

    from core.llm import build_candidate_knowledge_context, build_qa_knowledge_context, load_qa_answers
    if not qa_cfg:
        try:
            qa_cfg = load_qa_answers()
        except Exception:
            return None
    if not qa_cfg:
        return None
    dossier = build_candidate_knowledge_context(candidate, lang="ru")
    # Стабильный порядок всей базы Q&A (target_query=None, max_items=None) + вынос всей статики
    # в system-сообщение: при разборе нескольких писем requires_action подряд prefill попадает в KV-кэш.
    qa_context = build_qa_knowledge_context(qa_cfg, lang="ru", target_query=None, max_items=None)
    cand_name = str(candidate.get("name") or candidate.get("name_en") or "соискателя").strip()
    cand_title = str(candidate.get("title") or "").strip()
    cand_role_suffix = f" ({cand_title})" if cand_title else ""

    stage2_system = f"""Ты эксперт-аналитик деловой переписки и персональный ИИ-ассистент {cand_name}{cand_role_suffix}.
Проанализируй входящее письмо и классифицируй его СТРОГО по смыслу. Отвечай строго валидным JSON.

СОИСКАТЕЛЬ И РЕЗЮМЕ:
{dossier}

БАЗА ПРОВЕРЕННЫХ ОТВЕТОВ СОИСКАТЕЛЯ (ПЕРВОИСТОЧНИК ИСТИНЫ):
{qa_context}

КАТЕГОРИИ КЛАССИФИКАЦИИ:
1. "other" (is_job_related: false):
   - Рассылки, дайджесты и алерты вакансий/проектов с бирж и сайтов (Freelancer, LinkedIn Job Alerts, Upwork, Worldline Alert, hh рекомендации/дайджесты, Jobgether и т.д. — это общие рекламные подборки, а НЕ персональный ответ работодателя соискателю).
   - Сервисные уведомления (безопасность, Google, счета, спам, подтверждение почты, создание системного аккаунта).

2. "confirmation" (is_job_related: true):
   - Автоматические уведомления и подтверждения от работодателя о получении отклика/резюме ("Thank you for applying", "Application received", "In the queue", "Tack för din ansökan", "Отклик получен", "Заявка принята", письма с роботов no-reply / unattended mailbox / replies will not be read).
   - ВНИМАНИЕ: Здесь человека НЕ зовут на интервью! Соискателю ничего делать не нужно, это просто авто-квитанция о доставке отклика. На них отвечать НЕ НУЖНО.

3. "rejection" (is_job_related: true):
   - Прямой или вежливый отказ работодателя по кандидатуре ("не готовы пригласить", "not moving forward", "decided to pursue other candidates", "вынуждены отказать", "выбрали другого кандидата", "regret to inform").

4. "requires_action" (is_job_related: true):
   - СТРОГО И ТОЛЬКО: Живой рекрутер или работодатель ПРИГЛАШАЕТ на интервью / собеседование / скрининг (Zoom, Google Meet, Teams, ссылка на Calendly для выбора слота), либо прислали тестовое задание или оффер, либо живой рекрутер задал конкретные вопросы по опыту/зарплате/стеку/каналу связи.
   - Если рекрутер задал вопросы или предложил способ связи/этап:
     1) Сначала заполни `question_dimension` (что именно спрашивается), `matched_qa_rules` (все подходящие пункты `[QA#N]`, включая запреты и директивы) и `resume_facts_used` (точные даты/стаж с учётом СЕГОДНЯШНЕЙ ДАТЫ).
     2) В поле `suggested_reply` сформируй естественный, вежливый и точный ответ от первого лица соискателя СТРОГО выполняя директивы и факты из БАЗЫ ПРОВЕРЕННЫХ ОТВЕТОВ и резюме:
        - Если правило Q&A запрещает канал/условие или содержит директиву (например «предложи известные контакты из базы знаний»), строго выполни её, подставив реальные контакты (не копируй саму инструкцию дословно!).
        - Если спрашивают срок / сколько лет опыта — обязательно укажи конкретный срок (по датам резюме или Q&A) либо честно сообщи об отсутствии коммерческого опыта, не отвечая только количеством проектов.
     3) Установи "confidence": "high" и "action_type": "answer_simple_questions" (или "send_cv" если требуется резюме).
   - КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО относить сюда автоматические отписки о получении резюме ("мы получили вашу заявку...") или рассылки проектов!

Ответь СТРОГО валидным JSON:
{{
  "is_job_related": true,
  "classification": "other" | "confirmation" | "rejection" | "requires_action",
  "company": "Название компании или сервиса",
  "reason": "Краткое объяснение причины",
  "action_details": {{
    "action_type": "send_cv" | "answer_simple_questions" | "uncertain_manual_review" | "none",
    "requires_cv": false,
    "cv_lang": "ru" | "en",
    "confidence": "high" | "low",
    "question_dimension": "какой именно аспект/действие запрашивается",
    "matched_qa_rules": ["QA#N: суть правила/факта"],
    "resume_facts_used": "даты и факты из резюме или пустая строка",
    "suggested_reply": "готовый текст ответа соискателя на основе проверенной базы или пустая строка"
  }}
}}"""

    def build_user_prompt(body_text):
        return f"""Предварительная классификация (стадия 1): requires_action — {stage1_reason}. Проверь её по смыслу и при необходимости исправь.

ВХОДЯЩЕЕ ПИСЬМО:
От: {sender}
Тема: {subj}
Текст:
{body_text}"""

    def _fit_body_to_budget(text: str, max_chars: int) -> str:
        """Сохраняет полный текст письма в пределах лимита токенов; в длинных цепочках сохраняет начало и свежие ответы."""
        if len(text) <= max_chars:
            return text
        if "\n---\n" in text:
            head_budget = min(1000, max_chars // 4)
            tail_budget = max_chars - head_budget - 30
            return text[:head_budget].rstrip() + "\n\n[...]\n\n" + text[-tail_budget:].lstrip()
        return text[:max_chars]

    for attempt in range(3):
        if attempt > 0:
            pause = attempt * 2.0
            print(f"[LLM] Стадия 2: ожидание Metal-памяти перед повтором ({pause}с, попытка {attempt + 1}/3)...")
            time.sleep(pause)
            user_prompt = build_user_prompt(_fit_body_to_budget(clean_body, 3000))
        else:
            user_prompt = build_user_prompt(_fit_body_to_budget(clean_body, 6000))

        try:
            resp = safe_chat_completion(
                client,
                model=model_name,
                messages=[
                    {"role": "system", "content": stage2_system},
                    {"role": "user", "content": user_prompt}
                ],
                temperature=0.0,
                max_tokens=4096,
                task_name="gmail-stage2",
            )
            msg = resp.choices[0].message
            content = msg.content or ""
            reasoning = getattr(msg, "reasoning_content", "") or ""
            parsed = parse_general_json(content) or parse_general_json(reasoning)
            if parsed and isinstance(parsed, dict) and "classification" in parsed:
                return parsed
            else:
                raw_preview = (content or reasoning)[:150].replace('\n', ' ')
                print(f"[Gmail] Стадия 2: ответ модели не содержит 'classification' (попытка {attempt + 1}/3): {raw_preview}")
        except Exception as e:
            print(f"[Gmail] Стадия 2: ошибка вызова LLM (попытка {attempt + 1}/3): {e}")
    return None


def analyze_email_with_llm(client, model_name: str, cfg: dict, email_data: dict, qa_cfg: dict = None) -> dict:
    """
    Анализирует входящее письмо с помощью LLM (двухстадийно):
    стадия 1 — компактная классификация; стадия 2 (полный промпт с Q&A/резюме)
    запускается только при requires_action, где нужен suggested_reply.
    - is_job_related: bool
    - classification: 'rejection' | 'confirmation' | 'requires_action' | 'other'
    - company: str
    - reason: str
    - action_details: dict
    """
    subj = (email_data.get('subject', '') or '').strip()
    sender = (email_data.get('sender', '') or '').strip()
    base_body = (email_data.get('body', '') or '').strip()
    clean_body = re.sub(r'[ \t]+', ' ', base_body)
    clean_body = re.sub(r'\n{3,}', '\n\n', clean_body).strip()

    stage1 = _classify_email_stage1(client, model_name, sender, subj, clean_body)
    if stage1 is None:
        comp_clean = sender
        for pfx in ["Компания ", "ООО ", "АО ", "ЗАО ", "Команда ", "Команда сервиса "]:
            if comp_clean.startswith(pfx):
                comp_clean = comp_clean[len(pfx):]
        for sfx in [", ОО.", ", ООО", " LLC", " Inc.", " Ltd."]:
            if comp_clean.endswith(sfx):
                comp_clean = comp_clean[:-len(sfx)]
        comp_clean = comp_clean.strip() or "Работодатель"

        print(f"[Gmail] LLM недоступна после 3 попыток. Письмо от '{comp_clean}' сохранено для ручного контроля.")
        return {
            "is_job_related": True,
            "classification": "requires_action",
            "company": comp_clean,
            "reason": "Нейросеть временно недоступна. Сообщение сохранено для ручного контроля без автоматических отказов.",
            "action_details": {
                "action_type": "uncertain_manual_review",
                "requires_cv": False,
                "confidence": "low",
                "suggested_reply": ""
            }
        }

    if stage1.get("classification") != "requires_action":
        stage1.setdefault("action_details", {
            "action_type": "none",
            "requires_cv": False,
            "confidence": "low",
            "suggested_reply": "",
        })
        return stage1

    print("[Gmail] Стадия 2: письмо требует действий — генерируем ответ с учётом Q&A-базы и резюме...")
    stage2 = _analyze_email_stage2(
        client, model_name, cfg, email_data, qa_cfg,
        sender=sender, subj=subj, clean_body=clean_body,
        stage1_reason=stage1.get("reason", ""),
    )
    if stage2 is not None:
        return stage2
    stage1["action_details"] = {
        "action_type": "uncertain_manual_review",
        "requires_cv": False,
        "confidence": "low",
        "suggested_reply": "",
    }
    return stage1

def get_target_label_variants(name: str) -> list:
    """Возвращает варианты написания имени ярлыка для надежного поиска в интерфейсе Gmail."""
    if not name:
        return []
    n_str = str(name).strip()
    n_low = n_str.lower()
    vars = [n_str, n_str.capitalize(), n_low, n_str.title()]
    if "отказ" in n_low:
        vars.extend(["Отказ", "отказ", "Поиск работы (отказ)"])
    elif "вниман" in n_low:
        vars.extend(["Внимание", "внимание", "Поиск работы (внимание)"])
    elif "ожидан" in n_low:
        vars.extend(["Ожидание", "ожидание", "Поиск работы (ожидание)"])
    return list(dict.fromkeys(vars))

def _find_visible_label_menu_item(page, variants: list):
    """Ищет пункт целевого ярлыка внутри открытого видимого меню Gmail (сначала точное совпадение, затем подстроку)."""
    visible_menus = [m for m in page.query_selector_all("div[role='menu'], div.J-M") if m.is_visible()]
    if not visible_menus:
        return None
    menu = visible_menus[-1]
    candidates = menu.query_selector_all("div[role='menuitem'], div[role='menuitemcheckbox'], div.J-N, div.J-LC, div[role='option']")
    for exact in (True, False):
        for v in variants:
            v_low = v.lower().strip()
            for el in candidates:
                try:
                    if not el.is_visible():
                        continue
                    txt = (el.inner_text() or el.get_attribute("title") or "").strip().lower()
                    if not txt:
                        continue
                    if (exact and txt == v_low) or (not exact and v_low in txt):
                        return el
                except Exception:
                    continue
    return None

def apply_label_and_remove_inbox(page, target_label_name: str) -> bool:
    """
    Перемещает цепочку писем из Входящих в указанный ярлык через кнопку 'Переместить в' (Move to).
    """
    if not page:
        return False
    try:
        if getattr(page, "is_closed", lambda: True)():
            return False
    except Exception:
        return False

    variants = get_target_label_variants(target_label_name)

    try:
        move_btn = _query_first_visible(page, [
            "div.D.E.G-atb div[data-tooltip*='Переместить в' i]",
            "div.D.E.G-atb div[aria-label*='Переместить' i]",
            "div.D.E.G-atb div[title*='Переместить в' i]",
            "div.D.E.G-atb div.ns",
            "div[role='button'][data-tooltip*='Переместить' i]",
            "div[role='button'][aria-label*='Переместить' i]",
            "div[role='button'][title*='Переместить' i]",
            "div[role='button'][data-tooltip*='Move to' i]",
            "div[role='button'][aria-label*='Move to' i]",
            "div[role='button'][title*='Move to' i]",
            "div.ns[role='button']",
        ])
        if not move_btn:
            print(f"[Gmail] Кнопка 'Переместить в' не найдена на странице — письмо '{target_label_name}' не перемещено.")
            return False

        move_btn.click()
        page.wait_for_timeout(600)

        item = _find_visible_label_menu_item(page, variants)

        if not item:
            menu_input = _query_first_visible(page, [
                "div[role='menu'] input[type='text']",
                "div.J-M input[type='text']",
            ])
            if menu_input:
                try:
                    menu_input.fill(target_label_name)
                    page.wait_for_timeout(500)
                    item = _find_visible_label_menu_item(page, variants)
                except Exception:
                    pass

        if item:
            item.click()
            page.wait_for_timeout(1200)
            print(f"[Gmail] Письмо успешно перемещено в ярлык '{target_label_name}'!")
            return True

        print(f"[Gmail] Пункт '{target_label_name}' в меню 'Переместить в' не найден")
        try:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
        except Exception:
            pass
        return False
    except Exception as e:
        print(f"Ошибка перемещения письма на ярлык '{target_label_name}': {e}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False

def apply_label_to_thread(page, target_label_name: str) -> bool:
    """
    Присваивает цепочке писем ярлык (работает как в #sent, так и в #inbox).
    В #sent открывает меню 'Ещё' -> 'Присвоить ярлык' и отмечает чекбокс.
    """
    if not page:
        return False
    try:
        if getattr(page, "is_closed", lambda: True)():
            return False
    except Exception:
        return False

    variants = get_target_label_variants(target_label_name)

    try:
        move_btn = (
            page.query_selector("div.D.E.G-atb div[title*='Переместить в' i]") or
            page.query_selector("div.D.E.G-atb div.ns")
        )
        if move_btn and move_btn.is_visible():
            return apply_label_and_remove_inbox(page, target_label_name)

        more_btn = (
            page.query_selector("div.G-atb div[title*='Ещё' i]") or
            page.query_selector("div.G-atb div.nf") or
            page.query_selector("div[role='button'][title*='Ещё' i]")
        )
        if more_btn and more_btn.is_visible():
            more_btn.click()
            page.wait_for_timeout(500)
            label_opt = page.query_selector("div[role='menu'] div:has-text('Присвоить ярлык')")
            if label_opt and label_opt.is_visible():
                label_opt.click()
                page.wait_for_timeout(500)
                submenus = [m for m in page.query_selector_all("div[role='menu'], div.J-M") if m.is_visible()]
                if submenus:
                    sub = submenus[-1]
                    target_chk = None
                    for v in variants:
                        target_chk = (
                            sub.query_selector(f"div[role='menuitemcheckbox'][title*='{v}' i]") or
                            sub.query_selector(f"div.J-LC[title*='{v}' i]") or
                            sub.query_selector(f"div:has-text('{v}')")
                        )
                        if target_chk and target_chk.is_visible():
                            break

                    if target_chk and target_chk.is_visible():
                        is_checked = target_chk.get_attribute("aria-checked") == "true"
                        if not is_checked:
                            target_chk.click()
                            page.wait_for_timeout(400)
                            print(f"[Gmail] Присвоен ярлык '{target_label_name}'!")
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                        page.keyboard.press("Escape")
                        return True
                    else:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(300)
                        page.keyboard.press("Escape")

        return False
    except Exception as e:
        print(f"Ошибка присвоения ярлыка '{target_label_name}': {e}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        return False

def reply_to_thread(page, reply_text: str, attach_cv: bool = False, cv_lang: str = "ru", cfg: dict = None) -> bool:
    """
    Отвечает на текущее письмо в Gmail и при необходимости прикрепляет файл резюме.
    """
    try:
        print("[Gmail] Нажимаем кнопку 'Ответить'...")
        reply_btn = (
            page.query_selector("button[aria-label*='Ответить' i]") or
            page.query_selector("div[role='button']:has-text('Ответить')") or
            page.query_selector("span[role='link']:has-text('Ответить')") or
            page.query_selector("div[role='button'][aria-label*='Reply' i]")
        )
        if not reply_btn:
            page.keyboard.press("r")
            page.wait_for_timeout(1500)
        else:
            reply_btn.click()
            page.wait_for_timeout(1500)

        textbox = (
            page.query_selector("div[role='textbox'][aria-label*='Текст сообщения' i]") or
            page.query_selector("div[role='textbox'][contenteditable='true']")
        )
        if not textbox:
            print("[Gmail] Не найдено поле ввода ответа!")
            return False

        textbox.click()
        textbox.fill(reply_text.strip())
        page.wait_for_timeout(1000)

        if attach_cv:
            from core.llm import get_candidate_cv_path
            cv_path = get_candidate_cv_path(cv_lang, cfg)

            if cv_path and os.path.exists(cv_path):
                print(f"[Gmail] Прикрепляем файл резюме ({cv_lang}): {os.path.basename(cv_path)}...")
                file_input = page.query_selector("input[type='file'][name='Filedata'], input[type='file']")
                if file_input:
                    file_input.set_input_files(cv_path)
                    print("Ожидание загрузки вложения...")
                    for _ in range(12):
                        uploading = page.query_selector("div[role='progressbar'], div[aria-label*='Загрузка' i], div[aria-label*='Uploading' i]")
                        if not uploading or not uploading.is_visible():
                            break
                        time.sleep(1)
                    print("Вложение резюме успешно загружено!")
                else:
                    print("Не найден file input для резюме!")

        print("[Gmail] Отправляем ответ...")
        send_btn = (
            page.query_selector("div[role='button'][data-tooltip*='Отправить' i]") or
            page.query_selector("div[role='button']:has-text('Отправить')") or
            page.query_selector("div[role='button'][data-tooltip*='Send' i]")
        )
        if send_btn and send_btn.is_visible():
            send_btn.click()
        else:
            page.keyboard.press("Meta+Enter")

        page.wait_for_timeout(3500)
        toast = page.query_selector("span:has-text('Письмо отправлено'), span:has-text('Message sent'), div[role='alert']:has-text('отправлено')")
        if toast or not (textbox and textbox.is_visible()):
            print("[Gmail] Ответ успешно отправлен работодателю!")
            return True
        return False
    except Exception as e:
        print(f"Ошибка отправки ответа: {e}")
        return False

def update_applied_history_with_rejection(company_name: str, reason: str, subject_or_title: str = ""):
    """Обновляет статус вакансии в базе SQLite (job_agent.db) на ОТКАЗ."""
    matched = db.update_rejection_from_inbox(company_name, reason, subject_or_title)
    if matched:
        matched_company = matched.get("company") or company_name
        matched_title = matched.get("title") or subject_or_title
        print(f"[История] Вакансия '{matched_title}' ({matched_company}) обновлена в SQLite на 'ОТКАЗ (почта)'")

def _match_sent_in_vacancies_history(company: str, vacancy: str, hist: list) -> tuple[bool, bool]:
    """Безопасно ищет статус отклика в таблице vacancies без ложных совпадений по пустым строкам."""
    c_low = (company or "").strip().lower()
    v_low = (vacancy or "").strip().lower()
    if len(c_low) < 2 and len(v_low) < 5:
        return False, False

    matched_rows = []
    for h in (hist or []):
        h_c = str(h.get("company") or "").strip().lower()
        h_t = str(h.get("title") or "").strip().lower()
        comp_ok = len(c_low) >= 2 and len(h_c) >= 2 and (c_low in h_c or h_c in c_low)
        title_ok = len(v_low) >= 4 and len(h_t) >= 4 and (v_low in h_t or h_t in v_low)
        if comp_ok and (title_ok or len(v_low) < 4):
            matched_rows.append((h, title_ok))
        elif not comp_ok and title_ok and len(v_low) >= 8:
            matched_rows.append((h, True))

    if not matched_rows:
        return False, False
    title_exact = [h for h, t_ok in matched_rows if t_ok]
    candidates = title_exact if title_exact else ([matched_rows[0][0]] if len(matched_rows) == 1 else [])
    already_fu = any(bool(h.get("follow_up_sent")) for h in candidates)
    already_rej = any("отказ" in str(h.get("status") or "").lower() for h in candidates)
    return already_fu, already_rej

def _is_sent_timeout_due(
    cached_info: dict,
    days_ago: float,
    followup_min_days: float,
    timeout_days: float,
    now: datetime,
) -> bool:
    if not (cached_info and cached_info.get("follow_up_sent")):
        return False
    fu_at = cached_info.get("follow_up_at")
    if fu_at:
        try:
            fu_dt = datetime.fromisoformat(str(fu_at))
            if (now - fu_dt).total_seconds() / 86400.0 >= 7.0:
                return True
            return False
        except Exception:
            pass
    if days_ago >= timeout_days:
        return True
    return days_ago >= (followup_min_days + 7.0)

_SENT_DONE_STATUSES = {
    "auto_rejected_timeout",
    "rejection",
    "employer_replied",
    "no_reply_skipped",
    "attention_required",
    "waiting_reply",
    "waiting",
}

def process_followups_and_stale_applications(
    context,
    page,
    cfg: dict,
    followup_min_days: float = 7.0,
    timeout_days: float = 14.0,
    max_followups: int = 0,
    dry_run: bool = False,
    streamer = None,
    p = None,
    data_dir: str = None,
    headless: bool = True,
    cache: dict = None,
    cache_index: dict = None,
    now: datetime = None,
):
    """
    Проверяет все отправленные отклики (с пагинацией по всем страницам #sent и без лимита на количество follow-up):
    1. Учитывает каждую цепочку при первом прохождении в SQLite (gmail_threads) и не открывает повторно,
       пока не наступит время напоминания/таймаута или не поступит новый ответ.
    2. Если прошло >= followup_min_days дней, ответа нет и follow-up еще не отправлялся:
       - Отправляет вежливое напоминание в ту же ветку письма.
       - Фиксирует статус в SQLite (vacancies и gmail_threads).
    3. Если прошло >= 7 дней после follow-up без ответа:
       - Считает отклик молчаливым отказом (Ghosting).
       - Присваивает ярлык 'Отказ' и фиксирует статус в SQLite.
    """
    has_followup_limit = bool(max_followups and max_followups > 0)
    fu_limit_label = str(max_followups) if has_followup_limit else "без ограничений"
    print("\n" + "=" * 75)
    print("[GMAIL FOLLOW-UP & ТАЙМАУТЫ] ПРОВЕРКА ОТПРАВЛЕННЫХ ОТКЛИКОВ")
    print(f"Порог напоминания: {followup_min_days} дн. | Порог авто-отказа: {timeout_days} дн. | Лимит: {fu_limit_label}")
    print("=" * 75)

    hist = db.get_all_vacancies()
    if cache is None:
        cache = load_processed_threads()
    if cache_index is None:
        cache_index = _build_gmail_cache_index(cache)
    now = now or datetime.now()

    stats = {
        "followups_sent": 0,
        "auto_rejected": 0,
        "skipped": 0
    }

    page = ensure_active_page(context, page)

    print("Переход в раздел 'Отправленные' (Sent)...")
    if streamer:
        streamer.update(action="Переход в раздел 'Отправленные'...", url="https://mail.google.com/mail/u/0/#sent")
    try:
        page = ensure_sent_view(context, page)
        if page and streamer:
            streamer.snap_and_send(page, "Отправленные письма")
    except Exception as e:
        print(f"Ошибка перехода в #sent: {e}")
        try:
            page = ensure_active_page(context, None)
            if page:
                page.goto("https://mail.google.com/mail/u/0/#sent", wait_until="domcontentloaded", timeout=40000)
                if streamer:
                    streamer.snap_and_send(page, "Отправленные письма")
        except Exception as e2:
            print(f"Критическая ошибка перехода в #sent: {e2}")
            return context, page, stats

    context, page, rows, ok = ensure_gmail_rows_with_recovery(
        p=p,
        context=context,
        page=page,
        data_dir=data_dir,
        headless=headless,
        streamer=streamer,
        row_selector="div[role='main'] tr.zA",
        target_hash="#sent",
        wait_polls=8,
    )
    if not ok or not page:
        print("Не удалось получить активную страницу в разделе Отправленные.")
        return context, page, stats

    print(f"Найдено цепочек в 'Отправленные' (стр. 1): {len(rows)}")

    sent_page_num = 1
    max_sent_pages = 100
    total_to_scan = len(rows)
    idx = 0
    last_crashed_idx = -1
    needs_rows_refresh = False

    while True:
        if has_followup_limit and stats["followups_sent"] >= max_followups:
            print(f"Достигнут лимит отправки напоминаний ({max_followups}) за этот запуск.")
            break

        if needs_rows_refresh:
            cur_sent_hash = f"#sent/p{sent_page_num}" if sent_page_num > 1 else "#sent"
            context, page, rows, ok = ensure_gmail_rows_with_recovery(
                p=p,
                context=context,
                page=page,
                data_dir=data_dir,
                headless=headless,
                streamer=streamer,
                row_selector="div[role='main'] tr.zA",
                target_hash=cur_sent_hash,
                wait_polls=6,
            )
            if not ok or not page:
                print("Контекст браузера недоступен, завершаем обработку отправленных.")
                break
            needs_rows_refresh = False
            total_to_scan = len(rows)

        if not rows or idx >= total_to_scan:
            if sent_page_num < max_sent_pages and _go_to_next_inbox_page(page):
                sent_page_num += 1
                idx = 0
                last_crashed_idx = -1
                needs_rows_refresh = True
                print(f"Переход на страницу {sent_page_num} ('Отправленные')...")
                continue
            break

        email_opened = False
        row = rows[idx]
        try:
            row_info = extract_gmail_row_info(row)
            subj = row_info.get("subject") or ""
            if not any(k in subj.lower() for k in ["отклик на вакансию", "application for"]):
                idx += 1
                continue

            date_str = row_info.get("date_str") or ""
            date_title = row_info.get("date_title") or ""
            sent_dt = parse_gmail_date(date_title) or parse_gmail_date(date_str)
            days_ago = (now - sent_dt).total_seconds() / 86400.0 if sent_dt else 0.0

            company = ""
            vacancy = subj
            m_comp = re.search(r'в\s+([^—–-]+?)(?:\s+[—–-]|\s*$)', subj, re.IGNORECASE)
            if m_comp:
                company = m_comp.group(1).strip()
            m_vac = re.search(r'вакансию:\s*(.+?)(?:\s+в\s+|\s*[—–-]|$)', subj, re.IGNORECASE)
            if m_vac:
                vacancy = m_vac.group(1).strip()

            is_en = any(w in subj.lower() for w in ["software", "developer", "engineer", "verified", "application"]) and not any(w in subj.lower() for w in ["разработчик", "отклик"])

            print("\n" + "-" * 55)
            print(f"[{idx + 1}/{total_to_scan}] Отклик: {subj}")
            print(f"Компания: {company or 'Н/Д'} | Вакансия: {vacancy}")
            print(f"Отправлено: {date_str} (~{days_ago:.1f} дн. назад)")

            if days_ago < followup_min_days:
                print(f"С момента отклика прошло менее {followup_min_days} дней. Напоминать рано.")
                stats["skipped"] += 1
                idx += 1
                continue

            matched_tid, cached_info = _lookup_cached_thread(cache, cache_index, row_info)
            has_new_activity = False
            if cached_info:
                has_new_activity, should_sync_own = _has_thread_new_activity(row_info, cached_info)
                if should_sync_own and not dry_run:
                    cached_info = _update_cache_entry(
                        cache,
                        cache_index,
                        matched_tid,
                        {**_row_metadata_updates(row_info, is_unread=False), "awaiting_post_reply_sync": False},
                    )

                prev_status = cached_info.get("status")
                if prev_status in _SENT_DONE_STATUSES:
                    print(f"[Отправленные] Цепочка '{company or subj[:30]}' уже учтена ({prev_status}). Пропускаем без открытия.")
                    stats["skipped"] += 1
                    idx += 1
                    continue

                if prev_status == "followed_up" or cached_info.get("follow_up_sent"):
                    timeout_due = _is_sent_timeout_due(cached_info, days_ago, followup_min_days, timeout_days, now)
                    if not timeout_due and not has_new_activity:
                        print(f"[Follow-up] Напоминание для '{company or subj[:30]}' уже отправлено, таймаут ещё не наступил. Пропускаем без открытия.")
                        stats["skipped"] += 1
                        idx += 1
                        continue
            else:
                hist_fu, hist_rej = _match_sent_in_vacancies_history(company, vacancy, hist)
                if hist_rej:
                    print(f"[Follow-up] Отклик в '{company}' уже зафиксирован как отказ в SQLite. Пропускаем без открытия.")
                    stats["skipped"] += 1
                    idx += 1
                    continue
                if hist_fu and days_ago < timeout_days:
                    print(f"[Follow-up] Напоминание для '{company or subj[:30]}' уже отправлено ранее по БД ({days_ago:.1f} дн. < {timeout_days}д). Пропускаем без открытия.")
                    stats["skipped"] += 1
                    idx += 1
                    continue

            if streamer:
                streamer.process_interactions(page)
                streamer.update(action=f"[{idx + 1}/{total_to_scan}] Проверка отклика: {company or subj[:35]}", url=page.url)

            email_opened = True
            needs_rows_refresh = True
            subj_el = row.query_selector(".bog")
            click_target = subj_el or row.query_selector(".xY") or row
            try:
                click_target.click(timeout=6000)
            except Exception:
                row.click(timeout=6000, force=True)

            page.wait_for_timeout(1500)
            if streamer:
                streamer.snap_and_send(page, f"Отклик: {company or subj[:30]}")

            opened = False
            for _ in range(8):
                if (
                    page.query_selector("h2.hP") or
                    page.query_selector("div.a3s.aiL") or
                    page.query_selector(".G-atb [act='19']") or
                    ("#sent/" in page.url)
                ):
                    opened = True
                    break
                page.wait_for_timeout(500)

            if not opened:
                print("Не удалось открыть цепочку сообщения, пропускаем.")
                idx += 1
                continue

            thread_id = extract_thread_id(page.url) or row_info.get("row_thread_id")
            if not thread_id:
                raw_key = f"{company}:{subj}:{date_str}"
                thread_id = f"sent_{hashlib.md5(raw_key.encode('utf-8')).hexdigest()[:16]}"

            cached_info = cache.get(thread_id) or cached_info or {}
            prev_status = cached_info.get("status")
            already_followed_up = bool(cached_info.get("follow_up_sent", False))

            if prev_status in _SENT_DONE_STATUSES:
                print(f"[Отправленные] Цепочка '{company or subj[:30]}' уже учтена ({prev_status}). Пропускаем.")
                if not dry_run:
                    _update_cache_entry(cache, cache_index, thread_id, _row_metadata_updates(row_info, is_unread=False))
                stats["skipped"] += 1
                idx += 1
                continue

            timeout_due = _is_sent_timeout_due(cached_info, days_ago, followup_min_days, timeout_days, now)
            has_new_activity_opened = _has_thread_new_activity(row_info, cached_info)[0] if cached_info else False
            if already_followed_up and not timeout_due and not has_new_activity_opened:
                print(f"[Follow-up] Напоминание для '{company or subj[:30]}' уже отправлено, таймаут ещё не наступил. Пропускаем.")
                if not dry_run:
                    _update_cache_entry(cache, cache_index, thread_id, _row_metadata_updates(row_info, is_unread=False))
                stats["skipped"] += 1
                idx += 1
                continue

            msg_items = page.query_selector_all("div[role='listitem']")
            num_msgs = len(msg_items) or int(row_info.get("msg_count") or 1)

            last_sender = ""
            if msg_items:
                last_el = msg_items[-1].query_selector(".gD, span[email]")
                if last_el:
                    last_sender = last_el.get_attribute("email") or last_el.inner_text()

            to_email = find_recipient_email_for_thread(subj, company, page, hist)
            print(f"Получатель отклика: {to_email or 'не определен'}")

            if num_msgs > 1 and not _is_own_sender(last_sender, cfg):
                print(f"В цепочке уже есть ответ от работодателя ({last_sender})! Follow-up не требуется.")
                if not dry_run:
                    _update_cache_entry(
                        cache,
                        cache_index,
                        thread_id,
                        {
                            "status": "employer_replied",
                            "employer_replied": True,
                            "company": company,
                            "subject": subj,
                            "to_email": to_email,
                            "processed_at": now.isoformat(),
                            **_row_metadata_updates(row_info, num_msgs=num_msgs, last_sender=last_sender, is_unread=False),
                        },
                    )
                stats["skipped"] += 1
                idx += 1
                continue

            if is_no_reply_email(to_email):
                print(f"Адрес получателя ({to_email}) является системным (no-reply). Напоминание невозможно.")
                if not dry_run:
                    _update_cache_entry(
                        cache,
                        cache_index,
                        thread_id,
                        {
                            "status": "no_reply_skipped",
                            "no_reply_recipient": True,
                            "company": company,
                            "subject": subj,
                            "to_email": to_email,
                            "processed_at": now.isoformat(),
                            **_row_metadata_updates(row_info, is_unread=False),
                        },
                    )
                stats["skipped"] += 1
                idx += 1
                continue

            if timeout_due:
                print(f"[ТАЙМАУТ {days_ago:.1f} дн.] Работодатель не ответил на отклик. Фиксируем молчаливый отказ.")
                if streamer:
                    streamer.update(action=f"Фиксация молчаливого отказа (>14 дн.): {company or to_email}", url=page.url)
                    streamer.snap_and_send(page, "Молчаливый отказ")
                if not dry_run:
                    apply_label_to_thread(page, LABEL_REJECTION)
                    update_applied_history_with_rejection(company or to_email, f"Отказ по таймауту (молчание {days_ago:.1f} дней)", subj)
                    _update_cache_entry(
                        cache,
                        cache_index,
                        thread_id,
                        {
                            "status": "auto_rejected_timeout",
                            "company": company,
                            "subject": subj,
                            "to_email": to_email,
                            "days_ago": days_ago,
                            "processed_at": now.isoformat(),
                            **_row_metadata_updates(row_info, num_msgs=num_msgs, last_sender=last_sender, is_unread=False),
                        },
                    )
                stats["auto_rejected"] += 1
                idx += 1
                continue

            if not already_followed_up and days_ago >= followup_min_days:
                followup_text = build_followup_message(company, vacancy, is_en=is_en)
                print(f"[FOLLOW-UP] Отправляем вежливое напоминание на {to_email} ({days_ago:.1f} дн. тишины):")
                print(f"Текст:\n{followup_text[:160]}...\n")
                if streamer:
                    streamer.update(action=f"Отправка Follow-up на {to_email} ({company})...", url=page.url)
                    streamer.snap_and_send(page, "Отправка Follow-up")

                if not dry_run:
                    sent_ok = reply_to_thread(page, followup_text, attach_cv=False, cv_lang="en" if is_en else "ru", cfg=cfg)
                    if sent_ok:
                        stats["followups_sent"] += 1
                        apply_label_to_thread(page, LABEL_WAITING)
                        sent_ts = now.isoformat()
                        own_sender = next(iter(_get_own_emails(cfg)), "me")
                        meta = _row_metadata_updates(
                            row_info,
                            num_msgs=num_msgs + 1,
                            last_sender=own_sender,
                            is_unread=False,
                        )
                        meta["msg_count"] = max(int(row_info.get("msg_count") or 1), num_msgs) + 1
                        _update_cache_entry(
                            cache,
                            cache_index,
                            thread_id,
                            {
                                "status": "followed_up",
                                "follow_up_sent": True,
                                "follow_up_at": sent_ts,
                                "company": company,
                                "subject": subj,
                                "to_email": to_email,
                                "days_ago": days_ago,
                                "own_reply_text": followup_text[:120],
                                "awaiting_post_reply_sync": True,
                                "processed_at": sent_ts,
                                **meta,
                            },
                        )

                        hist = db.get_all_vacancies()
                        c_low = (company or "").strip().lower()
                        for h in hist:
                            h_reas = str(h.get("reason", "")).lower()
                            h_comp = str(h.get("company", "")).strip().lower()
                            if (to_email and to_email.lower() in h_reas) or (len(c_low) >= 2 and len(h_comp) >= 2 and c_low in h_comp):
                                h["follow_up_sent"] = True
                                h["follow_up_at"] = sent_ts
                                db.upsert_vacancy(h)
                                break

                        notify_user_macos("Почта: отправлен Follow-up", f"Напоминание для {company or to_email} ({vacancy})")
                else:
                    print("[Dry-Run] Отправка follow-up сымитирована (без реальной отправки).")
                    stats["followups_sent"] += 1

            idx += 1

        except Exception as e_row:
            err_msg = str(e_row).lower()
            session_lost = (
                not page
                or page.is_closed()
                or not is_context_alive(context)
                or "closed" in err_msg
            )
            if not session_lost and any(tok in err_msg for tok in ["not attached", "stale", "execution context"]):
                needs_rows_refresh = True
                continue
            print(f"Ошибка обработки строки отправленных #{idx}: {e_row}")
            if session_lost and last_crashed_idx != idx and p and data_dir:
                last_crashed_idx = idx
                needs_rows_refresh = True
                context, page = respawn_gmail_session(
                    p, data_dir, headless, streamer, target_hash="#sent", old_context=context
                )
                if not context or not page:
                    break
                continue
            idx += 1
        finally:
            if email_opened and page and not page.is_closed() and is_context_alive(context):
                page = ensure_sent_view(context, page)
                time.sleep(0.4)

    print("\n" + "=" * 75)
    print("[ИТОГИ FOLLOW-UP & ТАЙМАУТОВ]")
    print(f"• Отправлено вежливых Follow-up: {stats['followups_sent']}")
    print(f"• Переведено в авто-отказ (>14 дн.): {stats['auto_rejected']}")
    print(f"• Пропущено (свежие / уже учтены / no-reply / есть ответ): {stats['skipped']}")
    print("=" * 75 + "\n")

    return context, page, stats

_INBOX_TAB_DEFS = [
    ("primary", "Несортированные / Основное", ("несортир", "основн", "главн", "primary")),
    ("updates", "Оповещения", ("оповещ", "updates")),
    ("promotions", "Промоакции", ("промоакц", "promotions")),
]

def _tab_text(tab_el) -> str:
    try:
        return ((tab_el.get_attribute("aria-label") or "") + " " + (tab_el.inner_text() or "")).strip().lower()
    except Exception:
        return ""

def _discover_inbox_tabs(page) -> list:
    """Возвращает упорядоченный список ключей вкладок Входящих (primary, updates, promotions) либо [None]."""
    try:
        tabs = [t for t in page.query_selector_all("div[role='main'] div[role='tab']") if t.is_visible()]
    except Exception:
        tabs = []
    if not tabs:
        return [None]

    found = []
    for tab_key, _label, keywords in _INBOX_TAB_DEFS:
        for t in tabs:
            txt = _tab_text(t)
            if txt and any(k in txt for k in keywords):
                found.append(tab_key)
                break
    return found if found else [None]

def _tab_display_name(tab_key: str) -> str:
    for k, label, _ in _INBOX_TAB_DEFS:
        if k == tab_key:
            return label
    return tab_key or "Входящие"

def _select_inbox_tab(page, tab_key: str) -> bool:
    """Активирует указанную вкладку категории во Входящих Gmail по её каноническому ключу."""
    if not tab_key:
        return True
    keywords = None
    for k, _label, kws in _INBOX_TAB_DEFS:
        if k == tab_key:
            keywords = kws
            break
    if not keywords:
        return False
    try:
        tabs = [t for t in page.query_selector_all("div[role='main'] div[role='tab']") if t.is_visible()]
        for t in tabs:
            txt = _tab_text(t)
            if txt and any(k in txt for k in keywords):
                if t.get_attribute("aria-selected") == "true":
                    return True
                t.click()
                page.wait_for_timeout(1500)
                return True
    except Exception:
        pass
    return False

def _go_to_next_inbox_page(page) -> bool:
    """Переходит на следующую (более старую) страницу писем во Входящих Gmail."""
    try:
        older_btn = _query_first_visible(page, [
            "div[role='button'][aria-label*='Старые' i]",
            "div[role='button'][data-tooltip*='Старые' i]",
            "div[role='button'][aria-label*='Следующие' i]",
            "div[role='button'][aria-label*='Older' i]",
            "div[role='button'][data-tooltip*='Older' i]",
        ])
        if not older_btn:
            return False
        if older_btn.get_attribute("aria-disabled") == "true":
            return False
        cls = older_btn.get_attribute("class") or ""
        if "T-I-JE" in cls:
            return False

        old_url = getattr(page, "url", "") or ""
        older_btn.click()
        for _ in range(10):
            page.wait_for_timeout(400)
            if (getattr(page, "url", "") or "") != old_url:
                page.wait_for_timeout(800)
                return True
        page.wait_for_timeout(800)
        return True
    except Exception:
        return False

def scan_gmail_inbox_pages(
    context,
    page,
    llm_client,
    model_name: str,
    cfg: dict,
    cache: dict,
    cache_index: dict,
    results: dict,
    max_emails: int = 0,
    unread_only: bool = False,
    dry_run: bool = False,
    period: str = "all",
    streamer=None,
    p=None,
    data_dir: str = None,
    headless: bool = True,
    now: datetime = None,
):
    """Проходит по вкладкам и страницам Входящих Gmail, пропуская уже учтённые цепочки без новых ответов."""
    has_email_limit = bool(max_emails and max_emails > 0)
    row_selector = "tr.zA.zE" if unread_only else "tr.zA"
    now = now or datetime.now()

    context, page, _init_rows, ok_pre = ensure_gmail_rows_with_recovery(
        p=p,
        context=context,
        page=page,
        data_dir=data_dir,
        headless=headless,
        streamer=streamer,
        row_selector=row_selector,
        target_hash="#inbox",
        wait_polls=14,
    )
    if not ok_pre or not page:
        print("[Gmail] Страница недоступна при открытии входящих.")
        results["errors"] += 1
        return context, page

    inbox_tabs = _discover_inbox_tabs(page)
    if any(t is not None for t in inbox_tabs):
        print(f"Обнаружены вкладки Входящих: {', '.join(_tab_display_name(t) for t in inbox_tabs)}")

    max_rows_per_tab = 5000
    max_pages_per_tab = 100

    def _limit_reached():
        return has_email_limit and results["total_scanned"] >= max_emails

    for tab_name in inbox_tabs:
        if _limit_reached():
            break
        tab_label = _tab_display_name(tab_name)
        if tab_name:
            print(f"\n [Входящие] Переключение на вкладку: {tab_label}...")
            if streamer:
                streamer.update(action=f"Вкладка Входящих: {tab_label}", url=getattr(page, "url", ""))
            _select_inbox_tab(page, tab_name)

        context, page, rows, ok_init = ensure_gmail_rows_with_recovery(
            p=p,
            context=context,
            page=page,
            data_dir=data_dir,
            headless=headless,
            streamer=streamer,
            row_selector=row_selector,
            target_hash="#inbox",
            wait_polls=14,
        )
        if not ok_init or not page:
            print("[Gmail] Страница недоступна при чтении входящих.")
            results["errors"] += 1
            return context, page

        if tab_name:
            _select_inbox_tab(page, tab_name)
            for _ in range(10):
                try:
                    rows = [r for r in page.query_selector_all(row_selector) if r.is_visible()]
                    if rows:
                        break
                except Exception:
                    pass
                page.wait_for_timeout(500)

        print(f"Найдено строк писем на странице ({tab_label}): {len(rows)}")
        if not rows:
            continue

        idx = 0
        page_num = 1
        rows_visited_in_tab = 0
        last_crashed_idx = -1
        needs_rows_refresh = False

        while not _limit_reached() and rows_visited_in_tab < max_rows_per_tab:
            if needs_rows_refresh:
                context, page, rows, ok_rows = ensure_gmail_rows_with_recovery(
                    p=p,
                    context=context,
                    page=page,
                    data_dir=data_dir,
                    headless=headless,
                    streamer=streamer,
                    row_selector=row_selector,
                    target_hash="#inbox",
                    wait_polls=10,
                )
                if not ok_rows or not page:
                    print("Не удалось восстановить сессию браузера, завершаем обработку входящих.")
                    results["errors"] += 1
                    break

                if tab_name:
                    _select_inbox_tab(page, tab_name)
                    for _ in range(8):
                        try:
                            rows = [r for r in page.query_selector_all(row_selector) if r.is_visible()]
                            if rows:
                                break
                        except Exception:
                            rows = []
                        page.wait_for_timeout(400)
                needs_rows_refresh = False

            if not rows or idx >= len(rows):
                if page_num < max_pages_per_tab and not _limit_reached() and _go_to_next_inbox_page(page):
                    page_num += 1
                    idx = 0
                    last_crashed_idx = -1
                    needs_rows_refresh = True
                    print(f"Переход на страницу {page_num} ({tab_label})...")
                    continue
                break

            row = rows[idx]
            rows_visited_in_tab += 1
            email_opened = False
            try:
                row_info = extract_gmail_row_info(row)
                sender_name = row_info.get("sender_name") or "Unknown"
                subj_text = row_info.get("subject") or "Без темы"
                snip_text = row_info.get("snippet") or ""

                infra_bots = ["sentry", "vercel", "render services"]
                if any(s in sender_name.lower() for s in infra_bots):
                    idx += 1
                    results["skipped"] += 1
                    continue

                p_str = str(period).lower().strip()
                if p_str not in ["all", "inf", "infinite", "none"]:
                    try:
                        max_days = float(p_str)
                        date_str = row_info.get("date_str") or ""
                        date_title = row_info.get("date_title") or ""
                        sent_dt = parse_gmail_date(date_title) or parse_gmail_date(date_str)
                        if sent_dt:
                            age_days = (now - sent_dt).total_seconds() / 86400.0
                            if age_days > max_days:
                                print(f"Письмо от {sender_name} ('{subj_text}') датировано '{date_str}' ({age_days:.1f} дн. > {max_days} дн.). Пропускаем по фильтру периода.")
                                idx += 1
                                results["skipped"] += 1
                                continue
                    except Exception:
                        pass

                matched_tid, cached_match = _lookup_cached_thread(cache, cache_index, row_info)
                if cached_match:
                    has_new_activity, should_sync_own = _has_thread_new_activity(row_info, cached_match)
                    if should_sync_own and not dry_run:
                        _update_cache_entry(
                            cache,
                            cache_index,
                            matched_tid,
                            {**_row_metadata_updates(row_info, is_unread=False), "awaiting_post_reply_sync": False},
                        )
                    if not has_new_activity:
                        prev_status = cached_match.get("status")
                        print(f"Цепочка от '{sender_name}' ('{subj_text}') уже учтена ({prev_status}), новых ответов нет — пропускаем без открытия.")
                        idx += 1
                        results["skipped"] += 1
                        continue
                    print(f"В цепочке от '{sender_name}' ('{subj_text}') обнаружен новый ответ (статус был '{cached_match.get('status')}') — открываем для анализа!")

                counter_label = f"{results['total_scanned'] + 1}/{max_emails}" if has_email_limit else f"#{results['total_scanned'] + 1}"
                print("\n" + "-" * 60)
                print(f"[{counter_label}] Входящее от: {sender_name}")
                print(f"Тема: {subj_text}")
                if streamer:
                    streamer.update(action=f"[{counter_label}] Чтение: {sender_name} - {subj_text[:35]}...", url=page.url)

                email_opened = True
                needs_rows_refresh = True
                subj_el = row.query_selector(".bog")
                click_target = subj_el or row.query_selector("td.yX") or row.query_selector(".y6") or row.query_selector(".xY") or row
                try:
                    click_target.click(timeout=6000)
                except Exception:
                    row.click(timeout=6000, force=True)

                page.wait_for_timeout(1500)
                if streamer:
                    streamer.snap_and_send(page, f"Письмо от {sender_name}")

                opened = False
                for _ in range(8):
                    if (
                        page.query_selector("h2.hP") or
                        page.query_selector("div.a3s.aiL") or
                        page.query_selector(".G-atb [act='19']") or
                        ("#inbox/" in page.url or "#all/" in page.url or "#search/" in page.url)
                    ):
                        opened = True
                        break
                    page.wait_for_timeout(500)

                if not opened:
                    print("Не удалось открыть письмо (элементы сообщения не появились), пропускаем.")
                    idx += 1
                    results["skipped"] += 1
                    continue

                thread_id = extract_thread_id(page.url)
                if not thread_id:
                    thread_id = row_info.get("row_thread_id") or f"inbox_{hashlib.md5(f'{sender_name}:{subj_text}:{snip_text}'.encode('utf-8')).hexdigest()[:16]}"
                elif thread_id.isdigit() and not row_info.get("row_thread_ids"):
                    thread_id = f"ad_{row_info['content_sig'].replace('cnt_', '')}"

                msg_items = page.query_selector_all("div[role='listitem']")
                num_msgs = len(msg_items) or int(row_info.get("msg_count") or 1)
                last_sender = ""
                if msg_items:
                    last_el = msg_items[-1].query_selector(".gD, span[email]")
                    if last_el:
                        last_sender = last_el.get_attribute("email") or last_el.inner_text()

                body_els = page.query_selector_all("div.a3s.aiL")
                full_body = "\n---\n".join([b.inner_text().strip() for b in body_els if b.inner_text().strip()])
                body_hash = hashlib.md5(_normalize_gmail_text(full_body).encode("utf-8")).hexdigest()[:16] if full_body else ""

                if thread_id in cache:
                    cached_opened = cache[thread_id]
                    if not _has_opened_thread_new_activity(row_info, num_msgs, last_sender, body_hash, cached_opened, cfg):
                        print(f"Цепочка '{subj_text}' уже была обработана ранее ({cached_opened.get('status')}), новых ответов нет — пропускаем.")
                        if not dry_run:
                            _update_cache_entry(
                                cache,
                                cache_index,
                                thread_id,
                                _row_metadata_updates(
                                    row_info,
                                    num_msgs=num_msgs,
                                    last_sender=last_sender,
                                    body_hash=body_hash,
                                    is_unread=False,
                                ),
                            )
                        idx += 1
                        results["skipped"] += 1
                        continue

                email_data = {
                    "sender": sender_name,
                    "subject": subj_text,
                    "body": full_body or snip_text
                }

                results["total_scanned"] += 1

                print("Анализ содержания через нейросеть...")
                if streamer:
                    streamer.update(action=f"Анализ письма от {sender_name}...", url=page.url)
                    streamer.snap_and_send(page, f"Анализ письма от {sender_name}...")
                page.wait_for_timeout(200)
                decision = analyze_email_with_llm(llm_client, model_name, cfg, email_data)
                page = ensure_active_page(context, page)
                if not page or page.is_closed() or not is_context_alive(context):
                    print("[Gmail Agent] Восстановление сессии браузера после работы нейросети...")
                    if p and data_dir:
                        context, page = respawn_gmail_session(
                            p, data_dir, headless, streamer,
                            target_hash=f"#inbox/{thread_id}" if thread_id and not thread_id.startswith(("inbox_", "ad_")) else "#inbox",
                            old_context=context
                        )
                    if not page or page.is_closed() or not is_context_alive(context):
                        print("Не удалось восстановить сессию браузера после работы нейросети.")
                        results["errors"] += 1
                        break

                is_job = decision.get("is_job_related", False)
                classification = decision.get("classification", "other")
                company = decision.get("company", "")
                reason = decision.get("reason", "")
                action_details = decision.get("action_details", {})

                print(f"Вердикт LLM: {classification.upper()} | Компания: {company or 'Н/Д'}")
                print(f"Причина: {reason}")
                if streamer:
                    streamer.update(action=f"Вердикт: {classification.upper()} ({company or sender_name})", url=getattr(page, "url", ""))
                    streamer.snap_and_send(page, f"Вердикт: {classification.upper()}")

                base_meta = _row_metadata_updates(
                    row_info,
                    num_msgs=num_msgs,
                    last_sender=last_sender,
                    body_hash=body_hash,
                    is_unread=False,
                )

                if not is_job or classification == "other":
                    print("Письмо не связано с вакансиями. Оставляем во входящих и запоминаем.")
                    if not dry_run:
                        _update_cache_entry(
                            cache,
                            cache_index,
                            thread_id,
                            {
                                "status": "not_job_related",
                                "is_ephemeral_ad": bool(row_info.get("is_ad") or thread_id.startswith("ad_")),
                                "removed_from_inbox": False,
                                "processed_at": now.isoformat(),
                                **base_meta,
                            },
                        )
                    results["skipped"] += 1
                    idx += 1

                elif classification == "rejection":
                    print(f"[ОТКАЗ] Перемещаем на ярлык '{LABEL_REJECTION}'...")
                    if streamer:
                        streamer.update(action=f"Перемещение в '{LABEL_REJECTION}': {company or sender_name}", url=page.url)
                        streamer.snap_and_send(page, "Перенос в отказ")
                    removed = False
                    if not dry_run:
                        removed = apply_label_and_remove_inbox(page, LABEL_REJECTION)
                        update_applied_history_with_rejection(company, reason, subj_text)
                        _update_cache_entry(
                            cache,
                            cache_index,
                            thread_id,
                            {
                                "status": "rejection",
                                "company": company,
                                "reason": reason,
                                "removed_from_inbox": bool(removed),
                                "processed_at": now.isoformat(),
                                **base_meta,
                            },
                        )
                    if not dry_run and not removed:
                        print(f"Не удалось убрать письмо от '{company or sender_name}' из Входящих (учтено в БД).")
                    results["rejections"] += 1
                    if dry_run or not removed:
                        idx += 1

                elif classification == "confirmation":
                    print(f"[ОЖИДАНИЕ] Подтверждение получения заявки от {company or sender_name}. Перемещаем на ярлык '{LABEL_WAITING}'...")
                    if streamer:
                        streamer.update(action=f"Перемещение в '{LABEL_WAITING}': {company or sender_name}", url=page.url)
                        streamer.snap_and_send(page, "Перенос в ожидание")
                    removed = False
                    if not dry_run:
                        removed = apply_label_and_remove_inbox(page, LABEL_WAITING)
                        _update_cache_entry(
                            cache,
                            cache_index,
                            thread_id,
                            {
                                "status": "waiting",
                                "company": company,
                                "removed_from_inbox": bool(removed),
                                "processed_at": now.isoformat(),
                                **base_meta,
                            },
                        )
                    if not dry_run and not removed:
                        print(f"Не удалось убрать письмо от '{company or sender_name}' из Входящих (учтено в БД).")
                    results["waiting"] += 1
                    if dry_run or not removed:
                        idx += 1

                elif classification == "requires_action":
                    action_type = action_details.get("action_type", "")
                    confidence = action_details.get("confidence", "low")
                    suggested_reply = action_details.get("suggested_reply", "").strip()
                    requires_cv = action_details.get("requires_cv", False)
                    cv_lang = action_details.get("cv_lang", "ru")

                    can_auto_reply = (confidence == "high" and suggested_reply) or (action_type == "send_cv")

                    if can_auto_reply:
                        if not suggested_reply:
                            from core.llm import get_candidate_own_identifiers
                            own_ids_rep = get_candidate_own_identifiers(cfg=cfg)
                            if cv_lang == "en":
                                rep_name = own_ids_rep["name_en"] or own_ids_rep["name_ru"]
                                suggested_reply = (
                                    "Hello! Please find attached my updated resume. I would be happy to discuss how my background aligns with your role. Best regards"
                                    + (f", {rep_name}" if rep_name else ".")
                                )
                            else:
                                rep_name = own_ids_rep["name_ru"] or own_ids_rep["name_en"]
                                suggested_reply = (
                                    "Добрый день! Во вложении направляю актуальное резюме. Буду рад обсудить подробности и ответить на ваши вопросы. С уважением"
                                    + (f", {rep_name}" if rep_name else ".")
                                )

                        print(f"✉[АВТО-ОТВЕТ] Отвечаем работодателю (резюме: {requires_cv}):\n\"{suggested_reply[:120]}...\"")
                        if streamer:
                            streamer.update(action=f"✉Отправка ответа с резюме: {company or sender_name}", url=page.url)
                            streamer.snap_and_send(page, "Отправка резюме")
                        removed = False
                        if not dry_run:
                            reply_success = reply_to_thread(page, suggested_reply, attach_cv=requires_cv, cv_lang=cv_lang, cfg=cfg)
                            if reply_success:
                                results["replied"] += 1
                                removed = apply_label_and_remove_inbox(page, LABEL_WAITING)
                                results["waiting"] += 1
                                reply_meta = dict(base_meta)
                                reply_meta["num_msgs"] = num_msgs + 1
                                reply_meta["msg_count"] = max(int(row_info.get("msg_count") or 1), num_msgs) + 1
                                reply_meta["last_sender"] = next(iter(_get_own_emails(cfg)), "me")
                                _update_cache_entry(
                                    cache,
                                    cache_index,
                                    thread_id,
                                    {
                                        "status": "waiting_reply",
                                        "company": company,
                                        "reply_text": suggested_reply,
                                        "own_reply_text": suggested_reply[:120],
                                        "awaiting_post_reply_sync": not bool(removed),
                                        "removed_from_inbox": bool(removed),
                                        "processed_at": now.isoformat(),
                                        **reply_meta,
                                    },
                                )
                                notify_user_macos("Почта: отправлен ответ", f"Ответ отправлен для {company}: {subj_text}")
                        if dry_run or not removed:
                            idx += 1

                    else:
                        print("[ТРЕБУЕТСЯ ВНИМАНИЕ] Вопрос нестандартный / низкая уверенность.")
                        print(f"Переносим на ярлык '{LABEL_ATTENTION}' для ручного ответа!")
                        if streamer:
                            streamer.update(action=f"Перемещение в '{LABEL_ATTENTION}': {company or sender_name}", url=page.url)
                            streamer.snap_and_send(page, "Требуется внимание")
                        removed = False
                        is_llm_offline_fallback = (
                            action_type == "uncertain_manual_review"
                            and "нейросеть временно недоступна" in (reason or "").lower()
                        )
                        if not dry_run:
                            removed = apply_label_and_remove_inbox(page, LABEL_ATTENTION)
                            if removed or not is_llm_offline_fallback:
                                _update_cache_entry(
                                    cache,
                                    cache_index,
                                    thread_id,
                                    {
                                        "status": "attention_required",
                                        "company": company,
                                        "reason": reason,
                                        "removed_from_inbox": bool(removed),
                                        "processed_at": now.isoformat(),
                                        **base_meta,
                                    },
                                )
                        if not dry_run and not removed:
                            print(f"Не удалось убрать письмо от '{company or sender_name}' из Входящих (учтено в БД).")
                        results["attentions"] += 1
                        if dry_run or not removed:
                            idx += 1
                        notify_user_macos("Почта: ТРЕБУЕТСЯ ВНИМАНИЕ", f"Новое письмо от {company}: {subj_text}")

            except Exception as e_row:
                err_msg = str(e_row).lower()
                session_lost = (
                    not page
                    or page.is_closed()
                    or not is_context_alive(context)
                    or "closed" in err_msg
                )
                if not session_lost and any(tok in err_msg for tok in ["not attached", "stale", "execution context"]):
                    needs_rows_refresh = True
                    continue
                print(f"Ошибка обработки входящей строки #{idx}: {e_row}")
                if session_lost and last_crashed_idx != idx and p and data_dir:
                    last_crashed_idx = idx
                    needs_rows_refresh = True
                    context, page = respawn_gmail_session(
                        p, data_dir, headless, streamer, target_hash="#inbox", old_context=context
                    )
                    if not context or not page:
                        results["errors"] += 1
                        break
                    continue
                results["errors"] += 1
                idx += 1
            finally:
                if email_opened and page and not page.is_closed() and is_context_alive(context):
                    page = ensure_inbox_view(context, page)
                    time.sleep(0.4)

    return context, page

def process_gmail_inbox(
    max_emails: int = 0,
    unread_only: bool = False,
    check_followups: bool = True,
    followup_min_days: float = 7.0,
    timeout_days: float = 14.0,
    max_followups: int = 0,
    headless: bool = None,
    dry_run: bool = False,
    period: str = "all"
) -> dict:
    """
    Полный цикл работы с почтой:
    1. Анализ входящих писем (отказы, ответы с резюме, внимание).
    2. Анализ отправленных откликов (вежливые follow-up и таймауты).
    """
    if headless is None:
        headless = os.environ.get("AGENT_HEADLESS", "1") == "1"

    cfg = load_json(CONFIG_PATH, {})
    llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    data_dir = resolve_gmail_data_dir()
    cleanup_stale_singleton_lock(data_dir)

    cache = load_processed_threads()
    cache_index = _build_gmail_cache_index(cache)
    results = {
        "total_scanned": 0,
        "rejections": 0,
        "attentions": 0,
        "waiting": 0,
        "replied": 0,
        "skipped": 0,
        "followups_sent": 0,
        "auto_rejected": 0,
        "errors": 0
    }

    has_email_limit = bool(max_emails and max_emails > 0)
    limit_label = f"макс {max_emails}" if has_email_limit else "все до конца"

    print("\n" + "=" * 75)
    print("[GMAIL AGENT] ПОЛНЫЙ АВТОНОМНЫЙ ЦИКЛ ОБРАБОТКИ ПОЧТЫ")
    print(f"Профиль: {data_dir}")
    print(f"Модель LLM: {model_name}")
    print(f"Входящие ({limit_label}) | Follow-up ({followup_min_days}д) | Таймаут ({timeout_days}д) | Dry-run: {dry_run} | Режим: {'Встроенный браузер (headless/stream)' if headless else 'Видимый (окно открыто)'}")
    print("=" * 75 + "\n")

    with sync_playwright() as p:
        auth_cleanup_lock(data_dir)
        try:
            context = launch_auth_browser(
                p,
                user_data_dir=data_dir,
                headless=headless,
                viewport={"width": 1080, "height": 1920},
                offscreen_mode=headless,
                prefer_system_chrome=True,
            )
            inject_platform_cookies(context, "https://mail.google.com")
        except Exception as e:
            print(f"Ошибка запуска Chromium: {e}")
            results["errors"] += 1
            return results

        context.add_init_script("""
            const _origOpen = window.open;
            window.open = function(url, target, features) {
                return _origOpen.call(this, url, target || '_blank');
            };
            window.close = function() {
                console.log('[Autopilot] Intercepted window.close() call');
            };
        """)

        streamer = None
        try:
            page = context.pages[0] if (context.pages and not context.pages[0].is_closed()) else context.new_page()
            Stealth(iframe_content_window=False).apply_stealth_sync(page)

            streamer = BrowserStreamer(stage_name="Gmail Web")
            streamer.attach(page, context)
            streamer.update(action="Подключение к Gmail Inbox...", url="https://mail.google.com/mail/u/0/#inbox")

            print("[Часть 1] Переход в Gmail Inbox...")
            page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3500)
            streamer.snap_and_send(page, "Gmail Inbox загружен")

            if "signin" in page.url.lower() or "accounts.google.com" in page.url.lower():
                streamer.update(action="Требуется выбор аккаунта или вход Google...", url=page.url)
                streamer.snap_and_send(page, "Вход в аккаунт Google")
                auto_handle_google_account_chooser(page)
                page.wait_for_timeout(2500)
                curr_u = getattr(page, "url", "") or ""
                if "mail.google.com" in curr_u and "signin" not in curr_u and "accounts.google.com" not in curr_u:
                    print("[Gmail] Вход успешно выполнен через сохраненный профиль!")
                else:
                    print("[Gmail] Обнаружена страница входа Google. Ожидание авторизации во встроенном браузере Studio (до 60 сек)...")
                    notify_user_macos("Gmail: требуется авторизация", "Завершите вход во встроенном браузере Studio")
                    for _ in range(60):
                        page = ensure_active_page(context, page)
                        if not page:
                            break
                        auto_handle_google_account_chooser(page)
                        try:
                            streamer.process_interactions(page)
                            page.wait_for_timeout(1000)
                        except Exception:
                            pass
                        curr_u = getattr(page, "url", "") or ""
                        if "mail.google.com/mail" in curr_u.lower() and "signin" not in curr_u.lower() and "accounts.google.com" not in curr_u.lower():
                            print("[Gmail] Вход успешно выполнен! Продолжаем...")
                            streamer.update(action="Вход в Gmail успешно выполнен!", url=curr_u)
                            streamer.snap_and_send(page, "Вход выполнен")
                            break
                    else:
                        print("[AUTH_REQUIRED] gmail")
                        print("[Gmail] Время ожидания авторизации (60 сек) истекло. Нажмите «Логин» рядом с этапом Gmail.")
                        results["auth_required"] = True
                        return results

            page = ensure_active_page(context, page)
            if not page:
                print("[Gmail] Страница недоступна.")
                return results

            context, page = scan_gmail_inbox_pages(
                context=context,
                page=page,
                llm_client=llm_client,
                model_name=model_name,
                cfg=cfg,
                cache=cache,
                cache_index=cache_index,
                results=results,
                max_emails=max_emails,
                unread_only=unread_only,
                dry_run=dry_run,
                period=period,
                streamer=streamer,
                p=p,
                data_dir=data_dir,
                headless=headless,
            )

            if check_followups:
                print("\n" + "=" * 70)
                print("[Часть 2] Проверка отправленных откликов на необходимость Follow-up...")
                print("=" * 70)
                page = ensure_active_page(context, page)
                if not page or page.is_closed() or not is_context_alive(context):
                    context, page = respawn_gmail_session(
                        p, data_dir, headless, streamer, target_hash="#sent", old_context=context
                    )

                if not page:
                    print("Не удалось восстановить страницу для раздела 'Отправленные'.")
                else:
                    streamer.update(action="Проверка отправленных писем (Follow-up & таймауты)...", url="https://mail.google.com/mail/u/0/#sent")
                    context, page, fu_stats = process_followups_and_stale_applications(
                        context=context,
                        page=page,
                        cfg=cfg,
                        followup_min_days=followup_min_days,
                        timeout_days=timeout_days,
                        max_followups=max_followups,
                        dry_run=dry_run,
                        streamer=streamer,
                        p=p,
                        data_dir=data_dir,
                        headless=headless,
                        cache=cache,
                        cache_index=cache_index,
                    )
                    results["followups_sent"] = fu_stats.get("followups_sent", 0)
                    results["auto_rejected"] = fu_stats.get("auto_rejected", 0)

        finally:
            if streamer:
                try:
                    streamer.stop()
                except Exception:
                    pass
            try:
                if context:
                    context.close()
            except Exception:
                pass

    print("\n" + "=" * 75)
    print("[ИТОГОВЫЙ ОТЧЕТ GMAIL AGENT]")
    print(f"• Всего проверено входящих писем: {results['total_scanned']}")
    print(f"• Перемещено в '{LABEL_REJECTION}': {results['rejections']}")
    print(f"• Перемещено в '{LABEL_ATTENTION}': {results['attentions']}")
    print(f"• Перемещено в '{LABEL_WAITING}': {results['waiting']}")
    print(f"• ✉Отправлено авто-ответов с резюме: {results['replied']}")
    print(f"• Отправлено вежливых Follow-up: {results['followups_sent']}")
    print(f"• Зафиксировано молчаливых отказов (>14д): {results['auto_rejected']}")
    print(f"• Пропущено: {results['skipped']}")
    print("=" * 75 + "\n")

    return results

def main():
    parser = argparse.ArgumentParser(description="Gmail Inbox & Follow-up Job Search Agent")
    parser.add_argument("--max-emails", type=int, default=0, help="Максимальное количество входящих писем для анализа за запуск (0 = без ограничений, до конца Входящих)")
    parser.add_argument("--unread-only", action="store_true", help="Проверять только непрочитанные письма")
    parser.add_argument("--no-followups", action="store_true", help="Отключить проверку и отправку Follow-up")
    parser.add_argument("--followup-days", type=float, default=7.0, help="Минимальное количество дней до отправки напоминания (по умолчанию 7.0)")
    parser.add_argument("--timeout-days", type=float, default=14.0, help="Количество дней тишины до авто-отказа (по умолчанию 14.0)")
    parser.add_argument("--max-followups", type=int, default=0, help="Максимальное количество follow-up за один запуск (0 = без ограничений)")
    parser.add_argument("--headless", action="store_true", default=None, help="Запустить в фоновом режиме (по умолчанию определяется переменной AGENT_HEADLESS=1)")
    parser.add_argument("--headful", "--no-headless", action="store_true", default=False, help="Запустить с видимым окном браузера")
    parser.add_argument("--dry-run", action="store_true", help="Только анализировать без отправки писем и изменения ярлыков")
    parser.add_argument("--period", type=str, default="all", help="Период анализа писем (1, 2, 3, 7, 14, 21, 30 или all/бесконечно)")
    args = parser.parse_args()

    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    if args.headful:
        is_headless = False
    elif args.headless is not None:
        is_headless = args.headless

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Gmail Inbox")

    res = process_gmail_inbox(
        max_emails=args.max_emails,
        unread_only=args.unread_only,
        check_followups=not args.no_followups,
        followup_min_days=args.followup_days,
        timeout_days=args.timeout_days,
        max_followups=args.max_followups,
        headless=is_headless,
        dry_run=args.dry_run,
        period=args.period
    )
    if isinstance(res, dict) and res.get("auth_required"):
        sys.exit(3)

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
