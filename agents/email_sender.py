"""
agents/email_sender.py — отправка Email-откликов через Gmail API (REST).

Раньше отправка шла браузерной автоматизацией Gmail Web (Playwright + DOM);
теперь вся логика идёт напрямую через REST Gmail API (core/gmail_api.py):
  * проверка истории переписки за последний год: локальная SQLite + поиск тредов
    по email получателя (server-side фильтр `newer_than:365d`);
  * анализ найденных цепочек — только через LLM (семантика, без эвристик);
  * отправка письма: текст + HTML-карточка резюме + PDF-вложение (messages/send).

Авторизация — одноразовый OAuth (client_secret.json + gmail_api_token.json),
инструкция: core/gmail_api.auth_instructions() (скрипт auth/gmail_api_login.py).
"""

import os
import re
import json
from datetime import datetime, timedelta

from core import gmail_api
from core.llm import get_llm_client, parse_general_json, safe_chat_completion, ensure_vacancy_in_cover_letter

CONFIG_PATH = os.path.abspath("./config.json")
DEFAULT_CV = "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf"
CV_PHOTO_URL = "https://res.cloudinary.com/dhi6jfoni/image/upload/v1777480327/shop_media/restoran-landing2_ba2979ec-b73e-4669-8451-45bc430af7c8.png"

AUTH_REQUIRED_REASON = (
    "[AUTH_REQUIRED] Gmail API не авторизован. Выполните одноразовый вход: "
    ".venv/bin/python auth/gmail_api_login.py (см. инструкцию core/gmail_api.auth_instructions)"
)


def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def check_gmail_history_for_contact(to_email: str, company: str, service=None, llm_client=None, model_name="qwen/qwen3.5-9b") -> tuple[bool, str]:
    """
    Проверяет историю переписки с email получателя за последний год:
    1. Проверяет локальную историю SQLite (vacancies + multichannel_queue) за последние 365 дней.
    2. Через Gmail API ищет треды по email (server-side фильтр newer_than:365d),
       извлекает участников, даты и тексты сообщений и проверяет их через LLM.
    Если найдена переписка по найму за последний год — возвращает (True, причина).
    """
    clean_email = (to_email or "").strip().lower()
    if not clean_email:
        return False, "Email не указан"

    try:
        from core import db
        if db.check_applied_by_email(clean_email, days=365):
            print(f"[Gmail API] В базе данных SQLite найдена успешная отправка на {clean_email} за последний год!")
            return True, f"В истории откликов за последний год уже зафиксирована успешная отправка на {clean_email}"
    except Exception as e_db:
        print(f"Ошибка проверки SQLite для {clean_email}: {e_db}")

    service = service or gmail_api.build_service()
    if service is None:
        return False, AUTH_REQUIRED_REASON

    try:
        print(f"[Gmail API] Проверка истории переписки с {clean_email}...")
        thread_ids = service.list_thread_ids(f"{clean_email} newer_than:365d", max_total=3)
        if not thread_ids:
            print(f"[Gmail API] Поиск подтвердил: переписки с {clean_email} нет. Отправка разрешена.")
            return False, "Предыдущих писем не найдено"

        inspected_threads = []
        for t_idx, thread_id in enumerate(thread_ids, 1):
            try:
                thread = service.get_thread_parsed(thread_id)
            except Exception as e_thread:
                print(f"[Gmail API] Не удалось прочитать тред #{t_idx}: {e_thread}")
                continue
            msgs = thread.get("messages") or []
            participants = sorted({(m.get("sender_email") or "") for m in msgs} | {clean_email})
            msg_lines = []
            for m in msgs[-10:]:
                date_s = m["date"].strftime("%Y-%m-%d %H:%M") if m.get("date") else "без даты"
                sender = m.get("sender_name") or m.get("sender_email") or "?"
                msg_lines.append(
                    f"  - [{date_s}] От: {sender} (участники: {', '.join(participants)}): {m.get('body', '')}"
                )
            if not msg_lines:
                msg_lines.append("  - [тред]: пустое содержимое")
            inspected_threads.append(
                f"Цепочка #{len(inspected_threads) + 1} | Тема: {thread.get('subject') or ''}\n"
                + "\n".join(msg_lines)
            )

        if not inspected_threads:
            print(f"[Gmail API] После проверки тредов релевантной переписки с {clean_email} не найдено.")
            return False, "Предыдущих писем не найдено"

        all_threads_str = "\n\n".join(inspected_threads)
        now_dt = datetime.now()
        today_str = now_dt.strftime("%Y-%m-%d")
        cutoff_str = (now_dt - timedelta(days=365)).strftime("%Y-%m-%d")
        print(f"[Gmail API] Проверено цепочек писем: {len(inspected_threads)} для {clean_email}:\n{all_threads_str[:400]}...")

        if not llm_client:
            return False, "Ошибка проверки истории Gmail: LLM-клиент недоступен для анализа найденной переписки"

        prompt = f"""Текущая дата: {today_str}.
Порог давности (ровно 365 дней назад): {cutoff_str}.
Перед тобой реальное содержимое открытых цепочек писем в Gmail по поиску "{clean_email}" (компания "{company}"):
---
{all_threads_str[:2500]}
---
Выполни пошаговую проверку относительно порога {cutoff_str}:
1. Определи дату последнего релевантного письма (`last_message_date` в формате `YYYY-MM-DD`).
2. Проверь, есть ли письма по найму с датой >= {cutoff_str} (меньше 365 дней до {today_str}) -> `is_within_last_year` (`true`/`false`).
3. Определи, относится ли переписка к вакансиям, найму, откликам или сотрудничеству (`is_hiring_related`: `true`/`false`).
4. Итоговый флаг `should_skip` (НЕ ПРОТИВОРЕЧЬ пунктам 2-3!):
   - Если `is_within_last_year` == true И `is_hiring_related` == true -> `should_skip`: true (повторно слать нельзя!).
   - Если `is_within_last_year` == false (все письма строго раньше {cutoff_str}) ИЛИ `is_hiring_related` == false -> `should_skip`: false.

Ответь строго валидным JSON (соблюдай порядок полей — сначала даты и разбор, в конце should_skip):
{{
  "last_message_date": "YYYY-MM-DD или пустая строка",
  "is_within_last_year": true/false,
  "is_hiring_related": true/false,
  "reason": "краткое объяснение со сравнением дат и порога {cutoff_str}",
  "should_skip": true/false
}}
"""
        try:
            resp = safe_chat_completion(
                llm_client,
                model=model_name,
                messages=[
                    {"role": "system", "content": "Отвечай строго валидным JSON."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                max_tokens=400,
                task_name="Анализ истории переписки в почте"
            )
            c_msg = resp.choices[0].message
            data = parse_general_json(c_msg.content or "") or parse_general_json(getattr(c_msg, "reasoning_content", "") or "")
            if isinstance(data, dict) and "should_skip" in data:
                effective_skip = bool(data["should_skip"])
                if data.get("is_within_last_year") is False or data.get("is_hiring_related") is False:
                    effective_skip = False
                if effective_skip:
                    print(f"[Gmail API] LLM рекомендует пропустить отправку: {data.get('reason', '')}")
                    return True, f"В Gmail найдена переписка за последний год ({data.get('reason', '')})"
                else:
                    print(f"[Gmail API] LLM подтвердила отсутствие переписки за последний год ({data.get('reason', '')})")
                    return False, f"Переписка не препятствует отклику ({data.get('reason', '')})"
            print("[Gmail API] LLM не вернула валидный JSON при наличии найденных цепочек — блокируем отправку во избежание дубля.")
            return False, "Ошибка проверки истории Gmail: нейросеть не вернула валидный JSON для найденных цепочек"
        except Exception as e_llm:
            print(f"Ошибка LLM анализа писем: {e_llm}")
            return False, f"Ошибка проверки истории Gmail при анализе LLM: {e_llm}"

    except Exception as e:
        print(f"Ошибка проверки истории Gmail: {e}")
        return False, f"Ошибка проверки истории: {e}"

def build_rich_cover_letter_html(cover_letter_text: str, is_en: bool = False) -> str:
    """
    Генерирует HTML для тела письма в Gmail с интерактивной карточкой предпросмотра
    резюме соискателя с фотографией из https://aleksandrs.store/cv
    """
    title_text = "Aleksandr Lindemann — Resume / CV" if is_en else "Александр Линдеманн — Резюме"
    desc_text = "Senior Java / Kotlin Backend Developer | Spring Boot, Microservices, Kafka, Highload" if is_en else "Senior Java / Kotlin Backend Developer | Spring Boot, Микросервисы, Kafka, Highload"

    paragraphs = cover_letter_text.strip().split("\n\n")
    html_parts = []
    for p in paragraphs:
        lines = p.split("\n")
        p_html = "<br>".join(lines)
        if "aleksandrs.store/cv" in p_html:
            p_html = p_html.replace(
                "https://aleksandrs.store/cv",
                '<a href="https://aleksandrs.store/cv" target="_blank" style="color: #1a73e8; text-decoration: underline;">https://aleksandrs.store/cv</a>'
            )
            card_html = f"""
<div class="cv-preview-card" style="margin: 14px 0; padding: 12px 14px; border: 1px solid #dadce0; border-radius: 8px; max-width: 540px; background-color: #f8f9fa; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;">
  <a href="https://aleksandrs.store/cv" target="_blank" style="text-decoration: none; color: inherit; display: flex; align-items: center; gap: 14px;">
    <img src="{CV_PHOTO_URL}" alt="Александр Линдеманн" style="width: 72px; height: 72px; border-radius: 8px; object-fit: cover; flex-shrink: 0; box-shadow: 0 1px 3px rgba(0,0,0,0.12);" />
    <div style="flex: 1; min-width: 0;">
      <div style="font-weight: 600; font-size: 15px; color: #1a73e8; margin-bottom: 3px;">{title_text}</div>
      <div style="font-size: 13px; color: #3c4043; margin-bottom: 3px; line-height: 1.3;">{desc_text}</div>
      <div style="font-size: 12px; color: #5f6368;">aleksandrs.store/cv</div>
    </div>
  </a>
</div>
"""
            html_parts.append(f"<div>{p_html}</div>{card_html}")
        else:
            p_html = re.sub(
                r'(https?://[^\s<>"]+)',
                r'<a href="\1" target="_blank" style="color: #1a73e8; text-decoration: underline;">\1</a>',
                p_html
            )
            html_parts.append(f"<div>{p_html}</div>")

    return "".join(html_parts)

def send_application_email(to_email: str, vacancy_title: str, company: str, cover_letter: str,
                           service=None, cv_pdf_path: str = None, outcome_meta: dict = None) -> tuple[bool, str]:
    """
    Составляет и отправляет один Email-отклик через Gmail API:
    1. Проверяет историю переписки за год (SQLite + Gmail API + LLM).
    2. Собирает тему, HTML-карточку с фото резюме и прикрепляет PDF.
    3. Отправляет письмо через messages/send.

    При корректном пропуске (переписка за последний год) ставит outcome_meta["skipped"] = True,
    чтобы вызывающий код отличал плановый пропуск от сбоя.
    """
    service = service or gmail_api.build_service()
    if service is None:
        return False, AUTH_REQUIRED_REASON

    cfg = load_config()
    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    subject = f"Отклик на вакансию: {vacancy_title} в {company} — Александр Линдеманн"
    pdf_to_attach = cv_pdf_path if cv_pdf_path and os.path.exists(cv_pdf_path) else DEFAULT_CV

    print("\n" + "=" * 65)
    print(f"[Gmail API] Составление письма для: {to_email}")
    print(f"Компания: {company} | Вакансия: {vacancy_title}")
    print("=" * 65)

    try:
        has_history, hist_reason = check_gmail_history_for_contact(
            to_email, company, service=service, llm_client=llm_client, model_name=model_name
        )
        if hist_reason.startswith("Ошибка") or hist_reason.startswith("[AUTH_REQUIRED]"):
            return False, f"Проверка истории завершилась ошибкой: {hist_reason}"
        if has_history:
            if outcome_meta is not None:
                outcome_meta["skipped"] = True
            return False, f"Пропущено: {hist_reason}"

        cover_letter = ensure_vacancy_in_cover_letter(cover_letter, vacancy_title)
        is_en = any(w in vacancy_title.lower() for w in ["software", "developer", "engineer", "architect", "lead"]) and not any(w in vacancy_title.lower() for w in ["разработчик", "архитектор"])
        rich_html = build_rich_cover_letter_html(cover_letter, is_en=is_en)

        print(f"[Gmail API] Отправляем письмо на {to_email} (тема: {subject})...")
        service.send_message(
            to=to_email,
            subject=subject,
            text=cover_letter,
            html=rich_html,
            attach_cv_path=pdf_to_attach if os.path.exists(pdf_to_attach) else None,
        )
        print(f"Письмо успешно отправлено на {to_email} через Gmail API!")
        return True, f"Email успешно отправлен на {to_email} через Gmail API (с карточкой резюме {os.path.basename(pdf_to_attach)})"
    except Exception as e_exec:
        print(f"[Gmail API] Ошибка выполнения отправки: {e_exec}")
        return False, f"Ошибка отправки письма: {e_exec}"

def send_email_application(
    to_email: str,
    vacancy_title: str,
    company: str,
    cover_letter: str,
    cv_pdf_path: str = None,
    context = None,
    playwright_instance = None
) -> tuple[bool, str]:
    """
    Универсальная отправка одного отклика через Gmail API.
    Параметры context/playwright_instance приняты для совместимости вызывающих
    модулей и больше не используются (браузерный путь удалён).
    """
    try:
        tasks = [{
            "to_email": to_email,
            "vacancy_title": vacancy_title,
            "company": company,
            "cover_letter": cover_letter,
            "cv_pdf_path": cv_pdf_path
        }]
        results = batch_send_gmail_applications(tasks=tasks)
        if results and len(results) > 0:
            res = results[0]
            return res.get("success", False), res.get("reason", "")
        return False, "Не получен результат отправки письма"
    except Exception as e_app:
        print(f"[send_email_application] Ошибка отправки отклика на {to_email}: {e_app}")
        return False, f"Ошибка отправки письма: {e_app}"

def batch_send_gmail_applications(
    tasks: list[dict],
    streamer = None,
    playwright_instance = None,
    service = None
) -> list[dict]:
    """
    Универсальная пакетная отправка откликов по Email через Gmail API.
    tasks: список словарей с параметрами:
      - to_email: str
      - vacancy_title: str
      - company: str
      - cover_letter: str
      - cv_pdf_path: str (optional)
      - vac_url: str (optional)
      - score: float (optional)
      - lang: str (optional)
    Параметры streamer/playwright_instance приняты для совместимости вызывающих
    модулей и больше не используются (браузерный путь удалён).
    """
    if not tasks:
        return []

    print("\n" + "=" * 65)
    print(f"[Gmail API] Запуск пакетной отправки писем ({len(tasks)} адресатов)")
    print("=" * 65)

    service = service or gmail_api.build_service()
    if service is None:
        print("[Gmail API] Требуется одноразовая авторизация Gmail API:")
        print(gmail_api.auth_instructions())
        for task in tasks:
            task["success"] = False
            task["skipped"] = False
            task["reason"] = AUTH_REQUIRED_REASON
        return tasks

    sent_emails_in_batch = set()
    for idx, task in enumerate(tasks, 1):
        try:
            task["skipped"] = False
            to_email = task.get("to_email", "").strip()
            title = task.get("vacancy_title", "")
            company = task.get("company", "")
            letter = ensure_vacancy_in_cover_letter(task.get("cover_letter", ""), title, lang=task.get("lang"))
            task["cover_letter"] = letter
            cv_pdf = task.get("cv_pdf_path") or DEFAULT_CV
            vac_url = task.get("vac_url", "")
            score = task.get("score", 8)
            lang = task.get("lang", "RU")

            if not to_email:
                task["success"] = False
                task["reason"] = "Email не указан"
                continue

            em_low = to_email.lower()
            if em_low in sent_emails_in_batch:
                print(f"[Gmail API] Адресат {to_email} уже получил письмо в текущей пачке. Пропуск дубля.")
                task["success"] = False
                task["skipped"] = True
                task["reason"] = "Пропущено: дубликат email в текущей пачке"
                continue

            outcome_meta = {}
            success, reason = send_application_email(
                to_email=to_email,
                vacancy_title=title,
                company=company,
                cover_letter=letter,
                service=service,
                cv_pdf_path=cv_pdf,
                outcome_meta=outcome_meta,
            )
            task["success"] = success
            task["reason"] = reason
            is_skipped = bool(outcome_meta.get("skipped"))
            task["skipped"] = is_skipped
            if success or is_skipped:
                sent_emails_in_batch.add(em_low)

            from core.logger import log_application
            log_application(
                platform=task.get("platform", "Email"),
                title=title,
                company=company,
                url=vac_url or f"mailto:{to_email}",
                score=score,
                lang=lang,
                status="Успешно" if success else ("ПРОПУЩЕНО" if is_skipped else "Ошибка"),
                reason=f"Email ({to_email}): {reason}"
            )
        except Exception as e_task:
            print(f"[Gmail API] Сбой при отправке на {task.get('to_email')}: {e_task}")
            task["success"] = False
            task["reason"] = f"Сбой отправки: {e_task}"

    return tasks