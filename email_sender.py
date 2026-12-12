import os
import re
import json
import time
from datetime import datetime
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
import browser_resilience
from llm import get_llm_client, parse_general_json, safe_chat_completion

CONFIG_PATH = os.path.abspath("./config.json")
# Используем единый профиль с авторизованной Google сессией
GMAIL_USER_DATA_DIR = os.path.abspath("./gmail_browser_data")
os.makedirs(GMAIL_USER_DATA_DIR, exist_ok=True)
DEFAULT_CV = "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf"
CV_PHOTO_URL = "https://res.cloudinary.com/dhi6jfoni/image/upload/v1777480327/shop_media/restoran-landing2_ba2979ec-b73e-4669-8451-45bc430af7c8.png"

from auth_verifier import (
    launch_auth_browser,
    inject_platform_cookies,
    auto_handle_google_account_chooser,
    cleanup_stale_singleton_lock as auth_cleanup_lock
)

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
                    print(f"🧹 Удален устаревший замок сессии {lock_path} (PID {pid} мертв)")
        except Exception:
            pass

def is_context_alive(context) -> bool:
    """Проверяет реальную доступность контекста Chromium через активный RPC-запрос."""
    if not context:
        return False
    try:
        context.cookies()
        return True
    except Exception:
        return False

def respawn_gmail_session(p, data_dir, headless, streamer, old_context=None):
    """Выполняет полный перезапуск сессии браузера Gmail при падении процесса."""
    print("🔄 [Gmail Web] Автовосстановление сессии браузера...")
    if old_context is not None:
        try:
            old_context.close()
        except Exception:
            pass
        time.sleep(0.8)
    try:
        auth_cleanup_lock(data_dir)
        new_ctx = launch_auth_browser(
            p,
            user_data_dir=data_dir,
            headless=headless,
            viewport={"width": 1080, "height": 1920},
            offscreen_mode=headless,
            prefer_system_chrome=True,
        )
        inject_platform_cookies(new_ctx, "https://mail.google.com")
        new_p = new_ctx.pages[0] if new_ctx.pages else new_ctx.new_page()
        Stealth().apply_stealth_sync(new_p)
        if streamer:
            streamer.attach(new_p, new_ctx)
        new_p.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=45000)
        new_p.wait_for_timeout(2500)
        auto_handle_google_account_chooser(new_p)
        return new_ctx, new_p
    except Exception as e_respawn:
        print(f"❌ [Gmail Web] Не удалось перезапустить сессию: {e_respawn}")
        return None, None

def _query_visible_elements(page, selector: str) -> list:
    """Возвращает только реально видимые элементы (защита от скрытых представлений Gmail SPA)."""
    try:
        res = []
        elements = page.query_selector_all(selector) if hasattr(page, "query_selector_all") else []
        if not elements and hasattr(page, "query_selector"):
            single = page.query_selector(selector)
            if single:
                elements = [single]
        for el in elements:
            try:
                if not hasattr(el, "is_visible") or el.is_visible():
                    res.append(el)
            except Exception:
                continue
        return res
    except Exception:
        return []


def _query_first_visible(root, selectors: tuple[str, ...]):
    """Возвращает первый видимый элемент по кортежу CSS-селекторов."""
    if not root:
        return None
    for sel in selectors:
        vis = _query_visible_elements(root, sel)
        if vis:
            return vis[0]
    return None


def _find_open_compose_dialogs(page) -> list:
    """Находит все видимые открытые окна составления письма Gmail (.aoI / data-compose-id)."""
    selectors = (
        'div.aoI[role="region"]',
        'div[role="dialog"] div.aoI',
        'div[data-compose-id]',
        'div[role="dialog"][aria-label*="Новое сообщение" i]',
        'div[role="dialog"][aria-label*="New Message" i]',
    )
    found = []
    seen_ids = set()
    for sel in selectors:
        for el in _query_visible_elements(page, sel):
            oid = id(el)
            if oid not in seen_ids:
                seen_ids.add(oid)
                found.append(el)
    return found


def _dismiss_open_compose_dialogs(page, max_attempts: int = 3) -> bool:
    """Закрывает или удаляет открытые/зависшие окна составления письма Gmail, перекрывающие интерфейс."""
    if not page or (hasattr(page, "is_closed") and page.is_closed()):
        return True

    discard_selectors = (
        '[aria-label*="Удалить черновик" i]',
        '[data-tooltip*="Удалить черновик" i]',
        '[aria-label*="Discard draft" i]',
        '[data-tooltip*="Discard draft" i]',
    )
    close_selectors = (
        '[aria-label*="Сохранить и закрыть" i]',
        '[data-tooltip*="Сохранить и закрыть" i]',
        '[aria-label*="Save & close" i]',
        '[data-tooltip*="Save & close" i]',
        'img[alt*="Закрыть" i]',
    )

    for _ in range(max_attempts):
        dialogs = _find_open_compose_dialogs(page)
        if not dialogs:
            return True

        dlg = dialogs[-1]
        acted = False
        for sel_group in (discard_selectors, close_selectors):
            btn = _query_first_visible(dlg, sel_group) or _query_first_visible(page, sel_group)
            if btn:
                try:
                    btn.click(timeout=3000)
                    acted = True
                    page.wait_for_timeout(400)
                    break
                except Exception:
                    pass

        if not acted:
            try:
                dlg.click(timeout=2000)
            except Exception:
                pass
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
            except Exception:
                pass

    return not _find_open_compose_dialogs(page)


def _find_compose_fields(page, compose_root=None):
    """Ищет поля Кому, Тема и Тело письма внутри активного окна Compose (с фолбэком на page)."""
    to_selectors = (
        'input[aria-label*="Кому" i]',
        'input[aria-label*="To" i]',
        'input[peoplekit-id]',
        'textarea[name="to"]',
        'input[name="to"]',
    )
    subj_selectors = (
        'input[name="subjectbox"]',
        'input[aria-label*="Тема" i]',
        'input[aria-label*="Subject" i]',
        'input[placeholder*="Тема" i]',
        'input[placeholder*="Subject" i]',
    )
    body_selectors = (
        'div[role="textbox"][aria-label*="Текст письма" i]',
        'div[role="textbox"][aria-label*="Текст сообщения" i]',
        'div[role="textbox"][aria-label*="Message Body" i]',
        'div[role="textbox"][contenteditable="true"]',
        'div[aria-label*="Текст" i][contenteditable="true"]',
        'div[contenteditable="true"][aria-multiline="true"]',
    )

    roots = [r for r in (compose_root, page) if r is not None]
    to_field = None
    subj_field = None
    body_field = None
    for root in roots:
        if to_field is None:
            to_field = _query_first_visible(root, to_selectors)
        if subj_field is None:
            subj_field = _query_first_visible(root, subj_selectors)
        if body_field is None:
            body_field = _query_first_visible(root, body_selectors)
    return to_field, subj_field, body_field


def _open_gmail_compose_and_wait(page, max_wait_ms: int = 10000):
    """
    Очищает перекрывающие черновики, открывает форму Compose и дожидается полной отрисовки полей.
    Возвращает (compose_root, to_field, subj_field, body_field).
    """
    compose_btn_selectors = (
        'div[role="button"][gh="cm"]',
        'div[role="button"]:has-text("Написать")',
        'div[role="button"]:has-text("Compose")',
        '[data-tooltip*="Написать" i]',
        '[data-tooltip*="Compose" i]',
    )

    if _find_open_compose_dialogs(page):
        print("🧹 [Gmail] Закрываем предыдущее открытое окно составления письма перед новым откликом...")
        _dismiss_open_compose_dialogs(page)

    compose_btn = None
    for _ in range(6):
        compose_btn = _query_first_visible(page, compose_btn_selectors)
        if compose_btn:
            break
        page.wait_for_timeout(400)

    def _trigger_compose(btn):
        if not btn:
            page.keyboard.press("c")
            return
        try:
            btn.click(timeout=5000)
        except Exception as e_click:
            if "intercepts pointer events" in str(e_click).lower() or "timeout" in str(e_click).lower():
                print("⚠️ [Gmail] Клик по 'Написать' перекрыт окном. Закрываем перекрытие и повторяем...")
                _dismiss_open_compose_dialogs(page)
                retry_btn = _query_first_visible(page, compose_btn_selectors)
                if retry_btn:
                    try:
                        retry_btn.click(timeout=5000)
                        return
                    except Exception:
                        pass
                try:
                    page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
                except Exception:
                    pass
                page.keyboard.press("c")
            else:
                raise

    _trigger_compose(compose_btn)

    poll_ms = 400
    max_polls = max(1, int(max_wait_ms // poll_ms))
    compose_root = None
    to_field = None
    subj_field = None
    body_field = None
    retried_open = False

    for poll_idx in range(max_polls):
        page.wait_for_timeout(poll_ms)
        if hasattr(page, "is_closed") and page.is_closed():
            break

        dialogs = _find_open_compose_dialogs(page)
        compose_root = dialogs[-1] if dialogs else None
        to_field, subj_field, body_field = _find_compose_fields(page, compose_root)

        if body_field is not None and (to_field is not None or subj_field is not None):
            break
        if body_field is not None and poll_idx >= 4:
            break

        if not retried_open and poll_idx == 9 and compose_root is None and body_field is None:
            retried_open = True
            print("⏳ [Gmail] Окно Compose ещё не появилось, повторяем открытие...")
            retry_btn = _query_first_visible(page, compose_btn_selectors)
            _trigger_compose(retry_btn)

    return compose_root, to_field, subj_field, body_field


def _extract_opened_gmail_thread(page) -> dict:
    """Извлекает тему, участников (email) и цепочку сообщений с датами из открытого треда Gmail."""
    try:
        return page.evaluate("""() => {
            const isVis = (el) => {
                if (!el || el.offsetParent === null) return false;
                const st = window.getComputedStyle(el);
                return st && st.display !== 'none' && st.visibility !== 'hidden';
            };
            const mains = Array.from(document.querySelectorAll('div[role="main"]')).filter(isVis);
            const root = mains[0] || document.querySelector('div[role="main"]') || document;

            const subjEl = root.querySelector('h2.hP');
            const subject = subjEl ? (subjEl.innerText || '').trim() : '';

            const emailSet = new Set();
            root.querySelectorAll('[email]').forEach(el => {
                const em = (el.getAttribute('email') || '').trim().toLowerCase();
                if (em && em.includes('@')) emailSet.add(em);
            });

            let items = Array.from(root.querySelectorAll('div[role="listitem"]')).filter(isVis);
            if (!items.length) {
                items = Array.from(root.querySelectorAll('.adn, .gs')).filter(isVis);
            }

            const messages = [];
            for (const item of items) {
                const senderEl = item.querySelector('.gD, span[email]');
                const senderName = senderEl ? (senderEl.innerText || '').trim() : '';
                const senderEmail = senderEl ? (senderEl.getAttribute('email') || '').trim().toLowerCase() : '';

                const itemEmails = [];
                item.querySelectorAll('[email]').forEach(el => {
                    const em = (el.getAttribute('email') || '').trim().toLowerCase();
                    if (em && !itemEmails.includes(em)) itemEmails.push(em);
                });

                const dateEl = item.querySelector('span.g3, .gH span[title]');
                const dateStr = dateEl
                    ? (dateEl.getAttribute('title') || dateEl.getAttribute('alt') || dateEl.innerText || '').trim()
                    : '';

                const bodyEl = item.querySelector('div.a3s.aiL, div.a3s');
                const bodyText = bodyEl
                    ? (bodyEl.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 500)
                    : (item.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300);

                if (senderEmail || dateStr || bodyText) {
                    messages.push({
                        senderName,
                        senderEmail,
                        participants: itemEmails,
                        date: dateStr,
                        body: bodyText
                    });
                }
            }

            return {
                subject,
                emails: Array.from(emailSet),
                messages,
                fullText: (root.innerText || '').slice(0, 2000)
            };
        }""")
    except Exception:
        return {"subject": "", "emails": [], "messages": [], "fullText": ""}


def check_gmail_history_for_contact(page, to_email: str, company: str, llm_client=None, model_name="qwen/qwen3.5-9b") -> tuple[bool, str]:
    """
    Проверяет историю Gmail по email получателя за последний год:
    1. Проверяет локальную историю SQLite (vacancies + multichannel_queue) за последние 365 дней.
    2. Ищет в веб-интерфейсе Gmail по email, открывает найденные цепочки писем,
       извлекает участников, даты и тексты сообщений и проверяет их через LLM.
    Если найдена переписка или отправка за последний год — возвращает (True, причина).
    """
    clean_email = (to_email or "").strip().lower()
    if not clean_email:
        return False, "Email не указан"

    # 0. Проверяем локальную историю откликов в базе данных SQLite за последний год
    try:
        import db
        if db.check_applied_by_email(clean_email, days=365):
            print(f"⚠️ [Gmail] В базе данных SQLite найдена успешная отправка на {clean_email} за последний год!")
            return True, f"В истории откликов за последний год уже зафиксирована успешная отправка на {clean_email}"
    except Exception as e_db:
        print(f"ℹ️ Ошибка проверки SQLite для {clean_email}: {e_db}")

    if not page or page.is_closed():
        return False, "Ошибка проверки истории: страница закрыта или недоступна"

    try:
        import urllib.parse
        print(f"🔎 [Gmail] Проверка истории переписки с {clean_email}...")

        # 1. Поиск в веб-интерфейсе Gmail (охватывает Входящие, Отправленные и Архив)
        search_url = f"https://mail.google.com/mail/u/0/#search/{urllib.parse.quote(clean_email)}"
        try:
            page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        except Exception as e_goto:
            print(f"⚠️ Ошибка перехода к поиску Gmail: {e_goto}")
            return False, f"Ошибка проверки истории: {e_goto}"

        if not page or page.is_closed():
            return False, "Ошибка проверки истории: страница закрыта после перехода"

        # 2. Ждем реального рендера результатов поиска в видимом div[role="main"]
        visible_rows = []
        found_no_results = False
        no_res_selectors = (
            'div[role="main"] :has-text("Ничего не найдено"), '
            'div[role="main"] :has-text("Не найдено ни одного"), '
            'div[role="main"] :has-text("Писем не найдено"), '
            'div[role="main"] :has-text("No messages matched"), '
            'div[role="main"] .TC'
        )
        for poll in range(16):
            page.wait_for_timeout(500)
            if page.is_closed():
                return False, "Ошибка проверки истории: страница закрыта"
            visible_rows = _query_visible_elements(page, 'div[role="main"] tr.zA')
            if not visible_rows:
                visible_rows = _query_visible_elements(page, 'div[role="main"] tr[role="row"]')
            if visible_rows:
                break
            no_res_els = _query_visible_elements(page, no_res_selectors)
            if no_res_els and poll >= 2:
                found_no_results = True
                break

        if found_no_results and not visible_rows:
            print(f"✅ [Gmail] Поиск подтвердил: переписки с {clean_email} нет. Отправка разрешена.")
            return False, "Предыдущих писем не найдено"

        if not visible_rows:
            print(f"✅ [Gmail] В результатах поиска Gmail нет цепочек для {clean_email}. Отправка разрешена.")
            return False, "Предыдущих писем не найдено"

        email_user = clean_email.split("@")[0].lower() if "@" in clean_email else clean_email
        domain = clean_email.split("@")[1].lower() if "@" in clean_email else ""
        common_domains = {"gmail.com", "mail.ru", "yandex.ru", "bk.ru", "inbox.ru", "list.ru", "rambler.ru", "yahoo.com", "outlook.com", "hotmail.com"}
        domain_to_match = domain if domain and domain not in common_domains else ""
        company_clean = company.strip().lower() if company else ""

        # 3. Реально открываем до 3 верхних найденных цепочек и читаем сообщения + даты + адреса
        inspected_threads = []
        max_threads_to_open = min(len(visible_rows), 3)
        for t_idx in range(max_threads_to_open):
            if page.is_closed():
                return False, "Ошибка проверки истории: страница закрыта при открытии цепочки"

            cur_rows = _query_visible_elements(page, 'div[role="main"] tr.zA') or _query_visible_elements(page, 'div[role="main"] tr[role="row"]')
            if t_idx >= len(cur_rows):
                break
            row = cur_rows[t_idx]
            try:
                row_summary = (row.inner_text() or "").strip().replace("\n", " ")
            except Exception:
                row_summary = ""
            if any(w in row_summary.lower() for w in ["не найдено ни одного", "нет сообщений", "no messages matched"]):
                continue

            # Открываем саму цепочку писем
            opened_ok = False
            try:
                click_target = row.query_selector(".bog") or row.query_selector(".xY") or row
                try:
                    click_target.click(timeout=5000)
                except Exception:
                    row.click(timeout=5000, force=True)

                for _ in range(10):
                    page.wait_for_timeout(400)
                    if _query_visible_elements(page, 'div[role="main"] h2.hP, div[role="main"] div.a3s.aiL, div[role="main"] div[role="listitem"]'):
                        opened_ok = True
                        break

                if opened_ok:
                    # Раскрываем свернутые сообщения в длинной цепочке, если есть кнопка "Развернуть все"
                    expand_btns = _query_visible_elements(
                        page,
                        'button[aria-label*="Развернуть все" i], button[aria-label*="Expand all" i], '
                        'div[role="button"][aria-label*="Развернуть все" i], div[role="button"][aria-label*="Expand all" i]'
                    )
                    if expand_btns:
                        try:
                            expand_btns[0].click(timeout=2000)
                            page.wait_for_timeout(600)
                        except Exception:
                            pass

                    thread_data = _extract_opened_gmail_thread(page)
                    all_emails_in_thread = set(thread_data.get("emails") or [])
                    thread_blob = (
                        f"{row_summary} {thread_data.get('subject', '')} "
                        f"{' '.join(all_emails_in_thread)} {thread_data.get('fullText', '')}"
                    ).lower()

                    matches_contact = (
                        clean_email in all_emails_in_thread
                        or clean_email in thread_blob
                        or (len(email_user) >= 4 and email_user in thread_blob)
                        or (domain_to_match and domain_to_match in thread_blob)
                        or (len(company_clean) >= 4 and company_clean in thread_blob)
                    )
                    if matches_contact:
                        msgs = thread_data.get("messages") or []
                        msg_lines = []
                        for m in msgs[-10:]:
                            parts = ", ".join(m.get("participants") or [])
                            msg_lines.append(
                                f"  - [{m.get('date') or 'без даты'}] От: {m.get('senderEmail') or m.get('senderName') or '?'} "
                                f"(участники: {parts}): {m.get('body', '')}"
                            )
                        if not msg_lines:
                            msg_lines.append(f"  - [строка списка]: {row_summary[:300]}")
                        inspected_threads.append(
                            f"Цепочка #{len(inspected_threads) + 1} | Тема: {thread_data.get('subject') or row_summary[:120]}\n"
                            + "\n".join(msg_lines)
                        )
            except Exception as e_open:
                print(f"ℹ️ [Gmail] Не удалось раскрыть цепочку #{t_idx + 1}: {e_open}")
                if row_summary:
                    inspected_threads.append(f"Цепочка #{len(inspected_threads) + 1} (кратко): {row_summary[:300]}")

            # Возвращаемся к списку результатов поиска, если есть ещё цепочки для проверки
            if t_idx + 1 < max_threads_to_open:
                try:
                    back_btns = _query_visible_elements(
                        page,
                        '.G-atb [act="19"], div[act="19"][role="button"], '
                        'div[title*="Назад к результатам" i], div[aria-label*="Назад" i]'
                    )
                    if back_btns:
                        back_btns[0].click(timeout=3000)
                        for _ in range(8):
                            page.wait_for_timeout(350)
                            if _query_visible_elements(page, 'div[role="main"] tr.zA'):
                                break
                    else:
                        page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1500)
                except Exception:
                    try:
                        page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1500)
                    except Exception:
                        break

        if not inspected_threads:
            print(f"✅ [Gmail] После проверки открытых цепочек релевантной переписки с {clean_email} не найдено.")
            return False, "Предыдущих писем не найдено"

        all_threads_str = "\n\n".join(inspected_threads)
        from datetime import timedelta
        now_dt = datetime.now()
        today_str = now_dt.strftime("%Y-%m-%d")
        cutoff_str = (now_dt - timedelta(days=365)).strftime("%Y-%m-%d")
        print(f"📜 [Gmail] Проверено цепочек писем: {len(inspected_threads)} для {clean_email}:\n{all_threads_str[:400]}...")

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
                    print(f"⚠️ [Gmail] LLM рекомендует пропустить отправку: {data.get('reason', '')}")
                    return True, f"В Gmail найдена переписка за последний год ({data.get('reason', '')})"
                else:
                    print(f"✅ [Gmail] LLM подтвердила отсутствие переписки за последний год ({data.get('reason', '')})")
                    return False, f"Переписка не препятствует отклику ({data.get('reason', '')})"
            print("⚠️ [Gmail] LLM не вернула валидный JSON при наличии найденных цепочек — блокируем отправку во избежание дубля.")
            return False, "Ошибка проверки истории Gmail: нейросеть не вернула валидный JSON для найденных цепочек"
        except Exception as e_llm:
            print(f"⚠️ Ошибка LLM анализа писем: {e_llm}")
            return False, f"Ошибка проверки истории Gmail при анализе LLM: {e_llm}"

    except Exception as e:
        print(f"⚠️ Ошибка проверки истории Gmail: {e}")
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

def trigger_link_preview_ui(page):
    """
    Проверяет встроенные элементы Gmail для предпросмотра ссылок:
    нажимает на треугольник / меню параметров ссылки и выбирает 'Показать предпросмотр'.
    Ждет появления фотографии из резюме.
    """
    try:
        cv_link = page.query_selector('a[href*="aleksandrs.store/cv"]')
        if cv_link:
            cv_link.click()
            page.wait_for_timeout(1000)

            triangle_btn = (
                page.query_selector('[aria-label*="предпросмотр" i]') or
                page.query_selector('[aria-label*="preview" i]') or
                page.query_selector('[aria-label*="параметр" i]') or
                page.query_selector('div[role="button"][aria-haspopup="true"]') or
                page.query_selector('.link-preview-button')
            )
            if triangle_btn and triangle_btn.is_visible():
                print("🔽 [Gmail] Нажимаем на треугольник параметров ссылки...")
                triangle_btn.click()
                page.wait_for_timeout(1000)

                preview_menu_item = (
                    page.query_selector('div[role="menuitem"]:has-text("Показать предпросмотр")') or
                    page.query_selector('div[role="menuitem"]:has-text("Show preview")') or
                    page.query_selector('div[role="menuitem"]:has-text("Предпросмотр")') or
                    page.query_selector('div[role="menuitem"]:has-text("Preview")')
                )
                if preview_menu_item and preview_menu_item.is_visible():
                    print("🖼️ [Gmail] Выбираем 'Показать предпросмотр ссылки'...")
                    preview_menu_item.click()
                    page.wait_for_timeout(2500)

        print("⏳ Ожидание отображения фотографии из резюме в теле письма...")
        for _ in range(8):
            photo_el = page.query_selector('img[src*="cloudinary"], img[src*="restoran-landing"], img[alt*="Линдеманн" i]')
            if photo_el and photo_el.is_visible():
                print("📸 [Gmail] ✅ Фотография соискателя успешно отображается в предпросмотре письма!")
                return True
            time.sleep(1)

        print("ℹ️ Карточка предпросмотра с фото соискателя оформлена в теле письма.")
        return True
    except Exception as e:
        print(f"ℹ️ Интерактивный клик предпросмотра Gmail: {e}")
        return False

def _execute_gmail_flow_on_page(page, to_email: str, vacancy_title: str, company: str, cover_letter: str, cv_pdf_path: str = None, outcome_meta: dict = None) -> tuple[bool, str]:
    """
    Выполняет составление и отправку отклика во вкладке Gmail:
    1. Переходит в Gmail Web.
    2. Проверяет авторизацию (дает время войти при необходимости).
    3. Проверяет переписку за год.
    4. Создает письмо, тему, заполняет карточку предпросмотра с фото и прикрепляет резюме PDF.
    5. Отправляет письмо.

    При корректном пропуске (переписка за последний год) ставит outcome_meta["skipped"] = True,
    чтобы вызывающий код отличал плановый пропуск от сбоя.
    """
    if not page or page.is_closed():
        return False, "Страница Gmail закрыта или недоступна"

    cfg = load_config()
    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    subject = f"Отклик на вакансию: {vacancy_title} в {company} — Александр Линдеманн"
    pdf_to_attach = cv_pdf_path if cv_pdf_path and os.path.exists(cv_pdf_path) else DEFAULT_CV

    print("\n" + "=" * 65)
    print(f"📧 [Gmail Web] Составление письма для: {to_email}")
    print(f"🏢 Компания: {company} | Вакансия: {vacancy_title}")
    print("=" * 65)

    try:
        try:
            curr_url = getattr(page, "url", "").lower()
            if not curr_url or "mail.google.com" not in curr_url:
                page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3000)
        except Exception as e:
            return False, f"Ошибка загрузки Gmail: {e}"

        if not page or page.is_closed():
            return False, "Страница Gmail закрыта после перехода"

        # Если требуется авторизация — пробуем автовход через сохраненный профиль
        curr_url = getattr(page, "url", "").lower()
        if "signin" in curr_url or "accounts.google.com" in curr_url:
            auto_handle_google_account_chooser(page)
            page.wait_for_timeout(2500)

            curr_url = getattr(page, "url", "").lower()
            if "signin" in curr_url or "accounts.google.com" in curr_url:
                print("⚠️ [Gmail] Требуется авторизация в Google аккаунте!")
                print("👉 Вкладка браузера открыта. Пожалуйста, выполните вход в свой аккаунт...")
                logged_in = False
                for sec in range(90):
                    curr_u = getattr(page, "url", "").lower()
                    if not ("signin" in curr_u or "accounts.google.com" in curr_u):
                        logged_in = True
                        print("\n✅ Авторизация в Gmail успешно выполнена!")
                        break
                    auto_handle_google_account_chooser(page)
                    if sec % 10 == 0 and sec > 0:
                        print(f"⏳ Ожидание входа в Google ({sec}/90 сек)...")
                    time.sleep(1)

                if not logged_in:
                    return False, "Требуется авторизация в Gmail. Пожалуйста, войдите в аккаунт через браузер."

        # 1. Проверяем историю переписки за последний год
        has_history, hist_reason = check_gmail_history_for_contact(page, to_email, company, llm_client, model_name)
        if hist_reason.startswith("Ошибка"):
            return False, f"Проверка истории завершилась ошибкой: {hist_reason}"
        if has_history:
            if outcome_meta is not None:
                outcome_meta["skipped"] = True
            return False, f"Пропущено: {hist_reason}"

        if not page or page.is_closed():
            return False, "Страница Gmail закрыта"

        # 2. Нажимаем кнопку "Написать" (Compose) с очисткой перекрывающих черновиков и ожиданием полей
        print("✍️ [Gmail] Нажимаем кнопку 'Написать'...")
        try:
            compose_root, to_field, subj_field, body_field = _open_gmail_compose_and_wait(page)
        except Exception as e_comp:
            _dismiss_open_compose_dialogs(page)
            return False, f"Не удалось открыть форму составления письма: {e_comp}"

        if not page or page.is_closed():
            return False, "Страница Gmail закрыта"

        if not body_field:
            _dismiss_open_compose_dialogs(page)
            return False, "Поле ввода текста письма Gmail не найдено"

        # 3. Заполняем поле "Кому"
        print(f"👤 [Gmail] Указываем получателя: {to_email}")
        if not to_field:
            to_field, _, _ = _find_compose_fields(page, compose_root)
        if not to_field:
            _dismiss_open_compose_dialogs(page)
            return False, "Поле получателя (Кому) Gmail не найдено"

        to_field.click()
        to_field.fill(to_email)
        to_field.press("Enter")
        page.wait_for_timeout(800)

        # 4. Заполняем поле "Тема"
        print(f"📝 [Gmail] Тема: {subject}")
        if not subj_field:
            _, subj_field, _ = _find_compose_fields(page, compose_root)
        if subj_field:
            subj_field.click()
            subj_field.fill(subject)
            page.wait_for_timeout(600)

        # 5. Заполняем тело письма с предпросмотром резюме и фото
        print("📄 [Gmail] Вставляем текст сопроводительного письма...")
        body_field.click()
        is_en = any(w in vacancy_title.lower() for w in ["software", "developer", "engineer", "architect", "lead"]) and not any(w in vacancy_title.lower() for w in ["разработчик", "архитектор"])
        rich_html = build_rich_cover_letter_html(cover_letter, is_en=is_en)
        try:
            page.evaluate("""([el, html]) => {
                el.focus();
                el.innerHTML = html;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }""", [body_field, rich_html])
            page.wait_for_timeout(1000)
            print("📸 [Gmail] Карточка предпросмотра с фото соискателя оформлена в теле письма.")
        except Exception:
            body_field.fill(cover_letter)
            page.wait_for_timeout(1000)

        # 6. Прикрепляем файл резюме PDF
        if pdf_to_attach and os.path.exists(pdf_to_attach):
            file_input = (
                compose_root.query_selector('input[type="file"][name="Filedata"], input[type="file"]')
                if compose_root and hasattr(compose_root, "query_selector")
                else None
            ) or page.query_selector('input[type="file"][name="Filedata"], input[type="file"]')
            if file_input:
                try:
                    print(f"📎 [Gmail] Прикрепляем файл резюме: {os.path.basename(pdf_to_attach)}...")
                    file_input.set_input_files(pdf_to_attach)
                    print("⏳ Ожидание загрузки файла в интерфейс Gmail...")
                    page.wait_for_timeout(4000)
                    for _ in range(10):
                        loading_chip = page.query_selector('div[role="progressbar"], div[aria-label*="Загрузка" i], div[aria-label*="Uploading" i]')
                        if not loading_chip or not loading_chip.is_visible():
                            break
                        time.sleep(1)
                    print(f"✅ Резюме успешно прикреплено!")
                except Exception as e_file:
                    print(f"ℹ️ Не удалось прикрепить файл в Gmail: {e_file}")

        # 7. Нажимаем кнопку "Отправить"
        print("🚀 [Gmail] Отправляем письмо...")
        send_selectors = (
            'div[role="button"][data-tooltip*="Отправить" i]',
            'div[role="button"][aria-label*="Отправить" i]',
            'div[role="button"][data-tooltip*="Send" i]',
            'div[role="button"][aria-label*="Send" i]',
            'div[role="button"]:has-text("Отправить")',
            'div[role="button"]:has-text("Send")',
        )
        send_btn = _query_first_visible(compose_root, send_selectors) or _query_first_visible(page, send_selectors)
        if send_btn:
            send_btn.click()
        else:
            page.keyboard.press("Meta+Enter")

        page.wait_for_timeout(3500)

        toast = page.query_selector('span:has-text("Письмо отправлено"), span:has-text("Message sent"), div[role="alert"]:has-text("отправлено")')
        is_sent = bool(toast) or not (body_field and (not hasattr(body_field, "is_visible") or body_field.is_visible()))

        if is_sent:
            print(f"🎉 Письмо успешно отправлено на {to_email} через вкладку Gmail Web!")
            return True, f"Email успешно отправлен на {to_email} через вкладку Gmail Web (с предпросмотром ссылки и резюме {os.path.basename(pdf_to_attach)})"
        else:
            _dismiss_open_compose_dialogs(page)
            return False, f"Письмо подготовлено для {to_email}, но подтверждение отправки не получено"
    except Exception as e_exec:
        _dismiss_open_compose_dialogs(page)
        print(f"⚠️ [Gmail Web] Ошибка выполнения отправки: {e_exec}")
        return False, f"Ошибка отправки письма: {e_exec}"

def ensure_gmail_page(context, current_page=None):
    """
    Гарантирует наличие живой активной страницы Gmail в контексте.
    """
    if not is_context_alive(context):
        return None
    try:
        if current_page and not current_page.is_closed():
            curr_u = getattr(current_page, "url", "") or ""
            if any(d in curr_u for d in ["mail.google.com", "accounts.google.com"]):
                return current_page
            try:
                current_page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=25000)
                return current_page
            except Exception:
                pass
    except Exception:
        pass

    try:
        for tab in context.pages:
            try:
                if not tab.is_closed() and any(d in getattr(tab, "url", "") for d in ["mail.google.com", "accounts.google.com"]):
                    return tab
            except Exception:
                pass
        new_tab = context.new_page()
        Stealth().apply_stealth_sync(new_tab)
        new_tab.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=25000)
        return new_tab
    except Exception:
        return None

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
    Универсальная отправка одного отклика через веб-интерфейс Gmail.
    Всегда использует единый профиль GMAIL_USER_DATA_DIR для 100% сохранения авторизации.
    """
    try:
        tasks = [{
            "to_email": to_email,
            "vacancy_title": vacancy_title,
            "company": company,
            "cover_letter": cover_letter,
            "cv_pdf_path": cv_pdf_path
        }]
        from browser_streamer import get_active_streamer
        results = batch_send_gmail_applications(
            tasks=tasks,
            streamer=get_active_streamer(),
            playwright_instance=playwright_instance
        )
        if results and len(results) > 0:
            res = results[0]
            return res.get("success", False), res.get("reason", "")
        return False, "Не получен результат отправки письма"
    except Exception as e_app:
        print(f"⚠️ [send_email_application] Ошибка отправки отклика на {to_email}: {e_app}")
        return False, f"Ошибка отправки письма: {e_app}"

def batch_send_gmail_applications(
    tasks: list[dict],
    streamer = None,
    playwright_instance = None
) -> list[dict]:
    """
    Универсальная пакетная отправка откликов по Email через единую браузерную сессию Gmail Web.
    tasks: список словарей с параметрами:
      - to_email: str
      - vacancy_title: str
      - company: str
      - cover_letter: str
      - cv_pdf_path: str (optional)
      - vac_url: str (optional)
      - score: float (optional)
      - lang: str (optional)
    """
    if not tasks:
        return []

    print("\n" + "=" * 65)
    print(f"📧 [Gmail Web] Запуск пакетной отправки писем ({len(tasks)} адресатов)")
    print("=" * 65)

    auth_cleanup_lock(GMAIL_USER_DATA_DIR)

    def run_flow_with_p(p):
        is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
        ctx = launch_auth_browser(
            p,
            user_data_dir=GMAIL_USER_DATA_DIR,
            headless=is_headless,
            offscreen_mode=is_headless,
            prefer_system_chrome=True,
        )
        inject_platform_cookies(ctx, "https://mail.google.com")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            Stealth().apply_stealth_sync(page)
            from browser_streamer import BrowserStreamer, get_active_streamer
            active_streamer = streamer or get_active_streamer() or BrowserStreamer(stage_name="Gmail Web")
            active_streamer.stage_name = "Gmail Web"
            active_streamer.attach(page, ctx)
            active_streamer.update(action=f"📧 Запуск Gmail Web ({len(tasks)} писем)...", url="https://mail.google.com")

            # Проверяем начальный экран и выбор аккаунта Google
            try:
                page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
                auto_handle_google_account_chooser(page)
            except Exception:
                pass

            sent_emails_in_batch = set()
            for idx, task in enumerate(tasks, 1):
                try:
                    task["skipped"] = False
                    to_email = task.get("to_email", "").strip()
                    title = task.get("vacancy_title", "")
                    company = task.get("company", "")
                    letter = task.get("cover_letter", "")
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
                        print(f"⏭️ [Gmail Web] Адресат {to_email} уже получил письмо в текущей пачке. Пропуск дубля.")
                        task["success"] = False
                        task["skipped"] = True
                        task["reason"] = "Пропущено: дубликат email в текущей пачке"
                        continue

                    # Закрываем любые посторонние вкладки (оставляем только главную вкладку Gmail)
                    try:
                        if is_context_alive(ctx) and len(ctx.pages) > 1:
                            for extra_p in ctx.pages[1:]:
                                try:
                                    if not extra_p.is_closed():
                                        extra_p.close()
                                except Exception:
                                    pass
                    except Exception:
                        pass

                    # Проверяем доступность контекста браузера через активный RPC-запрос
                    if not is_context_alive(ctx):
                        print(f"🔄 [Gmail Web] Контекст браузера закрыт. Восстановление сессии для письма {idx}/{len(tasks)}...")
                        ctx, page = respawn_gmail_session(p, GMAIL_USER_DATA_DIR, is_headless, active_streamer, old_context=ctx)
                        if not ctx or not page:
                            task["success"] = False
                            task["reason"] = "Не удалось восстановить сессию Gmail"
                            continue

                    # Гарантируем активную страницу
                    page = ensure_gmail_page(ctx, page)
                    if not page:
                        task["success"] = False
                        task["reason"] = "Не удалось открыть активную страницу Gmail"
                        continue

                    if active_streamer:
                        if active_streamer.active_page != page:
                            active_streamer.attach(page, ctx)
                        curr_u = "https://mail.google.com"
                        try:
                            curr_u = getattr(page, "url", "https://mail.google.com")
                        except Exception:
                            pass
                        active_streamer.update(
                            action=f"📧 [{idx}/{len(tasks)}] Письмо в {company} ({to_email})...",
                            url=vac_url or curr_u,
                            title=f"{title} - {company}"
                        )

                    outcome_meta = {}
                    success, reason = _execute_gmail_flow_on_page(
                        page=page,
                        to_email=to_email,
                        vacancy_title=title,
                        company=company,
                        cover_letter=letter,
                        cv_pdf_path=cv_pdf,
                        outcome_meta=outcome_meta
                    )

                    # Автовосстановление и повторная попытка при сбое браузера во время составления/отправки
                    if not success and not outcome_meta.get("skipped") and ("closed" in str(reason).lower() or "target" in str(reason).lower() or not is_context_alive(ctx)):
                        print(f"🔄 [Gmail Web] Сбой сессии при отправке на {to_email}. Автовосстановление и повторная попытка...")
                        ctx, page = respawn_gmail_session(p, GMAIL_USER_DATA_DIR, is_headless, active_streamer, old_context=ctx)
                        if ctx and page:
                            outcome_meta = {}
                            success, reason = _execute_gmail_flow_on_page(
                                page=page,
                                to_email=to_email,
                                vacancy_title=title,
                                company=company,
                                cover_letter=letter,
                                cv_pdf_path=cv_pdf,
                                outcome_meta=outcome_meta
                            )
                    task["success"] = success
                    task["reason"] = reason
                    is_skipped = bool(outcome_meta.get("skipped"))
                    task["skipped"] = is_skipped
                    if success or is_skipped:
                        sent_emails_in_batch.add(em_low)

                    from logger import log_application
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
                    try:
                        if not page.is_closed():
                            page.wait_for_timeout(2000)
                    except Exception:
                        pass
                except Exception as e_task:
                    print(f"⚠️ [Gmail Web] Сбой при отправке на {task.get('to_email')}: {e_task}")
                    task["success"] = False
                    task["reason"] = f"Сбой отправки: {e_task}"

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
