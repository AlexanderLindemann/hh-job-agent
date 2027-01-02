"""
Vision Inspector: Универсальный модуль компьютерного зрения на базе Qwen2.5-VL-7B-Instruct.
Используется как визуальный диагност и аудитор (вариант Б):
1. Обнаружение и снятие блокирующих оверлеев, cookie-баннеров и модальных окон без жестких списков селекторов.
2. Строгий аудит и визуальное подтверждение факта отправки резюме (Proof of Submission) для исключения ложных срабатываний.
"""

import os
import io
import json
import time
import base64
import re
import contextvars
from typing import Tuple, Optional, Dict, Any, List
from PIL import Image

from core.llm import safe_chat_completion, parse_general_json

_POST_SUBMIT_DIFF_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "_POST_SUBMIT_DIFF_CTX", default=None
)


def set_post_submit_diff_context(
    newly_appeared_texts: Optional[List[str]] = None,
    diff_zoomed_b64: Optional[str] = None,
):
    """Устанавливает контекст DOM/визуального diff после клика Submit для audit_submission_visual_proof."""
    return _POST_SUBMIT_DIFF_CTX.set({
        "newly_appeared_texts": list(newly_appeared_texts or []),
        "diff_zoomed_b64": diff_zoomed_b64,
    })


def reset_post_submit_diff_context(token) -> None:
    """Сбрасывает контекст post-submit diff."""
    try:
        _POST_SUBMIT_DIFF_CTX.reset(token)
    except Exception:
        pass

def prepare_high_quality_screenshot_b64(
    raw_bytes: bytes,
    max_width: int = 1600,
    quality: int = 95,
    max_height: Optional[int] = None,
    crop_bottom_px: Optional[int] = None,
) -> str:
    """
    Подготавливает скриншот высокого разрешения для Vision-модели:
    - Сохраняет масштаб 1:1 для обычных экранов (<= max_width), при необходимости обрезает пустой
      нижний хвост страницы (crop_bottom_px) и мягко ограничивает высоту (max_height) через Lanczos.
    - Использует quality=95 и subsampling=0 (4:4:4 full chroma), чтобы не было артефактов размытия
      вокруг мелкого текста (10-12px) и красных рамок ошибок валидации.
    """
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")

        if crop_bottom_px is not None:
            crop_h = int(crop_bottom_px)
            if 500 <= crop_h < (img.height - 120):
                img = img.crop((0, 0, img.width, crop_h))

        scale = 1.0
        if img.width > max_width:
            scale = min(scale, max_width / float(img.width))
        if max_height is not None and img.height > max_height:
            scale = min(scale, max_height / float(img.height))
        if scale < 0.999:
            new_w = max(1, int(round(img.width * scale)))
            new_h = max(1, int(round(img.height * scale)))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, subsampling=0, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception as e:
        return base64.b64encode(raw_bytes).decode("utf-8")

compress_screenshot_b64 = prepare_high_quality_screenshot_b64


def diagnose_and_unblock_overlay(
    page,
    client,
    vision_model: Optional[str] = None,
    logger=print
) -> Tuple[bool, str]:
    """
    УНИВЕРСАЛЬНЫЙ ВИЗУАЛЬНЫЙ РАЗБЛОКИРОВЩИК:
    Делает снимок страницы и с помощью Vision AI определяет:
    - Есть ли всплывающее окно, баннер куки/GDPR, согласие с правилами или оверлей, блокирующий доступ к форме?
    - Какой точный текст написан на кнопке согласия / закрытия / продолжения?
    Находит и нажимает эту кнопку, снимая блокировку.
    """
    if not vision_model or vision_model.lower() == "auto":
        from ats.captcha_solver import resolve_vision_model
        vision_model = resolve_vision_model(client=client)

    if not client or not vision_model:
        return False, "Клиент LLM или Vision-модель не инициализированы"

    try:
        from core.browser_resilience import wait_for_visual_settle
        wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2500)
    except Exception:
        pass

    try:
        from core.browser_streamer import capture_page_screenshot
        screenshot_bytes = capture_page_screenshot(page, type="png")
        if not screenshot_bytes:
            return False, "Не удалось получить скриншот для Vision"
        b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)
    except Exception as e_ss:
        return False, f"Не удалось сделать скриншот для Vision: {e_ss}"

    prompt = """You are an expert autonomous web assistant with computer vision.
Look at this screenshot of a job vacancy or career website where we are trying to apply.

TASK:
Analyze if there is ANY blocking dialog, overlay, cookie consent banner, data privacy popup, or warning message obstructing the page or requiring user confirmation to proceed:
1. Cookie consent or GDPR banner ("Accept all", "Allow all cookies", "I agree", "Got it", "OK", "Consent", etc.).
2. Privacy policy or terms of service confirmation requiring agreement to continue.
3. Informational popup, applicant notice, or fraud warning disclaimer that must be acknowledged ("Understood", "Continue", "Close", "Proceed").
4. A modal dialog on top of the form with a confirmation or next button.

RULES:
- If there is a blocking overlay that can be dismissed or accepted to reach the job application, set is_blocked=true, can_auto_dismiss=true, and identify the EXACT visible text on the button to click.
- If there is an interactive CAPTCHA (selecting traffic lights, puzzle), set is_blocked=true, blocker_type="captcha", can_auto_dismiss=false.
- If there is a mandatory login, sign-up, or account registration wall blocking the application (e.g. "Sign in / Create account to apply", "Войдите или зарегистрируйтесь для отклика"), set is_blocked=true, blocker_type="mandatory_login", can_auto_dismiss=false.
- If the page is clean, with an open job application form or job description and NO blocking overlays, set is_blocked=false.

Respond strictly in valid JSON:
{
  "is_blocked": true | false,
  "blocker_type": "cookie_consent" | "privacy_agreement" | "info_disclaimer" | "captcha" | "mandatory_login" | "none",
  "button_text": "<exact visible text on the button to accept or close, or null>",
  "can_auto_dismiss": true | false,
  "explanation": "<short explanation in Russian>"
}
"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are an expert visual web inspector. Output strictly valid JSON."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
                    ]
                }
            ],
            temperature=0.1,
            max_tokens=250,
            retries=2,
            task_name="overlay_vision_audit"
        )

        raw_content = resp.choices[0].message.content or ""
        data = parse_general_json(raw_content)
        if not data or not isinstance(data, dict):
            return False, "Некорректный JSON от Vision-модели"

        is_blocked = bool(data.get("is_blocked"))
        blocker_type = data.get("blocker_type", "none")
        btn_text = (data.get("button_text") or "").strip()
        can_dismiss = bool(data.get("can_auto_dismiss"))
        explanation = data.get("explanation", "")

        if is_blocked and blocker_type == "mandatory_login" and not can_dismiss:
            return False, f"[MANDATORY_LOGIN] {explanation}"

        if not is_blocked or not can_dismiss or not btn_text:
            return False, f"Блокировок не обнаружено ({explanation})"

        logger(f"[Vision Unblocker] Распознана блокировка: {blocker_type} ('{explanation}')")
        logger(f"[Vision Unblocker] Требуется нажать кнопку: '{btn_text}'")

        clicked = False
        target_frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]

        for fr in target_frames:
            try:
                loc = fr.locator(
                    f'button:has-text("{btn_text}"), '
                    f'[role="button"]:has-text("{btn_text}"), '
                    f'a:has-text("{btn_text}"), '
                    f'input[type="button"][value*="{btn_text}" i], '
                    f'input[type="submit"][value*="{btn_text}" i]'
                ).first

                if loc.count() > 0 and loc.is_visible(timeout=1500):
                    try:
                        loc.scroll_into_view_if_needed(timeout=1500)
                        loc.click(timeout=2000)
                        clicked = True
                    except Exception:
                        try:
                            loc.click(timeout=1500, force=True)
                            clicked = True
                        except Exception:
                            loc.evaluate("el => el.click()")
                            clicked = True

                if clicked:
                    break

            except Exception:
                continue

        if not clicked:
            try:
                clicked = page.evaluate("""(targetText) => {
                    const tLower = targetText.toLowerCase().trim();
                    const candidates = Array.from(document.querySelectorAll('button, [role="button"], a, input[type="button"], input[type="submit"], div[onclick], span[onclick]'));
                    for (const el of candidates) {
                        const txt = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').toLowerCase().trim();
                        if (txt === tLower || (tLower.length >= 4 && (txt.includes(tLower) || tLower.includes(txt)))) {
                            if (el.offsetWidth > 0 || el.offsetHeight > 0) {
                                el.scrollIntoView({block: 'center'});
                                el.click();
                                return true;
                            }
                        }
                    }
                    return false;
                }""", btn_text)
            except Exception:
                pass

        if clicked:
            logger(f"[Vision Unblocker] Успешно нажата кнопка '{btn_text}' для снятия блокировки!")
            page.wait_for_timeout(1200)
            return True, f"Снята блокировка '{blocker_type}': нажата кнопка '{btn_text}' ({explanation})"
        else:
            logger(f"[Vision Unblocker] Кнопка '{btn_text}' не найдена в DOM или недоступна для клика")
            return False, f"Кнопка '{btn_text}' не найдена в DOM"

    except Exception as e:
        logger(f"[Vision Unblocker] Ошибка при визуальной диагностике: {e}")
        return False, f"Ошибка Vision диагностики: {e}"


class SubmissionAuditResult(tuple):
    """
    Результат нейросетевого аудита отправки отклика.
    Является подклассом tuple для 100% обратной совместимости с существующим кодом:
    is_confirmed, proof_quote, audit_reason = audit_submission_visual_proof(...)
    Также предоставляет именованные поля:
    - is_confirmed: bool
    - proof_quote: str
    - audit_reason: str
    - is_captcha: bool
    - captcha_type: str ('text_image', 'checkbox', 'image_select', 'slider', 'turnstile', 'none')
    - confidence: int (1-10)
    - has_validation_errors: bool
    - error_details: str
    - is_pending: bool (форма/кнопка сейчас в процессе отправки, напр. спиннер 'Отправляем...')
    """
    def __new__(
        cls,
        is_confirmed: bool,
        proof_quote: str,
        audit_reason: str,
        is_captcha: bool = False,
        captcha_type: str = "none",
        confidence: int = 0,
        has_validation_errors: bool = False,
        error_details: str = "None",
        is_pending: bool = False,
        is_already_applied: bool = False,
    ):
        obj = super().__new__(cls, (is_confirmed, proof_quote, audit_reason))
        obj.is_confirmed = is_confirmed
        obj.proof_quote = proof_quote
        obj.audit_reason = audit_reason
        obj.is_captcha = is_captcha
        obj.captcha_type = captcha_type
        obj.confidence = confidence
        obj.has_validation_errors = has_validation_errors
        obj.error_details = error_details
        obj.is_pending = is_pending
        obj.is_already_applied = is_already_applied
        return obj

    def __repr__(self):
        return (
            f"SubmissionAuditResult(is_confirmed={self.is_confirmed}, "
            f"proof_quote='{self.proof_quote}', is_captcha={self.is_captcha}, "
            f"captcha_type='{self.captcha_type}', confidence={self.confidence}, "
            f"is_pending={self.is_pending}, audit_reason='{self.audit_reason}')"
        )


def _verify_captcha_against_dom(page, cap_type: str, logger=print) -> bool:
    """
    Сверяет срабатывание капчи от Vision/Text-модели с реальным DOM страницы.
    Предотвращает ложные блокировки на обычных чекбоксах согласия на обработку данных.
    """
    if not page or not hasattr(page, "frames") or not hasattr(page, "query_selector"):
        return True
    try:
        from ats.captcha_solver import is_any_captcha_on_page
        dom_has_captcha, dom_reason = is_any_captcha_on_page(page)
        if not dom_has_captcha:
            logger(f"[Visual Proof Audit] Отклонено ложное определение капчи ({cap_type}): активные виджеты капчи в DOM отсутствуют.")
            return False
        logger(f"[Visual Proof Audit] Капча подтверждена в DOM: {dom_reason}")
        return True
    except Exception:
        return True


def audit_submission_visual_proof(
    page,
    client,
    vision_model: Optional[str] = None,
    text_model: str = "qwen/qwen3.5-9b",
    logger=print,
    newly_appeared_texts: Optional[List[str]] = None,
    diff_zoomed_b64: Optional[str] = None,
) -> SubmissionAuditResult:
    """
    МУЛЬТИМОДАЛЬНЫЙ НЕЙРОСЕТЕВОЙ АУДИТОР ПОДТВЕРЖДЕНИЯ ОТПРАВКИ:
    Совмещает компьютерное зрение Vision AI и текст страницы:
    - Не использует хрупкие списки ключевых слов. Нейросеть смыслово анализирует состояние
      на любом языке (русский, английский, немецкий, польский, вьетнамский и т.д.).
    - Строго исключает ложные успехи:
      * Капчи любого вида (ввод двух слов с картинки, выбор картинок, чекбокс "не робот", пазл, Cloudflare).
      * Висящие незакрытые модальные окна и активные формы отклика с полями ввода.
      * Ошибки валидации (красные рамки, 'Required', 'Поле обязательно', 'Неверный формат').
      * Предупреждения о видимости резюме или запросы согласия.
    - Требует явного визуального или смыслового подтверждения успеха:
      * 'Вы откликнулись' / бейдж уже отправленного отклика.
      * 'Application submitted' / 'Application received' / 'Dziękujemy za aplikację' / 'Bewerbung eingegangen'.
      * Номер заявки / реквизит отклика / экран 'Спасибо за отклик'.
    - Возвращает SubmissionAuditResult(is_confirmed, proof_quote, audit_reason, is_captcha, ...).
    """
    if not vision_model or vision_model.lower() == "auto":
        from ats.captcha_solver import resolve_vision_model
        vision_model = resolve_vision_model(client=client)

    if not client:
        return SubmissionAuditResult(False, "None", "LLM клиент не инициализирован")

    diff_ctx = _POST_SUBMIT_DIFF_CTX.get() or {}
    eff_new_texts = [
        str(t).strip()
        for t in (newly_appeared_texts if newly_appeared_texts is not None else (diff_ctx.get("newly_appeared_texts") or []))
        if str(t).strip()
    ]
    eff_diff_b64 = diff_zoomed_b64 if diff_zoomed_b64 is not None else diff_ctx.get("diff_zoomed_b64")
    diff_text_block = ""
    if eff_new_texts:
        diff_lines = "\n".join(f"- {t[:240]}" for t in eff_new_texts[:12])
        diff_text_block = f"\nNEWLY APPEARED TEXT AFTER CLICKING SUBMIT (HIGHEST PRIORITY — READ CAREFULLY!):\n{diff_lines}\n"

    try:
        if hasattr(page, "wait_for_load_state"):
            page.wait_for_load_state("domcontentloaded", timeout=3000)
    except Exception:
        pass

    page_url = page.url if hasattr(page, "url") else ""
    page_title = page.title() if hasattr(page, "title") else ""

    text_sample = ""
    dom_meta = None
    try:
        if hasattr(page, "evaluate"):
            raw_meta = page.evaluate("""() => {
                const isVis = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') <= 0.05) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 4 && r.height > 4;
                };
                const body = (document.body ? (document.body.innerText || '') : '').trim();
                const modalTexts = [];
                let hasVisibleDialog = false;
                let dialogScrollTop = null;
                document.querySelectorAll('[role="dialog"], .modal, [class*="modal" i], [class*="popup" i], [class*="overlay" i]').forEach(m => {
                    if (!isVis(m)) return;
                    hasVisibleDialog = true;
                    const mt = (m.innerText || '').trim();
                    if (mt) modalTexts.push(mt.slice(0, 1200));
                    if (dialogScrollTop === null) {
                        const r = m.getBoundingClientRect();
                        if (r.top < 0 || r.top > window.innerHeight - 60) {
                            dialogScrollTop = Math.max(0, window.scrollY + r.top - 80);
                        }
                    }
                });
                const seenAlerts = [];
                let errScrollY = null;
                const vh = window.innerHeight || 800;
                const sy = window.scrollY || window.pageYOffset || 0;
                document.querySelectorAll('[role="alert"], [aria-invalid="true"]').forEach(al => {
                    if (!isVis(al)) return;
                    const r = al.getBoundingClientRect();
                    const t = (al.innerText || '').trim();
                    if (t && seenAlerts.length < 10 && !seenAlerts.includes(t.slice(0, 250))) {
                        seenAlerts.push(t.slice(0, 250));
                    }
                    if (errScrollY === null && (r.top < 0 || r.top > vh - 50)) {
                        errScrollY = Math.max(0, sy + r.top - 120);
                    }
                });
                return {
                    body,
                    modalText: modalTexts.join('\\n[ACTIVE MODAL / OVERLAY]:\\n'),
                    alerts: seenAlerts,
                    hasVisibleDialog,
                    dialogScrollTop,
                    scrollY: sy,
                    errScrollY,
                };
            }""")
            if isinstance(raw_meta, dict):
                dom_meta = raw_meta
    except Exception:
        dom_meta = None

    try:
        if dom_meta is not None:
            body = (dom_meta.get("body") or "").strip()
            modal_text = f"\n[ACTIVE MODAL / OVERLAY]:\n{dom_meta['modalText']}" if dom_meta.get("modalText") else ""
            alerts_list = dom_meta.get("alerts") or []
            alert_text = ("\n[VISIBLE ALERTS / INVALID FIELDS]:\n" + "\n".join(alerts_list)) if alerts_list else ""
        else:
            body = (page.inner_text("body") or "").strip()
            modal_text = ""
            alert_text = ""
        body_excerpt = body if len(body) <= 2800 else (body[:1400] + "\n...\n" + body[-1400:])
        text_sample = (modal_text + alert_text + "\n" + body_excerpt)[:3200].replace('\n\n', '\n')
    except Exception:
        pass

    b64_img = None
    top_b64_img = None
    err_b64_img = None
    if vision_model:
        try:
            from core.browser_resilience import wait_for_visual_settle
            wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2000)
        except Exception:
            pass
        try:
            has_visible_dialog = bool(dom_meta.get("hasVisibleDialog")) if dom_meta is not None else False
            if dom_meta is not None and dom_meta.get("dialogScrollTop") is not None and hasattr(page, "evaluate"):
                try:
                    page.evaluate("(y) => window.scrollTo({top: y, behavior: 'auto'})", dom_meta["dialogScrollTop"])
                except Exception:
                    pass

            from core.browser_streamer import capture_page_screenshot
            screenshot_bytes = capture_page_screenshot(page, type="png", timeout=6000)
            if screenshot_bytes:
                b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)

            if not has_visible_dialog and hasattr(page, "evaluate"):
                cur_sy = dom_meta.get("scrollY", 0) if dom_meta is not None else 0
                if dom_meta is None:
                    try:
                        cur_sy = page.evaluate("() => window.scrollY || window.pageYOffset || 0")
                    except Exception:
                        cur_sy = 0
                if isinstance(cur_sy, (int, float)) and cur_sy > 150:
                    try:
                        page.evaluate("() => window.scrollTo({top: 0, behavior: 'auto'})")
                        if hasattr(page, "wait_for_timeout"):
                            page.wait_for_timeout(150)
                        top_bytes = capture_page_screenshot(page, type="png", timeout=6000)
                        if top_bytes and top_bytes != screenshot_bytes:
                            top_b64_img = prepare_high_quality_screenshot_b64(top_bytes)
                    except Exception:
                        pass
                err_scroll_y = dom_meta.get("errScrollY") if dom_meta is not None else None
                if err_scroll_y is not None and (not isinstance(cur_sy, (int, float)) or cur_sy <= 150 or err_scroll_y > 600):
                    try:
                        page.evaluate("(y) => window.scrollTo({top: y, behavior: 'auto'})", err_scroll_y)
                        if hasattr(page, "wait_for_timeout"):
                            page.wait_for_timeout(150)
                        err_bytes = capture_page_screenshot(page, type="png", timeout=6000)
                        if err_bytes and err_bytes != screenshot_bytes:
                            err_b64_img = prepare_high_quality_screenshot_b64(err_bytes)
                    except Exception:
                        pass
                if isinstance(cur_sy, (int, float)) and cur_sy > 150:
                    try:
                        page.evaluate("(y) => window.scrollTo({top: y, behavior: 'auto'})", cur_sy)
                    except Exception:
                        pass
        except Exception as e_ss:
            logger(f"[Visual Proof Audit] Не удалось сделать скриншот: {e_ss}")

    if b64_img and vision_model:
        diff_img_note = (
            "\nIMPORTANT: An extra 2.5x MAGNIFIED PNG comparison crop (BEFORE SUBMIT vs AFTER SUBMIT around the Submit button / newly appeared notice) is attached. Inspect it carefully for small inline notifications above/below the button!\n"
            if eff_diff_b64
            else ""
        )
        v_prompt = f"""You are a strict, objective QA auditor verifying whether a job application was GENUINELY AND SUCCESSFULLY SUBMITTED (or ALREADY APPLIED previously).
Examine this screenshot of the browser window and page details.

PAGE URL: {page_url}
PAGE TITLE: {page_title}
{diff_text_block}{diff_img_note}PAGE TEXT EXCERPT:
{text_sample[:1800]}

YOUR TASK:
Determine whether the application was genuinely registered and completed by the employer/platform, or ALREADY applied earlier, or if it is still unsubmitted, blocked by a CAPTCHA, or failed.

CRITICAL EVALUATION RULES (LANGUAGE AGNOSTIC - WORKS FOR RU, EN, DE, PL, VN, ETC.):
1. HOW JOB BOARDS CONFIRM SUBMISSION vs DUPLICATE REJECTION:
   - Most job boards do NOT always show a separate "Thank You" page after submitting; very often they simply close the modal and switch the vacancy page into an **applied state** (an applied status/badge, a link/button to view the application or chat, or an option to apply again with a *different* resume). Since this audit checks the outcome of an application flow, seeing the vacancy in an applied state IS confirmation that the application is submitted (`is_genuinely_submitted=true`, `is_already_applied=false`).
   - Set `is_already_applied=true` (with `is_genuinely_submitted=false`, `has_validation_errors=false`) ONLY when the site explicitly indicates that your current attempt was rejected/skipped because a prior application already exists (e.g., an inline duplicate-application warning appearing next to a still-open form). Quote the exact phrase in `proof_evidence`.
2. FALSE SUCCESS / BLOCKERS (MUST return is_genuinely_submitted=false):
   - CAPTCHA / BOT CHALLENGE: Any genuine bot verification prompt asking to prove human identity, enter words/letters/numbers from an image ('Пройдите капчу', 'Текст с картинки', 'Enter characters from image', 'Enter two words'), select picture tiles (traffic lights, hydrants), puzzle slider, Cloudflare Turnstile, or reCAPTCHA 'I am not a robot' widget. If any captcha is present, you MUST set is_captcha_active=true and specify captcha_type ('text_image', 'checkbox', 'image_select', 'slider', 'turnstile'). IMPORTANT: Standard form consent/privacy checkboxes (e.g. 'Согласие на обработку персональных данных', 'I agree to the Privacy Policy', 'Terms of Service', newsletter opt-ins) are NOT CAPTCHAs — NEVER mark them as is_captcha_active=true!
   - ACTIVE APPLICATION FORM: An application dialog, questionnaire, or form is still visibly displayed with input fields, textareas, file upload controls, or an active 'Submit'/'Send'/'Откликнуться'/'Отправить' button waiting to be sent WITHOUT any new confirmation or already-applied notice. In this case, set is_genuinely_submitted=false, has_validation_errors=false, and error_details='None' (an unsubmitted form or active 'Откликнуться'/'Submit' button is NOT a validation error!). NOTE: Do NOT dismiss a real submission confirmation or 'already applied' message (especially in NEWLY APPEARED TEXT or the zoomed crop) merely because the form or 'Send application' / 'Sign in to apply' button is still visible on the page! Also do NOT confuse an unsubmitted 'Apply'/'Откликнуться' button with a post-submission status button/link like 'Открыть отклик', 'Посмотреть отклик', 'Мой отклик', 'Open application', or 'View application' — those indicate the application HAS ALREADY BEEN SUBMITTED.
   - VALIDATION ERRORS: ONLY set has_validation_errors=true if there are actual visible red borders, error tooltips, 'Required'/'Поле обязательно'/'Неверный формат', or 'Submission failed' notices (NOT 'already applied').
   - PENDING CONFIGURATION / IN-PROGRESS SUBMISSION: Dialogs asking to change resume visibility, consent checkboxes, or terms agreement before applying; OR a submission currently in progress (e.g. loading spinner, disabled button saying 'Sending, please do not close...' / 'Отправляем...'). If the submission is actively in progress/loading (no errors, no CAPTCHA), set is_submission_pending=true.
3. GENUINE SUCCESS (ONLY return is_genuinely_submitted=true if):
   - A clear, unambiguous confirmation indicator that the resume/application was successfully received, delivered, registered, or queued for the employer (e.g. 'Вы откликнулись', 'Отклик отправлен', 'Отклик был отправлен в ...', 'Отклик уйдёт рекрутёру...', 'Ваше резюме отправлено', 'Открыть отклик', 'Посмотреть отклик', 'Мой отклик', 'Application submitted', 'Thank you for applying', 'Application received', 'View application', 'Open application', 'Bewerbung eingegangen', 'Dziękujemy za aplikację', or equivalent checkmark badge / confirmation notice). An application or requisition tracking number is optional and NOT required.
   - You MUST quote the visible text phrase proving submission in 'proof_evidence' (or describe the confirmation message). If there is definitely no confirmation, set proof_evidence='None' and is_genuinely_submitted=false.

Respond strictly in valid JSON:
{{
  "is_genuinely_submitted": true | false,
  "is_already_applied": true | false,
  "is_submission_pending": true | false,
  "is_captcha_active": true | false,
  "captcha_type": "text_image" | "checkbox" | "image_select" | "slider" | "turnstile" | "none",
  "confidence": <integer 1 to 10>,
  "proof_evidence": "<exact quote from the screen confirming submission or already applied, or 'None'>",
  "has_validation_errors": true | false,
  "error_details": "<description of errors or missing fields, or 'None'>",
  "reason": "<clear explanation in Russian>"
}}"""

        try:
            user_content = [
                {"type": "text", "text": v_prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}}
            ]
            if eff_diff_b64:
                user_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{eff_diff_b64}"}}
                )
            if top_b64_img and top_b64_img != b64_img:
                user_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{top_b64_img}"}}
                )
            if err_b64_img and err_b64_img != b64_img and err_b64_img != top_b64_img:
                user_content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{err_b64_img}"}}
                )
            resp = safe_chat_completion(
                client=client,
                model=vision_model,
                messages=[
                    {"role": "system", "content": "You are a strict, objective visual auditor. Output strictly valid JSON."},
                    {
                        "role": "user",
                        "content": user_content
                    }
                ],
                temperature=0.1,
                max_tokens=500,
                retries=2,
                task_name="visual_proof_audit"
            )
            raw_content = resp.choices[0].message.content or ""
            data = parse_general_json(raw_content)

            if data and isinstance(data, dict):
                is_sub = bool(data.get("is_genuinely_submitted"))
                is_already = bool(data.get("is_already_applied"))
                is_pend = bool(data.get("is_submission_pending"))
                is_cap = bool(data.get("is_captcha_active"))
                cap_type = str(data.get("captcha_type", "none")).strip().lower()
                has_errs = bool(data.get("has_validation_errors"))
                conf = int(data.get("confidence", 0))
                proof = str(data.get("proof_evidence", "")).strip()
                err_details = str(data.get("error_details", "")).strip()
                reason = str(data.get("reason", "")).strip()

                if is_cap or (cap_type and cap_type != "none"):
                    if _verify_captcha_against_dom(page, cap_type, logger=logger):
                        logger(f"[Визуальный аудит] Капча ({cap_type}): {reason}")
                        return SubmissionAuditResult(
                            is_confirmed=False,
                            proof_quote="None",
                            audit_reason=f"Капча на странице ({cap_type}): {reason}",
                            is_captcha=True,
                            captcha_type=cap_type if cap_type != "none" else "text_image",
                            confidence=conf,
                            has_validation_errors=has_errs,
                            error_details=err_details
                        )
                    is_cap = False
                    cap_type = "none"
                    reason = "Форма/страница активна, виджетов капчи в DOM не обнаружено"

                effective_proof = proof if (proof and proof.lower() != "none" and len(proof) >= 3) else ""

                if is_already and not is_cap and (effective_proof or conf >= 7):
                    logger(f"[Visual Proof Audit] Обнаружено уведомление о повторном отклике: '{effective_proof}' ({reason})")
                    return SubmissionAuditResult(
                        is_confirmed=False,
                        proof_quote=effective_proof or "Вы уже откликались ранее",
                        audit_reason=reason or "Отклик уже был отправлен ранее",
                        is_captcha=False,
                        confidence=conf or 9,
                        is_already_applied=True,
                    )

                if has_errs:
                    logger(f"[Visual Proof Audit] Форма НЕ отправлена (обнаружены ошибки: {err_details})")
                    return SubmissionAuditResult(
                        is_confirmed=False,
                        proof_quote="Validation Error",
                        audit_reason=f"Ошибки валидации: {err_details} ({reason})",
                        is_captcha=False,
                        confidence=conf,
                        has_validation_errors=True,
                        error_details=err_details
                    )

                if is_sub and not is_cap and not has_errs and (effective_proof or conf >= 7):
                    proof_msg = f"'{effective_proof}'" if effective_proof else reason
                    logger(f"[Визуальный аудит] Подтверждено ({conf or 9}/10): {proof_msg}")
                    return SubmissionAuditResult(
                        is_confirmed=True,
                        proof_quote=effective_proof or "Подтверждено визуальной моделью",
                        audit_reason=reason,
                        is_captcha=False,
                        confidence=conf or 9
                    )
                else:
                    logger(f"[Visual Proof Audit] Визуальное подтверждение отправки не найдено ({reason})")
                    return SubmissionAuditResult(
                        is_confirmed=False,
                        proof_quote="None",
                        audit_reason=reason,
                        is_captcha=False,
                        confidence=conf,
                        is_pending=is_pend
                    )

        except Exception as e_v:
            logger(f"[Visual Proof Audit] Ошибка Vision-модели: {e_v}. Запускаем смысловой текстовый аудит...")

    if text_model and (len(text_sample) >= 20 or eff_new_texts):
        t_prompt = f"""You are a strict, objective QA auditor verifying whether a job application was GENUINELY AND SUCCESSFULLY SUBMITTED (or ALREADY APPLIED previously) based on the website DOM and modal text state.

PAGE URL: {page_url}
PAGE TITLE: {page_title}
{diff_text_block}PAGE TEXT CONTENT:
{text_sample[:2500]}

CRITICAL RULES (LANGUAGE AGNOSTIC):
1. HOW JOB BOARDS CONFIRM SUBMISSION vs DUPLICATE REJECTION:
   - Many job boards confirm submission by transitioning the vacancy page into an **applied state** (applied badge/status, link to view the application/chat, or secondary option to apply with a different resume) rather than a "Thank You" screen. When the vacancy page shows that an application is active/submitted, set `is_genuinely_submitted=true` and `is_already_applied=false`.
   - Set `is_already_applied=true` (with `is_genuinely_submitted=false`, `has_validation_errors=false`) ONLY when the page or NEWLY APPEARED TEXT explicitly informs about a duplicate/previous application (e.g. rejecting a repeat submission on an open form). Quote it in `proof_evidence`.
2. FALSE SUCCESS / BLOCKERS (MUST return is_genuinely_submitted=false):
   - CAPTCHA / BOT CHALLENGE: Prompts asking to enter text from picture ('Пройдите капчу', 'Текст с картинки', 'Enter captcha'), solve puzzles, select images, or human verification checkboxes. If present, set is_captcha_active=true.
   - FORM STILL ACTIVE: Dialog or form is still waiting for input, submission, or next step button click (note: post-submission status links/buttons like 'Открыть отклик', 'Посмотреть отклик', 'View application', 'Open application' mean ALREADY submitted, NOT an active unsubmitted form; also do NOT ignore explicit confirmation or already-applied messages in NEWLY APPEARED TEXT even if buttons remain visible). If a button/spinner indicates submission is currently in progress (e.g. 'Sending...', 'Отправляем...'), set is_submission_pending=true.
   - VALIDATION ERRORS: Missing required fields, error alerts.
   - PROFILE SETTINGS: Requests to change resume visibility or accept policy.
3. GENUINE SUCCESS (ONLY return is_genuinely_submitted=true if):
   - Clear unambiguous confirmation phrase that the application/resume was received, registered, or sent (e.g. 'Вы откликнулись', 'Отклик отправлен', 'Открыть отклик', 'Посмотреть отклик', 'Мой отклик', 'Application submitted', 'Thank you for applying', 'View application', 'Open application', 'Bewerbung eingegangen').
   - You MUST quote the exact text from the page in 'proof_evidence'. If there is no real quote, return 'None' and false.

Respond strictly in valid JSON:
{{
  "is_genuinely_submitted": true | false,
  "is_already_applied": true | false,
  "is_submission_pending": true | false,
  "is_captcha_active": true | false,
  "captcha_type": "text_image" | "checkbox" | "image_select" | "slider" | "turnstile" | "none",
  "confidence": <integer 1 to 10>,
  "proof_evidence": "<exact quote confirming submission or already applied, or 'None'>",
  "has_validation_errors": true | false,
  "reason": "<explanation in Russian>"
}}"""

        try:
            t_resp = safe_chat_completion(
                client=client,
                model=text_model,
                messages=[
                    {"role": "system", "content": "You are a strict QA auditor. Output valid JSON only."},
                    {"role": "user", "content": t_prompt}
                ],
                temperature=0.1,
                max_tokens=500,
                task_name="text_proof_audit"
            )
            t_data = parse_general_json(t_resp.choices[0].message.content)
            if t_data and isinstance(t_data, dict):
                is_sub = bool(t_data.get("is_genuinely_submitted"))
                is_already = bool(t_data.get("is_already_applied"))
                is_pend = bool(t_data.get("is_submission_pending"))
                is_cap = bool(t_data.get("is_captcha_active"))
                cap_type = str(t_data.get("captcha_type", "none")).strip().lower()
                conf = int(t_data.get("confidence", 0))
                proof = str(t_data.get("proof_evidence", "")).strip()
                reason = str(t_data.get("reason", "")).strip()
                has_errs = bool(t_data.get("has_validation_errors"))

                if is_cap or (cap_type and cap_type != "none"):
                    if _verify_captcha_against_dom(page, cap_type, logger=logger):
                        logger(f"[Текстовый аудит] Капча ({cap_type}): {reason}")
                        return SubmissionAuditResult(
                            is_confirmed=False,
                            proof_quote="None",
                            audit_reason=f"Капча на странице ({cap_type}): {reason}",
                            is_captcha=True,
                            captcha_type=cap_type if cap_type != "none" else "text_image",
                            confidence=conf,
                            has_validation_errors=has_errs
                        )
                    is_cap = False
                    cap_type = "none"
                    reason = "Форма/страница активна, виджетов капчи в DOM не обнаружено"

                effective_proof = proof if (proof and proof.lower() != "none" and len(proof) >= 3) else ""

                if is_already and not is_cap and (effective_proof or conf >= 7):
                    logger(f"[Text Proof Audit] Обнаружено уведомление о повторном отклике: '{effective_proof}' ({reason})")
                    return SubmissionAuditResult(
                        is_confirmed=False,
                        proof_quote=effective_proof or "Вы уже откликались ранее",
                        audit_reason=reason or "Отклик уже был отправлен ранее",
                        is_captcha=False,
                        confidence=conf or 9,
                        is_already_applied=True,
                    )

                if is_sub and not is_cap and not has_errs and (effective_proof or conf >= 7):
                    proof_msg = f"'{effective_proof}'" if effective_proof else reason
                    logger(f"[Текстовый аудит] Подтверждено ({conf or 9}/10): {proof_msg}")
                    return SubmissionAuditResult(
                        is_confirmed=True,
                        proof_quote=effective_proof or "Подтверждено текстовой моделью",
                        audit_reason=reason,
                        is_captcha=False,
                        confidence=conf or 9
                    )

                return SubmissionAuditResult(
                    is_confirmed=False,
                    proof_quote="None",
                    audit_reason=reason,
                    is_captcha=False,
                    confidence=conf,
                    has_validation_errors=has_errs,
                    is_pending=is_pend
                )

        except Exception as e_t:
            logger(f"[Text Proof Audit] Ошибка: {e_t}")

    return SubmissionAuditResult(
        is_confirmed=False,
        proof_quote="None",
        audit_reason="Отсутствуют визуальные или семантические доказательства успешной отправки",
        is_captcha=False,
        confidence=0
    )


def advise_stuck_agent_visually(
    page,
    client,
    vision_model: Optional[str] = None,
    failed_context: str = "",
    logger=print,
    dom_state_summary: str = "",
) -> str:
    """
    Визуальный советник для ReAct-агента при зацикливании (stagnation >= 2 шагов без прогресса):
    делает снимок текущего экрана и с помощью Vision AI объясняет текстовой модели,
    что визуально мешает на форме (открытый выпадающий список, скрытый чекбокс, ошибка валидации,
    пустое обязательное поле, кнопка отправки) и какое конкретно действие нужно сделать дальше.
    """
    if not vision_model or vision_model.lower() == "auto":
        from ats.captcha_solver import resolve_vision_model
        vision_model = resolve_vision_model(client=client)

    if not client or not vision_model:
        return ""

    try:
        from core.browser_resilience import wait_for_visual_settle
        wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2500)
    except Exception:
        pass

    try:
        from core.browser_streamer import capture_page_screenshot
        use_full_page = False
        try:
            doc_h = int(page.evaluate(
                "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
            ) or 0)
            use_full_page = 0 < doc_h <= 1800
        except Exception:
            use_full_page = False
        screenshot_bytes = (
            capture_page_screenshot(page, type="png", full_page=True)
            if use_full_page
            else capture_page_screenshot(page, type="png")
        )
        if not screenshot_bytes:
            return ""
        b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)
    except Exception:
        return ""

    alert_block = ""
    err_b64_img: Optional[str] = None
    try:
        dom_meta = page.evaluate(
            """() => {
                const isVis = (el) => {
                    const r = el.getBoundingClientRect();
                    const cs = window.getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
                };
                const vh = window.innerHeight || 800;
                const sy = window.scrollY || window.pageYOffset || 0;
                const alerts = [];
                let errScrollY = null;
                document.querySelectorAll('[role="alert"], [aria-invalid="true"], [class*="error" i]').forEach(el => {
                    if (!isVis(el)) return;
                    const t = (el.innerText || '').trim();
                    if (!t || t.length > 300) return;
                    const r = el.getBoundingClientRect();
                    if (!alerts.some(x => x.text === t.slice(0, 120))) alerts.push({text: t.slice(0, 120)});
                    if (errScrollY === null && (r.top < 0 || r.top > vh - 50)) {
                        errScrollY = Math.max(0, Math.round(sy + r.top - 120));
                    }
                });
                return {alerts: alerts.slice(0, 6), errScrollY};
            }"""
        )
        if isinstance(dom_meta, dict):
            errs = dom_meta.get("alerts") or []
            if errs:
                alert_block = (
                    "\n[VISIBLE VALIDATION ERRORS IN DOM]:\n" + "\n".join(f"- {e.get('text')}" for e in errs)
                )
            err_scroll_y = dom_meta.get("errScrollY")
            if err_scroll_y is not None:
                prev_scroll_y = page.evaluate("() => window.scrollY || window.pageYOffset || 0")
                try:
                    page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", int(err_scroll_y))
                    page.wait_for_timeout(200)
                    err_bytes = capture_page_screenshot(page, type="png")
                    if err_bytes:
                        err_b64_img = prepare_high_quality_screenshot_b64(err_bytes)
                except Exception:
                    pass
                finally:
                    try:
                        page.evaluate("(top) => window.scrollTo({top, behavior: 'auto'})", int(prev_scroll_y or 0))
                        page.wait_for_timeout(120)
                    except Exception:
                        pass
    except Exception:
        pass

    dom_truth_block = (
        f"\nDOM GROUND TRUTH (do NOT claim already-filled/checked fields are empty unless a visible validation error is shown on them):\n{dom_state_summary}\n"
        if dom_state_summary
        else ""
    )

    v_prompt = f"""You are a visual co-pilot advising a stuck web form automation agent.
Recent failed/stagnant attempts by the agent:
{failed_context or 'Multiple steps without progress.'}
{dom_truth_block}
Look closely at the screenshot and concisely diagnose:
1. Is an open dropdown/popup/modal covering the form or waiting for selection/Escape?
2. Which required fields, dropdowns (e.g. phone country code), or consent checkboxes are ACTUALLY still empty/unchecked or showing an error (like character limit overflow)?
3. Are there visible validation error messages, an unsolved CAPTCHA checkbox, or an ENABLED vs DISABLED Submit button?
4. What exact next action should the agent take (in 2-3 clear sentences — if all fields are valid and Submit is enabled, tell it to click Submit immediately)?

Reply with plain concise text (no markdown headers)."""

    user_content: List[Dict[str, Any]] = [
        {"type": "text", "text": v_prompt + alert_block},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}},
    ]
    if err_b64_img:
        user_content.append(
            {"type": "text", "text": "Image 2 shows the area of the page with the visible validation error(s) from the DOM list (may be scrolled outside the main viewport)."}
        )
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{err_b64_img}"}}
        )

    try:
        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are an objective visual web debugging co-pilot."},
                {
                    "role": "user",
                    "content": user_content,
                },
            ],
            temperature=0.1,
            max_tokens=500,
            retries=1,
            task_name="stuck_agent_vision_advice",
            reasoning_effort="none",
        )
        msg_adv = resp.choices[0].message
        advice = (msg_adv.content or "").strip() or (getattr(msg_adv, "reasoning_content", "") or "").strip()
        if advice:
            logger(f"[Vision Advisor] Подсказка застрявшему агенту: {advice[:160]}")
        return advice
    except Exception as e_adv:
        logger(f"[Vision Advisor] Ошибка Vision-подсказки: {e_adv}")
        return ""


def verify_hh_unread_filter_visually(
    page,
    client,
    expected_enabled: bool = True,
    vision_model: Optional[str] = None,
    logger=print,
) -> Dict[str, Any]:
    """
    Визуально подтверждает через Vision AI, что фильтр/галочка «Только непрочитанные»
    на hh.ru/chat находится в нужном состоянии (включена или выключена) и ничто не перекрывает её.
    """
    if not vision_model or str(vision_model).lower() == "auto":
        try:
            from ats.captcha_solver import resolve_vision_model
            vision_model = resolve_vision_model(client=client)
        except Exception:
            vision_model = None

    if not client or not vision_model:
        return {
            "checked": False,
            "confirmed": None,
            "checkbox_visible": None,
            "is_unread_checkbox_checked": None,
            "blocking_overlay": False,
            "reason": "Клиент LLM или Vision-модель недоступны",
        }

    try:
        from core.browser_resilience import wait_for_visual_settle
        wait_for_visual_settle(page, min_quiet_ms=200, max_wait_ms=2000)
    except Exception:
        pass

    try:
        from core.browser_streamer import capture_page_screenshot
        screenshot_bytes = capture_page_screenshot(page, type="png")
        if not screenshot_bytes:
            return {
                "checked": False,
                "confirmed": None,
                "checkbox_visible": None,
                "is_unread_checkbox_checked": None,
                "blocking_overlay": False,
                "reason": "Не удалось получить скриншот страницы",
            }
        b64_img = prepare_high_quality_screenshot_b64(screenshot_bytes)
    except Exception as e_ss:
        return {
            "checked": False,
            "confirmed": None,
            "checkbox_visible": None,
            "is_unread_checkbox_checked": None,
            "blocking_overlay": False,
            "reason": f"Ошибка создания скриншота: {e_ss}",
        }

    expected_state_desc = (
        "CHECKED / ENABLED (active checkmark inside the checkbox box, filtering only unread chats)"
        if expected_enabled
        else "UNCHECKED / DISABLED (empty checkbox box, showing all chats)"
    )

    v_prompt = f"""You are a strict visual QA inspector checking the HeadHunter (hh.ru/chat) messenger interface.
Look closely at the top-left area of the chat list panel where the filter checkbox «Только непрочитанные» ("Only unread") is located, as well as the chat list below it.

EXPECTED STATE FOR «Только непрочитанные»:
{expected_state_desc}

Determine carefully from the screenshot:
1. Is the «Только непрочитанные» filter/checkbox visible on screen? (`checkbox_visible`)
2. Is the «Только непрочитанные» checkbox VISUALLY checked (filled/colored box with a checkmark icon inside)? (`is_unread_checkbox_checked`)
   - An empty/white/outlined square without a checkmark means `is_unread_checkbox_checked=false`.
   - A colored/filled square with a checkmark means `is_unread_checkbox_checked=true`.
3. Is there any modal popup, cookie banner, or captcha blocking the chat list / filter? (`blocking_overlay`)
4. Does the visible state match the expected state (`is_unread_checkbox_checked == {str(expected_enabled).lower()}` and `checkbox_visible == true` and `blocking_overlay == false`)? (`confirmed`)

Respond strictly in valid JSON:
{{
  "checkbox_visible": true | false,
  "is_unread_checkbox_checked": true | false,
  "blocking_overlay": true | false,
  "confirmed": true | false,
  "reason": "<concise explanation in Russian>"
}}"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are an objective visual UI inspector. Output strictly valid JSON."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": v_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}},
                    ],
                },
            ],
            temperature=0.1,
            max_tokens=500,
            retries=1,
            task_name="hh_unread_filter_vision_check",
        )
        raw_content = resp.choices[0].message.content or ""
        data = parse_general_json(raw_content)
        if not data or not isinstance(data, dict):
            return {
                "checked": False,
                "confirmed": None,
                "checkbox_visible": None,
                "is_unread_checkbox_checked": None,
                "blocking_overlay": False,
                "reason": "Некорректный JSON от Vision-модели",
            }

        checkbox_visible = bool(data.get("checkbox_visible", True))
        is_checked = bool(data.get("is_unread_checkbox_checked", False))
        blocking_overlay = bool(data.get("blocking_overlay", False))
        reason = str(data.get("reason") or "").strip()
        confirmed = bool(
            checkbox_visible
            and not blocking_overlay
            and (is_checked == bool(expected_enabled))
            and bool(data.get("confirmed", True))
        )
        if confirmed:
            logger(f"[Vision Filter Audit] Подтверждено: «Только непрочитанные» = {expected_enabled} ({reason})")
        else:
            logger(
                f"[Vision Filter Audit] Не подтверждено: ожидалось={expected_enabled}, "
                f"видимо={checkbox_visible}, отмечено={is_checked}, перекрыто={blocking_overlay} ({reason})"
            )
        return {
            "checked": True,
            "confirmed": confirmed,
            "checkbox_visible": checkbox_visible,
            "is_unread_checkbox_checked": is_checked,
            "blocking_overlay": blocking_overlay,
            "reason": reason,
        }
    except Exception as e_vis:
        logger(f"[Vision Filter Audit] Ошибка Vision-проверки фильтра: {e_vis}")
        return {
            "checked": False,
            "confirmed": None,
            "checkbox_visible": None,
            "is_unread_checkbox_checked": None,
            "blocking_overlay": False,
            "reason": f"Ошибка Vision-проверки: {e_vis}",
        }


def verify_hh_resume_boost_visually(
    page,
    client,
    vision_model: Optional[str] = None,
    page_context: str = "home_after_click",
    logger=print,
    screenshot_bytes: Optional[bytes] = None,
) -> Dict[str, Any]:
    """
    Визуально проверяет через Vision AI состояние поднятия резюме на HeadHunter
    (главная hh.ru — левый столбец / тост-уведомление, либо профиль hh.ru/applicant/profile/me — блок «Мои резюме»).
    Извлекает статус ('boosted' | 'cooldown_active' | 'can_boost' | 'blocked_or_error' | 'unknown')
    и, если видно на экране, время до следующего поднятия (в минутах или точное HH:MM).
    """
    if not vision_model or str(vision_model).lower() == "auto":
        try:
            from ats.captcha_solver import resolve_vision_model
            vision_model = resolve_vision_model(client=client)
        except Exception:
            vision_model = None

    if not client or not vision_model:
        return {
            "checked": False,
            "status": "unknown",
            "confirmed_boosted": None,
            "next_boost_in_minutes": None,
            "next_boost_time_hhmm": None,
            "blocking_overlay": False,
            "reason": "Клиент LLM или Vision-модель недоступны",
        }

    raw_bytes = screenshot_bytes
    if raw_bytes is None:
        try:
            from core.browser_resilience import wait_for_visual_settle
            wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2500)
        except Exception:
            pass
        try:
            from core.browser_streamer import capture_page_screenshot
            raw_bytes = capture_page_screenshot(page, type="png")
        except Exception as e_ss:
            return {
                "checked": False,
                "status": "unknown",
                "confirmed_boosted": None,
                "next_boost_in_minutes": None,
                "next_boost_time_hhmm": None,
                "blocking_overlay": False,
                "reason": f"Ошибка создания скриншота: {e_ss}",
            }

    if not raw_bytes:
        return {
            "checked": False,
            "status": "unknown",
            "confirmed_boosted": None,
            "next_boost_in_minutes": None,
            "next_boost_time_hhmm": None,
            "blocking_overlay": False,
            "reason": "Не удалось получить скриншот страницы",
        }

    b64_img = prepare_high_quality_screenshot_b64(raw_bytes)

    v_prompt = f"""You are a strict visual QA inspector verifying the HeadHunter (hh.ru) resume boost ("Поднять в поиске") state.
Inspection context: {page_context}

Look closely at:
- On hh.ru homepage: the LEFT sidebar cards (e.g. "Поднимите резюме в поиске / Поднять" vs "Вы подняли резюме / В следующий раз можно будет через N часа / Поднимать автоматически") AND any green/white toast notification at the top-right (e.g. "Готово, вы подняли резюме / Поднять снова можно через 4 часа").
- On hh.ru/applicant/profile/me ("Мои резюме"): under each resume card, whether there is an active blue link "Поднять в поиске" OR a grey inactive cooldown label like "Поднять в 19:39".
- Also check whether any CAPTCHA, login wall, error banner, or blocking modal popup obstructs the page.

Classify the visible state strictly into one of:
1. "boosted" (`confirmed_boosted=true`): A fresh boost confirmation toast is visible ("Готово, вы подняли резюме") AND/OR the sidebar shows "Вы подняли резюме" with a cooldown, OR all resumes on the profile page show cooldown times ("Поднять в HH:MM") with no active "Поднять в поиске" button.
2. "cooldown_active" (`confirmed_boosted=true`): No fresh toast, but the page clearly indicates resumes were already boosted and are on cooldown (left card "Вы подняли резюме / В следующий раз можно будет через ..." with "Поднимать автоматически", or profile cards showing "Поднять в HH:MM" and no active "Поднять в поиске").
3. "can_boost" (`confirmed_boosted=false`): An active boost call-to-action is still available (left card "Поднимите резюме в поиске" with "Поднять", or one or more active "Поднять в поиске" buttons under resumes on the profile page).
4. "blocked_or_error" (`confirmed_boosted=false`): CAPTCHA, error alert, login wall, or blocking modal/popup prevents viewing or boosting.
5. "unknown" (`confirmed_boosted=false`): Cannot tell from the screenshot.

Also extract cooldown timing ONLY if explicitly visible on screen:
- `next_boost_in_minutes`: integer total minutes if a relative duration is shown (e.g. "через 4 часа" -> 240, "через 3 часа" -> 180, "через 1 час 30 минут" -> 90, "через 45 минут" -> 45), else null.
- `next_boost_time_hhmm`: exact 24-hour "HH:MM" string if a clock time is shown (e.g. "Поднять в 19:39" -> "19:39"), else null.

Respond strictly in valid JSON:
{{
  "status": "boosted" | "cooldown_active" | "can_boost" | "blocked_or_error" | "unknown",
  "confirmed_boosted": true | false,
  "next_boost_in_minutes": <integer or null>,
  "next_boost_time_hhmm": "<HH:MM or null>",
  "blocking_overlay": true | false,
  "reason": "<concise explanation in Russian>"
}}"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=vision_model,
            messages=[
                {"role": "system", "content": "You are an objective visual UI inspector. Output strictly valid JSON."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": v_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_img}"}},
                    ],
                },
            ],
            temperature=0.1,
            max_tokens=500,
            retries=1,
            task_name="hh_resume_boost_vision_check",
            reasoning_effort="none",
        )
        raw_content = resp.choices[0].message.content or ""
        data = parse_general_json(raw_content)
        if not data or not isinstance(data, dict):
            return {
                "checked": False,
                "status": "unknown",
                "confirmed_boosted": None,
                "next_boost_in_minutes": None,
                "next_boost_time_hhmm": None,
                "blocking_overlay": False,
                "reason": "Некорректный JSON от Vision-модели",
            }

        status = str(data.get("status") or "unknown").strip().lower()
        if status not in ("boosted", "cooldown_active", "can_boost", "blocked_or_error", "unknown"):
            status = "unknown"
        blocking_overlay = bool(data.get("blocking_overlay", False))
        confirmed_boosted = bool(
            data.get("confirmed_boosted", False)
            and status in ("boosted", "cooldown_active")
            and not blocking_overlay
        )
        raw_mins = data.get("next_boost_in_minutes")
        next_mins: Optional[int] = None
        if raw_mins is not None and not isinstance(raw_mins, bool):
            try:
                m_val = int(round(float(raw_mins)))
                if 1 <= m_val <= 720:
                    next_mins = m_val
            except Exception:
                next_mins = None

        raw_hhmm = str(data.get("next_boost_time_hhmm") or "").strip()
        next_hhmm: Optional[str] = None
        m_hhmm = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw_hhmm)
        if m_hhmm:
            next_hhmm = f"{int(m_hhmm.group(1)):02d}:{m_hhmm.group(2)}"

        reason = str(data.get("reason") or "").strip()
        logger(
            f"[Vision Boost Audit] status={status}, confirmed={confirmed_boosted}, "
            f"in_min={next_mins}, hhmm={next_hhmm} ({reason})"
        )
        return {
            "checked": True,
            "status": status,
            "confirmed_boosted": confirmed_boosted,
            "next_boost_in_minutes": next_mins,
            "next_boost_time_hhmm": next_hhmm,
            "blocking_overlay": blocking_overlay,
            "reason": reason,
        }
    except Exception as e_vis:
        logger(f"[Vision Boost Audit] Ошибка Vision-проверки поднятия резюме: {e_vis}")
        return {
            "checked": False,
            "status": "unknown",
            "confirmed_boosted": None,
            "next_boost_in_minutes": None,
            "next_boost_time_hhmm": None,
            "blocking_overlay": False,
            "reason": f"Ошибка Vision-проверки: {e_vis}",
        }
