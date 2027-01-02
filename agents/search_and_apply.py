#!/Users/aleksandrlindemann/Projects/hh-job-agent/.venv/bin/python
import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import re
import json
import time
import urllib.parse
from datetime import datetime, timedelta
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from core.llm import get_llm_client, analyze_vacancy, answer_screening_question, validate_questionnaire_answers, pick_checkbox_options, format_custom_cover_letter, ensure_vacancy_in_cover_letter, safe_chat_completion, load_qa_answers, parse_general_json, auto_learn_and_save_qa_answer, _extract_multi_options_from_llm_output, _remap_answer_to_option_with_llm
from core.logger import log_application, update_application_log
from ats.ats_handler import apply_to_external_site
from agents.hh_chats_processor import process_all_unread_chats
from ats.captcha_solver import check_and_solve_captcha, is_any_captcha_on_page
from ats.vision_inspector import audit_submission_visual_proof, verify_hh_resume_boost_visually
from core.browser_streamer import BrowserStreamer, update_stream
from core import browser_resilience
from core.browser_resilience import wait_for_page_stability, launch_persistent_context_prefer_system_chrome, hard_reset_browser_session
from core import db
from core import error_reporter

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
USER_DATA_DIR = os.path.abspath("./browser_data")

# Готовность страниц hh.ru определяется явными селекторами контента (commit-навигация:
# сторонние скрипты вешают DOMContentLoaded/readyState при уже готовом SSR-контенте).
HH_SEARCH_READY_SELECTOR = 'a[data-qa="serp-item__title"], a[data-qa="vacancy-serp__vacancy-title"], [data-qa="pager-page"]'
HH_VACANCY_READY_SELECTOR = 'h1, [data-qa="vacancy-title"]'
HH_HOME_URL = "https://hh.ru/"
HH_PROFILE_RESUMES_URL = "https://hh.ru/applicant/profile/me"
HH_HOME_READY_SELECTOR = (
    '[data-qa="applicant-index-nba-action_update-resumes"], '
    '[data-qa="applicant-index-nba-action_enable-resume-autoupdate"], '
    '[data-qa="profileAndResumes-button"], '
    'input[data-qa="search-input"]'
)
HH_PROFILE_READY_SELECTOR = (
    '[data-qa="compact-resume-title"], '
    '[data-qa="resume-title"], '
    '[data-qa="resume-update-button"]'
)
HH_RESUME_BOOST_INTERVAL_MINUTES = 240
HH_RESUME_BOOST_BUFFER_MINUTES = 2
HH_RESUME_BOOST_FALLBACK_COOLDOWN_MINUTES = 60

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.exists(lock_file) or os.path.islink(lock_file):
        try:
            os.remove(lock_file)
        except Exception:
            pass

def notify_user_macos(title, message):
    try:
        from ats.captcha_solver import notify_macos, alert_sound
        notify_macos(title, message, min_interval_sec=0.0)
        alert_sound(min_interval_sec=0.0)
    except Exception:
        pass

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
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_config():
    return load_json(CONFIG_PATH, {})

def normalize_hh_url(url):
    if not url:
        return ""
    m = re.search(r'/vacancy/(\d+)', url)
    if m:
        return f"https://hh.ru/vacancy/{m.group(1)}"
    return ""

def is_history_entry_settled(entry):
    """
    Проверяет, является ли запись в истории окончательно завершенной / не требующей повторного отклика:
    - Успешно отправленные отклики
    - Метки 'Уже откликнулись'
    - Отказы работодателя (ранее отказ, отказ в чате)
    - Приглашения на интервью
    - Вакансии в архиве
    - Вакансии, отфильтрованные по скору/стеку (ПРОПУЩЕНО)
    - Записи со старым форматом (без status, но с cover_letter)
    """
    if not isinstance(entry, dict):
        return False
    status = str(entry.get("status") or "").strip().upper()
    if not status:
        return bool(entry.get("cover_letter"))
    settled_keywords = [
        "УСПЕШ", "УЖЕ", "ОТКАЗ", "ПРОПУЩЕНО", "ПРИГЛАШЕНИЕ", "АРХИВ"
    ]
    return any(kw in status for kw in settled_keywords)

def is_history_entry_failed(entry):
    """
    Проверяет, является ли запись неудачной попыткой отправки резюме:
    - 'НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ'
    - 'ОШИБКА'
    - 'FAILED'
    """
    if not isinstance(entry, dict):
        return False
    status = str(entry.get("status") or "").strip().upper()
    if not status:
        return False
    failed_keywords = ["НЕ УДАЛОСЬ", "ОШИБКА", "FAILED", "ERROR"]
    return any(kw in status for kw in failed_keywords)

def get_settled_and_failed_urls(history=None):
    """
    Возвращает:
    1. settled_urls: множество URL, по которым отклик успешно отправлен или вакансия окончательно закрыта/отклонена/отфильтрована.
    2. failed_urls: множество URL, где был неуспешный кейс отправки резюме и нет последующего успешного отклика.
    Данные извлекаются напрямую из базы SQLite (job_agent.db).
    """
    return db.get_settled_and_failed_urls()

def find_history_record(history, url):
    """Находит существующую запись в SQLite по URL или каноническому URL."""
    return db.get_vacancy_by_url(url)

def update_or_append_history(history, url, update_data):
    """
    Обновляет или добавляет запись о вакансии в SQLite.
    При успешном отклике автоматически снимает флаги сбоя.
    """
    data = dict(update_data)
    if "url" not in data:
        data["url"] = url
    rec = db.upsert_vacancy(data)
    if history is not None and isinstance(history, list):
        history.append(rec)
    if is_history_entry_failed(data):
        try:
            error_reporter.report_failure_incident(
                platform=str(data.get("platform") or "hh"),
                source_file="search_and_apply.py",
                function_name="run_hh_search",
                error_message=str(data.get("reason") or data.get("status") or "Ошибка HH"),
                url=str(data.get("url") or url or ""),
                extra={"title": data.get("title", ""), "company": data.get("company", "")},
            )
        except Exception:
            pass
    return rec

def detect_language(text):
    if not text:
        return "ru"
    cyrillic = len(re.findall(r'[а-яА-ЯёЁ]', text))
    latin = len(re.findall(r'[a-zA-Z]', text))
    total = cyrillic + latin
    if total == 0:
        return "ru"
    if cyrillic > 0 and (cyrillic / total) >= 0.15:
        return "ru"
    return "en"

def build_search_url(query, cfg, page_num=0, period="3"):
    params = {
        "text": query,
        "order_by": "publication_time",
        "page": page_num
    }
    if cfg.get("search_in_title_only", False):
        params["search_field"] = "name"
    if cfg.get("min_salary"):
        params["salary"] = cfg.get("min_salary")
        params["only_with_salary"] = "true"

    if period is not None:
        p_str = str(period).lower().strip()
        if p_str in ["1", "24h"]:
            params["search_period"] = "1"
        elif p_str in ["2", "3"]:
            params["search_period"] = "3"
        elif p_str == "7":
            params["search_period"] = "7"
        elif p_str in ["14", "21", "30"]:
            params["search_period"] = "30"
        elif p_str in ["all", "inf", "infinite", "0", "none"]:
            pass
        elif p_str.isdigit() and int(p_str) > 0:
            d = int(p_str)
            if d <= 1:
                params["search_period"] = "1"
            elif d <= 3:
                params["search_period"] = "3"
            elif d <= 7:
                params["search_period"] = "7"
            else:
                params["search_period"] = "30"
        
    return f"https://hh.ru/search/vacancy?{urllib.parse.urlencode(params)}"

def attach_resume_file(page, lang="ru"):
    """Автоматически прикрепляет файл резюме из config.json, если в форме есть поле загрузки."""
    try:
        file_input = page.query_selector('input[type="file"]')
        if file_input:
            from core.llm import get_candidate_cv_path
            pdf_path = get_candidate_cv_path(lang)
            if pdf_path and os.path.exists(pdf_path):
                file_input.set_input_files(pdf_path)
                print(f"Успешно прикреплен файл резюме: {os.path.basename(pdf_path)}")
                page.wait_for_timeout(1000)
    except Exception as e:
        print(f"Ошибка прикрепления файла резюме: {e}")

def is_applicant_quick_question(text: str) -> bool:
    """Проверяет, не является ли текст быстрым вопросом соискателя работодателю (виджет 'Задайте вопрос')."""
    if not text:
        return False
    t = text.lower()
    return any(p in t for p in [
        "где располагается место работы",
        "какой график работы",
        "вакансия открыта",
        "какая оплата труда",
        "как с вами связаться",
        "как с\xa0вами связаться",
        "другой вопрос",
        "задайте вопрос",
        "задать вопрос",
        "вопрос работодателю",
        "работодатель ответит на них в чате"
    ])

_HH_MODAL_SELECTOR = (
    '[data-qa="modal-container"], [data-qa="vacancy-response-popup"], '
    '[class*="magritte-modal-container"], [class*="magritte-modal"], '
    '.bloko-modal, [role="dialog"], form#RESPONSE_MODAL_FORM_ID, '
    'form[data-qa*="vacancy-response"]'
)


def _find_visible_hh_modal(page):
    """Возвращает видимый внешний контейнер модалки отклика HH (включая футер с кнопкой отправки), игнорируя скрытые порталы."""
    if not page:
        return None
    try:
        candidates = page.query_selector_all(_HH_MODAL_SELECTOR)
    except Exception:
        candidates = []

    preferred = []
    fallback = []
    for el in candidates:
        try:
            if not el or not el.is_visible():
                continue
            qa = (el.get_attribute("data-qa") or "").lower()
            el_id = (el.get_attribute("id") or "").upper()
            if qa in ("vacancy-response-popup", "modal-container") or el_id == "RESPONSE_MODAL_FORM_ID" or "vacancy-response" in qa:
                preferred.append(el)
            else:
                fallback.append(el)
        except Exception:
            continue

    target = preferred[0] if preferred else (fallback[0] if fallback else None)
    if not target:
        return None
    try:
        outer_handle = target.evaluate_handle("""el => {
            const outer = el.closest('[role="dialog"], [data-qa="modal-container"], [class*="magritte-modal-container"], .bloko-modal');
            if (outer && outer !== el) {
                const st = window.getComputedStyle(outer);
                const r = outer.getBoundingClientRect();
                if (st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0) {
                    return outer;
                }
            }
            return el;
        }""")
        outer_el = outer_handle.as_element() if outer_handle else None
        if outer_el and outer_el.is_visible():
            return outer_el
    except Exception:
        pass
    return target


def dismiss_hh_promo_or_survey_modal(page, llm_client=None, model_name="qwen/qwen3.5-9b") -> bool:
    """
    Закрывает по крестику (×) всплывающие промо-окна HH (подключение hh PRO, поднятие резюме,
    платные услуги) и опросы площадки, не затрагивая форму отклика, капчу или подтверждение региона.
    Классификация выполняется строго через LLM по тексту/структуре модалки (без списков ключевых слов).
    """
    if not page or not llm_client:
        return False
    try:
        has_cap, _ = is_any_captcha_on_page(page)
        if has_cap:
            return False

        modal_info = page.evaluate("""() => {
            const selectors = '[role="dialog"], [data-qa="modal-container"], [class*="magritte-modal-container"], [class*="magritte-modal"], .bloko-modal';
            const nodes = Array.from(document.querySelectorAll(selectors)).filter(el => {
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                const r = el.getBoundingClientRect();
                return r.width > 60 && r.height > 60;
            });
            if (!nodes.length) return null;

            // Оставляем самые внешние/верхние контейнеры (если один внутри другого — берём внешний, затем сортируем по zIndex)
            const topDialogs = nodes.filter(n => !nodes.some(other => other !== n && n.contains(other)));
            const pool = topDialogs.length ? topDialogs : nodes;
            pool.sort((a, b) => {
                const za = parseInt(window.getComputedStyle(a).zIndex || '0', 10) || 0;
                const zb = parseInt(window.getComputedStyle(b).zIndex || '0', 10) || 0;
                return za - zb;
            });
            const top = pool[pool.length - 1];

            // Структурно не трогаем форму отклика, анкету работодателя, регион-подтверждение и капчу
            if (top.querySelector(
                '[data-qa="vacancy-response-popup"], [data-qa="vacancy-response-submit-popup"], ' +
                'form#RESPONSE_MODAL_FORM_ID, [data-qa="vacancy-response-popup-form-letter-input"], ' +
                '[data-qa="relocation-warning-confirm"], [name^="task_"], ' +
                '.AdvancedCaptcha, .smart-captcha-popup'
            )) {
                return { is_protected_form: true };
            }
            const topQa = (top.getAttribute('data-qa') || '').toLowerCase();
            if (topQa === 'vacancy-response-popup') {
                return { is_protected_form: true };
            }

            // Помечаем кнопку закрытия (крестик) внутри модалки или ближайшего overlay-контейнера
            document.querySelectorAll('[data-hh-promo-close]').forEach(el => el.removeAttribute('data-hh-promo-close'));
            const searchRoot = top.closest('[data-qa="modal-overlay"], [class*="magritte-modal-overlay"]') || top;
            const closeSelectors = [
                '[data-qa="modal-close"]',
                '[data-qa="response-popup-close"]',
                '[data-qa*="close"]',
                '[data-qa*="dismiss"]',
                'button[aria-label*="Закрыть" i]',
                'button[aria-label*="Close" i]',
                '.bloko-modal-close-button'
            ];
            let closeBtn = null;
            for (const sel of closeSelectors) {
                const cand = searchRoot.querySelector(sel);
                if (cand) {
                    const cr = cand.getBoundingClientRect();
                    const cs = window.getComputedStyle(cand);
                    if (cs.display !== 'none' && cs.visibility !== 'hidden' && cr.width > 0 && cr.height > 0) {
                        closeBtn = cand;
                        break;
                    }
                }
            }
            if (!closeBtn) {
                const tr = top.getBoundingClientRect();
                const allBtns = Array.from(top.querySelectorAll('button, [role="button"]'));
                for (const b of allBtns) {
                    const br = b.getBoundingClientRect();
                    const bs = window.getComputedStyle(b);
                    if (bs.display === 'none' || bs.visibility === 'hidden' || br.width === 0 || br.height === 0) continue;
                    const txt = (b.innerText || '').trim();
                    const hasSvg = Boolean(b.querySelector('svg'));
                    if (hasSvg && txt.length <= 2 && br.top <= tr.top + 90 && br.right >= tr.right - 90) {
                        closeBtn = b;
                        break;
                    }
                }
            }
            if (closeBtn) {
                closeBtn.setAttribute('data-hh-promo-close', '1');
            }
            const modalText = (top.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 1200);
            return {
                is_protected_form: false,
                text: modalText,
                has_close_btn: Boolean(closeBtn)
            };
        }""")
        if not modal_info or modal_info.get("is_protected_form"):
            return False

        modal_text = (modal_info.get("text") or "").strip()
        if not modal_text:
            return False

        cls_system = (
            "You are inspecting a popup/modal overlay on HeadHunter (hh.ru) that appeared during or after a job application.\n"
            "Decide whether this modal is:\n"
            "- TRUE (`should_close_promo_or_survey: true`): a platform promotional upsell / paid services / subscription banner "
            "(e.g. hh PRO, paid boost, career services, advertising) OR a platform feedback/satisfaction survey popup that blocks the page and should be closed with the X button;\n"
            "- FALSE (`should_close_promo_or_survey: false`): a job application form, employer screening questions, cover letter dialog, "
            "relocation confirmation, login/auth prompt, CAPTCHA, or application error dialog that must NOT be closed.\n\n"
            "Respond strictly in valid JSON:\n"
            "{\"should_close_promo_or_survey\": true | false, \"reason\": \"<short Russian reason>\"}"
        )
        cls_user = f"Modal visible text:\n{modal_text}"

        resp = safe_chat_completion(
            client=llm_client,
            model=model_name,
            messages=[
                {"role": "system", "content": cls_system},
                {"role": "user", "content": cls_user},
            ],
            temperature=0.0,
            max_tokens=150,
            task_name="Классификация модалки HH",
        )
        raw = (resp.choices[0].message.content or "").strip()
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        if not m:
            return False
        parsed = json.loads(m.group(0))
        if not parsed.get("should_close_promo_or_survey"):
            return False

        reason = (parsed.get("reason") or "").strip()
        close_btn = page.query_selector('[data-hh-promo-close="1"]')
        closed = False
        if close_btn:
            try:
                close_btn.click(force=True, timeout=3000)
                closed = True
            except Exception:
                try:
                    close_btn.evaluate("el => el.click()")
                    closed = True
                except Exception:
                    pass
        if not closed:
            try:
                page.keyboard.press("Escape")
                closed = True
            except Exception:
                pass
        if closed:
            page.wait_for_timeout(450)
            print(f"[HH Modal] Закрыто промо/опросное окно: {reason or 'рекламный баннер / опрос площадки'}")
            return True
    except Exception as e_promo:
        print(f"[HH Modal] Ошибка проверки промо-окна: {e_promo}")
    return False


def _wait_for_hh_apply_outcome(page, before_pages, timeout_ms: int = 5500):
    """Ожидает появления модалки отклика, перехода на /vacancy_response, 1-клик бейджа, капчи или новой вкладки."""
    wait_for_page_stability(page, timeout_ms=min(timeout_ms, 4000))
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    post_click_selectors = (
        'text="Вы откликнулись"',
        '[data-qa="vacancy-response-link-top-again"]',
        '[data-qa="vacancy-response-already-applied"]',
        'button:has-text("Отклик другим резюме")',
        'a:has-text("Отклик другим резюме")',
        '[data-qa="relocation-warning-confirm"]',
        'button:has-text("Всё равно откликнуться")',
        'button:has-text("Все равно откликнуться")',
    )
    while time.monotonic() < deadline:
        try:
            if page.is_closed():
                return
            if any(p not in before_pages and not p.is_closed() for p in page.context.pages):
                return
            if "/vacancy_response" in (page.url or "").lower():
                return
            if _find_visible_hh_modal(page):
                page.wait_for_timeout(200)
                return
            has_cap, _ = is_any_captcha_on_page(page)
            if has_cap:
                return
            for sel in post_click_selectors:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    return
        except Exception:
            pass
        page.wait_for_timeout(250)


def handle_employer_questions(page, llm_client, model_name, resume_text, qa_cfg, lang="ru") -> bool:
    """
    Автоматически находит и заполняет опросники работодателя (100% LLM + полная база qa_answers.json):
    - Текстовые поля (textarea, input[type=text])
    - Числовые поля (input[type=number])
    - Одиночный выбор (Radio buttons с подбором лучшего варианта через LLM)
    - Выпадающие списки (select)
    - Чекбоксы
    """
    any_filled = False
    try:
        qa_cfg = load_qa_answers()
        modal_container = _find_visible_hh_modal(page)
        scope = modal_container if (modal_container and "/vacancy_response" not in (page.url or "").lower()) else page

        text_inputs = scope.query_selector_all(
            'textarea[name*="question"], input[name*="question"], [data-qa*="question-input"], '
            'textarea:not([data-qa*="letter"]), input[type="text"]:not([data-qa*="letter"]), input[type="number"]'
        )
        for inp in text_inputs:
            try:
                if not inp.is_visible():
                    continue

                qa_attr = (inp.get_attribute("data-qa") or "").lower()
                name_attr = (inp.get_attribute("name") or "").lower()
                if "letter" in qa_attr or "letter" in name_attr:
                    continue

                q_text = inp.evaluate("""el => {
                    const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                    if (task) {
                        const qEl = task.querySelector('[data-qa="task-question"]') || task.querySelector('[class*="task-question"]') || task.querySelector('legend');
                        if (qEl) return qEl.innerText.trim();
                        const clone = task.cloneNode(true);
                        clone.querySelectorAll('textarea, input, button, select, [class*="placeholder"]').forEach(e => e.remove());
                        const t = clone.innerText.trim();
                        if (t) return t;
                    }
                    const lbl = el.closest('label') || el.parentElement;
                    return lbl ? lbl.innerText.trim() : '';
                }""")
                if q_text:
                    q_text = re.sub(r'Писать тут', '', q_text, flags=re.IGNORECASE).strip()
                if not q_text:
                    q_text = inp.get_attribute("placeholder") or "Вопрос работодателя"

                if is_applicant_quick_question(q_text):
                    continue

                curr_val = inp.input_value()
                if curr_val and len(curr_val.strip()) > 0:
                    continue

                inp_type = (inp.get_attribute("type") or "text").lower()

                print(f"Вопрос в анкете: {q_text[:70]}... (тип: {inp_type})")
                answer = answer_screening_question(
                    client=llm_client,
                    model_name=model_name,
                    question_text=q_text,
                    resume_text=resume_text,
                    qa_cfg=qa_cfg,
                    input_type=inp_type,
                    lang=lang
                )
                if not answer or not str(answer).strip():
                    print(f"Пропускаем поле '{q_text[:40]}...' (нет уверенного ответа от LLM)")
                    continue
                print(f"Ответ: {answer}")
                inp.fill(str(answer))
                inp.evaluate("""(el, val) => {
                    el.value = val;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""", str(answer))
                any_filled = True
                page.wait_for_timeout(300)
            except Exception as e_inp:
                print(f"Ошибка заполнения поля: {e_inp}")

        radio_inputs = scope.query_selector_all('input[type="radio"]')
        if radio_inputs:
            radio_groups = {}
            for r in radio_inputs:
                try:
                    if not r.is_visible():
                        parent = r.evaluate_handle('el => el.closest("label") || el.parentElement')
                        if not (parent and parent.as_element() and parent.as_element().is_visible()):
                            continue
                    r_name = r.get_attribute("name") or "default_group"
                    if any(k in r_name.lower() for k in ["resume", "resumeid", "selectedresume"]):
                        continue
                    radio_groups.setdefault(r_name, []).append(r)
                except Exception:
                    pass

            for r_name, r_list in radio_groups.items():
                try:
                    first_r = r_list[0]
                    q_text = first_r.evaluate("""el => {
                        const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                        if (task) {
                            const qEl = task.querySelector('[data-qa="task-question"]') || task.querySelector('[class*="task-question"]') || task.querySelector('legend');
                            if (qEl) return qEl.innerText.trim();
                            const clone = task.cloneNode(true);
                            clone.querySelectorAll('textarea, input, button, select, label').forEach(e => e.remove());
                            const t = clone.innerText.trim();
                            if (t) return t;
                        }
                        const fs = el.closest('fieldset');
                        return fs ? fs.innerText.trim() : 'Вопрос с выбором';
                    }""")

                    if is_applicant_quick_question(q_text):
                        continue

                    if any(k in q_text.lower() for k in ["выберите резюме", "резюме для отклика", "выбор резюме", "какое резюме"]):
                        continue

                    options_map = {}
                    for r in r_list:
                        opt_text = r.evaluate("""el => {
                            const lbl = el.closest('label') || el.parentElement;
                            return lbl ? lbl.innerText.trim() : '';
                        }""")
                        if opt_text:
                            options_map[opt_text] = r

                    if any(is_applicant_quick_question(opt) for opt in options_map.keys()):
                        continue

                    if any(r.is_checked() for r in r_list):
                        continue

                    if options_map:
                        print(f"Вопрос с вариантами (Radio): {q_text[:70]}...")
                        print(f"   Варианты: {list(options_map.keys())}")
                        best_opt = answer_screening_question(
                            client=llm_client,
                            model_name=model_name,
                            question_text=q_text,
                            resume_text=resume_text,
                            qa_cfg=qa_cfg,
                            options=list(options_map.keys()),
                            lang=lang
                        )
                        if not best_opt:
                            print(f"Пропускаем radio '{q_text[:40]}...' (LLM не вернула вариант)")
                            continue
                        print(f"Выбран вариант: {best_opt}")
                        target_r = options_map.get(best_opt)
                        if target_r:
                            try:
                                target_r.click(timeout=3000)
                            except Exception:
                                target_r.check(force=True, timeout=3000)
                            any_filled = True
                            page.wait_for_timeout(300)
                except Exception as e_rg:
                    print(f"Ошибка обработки группы radio: {e_rg}")

        selects = scope.query_selector_all('select')
        for sel in selects:
            try:
                if not sel.is_visible():
                    continue
                q_text = sel.evaluate("""el => {
                    const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                    if (task) {
                        const qEl = task.querySelector('[data-qa="task-question"]') || task.querySelector('[class*="task-question"]') || task.querySelector('legend');
                        if (qEl) return qEl.innerText.trim();
                    }
                    const parent = el.closest('label') || el.closest('.bloko-form-item') || el.parentElement;
                    return parent ? parent.innerText.trim() : 'Выбор из списка';
                }""")

                if is_applicant_quick_question(q_text):
                    continue

                opts = [o.inner_text().strip() for o in sel.query_selector_all('option') if o.inner_text().strip()]
                if opts:
                    best_opt = answer_screening_question(
                        client=llm_client,
                        model_name=model_name,
                        question_text=q_text,
                        resume_text=resume_text,
                        qa_cfg=qa_cfg,
                        options=opts,
                        lang=lang
                    )
                    if best_opt:
                        sel.select_option(label=best_opt)
                        any_filled = True
                        page.wait_for_timeout(300)
            except Exception as e_sel:
                print(f"Ошибка обработки select: {e_sel}")

        checkbox_inputs = scope.query_selector_all('input[type="checkbox"]')
        if checkbox_inputs:
            cb_groups = {}
            for cb in checkbox_inputs:
                try:
                    if not cb.is_visible():
                        parent = cb.evaluate_handle('el => el.closest("label") || el.parentElement')
                        if not parent or not parent.as_element() or not parent.as_element().is_visible():
                            continue
                    
                    grp_name = cb.evaluate("""el => {
                        const name = el.getAttribute('name');
                        if (name) return name;
                        const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                        return task ? (task.getAttribute('data-qa') || task.className || 'task_group') : 'default_cb_group';
                    }""")
                    if grp_name not in cb_groups:
                        cb_groups[grp_name] = []
                    cb_groups[grp_name].append(cb)
                except Exception:
                    pass

            for grp_name, cb_list in cb_groups.items():
                try:
                    first_cb = cb_list[0]
                    q_text = first_cb.evaluate("""el => {
                        const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                        if (task) {
                            const qEl = task.querySelector('[data-qa="task-question"]') || task.querySelector('[class*="task-question"]') || task.querySelector('legend');
                            if (qEl) return qEl.innerText.trim();
                            const clone = task.cloneNode(true);
                            clone.querySelectorAll('textarea, input, button, select, [class*="placeholder"]').forEach(e => e.remove());
                            const t = clone.innerText.trim();
                            if (t) return t;
                        }
                        const lbl = el.closest('label') || el.parentElement;
                        return lbl ? lbl.innerText.trim() : '';
                    }""")
                    if not q_text:
                        q_text = "Вопрос с выбором вариантов"

                    if is_applicant_quick_question(q_text):
                        continue

                    options_map = {}
                    for cb in cb_list:
                        opt_text = cb.evaluate("""el => {
                            const lbl = el.closest('label') || el.parentElement;
                            return lbl ? lbl.innerText.trim() : '';
                        }""")
                        if opt_text:
                            options_map[opt_text] = cb

                    if any(is_applicant_quick_question(opt) for opt in options_map.keys()):
                        continue

                    already_checked = any(cb.is_checked() for cb in cb_list)
                    if already_checked:
                        continue

                    if options_map:
                        print(f"Вопрос с чекбоксами (Checkbox): {q_text[:70]}...")
                        print(f"   Варианты: {list(options_map.keys())}")

                        chosen_opts = pick_checkbox_options(
                            client=llm_client,
                            model_name=model_name,
                            question_text=q_text,
                            options=list(options_map.keys()),
                            resume_text=resume_text,
                            qa_cfg=qa_cfg,
                            lang=lang
                        )
                        print(f"Выбран(ы) вариант(ы): {chosen_opts}")

                        def click_cb(cb_el):
                            try:
                                cb_el.check(force=True, timeout=2000)
                            except Exception:
                                pass
                            if not cb_el.is_checked():
                                try:
                                    lbl = cb_el.evaluate_handle('el => el.closest("label") || el.parentElement')
                                    if lbl and lbl.as_element():
                                        lbl.as_element().click(timeout=2000)
                                    else:
                                        cb_el.click(force=True, timeout=2000)
                                except Exception:
                                    pass
                            if not cb_el.is_checked():
                                cb_el.evaluate("""el => {
                                    el.checked = true;
                                    el.dispatchEvent(new Event('input', {bubbles: true}));
                                    el.dispatchEvent(new Event('change', {bubbles: true}));
                                }""")

                        for opt in chosen_opts:
                            target_cb = options_map.get(opt)
                            if target_cb:
                                click_cb(target_cb)
                                any_filled = True
                                page.wait_for_timeout(200)
                except Exception as e_cbg:
                    print(f"Ошибка обработки группы чекбоксов: {e_cbg}")

    except Exception as e:
        print(f"Ошибка автозаполнения вопросов: {e}")
    return any_filled

def detect_and_heal_form_errors(page, llm_client, model_name, resume_text, qa_cfg, lang="ru") -> bool:
    """
    Проверяет экран формы на наличие подсвеченных ошибок валидации
    (:invalid, .bloko-form-item_error, незаполненные поля, неотмеченные чекбоксы)
    и семантически устраняет их с помощью LLM перед отправкой или после клика Submit.
    """
    try:
        modal_container = _find_visible_hh_modal(page)
        is_modal_open = bool(modal_container)
        is_response_page = "/vacancy_response" in (page.url or "").lower()
        if not is_modal_open and not is_response_page:
            return False

        scope = modal_container if (is_modal_open and not is_response_page) else page

        error_items = scope.query_selector_all(
            '.bloko-form-item_error, [class*="error" i], [class*="invalid" i], :invalid, [aria-invalid="true"]'
        )
        empty_textareas = [t for t in scope.query_selector_all('textarea') if t.is_visible() and not (t.input_value() or '').strip()]
        
        checkboxes = scope.query_selector_all('input[type="checkbox"]')
        has_unselected_cb = len(checkboxes) > 0 and not any(cb.is_checked() for cb in checkboxes if cb.is_visible())

        if error_items or empty_textareas or has_unselected_cb:
            print(f"[Self-Healing] Обнаружены незаполненные поля или ошибки валидации (ошибок: {len(error_items)}, пустых полей: {len(empty_textareas)}) — устраняем...")
            handle_employer_questions(page, llm_client, model_name, resume_text, qa_cfg, lang=lang)
            page.wait_for_timeout(500)
            return True
    except Exception as e:
        print(f"Ошибка Self-Healing валидации: {e}")
    return False

def review_and_correct_questionnaire(page, llm_client, model_name, resume_text, qa_cfg=None):
    """
    Финальная нейро-валидация: находит все заполненные текстовые поля опросника,
    отправляет их пачкой в LLM на проверку точности (Java/SQL/логика) на основе базы qa_answers.json
    и резюме соискателя, и при необходимости обновляет поля перед кликом 'Откликнуться'.
    """
    try:
        modal_container = _find_visible_hh_modal(page)
        scope = modal_container if (modal_container and "/vacancy_response" not in (page.url or "").lower()) else page

        inputs = scope.query_selector_all(
            'textarea[name*="question"], input[name*="question"], [data-qa*="question-input"], '
            'textarea:not([data-qa*="letter"]), input[type="text"]:not([data-qa*="letter"])'
        )
        items_to_check = []
        input_elements = []
        for inp in inputs:
            try:
                if not inp.is_visible():
                    continue
                qa_attr = (inp.get_attribute("data-qa") or "").lower()
                name_attr = (inp.get_attribute("name") or "").lower()
                if "letter" in qa_attr or "letter" in name_attr:
                    continue
                val = (inp.input_value() or "").strip()
                if not val:
                    continue

                q_text = inp.evaluate("""el => {
                    const task = el.closest('[data-qa*="task"]') || el.closest('fieldset') || el.closest('.bloko-form-item');
                    if (task) {
                        const qEl = task.querySelector('[data-qa="task-question"]') || task.querySelector('[class*="task-question"]') || task.querySelector('legend');
                        if (qEl) return qEl.innerText.trim();
                        const clone = task.cloneNode(true);
                        clone.querySelectorAll('textarea, input, button, select, [class*="placeholder"]').forEach(e => e.remove());
                        const t = clone.innerText.trim();
                        if (t) return t;
                    }
                    const lbl = el.closest('label') || el.parentElement;
                    return lbl ? lbl.innerText.trim() : '';
                }""") or "Вопрос работодателя"
                q_text = re.sub(r'Писать тут', '', q_text, flags=re.IGNORECASE).strip()

                if is_applicant_quick_question(q_text):
                    continue

                idx = len(items_to_check)
                items_to_check.append({
                    "id": idx,
                    "question": q_text,
                    "current_answer": val
                })
                input_elements.append(inp)
            except Exception:
                pass

        if not items_to_check:
            return

        print(f"\n [Нейро-валидация] Проверяем {len(items_to_check)} ответов в анкете перед отправкой...")
        corrections = validate_questionnaire_answers(llm_client, model_name, items_to_check, resume_text, qa_cfg=qa_cfg)

        for idx, new_ans in corrections.items():
            if idx < len(input_elements):
                inp = input_elements[idx]
                old_val = items_to_check[idx]["current_answer"]
                if new_ans and new_ans.strip() != old_val.strip():
                    print(f"Скорректирован ответ на вопрос: '{items_to_check[idx]['question'][:50]}...'")
                    print(f"   Было:  '{old_val}'")
                    print(f"   Стало: '{new_ans}'")
                    inp.fill(new_ans)
                    inp.evaluate("""(el, val) => {
                        el.value = val;
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                    }""", new_ans)
                    page.wait_for_timeout(200)
    except Exception as e:
        print(f"Ошибка финальной нейро-валидации анкеты: {e}")

def inspect_hh_vacancy_status(page):
    """
    Тщательно анализирует статус вакансии и точную причину наличия/отсутствия кнопки отклика на HH.ru:
    - 'Отклик другим резюме' (vacancy-response-link-top-again)
    - 'Чат' с работодателем (vacancy-response-link-view-topic)
    - Бейдж 'Вы откликнулись' ([data-qa="vacancy-response-already-applied"])
    - 'Вам отказали' / отказ ([data-qa*="discard"])
    - Вакансия в архиве / закрыта ('Вакансия в архиве')
    - Прямая кнопка 'Откликнуться' ([data-qa="vacancy-response-link-top"])
    - Кнопка отклика на внешнем сайте работодателя ([data-qa="vacancy-response-link-employer"])
    """
    try:
        already_applied_el = (
            page.query_selector('[data-qa="vacancy-response-link-top-again"]') or
            page.query_selector('[data-qa="vacancy-response-link-view-topic"]') or
            page.query_selector('[data-qa="vacancy-response-already-applied"]') or
            page.query_selector('button:has-text("Отклик другим резюме")') or
            page.query_selector('a:has-text("Отклик другим резюме")') or
            page.query_selector('a:has-text("Посмотреть отклик")') or
            page.query_selector('button:has-text("Посмотреть отклик")') or
            page.query_selector('a:has-text("Смотреть отклик")')
        )
        if already_applied_el:
            txt = already_applied_el.inner_text().strip().replace('\n', ' ')
            detail = f"Вы уже откликались ранее ({txt})"
            return False, "Уже откликнулись", detail, None

        discard_el = (
            page.query_selector('[data-qa*="discard"]') or
            page.query_selector('.vacancy-response-status_discard') or
            page.query_selector('text="Вам отказали"') or
            page.query_selector('text="Отказ"')
        )
        if discard_el:
            txt = discard_el.inner_text().strip().replace('\n', ' ')
            return False, "Ранее отказ", f"Работодатель ранее ответил отказом ({txt})", None

        invite_el = (
            page.query_selector('[data-qa*="invitation"]') or
            page.query_selector('text="Вас пригласили"') or
            page.query_selector('text="Приглашение на собеседование"')
        )
        if invite_el:
            txt = invite_el.inner_text().strip().replace('\n', ' ')
            return False, "Приглашение", f"Работодатель уже прислал приглашение ({txt})", None

        archived_el = (
            page.query_selector('[data-qa="vacancy-archived"]') or
            page.query_selector('text="Вакансия в архиве"') or
            page.query_selector('text="Вакансия закрыта"')
        )
        if archived_el:
            txt = archived_el.inner_text().strip().replace('\n', ' ')
            return False, "В архиве", f"Вакансия закрыта/в архиве ({txt})", None

        ext_btn = (
            page.query_selector('a[data-qa="vacancy-response-link-employer"]') or
            page.query_selector('a[data-qa="vacancy-response-link-external"]') or
            page.query_selector('a:has-text("Откликнуться на сайте компании")') or
            page.query_selector('a:has-text("Откликнуться на сайте работодателя")') or
            page.query_selector('button:has-text("Откликнуться на сайте")')
        )
        if ext_btn and ext_btn.is_visible():
            return True, "Внешний ATS", "Отклик через внешний сайт работодателя", ext_btn

        apply_btn = (
            page.query_selector('[data-qa="vacancy-response-link-top"]') or
            page.query_selector('button:has-text("Откликнуться")') or
            page.query_selector('a:has-text("Откликнуться")')
        )
        if apply_btn and apply_btn.is_visible():
            return True, "Доступна", "Кнопка 'Откликнуться' активна", apply_btn

        page_text = page.inner_text("body").lower()
        if "вы откликнулись" in page_text or "вы уже откликались" in page_text or "отклик другим резюме" in page_text:
            return False, "Уже откликнулись", "Ранее отправлен отклик (найдено в описании/статусе)", None

        if "вам отказали" in page_text or "отказ по вакансии" in page_text:
            return False, "Ранее отказ", "Работодатель ранее ответил отказом по этой вакансии", None

        if "вас пригласили" in page_text or "приглашение на собеседование" in page_text:
            return False, "Приглашение", "Работодатель уже прислал приглашение на интервью", None

        if "вакансия в архиве" in page_text or "вакансия закрыта" in page_text or "перемещена в архив" in page_text:
            return False, "В архиве", "Вакансия перенесена в архив или закрыта работодателем", None

        if "прием откликов приостановлен" in page_text:
            return False, "Приостановлена", "Работодатель временно приостановил прием откликов", None

        action_bar = page.query_selector('[data-qa="vacancy-response-actions"], .vacancy-actions, .vacancy-sidebar')
        if action_bar:
            bar_text = action_bar.inner_text().replace('\n', ' ').strip()
            if bar_text:
                return False, "Недоступна", f"Кнопка 'Откликнуться' отсутствует. Статус блока: '{bar_text}'", None

    except Exception as e:
        return False, "Ошибка проверки", f"Исключение при проверке статуса: {e}", None

    return False, "Не найдена", "Кнопка 'Откликнуться' не найдена на странице (причина не определена)", None

def ensure_active_page(context, page):
    """Гарантирует наличие живой активной страницы, восстанавливая или создавая новую при закрытии."""
    try:
        if page and not page.is_closed():
            return page
    except Exception:
        pass

    try:
        for tab in context.pages:
            try:
                if not tab.is_closed():
                    return tab
            except Exception:
                pass

        new_p = context.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(new_p)
        return new_p
    except Exception as e:
        print(f"Сессия или контекст браузера недоступны: {e}")
        return None

def _clean_resume_title_text(raw: str) -> str:
    """Нормализует текст элемента резюме, убирая переводы строк и хвост зарплаты."""
    if not raw:
        return ""
    cleaned = re.sub(r'\s+\d[\d\s\u00a0]*(?:₽|руб\.?|\$|€)\s*$', '', raw.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip().lower()
    return cleaned


def _extract_element_resume_texts(el) -> list[str]:
    """Извлекает все возможные текстовые представления названия резюме (innerText, textContent, title, aria-label)."""
    try:
        texts = el.evaluate("""node => {
            const out = [];
            const push = (v) => {
                if (typeof v === 'string' && v.trim()) out.push(v.trim());
            };
            push(node.innerText);
            push(node.textContent);
            push(node.getAttribute && node.getAttribute('title'));
            push(node.getAttribute && node.getAttribute('aria-label'));
            const titleChild = node.querySelector && node.querySelector('[data-qa*="title"], [class*="title"]');
            if (titleChild) {
                push(titleChild.innerText);
                push(titleChild.textContent);
            }
            return Array.from(new Set(out));
        }""")
        return texts if isinstance(texts, list) else []
    except Exception:
        return []


def _score_resume_match(candidate_texts: list[str], target_title: str) -> int:
    """
    Оценивает совпадение варианта резюме (включая усечённые '...' Magritte-заголовки) с целевым названием.
    Возвращает 0..100:
      >= 90: точное/полное совпадение или явное совпадение языкового суффикса
      70: совпадение усечённого префикса '...' без конфликтующего языкового маркера (для RU)
      0: явный конфликт языка резюме или несовпадение
    """
    target_clean = _clean_resume_title_text(target_title)
    if not target_clean:
        return 0
    target_is_ru = "разработчик" in target_clean
    target_is_en = ("engineer" in target_clean or "developer" in target_clean) and not target_is_ru

    best = 0
    for raw in candidate_texts:
        variants = [raw]
        first_line = (raw or "").splitlines()[0].strip() if raw else ""
        if first_line and first_line != raw:
            variants.append(first_line)

        for v in variants:
            cand = _clean_resume_title_text(v)
            if not cand:
                continue

            has_ru_marker = "разработчик" in cand
            has_en_marker = ("engineer" in cand or "developer" in cand) and not has_ru_marker

            if target_is_ru and has_en_marker:
                continue
            if target_is_en and has_ru_marker:
                continue

            is_truncated = cand.endswith("...") or cand.endswith("…")
            if cand == target_clean:
                best = max(best, 100)
                continue
            if not is_truncated and len(cand) >= 15 and (target_clean in cand or cand in target_clean):
                best = max(best, 100)
                continue

            if target_is_ru and has_ru_marker:
                best = max(best, 90)
                continue
            if target_is_en and has_en_marker:
                target_tokens = [tok for tok in re.findall(r"[a-zа-яё0-9+#]{3,}", target_clean) if tok not in {"senior", "middle", "junior", "lead", "developer", "engineer", "разработчик", "инженер"}]
                if not target_tokens or any(tok in cand for tok in target_tokens):
                    best = max(best, 90)
                    continue

            if is_truncated:
                prefix = cand.rstrip(".… ").strip()
                if len(prefix) >= 20 and target_clean.startswith(prefix):
                    best = max(best, 70 if target_is_ru else 30)

    return best


def select_resume_in_modal(page, target_title, llm_client=None, model_name=None):
    """
    Выбирает нужное резюме в модальном окне или на странице отклика HH.ru:
    - Устойчив к усечению длинных названий в Magritte.
    - При пустом target_title оставляет уже выбранное в модалке резюме.
    - При неоднозначности использует LLM-арбитраж по видимому списку резюме.
    """
    if not str(target_title or "").strip():
        return True
    try:
        res_el = page.query_selector('[data-qa="resume-title"]')
        if res_el and res_el.is_visible():
            curr_texts = _extract_element_resume_texts(res_el)
            curr_title = (curr_texts[0] if curr_texts else res_el.inner_text().strip()).replace('\n', ' ')
            curr_score = _score_resume_match(curr_texts, target_title)
            if curr_score >= 90:
                print(f"Резюме '{target_title}' уже выбрано.")
                return True

            print(f"Выбираем резюме: '{target_title}' (сейчас: '{curr_title}')...")
            click_target = res_el.evaluate_handle(
                "el => el.closest('button, [role=\"combobox\"], [data-qa=\"cell\"], [data-qa*=\"select\"]') || el"
            )
            if click_target and click_target.as_element():
                click_target.as_element().click()
            else:
                res_el.click()
            page.wait_for_timeout(700)

            opt_selector = '[role="option"], [data-qa*="magritte-select-option-"]:not([data-qa*="-list"]), [data-qa*="resume-list-item"]'
            options = page.query_selector_all(opt_selector)
            if not options:
                try:
                    res_el.click()
                    page.wait_for_timeout(700)
                except Exception:
                    pass
                options = page.query_selector_all(opt_selector)

            scored_options = []
            for opt in options:
                try:
                    if not opt.is_visible():
                        continue
                    opt_texts = _extract_element_resume_texts(opt)
                    opt_txt = (opt_texts[0] if opt_texts else opt.inner_text().strip()).replace('\n', ' ')
                except Exception:
                    continue
                if not opt_txt:
                    continue
                sc = _score_resume_match(opt_texts, target_title)
                scored_options.append((sc, opt_txt, opt))

            scored_options.sort(key=lambda item: item[0], reverse=True)
            chosen_item = scored_options[0] if (scored_options and scored_options[0][0] >= 60) else None

            if not chosen_item and scored_options and llm_client and model_name:
                try:
                    opt_list = [{"index": i, "text": it[1]} for i, it in enumerate(scored_options)]
                    r_prompt = (
                        f"Выбери наиболее подходящее резюме из списка для отклика.\n"
                        f"Целевое резюме: {target_title}\n"
                        f"Доступные варианты:\n{json.dumps(opt_list, ensure_ascii=False, indent=2)}\n"
                        f"Ответь строго JSON: {{\"index\": <int>}}"
                    )
                    resp = safe_chat_completion(
                        client=llm_client,
                        model=model_name,
                        messages=[{"role": "user", "content": r_prompt}],
                        temperature=0.0,
                        max_tokens=100,
                        task_name="Выбор резюме в модалке HH",
                    )
                    raw_r = (resp.choices[0].message.content or "").strip()
                    m_r = re.search(r'\{.*\}', raw_r, re.DOTALL)
                    if m_r:
                        idx_r = int(json.loads(m_r.group(0)).get("index", -1))
                        if 0 <= idx_r < len(scored_options):
                            chosen_item = scored_options[idx_r]
                except Exception as e_rllm:
                    print(f"Ошибка LLM-выбора резюме: {e_rllm}")

            if chosen_item:
                _, opt_txt, opt_el = chosen_item
                print(f"Найдена опция '{opt_txt}', переключаем...")
                opt_el.scroll_into_view_if_needed()
                opt_el.click(force=True)
                page.wait_for_timeout(700)
                new_curr = page.query_selector('[data-qa="resume-title"]')
                new_curr_txt = new_curr.inner_text().strip().replace('\n', ' ') if new_curr else ""
                print(f"Резюме успешно переключено на: '{new_curr_txt}'")
                return True

            opt_texts_debug = [it[1] for it in scored_options]
            print(f"Опция с резюме '{target_title}' не найдена в списке (доступно опций: {len(opt_texts_debug)}: {opt_texts_debug[:5]}).")
            error_reporter.report_failure_incident(
                platform="hh",
                source_file="search_and_apply.py",
                function_name="select_resume_in_modal",
                error_code="resume_option_not_found",
                error_message=f"Опция резюме '{target_title}' не найдена среди: {opt_texts_debug[:5]}",
                page=page,
                extra={"target_title": target_title, "current_title": curr_title, "options": opt_texts_debug[:8]},
            )
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass

        radios = page.query_selector_all('input[type="radio"]')
        best_radio = None
        best_radio_score = 0
        for r in radios:
            lbl = r.evaluate("""el => {
                const l = el.closest('label') || el.parentElement;
                return l ? l.innerText.trim() : '';
            }""")
            sc_r = _score_resume_match([lbl], target_title)
            if sc_r > best_radio_score:
                best_radio_score = sc_r
                best_radio = (r, lbl)
        if best_radio and best_radio_score >= 60:
            r, lbl = best_radio
            if not r.is_checked():
                print(f"Выбираем радиокнопку резюме: '{lbl[:60]}'...")
                r.click(force=True)
                page.wait_for_timeout(400)
            else:
                print(f"Радиокнопка резюме '{lbl[:60]}' уже активна.")
            return True

        cards = page.query_selector_all('[data-qa*="resume-item"], [data-qa*="applicant-resume"]')
        best_card = None
        best_card_score = 0
        for c in cards:
            sc_c = _score_resume_match(_extract_element_resume_texts(c), target_title)
            if sc_c > best_card_score:
                best_card_score = sc_c
                best_card = c
        if best_card and best_card_score >= 60:
            print(f"Кликаем по карточке резюме '{target_title}'...")
            best_card.click()
            page.wait_for_timeout(500)
            return True
    except Exception as e:
        print(f"Ошибка при выборе резюме: {e}")
    return False

def handle_relocation_warning(page):
    """
    Проверяет наличие вопроса/предупреждения о вакансии в другом регионе.
    Если кнопка подтверждения видна — нажимает её и возвращает True.
    """
    try:
        reloc_selectors = [
            '[data-qa="relocation-warning-confirm"]',
            'button:has-text("Всё равно откликнуться")',
            'button:has-text("Все равно откликнуться")',
            'button:has-text("Да, всё равно откликнуться")',
            'button:has-text("Да, все равно откликнуться")',
            'button:has-text("Подтвердить отклик")',
            '.bloko-modal button:has-text("Всё равно откликнуться")',
            '[data-qa="modal-container"] button:has-text("Всё равно откликнуться")',
            '[class*="magritte-modal"] button:has-text("Всё равно откликнуться")'
        ]
        for sel in reloc_selectors:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn_txt = btn.inner_text().strip()
                print(f"Обнаружено предупреждение о другом регионе. Нажимаем '{btn_txt}'...")
                btn.click()
                wait_for_page_stability(page, timeout_ms=4000)
                page.wait_for_timeout(1000)
                return True
    except Exception as e:
        print(f"Ошибка при проверке/подтверждении региона: {e}")
    return False

def extract_modal_choice_groups(modal_el) -> list[dict]:
    """Извлекает семантические группы выбора (радиокнопки, сегменты, чипы, чекбоксы) внутри модалки без ключевых слов."""
    try:
        return modal_el.evaluate("""(modal) => {
            let root = modal;
            if (!root || typeof root.querySelectorAll !== 'function') {
                root = document.querySelector(
                    '[data-qa="modal-container"], [data-qa="vacancy-response-popup"], ' +
                    '[class*="magritte-modal-container"], [class*="magritte-modal"], ' +
                    '.bloko-modal, [role="dialog"], form#RESPONSE_MODAL_FORM_ID, ' +
                    'form[data-qa*="vacancy-response"], form'
                ) || document;
            }
            const groups = [];
            const containers = Array.from(root.querySelectorAll(
                '[data-qa*="task"], [class*="segments-container"], [role="radiogroup"], [role="group"], fieldset, .bloko-form-item'
            ));
            const targetContainers = containers.length > 0 ? containers : [root];
            const seenOptEls = new Set();

            function isTextOrFieldLabel(el) {
                if (!el) return true;
                // Если внутри элемента есть текстовое/числовое поле или select — это не вариант выбора
                if (el.querySelector('textarea, select, input:not([type="radio"]):not([type="checkbox"])')) {
                    return true;
                }
                const tag = el.tagName.toLowerCase();
                if (tag === 'label') {
                    const forId = el.getAttribute('for');
                    if (forId) {
                        const target = document.getElementById(forId);
                        if (target) {
                            const tTag = target.tagName.toLowerCase();
                            const tType = (target.getAttribute('type') || '').toLowerCase();
                            if (tTag === 'textarea' || tTag === 'select' || (tTag === 'input' && tType !== 'radio' && tType !== 'checkbox')) {
                                return true;
                            }
                        }
                    }
                    const hasChoiceInput = Boolean(el.querySelector('input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]'));
                    if (!hasChoiceInput) {
                        const fieldBox = el.closest('[data-qa*="task"], fieldset, .bloko-form-item') || el.parentElement;
                        if (fieldBox && fieldBox.querySelector('textarea, select, input:not([type="radio"]):not([type="checkbox"])')) {
                            return true;
                        }
                    }
                }
                return false;
            }

            let grpIdx = 0;
            for (const c of targetContainers) {
                let question = '';
                const localQ = c.querySelector('[data-qa="task-question"], [class*="task-question"], legend, [data-qa*="question-title"]');
                if (localQ) question = localQ.innerText.trim();
                if (!question) {
                    const heading = root.querySelector('h1, h2, h3, h4, legend, [class*="title"], [data-qa*="title"]');
                    if (heading) question = heading.innerText.trim();
                }
                if (!question && c.previousElementSibling) {
                    question = c.previousElementSibling.innerText.trim();
                }
                if (!question) question = 'Вопрос в форме отклика';

                const optElements = Array.from(c.querySelectorAll('label, [role="checkbox"], [role="radio"], [class*="segment-wrapper"], [class*="chip"]'));
                if (optElements.length === 0) continue;

                const groupOptions = [];
                let optIdx = 0;
                let hasCheckbox = false;
                const nextGrpIdx = grpIdx + 1;
                for (const el of optElements) {
                    if (seenOptEls.has(el)) continue;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 && rect.height === 0) continue;
                    if (isTextOrFieldLabel(el)) continue;

                    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
                    if (!txt || txt.length > 100) continue;
                    seenOptEls.add(el);
                    optIdx++;
                    const optId = `__neural_opt_${nextGrpIdx}_${optIdx}`;
                    el.setAttribute('data-neural-opt-id', optId);
                    const inp = el.querySelector('input');
                    if ((inp && inp.type === 'checkbox') || el.getAttribute('role') === 'checkbox') {
                        hasCheckbox = true;
                    }
                    const isChecked = inp ? inp.checked : (el.getAttribute('aria-checked') === 'true' || el.classList.contains('checked') || el.classList.contains('active'));
                    groupOptions.push({
                        id: optId,
                        text: txt,
                        isChecked: Boolean(isChecked)
                    });
                }

                if (groupOptions.length > 0) {
                    grpIdx = nextGrpIdx;
                    groups.push({
                        groupId: `group_${grpIdx}`,
                        question: question,
                        isMulti: hasCheckbox,
                        options: groupOptions
                    });
                }
            }
            return groups;
        }""")
    except Exception as e:
        print(f"Ошибка извлечения групп выбора: {e}")
        return []

def handle_modal_choices_neural(
    page,
    modal_el,
    client,
    model_name="qwen/qwen3.5-9b",
    candidate_cfg=None,
    resume_text="",
    qa_cfg=None,
    lang="ru"
) -> bool:
    """
    100% нейросетевое распознавание и заполнение групп выбора (радиокнопки, чекбоксы, форматы, сегменты) внутри модалки:
    Полностью исключает ключевые слова и эвристики — опирается строго на Qwen3.5-9B и досье кандидата.
    """
    if not modal_el or not modal_el.is_visible() or not client:
        return False

    try:
        groups = extract_modal_choice_groups(modal_el)
        if not groups:
            return False

        from core.llm import get_candidate_profile, build_candidate_knowledge_context, load_qa_answers, build_qa_knowledge_context
        cand = candidate_cfg or get_candidate_profile()
        cand_label = (cand.get("name") or cand.get("name_en") or "соискателя").strip()
        dossier = build_candidate_knowledge_context(cand, lang=lang, resume_text=resume_text)
        qa_cfg = load_qa_answers()
        # Стабильный порядок всей базы Q&A (target_query=None) и вынос статики в system-сообщение
        # обеспечивают попадание в KV Prefix Cache между всеми вопросами анкеты/модалки.
        qa_ctx = build_qa_knowledge_context(qa_cfg, lang=lang, target_query=None, max_items=None)
        modal_sys_prompt = f"""Ты представляешь соискателя {cand_label}.

{dossier}

{qa_ctx}

ИНСТРУКЦИЯ ПО ВЫБОРУ ВАРИАНТОВ В МОДАЛКЕ ОТКЛИКА:
1. Сверь вопрос со ВСЕЙ базой проверенных ответов (Q&A) и Структурированным резюме выше.
2. Даже если вариантов два («Да»/«Нет»), выбери вариант строго по фактам Q&A и резюме (например, «Нет» при отказе от тестового задания или отсутствии опыта в конкретной системе).
3. НЕ копируй длинный текст ответа из Q&A вместо вариантов из списка! Сопоставь позицию соискателя с индексами из нумерованного списка.
4. Ответь строго валидным JSON-объектом:
{{
  "selected_indices": [0],
  "selected_options": ["точный текст выбранного варианта"]
}}"""

        any_filled = False
        for g in groups:
            if any(o.get("isChecked") for o in g.get("options", [])):
                continue

            opt_texts = [o["text"] for o in g["options"]]
            print(f"[Neural Choices] Вопрос в модалке: '{g['question'][:70]}...'")
            print(f"   Варианты: {opt_texts}")

            numbered_opts = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(opt_texts))
            user_prompt = f"""В форме отклика работодателя задан вопрос:
"{g['question']}"

Варианты ответов (выбирай строго по индексам 0..{len(opt_texts) - 1}):
{numbered_opts}"""
            resp = safe_chat_completion(
                client=client,
                model=model_name,
                messages=[
                    {"role": "system", "content": modal_sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=250,
                task_name="Нейровыбор опций модалки"
            )
            msg = resp.choices[0].message
            raw = (msg.content or "").strip()
            reasoning = getattr(msg, "reasoning_content", "") or ""
            chosen, unmatched_items = _extract_multi_options_from_llm_output(raw, reasoning, opt_texts)
            if not chosen and unmatched_items:
                for item in unmatched_items:
                    remapped = _remap_answer_to_option_with_llm(
                        client=client,
                        model_name=model_name,
                        question_text=g["question"],
                        candidate_position=item,
                        options=opt_texts,
                        is_non_ru=(lang == "en"),
                    )
                    if remapped and remapped not in chosen:
                        chosen.append(remapped)
            if chosen and not g.get("isMulti"):
                chosen = [chosen[0]]

            if chosen:
                print(f"[Neural Choices LLM] Выбрано: {chosen}")
                for c_txt in chosen:
                    matching_opt = next((o for o in g["options"] if o["text"].strip().lower() == str(c_txt).strip().lower()), None)
                    if matching_opt:
                        opt_el = (modal_el.query_selector(f'[data-neural-opt-id="{matching_opt["id"]}"]') if modal_el and hasattr(modal_el, "query_selector") else None) or page.query_selector(f'[data-neural-opt-id="{matching_opt["id"]}"]')
                        if opt_el:
                            try:
                                if opt_el.query_selector('textarea, select, input:not([type="radio"]):not([type="checkbox"])'):
                                    continue
                                inp = opt_el.query_selector('input[type="radio"], input[type="checkbox"]')
                                if inp:
                                    try:
                                        inp.check(force=True, timeout=2000)
                                    except Exception:
                                        try:
                                            inp.click(force=True, timeout=2000)
                                        except Exception:
                                            opt_el.click(timeout=3000)
                                else:
                                    opt_el.click(timeout=3000)
                                page.wait_for_timeout(300)
                                any_filled = True
                                try:
                                    auto_learn_and_save_qa_answer(
                                        client, model_name, g["question"], matching_opt["text"],
                                        candidate_cfg=cand, qa_cfg=qa_cfg, chosen_option=matching_opt["text"]
                                    )
                                except Exception:
                                    pass
                            except Exception as e_opt_click:
                                print(f"[Neural Choices] Не удалось выбрать опцию '{c_txt}': {e_opt_click}")

        return any_filled

    except Exception as e:
        print(f"[Neural Choices] Ошибка обработки опций модалки: {e}")
        error_reporter.report_failure_incident(
            platform="hh",
            source_file="search_and_apply.py",
            function_name="handle_modal_choices_neural",
            error_message=str(e),
            page=page,
        )
        return False

def resolve_modal_action_button_neural(
    page,
    modal_el=None,
    client=None,
    model_name="qwen/qwen3.5-9b",
    vision_model=None,
    excluded_button_keys=None
):
    """
    100% нейросетевой резолвер кнопки отправки/перехода (Submit / Next / Proceed / Save):
    Полностью исключает захардкоженные списки ключевых слов ('Откликнуться', 'Сохранить и продолжить', 'Отправить', 'Submit').
    
    1. Находит все видимые интерактивные кнопки внутри активного модального окна (или страницы),
       отделяя карточки/триггеры выбора резюме от кнопок действий формы по DOM-атрибутам.
    2. Если кнопка всего одна — возвращает её.
    3. Если кнопок несколько — запрашивает локальную LLM, которая семантически определяет целевую кнопку действия.
    4. Если LLM недоступна — использует первую активную submit/primary кнопку.
    Возвращает: (button_element, action_type, button_text)
    """
    scope = None
    if modal_el:
        try:
            if modal_el.is_visible():
                scope = modal_el
        except Exception:
            scope = None

    if not scope:
        modal_container = _find_visible_hh_modal(page)
        if modal_container:
            scope = modal_container

    if not scope:
        if "/vacancy_response" not in (page.url or "").lower():
            return None, "none", ""
        scope = page

    try:
        btn_payload = scope.evaluate("""(container) => {
            let root = container;
            if (root && typeof root.closest === 'function') {
                const outer = root.closest('[role="dialog"], [data-qa="modal-container"], [class*="magritte-modal-container"], .bloko-modal');
                if (outer) {
                    const ost = window.getComputedStyle(outer);
                    const or = outer.getBoundingClientRect();
                    if (ost.display !== 'none' && ost.visibility !== 'hidden' && or.width > 0 && or.height > 0) {
                        root = outer;
                    }
                }
            }
            if (!root || typeof root.querySelectorAll !== 'function') {
                root = document.querySelector(
                    '[data-qa="modal-container"], [data-qa="vacancy-response-popup"], ' +
                    '[class*="magritte-modal-container"], [class*="magritte-modal"], ' +
                    '.bloko-modal, [role="dialog"], form#RESPONSE_MODAL_FORM_ID, ' +
                    'form[data-qa*="vacancy-response"], [data-qa*="vacancy-response"], main, [role="main"]'
                ) || document;
            }

            // Собираем семантический контекст формы (заполнены ли вопросы/письмо)
            let filledQuestions = 0;
            let emptyQuestions = 0;
            let hasCoverLetter = false;
            const fields = Array.from(root.querySelectorAll('textarea, input[type="text"], input[type="number"], select'));
            for (const f of fields) {
                const st = window.getComputedStyle(f);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                const rc = f.getBoundingClientRect();
                if (rc.width === 0 && rc.height === 0) continue;
                const qa = (f.getAttribute('data-qa') || '').toLowerCase();
                const nm = (f.getAttribute('name') || '').toLowerCase();
                const val = (f.value || '').trim();
                if (qa.includes('letter') || nm.includes('letter')) {
                    if (val.length >= 20) hasCoverLetter = true;
                    continue;
                }
                if (val.length > 0) filledQuestions++;
                else emptyQuestions++;
            }
            const checkedRadios = Array.from(root.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked')).filter(r => {
                const nm = (r.getAttribute('name') || '').toLowerCase();
                return !nm.includes('resume');
            });
            filledQuestions += checkedRadios.length;

            let btns = Array.from(root.querySelectorAll('button, input[type="submit"], [role="button"], a.magritte-button, a[class*="button"]'));
            if (root !== document && !btns.some(b => (b.getAttribute('type') || '').toLowerCase() === 'submit')) {
                const extraSubmits = Array.from(document.querySelectorAll(
                    'button[type="submit"][data-qa*="vacancy-response"], button[form="RESPONSE_MODAL_FORM_ID"], input[type="submit"][form="RESPONSE_MODAL_FORM_ID"]'
                ));
                for (const eb of extraSubmits) {
                    if (!btns.includes(eb)) btns.push(eb);
                }
            }
            if (btns.length === 0 && root !== document) {
                btns = Array.from(document.querySelectorAll('button, input[type="submit"], [role="button"], a.magritte-button, a[class*="button"]'));
            }
            const candidates = [];
            let idx = 0;
            for (const b of btns) {
                if (b.closest('header, nav, form[action*="/search/vacancy"], [data-qa*="search"]')) continue;
                const style = window.getComputedStyle(b);
                if (style.display === 'none' || style.visibility === 'hidden' || (style.opacity === '0' && !b.disabled)) continue;
                const rect = b.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) continue;
                if (rect.left < -500 || rect.right < 0) continue;

                let txt = (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ');
                if (!txt) {
                    const inner = b.querySelector('span, div');
                    if (inner) txt = (inner.innerText || '').trim().replace(/\\s+/g, ' ');
                }
                if (!txt && (b.getAttribute('type') || '').toLowerCase() === 'submit') {
                    txt = 'Submit';
                }
                if (!txt) continue;

                const tag = b.tagName.toLowerCase();
                const role = (b.getAttribute('role') || '').toLowerCase();
                const typeAttr = (b.getAttribute('type') || '').toLowerCase();
                const qaAttr = b.getAttribute('data-qa') || '';
                const qaLow = qaAttr.toLowerCase();
                const isResumeSelector = Boolean(
                    b.querySelector('[data-qa="resume-title"], [data-qa*="resume-item"], [data-qa*="applicant-resume"]') ||
                    qaLow.includes('resume') ||
                    b.closest('[data-qa*="resume-select"], [data-qa*="resume-list"]') ||
                    role === 'combobox' ||
                    b.getAttribute('aria-haspopup') !== null ||
                    b.getAttribute('aria-expanded') !== null
                );
                const isUtilityNonSubmit = Boolean(
                    qaLow === 'generate-cover-letter' ||
                    qaLow === 'response-popup-close' ||
                    qaLow.includes('modal-close') ||
                    qaLow.includes('popup-close')
                );

                idx++;
                const bid = `__modal_act_btn_${idx}`;
                b.setAttribute('data-neural-btn-id', bid);
                candidates.push({
                    id: bid,
                    tag: tag,
                    role: role,
                    text: txt,
                    type: typeAttr || (tag === 'button' ? 'button' : tag),
                    qa: qaAttr,
                    is_resume_selector: isResumeSelector,
                    is_utility_non_submit: isUtilityNonSubmit,
                    disabled: Boolean(b.disabled || b.getAttribute('aria-disabled') === 'true')
                });
            }
            return {
                candidates,
                form_context: {
                    filled_questions: filledQuestions,
                    empty_questions: emptyQuestions,
                    has_cover_letter: hasCoverLetter
                }
            };
        }""")

        candidate_btns = btn_payload.get("candidates", []) if isinstance(btn_payload, dict) else []
        form_context = btn_payload.get("form_context", {}) if isinstance(btn_payload, dict) else {}
        active_btns = [b for b in candidate_btns if not b.get("disabled")]
        if not active_btns:
            return None, "none", ""

        non_resume_btns = [b for b in active_btns if not b.get("is_resume_selector")]
        if non_resume_btns:
            active_btns = non_resume_btns

        non_utility_btns = [b for b in active_btns if not b.get("is_utility_non_submit")]
        if non_utility_btns:
            active_btns = non_utility_btns

        if excluded_button_keys:
            non_excluded = [
                b for b in active_btns
                if (b.get("qa", ""), b.get("text", "")) not in excluded_button_keys
            ]
            if non_excluded:
                active_btns = non_excluded

        if len(active_btns) == 1:
            b = active_btns[0]
            if b.get("is_utility_non_submit"):
                return None, "none", ""
            elem = page.query_selector(f'[data-neural-btn-id="{b["id"]}"]')
            return elem, "submit", b["text"]

        llm_btns = [
            {
                "id": b["id"],
                "tag": b.get("tag", ""),
                "type": b.get("type", ""),
                "qa": b.get("qa", ""),
                "text": b["text"],
            }
            for b in active_btns
        ]
        valid_ids = {b["id"] for b in active_btns}

        if client:
            try:
                b_prompt = f"""You are an expert AI job application agent.
Current form state:
- Answered questionnaire/form fields: {form_context.get("filled_questions", 0)}
- Unanswered visible fields: {form_context.get("empty_questions", 0)}
- Cover letter filled: {form_context.get("has_cover_letter", False)}

Here are visible candidate action buttons from an active modal dialog / application step on a job portal:
{json.dumps(llm_btns, ensure_ascii=False, indent=2)}

Which button is the primary SUBMIT / SAVE / PROCEED action to advance or complete the application?
Important:
- Prefer the real form submission `<button>` (especially `type="submit"` or primary submit `data-qa` attribute).
- NEVER select a close/cancel button (`close`), an AI cover-letter generator button (`generate-cover-letter`), or any non-submit card/dropdown.
- If questionnaire/form fields are already answered (filled_questions > 0) or a cover letter is filled, choose the primary button that submits the application WITH the answers/letter, NOT a secondary option that skips/discards the test or answers.
- Only choose a "skip test / apply without test" button if answered fields are 0 and there is no regular submit button to complete the application.
Respond strictly with valid JSON:
{{
  "button_id": "<exact id of the submit or next button>",
  "button_text": "<exact visible text>",
  "action_type": "submit" | "next_step"
}}"""
                resp = safe_chat_completion(
                    client=client,
                    model=model_name,
                    messages=[{"role": "user", "content": b_prompt}],
                    temperature=0.1,
                    max_tokens=200,
                    task_name="Нейровыбор кнопки действия"
                )
                b_raw = (resp.choices[0].message.content or "").strip()
                bm = re.search(r'\{.*\}', b_raw, re.DOTALL)
                if bm:
                    b_info = json.loads(bm.group(0))
                    t_id = b_info.get("button_id")
                    if t_id and t_id in valid_ids:
                        elem = page.query_selector(f'[data-neural-btn-id="{t_id}"]')
                        if elem and elem.is_visible():
                            b_txt = b_info.get("button_text") or elem.inner_text().strip()
                            act = b_info.get("action_type") or "submit"
                            print(f"[NeuralButton LLM] Выбрана целевая кнопка: '{b_txt}' ({act}, id={t_id})")
                            return elem, act, b_txt
            except Exception as e_bllm:
                print(f"[NeuralButton] Ошибка выбора кнопки через LLM: {e_bllm}")

        submit_candidates = [b for b in active_btns if b.get("type") == "submit"]
        fb_btn = submit_candidates[0] if submit_candidates else active_btns[-1]
        elem = page.query_selector(f'[data-neural-btn-id="{fb_btn["id"]}"]')
        return elem, "submit", fb_btn["text"]

    except Exception as e:
        print(f"Ошибка резолвера кнопки модалки: {e}")
        return None, "none", ""

def insert_and_submit_cover_letter(page, letter):
    """
    Находит и заполняет поле сопроводительного письма (раскрывает аккордеон/кнопку если нужно)
    и, если это отдельная модалка/форма письма (например post-apply), отправляет его.
    Возвращает True, если письмо было успешно вставлено (или уже вставлено/отправлено).
    """
    try:
        toggle_selectors = [
            '[data-qa="add-cover-letter"]',
            '[data-qa="vacancy-response-letter-toggle"]',
            '[data-qa="vacancy-response-popup-letter-toggle"]',
            '[data-qa*="letter-toggle"]',
            'button:has-text("Написать сопроводительное")',
            'button:has-text("Добавить сопроводительное")',
            'button:has-text("Сопроводительное письмо")',
            'a:has-text("Написать сопроводительное")',
            'a:has-text("Добавить сопроводительное")',
            'a:has-text("Сопроводительное письмо")',
            'text="Написать сопроводительное"',
            'text="Добавить сопроводительное"'
        ]
        for sel in toggle_selectors:
            toggle = page.query_selector(sel)
            if toggle and toggle.is_visible():
                try:
                    toggle.scroll_into_view_if_needed()
                    toggle.click()
                    page.wait_for_timeout(600)
                    break
                except Exception:
                    pass

        textarea_selectors = [
            '[data-qa="vacancy-response-popup-form-letter-input"]',
            'textarea[data-qa*="letter"]',
            'textarea[name*="letter"]',
            'textarea[name*="message"]',
            'textarea[placeholder*="сопроводительн" i]',
            '.bloko-modal textarea',
            '[data-qa="modal-container"] textarea',
            '[class*="magritte-modal"] textarea',
            'textarea'
        ]
        textarea = None
        for sel in textarea_selectors:
            t = page.query_selector(sel)
            if t and t.is_visible():
                qa_attr = (t.get_attribute("data-qa") or "").lower()
                name_attr = (t.get_attribute("name") or "").lower()
                if "question" in qa_attr or "question" in name_attr or "task" in name_attr:
                    continue
                textarea = t
                break

        if textarea and textarea.is_visible():
            val = textarea.input_value()
            if not val or len(val) < 20:
                print(f"Заполняем поле сопроводительного письма ({len(letter)} симв.)...")
                textarea.fill(letter)
                textarea.evaluate("""(el, val) => {
                    el.value = val;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""", letter)
                page.wait_for_timeout(400)

            if len(textarea.input_value()) >= 20:
                print(f"Сопроводительное письмо успешно добавлено в форму ({len(letter)} симв.)")
                send_letter_btn = (
                    page.query_selector('[data-qa="vacancy-response-popup-form-letter-submit"]') or
                    page.query_selector('button:has-text("Отправить сопроводительное")') or
                    page.query_selector('.bloko-modal button:has-text("Отправить")') or
                    page.query_selector('[data-qa="modal-container"] button:has-text("Отправить")') or
                    page.query_selector('button:has-text("Отправить письмо")')
                )
                if send_letter_btn and send_letter_btn.is_visible():
                    try:
                        print("Нажимаем кнопку отправки сопроводительного письма...")
                        send_letter_btn.click()
                        wait_for_page_stability(page, timeout_ms=3000)
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass
                return True
    except Exception as e:
        print(f"Ошибка при заполнении/отправке сопроводительного письма: {e}")
    return False

def _is_broken_xml_or_empty_page(page) -> tuple[bool, str]:
    """Проверяет, не отдал ли сервер пустой XML (<doc/>) или пустую сломанную страницу отклика."""
    try:
        info = page.evaluate("""() => {
            const ctype = (document.contentType || '').toLowerCase();
            const rootTag = (document.documentElement && document.documentElement.tagName || '').toLowerCase();
            if (rootTag === 'doc' || (ctype.includes('xml') && !ctype.includes('xhtml'))) {
                return { broken: true, reason: `Сервер вернул XML-документ <${rootTag || 'xml'}/>` };
            }
            if (!document.body) {
                return { broken: true, reason: 'Отсутствует body документа' };
            }
            const href = (window.location.href || '').toLowerCase();
            const textLen = (document.body.innerText || '').trim().length;
            const interactive = document.querySelectorAll('button, input, textarea, select, a, [role="button"]').length;
            if (href.includes('/vacancy_response') && interactive === 0 && textLen < 20) {
                return { broken: true, reason: 'Пустая страница /vacancy_response без элементов формы' };
            }
            return { broken: false, reason: '' };
        }""")
        if isinstance(info, dict) and info.get("broken"):
            return True, str(info.get("reason") or "Сломанный ответ сервера")
    except Exception:
        pass
    return False, ""


def _handle_hh_external_tab(
    ext_tab,
    *,
    candidate_cfg,
    letter: str,
    pdf_path: str,
    qa_cfg: dict,
    vacancy_title: str,
    company: str,
    playwright_instance=None,
    outcome_meta=None,
    defer_external_fn=None,
):
    """Обрабатывает или откладывает в multichannel_queue открытую внешнюю вкладку HH."""
    ext_tab.wait_for_load_state("domcontentloaded")
    ext_url = (ext_tab.url or "").strip()
    if defer_external_fn is not None and ext_url and ext_url != "about:blank":
        try:
            if not ext_tab.is_closed():
                ext_tab.close()
        except Exception:
            pass
        ok_def, def_reason = defer_external_fn(ext_url)
        if isinstance(outcome_meta, dict):
            outcome_meta["status"] = "routed_to_contacts" if ok_def else "failed"
            outcome_meta["final_url"] = ext_url
        return ok_def, def_reason

    ext_tab.bring_to_front()
    ok, ext_reason = apply_to_external_site(
        ext_tab,
        candidate_cfg or {},
        letter,
        pdf_path,
        qa_cfg,
        vacancy_title=vacancy_title,
        company=company,
        playwright_instance=playwright_instance,
        outcome_meta=outcome_meta,
    )
    is_dry = load_config().get("dry_run", False)
    if not is_dry:
        try:
            if not ext_tab.is_closed():
                ext_tab.close()
        except Exception:
            pass
    else:
        print(f"[DRY RUN] Вкладка внешнего отклика сохранена открытой: {ext_tab.url}")
        try:
            ext_tab.bring_to_front()
        except Exception:
            pass
    return ok, ext_reason


def apply_with_letter_in_modal(
    page,
    letter,
    llm_client,
    model_name,
    resume_text,
    qa_cfg,
    apply_btn=None,
    candidate_cfg=None,
    vacancy_title="",
    company="",
    playwright_instance=None,
    lang="ru",
    target_resume_title="",
    vision_model=None,
    outcome_meta=None,
    defer_external_fn=None,
):
    """
    Отправляет отклик на HH.ru:
    - Выбирает подходящее резюме в модальном окне по заголовку из config.json['resume_titles'].
    - Корректно подтверждает согласие на вакансию другого региона и гарантированно отправляет сопроводительное письмо.
    - Заполняет сопроводительное письмо (до клика, в форме отклика или в post-apply баннере).
    - Прикрепляет PDF-резюме соответствующего языка.
    - Заполняет опросник / тесты работодателя (text, number, radio, select).
    - Поддерживает многошаговые опросники (шаг 1 -> шаг 2 -> подтверждение).
    - Отслеживает переход на сторонний сайт / открытие новой вкладки.
    - Проверяет и решает капчу (в т.ч. ввод двух слов с картинки).
    - ПОЛНОСТЬЮ ИСКЛЮЧАЕТ ключевые слова: подтверждение отправки проводит мультимодальная нейросеть.
    - Возвращает (success: bool, reason: str).
    """
    try:
        if page.is_closed():
            return False, "Вкладка вакансии была закрыта"

        if not vision_model:
            from ats.captcha_solver import resolve_vision_model
            vision_model = resolve_vision_model(client=llm_client, cfg_model=load_config().get("vision_model", ""))

        initial_vacancy_url = page.url or ""
        recovered_from_broken_page = False
        letter_inserted = False
        submit_clicked_at_least_once = False
        apply_clicked = False
        last_audit_has_validation_errors = False
        last_audit_has_captcha = False

        def check_submission_with_neural_proof(context_label: str = "") -> tuple[bool, str]:
            """
            Единая нейросетевая проверка факта отправки отклика (без ключевых слов):
            1. Проверяет наличие капчи (в т.ч. ввод двух слов с картинки).
            2. Вызывает audit_submission_visual_proof.
            3. Если обнаружена капча — запускает решение и перепроверяет.
            4. Возвращает (is_confirmed: bool, reason_or_proof: str).
            """
            nonlocal letter_inserted, submit_clicked_at_least_once, apply_clicked, last_audit_has_validation_errors, last_audit_has_captcha
            last_audit_has_validation_errors = False
            last_audit_has_captcha = False
            has_cap, cap_desc = is_any_captcha_on_page(page)
            if has_cap:
                print(f"[Нейропроверка] На странице обнаружена капча ({cap_desc}) [{context_label}]...")
                if not check_and_solve_captcha(page, f"Капча во время отклика ({context_label})", client=llm_client, vision_model=vision_model):
                    last_audit_has_captcha = True
                    return False, f"Капча не решена пользователем ({cap_desc})"
                page.wait_for_timeout(2000)

            page.wait_for_timeout(500)
            dismiss_hh_promo_or_survey_modal(page, llm_client=llm_client, model_name=model_name)
            print(f"[Нейропроверка] Проверка статуса экрана через {vision_model} ({context_label})...")
            update_stream(action=f"Нейропроверка экрана ({context_label})", page=page)
            audit_res = audit_submission_visual_proof(
                page=page,
                client=llm_client,
                vision_model=vision_model,
                text_model=model_name
            )

            if audit_res.is_captcha:
                print(f"[Нейропроверка] Нейросеть обнаружила капчу ({audit_res.captcha_type}): {audit_res.audit_reason}")
                if not check_and_solve_captcha(page, "Нейросеть зафиксировала капчу на экране", client=llm_client, vision_model=vision_model):
                    last_audit_has_captcha = True
                    return False, f"Капча на экране не решена: {audit_res.audit_reason}"
                page.wait_for_timeout(2000)
                update_stream(action=f"Повторная нейропроверка экрана ({context_label})", page=page)
                audit_res = audit_submission_visual_proof(page=page, client=llm_client, vision_model=vision_model, text_model=model_name)

            last_audit_has_validation_errors = bool(getattr(audit_res, "has_validation_errors", False))
            last_audit_has_captcha = bool(getattr(audit_res, "is_captcha", False))

            is_confirmed_res = bool(getattr(audit_res, "is_confirmed", False))
            is_already_res = bool(getattr(audit_res, "is_already_applied", False))
            if is_confirmed_res or is_already_res:
                proof_clean = (getattr(audit_res, "proof_quote", "") or "").strip()
                if not proof_clean or proof_clean.lower() == "none":
                    proof_clean = (getattr(audit_res, "audit_reason", "") or "")[:60]
                if is_already_res and not is_confirmed_res and not (submit_clicked_at_least_once or apply_clicked):
                    if isinstance(outcome_meta, dict):
                        outcome_meta["status"] = "already_applied"
                    print(f"[Нейропроверка] Отклик уже был отправлен ранее: '{proof_clean}'")
                    return True, f"Вы уже откликались на эту вакансию ранее: {proof_clean}"
                proof_label = proof_clean if proof_clean.startswith("Подтверждено нейросетью:") else f"Подтверждено нейросетью: {proof_clean}"
                if not letter_inserted:
                    letter_inserted = insert_and_submit_cover_letter(page, letter)
                return True, proof_label

            return False, f"Отклонено нейросетью: {audit_res.audit_reason}"

        if not check_and_solve_captcha(page, "Перед началом отклика", client=llm_client, vision_model=vision_model):
            return False, "Капча на странице не была решена"

        if not apply_btn or not apply_btn.is_visible():
            apply_btn = page.query_selector('[data-qa="vacancy-response-link-top"]') or \
                        page.query_selector('button:has-text("Откликнуться")') or \
                        page.query_selector('a:has-text("Откликнуться")') or \
                        page.query_selector('[data-qa="vacancy-response-submit-popup"]') or \
                        page.query_selector('button:has-text("Отправить отклик")')

        if not apply_btn:
            print("Кнопка 'Откликнуться' не найдена.")
            return False, "Кнопка 'Откликнуться' не найдена"

        before_pages = set(page.context.pages)
        try:
            apply_btn.scroll_into_view_if_needed()
        except Exception:
            pass
        apply_btn.click()
        apply_clicked = True
        _wait_for_hh_apply_outcome(page, before_pages, timeout_ms=5500)
        update_stream(action="Открытие формы отклика...", page=page)

        applied_badge = (
            page.query_selector('text="Вы откликнулись"') or \
            page.query_selector('[data-qa="vacancy-response-link-top-again"]') or \
            page.query_selector('[data-qa="vacancy-response-already-applied"]') or \
            page.query_selector('button:has-text("Отклик другим резюме")') or \
            page.query_selector('a:has-text("Отклик другим резюме")')
        )
        if applied_badge and applied_badge.is_visible():
            print("[Фиксация события] Зафиксирован потенциальный 1-клик отклик. Отправлено на подтверждение нейросети...")
            update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)
            is_ok_1click, reason_1click = check_submission_with_neural_proof("1-клик отклик на странице вакансии")
            if is_ok_1click:
                insert_and_submit_cover_letter(page, letter)
                update_stream(action=f"Отклик подтвержден нейросетью: {reason_1click}", page=page)
                return True, reason_1click

        new_pages = [p for p in page.context.pages if p not in before_pages and not p.is_closed()]
        if new_pages:
            ext_tab = new_pages[-1]
            ext_tab.wait_for_load_state("domcontentloaded")
            if "hh.ru" not in ext_tab.url.lower():
                print(f"Клик 'Откликнуться' открыл сайт работодателя: {ext_tab.url}")
                from core.llm import get_candidate_cv_path
                pdf_path = get_candidate_cv_path(lang)
                return _handle_hh_external_tab(
                    ext_tab,
                    candidate_cfg=candidate_cfg,
                    letter=letter,
                    pdf_path=pdf_path,
                    qa_cfg=qa_cfg,
                    vacancy_title=vacancy_title,
                    company=company,
                    playwright_instance=playwright_instance,
                    outcome_meta=outcome_meta,
                    defer_external_fn=defer_external_fn,
                )
            else:
                page = ext_tab

        if not check_and_solve_captcha(page, "После нажатия 'Откликнуться'", client=llm_client, vision_model=vision_model):
            return False, "Капча в модальном окне не была решена"

        if handle_relocation_warning(page):
            page.wait_for_timeout(1500)
            update_stream(action="Подтверждено согласие на другой регион", page=page)
            has_active_modal = _find_visible_hh_modal(page)
            if not has_active_modal:
                print("[Фиксация события] Согласие на регион подтверждено, модалка закрыта. Отправлено на подтверждение нейросети...")
                update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)
                is_ok_reg, reason_reg = check_submission_with_neural_proof("после согласия на регион")
                if is_ok_reg:
                    insert_and_submit_cover_letter(page, letter)
                    return True, reason_reg

        retried_closed_modal = False
        excluded_button_keys = set()

        for step in range(1, 5):
            if page.is_closed():
                return False, "Вкладка отклика была закрыта"

            has_cap_step, cap_step_desc = is_any_captcha_on_page(page)
            if has_cap_step:
                print(f"[Шаг {step}] На странице активна капча ({cap_step_desc}). Требуется решение перед обработкой...")
                if not check_and_solve_captcha(page, f"Капча на шаге {step}"):
                    return False, f"Капча не решена на шаге {step}: {cap_step_desc}"
                page.wait_for_timeout(1000)

            dismiss_hh_promo_or_survey_modal(page, llm_client=llm_client, model_name=model_name)
            modal = _find_visible_hh_modal(page)
            is_full_page_response = "/vacancy_response" in (page.url or "").lower()
            if not modal and not is_full_page_response:
                if submit_clicked_at_least_once:
                    page.wait_for_timeout(1000)
                    print("[Фиксация события] Модальное окно закрылось после отправки. Отправлено на подтверждение нейросети...")
                    update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)
                    is_ok_closed, reason_closed = check_submission_with_neural_proof(f"закрытие модалки шаг {step}")
                    if is_ok_closed:
                        return True, reason_closed

                    print(f"[Нейропроверка] Отклик не подтвержден нейросетью: {reason_closed}")
                    if not retried_closed_modal and "hh.ru/vacancy/" in initial_vacancy_url.lower():
                        retried_closed_modal = True
                        print(f"[Восстановление HH] Переоткрываем страницу вакансии для повторного визуального поиска подтверждения: {initial_vacancy_url}")
                        try:
                            page.goto(initial_vacancy_url, wait_until="domcontentloaded", timeout=20000)
                            wait_for_page_stability(page, timeout_ms=4000)
                            page.wait_for_timeout(1000)
                        except Exception as e_reopen:
                            print(f"[Восстановление HH] Ошибка повторной загрузки вакансии: {e_reopen}")

                        is_ok_reload, reason_reload = check_submission_with_neural_proof("визуальная проверка после переоткрытия вакансии")
                        if is_ok_reload:
                            return True, reason_reload

                        is_avail_after, vac_stat_after, vac_reason_after, retry_apply_btn = inspect_hh_vacancy_status(page)
                        if vac_stat_after in ("Уже откликнулись", "Приглашение"):
                            if not (submit_clicked_at_least_once or apply_clicked) and isinstance(outcome_meta, dict):
                                outcome_meta["status"] = "already_applied"
                            print(f"[Восстановление HH] На странице вакансии подтверждён откликнутый статус: {vac_reason_after}")
                            return True, f"Отклик зафиксирован после перезагрузки ({vac_reason_after})"
                        if is_avail_after and retry_apply_btn:
                            submit_clicked_at_least_once = False
                            print("[Восстановление HH] На свежей странице отклик не найден — повторно открываем модалку...")
                            try:
                                retry_apply_btn.scroll_into_view_if_needed()
                            except Exception:
                                pass
                            reopen_pages = set(page.context.pages)
                            retry_apply_btn.click()
                            _wait_for_hh_apply_outcome(page, reopen_pages, timeout_ms=5500)
                            if not check_and_solve_captcha(page, "При повторном открытии модалки", client=llm_client, vision_model=vision_model):
                                return False, "Капча не решена при повторном открытии формы"
                            handle_relocation_warning(page)
                            continue
                    else:
                        is_avail_after, vac_stat_after, vac_reason_after, _ = inspect_hh_vacancy_status(page)
                        if vac_stat_after in ("Уже откликнулись", "Приглашение"):
                            if not (submit_clicked_at_least_once or apply_clicked) and isinstance(outcome_meta, dict):
                                outcome_meta["status"] = "already_applied"
                            return True, f"Отклик зафиксирован ({vac_reason_after})"

                    error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_code="modal_closed_without_confirmation",
                        error_message=f"Модалка закрылась после отправки, но отклик не подтверждён даже после переоткрытия вакансии: {reason_closed}",
                        url=initial_vacancy_url,
                        page=page,
                        extra={"step": step, "vacancy_title": vacancy_title, "vac_stat": vac_stat_after},
                    )
                    return False, f"Отклик не подтвержден нейросетью: {reason_closed}"
                else:
                    print("[Фиксация события] Модальное окно не появилось. Отправлено на подтверждение нейросети...")
                    update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)
                    is_ok_badge, reason_badge = check_submission_with_neural_proof(f"проверка без модалки шаг {step}")
                    if is_ok_badge:
                        return True, reason_badge

                    if step < 4 and (_find_visible_hh_modal(page) or "/vacancy_response" in (page.url or "").lower()):
                        print("[Восстановление HH] Модальное окно отклика открылось с задержкой — переходим к обработке формы...")
                        continue

                    error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_code="modal_not_opened",
                        error_message=f"Модальное окно не открылось и 1-клик отклик не подтверждён: {reason_badge}",
                        url=initial_vacancy_url,
                        page=page,
                        extra={"step": step, "vacancy_title": vacancy_title},
                    )
                    return False, f"Форма отклика не открылась и не подтверждена: {reason_badge}"

            print(f"[Шаг {step}] Обработка формы отклика / опросника...")

            ext_modal_btn = page.query_selector(
                '[data-qa="vacancy-response-popup-form-link-employer"], '
                '.bloko-modal a:has-text("Перейти"), '
                '.bloko-modal button:has-text("Перейти"), '
                '.bloko-modal a[href*="http"]'
            )
            if ext_modal_btn and ext_modal_btn.is_visible():
                print("В модальном окне HH обнаружен переход на сторонний сайт компании...")
                before_pages = set(page.context.pages)
                ext_modal_btn.click()
                page.wait_for_timeout(2500)
                new_pages = [p for p in page.context.pages if p not in before_pages and not p.is_closed()]
                if new_pages:
                    ext_tab = new_pages[-1]
                    from core.llm import get_candidate_cv_path
                    pdf_path = get_candidate_cv_path(lang)
                    return _handle_hh_external_tab(
                        ext_tab,
                        candidate_cfg=candidate_cfg,
                        letter=letter,
                        pdf_path=pdf_path,
                        qa_cfg=qa_cfg,
                        vacancy_title=vacancy_title,
                        company=company,
                        playwright_instance=playwright_instance,
                        outcome_meta=outcome_meta,
                        defer_external_fn=defer_external_fn,
                    )

            select_resume_in_modal(page, target_resume_title, llm_client=llm_client, model_name=model_name)
            update_stream(action=f"Выбрано резюме: {target_resume_title}", page=page)

            if not letter_inserted:
                if insert_and_submit_cover_letter(page, letter):
                    letter_inserted = True
                    update_stream(action="Сопроводительное письмо добавлено", page=page)

            attach_resume_file(page, lang=lang)

            handle_employer_questions(page, llm_client, model_name, resume_text, qa_cfg, lang=lang)
            update_stream(action="Опросник работодателя заполнен", page=page)

            modal = _find_visible_hh_modal(page)
            modal_choices_filled = False
            if modal:
                if handle_modal_choices_neural(page, modal, llm_client, model_name, candidate_cfg, resume_text, qa_cfg, lang=lang):
                    modal_choices_filled = True
                    page.wait_for_timeout(500)
                    update_stream(action="Параметры анкеты заполнены нейросетью", page=page)

            submit_btn, action_type, btn_txt = resolve_modal_action_button_neural(
                page=page,
                modal_el=modal,
                client=llm_client,
                model_name=model_name,
                vision_model=vision_model,
                excluded_button_keys=excluded_button_keys,
            )

            if modal_choices_filled:
                detect_and_heal_form_errors(page, llm_client, model_name, resume_text, qa_cfg, lang=lang)

            if submit_btn and submit_btn.is_visible() and not submit_btn.is_disabled():
                has_cap_btn, cap_btn_desc = is_any_captcha_on_page(page)
                if has_cap_btn:
                    print(f"[Форма] Перед нажатием кнопки обнаружена капча ({cap_btn_desc}). Требуется решение...")
                    if not check_and_solve_captcha(page, "Капча перед нажатием кнопки формы", client=llm_client, vision_model=vision_model):
                        return False, f"Капча не решена: {cap_btn_desc}"
                    page.wait_for_timeout(1000)

                btn_label = btn_txt or (submit_btn.inner_text() or "").strip()
                btn_qa = ""
                btn_type_attr = ""
                try:
                    btn_qa = (submit_btn.get_attribute("data-qa") or "").strip()
                    btn_type_attr = (submit_btn.get_attribute("type") or "").strip().lower()
                except Exception:
                    pass
                print(f"Нажимаем целевую кнопку формы: '{btn_label}' (тип: {action_type})...")
                try:
                    submit_btn.scroll_into_view_if_needed()
                except Exception:
                    pass
                before_submit_pages = set(page.context.pages)
                try:
                    submit_btn.click(timeout=10000)
                except Exception as e_click:
                    if dismiss_hh_promo_or_survey_modal(page, llm_client=llm_client, model_name=model_name):
                        print(f"[HH Modal] Перекрывающее окно закрыто после сбоя клика — повторяем шаг {step}...")
                        continue
                    raise e_click
                submit_clicked_at_least_once = True
                update_stream(action=f"Отправка формы: '{btn_label}'", page=page)

                wait_for_page_stability(page, timeout_ms=4000)
                for _ in range(6):
                    if page.is_closed():
                        break
                    if any(p not in before_submit_pages and not p.is_closed() for p in page.context.pages):
                        break
                    if not _find_visible_hh_modal(page) or "/vacancy_response" in (page.url or "").lower():
                        break
                    page.wait_for_timeout(450)

                if not check_and_solve_captcha(page, "После отправки отклика", client=llm_client, vision_model=vision_model):
                    return False, "Капча после отправки не была решена"

                handle_relocation_warning(page)

                is_broken, broken_reason = _is_broken_xml_or_empty_page(page)
                if is_broken:
                    print(f"[Восстановление HH] После отправки обнаружен сбой ответа сервера: {broken_reason}")
                    if not recovered_from_broken_page and "hh.ru/vacancy/" in initial_vacancy_url.lower():
                        recovered_from_broken_page = True
                        print(f"[Восстановление HH] Возвращаемся на страницу вакансии: {initial_vacancy_url}")
                        try:
                            page.goto(initial_vacancy_url, wait_until="domcontentloaded", timeout=20000)
                            wait_for_page_stability(page, timeout_ms=4000)
                            page.wait_for_timeout(1000)
                        except Exception as e_nav:
                            return False, f"Ошибка возврата на вакансию после '{broken_reason}': {e_nav}"

                        is_avail_rec, vac_stat_rec, vac_reason_rec, new_apply_btn = inspect_hh_vacancy_status(page)
                        if vac_stat_rec in ("Уже откликнулись", "Приглашение"):
                            is_ok_rec, reason_rec = check_submission_with_neural_proof("проверка статуса после восстановления страницы")
                            if is_ok_rec:
                                return True, reason_rec
                            return True, f"Отклик зафиксирован после перезагрузки ({vac_reason_rec})"
                        if is_avail_rec and new_apply_btn:
                            print("[Восстановление HH] Повторно открываем форму отклика на чистой странице...")
                            try:
                                new_apply_btn.scroll_into_view_if_needed()
                            except Exception:
                                pass
                            reopen_xml_pages = set(page.context.pages)
                            new_apply_btn.click()
                            _wait_for_hh_apply_outcome(page, reopen_xml_pages, timeout_ms=5500)
                            if not check_and_solve_captcha(page, "После повторного открытия формы", client=llm_client, vision_model=vision_model):
                                return False, "Капча не решена после восстановления формы"
                            handle_relocation_warning(page)
                            continue
                        return False, f"После сбоя '{broken_reason}' форма недоступна: {vac_reason_rec}"
                    error_reporter.report_failure_incident(
                        platform="hh",
                        source_file="search_and_apply.py",
                        function_name="apply_with_letter_in_modal",
                        error_code="broken_xml_doc_response",
                        error_message=f"Сервер HH вернул некорректный ответ: {broken_reason}",
                        url=initial_vacancy_url,
                        page=page,
                        extra={"vacancy_title": vacancy_title, "company": company},
                    )
                    return False, f"Сервер HH вернул некорректный ответ: {broken_reason}"

                print("[Фиксация отклика] Зафиксировано нажатие кнопки отправки формы. Отправлено на подтверждение нейросети...")
                update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)

                modal_still_open = bool(_find_visible_hh_modal(page))
                max_checks = 2 if modal_still_open else 4
                for check_attempt in range(1, max_checks):
                    if check_attempt > 1:
                        page.wait_for_timeout(1000)
                    try:
                        is_ok, reason = check_submission_with_neural_proof(f"после клика кнопки формы (попытка {check_attempt})")
                        if is_ok:
                            update_stream(action=f"Отклик подтвержден: {reason}", page=page)
                            return True, reason
                        if not is_ok and last_audit_has_captcha:
                            print(f"[Отклик остановлен] Капча на странице не была решена: {reason}")
                            return False, reason

                        if last_audit_has_validation_errors:
                            has_cap_err, _ = is_any_captcha_on_page(page)
                            if has_cap_err:
                                print("[Нейропроверка] На странице капча — повторный клик отправки заблокирован.")
                                if not check_and_solve_captcha(page, "Капча при ошибке валидации", client=llm_client, vision_model=vision_model):
                                    return False, "Капча не решена"
                            else:
                                print(f"[Self-Healing] Нейросеть зафиксировала ошибки валидации: {reason}")
                                if detect_and_heal_form_errors(page, llm_client, model_name, resume_text, qa_cfg, lang=lang):
                                    page.wait_for_timeout(500)
                                    if submit_btn and submit_btn.is_visible() and not submit_btn.is_disabled():
                                        print("[Self-Healing] Повторно кликаем кнопку отправки после устранения ошибок...")
                                        try:
                                            submit_btn.scroll_into_view_if_needed()
                                        except Exception:
                                            pass
                                        submit_btn.click()
                                        page.wait_for_timeout(1500)
                                        continue
                        if _find_visible_hh_modal(page):
                            if btn_type_attr != "submit":
                                excluded_button_keys.add((btn_qa, btn_label))
                            break
                    except Exception as e_check:
                        print(f"[Нейропроверка] Исключение при проверке отклика: {e_check}")

            else:
                modal = _find_visible_hh_modal(page)
                if modal:
                    if handle_modal_choices_neural(page, modal, llm_client, model_name, candidate_cfg, resume_text, qa_cfg, lang=lang):
                        page.wait_for_timeout(1000)
                        if step < 4:
                            continue
                    if detect_and_heal_form_errors(page, llm_client, model_name, resume_text, qa_cfg, lang=lang):
                        page.wait_for_timeout(1000)
                        if step < 4:
                            continue

                    diag_msg = modal.inner_text().replace('\n', ' ')[:150]
                    print(f"Активна модалка без распознанной кнопки: {diag_msg}")
                    if step < 4:
                        print(f"Пробуем следующий шаг формы (шаг {step + 1})...")
                        continue
                    break
                else:
                    if not is_full_page_response:
                        print("[Фиксация отклика] Модалка отсутствует и кнопка отправки не найдена. Отправлено на подтверждение нейросети...")
                        update_stream(action="Зафиксирован отклик — отправлено на подтверждение нейросети...", page=page)
                        is_ok_1click, reason_1click = check_submission_with_neural_proof("проверка экрана без модалки и submit")
                        if is_ok_1click:
                            return True, reason_1click
                        break
                    else:
                        is_broken_step, broken_step_reason = _is_broken_xml_or_empty_page(page)
                        if is_broken_step:
                            print(f"[Шаг {step}] Обнаружена сломанная страница отклика ({broken_step_reason}) — прерываем холостой цикл.")
                            error_reporter.report_failure_incident(
                                platform="hh",
                                source_file="search_and_apply.py",
                                function_name="apply_with_letter_in_modal",
                                error_code="broken_vacancy_response_step",
                                error_message=broken_step_reason,
                                url=initial_vacancy_url,
                                page=page,
                                extra={"step": step, "vacancy_title": vacancy_title},
                            )
                            return False, f"Сбой страницы отклика HH: {broken_step_reason}"
                        print(f"[Шаг {step}] На странице отклика ({page.url}) кнопка действия не найдена...")
                        if step < 4:
                            page.wait_for_timeout(1000)
                            continue
                        break

        error_reporter.report_failure_incident(
            platform="hh",
            source_file="search_and_apply.py",
            function_name="apply_with_letter_in_modal",
            error_message="Форма отклика или опросник не подтвердились нейросетью после заполнения",
            url=initial_vacancy_url,
            page=page,
            extra={"vacancy_title": vacancy_title, "company": company},
        )
        return False, "Форма отклика или опросник не подтвердились нейросетью после заполнения"

    except Exception as e:
        print(f"Ошибка при отклике: {e}")
        error_reporter.report_failure_incident(
            platform="hh",
            source_file="search_and_apply.py",
            function_name="apply_with_letter_in_modal",
            error_message=str(e),
            url=page.url if page else "",
            page=page,
            extra={"vacancy_title": vacancy_title, "company": company},
        )
        return False, f"Ошибка отклика: {str(e)[:80]}"

def clear_unread_notifications(page):
    """Сбрасывает горящие бейджи отказов в сообщениях"""
    try:
        print("Проверяем непрочитанные уведомления и отказы в меню...")
        page.goto("https://hh.ru/applicant/negotiations", wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        check_and_solve_captcha(page)
        discard_items = page.query_selector_all('[data-qa="negotiations-item-status_discard"], text="Отказ"')
        for item in discard_items[:5]:
            try:
                item.click()
                page.wait_for_timeout(500)
            except Exception:
                pass
    except Exception:
        pass

def _format_hh_boost_remaining(delta: timedelta) -> str:
    total_mins = max(1, int(round(delta.total_seconds() / 60.0)))
    hours, mins = divmod(total_mins, 60)
    if hours > 0 and mins > 0:
        return f"{hours}ч {mins}м"
    if hours > 0:
        return f"{hours}ч"
    return f"{mins}м"


def compute_next_hh_resume_boost_at(
    now: Optional[datetime] = None,
    boosted_just_now: bool = False,
    next_boost_in_minutes: Optional[int] = None,
    next_boost_time_hhmm: Optional[str] = None,
    default_interval_minutes: int = HH_RESUME_BOOST_INTERVAL_MINUTES,
    buffer_minutes: int = HH_RESUME_BOOST_BUFFER_MINUTES,
) -> datetime:
    """Вычисляет время следующего допустимого поднятия резюме на hh.ru."""
    ref_now = now or datetime.now()
    buf = max(0, int(buffer_minutes))

    if boosted_just_now:
        if next_boost_in_minutes is not None:
            try:
                mins = int(next_boost_in_minutes)
                if 60 <= mins <= 720:
                    return ref_now + timedelta(minutes=mins + buf)
            except Exception:
                pass
        return ref_now + timedelta(minutes=int(default_interval_minutes) + buf)

    if next_boost_time_hhmm:
        m = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", str(next_boost_time_hhmm))
        if m:
            hh_val, mm_val = int(m.group(1)), int(m.group(2))
            candidate = ref_now.replace(hour=hh_val, minute=mm_val, second=0, microsecond=0)
            if candidate <= ref_now:
                candidate += timedelta(days=1)
            if candidate - ref_now <= timedelta(hours=12):
                return candidate + timedelta(minutes=buf)

    if next_boost_in_minutes is not None:
        try:
            mins = int(next_boost_in_minutes)
            if 1 <= mins <= 720:
                return ref_now + timedelta(minutes=mins + buf)
        except Exception:
            pass

    return ref_now + timedelta(minutes=HH_RESUME_BOOST_FALLBACK_COOLDOWN_MINUTES)


def should_attempt_hh_resume_boost(
    state: Optional[dict] = None,
    now: Optional[datetime] = None,
    force: bool = False,
):
    """Возвращает (should_run, next_boost_dt, reason) на основе сохранённого состояния в SQLite."""
    ref_now = now or datetime.now()
    if force:
        return True, None, "принудительный запуск (--force-boost)"

    cur_state = state if state is not None else db.get_hh_resume_boost_state()
    if not cur_state or not cur_state.get("next_boost_at"):
        return True, None, "таймер поднятия ещё не задан"

    try:
        next_dt = datetime.fromisoformat(str(cur_state["next_boost_at"]).strip())
    except Exception:
        return True, None, "некорректная дата следующего поднятия в БД"

    if ref_now < next_dt:
        rem = _format_hh_boost_remaining(next_dt - ref_now)
        return False, next_dt, f"кулдаун до {next_dt.strftime('%H:%M')} (осталось {rem})"

    return True, next_dt, f"интервал истёк (было запланировано на {next_dt.strftime('%H:%M')})"


def _read_hh_home_boost_dom_state(page) -> dict:
    """Структурно (строго по data-qa) читает состояние карточек поднятия резюме на главной hh.ru."""
    try:
        return page.evaluate("""() => {
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const cs = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
            };
            const upd = document.querySelector('[data-qa="applicant-index-nba-action_update-resumes"]');
            const autoUpd = document.querySelector('[data-qa="applicant-index-nba-action_enable-resume-autoupdate"]');
            const toast = document.querySelector('[data-qa="bloko-notification"]');
            return {
                has_update_card: isVis(upd),
                has_autoupdate_card: isVis(autoUpd),
                has_toast: isVis(toast),
                toast_text: isVis(toast) ? (toast.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 180) : '',
            };
        }""")
    except Exception:
        return {
            "has_update_card": False,
            "has_autoupdate_card": False,
            "has_toast": False,
            "toast_text": "",
        }


def _click_hh_home_boost_card(page, attempt: int = 0) -> bool:
    """Нажимает карточку поднятия резюме на главной hh.ru (строго update-resumes, никогда не кликает платное автоподнятие)."""
    sel = '[data-qa="applicant-index-nba-action_update-resumes"]'
    try:
        loc = page.locator(sel).first
        if loc.count() == 0 or not loc.is_visible(timeout=2000):
            return False
        try:
            loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            pass
        if attempt == 0:
            loc.click(timeout=5000)
            return True
        return bool(page.evaluate("""(selector) => {
            const el = document.querySelector(selector);
            if (!el) return false;
            const target = el.closest('[role="button"], button, a') || el;
            target.scrollIntoView({block: 'center'});
            target.click();
            return true;
        }""", sel))
    except Exception:
        if attempt == 0:
            try:
                return bool(page.evaluate("""(selector) => {
                    const el = document.querySelector(selector);
                    if (!el) return false;
                    const target = el.closest('[role="button"], button, a') || el;
                    target.scrollIntoView({block: 'center'});
                    target.click();
                    return true;
                }""", sel))
            except Exception:
                return False
        return False


def _read_hh_profile_boost_dom_state(page) -> dict:
    """Структурно (строго по data-qa) читает список резюме и доступных кнопок поднятия на /applicant/profile/me."""
    try:
        return page.evaluate("""() => {
            const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const cs = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
            };
            const titles = Array.from(document.querySelectorAll('[data-qa="resume-title"]')).filter(isVis);
            const btns = Array.from(document.querySelectorAll('[data-qa="resume-update-button"]')).filter(isVis);
            return {
                resumes_count: titles.length,
                update_buttons_count: btns.length,
            };
        }""")
    except Exception:
        return {"resumes_count": 0, "update_buttons_count": 0}


def _boost_resumes_on_profile_page(
    get_valid_page,
    llm_client,
    model_name: str,
    vision_model: Optional[str] = None,
    now_fn=datetime.now,
    profile_url: str = HH_PROFILE_RESUMES_URL,
) -> dict:
    """Запасной путь поднятия резюме через страницу профиля (/applicant/profile/me)."""
    nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
        get_valid_page,
        profile_url,
        max_attempts=2,
        timeout_ms=45000,
        commit_fallback=True,
        wait_until="commit",
        wait_selector=HH_PROFILE_READY_SELECTOR,
        hydration_timeout_sec=15,
        label="профиль HH (поднятие резюме)",
    )
    if not nav_ok or not page:
        return {"status": "error", "reason": f"Не удалось открыть профиль HH: {nav_reason}"}

    try:
        page.wait_for_timeout(1500)
        check_and_solve_captcha(page)
        dismiss_hh_promo_or_survey_modal(page, llm_client, model_name)
    except Exception:
        pass

    dom_before = _read_hh_profile_boost_dom_state(page)
    clicked_count = 0
    touch_http_ok = False

    def _on_profile_resp(resp):
        nonlocal touch_http_ok
        try:
            u = (resp.url or "").lower()
            if resp.request.method == "POST" and resp.status in (200, 204):
                if any(p in u for p in ("/resume/batch_update", "/resumes/touch", "/resume/touch", "resume_update")):
                    touch_http_ok = True
        except Exception:
            pass

    try:
        page.on("response", _on_profile_resp)
    except Exception:
        pass

    try:
        if dom_before["update_buttons_count"] > 0:
            max_clicks = min(15, dom_before["update_buttons_count"] + 2)
            for _ in range(max_clicks):
                cur_state = _read_hh_profile_boost_dom_state(page)
                before_n = cur_state["update_buttons_count"]
                if before_n <= 0:
                    break
                btn_loc = page.locator('[data-qa="resume-update-button"]').first
                try:
                    btn_loc.scroll_into_view_if_needed(timeout=2000)
                    btn_loc.click(timeout=4000)
                except Exception:
                    try:
                        page.evaluate("""() => {
                            const el = document.querySelector('[data-qa="resume-update-button"]');
                            if (el) { el.scrollIntoView({block: 'center'}); el.click(); }
                        }""")
                    except Exception:
                        break
                clicked_count += 1
                for _w in range(6):
                    page.wait_for_timeout(500)
                    after_n = _read_hh_profile_boost_dom_state(page)["update_buttons_count"]
                    if after_n < before_n:
                        break
                if _read_hh_profile_boost_dom_state(page)["update_buttons_count"] >= before_n:
                    break
    finally:
        try:
            page.remove_listener("response", _on_profile_resp)
        except Exception:
            pass

    dom_after = _read_hh_profile_boost_dom_state(page)
    vis = verify_hh_resume_boost_visually(
        page=page,
        client=llm_client,
        vision_model=vision_model,
        page_context="profile_after_click" if clicked_count > 0 else "profile_cooldown_check",
    )
    now_dt = now_fn()
    vision_ok = bool(vis.get("checked") and vis.get("confirmed_boosted") is True)

    if clicked_count > 0:
        dom_ok = (dom_after["update_buttons_count"] == 0) or touch_http_ok
        if vision_ok or (not vis.get("checked") and dom_ok):
            next_dt = compute_next_hh_resume_boost_at(
                now=now_dt,
                boosted_just_now=True,
                next_boost_in_minutes=vis.get("next_boost_in_minutes"),
                next_boost_time_hhmm=vis.get("next_boost_time_hhmm"),
            )
            db.save_hh_resume_boost_state(
                last_boost_at=now_dt.isoformat(),
                next_boost_at=next_dt.isoformat(),
                status="boosted",
                reason=vis.get("reason") or f"Поднято на странице профиля (кликов: {clicked_count})",
                extra={
                    "source": "profile",
                    "clicked_count": clicked_count,
                    "vision_confirmed": vision_ok,
                    "http_confirmed": touch_http_ok,
                },
            )
            print(
                f"[HH Поднятие резюме] Резюме подняты через профиль (кликов: {clicked_count}, "
                f"Vision: {'да' if vision_ok else 'н/д'}). Следующее поднятие после {next_dt.strftime('%H:%M')}."
            )
            return {
                "status": "boosted",
                "source": "profile",
                "confirmed_by_vision": vision_ok,
                "next_boost_at": next_dt.isoformat(),
            }
        return {
            "status": "unconfirmed",
            "source": "profile",
            "reason": vis.get("reason") or "Поднятие через профиль не подтверждено",
        }

    if dom_after["resumes_count"] > 0 and dom_after["update_buttons_count"] == 0:
        if vision_ok or not vis.get("checked"):
            next_dt = compute_next_hh_resume_boost_at(
                now=now_dt,
                boosted_just_now=False,
                next_boost_in_minutes=vis.get("next_boost_in_minutes"),
                next_boost_time_hhmm=vis.get("next_boost_time_hhmm"),
            )
            db.save_hh_resume_boost_state(
                next_boost_at=next_dt.isoformat(),
                status="cooldown_active",
                reason=vis.get("reason") or "Активен кулдаун поднятия на странице профиля",
                extra={"source": "profile", "vision_confirmed": vision_ok},
            )
            print(
                f"[HH Поднятие резюме] Резюме уже на кулдауне (профиль, Vision: {'да' if vision_ok else 'н/д'}). "
                f"Следующее поднятие после {next_dt.strftime('%H:%M')}."
            )
            return {
                "status": "cooldown_active",
                "source": "profile",
                "confirmed_by_vision": vision_ok,
                "next_boost_at": next_dt.isoformat(),
            }

    return {
        "status": "error",
        "source": "profile",
        "reason": vis.get("reason") or "Не найдены резюме или статус поднятия на странице профиля",
    }


def ensure_hh_resumes_boosted(
    get_valid_page,
    llm_client,
    model_name: str,
    vision_model: Optional[str] = None,
    force: bool = False,
    now_fn=datetime.now,
    home_url: str = HH_HOME_URL,
    profile_url: str = HH_PROFILE_RESUMES_URL,
    check_auth: bool = True,
) -> dict:
    """
    Перед началом поиска вакансий на hh.ru проверяет 4-часовой таймер поднятия резюме в SQLite.
    Если интервал истёк (или таймер ещё не записан) — открывает главную hh.ru, нажимает карточку
    поднятия резюме в левом столбце (при отсутствии — запасной путь /applicant/profile/me),
    подтверждает результат через DOM + Vision AI и сохраняет время следующего поднятия.
    При сбое не блокирует этап поиска вакансий (логирует предупреждение и регистрирует инцидент).
    """
    should_run, next_dt, check_reason = should_attempt_hh_resume_boost(now=now_fn(), force=force)
    if not should_run:
        print(f"[HH Поднятие резюме] Пропуск: {check_reason}.")
        return {
            "status": "skipped_cooldown",
            "next_boost_at": next_dt.isoformat() if next_dt else "",
            "reason": check_reason,
            "auth_verified": False,
        }

    print(f"[HH Поднятие резюме] Проверяем возможность поднятия резюме ({check_reason})...")
    update_stream(action="Поднятие резюме на HH.ru...", url=home_url, title="Поднятие резюме HH")

    nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
        get_valid_page,
        home_url,
        max_attempts=2,
        timeout_ms=45000,
        commit_fallback=True,
        wait_until="commit",
        wait_selector=HH_HOME_READY_SELECTOR,
        hydration_timeout_sec=15,
        label="главная HH (поднятие резюме)",
    )
    if not nav_ok or not page:
        reason = f"Не удалось загрузить главную hh.ru для поднятия резюме: {nav_reason}"
        print(f"[HH Поднятие резюме] {reason}. Переходим к поиску вакансий.")
        try:
            error_reporter.report_failure_incident(
                platform="hh",
                source_file="search_and_apply.py",
                function_name="ensure_hh_resumes_boosted",
                error_code="hh_resume_boost_nav_failed",
                error_message=reason,
                url=home_url,
            )
        except Exception:
            pass
        return {"status": "error", "reason": reason, "auth_verified": False}

    try:
        page.wait_for_timeout(1500)
        check_and_solve_captcha(page)
    except Exception as e_cap:
        print(f"[HH Поднятие резюме] Предупреждение при проверке капчи: {e_cap}")

    auth_verified = False
    if check_auth:
        try:
            from auth.auth_verifier import check_hh_structure, AuthState
            hh_auth = check_hh_structure(page)
            if hh_auth and hh_auth.status == AuthState.LOGIN_REQUIRED:
                return {"status": "auth_required", "auth_verified": False}
            if hh_auth and hh_auth.status == AuthState.LOGGED_IN:
                auth_verified = True
        except Exception:
            pass

    try:
        dismiss_hh_promo_or_survey_modal(page, llm_client, model_name)
    except Exception:
        pass

    dom_state = _read_hh_home_boost_dom_state(page)

    # Ветка A: карточка «Поднимите резюме в поиске» доступна на главной
    if dom_state["has_update_card"]:
        batch_update_ok = False

        def _on_home_resp(resp):
            nonlocal batch_update_ok
            try:
                u = (resp.url or "").lower()
                if resp.request.method == "POST" and resp.status in (200, 204):
                    if any(p in u for p in ("/resume/batch_update", "/resumes/touch", "/resume/touch")):
                        batch_update_ok = True
            except Exception:
                pass

        try:
            page.on("response", _on_home_resp)
        except Exception:
            pass

        last_vis = {}
        try:
            for attempt in range(2):
                clicked = _click_hh_home_boost_card(page, attempt=attempt)
                if not clicked:
                    break
                post_dom = dom_state
                for _w in range(10):
                    page.wait_for_timeout(500)
                    post_dom = _read_hh_home_boost_dom_state(page)
                    if (
                        batch_update_ok
                        or not post_dom["has_update_card"]
                        or post_dom["has_autoupdate_card"]
                        or post_dom["has_toast"]
                    ):
                        break

                last_vis = verify_hh_resume_boost_visually(
                    page=page,
                    client=llm_client,
                    vision_model=vision_model,
                    page_context="home_after_click",
                )
                vision_ok = bool(last_vis.get("checked") and last_vis.get("confirmed_boosted") is True)
                dom_ok = (not post_dom["has_update_card"]) and (
                    post_dom["has_autoupdate_card"] or batch_update_ok or post_dom["has_toast"]
                )

                if vision_ok or (not last_vis.get("checked") and dom_ok):
                    now_dt = now_fn()
                    next_dt = compute_next_hh_resume_boost_at(
                        now=now_dt,
                        boosted_just_now=True,
                        next_boost_in_minutes=last_vis.get("next_boost_in_minutes"),
                        next_boost_time_hhmm=last_vis.get("next_boost_time_hhmm"),
                    )
                    db.save_hh_resume_boost_state(
                        last_boost_at=now_dt.isoformat(),
                        next_boost_at=next_dt.isoformat(),
                        status="boosted",
                        reason=last_vis.get("reason") or post_dom.get("toast_text") or "Резюме поднято с главной HH",
                        extra={
                            "source": "home",
                            "vision_confirmed": vision_ok,
                            "http_confirmed": batch_update_ok,
                        },
                    )
                    print(
                        f"[HH Поднятие резюме] Резюме успешно поднято (Vision: {'да' if vision_ok else 'н/д'}, "
                        f"HTTP: {'200' if batch_update_ok else 'н/д'}). Следующее поднятие после {next_dt.strftime('%H:%M')}."
                    )
                    return {
                        "status": "boosted",
                        "source": "home",
                        "confirmed_by_vision": vision_ok,
                        "http_confirmed": batch_update_ok,
                        "next_boost_at": next_dt.isoformat(),
                        "auth_verified": auth_verified,
                    }

                if attempt == 0:
                    try:
                        check_and_solve_captcha(page)
                        dismiss_hh_promo_or_survey_modal(page, llm_client, model_name)
                    except Exception:
                        pass
                    dom_retry = _read_hh_home_boost_dom_state(page)
                    if not dom_retry["has_update_card"] and dom_retry["has_autoupdate_card"]:
                        dom_state = dom_retry
                        break
        finally:
            try:
                page.remove_listener("response", _on_home_resp)
            except Exception:
                pass

        print(
            f"[HH Поднятие резюме] Главная не подтвердила поднятие ({last_vis.get('reason') or 'нет сигнала'}), "
            f"проверяем запасной путь через профиль..."
        )
        fb_res = _boost_resumes_on_profile_page(
            get_valid_page=get_valid_page,
            llm_client=llm_client,
            model_name=model_name,
            vision_model=vision_model,
            now_fn=now_fn,
            profile_url=profile_url,
        )
        fb_res["auth_verified"] = auth_verified
        if fb_res.get("status") not in ("boosted", "cooldown_active"):
            try:
                error_reporter.report_failure_incident(
                    platform="hh",
                    source_file="search_and_apply.py",
                    function_name="ensure_hh_resumes_boosted",
                    error_code="hh_resume_boost_unconfirmed",
                    error_message=fb_res.get("reason") or "Не удалось подтвердить поднятие резюме HH",
                    url=page.url if page else home_url,
                    page=page,
                )
            except Exception:
                pass
        return fb_res

    # Ветка B: на главной уже активен кулдаун (карточка платного автоподнятия — НЕ кликать!)
    if dom_state["has_autoupdate_card"]:
        vis = verify_hh_resume_boost_visually(
            page=page,
            client=llm_client,
            vision_model=vision_model,
            page_context="home_cooldown_check",
        )
        if vis.get("blocking_overlay"):
            try:
                check_and_solve_captcha(page)
                dismiss_hh_promo_or_survey_modal(page, llm_client, model_name)
                vis = verify_hh_resume_boost_visually(
                    page=page,
                    client=llm_client,
                    vision_model=vision_model,
                    page_context="home_cooldown_check_retry",
                )
            except Exception:
                pass

        now_dt = now_fn()
        next_dt = compute_next_hh_resume_boost_at(
            now=now_dt,
            boosted_just_now=False,
            next_boost_in_minutes=vis.get("next_boost_in_minutes"),
            next_boost_time_hhmm=vis.get("next_boost_time_hhmm"),
        )
        vision_ok = bool(vis.get("checked") and vis.get("confirmed_boosted") is True)
        db.save_hh_resume_boost_state(
            next_boost_at=next_dt.isoformat(),
            status="cooldown_active",
            reason=vis.get("reason") or "Активен 4-часовой кулдаун на главной hh.ru",
            extra={"source": "home", "vision_confirmed": vision_ok},
        )
        print(
            f"[HH Поднятие резюме] Резюме уже подняты на сайте (Vision: {'да' if vision_ok else 'н/д'}). "
            f"Следующее поднятие после {next_dt.strftime('%H:%M')}."
        )
        return {
            "status": "cooldown_active",
            "source": "home",
            "confirmed_by_vision": vision_ok,
            "next_boost_at": next_dt.isoformat(),
            "auth_verified": auth_verified,
        }

    # Ветка C: ни одна из карточек не отображается на главной — пробуем профиль /applicant/profile/me
    print("[HH Поднятие резюме] На главной нет карточки поднятия — проверяем страницу «Мои резюме»...")
    fb_res = _boost_resumes_on_profile_page(
        get_valid_page=get_valid_page,
        llm_client=llm_client,
        model_name=model_name,
        vision_model=vision_model,
        now_fn=now_fn,
        profile_url=profile_url,
    )
    fb_res["auth_verified"] = auth_verified
    if fb_res.get("status") not in ("boosted", "cooldown_active"):
        print(f"[HH Поднятие резюме] Не удалось поднять/подтвердить резюме: {fb_res.get('reason')}. Продолжаем поиск.")
        try:
            error_reporter.report_failure_incident(
                platform="hh",
                source_file="search_and_apply.py",
                function_name="ensure_hh_resumes_boosted",
                error_code="hh_resume_boost_not_found",
                error_message=fb_res.get("reason") or "Карточка и кнопки поднятия резюме HH не найдены",
                url=page.url if page else profile_url,
                page=page,
            )
        except Exception:
            pass
    return fb_res


def main():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    history = db.get_all_vacancies()
    settled_urls, failed_urls = db.get_settled_and_failed_urls()
    applied_urls = set(settled_urls) | db.get_queued_vac_urls(source="hh")
    session_attempted_urls = set()

    min_fit_score = cfg.get("min_fit_score", 7)
    max_apps = cfg.get("max_applications_per_run") or 999999
    queries = cfg.get("search_queries") or ([cfg.get("target_query")] if cfg.get("target_query") else [])
    cover_letters = cfg.get("cover_letters", {})
    candidate_cfg = cfg.get("candidate", {})

    search_period = "3"
    if "--period" in sys.argv:
        try:
            p_idx = sys.argv.index("--period")
            search_period = sys.argv[p_idx + 1]
        except Exception:
            pass

    print("=" * 70)
    print("Запуск ПОЛНОСТЬЮ АВТОНОМНОГО агента поиска и откликов на hh.ru (Stealth)")
    print(f"Соискатель: {candidate_cfg.get('name') or candidate_cfg.get('name_en') or 'Соискатель'}")
    print(f"Запросы: {', '.join(queries)}")
    print(f"Период поиска: {search_period} (дней/режим)")
    print(f"Режим: Полный проход всех страниц поисковой выдачи")
    print(f"Уже в истории: {len(applied_urls)} завершенных вакансий")
    if failed_urls:
        print(f"Предыдущие неуспешные попытки отклика: {len(failed_urls)} вакансий (не пропускаем, пробуем отправить снова)")
    print("=" * 70)

    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("HeadHunter")

    llm_client = get_llm_client(cfg.get("lm_studio_url"))
    applications_count = 0

    if "--no-retry" not in sys.argv:
        try:
            from agents.retry_failed_agent import run_retry_failed_vacancies
            print("\n Анализ прошедшей работы за 24 часа: перепроверка неуспешных откликов на HH.ru...")
            run_retry_failed_vacancies(only_platform="HeadHunter")
            settled_urls, _ = db.get_settled_and_failed_urls()
            applied_urls = set(settled_urls) | db.get_queued_vac_urls(source="hh")
        except Exception as e_retry:
            print(f"Пропуск этапа повторной проверки HH: {e_retry}")

    cleanup_stale_singleton_lock(USER_DATA_DIR)
    # По умолчанию headless Chromium (channel="chromium"): 0 окон, не убивается macOS BTM.
    is_headless = os.environ.get("AGENT_HEADLESS", "1") == "1"
    with sync_playwright() as p:
        def open_browser_context():
            cleanup_stale_singleton_lock(USER_DATA_DIR)
            hh_auth_state = os.path.join(USER_DATA_DIR, "auth_state.json")
            if not os.path.exists(hh_auth_state):
                hh_auth_state = os.path.abspath("./hh_auth_state.json")
            storage_state_arg = hh_auth_state if os.path.exists(hh_auth_state) else None

            kwargs = {
                "user_data_dir": USER_DATA_DIR,
                "headless": is_headless,
                "viewport": {"width": 1080, "height": 1920},
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
                "chromium_sandbox": True,
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--test-type",
                    "--disable-blink-features=AutomationControlled",
                    "--start-maximized",
                    "--no-default-browser-check",
                    "--no-first-run",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    # Диагностика тишины Chrome: Playwright по умолчанию передаёт --disable-breakpad,
                    # поэтому крахи агента не оставляют DiagnosticReports. --enable-logging на macOS
                    # записывает логи Chrome в browser_data/chrome_debug.log — причину смерти видно.
                    "--enable-logging"
                ]
            }
            ctx = launch_persistent_context_prefer_system_chrome(p, **kwargs)
            if storage_state_arg and os.path.exists(storage_state_arg):
                try:
                    with open(storage_state_arg, "r", encoding="utf-8") as f:
                        state_data = json.load(f)
                        if "cookies" in state_data:
                            ctx.add_cookies(state_data["cookies"])
                except Exception:
                    pass
            ctx.add_init_script("""
                // Prevent websites from opening separate popup windows with custom dimensions
                const _origOpen = window.open;
                window.open = function(url, target, features) {
                    return _origOpen.call(this, url, target || '_blank');
                };
                // Prevent websites from closing the window/tab
                window.close = function() {
                    console.log('[Autopilot] Intercepted window.close() call');
                };
            """)
            return ctx

        context = open_browser_context()
        if len(context.pages) > 1:
            for extra_p in list(context.pages[1:]):
                try:
                    if not extra_p.is_closed():
                        extra_p.close()
                except Exception:
                    pass
        page = context.pages[0] if context.pages else context.new_page()
        Stealth(iframe_content_window=False).apply_stealth_sync(page)

        streamer = BrowserStreamer(stage_name="HeadHunter")
        streamer.attach(page, context)

        def get_valid_page():
            nonlocal context, page
            try:
                if page and not page.is_closed():
                    return page
            except Exception:
                pass
            try:
                if context:
                    for tab in context.pages:
                        try:
                            if not tab.is_closed():
                                page = tab
                                return page
                        except Exception:
                            pass
                    page = context.new_page()
                    Stealth(iframe_content_window=False).apply_stealth_sync(page)
                    if streamer:
                        streamer.attach(page, context)
                    return page
            except Exception as e:
                print(f"Сессия или контекст браузера недоступны: {e}")

            print("Автоматическое восстановление сессии браузера...")
            try:
                hard_reset_browser_session(context, USER_DATA_DIR)
                context = open_browser_context()
                page = context.pages[0] if context.pages else context.new_page()
                Stealth(iframe_content_window=False).apply_stealth_sync(page)
                if streamer:
                    streamer.attach(page, context)
                return page
            except Exception as e_rec:
                print(f"Не удалось восстановить сессию браузера: {e_rec}")
                return None

        if "--no-chats" not in sys.argv:
            try:
                process_all_unread_chats(page, llm_client, cfg.get("model_name"), cfg.get("resume"), qa_cfg, applied_urls)
            except Exception as e_chats:
                print(f"Ошибка обработки сообщений в чатах: {e_chats}. Переходим к поиску вакансий...")

        page = get_valid_page()
        if not page:
            print("Критическая ошибка: не удалось инициализировать браузер для поиска вакансий.")
            return

        checked_hh_auth = False

        if "--no-boost" not in sys.argv:
            try:
                boost_res = ensure_hh_resumes_boosted(
                    get_valid_page=get_valid_page,
                    llm_client=llm_client,
                    model_name=cfg.get("model_name", "qwen/qwen3.5-9b"),
                    vision_model=cfg.get("vision_model"),
                    force="--force-boost" in sys.argv,
                )
                if boost_res.get("status") == "auth_required":
                    print("[AUTH_REQUIRED] hh")
                    print("[HH.RU] Вы не авторизованы на hh.ru — нажмите кнопку «Логин» рядом с этапом.")
                    try:
                        context.close()
                    except Exception:
                        pass
                    sys.exit(3)
                if boost_res.get("auth_verified"):
                    checked_hh_auth = True
            except SystemExit:
                raise
            except Exception as e_boost:
                print(f"[HH Поднятие резюме] Ошибка шага поднятия: {e_boost}. Переходим к поиску вакансий...")

        for query in queries:
            print(f"\n Поиск вакансий по запросу: '{query}'")
            max_pages = 30

            for page_idx in range(0, max_pages):
                page = get_valid_page()
                if not page:
                    print("Не удалось получить активную страницу (браузер закрыт). Завершение поиска.")
                    break
                search_url = build_search_url(query, cfg, page_num=page_idx, period=search_period)
                print(f"\n [HH.ru | '{query}'] Страница {page_idx + 1} (из макс. {max_pages})...")
                print(f"URL: {search_url}")

                # Сырой page.goto(wait_until='domcontentloaded') таймаутит, если сторонние скрипты
                # hh.ru висят на медленной сети: грузим по commit (SSR-контент готов до завершения
                # чужих скриптов) и ждём готовности по явным селекторам SERP. Без wait_selector
                # commit-фолбэк проваливает is_page_loaded(require_ready_state=True) — у hh.ru
                # readyState застревает в 'loading' при живом контенте (ложный «не загрузилось»).
                nav_ok, page, nav_reason = browser_resilience.navigate_and_verify(
                    get_valid_page,
                    search_url,
                    max_attempts=3,
                    timeout_ms=60000,
                    commit_fallback=True,
                    wait_until="commit",
                    wait_selector=HH_SEARCH_READY_SELECTOR,
                    hydration_timeout_sec=15,
                    label=f"поиск HH '{query}' стр. {page_idx + 1}"
                )
                if not nav_ok:
                    print(f"Ошибка загрузки страницы поиска ({nav_reason}): пропускаем запрос '{query}'.")
                    break
                try:
                    page.wait_for_timeout(2500)
                    check_and_solve_captcha(page)
                except Exception as e:
                    print(f"Ошибка обработки страницы поиска: {e}")
                    break

                if not checked_hh_auth:
                    checked_hh_auth = True
                    try:
                        from auth.auth_verifier import check_hh_structure, AuthState
                        hh_auth = check_hh_structure(page)
                        if hh_auth and hh_auth.status == AuthState.LOGIN_REQUIRED:
                            print("[AUTH_REQUIRED] hh")
                            print("[HH.RU] Вы не авторизованы на hh.ru — нажмите кнопку «Логин» рядом с этапом.")
                            try:
                                context.close()
                            except Exception:
                                pass
                            sys.exit(3)
                    except SystemExit:
                        raise
                    except Exception:
                        pass

                pager_buttons = page.query_selector_all('[data-qa="pager-page"]')
                if pager_buttons:
                    detected_max = 1
                    for pb in pager_buttons:
                        t = pb.inner_text().strip()
                        if t.isdigit():
                            detected_max = max(detected_max, int(t))
                    max_pages = detected_max
                    print(f"Всего страниц в выдаче по запросу '{query}': {max_pages}")

                links_elements = page.query_selector_all('a[data-qa="serp-item__title"], a[data-qa="vacancy-serp__vacancy-title"]')
                total_on_page = len(links_elements)
                print(f"Всего вакансий в выдаче на странице {page_idx + 1}: {total_on_page}")

                if total_on_page == 0:
                    print(f"Вакансии по запросу '{query}' подошли к концу (пустая страница).")
                    break

                vacancy_links = []
                for el in links_elements:
                    href = el.get_attribute("href") or ""
                    title = el.inner_text().strip()
                    clean_url = normalize_hh_url(href)
                    if not clean_url or not title:
                        continue

                    if clean_url in applied_urls or clean_url in session_attempted_urls or clean_url in [item["url"] for item in vacancy_links]:
                        continue

                    if clean_url in failed_urls:
                        print(f"[Повторный просмотр] Вакансия с предыдущим неудачным откликом: {title} ({clean_url}) — пробуем откликнуться снова!")

                    try:
                        card = el.evaluate_handle('el => el.closest("[data-qa*=\'serp-item\']") || el.closest("[data-qa*=\'vacancy-serp__vacancy\']") || el.closest("div[class*=\'serp-item\']") || el.parentElement.parentElement')
                        if card and card.as_element():
                            card_text = card.as_element().inner_text().lower()
                            if "вы откликнулись" in card_text or "отклик другим резюме" in card_text or "посмотреть отклик" in card_text:
                                print(f" [SERP] Ранее откликались: {title} ({clean_url})")
                                applied_urls.add(clean_url)
                                session_attempted_urls.add(clean_url)
                                update_or_append_history(history, clean_url, {
                                    "platform": "HeadHunter",
                                    "title": title,
                                    "company": "Из поисковой выдачи",
                                    "url": clean_url,
                                    "score": 0,
                                    "status": "УЖЕ ОТКЛИКНУЛИСЬ",
                                    "reason": "Метка отклика обнаружена в карточке поисковой выдачи",
                                    "applied_at": datetime.now().isoformat()
                                })
                                continue

                            if "отказ" in card_text or "вам отказали" in card_text:
                                print(f" [SERP] Ранее получен отказ: {title} ({clean_url})")
                                applied_urls.add(clean_url)
                                session_attempted_urls.add(clean_url)
                                update_or_append_history(history, clean_url, {
                                    "platform": "HeadHunter",
                                    "title": title,
                                    "company": "Из поисковой выдачи",
                                    "url": clean_url,
                                    "score": 0,
                                    "status": "РАНЕЕ ОТКАЗ",
                                    "reason": "Метка отказа обнаружена в карточке поисковой выдачи",
                                    "applied_at": datetime.now().isoformat()
                                })
                                continue
                    except Exception:
                        pass

                    vacancy_links.append({"title": title, "url": clean_url})

                print(f"Новых необработанных вакансий на странице {page_idx + 1}: {len(vacancy_links)}")

                if len(vacancy_links) == 0:
                    if page_idx + 1 >= max_pages:
                        print(f"Достигнута последняя доступная страница выдачи ({max_pages}). Поиск по запросу '{query}' завершен.")
                        break
                    else:
                        print(f"На странице {page_idx + 1} все вакансии уже в истории. Переходим к странице {page_idx + 2}...")
                        continue

                for idx, item in enumerate(vacancy_links, start=1):
                    page = get_valid_page()
                    if not page:
                        print("Не удалось получить активную страницу (браузер закрыт). Завершение поиска.")
                        break
                    if streamer and (streamer.active_page is None or getattr(streamer.active_page, "is_closed", lambda: False)() or streamer.active_page != page):
                        try:
                            streamer.attach(page, context)
                        except Exception:
                            pass
                    print("\n" + "-" * 70)
                    print(f"[{applications_count + 1}] Вакансия: {item['title']}")
                    print(f"Ссылка: {item['url']}")
                    update_stream(action=f"Загрузка: {item['title'][:40]}", url=item["url"], title=item["title"])

                    try:
                        nav_ok_hh, page, nav_reason_hh = browser_resilience.navigate_and_verify(
                            get_valid_page,
                            item["url"],
                            max_attempts=2,
                            timeout_ms=60000,
                            commit_fallback=True,
                            wait_until="commit",
                            wait_selector=HH_VACANCY_READY_SELECTOR,
                            hydration_timeout_sec=20,
                            label="вакансии HH"
                        )
                        if not nav_ok_hh:
                            raise RuntimeError(nav_reason_hh)
                        page.wait_for_timeout(1500)
                        
                        if not check_and_solve_captcha(page):
                            print("Пропускаем вакансию из-за нерешенной капчи.")
                            continue

                        company = "Не указана"
                        comp_el = page.query_selector('[data-qa="vacancy-company-name"], .vacancy-company-name')
                        if comp_el:
                            company = comp_el.inner_text().strip()

                        desc_el = page.query_selector('[data-qa="vacancy-description"], .g-user-content')
                        desc_text = desc_el.inner_text().strip() if desc_el else page.inner_text("body")[:3000]

                        initial_lang = detect_language(item["title"] + " " + desc_text)
                        lang = initial_lang
                        from core.llm import get_candidate_cv_path, get_candidate_resume_title
                        target_resume_title = get_candidate_resume_title(lang, cfg)
                        pdf_path = get_candidate_cv_path(lang, cfg)
                        fallback_letter = cover_letters.get("ru", "") if lang == "ru" else cover_letters.get("en", cover_letters.get("ru", ""))
                        chosen_letter = format_custom_cover_letter(fallback_letter, lang=lang, vacancy_title=item["title"])

                        is_available, vac_status, vac_reason, apply_btn = inspect_hh_vacancy_status(page)

                        clean_item_url = normalize_hh_url(item["url"])

                        if not is_available:
                            print(f" [HH.ru] Отклик невозможен ({vac_status}): {vac_reason}")
                            applied_urls.add(clean_item_url)
                            session_attempted_urls.add(clean_item_url)
                            update_or_append_history(history, clean_item_url, {
                                "platform": "HeadHunter",
                                "title": item["title"],
                                "company": company,
                                "url": clean_item_url,
                                "score": 0,
                                "lang": lang,
                                "status": vac_status.upper(),
                                "reason": vac_reason,
                                "applied_at": datetime.now().isoformat()
                            })
                            continue

                        prev_record = find_history_record(history, clean_item_url)
                        active_model = cfg.get("model_name", "qwen/qwen3.5-9b")
                        update_stream(action=f"Оценка через LLM: {item['title'][:35]}...", url=item["url"], title=item["title"])
                        analysis = analyze_vacancy(
                            client=llm_client,
                            model_name=active_model,
                            vacancy_title=item["title"],
                            company_name=company,
                            vacancy_text=desc_text,
                            resume_text=cfg.get("resume", "")
                        )

                        score = analysis.get("fit_score")
                        verdict = analysis.get("verdict", "")
                        stats = analysis.get("llm_stats", {})

                        if analysis.get("is_error") or score is None:
                            print(f"[Сбой нейросети] Вакансия '{item['title']}' не была проанализирована моделью: {verdict}")
                            print("Отбраковка без участия LLM запрещена — вакансия пропущена без записи в историю отказов. Повторные попытки и инцидент в реестре ошибок уже выполнены.")
                            continue

                        update_stream(action=f"Скор {score}/10: {item['title'][:35]}", url=item["url"], title=item["title"], score=score)

                        if prev_record and prev_record.get("score", 0) >= min_fit_score:
                            if score < min_fit_score:
                                print(f"Сохраняем ранее подтвержденный скор {prev_record.get('score')}/10 (текущий: {score}/10)")
                                score = prev_record.get("score")
                                if not verdict and prev_record.get("verdict"):
                                    verdict = prev_record.get("verdict")

                        llm_lang = analysis.get("language")
                        if llm_lang in ["ru", "en"]:
                            lang = llm_lang

                        target_resume_title = get_candidate_resume_title(lang, cfg)
                        pdf_path = get_candidate_cv_path(lang, cfg)

                        print(f"Оценка: {score}/10 | Вердикт: {verdict}")

                        if score >= min_fit_score:
                            ai_letter = analysis.get("cover_letter", "").strip()
                            if ai_letter and len(ai_letter) > 25:
                                chosen_letter = ensure_vacancy_in_cover_letter(ai_letter, item["title"], lang=lang)
                                print(f"[Нейро-письмо] Сгенерировано персональное письмо под вакансию")
                            elif prev_record and prev_record.get("cover_letter") and len(prev_record.get("cover_letter", "").strip()) > 25:
                                chosen_letter = ensure_vacancy_in_cover_letter(prev_record.get("cover_letter").strip(), item["title"], lang=lang)
                                print(f"[Нейро-письмо] Использовано ранее подготовленное письмо под вакансию")
                            else:
                                fallback_letter = cover_letters.get(lang, cover_letters.get("ru", ""))
                                chosen_letter = format_custom_cover_letter(fallback_letter, lang=lang, vacancy_title=item["title"])

                            print(f"Оценка {score} >= {min_fit_score}. Отправляем отклик с письмом...")
                            print(f"Текст письма:\n---\n{chosen_letter}\n---")

                            if not page or getattr(page, "is_closed", lambda: True)():
                                print("Страница закрыта после анализа, восстанавливаем активную вкладку...")
                                page = get_valid_page()
                                if page:
                                    try:
                                        page.goto(item["url"], wait_until="domcontentloaded", timeout=45000)
                                    except Exception:
                                        pass
                            
                            def _defer_hh_external(ext_target_url: str):
                                from ats import platform_router
                                return platform_router._enqueue_external_target_to_queue(
                                    target_url=ext_target_url,
                                    vac_url=clean_item_url,
                                    source="hh",
                                    title=item["title"],
                                    company=company,
                                    cover_letter=chosen_letter,
                                    pdf_path=pdf_path,
                                    score=score,
                                    lang=lang,
                                )

                            ext_link = (
                                page.query_selector('a[data-qa="vacancy-response-link-employer"]') or
                                page.query_selector('a[data-qa="vacancy-response-link-external"]') or
                                page.query_selector('a:has-text("Откликнуться на сайте компании")') or
                                page.query_selector('a:has-text("Откликнуться на сайте работодателя")')
                            )
                            if ext_link and (ext_link.get_attribute("href") or ext_link.is_visible()):
                                ext_url = ext_link.get_attribute("href") or "внешний сайт"
                                print(f"Вакансия требует отклика на внешнем сайте: {ext_url}")
                                try:
                                    initial_pages = set(context.pages)
                                    ext_p = None
                                    try:
                                        with context.expect_page(timeout=4500) as ext_page_info:
                                            ext_link.click()
                                        ext_p = ext_page_info.value
                                    except Exception:
                                        new_pages = [p for p in context.pages if p not in initial_pages and not p.is_closed()]
                                        if new_pages:
                                            ext_p = new_pages[-1]

                                    resolved_ext_url = ""
                                    if ext_p:
                                        try:
                                            ext_p.wait_for_load_state("domcontentloaded", timeout=10000)
                                        except Exception:
                                            pass
                                        resolved_ext_url = (ext_p.url or "").strip()
                                        try:
                                            if not ext_p.is_closed():
                                                ext_p.close()
                                        except Exception:
                                            pass
                                        try:
                                            page.bring_to_front()
                                            if streamer:
                                                streamer.attach(page, context)
                                        except Exception:
                                            pass
                                    elif isinstance(ext_url, str) and ext_url.startswith(("http://", "https://")) and "hh.ru" not in ext_url.lower():
                                        resolved_ext_url = ext_url.strip()

                                    if resolved_ext_url and resolved_ext_url != "about:blank":
                                        ok_def, def_reason = _defer_hh_external(resolved_ext_url)
                                        if ok_def:
                                            print(f"[HH -> Отложенные] {def_reason}")
                                            applied_urls.add(clean_item_url)
                                            session_attempted_urls.add(clean_item_url)
                                        else:
                                            update_or_append_history(history, clean_item_url, {
                                                "platform": "HeadHunter (ATS)",
                                                "title": item["title"],
                                                "company": company,
                                                "url": clean_item_url,
                                                "score": score,
                                                "lang": lang,
                                                "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                                "reason": f"Внешний ATS: {def_reason}",
                                                "applied_at": datetime.now().isoformat()
                                            })
                                            session_attempted_urls.add(clean_item_url)
                                    else:
                                        ext_fail_reason = "Не удалось получить URL внешнего сайта отклика"
                                        update_or_append_history(history, clean_item_url, {
                                            "platform": "HeadHunter (ATS)",
                                            "title": item["title"],
                                            "company": company,
                                            "url": clean_item_url,
                                            "score": score,
                                            "lang": lang,
                                            "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                            "reason": ext_fail_reason,
                                            "applied_at": datetime.now().isoformat()
                                        })
                                        session_attempted_urls.add(clean_item_url)
                                except Exception as e_ext:
                                    ext_err_reason = f"Ошибка получения внешнего сайта отклика: {str(e_ext)[:60]}"
                                    update_or_append_history(history, clean_item_url, {
                                        "platform": "HeadHunter (ATS)",
                                        "title": item["title"],
                                        "company": company,
                                        "url": clean_item_url,
                                        "score": score,
                                        "lang": lang,
                                        "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                        "reason": ext_err_reason,
                                        "applied_at": datetime.now().isoformat()
                                    })
                                    session_attempted_urls.add(clean_item_url)
                                continue

                            hh_apply_meta = {}
                            success, apply_reason = apply_with_letter_in_modal(
                                page=page,
                                letter=chosen_letter,
                                llm_client=llm_client,
                                model_name=cfg.get("model_name"),
                                resume_text=cfg.get("resume", ""),
                                qa_cfg=qa_cfg,
                                apply_btn=apply_btn,
                                candidate_cfg=candidate_cfg,
                                vacancy_title=item["title"],
                                company=company,
                                playwright_instance=p,
                                lang=lang,
                                target_resume_title=target_resume_title,
                                vision_model=cfg.get("vision_model") or "qwen2.5-vl-7b-instruct",
                                outcome_meta=hh_apply_meta,
                                defer_external_fn=_defer_hh_external,
                            )
                            if not success and hh_apply_meta.get("status") not in ("skipped_auth", "routed_to_contacts", "already_applied"):
                                try:
                                    from ats import platform_router
                                    success, apply_reason = platform_router.rescue_with_universal_react(
                                        page=page,
                                        platform_key="hh",
                                        target_url=clean_item_url,
                                        failure_reason=apply_reason,
                                        cfg=cfg,
                                        candidate_cfg=candidate_cfg,
                                        qa_cfg=qa_cfg,
                                        vacancy_title=item["title"],
                                        company=company,
                                        cover_letter=chosen_letter,
                                        pdf_path=pdf_path,
                                        lang=lang,
                                        outcome_meta=hh_apply_meta,
                                    )
                                except Exception:
                                    pass
                            if hh_apply_meta.get("status") == "routed_to_contacts" and success:
                                print(f"[HH -> Отложенные] {apply_reason}")
                                applied_urls.add(clean_item_url)
                                session_attempted_urls.add(clean_item_url)
                            elif hh_apply_meta.get("status") == "already_applied" and success:
                                print(f"[HH.ru] Вакансия уже в откликнутом статусе: {apply_reason}")
                                update_or_append_history(history, clean_item_url, {
                                    "platform": "HeadHunter",
                                    "title": item["title"],
                                    "company": company,
                                    "url": clean_item_url,
                                    "score": score,
                                    "lang": lang,
                                    "status": "УЖЕ ОТКЛИКНУЛИСЬ",
                                    "reason": apply_reason,
                                    "applied_at": datetime.now().isoformat()
                                })
                                applied_urls.add(clean_item_url)
                                session_attempted_urls.add(clean_item_url)
                            elif success:
                                update_or_append_history(history, clean_item_url, {
                                    "platform": "HeadHunter",
                                    "title": item["title"],
                                    "company": company,
                                    "url": clean_item_url,
                                    "score": score,
                                    "lang": lang,
                                    "status": "УСПЕШНО ОТПРАВЛЕНО",
                                    "reason": apply_reason,
                                    "verdict": verdict,
                                    "cover_letter": chosen_letter,
                                    "applied_at": datetime.now().isoformat()
                                })
                                applied_urls.add(clean_item_url)
                                session_attempted_urls.add(clean_item_url)
                                applications_count += 1
                                print("Отклик успешно отправлен.")
                                time.sleep(2)
                            elif hh_apply_meta.get("status") == "skipped_auth":
                                update_or_append_history(history, clean_item_url, {
                                    "platform": "HeadHunter (ATS)",
                                    "title": item["title"],
                                    "company": company,
                                    "url": clean_item_url,
                                    "score": score,
                                    "lang": lang,
                                    "status": "ПРОПУЩЕНО (Регистрация)",
                                    "reason": apply_reason,
                                    "cover_letter": chosen_letter,
                                    "applied_at": datetime.now().isoformat()
                                })
                                applied_urls.add(clean_item_url)
                                session_attempted_urls.add(clean_item_url)
                            else:
                                update_or_append_history(history, clean_item_url, {
                                    "platform": "HeadHunter",
                                    "title": item["title"],
                                    "company": company,
                                    "url": clean_item_url,
                                    "score": score,
                                    "lang": lang,
                                    "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
                                    "reason": apply_reason,
                                    "applied_at": datetime.now().isoformat()
                                })
                                session_attempted_urls.add(clean_item_url)
                        else:
                            print(f"Пропуск: скор {score} ниже порога {min_fit_score}")
                            applied_urls.add(clean_item_url)
                            session_attempted_urls.add(clean_item_url)
                            update_or_append_history(history, clean_item_url, {
                                "platform": "HeadHunter",
                                "title": item["title"],
                                "company": company,
                                "url": clean_item_url,
                                "score": score,
                                "lang": lang,
                                "status": "ПРОПУЩЕНО (не подходит)",
                                "reason": verdict,
                                "applied_at": datetime.now().isoformat()
                            })

                    except Exception as e:
                        print(f"Ошибка при обработке вакансии: {e}")
                        continue
                    finally:
                        is_dry = load_config().get("dry_run", False)
                        if not is_dry:
                            if context:
                                try:
                                    for tab in list(context.pages):
                                        if tab != page and not tab.is_closed():
                                            try:
                                                tab.close()
                                            except Exception:
                                                pass
                                except Exception:
                                    pass
                        else:
                            print("[DRY RUN] Вкладки сохранены открытыми для вашего анализа.")

        print("\n" + "=" * 70)
        print(f"Автопилот завершил работу! Всего отправлено откликов: {applications_count}")
        print(f"Подробная история в базе данных SQLite: job_agent.db")
        print("=" * 70)

        if load_config().get("dry_run", False) and "--headless" not in sys.argv:
            print("\n" + "" * 25)
            print("[DRY RUN] Браузер и все открытые вкладки сохранены для проверки полей!")
            print("Нажмите [Enter] в этом терминале, когда закончите просмотр, чтобы закрыть браузер...")
            print("" * 25 + "\n")
            try:
                input("Нажмите [Enter] для закрытия браузера...")
            except (EOFError, KeyboardInterrupt):
                pass
        context.close()

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        main()
