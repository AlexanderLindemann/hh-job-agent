#!/usr/bin/env python3
"""
gmail_inbox_agent.py — Автономный агент обработки почты Gmail соискателя через Gmail API (чистый REST).

1. ВХОДЯЩИЕ (Inbox):
   - Анализирует каждое входящее письмо через LLM (структура трета берётся из Gmail API, без браузерной DOM-автоматизации).
   - Если отказ по вакансии -> навешивает ярлык "Отказ" и убирает из Входящих (labels.modify).
   - Если автоподтверждение получения отклика -> ярлык "Ожидание" (не оставляя во Входящих).
   - Если просят резюме / стандартный вопрос -> отвечает с CV (PDF-вложение raw MIME) и перемещает в "Ожидание".
   - Если нейросеть не уверена / нестандартный вопрос -> ярлык "Внимание" + macOS уведомление.

2. ИСХОДЯЩИЕ И НАПОМИНАНИЯ (Follow-up & Silent Rejection):
   - Проверяет отправленные отклики (in:sent):
     * Если прошло >= followup_min_days дней без ответа -> ровно 1 тактичный Follow-up в ту же ветку + ярлык "Ожидание".
     * Если прошло >= timeout_days (или 7 дней после Follow-up) в тишине -> ярлык "Отказ" (молчаливый отказ / Ghosting).

3. ОТЧЁТ: пишет data-driven HTML-отчёт (reports/gmail_inbox_report.html) в Gmail-стиле
   с ярлыками Отказ / Ожидание / Внимание и текстами отправленных ответов.

Авторизация: OAuth Desktop-клиент (client_secret.json) + токен gmail_api_token.json;
одноразовый вход — auth/gmail_api_login.py. Без токена агент печатает инструкцию и завершается с кодом 3.
"""

import os
import sys
import re
import json
import time
import hashlib
import argparse
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core.llm import get_llm_client, safe_chat_completion, parse_general_json
from ats.captcha_solver import notify_macos
from core import db
from core import gmail_api

CONFIG_PATH = os.path.abspath("./config.json")

LABEL_REJECTION = "Отказ"
LABEL_ATTENTION = "Внимание"
LABEL_WAITING = "Ожидание"

REPORT_PATH = os.path.join(PROJECT_DIR, "reports", "gmail_inbox_report.html")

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

# ---------------------------------------------------------------------------
# Кэш обработанных цепочек (SQLite gmail_threads)
# ---------------------------------------------------------------------------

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

def _is_own_sender(sender_str: str, cfg: dict = None) -> bool:
    s_low = (sender_str or "").strip().lower()
    if not s_low:
        return False
    own_emails = {"contact.lindemann@gmail.com"}
    if cfg and isinstance(cfg.get("candidate"), dict):
        cand_em = (cfg["candidate"].get("email") or "").strip().lower()
        if cand_em:
            own_emails.add(cand_em)
    if any(em in s_low for em in own_emails):
        return True
    return s_low in {"я", "me"}

def _build_gmail_cache_index(cache: dict) -> dict:
    """Строит индекс быстрого поиска по row_thread_id, last_msg_id и row_sig."""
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

def thread_to_row_info(parsed: dict) -> dict:
    """Преобразует полностью разобранный тред Gmail API в row_info-совместимый dict для кэш-логики."""
    info = {
        "row_thread_ids": [parsed.get("thread_id", "")],
        "row_thread_id": parsed.get("thread_id", ""),
        "last_msg_id": parsed.get("last_msg_id", ""),
        "is_unread": bool(parsed.get("is_unread")),
        "sender_name": parsed.get("sender_name") or "Unknown",
        "sender_emails": [parsed.get("sender_email", "")] if parsed.get("sender_email") else [],
        "msg_count": int(parsed.get("msg_count") or 1),
        "subject": parsed.get("subject") or "",
        "snippet": parsed.get("snippet") or "",
        "date_str": parsed["date"].strftime("%d %b %Y") if parsed.get("date") else "",
        "date_title": parsed["date"].isoformat() if parsed.get("date") else "",
        "is_ad": False,
    }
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
    """Проверяет по содержимому трета, появились ли новые сообщения (в т.ч. для старых записей БД без msg-идентификаторов)."""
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

def parse_gmail_date(txt: str, current_year: int = None) -> datetime:
    """Парсит дату из текстовых записей (русский/английский форматы). Оставлен для legacy-кэша."""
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
    """Генерирует тактичное вежливое напоминание в ветку переписки."""
    clean_vac = vacancy_title.replace("Отклик на вакансию:", "").strip()
    clean_comp = f" в {company}" if company and company.lower() not in clean_vac.lower() else ""
    if is_en:
        return (
            "Hello!\n\n"
            f"I wanted to politely follow up on my application for the {clean_vac} position"
            + (f" at {company}" if company else "")
            + ".\n\n"
            "Please let me know if you need any additional details, references, or code samples. "
            "I would be glad to arrange a brief call to discuss how my background in Senior Java/Kotlin backend "
            "and microservices fits your team.\n\n"
            "Best regards,\n"
            "Aleksandr Lindemann\n"
            "Telegram: @A_lindemann\n"
            "Resume: https://aleksandrs.store/cv\n"
            "Email: contact.lindemann@gmail.com"
        )
    else:
        return (
            "Добрый день!\n\n"
            f"Хотел тактично поинтересоваться, удалось ли ознакомиться с моим откликом и резюме на позицию {clean_vac}{clean_comp}?\n\n"
            "С удовольствием отвечу на любые уточняющие вопросы и готов подробнее рассказать о своем коммерческом опыте "
            "в Senior Java / Kotlin, Spring Boot и Kafka на кратком онлайн-созвоне.\n\n"
            "С уважением,\n"
            "Александр Линдеманн\n"
            "Telegram: @A_lindemann\n"
            "Резюме: https://aleksandrs.store/cv\n"
            "Email: contact.lindemann@gmail.com"
        )

def find_recipient_email_for_thread(subj: str, company: str, applied_history: list, thread: dict = None) -> str:
    """
    Определяет точный email получателя отклика:
    1. По базе откликов в SQLite (job_agent.db).
    2. По полю To в сообщениях разобранного трета Gmail API (в #sent получатель
       указан в To-заголовке собственных исходящих сообщений).
    """
    comp_low = company.lower().strip() if company else ""
    subj_low = subj.lower().strip() if subj else ""

    for h in applied_history:
        h_comp = str(h.get("company", "")).lower()
        h_title = str(h.get("title", "")).lower()
        if (comp_low and len(comp_low) > 2 and comp_low in h_comp) or (h_title and len(h_title) > 4 and h_title in subj_low):
            m = re.search(r'[\w\.-]+@[\w\.-]+\.\w+', str(h.get("reason", "")) + " " + str(h.get("url", "")))
            if m:
                found_em = m.group(0).lower()
                if "contact.lindemann@gmail.com" not in found_em:
                    return found_em

    if thread:
        own_emails = {"contact.lindemann@gmail.com"}
        for m in thread.get("messages") or []:
            for addr in re.findall(r'[\w\.-]+@[\w\.-]+\.\w+', m.get("to", "") or ""):
                em = addr.lower()
                if em in own_emails:
                    continue
                if any(ign in em for ign in ["sentry", "google", "vercel", "github", "render", "service"]):
                    continue
                return em

    return ""

def analyze_email_with_llm(client, model_name: str, cfg: dict, email_data: dict, qa_cfg: dict = None) -> dict:
    """
    Анализирует входящее письмо с помощью LLM:
    - is_job_related: bool
    - classification: 'rejection' | 'confirmation' | 'requires_action' | 'other'
    - company: str
    - reason: str
    - action_details: dict
    """
    candidate = cfg.get("candidate", {})
    cand_info = (
        f"Соискатель: {candidate.get('name', 'Александр Линдеманн')} ({candidate.get('name_en', 'Aleksandr Lindemann')})\n"
        f"Должность: {candidate.get('title', 'Senior Java / Kotlin Backend Developer')}\n"
        f"Опыт: 5+ лет, Spring Boot, Microservices, Kafka, PostgreSQL\n"
        f"Локация: {candidate.get('location', 'Дананг / Удаленно')}\n"
        f"ЗП: {candidate.get('salary_expectation_rub', 'от 200 000 руб')} / {candidate.get('salary_expectation_usd', 'от $2400 USD')}\n"
        f"Контакты: TG {candidate.get('telegram', '@A_lindemann')}, Email {candidate.get('email', 'contact.lindemann@gmail.com')}"
    )

    subj = (email_data.get('subject', '') or '').strip()
    sender = (email_data.get('sender', '') or '').strip()
    base_body = (email_data.get('body', '') or '').strip()
    clean_body = re.sub(r'[ \t]+', ' ', base_body)
    clean_body = re.sub(r'\n{3,}', '\n\n', clean_body).strip()

    if not qa_cfg:
        try:
            from core.llm import load_qa_answers
            qa_cfg = load_qa_answers()
        except Exception:
            pass

    from core.llm import build_candidate_knowledge_context, build_qa_knowledge_context, load_qa_answers
    qa_cfg = load_qa_answers()
    dossier = build_candidate_knowledge_context(candidate, lang="ru")
    target_q = f"{sender} {subj} {clean_body[:400]}"
    qa_context = build_qa_knowledge_context(qa_cfg, lang="ru", target_query=target_q, max_items=None)

    def build_prompt(body_text):
        return f"""Ты персональный ИИ-ассистент Александра Линдеманна (Senior Java / Kotlin Backend Developer).
Проанализируй входящее письмо и классифицируй его СТРОГО по смыслу:

СОИСКАТЕЛЬ И РЕЗЮМЕ:
{dossier}

БАЗА ПРОВЕРЕННЫХ ОТВЕТОВ СОИСКАТЕЛЯ (ПЕРВОИСТОЧНИК ИСТИНЫ):
{qa_context}

ВХОДЯЩЕЕ ПИСЬМО:
От: {sender}
Тема: {subj}
Текст:
{body_text}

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
            print(f"[LLM] Ожидание Metal-памяти перед повтором ({pause}с, попытка {attempt + 1}/3)...")
            time.sleep(pause)
            prompt = build_prompt(_fit_body_to_budget(clean_body, 3000))
        else:
            prompt = build_prompt(_fit_body_to_budget(clean_body, 6000))

        try:
            resp = safe_chat_completion(
                client,
                model=model_name,
                messages=[
                    {"role": "system", "content": "Ты эксперт-аналитик деловой переписки. Отвечай строго валидным JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.0,
                max_tokens=1000
            )
            msg = resp.choices[0].message
            content = msg.content or ""
            reasoning = getattr(msg, "reasoning_content", "") or ""
            parsed = parse_general_json(content) or parse_general_json(reasoning)
            if parsed and isinstance(parsed, dict) and "classification" in parsed:
                return parsed
            else:
                raw_preview = (content or reasoning)[:150].replace('\n', ' ')
                print(f"[Gmail] Ответ модели не содержит 'classification' (попытка {attempt + 1}/3): {raw_preview}")
        except Exception as e:
            print(f"Ошибка вызова LLM (попытка {attempt + 1}/3): {e}")
            if attempt == 2:
                break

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

# ---------------------------------------------------------------------------
# Тонкие обёртки над Gmail API (имена сохранены для тестов, мокаются на уровне модуля)
# ---------------------------------------------------------------------------

def apply_label_and_remove_inbox(service, thread_id: str, target_label_name: str) -> bool:
    """Навешивает ярлык на тред и убирает его из Входящих (labels.modify через API)."""
    try:
        service.modify_labels(thread_id, add_names=[target_label_name], remove_names=["INBOX"])
        print(f"[Gmail API] Письмо перемещено в ярлык '{target_label_name}'!")
        return True
    except Exception as e:
        print(f"Ошибка перемещения письма на ярлык '{target_label_name}': {e}")
        return False

def apply_label_to_thread(service, thread_id: str, target_label_name: str) -> bool:
    """Присваивает треду ярлык (работает и для #sent, и для #inbox)."""
    try:
        service.modify_labels(thread_id, add_names=[target_label_name])
        print(f"[Gmail API] Присвоен ярлык '{target_label_name}'!")
        return True
    except Exception as e:
        print(f"Ошибка присвоения ярлыка '{target_label_name}': {e}")
        return False

def reply_to_thread(service, thread_id: str, reply_text: str, attach_cv: bool = False, cv_lang: str = "ru", cfg: dict = None) -> bool:
    """Отвечает в тред через API (messages.send с In-Reply-To/References), опционально с CV."""
    try:
        attach_path = None
        if attach_cv:
            if cfg and "cv_files" in cfg:
                attach_path = cfg["cv_files"].get(cv_lang) or cfg["cv_files"].get("ru") or cfg["cv_files"].get("en")
            if not attach_path or not os.path.exists(attach_path):
                attach_path = "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf"
            if not os.path.exists(attach_path):
                attach_path = None

        if attach_path:
            print(f"[Gmail API] Прикрепляем файл резюме ({cv_lang}): {os.path.basename(attach_path)}...")
        service.reply_to_thread(thread_id, reply_text.strip(), attach_cv_path=attach_path)
        print("[Gmail API] Ответ успешно отправлен работодателю!")
        return True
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

# ---------------------------------------------------------------------------
# Основной поток: Входящие
# ---------------------------------------------------------------------------

def scan_inbox_threads(
    service,
    llm_client,
    model_name: str,
    cfg: dict,
    cache: dict,
    cache_index: dict,
    results: dict,
    threads: list,
    max_emails: int = 0,
    dry_run: bool = False,
    period: str = "all",
    now: datetime = None,
    report_rows: list = None,
) -> None:
    """Проходит по разобранным тредам Входящих, пропуская уже учтённые цепочки без новых ответов."""
    has_email_limit = bool(max_emails and max_emails > 0)
    now = now or datetime.now()

    def _limit_reached():
        return has_email_limit and results["total_scanned"] >= max_emails

    print(f"Найдено цепочек во Входящих (Gmail API): {len(threads)}")

    for parsed in threads:
        if _limit_reached():
            break
        try:
            row_info = thread_to_row_info(parsed)
            thread_id = parsed.get("thread_id", "")
            sender_name = row_info.get("sender_name") or "Unknown"
            subj_text = row_info.get("subject") or "Без темы"
            snip_text = row_info.get("snippet") or ""

            infra_bots = ["sentry", "vercel", "render services"]
            if any(s in sender_name.lower() for s in infra_bots):
                results["skipped"] += 1
                continue

            p_str = str(period).lower().strip()
            if p_str not in ["all", "inf", "infinite", "none"]:
                try:
                    max_days = float(p_str)
                    sent_dt = parsed.get("date")
                    if sent_dt:
                        age_days = (now - sent_dt).total_seconds() / 86400.0
                        if age_days > max_days:
                            print(f"Письмо от {sender_name} ('{subj_text}') датировано {sent_dt.date()} ({age_days:.1f} дн. > {max_days} дн.). Пропускаем по фильтру периода.")
                            results["skipped"] += 1
                            continue
                except Exception:
                    pass

            matched_tid, cached_match = _lookup_cached_thread(cache, cache_index, row_info)
            num_msgs = int(parsed.get("msg_count") or 1)
            last_sender = parsed.get("last_sender_email") or ""
            body_hash = hashlib.md5(_normalize_gmail_text(parsed.get("body") or "").encode("utf-8")).hexdigest()[:16]

            if cached_match:
                has_new_activity, should_sync_own = _has_thread_new_activity(row_info, cached_match)
                if not has_new_activity and thread_id in cache:
                    # Legacy-записи БД могут не содержать msg-идентификаторов — проверяем содержимое.
                    if not _has_opened_thread_new_activity(row_info, num_msgs, last_sender, body_hash, cache[thread_id], cfg):
                        has_new_activity = False
                if should_sync_own and not dry_run:
                    _update_cache_entry(
                        cache,
                        cache_index,
                        matched_tid,
                        {**_row_metadata_updates(row_info, num_msgs=num_msgs, last_sender=last_sender, body_hash=body_hash, is_unread=False), "awaiting_post_reply_sync": False},
                    )
                if not has_new_activity:
                    prev_status = cached_match.get("status")
                    print(f"Цепочка от '{sender_name}' ('{subj_text}') уже учтена ({prev_status}), новых ответов нет — пропускаем.")
                    results["skipped"] += 1
                    continue
                print(f"В цепочке от '{sender_name}' ('{subj_text}') обнаружен новый ответ (статус был '{cached_match.get('status')}') — анализируем!")

            counter_label = f"{results['total_scanned'] + 1}/{max_emails}" if has_email_limit else f"#{results['total_scanned'] + 1}"
            print("\n" + "-" * 60)
            print(f"[{counter_label}] Входящее от: {sender_name}")
            print(f"Тема: {subj_text}")

            email_data = {
                "sender": sender_name,
                "subject": subj_text,
                "body": parsed.get("body") or snip_text
            }

            results["total_scanned"] += 1
            print("Анализ содержания через нейросеть...")
            decision = analyze_email_with_llm(llm_client, model_name, cfg, email_data)

            is_job = decision.get("is_job_related", False)
            classification = decision.get("classification", "other")
            company = decision.get("company", "")
            reason = decision.get("reason", "")
            action_details = decision.get("action_details", {})

            print(f"Вердикт LLM: {classification.upper()} | Компания: {company or 'Н/Д'}")
            print(f"Причина: {reason}")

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
                if report_rows is not None:
                    report_rows.append({
                        "sender": sender_name, "subject": subj_text, "company": company or sender_name,
                        "label": "", "status": "not_job_related", "reply_text": "",
                        "date": parsed["date"].strftime("%d.%m.%Y %H:%M") if parsed.get("date") else "",
                        "snippet": snip_text,
                    })
                results["skipped"] += 1

            elif classification == "rejection":
                print(f"[ОТКАЗ] Перемещаем на ярлык '{LABEL_REJECTION}'...")
                removed = False
                if not dry_run:
                    removed = apply_label_and_remove_inbox(service, thread_id, LABEL_REJECTION)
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
                if report_rows is not None:
                    report_rows.append({
                        "sender": sender_name, "subject": subj_text, "company": company or sender_name,
                        "label": LABEL_REJECTION, "status": "rejection", "reply_text": "",
                        "date": parsed["date"].strftime("%d.%m.%Y %H:%M") if parsed.get("date") else "",
                        "snippet": reason or snip_text,
                    })
                results["rejections"] += 1

            elif classification == "confirmation":
                print(f"[ОЖИДАНИЕ] Подтверждение получения заявки от {company or sender_name}. Перемещаем на ярлык '{LABEL_WAITING}'...")
                removed = False
                if not dry_run:
                    removed = apply_label_and_remove_inbox(service, thread_id, LABEL_WAITING)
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
                if report_rows is not None:
                    report_rows.append({
                        "sender": sender_name, "subject": subj_text, "company": company or sender_name,
                        "label": LABEL_WAITING, "status": "waiting", "reply_text": "",
                        "date": parsed["date"].strftime("%d.%m.%Y %H:%M") if parsed.get("date") else "",
                        "snippet": snip_text,
                    })
                results["waiting"] += 1

            elif classification == "requires_action":
                action_type = action_details.get("action_type", "")
                confidence = action_details.get("confidence", "low")
                suggested_reply = action_details.get("suggested_reply", "").strip()
                requires_cv = action_details.get("requires_cv", False)
                cv_lang = action_details.get("cv_lang", "ru")

                can_auto_reply = (confidence == "high" and suggested_reply) or (action_type == "send_cv")

                if can_auto_reply:
                    if not suggested_reply:
                        if cv_lang == "en":
                            suggested_reply = "Hello! Please find attached my updated resume. I would be happy to discuss how my background aligns with your role. Best regards, Aleksandr Lindemann"
                        else:
                            suggested_reply = "Добрый день! Во вложении направляю актуальное резюме. Буду рад обсудить подробности и ответить на ваши вопросы. С уважением, Александр Линдеманн"

                    print(f"✉[АВТО-ОТВЕТ] Отвечаем работодателю (резюме: {requires_cv}):\n\"{suggested_reply[:120]}...\"")
                    removed = False
                    if not dry_run:
                        reply_success = reply_to_thread(service, thread_id, suggested_reply, attach_cv=requires_cv, cv_lang=cv_lang, cfg=cfg)
                        if reply_success:
                            results["replied"] += 1
                            removed = apply_label_and_remove_inbox(service, thread_id, LABEL_WAITING)
                            results["waiting"] += 1
                            reply_meta = dict(base_meta)
                            reply_meta["num_msgs"] = num_msgs + 1
                            reply_meta["msg_count"] = max(int(row_info.get("msg_count") or 1), num_msgs) + 1
                            reply_meta["last_sender"] = "contact.lindemann@gmail.com"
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
                    if report_rows is not None:
                        report_rows.append({
                            "sender": sender_name, "subject": subj_text, "company": company or sender_name,
                            "label": LABEL_WAITING, "status": "waiting_reply", "reply_text": suggested_reply,
                            "date": parsed["date"].strftime("%d.%m.%Y %H:%M") if parsed.get("date") else "",
                            "snippet": snip_text,
                        })
                    if dry_run or not removed:
                        pass  # тред всё равно обработан

                else:
                    print("[ТРЕБУЕТСЯ ВНИМАНИЕ] Вопрос нестандартный / низкая уверенность.")
                    print(f"Переносим на ярлык '{LABEL_ATTENTION}' для ручного ответа!")
                    removed = False
                    is_llm_offline_fallback = (
                        action_type == "uncertain_manual_review"
                        and "нейросеть временно недоступна" in (reason or "").lower()
                    )
                    if not dry_run:
                        removed = apply_label_and_remove_inbox(service, thread_id, LABEL_ATTENTION)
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
                    if report_rows is not None:
                        report_rows.append({
                            "sender": sender_name, "subject": subj_text, "company": company or sender_name,
                            "label": LABEL_ATTENTION, "status": "attention_required", "reply_text": "",
                            "date": parsed["date"].strftime("%d.%m.%Y %H:%M") if parsed.get("date") else "",
                            "snippet": reason or snip_text,
                        })
                    results["attentions"] += 1
                    notify_user_macos("Почта: ТРЕБУЕТСЯ ВНИМАНИЕ", f"Новое письмо от {company}: {subj_text}")

        except Exception as e_row:
            print(f"Ошибка обработки входящего треда: {e_row}")
            results["errors"] += 1

# ---------------------------------------------------------------------------
# Основной поток: Отправленные (Follow-up & таймауты)
# ---------------------------------------------------------------------------

def process_followups_and_stale_applications(
    service,
    cfg: dict,
    followup_min_days: float = 7.0,
    timeout_days: float = 14.0,
    max_followups: int = 0,
    dry_run: bool = False,
    cache: dict = None,
    cache_index: dict = None,
    now: datetime = None,
    report_rows: list = None,
):
    """
    Проверяет все отправленные отклики одним проходом по разобранным тредам Gmail API:
    1. Если прошло >= followup_min_days дней, ответа нет и follow-up еще не отправлялся:
       - Отправляет вежливое напоминание в ту же ветку письма (messages.send).
       - Фиксирует статус в SQLite (vacancies и gmail_threads).
    2. Если прошло >= timeout_days (или 7 дней после follow-up) без ответа:
       - Считает отклик молчаливым отказом (Ghosting), ярлык 'Отказ'.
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

    sent_threads = service.list_sent_threads()
    print(f"Найдено цепочек в 'Отправленные' (Gmail API): {len(sent_threads)}")

    for parsed in sent_threads:
        if has_followup_limit and stats["followups_sent"] >= max_followups:
            print(f"Достигнут лимит отправки напоминаний ({max_followups}) за этот запуск.")
            break
        try:
            subj = parsed.get("subject") or ""
            if not any(k in subj.lower() for k in ["отклик на вакансию", "application for"]):
                continue

            row_info = thread_to_row_info(parsed)
            thread_id = parsed.get("thread_id", "")
            sent_dt = parsed.get("date")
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
            print(f"Отклик: {subj}")
            print(f"Компания: {company or 'Н/Д'} | Вакансия: {vacancy}")
            print(f"Отправлено: {sent_dt.date() if sent_dt else '?'} (~{days_ago:.1f} дн. назад)")

            if days_ago < followup_min_days:
                print(f"С момента отклика прошло менее {followup_min_days} дней. Напоминать рано.")
                stats["skipped"] += 1
                continue

            num_msgs = int(parsed.get("msg_count") or 1)
            last_sender = parsed.get("last_sender_email") or ""

            matched_tid, cached_info = _lookup_cached_thread(cache, cache_index, row_info)
            if cached_info:
                has_new_activity, should_sync_own = _has_thread_new_activity(row_info, cached_info)
                if should_sync_own and not dry_run:
                    cached_info = _update_cache_entry(
                        cache,
                        cache_index,
                        matched_tid,
                        {**_row_metadata_updates(row_info, num_msgs=num_msgs, last_sender=last_sender, is_unread=False), "awaiting_post_reply_sync": False},
                    )

                prev_status = cached_info.get("status")
                if prev_status in _SENT_DONE_STATUSES:
                    print(f"[Отправленные] Цепочка '{company or subj[:30]}' уже учтена ({prev_status}). Пропускаем.")
                    stats["skipped"] += 1
                    continue

                if prev_status == "followed_up" or cached_info.get("follow_up_sent"):
                    timeout_due = _is_sent_timeout_due(cached_info, days_ago, followup_min_days, timeout_days, now)
                    if not timeout_due and not has_new_activity:
                        print(f"[Follow-up] Напоминание для '{company or subj[:30]}' уже отправлено, таймаут ещё не наступил. Пропускаем.")
                        stats["skipped"] += 1
                        continue
            else:
                hist_fu, hist_rej = _match_sent_in_vacancies_history(company, vacancy, hist)
                if hist_rej:
                    print(f"[Follow-up] Отклик в '{company}' уже зафиксирован как отказ в SQLite. Пропускаем.")
                    stats["skipped"] += 1
                    continue
                if hist_fu and days_ago < timeout_days:
                    print(f"[Follow-up] Напоминание для '{company or subj[:30]}' уже отправлено ранее по БД ({days_ago:.1f} дн. < {timeout_days}д). Пропускаем.")
                    stats["skipped"] += 1
                    continue

            cached_info = cache.get(thread_id) or cached_info or {}
            prev_status = cached_info.get("status")
            already_followed_up = bool(cached_info.get("follow_up_sent", False))

            if prev_status in _SENT_DONE_STATUSES:
                print(f"[Отправленные] Цепочка '{company or subj[:30]}' уже учтена ({prev_status}). Пропускаем.")
                if not dry_run:
                    _update_cache_entry(cache, cache_index, thread_id, _row_metadata_updates(row_info, num_msgs=num_msgs, last_sender=last_sender, is_unread=False))
                stats["skipped"] += 1
                continue

            timeout_due = _is_sent_timeout_due(cached_info, days_ago, followup_min_days, timeout_days, now)

            to_email = find_recipient_email_for_thread(subj, company, hist, parsed)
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
                continue

            if timeout_due:
                print(f"[ТАЙМАУТ {days_ago:.1f} дн.] Работодатель не ответил на отклик. Фиксируем молчаливый отказ.")
                if not dry_run:
                    apply_label_to_thread(service, thread_id, LABEL_REJECTION)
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
                if report_rows is not None:
                    report_rows.append({
                        "sender": company or to_email, "subject": subj, "company": company,
                        "label": LABEL_REJECTION, "status": "auto_rejected_timeout", "reply_text": "",
                        "date": sent_dt.strftime("%d.%m.%Y %H:%M") if sent_dt else "",
                        "snippet": f"Молчаливый отказ: {days_ago:.1f} дней без ответа",
                    })
                stats["auto_rejected"] += 1
                continue

            if not already_followed_up and days_ago >= followup_min_days:
                followup_text = build_followup_message(company, vacancy, is_en=is_en)
                print(f"[FOLLOW-UP] Отправляем вежливое напоминание на {to_email} ({days_ago:.1f} дн. тишины):")
                print(f"Текст:\n{followup_text[:160]}...\n")

                if not dry_run:
                    sent_ok = reply_to_thread(service, thread_id, followup_text, attach_cv=False, cv_lang="en" if is_en else "ru", cfg=cfg)
                    if sent_ok:
                        stats["followups_sent"] += 1
                        apply_label_to_thread(service, thread_id, LABEL_WAITING)
                        sent_ts = now.isoformat()
                        meta = _row_metadata_updates(
                            row_info,
                            num_msgs=num_msgs + 1,
                            last_sender="contact.lindemann@gmail.com",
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
                        if report_rows is not None:
                            report_rows.append({
                                "sender": company or to_email, "subject": subj, "company": company,
                                "label": LABEL_WAITING, "status": "followed_up", "reply_text": followup_text,
                                "date": sent_dt.strftime("%d.%m.%Y %H:%M") if sent_dt else "",
                                "snippet": f"Follow-up отправлен ({days_ago:.1f} дн. тишины)",
                            })
                else:
                    print("[Dry-Run] Отправка follow-up сымитирована (без реальной отправки).")
                    stats["followups_sent"] += 1

        except Exception as e_row:
            print(f"Ошибка обработки отправленного треда: {e_row}")

    print("\n" + "=" * 75)
    print("[ИТОГИ FOLLOW-UP & ТАЙМАУТОВ]")
    print(f"• Отправлено вежливых Follow-up: {stats['followups_sent']}")
    print(f"• Переведено в авто-отказ (>14 дн.): {stats['auto_rejected']}")
    print(f"• Пропущено (свежие / уже учтены / no-reply / есть ответ): {stats['skipped']}")
    print("=" * 75 + "\n")

    return stats

# ---------------------------------------------------------------------------
# HTML-отчёт в Gmail-стиле (data-driven из API/БД-данных)
# ---------------------------------------------------------------------------

# Цвета точек ярлыков в отчёте (как label-dots в минималистичном mail-стиле)
LABEL_DOT_COLORS = {
    LABEL_REJECTION: "#ef4444",
    LABEL_WAITING: "#14b8a6",
    LABEL_ATTENTION: "#f59e0b",
    "": "#a1a1aa",
}


def _report_initials(name: str) -> str:
    """Инициалы для аватара письма (статичный аналог AvatarFallback)."""
    parts = [p for p in (name or "").strip().split() if p]
    if not parts:
        return "\u00b7"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def write_inbox_report(results: dict, report_rows: list, dry_run: bool = False) -> str:
    """Генерирует data-driven HTML-отчёт в минималистичном mail-стиле (карточки, аватары-инициалы,
    цветные точки ярлыков Отказ / Ожидание / Внимание). Полностью статичный: без интерактивных
    элементов, потому что взаимодействие с почтой происходит через API, а не через отчёт."""
    import html as html_mod

    buckets = {LABEL_REJECTION: [], LABEL_WAITING: [], LABEL_ATTENTION: [], "": []}
    for r in report_rows:
        key = r.get("label") if r.get("label") in buckets else ""
        buckets[key].append(r)

    def render_rows(rows):
        if not rows:
            return '<div class="empty">Писем нет</div>'
        parts = []
        for r in rows:
            sender = r.get("sender") or ""
            reply = r.get("reply_text") or ""
            reply_html = (
                '<div class="reply"><div class="reply-head">Отправленный ответ</div>'
                f'<div class="reply-body">{html_mod.escape(reply)}</div></div>'
            ) if reply else ""
            parts.append(f"""
            <div class="mail">
              <div class="avatar">{html_mod.escape(_report_initials(sender))}</div>
              <div class="mail-main">
                <div class="mail-top">
                  <span class="sender">{html_mod.escape(sender)}</span>
                  <span class="date">{html_mod.escape(r.get('date') or '')}</span>
                </div>
                <div class="subject">{html_mod.escape(r.get('subject') or '')}</div>
                <div class="snippet">{html_mod.escape(r.get('snippet') or '')}</div>
                {reply_html}
              </div>
            </div>""")
        return "".join(parts)

    def section(key: str, title: str, rows: list) -> str:
        return f"""
<div class="section">
  <div class="section-head"><span class="dot" style="background:{LABEL_DOT_COLORS[key]}"></span>{html_mod.escape(title)}<span class="count">{len(rows)}</span></div>
  {render_rows(rows)}
</div>"""

    def pill(text: str, color: str = None) -> str:
        dot = f'<span class="dot" style="background:{color}"></span>' if color else ""
        return f'<span class="pill">{dot}{html_mod.escape(text)}</span>'

    stats_pills = "".join([
        pill(f"Проверено: {results.get('total_scanned', 0)}"),
        pill(f"Отказ: {results.get('rejections', 0)}", LABEL_DOT_COLORS[LABEL_REJECTION]),
        pill(f"Ожидание: {results.get('waiting', 0)}", LABEL_DOT_COLORS[LABEL_WAITING]),
        pill(f"Внимание: {results.get('attentions', 0)}", LABEL_DOT_COLORS[LABEL_ATTENTION]),
        pill(f"Ответов: {results.get('replied', 0)}"),
        pill(f"Follow-up: {results.get('followups_sent', 0)}"),
    ])
    dry_note = " " + pill("Dry-run", "#f59e0b") if dry_run else ""
    page = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>Gmail Agent — отчёт</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: ui-sans-serif, -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; background: #ffffff; color: #0a0a0a; -webkit-font-smoothing: antialiased; }}
  .page {{ max-width: 960px; margin: 0 auto; padding: 32px 24px 56px; }}
  header h1 {{ display: flex; align-items: center; gap: 8px; font-size: 18px; font-weight: 600; letter-spacing: -0.01em; }}
  .subtitle {{ margin-top: 4px; font-size: 13px; color: #737373; }}
  .stats {{ margin-top: 14px; display: flex; flex-wrap: wrap; gap: 6px; }}
  .pill {{ display: inline-flex; align-items: center; gap: 6px; height: 22px; padding: 0 10px; border: 1px solid #e5e5e5; border-radius: 9999px; font-size: 12px; color: #52525b; white-space: nowrap; }}
  .dot {{ display: inline-block; width: 6px; height: 6px; border-radius: 9999px; flex-shrink: 0; }}
  .section {{ margin-top: 30px; }}
  .section-head {{ display: flex; align-items: center; gap: 8px; padding-bottom: 8px; border-bottom: 1px solid #f0f0f0; font-size: 11px; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; color: #737373; }}
  .count {{ margin-left: auto; font-size: 11px; font-weight: 500; color: #a3a3a3; font-variant-numeric: tabular-nums; }}
  .mail {{ display: flex; gap: 12px; margin-top: 10px; border: 1px solid #ececec; border-radius: 12px; background: #ffffff; padding: 14px 16px; }}
  .avatar {{ display: flex; align-items: center; justify-content: center; width: 36px; height: 36px; border-radius: 9999px; background: #f4f4f5; color: #52525b; font-size: 12px; font-weight: 600; flex-shrink: 0; user-select: none; }}
  .mail-main {{ flex: 1; min-width: 0; }}
  .mail-top {{ display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }}
  .sender {{ font-size: 13.5px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .date {{ font-size: 11.5px; color: #a3a3a3; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .subject {{ margin-top: 2px; font-size: 13.5px; font-weight: 500; }}
  .snippet {{ margin-top: 4px; font-size: 12.5px; line-height: 1.55; color: #737373; white-space: pre-wrap; }}
  .reply {{ margin-top: 10px; border: 1px solid #f0f0f0; background: #fafafa; border-radius: 8px; padding: 10px 12px; }}
  .reply-head {{ font-size: 11px; font-weight: 600; color: #52525b; margin-bottom: 4px; }}
  .reply-body {{ font-size: 12.5px; line-height: 1.55; color: #404040; white-space: pre-wrap; }}
  .empty {{ margin-top: 10px; padding: 12px 2px; color: #a3a3a3; font-size: 13px; }}
</style>
</head>
<body>
<div class="page">
<header>
  <h1>Почта Gmail{dry_note}</h1>
  <p class="subtitle">Обработанные письма за прогон агента</p>
  <div class="stats">{stats_pills}</div>
</header>
{section(LABEL_REJECTION, LABEL_REJECTION, buckets[LABEL_REJECTION])}
{section(LABEL_WAITING, LABEL_WAITING, buckets[LABEL_WAITING])}
{section(LABEL_ATTENTION, LABEL_ATTENTION, buckets[LABEL_ATTENTION])}
{section('', 'Не связаны с вакансией', buckets[''])}
</div>
</body>
</html>"""

    try:
        os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
        with open(REPORT_PATH, "w", encoding="utf-8") as f:
            f.write(page)
        print(f"[Отчёт] HTML-отчёт сохранён: {REPORT_PATH}")
    except Exception as e:
        print(f"[Отчёт] Не удалось сохранить HTML-отчёт: {e}")
    return REPORT_PATH

# ---------------------------------------------------------------------------
# Полный цикл
# ---------------------------------------------------------------------------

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
    Полный цикл работы с почтой через Gmail API:
    1. Анализ входящих писем (отказы, ответы с резюме, внимание).
    2. Анализ отправленных откликов (вежливые follow-up и таймауты).
    """
    cfg = load_json(CONFIG_PATH, {})
    llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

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
    report_rows = []

    has_email_limit = bool(max_emails and max_emails > 0)
    limit_label = f"макс {max_emails}" if has_email_limit else "все до конца"

    print("\n" + "=" * 75)
    print("[GMAIL AGENT (API)] ПОЛНЫЙ АВТОНОМНЫЙ ЦИКЛ ОБРАБОТКИ ПОЧТЫ")
    print(f"Модель LLM: {model_name}")
    print(f"Входящие ({limit_label}) | Follow-up ({followup_min_days}д) | Таймаут ({timeout_days}д) | Dry-run: {dry_run} | Период: {period}")
    print("=" * 75 + "\n")

    service = gmail_api.build_service()
    if service is None:
        print("[AUTH_REQUIRED] gmail_api")
        print(gmail_api.auth_instructions())
        results["auth_required"] = True
        return results

    # --- Часть 1: Входящие ---
    print("[Часть 1] Чтение Входящих через Gmail API...")
    try:
        inbox_threads = service.list_inbox_threads(
            unread_only=unread_only,
            max_total=(max_emails if has_email_limit else 500),
        )
    except Exception as e:
        print(f"Ошибка чтения Входящих: {e}")
        results["errors"] += 1
        inbox_threads = []

    scan_inbox_threads(
        service=service,
        llm_client=llm_client,
        model_name=model_name,
        cfg=cfg,
        cache=cache,
        cache_index=cache_index,
        results=results,
        threads=inbox_threads,
        max_emails=max_emails,
        dry_run=dry_run,
        period=period,
        report_rows=report_rows,
    )

    # --- Часть 2: Отправленные (follow-up и таймауты) ---
    if check_followups:
        print("\n" + "=" * 70)
        print("[Часть 2] Проверка отправленных откликов на необходимость Follow-up...")
        print("=" * 70)
        fu_stats = process_followups_and_stale_applications(
            service=service,
            cfg=cfg,
            followup_min_days=followup_min_days,
            timeout_days=timeout_days,
            max_followups=max_followups,
            dry_run=dry_run,
            cache=cache,
            cache_index=cache_index,
            report_rows=report_rows,
        )
        results["followups_sent"] = fu_stats.get("followups_sent", 0)
        results["auto_rejected"] = fu_stats.get("auto_rejected", 0)

    # --- HTML-отчёт для правой панели ---
    write_inbox_report(results, report_rows, dry_run=dry_run)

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
    parser = argparse.ArgumentParser(description="Gmail Inbox & Follow-up Job Search Agent (Gmail API)")
    parser.add_argument("--max-emails", type=int, default=0, help="Максимальное количество входящих писем для анализа за запуск (0 = без ограничений)")
    parser.add_argument("--unread-only", action="store_true", help="Проверять только непрочитанные письма")
    parser.add_argument("--no-followups", action="store_true", help="Отключить проверку и отправку Follow-up")
    parser.add_argument("--followup-days", type=float, default=7.0, help="Минимальное количество дней до отправки напоминания (по умолчанию 7.0)")
    parser.add_argument("--timeout-days", type=float, default=14.0, help="Количество дней тишины до авто-отказа (по умолчанию 14.0)")
    parser.add_argument("--max-followups", type=int, default=0, help="Максимальное количество follow-up за один запуск (0 = без ограничений)")
    parser.add_argument("--headless", action="store_true", default=None, help="(Сохранён для совместимости CLI; браузер не используется)")
    parser.add_argument("--headful", "--no-headless", action="store_true", default=False, help="(Сохранён для совместимости CLI; браузер не используется)")
    parser.add_argument("--dry-run", action="store_true", help="Только анализировать без отправки писем и изменения ярлыков")
    parser.add_argument("--period", type=str, default="all", help="Период анализа писем (1, 2, 3, 7, 14, 21, 30 или all/бесконечно)")
    args = parser.parse_args()

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Gmail Inbox")

    res = process_gmail_inbox(
        max_emails=args.max_emails,
        unread_only=args.unread_only,
        check_followups=not args.no_followups,
        followup_min_days=args.followup_days,
        timeout_days=args.timeout_days,
        max_followups=args.max_followups,
        dry_run=args.dry_run,
        period=args.period
    )
    if isinstance(res, dict) and res.get("auth_required"):
        sys.exit(3)

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()