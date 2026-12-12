#!/usr/bin/env python3
"""
E2E-проверка (реальная цепочка): плановый пропуск письма в Gmail при существующей
переписке помечается «ПРОПУЩЕНО» / «dismissed» и НЕ регистрируется как ошибка.

Адресат — welcome@loodsen.ru (у него уже есть переписка, поэтому реальный пропуск
произойдёт ДО открытия Compose: письмо не отправляется, тест безопасен).
"""
import json
import subprocess
import sys

PROJECT = "/Users/aleksandrlindemann/Desktop/hh-job-agent"
sys.path.insert(0, PROJECT)

print("=" * 70)
print("🧪 Е2E-ТЕСТ: пропуск Gmail-письма при существующей переписке")
print("✅ Тестировать локально безопасно: пропуск происходит до открытия Compose,")
print("   реальное письмо НЕ отправляется (адресат welcome@loodsen.ru уже в переписке).")
print("⛔ НЕ включайте две нейронки одновременно (Gemma + Qwen) — не хватит ОЗУ!")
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

import db
import deferred_agent

# [2] Снимок инцидентов до теста
incidents_before = {row["error_signature"] for row in db.get_error_incidents_for_matching(limit=200)}
print(f"\n[2] Инцидентов в БД до теста: {len(incidents_before)}")

# [3] Тестовый элемент очереди (реальная вставка в SQLite)
db.add_to_multichannel_queue(
    source="e2e_skip_test",
    channel_type="email",
    target="welcome@loodsen.ru",
    title="Senior Java developer",
    company="Лоция",
    cover_letter="Добрый день! Прошу рассмотреть мое резюме на позицию Java-разработчика.",
    score=8,
    lang="ru",
)
with db.get_connection() as conn:
    row = conn.execute(
        "SELECT id FROM multichannel_queue WHERE source = 'e2e_skip_test' ORDER BY id DESC LIMIT 1"
    ).fetchone()
q_id = row["id"] if row else None
print(f"\n[3] Тестовый элемент очереди создан: id={q_id}")
if not q_id:
    print("⛔ ОСТАНОВЛЕНО: не удалось найти созданный элемент очереди.")
    sys.exit(1)

# [4] Реальный запуск отложенной отправки (браузер Gmail + LLM-анализ переписки)
sent = deferred_agent.run_deferred_email(item_id=q_id)
print(f"\n[4] run_deferred_email завершена, успешно отправлено: {sent}")

# [5] Проверки итоговых состояний
failures = []

item = db.get_queue_item_by_id(q_id)
q_status = item.get("status") if item else None
print(f"[5] Статус элемента очереди: {q_status}")
if q_status != "dismissed":
    failures.append(f"очередь: ожидался 'dismissed', получен '{q_status}'")

with db.get_connection() as conn:
    vac = conn.execute(
        "SELECT status, reason FROM vacancies WHERE url = ?",
        (f"mailto:welcome@loodsen.ru",),
    ).fetchone()
vac_status = vac["status"] if vac else None
print(f"[6] Статус записи в журнале откликов (vacancies): {vac_status}")
if vac_status != "ПРОПУЩЕНО":
    failures.append(f"журнал: ожидался 'ПРОПУЩЕНО', получен '{vac_status}'")

incidents_after = {row["error_signature"] for row in db.get_error_incidents_for_matching(limit=200)}
new_incidents = incidents_after - incidents_before
print(f"[7] Новых инцидентов после теста: {len(new_incidents)}")
if new_incidents:
    failures.append(f"error_reporter: новые инциденты {new_incidents}")

# [8] Уборка тестовых записей из БД
with db.get_connection() as conn:
    conn.execute("DELETE FROM multichannel_queue WHERE id = ?", (q_id,))
    conn.execute("DELETE FROM vacancies WHERE url = ?", (f"mailto:welcome@loodsen.ru",))
print("\n[8] Тестовые записи удалены из БД (очередь + журнал).")

print("\n" + "=" * 70)
if failures:
    print("❌ Е2E-ТЕСТ ПРОВАЛЕН:")
    for f in failures:
        print(f"   - {f}")
    sys.exit(1)
print("✅ Е2E-ТЕСТ ПРОЙДЕН: пропуск распознан как штатный («ПРОПУЩЕНО»/«dismissed»), ошибок не зарегистрировано.")