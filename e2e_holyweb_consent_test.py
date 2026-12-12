#!/usr/bin/env python3
"""
E2E-проверка (реальная цепочка): Holyweb/Huntflow ATS — согласие на обработку
перс. данных и отклик на вакансию https://holyweb.huntflow.io/vacancy/senior-java-kotlin-developer-1

Регрессия бага: `_safe_blur_element` диспатчил синтетический 'change' после TOGGLE_CHECK.
Vue-форма Huntflow трактует синтетический change как пользовательское действие и ОТКАТЫВАЛО
реально отмеченный consent-чекбокс обратно в unchecked — сабмит отклонялся с
«Пожалуйста, заполните все обязательные поля формы корректно», хотя DOM-верификация
(`el.checked=true`) и Vision подтверждали «отмечен».

Проверяется реальная цепочка продакшн-скиллов (ats_action_skills):
- TEXT_FILL всех полей формы (name/surname/phone/email + letter + resume url);
- UPLOAD_CV прикрепления резюме;
- TOGGLE_CHECK consent-чекбокса: execute_toggle_check -> DONE, состояние держится
  после blur-обработки (не откатывается фреймворком), повторный toggle -> SKIPPED;
- сабмит проходит валидацию (без «заполните все обязательные поля»).

⚠️ ВНИМАНИЕ: по умолчанию тест отправляет РЕАЛЬНЫЙ отклик на Holyweb
(каждый прогон создаёт новый отклик). Для безопасного dry-run без сабмита:
    .venv/bin/python e2e_holyweb_consent_test.py --no-submit

LLM-инференс в этом тесте НЕ используется (только Playwright + продакшн-скиллы),
поэтому проверка `lms ps` (AGENTS.md §3) здесь не применяется.
"""
import sys
import time

PROJECT = "/Users/aleksandrlindemann/Desktop/hh-job-agent"
sys.path.insert(0, PROJECT)

from playwright.sync_api import sync_playwright

from ats_action_skills import (
    execute_text_fill,
    execute_toggle_check,
    execute_upload_cv,
    _is_toggle_checked_in_dom,
)
from universal_agent import _FIND_AGENT_EL_JS

URL = "https://holyweb.huntflow.io/vacancy/senior-java-kotlin-developer-1"
CV = PROJECT + "/profiles/profile_2/cv/CV_ru.pdf"

NO_SUBMIT = "--no-submit" in sys.argv

failures = []


def check(cond, msg):
    if cond:
        print(f"  ✅ {msg}")
    else:
        print(f"  ❌ {msg}")
        failures.append(msg)


def annotate(page, selector, eid):
    """Аннотация элемента data-agent-id по структурному селектору (type/name атрибуты)."""
    ok = page.evaluate(
        """([sel, eid]) => {
            const el = document.querySelector(sel);
            if (!el) return false;
            el.setAttribute('data-agent-id', String(eid));
            return true;
        }""",
        [selector, eid],
    )
    return bool(ok)


def el_dict(page, selector):
    """Минимальный target_el из структурных атрибутов DOM для execute_* скиллов."""
    return page.evaluate(
        """(sel) => {
            const el = document.querySelector(sel);
            if (!el) return null;
            return {
                tag: (el.tagName || '').toLowerCase(),
                type: el.getAttribute('type') || '',
                label: el.getAttribute('name') || el.getAttribute('placeholder') || '',
                placeholder: el.getAttribute('placeholder') || '',
            };
        }""",
        selector,
    )


def fill_field(page, selector, eid, value, action_name="TEXT_FILL"):
    d = el_dict(page, selector)
    if d is None:
        check(False, f"поле {selector} не найдено")
        return
    loc = page.locator(selector).first
    res = execute_text_fill(
        page, page.main_frame, loc, eid, d, value,
        find_el_js=_FIND_AGENT_EL_JS, url=URL, action_name=action_name,
    )
    check(res.status == "DONE", f"{action_name} '{selector}' -> {res.status} ({res.strategy_id})")
    return res


def run():
    print("=" * 70)
    print("🧪 E2E: Holyweb/Huntflow — consent чекбокс не откатывается, сабмит проходит")
    print(f"🔗 {URL}")
    print(f"⚠️  Режим: {'DRY-RUN (сабмит НЕ кликается)' if NO_SUBMIT else 'LIVE — уйдёт РЕАЛЬНЫЙ отклик!'}")
    print("=" * 70)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, channel="chromium")
        ctx = browser.new_context(locale="ru-RU", viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        page.locator("text=Откликнуться").first.click(timeout=5000)
        page.wait_for_timeout(2500)

        # Аннотация элементов формы (структурные селекторы name/type)
        fields = [
            ('input[name="name"]', 1),
            ('input[name="surname"]', 2),
            ('input[name="phone"]', 3),
            ('input[name="email"]', 4),
            ('textarea[name="letter"]', 5),
            ('input[name="url"]', 6),
            ('input[type="file"]', 7),
            ('input[name="agreement"]', 16),
        ]
        annotated = {sel: annotate(page, sel, eid) for sel, eid in fields}
        check(all(annotated.values()), f"аннотация полей формы: {[s for s, ok in annotated.items() if not ok] or 'все найдены'}")

        print("\n[1] TEXT_FILL обязательных и опциональных полей (включая letter и resume url)")
        fill_field(page, 'input[name="name"]', 1, "Александр")
        fill_field(page, 'input[name="surname"]', 2, "Линдеманн")
        fill_field(page, 'input[name="phone"]', 3, "9505421842")
        fill_field(page, 'input[name="email"]', 4, "contact.lindemann@gmail.com")
        fill_field(page, 'textarea[name="letter"]', 5, "Здравствуйте! Заинтересован вакансией Senior Java/Kotlin Developer.")
        fill_field(page, 'input[name="url"]', 6, "https://example.com/resume")

        print("\n[2] UPLOAD_CV резюме через продакшн-скилл")
        d_file = el_dict(page, 'input[type="file"]')
        res = execute_upload_cv(page, page.main_frame, page.locator('input[type="file"]').first, 7, d_file, CV)
        # ATS после загрузки файла часто мутирует DOM -> продакшн-скилл штатно отдаёт DOM_CHANGED
        check(res.status in ("DONE", "DOM_CHANGED"), f"UPLOAD_CV -> {res.status} ({res.strategy_id})")
        page.wait_for_timeout(500)

        print("\n[3] TOGGLE_CHECK consent — ключевая проверка бага (реальная цепочка)")
        page.locator('input[name="agreement"]').scroll_into_view_if_needed()
        d_cb = el_dict(page, 'input[name="agreement"]')
        loc = page.locator('input[name="agreement"]')
        res = execute_toggle_check(
            page, page.main_frame, loc, 16, d_cb, want_checked=True,
            find_el_js=_FIND_AGENT_EL_JS, url=URL,
        )
        check(res.status == "DONE", f"TOGGLE_CHECK -> {res.status} ({res.strategy_id})")

        # Состояние НЕ должно откатиться синтетическим change после blur-обработки
        page.wait_for_timeout(1500)
        st = _is_toggle_checked_in_dom(page.main_frame, 16, _FIND_AGENT_EL_JS)
        check(st is True, "состояние чекбокса держится 1.5s после toggle (нет отката фреймворком)")

        # Повторный toggle на отмеченный чекбокс -> SKIPPED (уже отмечен)
        res2 = execute_toggle_check(
            page, page.main_frame, loc, 16, d_cb, want_checked=True,
            find_el_js=_FIND_AGENT_EL_JS, url=URL,
        )
        check(res2.status == "SKIPPED" and res2.strategy_id == "S0_already_checked",
              f"повторный TOGGLE_CHECK -> SKIPPED/S0_already_checked (получено {res2.status}/{res2.strategy_id})")

        if NO_SUBMIT:
            print("\n[4] DRY-RUN: сабмит пропускается (--no-submit)")
            browser.close()
            return

        print("\n[4] LIVE сабмит — уйдёт РЕАЛЬНЫЙ отклик на Holyweb")
        post_responses = []
        page.on("response", lambda r: post_responses.append((r.url, r.status)) if r.request.method == "POST" else None)
        page.locator("button", has_text="Откликнуться").last.click()
        page.wait_for_timeout(4000)

        body_text = page.inner_text("body").lower()
        rejected = "пожалуйста, заполните" in body_text
        accepted = any(s in body_text for s in ("отклик отправлен", "спасибо", "принят", "благодарим", "рассмотр"))
        api_ok = any("/response" in u and st == 200 for u, st in post_responses)
        check(not rejected, "валидация НЕ отклонила форму (нет «заполните все обязательные поля»)")
        check(accepted or api_ok, f"отклик принят (текст-подтверждение: {accepted}; POST /api response 200: {api_ok})")
        browser.close()


if __name__ == "__main__":
    t0 = time.time()
    run()
    if failures:
        print(f"\n💥 E2E FAIL ({len(failures)} проверок провалено за {time.time()-t0:.0f}s):")
        for f in failures:
            print(f"  - {f}")
        sys.exit(1)
    print(f"\n🎉 E2E PASS за {time.time()-t0:.0f}s")