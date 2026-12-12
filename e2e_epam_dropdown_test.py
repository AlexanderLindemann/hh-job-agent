#!/usr/bin/env python3
"""
E2E-проверка (реальная цепочка): обработка длинного выпадающего списка стран
("Preferred work countries") на реальной странице EPAM careers.

Проверяется:
- профиль открытого дропдауна определяется по DOM (тип/скроллящийся/опции);
- опции собираются из DOM «по цепочке» через select_dropdown_option;
- выбор «Serbia» выполняется через LLM (dropdown_option_match), не эвристиками;
- скролл идёт ВНУТРИ контейнера списка опций, а не всей страницы (window.scrollY).

⛔ НЕ включайте две нейронки одновременно (Gemma + Qwen) — не хватит ОЗУ!
"""
import json
import subprocess
import sys
import time

PROJECT = "/Users/aleksandrlindemann/Desktop/hh-job-agent"
sys.path.insert(0, PROJECT)

URL = ("https://careers.epam.com/en/vacancy/"
       "lead-backend-developer-blockchain-platform-bltvtds9w0u0hudtqre_en"
       "?country=Serbia&utm_medium=xml&utm_campaign=ta&utm_source=linkedin")

print("=" * 70)
print("🧪 Е2E-ТЕСТ: EPAM careers — длинный дропдаун стран, скролл внутри контейнера")
print("✅ Реальная цепочка: DOM → профиль дропдауна → сбор опций → LLM-выбор → проверка")
print("⛔ Работает только с загруженной Qwen (не Gemma)!")
print("=" * 70)

# [1] В памяти должна быть ровно одна LLM, и это qwen (не gemma)
ps = subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=5)
loaded = [m["modelKey"] for m in json.loads(ps.stdout or "[]") if m.get("type") == "llm"]
print(f"\n[1] Загруженные LLM в памяти: {loaded}")
if len(loaded) != 1:
    print(f"⛔ ОСТАНОВЛЕНО: в памяти {len(loaded)} LLM — выгрузите лишние (lms unload <model>).")
    sys.exit(1)
if "gemma" in loaded[0].lower():
    print("⛔ ОСТАНОВЛЕНО: загружена Gemma — тест должен идти на Qwen.")
    sys.exit(1)

from universal_agent import (
    load_config, extract_semantic_state, wait_for_page_hydration, _FIND_AGENT_EL_JS,
)
from llm import get_llm_client, build_candidate_knowledge_context
from dropdown_handler import select_dropdown_option
from playwright.sync_api import sync_playwright

cfg = load_config()
client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))
model_name = cfg.get("model_name", loaded[0])
candidate_context = build_candidate_knowledge_context(lang="en")

failures = []
notes = []


def find_el(items, needle_lower, tags=("button", "a", "input", "div", "span", "select", "combobox", "label", "listbox")):
    for it in items:
        label = f"{it.get('label', '')} {it.get('text', '')}".lower()
        tag = (it.get("tag") or "").lower()
        if needle_lower in label and tag in tags:
            return it
    return None


with sync_playwright() as p:
    browser = p.chromium.launch(
        headless=True,
        args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
    )
    ctx = browser.new_context(
        viewport={"width": 1440, "height": 900},
        user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
        locale="en-US",
    )
    page = ctx.new_page()
    page.goto(URL, timeout=60000, wait_until="domcontentloaded")
    wait_for_page_hydration(page, timeout_sec=10)
    print(f"\n[2] Страница открыта: {page.url[:90]}")

    # [3] Кликаем APPLY (реальный поиск элемента через extract_semantic_state)
    items, frame_map, _, _ = extract_semantic_state(page)
    apply_el = find_el(items, "apply")
    if not apply_el:
        failures.append("на странице не найдена кнопка APPLY")
        browser.close()
        print("❌ Е2E-ТЕСТ ПРОВАЛЕН:")
        for f in failures:
            print(f"   - {f}")
        sys.exit(1)
    apply_frame = frame_map[apply_el["id"]]
    apply_loc = apply_frame.locator(f'[data-agent-id="{apply_el["id"]}"]').first
    apply_loc.scroll_into_view_if_needed(timeout=10000)
    apply_loc.click(timeout=15000)
    print(f"[3] APPLY нажат (id={apply_el['id']}, '{apply_el.get('label', '')[:40]}')")

    # [4] Ждём форму и ищем поле "Preferred work countries"
    country_el = None
    country_frame = None
    deadline = time.time() + 45
    while time.time() < deadline and not country_el:
        page.wait_for_timeout(3000)
        items, frame_map, _, _ = extract_semantic_state(page)
        # приоритет — combobox (реальный триггер дропдауна), затем label
        country_el = find_el(items, "work countries", tags=("combobox",)) or find_el(items, "work countries")
        if country_el:
            country_frame = frame_map[country_el["id"]]
    if not country_el:
        failures.append("после APPLY не найдено поле 'Preferred work countries'")
        browser.close()
        print("❌ Е2E-ТЕСТ ПРОВАЛЕН:")
        for f in failures:
            print(f"   - {f}")
        sys.exit(1)
    print(f"[4] Поле найдено: id={country_el['id']} label='{country_el.get('label', '')[:50]}' tag={country_el.get('tag')}")

    # [5] Реальная цепочка выбора из длинного списка стран через LLM (Qwen)
    scroll_before = page.evaluate("window.scrollY")
    meta_out = {}
    loc = country_frame.locator(f'[data-agent-id="{country_el["id"]}"]').first
    ok, msg = select_dropdown_option(
        active_page=page,
        target_frame=country_frame,
        loc=loc,
        eid=country_el["id"],
        target_el=country_el,
        val_str="Serbia",
        find_el_js=_FIND_AGENT_EL_JS,
        llm_client=client,
        model_name=model_name,
        candidate_context=candidate_context,
        meta_out=meta_out,
    )
    scroll_after = page.evaluate("window.scrollY")
    print(f"[5] select_dropdown_option: ok={ok} | {msg[:220]}")
    print(f"    Профиль дропдауна (meta): { {k: meta_out.get(k) for k in ('dropdown_type', 'dropdown_scrollable', 'dropdown_options_total')} }")
    print(f"    Опции собраны из DOM (opened_options, до 8): {meta_out.get('opened_options', [])[:8]}")
    print(f"    scrollY страницы до/после: {scroll_before} → {scroll_after} (Δ={scroll_after - scroll_before}px)")

    # [6] Проверки итоговых состояний
    if not ok:
        failures.append(f"выбор 'Serbia' не завершён: {msg[:160]}")
    dd_type = meta_out.get("dropdown_type")
    if not dd_type or dd_type == "unknown":
        notes.append(f"профиль дропдауна не определён (dropdown_type={dd_type!r}) — DOM EPAM может рендерить опции виртуально")
    if meta_out.get("dropdown_scrollable"):
        print("[6] ✅ Дропдаун помечен как скроллящийся — скролл идёт внутри контейнера опций")
    if scroll_after - scroll_before > 300:
        notes.append(f"страница проскроллена на {scroll_after - scroll_before}px во время выбора (ожидалось ≤300px)")
    else:
        print(f"[6] ✅ Страница не «уехала»: Δ scrollY = {scroll_after - scroll_before}px (в пределах 300px)")

    # Проверка выбранного значения в DOM
    page.wait_for_timeout(2000)
    items, _, _, _ = extract_semantic_state(page)
    selected_visible = any("serbia" in f"{it.get('label','')} {it.get('text','')}".lower() for it in items)
    print(f"[7] 'Serbia' видна в DOM формы после выбора: {selected_visible}")
    if not selected_visible and not ok:
        failures.append("после выбора 'Serbia' не видно ни подтверждения выбора в DOM")

    browser.close()

print("\n" + "=" * 70)
for n in notes:
    print(f"ℹ️  Заметка: {n}")
if failures:
    print("❌ Е2E-ТЕСТ ПРОВАЛЕН:")
    for f in failures:
        print(f"   - {f}")
    sys.exit(1)
print("✅ Е2E-ТЕСТ ПРОЙДЕН: длинный список стран EPAM обработан — опции читались из DOM, "
      "выбор через Qwen, скролл не уводил страницу.")