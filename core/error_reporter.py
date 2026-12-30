"""
Telemetry & Cloud-LLM Diagnostic Report Generator for recurring job-agent failures.

Records normalized failure incidents + compact DOM/form snapshots in SQLite (db.py)
and automatically generates a ready-to-send Markdown diagnostic report
(`reports/recurring_errors_report.md`) whenever an error occurs repeatedly (>= 2 times).
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import argparse
import ast
import json
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import db

PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_PATH = PROJECT_DIR / "reports" / "recurring_errors_report.md"

_DEDUP_LOCK = threading.Lock()
_RECENT_REPORTED_KEYS: Dict[str, float] = {}


def _canonical_platform_label(platform: str, url: str = "") -> str:
    """Нормализует имя площадки; для внешних сайтов выделяет домен (external:<host>)."""
    p_raw = (platform or "").strip().lower()
    mapping = {
        "headhunter": "hh",
        "headhunter (ats)": "hh",
        "hh": "hh",
        "хабр карьера": "habr",
        "хабр": "habr",
        "habr": "habr",
        "getmatch": "getmatch",
        "linkedin": "linkedin",
        "hirify": "hirify",
        "hirify.me": "hirify",
        "telegram": "telegram",
        "gmail": "email",
        "email": "email",
        "deferred": "deferred",
    }
    if p_raw in mapping:
        return mapping[p_raw]
    if "external" in p_raw or not p_raw or p_raw in ("unknown", "ats"):
        host = ""
        if url:
            try:
                parsed_u = urllib.parse.urlparse(url)
                scheme = (parsed_u.scheme or "").lower()
                if scheme not in ("chrome-error", "about"):
                    cand_host = (parsed_u.hostname or "").lower().removeprefix("www.")
                    if cand_host and cand_host != "chromewebdata":
                        host = cand_host
            except Exception:
                host = ""
        return f"external:{host}" if host else (p_raw or "external")
    return p_raw


def _should_skip_recent_duplicate(url: str, source_file: str, dedupe_seconds: float) -> bool:
    """Предотвращает двойной учёт одного и того же сбоя (например, из роутера и сразу из logger.py)."""
    if dedupe_seconds <= 0 or not url:
        return False
    canon = db.canonical_url(url)
    if not canon:
        return False
    now = time.monotonic()
    with _DEDUP_LOCK:
        stale = [k for k, ts in _RECENT_REPORTED_KEYS.items() if now - ts > max(dedupe_seconds, 120.0)]
        for k in stale:
            _RECENT_REPORTED_KEYS.pop(k, None)
        last_ts = _RECENT_REPORTED_KEYS.get(canon)
        if last_ts is not None and (now - last_ts) < dedupe_seconds:
            return True
        _RECENT_REPORTED_KEYS[canon] = now
    return False


def normalize_error_signature(
    platform: str,
    function_name: str,
    error_message: str,
    error_code: Optional[str] = None,
) -> str:
    """
    Формирует стабильный ключ группировки повторяющихся ошибок (без ID вакансий, URL, чисел и динамических цитат).
    """
    plat = re.sub(r"[^a-z0-9_]+", "_", (platform or "unknown").lower()).strip("_") or "unknown"
    fn = re.sub(r"[^a-zA-Z0-9_.]+", "_", (function_name or "unknown").strip()).strip("_") or "unknown"
    if error_code:
        code = re.sub(r"[^a-z0-9_]+", "_", error_code.lower()).strip("_")
        return f"{plat}:{fn}:{code}"[:220]

    msg = (error_message or "").strip()
    msg = re.sub(r"https?://\S+", "<URL>", msg)
    msg = re.sub(r"\b\d{4,}\b", "<ID>", msg)
    msg = re.sub(r"'[^']{1,120}'", "'<TEXT>'", msg)
    msg = re.sub(r'"[^"]{1,120}"', '"<TEXT>"', msg)
    msg = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|s|сек|мин|симв)\b", "<TIME>", msg, flags=re.IGNORECASE)
    msg = re.sub(r"\s+", " ", msg).strip().lower()[:130]
    return f"{plat}:{fn}:{msg or 'unknown_error'}"[:220]


def capture_page_diagnostic_snapshot(page) -> Dict[str, Any]:
    """
    Безопасно снимает компактный диагностический срез состояния страницы/модалки
    (без полного HTML и без падения при закрытой вкладке или XML-документе).
    """
    if not page:
        return {}
    try:
        if hasattr(page, "is_closed") and page.is_closed():
            return {"closed": True}
        snap = page.evaluate("""() => {
            const ctype = document.contentType || '';
            const rootTag = (document.documentElement && document.documentElement.tagName) || '';
            const url = window.location.href || '';
            const title = document.title || '';
            if (!document.body) {
                return { url, title, content_type: ctype, root_tag: rootTag, has_body: false };
            }
            const isVis = (el) => {
                if (!el) return false;
                try {
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') <= 0.05) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 || r.height > 0;
                } catch (e) {
                    return false;
                }
            };

            const modalCands = Array.from(document.querySelectorAll(
                '[data-qa="modal-container"], [data-qa="vacancy-response-popup"], ' +
                '[class*="magritte-modal-container"], [class*="magritte-modal"], ' +
                '.bloko-modal, dialog[open], [role="dialog"]:not([aria-hidden="true"]), ' +
                '[role="alertdialog"]:not([aria-hidden="true"]), form#RESPONSE_MODAL_FORM_ID'
            ));
            const modal = modalCands.find(isVis) || null;
            const scope = modal || document;

            const headings = Array.from(document.querySelectorAll('h1, h2, h3, [role="dialog"] h1, [role="dialog"] h2'))
                .filter(isVis)
                .slice(0, 6)
                .map(el => (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 120))
                .filter(Boolean);

            const buttons = Array.from(scope.querySelectorAll('button, input[type="submit"], [role="button"], a[class*="button"]'))
                .filter(b => {
                    const st = window.getComputedStyle(b);
                    const r = b.getBoundingClientRect();
                    return st.display !== 'none' && st.visibility !== 'hidden' && (r.width > 0 || r.height > 0);
                })
                .slice(0, 15)
                .map(b => ({
                    text: (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 80),
                    type: b.getAttribute('type') || b.tagName.toLowerCase(),
                    qa: b.getAttribute('data-qa') || '',
                    disabled: Boolean(b.disabled || b.getAttribute('aria-disabled') === 'true'),
                }));

            const fields = Array.from(scope.querySelectorAll('input, textarea, select'))
                .filter(f => {
                    const st = window.getComputedStyle(f);
                    const r = f.getBoundingClientRect();
                    return st.display !== 'none' && st.visibility !== 'hidden' && (r.width > 0 || r.height > 0);
                })
                .slice(0, 20)
                .map(f => ({
                    tag: f.tagName.toLowerCase(),
                    type: f.getAttribute('type') || '',
                    name: f.getAttribute('name') || '',
                    qa: f.getAttribute('data-qa') || '',
                    placeholder: (f.getAttribute('placeholder') || '').slice(0, 60),
                    has_value: Boolean((f.value || '').trim()),
                    checked: Boolean(f.checked),
                }));

            const alerts = Array.from(scope.querySelectorAll('[role="alert"], [class*="error" i], [aria-invalid="true"]'))
                .slice(0, 8)
                .map(el => (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 140))
                .filter(Boolean);

            const bodySnippet = (document.body.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 500);

            return {
                url,
                title,
                content_type: ctype,
                root_tag: rootTag,
                has_modal: Boolean(modal),
                headings,
                buttons,
                fields,
                alerts,
                body_snippet: bodySnippet,
            };
        }""")
        return snap if isinstance(snap, dict) else {}
    except Exception as e:
        return {"snapshot_error": str(e)[:200]}


def _find_function_line_bounds(source_file: str, function_name: str) -> Optional[tuple[int, int, List[str]]]:
    """Находит диапазон строк (1-based, inclusive) указанной функции в файле проекта через AST."""
    if not source_file or not function_name:
        return None
    file_path = PROJECT_DIR / source_file
    if not file_path.exists():
        return None
    try:
        src = file_path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        target_name = function_name.split(".")[-1]
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == target_name:
                lines = src.splitlines()
                start = max(1, node.lineno)
                end = min(len(lines), getattr(node, "end_lineno", start))
                return start, end, lines
    except Exception:
        return None
    return None


def _extract_function_source(source_file: str, function_name: str, max_lines: int = 240) -> str:
    """Извлекает исходный код указанной функции из файла проекта по AST."""
    bounds = _find_function_line_bounds(source_file, function_name)
    if not bounds:
        return ""
    start, end, lines = bounds
    if end - start + 1 > max_lines:
        excerpt = lines[start - 1:start - 1 + max_lines]
        excerpt.append(f"# ... ({end - start + 1 - max_lines} more lines; see {source_file}:{start}-{end})")
        return "\n".join(excerpt)
    return "\n".join(lines[start - 1:end])


def _compact_dom_snapshot(
    snap: Dict[str, Any],
    sample_urls: Optional[List[str]] = None,
    max_chars: int = 4500,
) -> Dict[str, Any]:
    """
    Очищает DOM-снимок от пустых полей, значений по умолчанию и дубля URL,
    сохраняя приоритетные диагностические поля (alerts, headings, body_snippet) в валидном JSON.
    """
    if not isinstance(snap, dict) or not snap:
        return {}

    compact: Dict[str, Any] = {}
    if snap.get("snapshot_error"):
        compact["snapshot_error"] = snap["snapshot_error"]
    if snap.get("closed"):
        compact["closed"] = True
    if snap.get("has_body") is False:
        compact["has_body"] = False

    snap_url = (snap.get("url") or "").strip()
    known_urls = {u.strip() for u in (sample_urls or []) if isinstance(u, str) and u.strip()}
    if snap_url and snap_url not in known_urls:
        compact["url"] = snap_url

    if snap.get("title"):
        compact["title"] = snap["title"]

    ctype = (snap.get("content_type") or "").strip()
    if ctype and not ctype.lower().startswith("text/html"):
        compact["content_type"] = ctype

    root_tag = (snap.get("root_tag") or "").strip()
    if root_tag and root_tag.upper() != "HTML":
        compact["root_tag"] = root_tag

    if snap.get("has_modal"):
        compact["has_modal"] = True
    if snap.get("alerts"):
        compact["alerts"] = snap["alerts"]
    if snap.get("headings"):
        compact["headings"] = snap["headings"]
    if snap.get("body_snippet"):
        compact["body_snippet"] = snap["body_snippet"]

    for key in ("buttons", "fields"):
        raw_list = snap.get(key) or []
        if isinstance(raw_list, list) and raw_list:
            cleaned = [
                {k: v for k, v in entry.items() if v not in ("", None, False)}
                for entry in raw_list
                if isinstance(entry, dict)
            ]
            cleaned = [entry for entry in cleaned if entry]
            if cleaned:
                compact[key] = cleaned

    while len(json.dumps(compact, ensure_ascii=False, indent=2)) > max_chars:
        if isinstance(compact.get("fields"), list) and len(compact["fields"]) > 5:
            compact["fields"] = compact["fields"][:-2]
        elif isinstance(compact.get("buttons"), list) and len(compact["buttons"]) > 5:
            compact["buttons"] = compact["buttons"][:-2]
        elif isinstance(compact.get("body_snippet"), str) and len(compact["body_snippet"]) > 200:
            compact["body_snippet"] = compact["body_snippet"][:200] + "…"
        else:
            break

    return compact


def _classify_incident_with_llm(
    platform: str,
    source_file: str,
    function_name: str,
    error_message: str,
    dom_snapshot: Dict[str, Any],
    fallback_signature: str,
) -> tuple[str, str, bool]:
    """
    Семантически анализирует новый сбой через локальную LLM:
    1) Отличает реальные баги/поломки кода агента (`is_actionable_incident: true`)
       от внешней недоступности целевого ресурса (`is_actionable_incident: false`:
       сайт не открывается, 404/410, DNS-ошибка, битая/обрезанная внешняя ссылка, падение внешнего сервера).
    2) Сопоставляет реальные инциденты с уже известными в БД.
    При недоступности LLM безопасно возвращает (fallback_signature, "", True).
    """
    try:
        cfg_path = PROJECT_DIR / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        base_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
        model_name = cfg.get("model_name", "qwen/qwen3.5-9b")
        if not base_url or not model_name:
            return fallback_signature, "", True

        from core.llm import get_llm_client, safe_chat_completion, parse_general_json
        client = get_llm_client(base_url)

        existing = db.get_error_incidents_for_matching(limit=25)
        existing_brief = [
            {
                "error_signature": inc.get("error_signature", ""),
                "status": inc.get("status", "open"),
                "function": f"{inc.get('source_file', '')}:{inc.get('function_name', '')}",
                "summary": inc.get("human_summary") or inc.get("last_error_message", "")[:160],
            }
            for inc in existing
        ]
        valid_sigs = {e["error_signature"] for e in existing_brief if e["error_signature"]}

        compact_dom = {
            k: dom_snapshot.get(k)
            for k in ("content_type", "root_tag", "has_modal", "headings", "buttons", "alerts")
            if dom_snapshot and dom_snapshot.get(k)
        }

        prompt = (
            "Ты аналитик сбоев браузерной автоматизации (Playwright).\n"
            "Проанализируй новый сбой, отдели ошибки кода/логики агента от недоступности внешнего сайта/ссылки "
            "и проверь совпадение с уже записанными инцидентами.\n\n"
            f"НОВЫЙ СБОЙ:\n"
            f"- platform: {platform}\n"
            f"- location: {source_file}:{function_name}\n"
            f"- error_message: {error_message[:600]}\n"
            f"- dom_summary: {json.dumps(compact_dom, ensure_ascii=False)[:1200]}\n\n"
            f"ИЗВЕСТНЫЕ ИНЦИДЕНТЫ В БД:\n{json.dumps(existing_brief, ensure_ascii=False, indent=2)[:2400]}\n\n"
            "ИНСТРУКЦИЯ:\n"
            "- Сначала определи `is_actionable_incident`:\n"
            "  * `false` — если это НЕ баг кода агента, а внешняя недоступность ресурса: целевой сайт/вакансия "
            "физически не открывается, удалена или ссылка некорректна/обрезана (HTTP 404/410/502/503/504, "
            "ERR_HTTP_RESPONSE_CODE_FAILURE, ERR_NAME_NOT_RESOLVED, ERR_CONNECTION_REFUSED, ERR_CONNECTION_TIMED_OUT, "
            "ERR_SSL_*, ERR_ADDRESS_UNREACHABLE, таймаут ответа внешнего сервера), и правка кода агента здесь не требуется.\n"
            "  * `true` — если это реальная проблема в работе агента (сломаны селекторы/вёрстка, не найдена кнопка/форма "
            "на загруженной странице, оверлей мешает клику, ошибка заполнения/отправки формы, пустой XML, сбой Python/Playwright в логике).\n"
            "- Если `is_actionable_incident: true` и сбой имеет ту же корневую причину, что и один из известных инцидентов на той же платформе — верни его точный error_signature в matched_signature.\n"
            "- Если это новая самостоятельная причина — поставь matched_signature: null и придумай короткий canonical_key в snake_case (только латиница/цифры/_, до 50 символов).\n"
            "- В любом случае сформулируй human_summary: 1 лаконичное предложение на русском, что именно произошло.\n"
            "Ответь строго JSON:\n"
            '{"is_actionable_incident": true, "matched_signature": null, "canonical_key": "short_root_cause_key", "human_summary": "..."}'
        )

        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=260,
            task_name="error_incident_clustering",
        )
        raw = (resp.choices[0].message.content or "").strip()
        parsed = parse_general_json(raw)
        if not isinstance(parsed, dict):
            return fallback_signature, "", True

        summary = str(parsed.get("human_summary") or "").strip()[:280]
        raw_actionable = parsed.get("is_actionable_incident", True)
        is_actionable = not (raw_actionable is False or str(raw_actionable).strip().lower() == "false")
        if not is_actionable:
            return "", summary, False

        matched = parsed.get("matched_signature")
        if isinstance(matched, str) and matched.strip() in valid_sigs:
            return matched.strip(), summary, True

        ckey = re.sub(r"[^a-z0-9_]+", "_", str(parsed.get("canonical_key") or "").lower()).strip("_")[:60]
        if ckey:
            plat = re.sub(r"[^a-z0-9_]+", "_", (platform or "unknown").lower()).strip("_") or "unknown"
            fn = re.sub(r"[^a-zA-Z0-9_.]+", "_", (function_name or "unknown").strip()).strip("_") or "unknown"
            return f"{plat}:{fn}:{ckey}"[:220], summary, True
        return fallback_signature, summary, True
    except Exception:
        return fallback_signature, "", True


def _format_incident_body_lines(
    inc: Dict[str, Any],
    include_source: bool = False,
    include_dom: bool = True,
) -> List[str]:
    """Формирует компактную и полную диагностическую карточку инцидента для работы внутри проекта."""
    sig = inc.get("error_signature", "")
    plat = inc.get("platform", "")
    src_file = inc.get("source_file", "")
    fn_name = inc.get("function_name", "")
    summary = inc.get("human_summary", "")
    count = inc.get("occurrence_count", 1)
    fix_attempts = int(inc.get("fix_attempts") or 0)
    regression_count = int(inc.get("regression_count") or 0)
    resolved_at = inc.get("resolved_at") or ""
    resolution_note = inc.get("resolution_note") or ""
    fix_history = inc.get("fix_history") or []
    last_seen = str(inc.get("last_seen_at") or "")[:19]
    last_msg = inc.get("last_error_message", "")
    urls = inc.get("sample_urls") or []
    snap = inc.get("last_dom_snapshot") or {}
    extra = inc.get("last_extra") or {}

    bounds = _find_function_line_bounds(src_file, fn_name) if (src_file and fn_name) else None
    line_hint = f" (L{bounds[0]}–L{bounds[1]})" if bounds else ""
    location = f"`{src_file}:{fn_name}`{line_hint}" if (src_file or fn_name) else "`не указано`"

    lines: List[str] = [
        f"- **Площадка:** `{plat}` | **Код:** {location}",
        f"- **Сигнатура:** `{sig}` | **Повторений:** `{count}` | **Последний сбой:** `{last_seen or 'не указан'}`",
    ]
    if summary:
        lines.append(f"- **Суть сбоя (LLM):** {summary}")
    lines.append(f"- **Текст ошибки:** `{last_msg}`")

    if regression_count > 0 or fix_attempts > 0:
        lines.extend([
            "",
            "### ВНИМАНИЕ: РЕГРЕССИЯ ПОСЛЕ ПРЕДЫДУЩЕЙ ПОЧИНКИ",
            f"- Попыток исправления: `{fix_attempts}` | Возвратов после фикса: `{regression_count}` | Последний фикс: `{resolved_at[:19] or 'не указан'}`",
        ])
        if fix_history:
            lines.append("- **История предыдущих правок:**")
            for h in fix_history[-5:]:
                if isinstance(h, dict):
                    lines.append(
                        f"  - Попытка #{h.get('attempt', '?')} ({str(h.get('resolved_at', ''))[:16]}): {h.get('note', '')}"
                    )
        elif resolution_note:
            lines.append(f"- Что делалось в прошлой правке: `{resolution_note}`")
        lines.append(
            "- Проверь, почему прошлый фикс не закрыл кейс (или сломал его), и устрани корневую причину без поломки остальных сценариев."
        )

    if urls:
        lines.append("- **Примеры URL сбоев:**")
        for u in urls[-5:]:
            lines.append(f"  - {u}")
    if extra:
        lines.append(f"- **Доп. контекст:** `{json.dumps(extra, ensure_ascii=False)}`")
    if include_dom and snap:
        compact_snap = _compact_dom_snapshot(snap, sample_urls=urls)
        if compact_snap:
            lines.extend([
                "",
                "### DOM-снимок на момент сбоя",
                "```json",
                json.dumps(compact_snap, ensure_ascii=False, indent=2),
                "```",
            ])
    if include_source and src_file and fn_name:
        fn_src = _extract_function_source(src_file, fn_name, max_lines=240)
        if fn_src:
            lines.extend([
                "",
                f"### Код `{src_file}:{fn_name}`",
                "```python",
                fn_src,
                "```",
            ])
    return lines


def build_incident_prompt(
    inc: Dict[str, Any],
    include_source: bool = False,
    include_dom: bool = True,
) -> str:
    """Собирает единый лаконичный промпт по инциденту для работы внутри проекта (с учётом MD-правил и ARCHITECTURE.md)."""
    header = [
        "Проанализируй и исправь повторяющийся сбой в проекте HH Job Agent.",
        "",
        "## Задача",
        "1. Учитывай правила проекта (`AGENTS.md`, `GEMINI.md`, `.agents/rules/`) и карту архитектуры (`docs/ARCHITECTURE.md` — изучи затронутый раздел, существующие хелперы, тесты и gotchas).",
        "2. Открой указанный файл/функцию и определи корневую причину сбоя по тексту ошибки, URL, доп. контексту и DOM-снимку.",
        "3. Внеси минимальное точечное исправление с сохранением обратной совместимости и всех успешных сценариев.",
        "4. Добавь или обнови регрессионный тест для затронутой подсистемы и проверь его запуск.",
        "",
        "## Обязательный итог ответа",
        "В конце ответа выведи блок `FIX_SUMMARY:` (1–3 лаконичных предложения на русском: какие файлы и функции изменены, что исправлено и какие проверки добавлены) — он сохраняется в журнал инцидентов для контроля регрессий.",
        "",
        "## Данные инцидента",
        "",
    ]
    return "\n".join(header + _format_incident_body_lines(inc, include_source=include_source, include_dom=include_dom))


def generate_recurring_error_report(
    out_path: Optional[Path] = None,
    min_occurrences: int = 2,
    include_source: bool = False,
) -> Path:
    """
    Генерирует структурированный Markdown-отчёт о повторяющихся ошибках (`reports/recurring_errors_report.md`)
    для разбора внутри проекта (с опорой на AGENTS.md и docs/ARCHITECTURE.md).
    """
    target_path = Path(out_path) if out_path else DEFAULT_REPORT_PATH
    target_path.parent.mkdir(parents=True, exist_ok=True)

    incidents = db.get_recurring_error_incidents(min_occurrences=min_occurrences, status="open", limit=25)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines: List[str] = [
        "# Отчёт о повторяющихся ошибках HH Job Agent",
        "",
        f"Сгенерировано: `{generated_at}` | Порог повторений: `>= {min_occurrences}` | Активных проблем: `{len(incidents)}`",
        "",
        "## Инструкция",
        "",
        "Проанализируй сбои ниже (с учётом `AGENTS.md`, `.agents/rules/` и `docs/ARCHITECTURE.md`) и внеси точечные исправления:",
        "1. Сохрани обратную совместимость и не ломай рабочие сценарии; добавь/обнови регрессионные тесты.",
        "2. По каждому исправленному инциденту сформируй короткий `FIX_SUMMARY:` (для UI) либо закрой через `.venv/bin/python core/error_reporter.py --resolve \"<signature>\" --note \"...\"`.",
        "",
        "---",
        "",
    ]

    if not incidents:
        lines.append("Повторяющихся открытых ошибок (с числом повторений >= порога) сейчас нет.")
    else:
        for idx, inc in enumerate(incidents, 1):
            sig = inc.get("error_signature", "")
            lines.append(f"## {idx}. `{sig}`")
            lines.append("")
            lines.extend(_format_incident_body_lines(inc, include_source=include_source, include_dom=True))
            lines.extend(["", "---", ""])

    target_path.write_text("\n".join(lines), encoding="utf-8")
    return target_path


def get_recurring_errors_payload(
    min_occurrences: int = 2,
    verify_min_hours: float = 24.0,
    verify_min_runs: int = 5,
) -> Dict[str, Any]:
    """Возвращает активные повторяющиеся сбои, регрессии и фиксы в статусе наблюдения/подтверждения."""
    incidents = db.get_recurring_error_incidents(min_occurrences=min_occurrences, status="open", limit=25)
    verifying_rows = db.get_and_refresh_verification_incidents(
        min_hours=verify_min_hours,
        min_runs=verify_min_runs,
        limit=20,
    )

    items: List[Dict[str, Any]] = []
    for inc in incidents:
        items.append({
            "id": inc.get("id"),
            "error_signature": inc.get("error_signature", ""),
            "platform": inc.get("platform", ""),
            "source_file": inc.get("source_file", ""),
            "function_name": inc.get("function_name", ""),
            "human_summary": inc.get("human_summary", ""),
            "occurrence_count": int(inc.get("occurrence_count") or 1),
            "regression_count": int(inc.get("regression_count") or 0),
            "fix_attempts": int(inc.get("fix_attempts") or 0),
            "resolved_at": inc.get("resolved_at") or "",
            "first_seen_at": inc.get("first_seen_at", ""),
            "last_seen_at": inc.get("last_seen_at", ""),
            "last_error_message": inc.get("last_error_message", ""),
            "sample_urls": inc.get("sample_urls") or [],
            "last_dom_snapshot": inc.get("last_dom_snapshot") or {},
            "last_extra": inc.get("last_extra") or {},
            "prompt": build_incident_prompt(inc),
        })

    verifying_items: List[Dict[str, Any]] = []
    for v in verifying_rows:
        verifying_items.append({
            "error_signature": v.get("error_signature", ""),
            "platform": v.get("platform", ""),
            "source_file": v.get("source_file", ""),
            "function_name": v.get("function_name", ""),
            "human_summary": v.get("human_summary", ""),
            "last_error_message": v.get("last_error_message", ""),
            "status": v.get("status", "verifying"),
            "resolved_at": v.get("resolved_at", ""),
            "fix_attempts": int(v.get("fix_attempts") or 0),
            "resolution_note": v.get("resolution_note", ""),
            "hours_since_resolved": float(v.get("hours_since_resolved") or 0.0),
            "runs_since_resolved": int(v.get("runs_since_resolved") or 0),
            "verify_target_hours": float(v.get("verify_target_hours") or verify_min_hours),
            "verify_target_runs": int(v.get("verify_target_runs") or verify_min_runs),
        })

    report_text = DEFAULT_REPORT_PATH.read_text(encoding="utf-8") if DEFAULT_REPORT_PATH.exists() else ""
    if not report_text and items:
        path = generate_recurring_error_report(min_occurrences=min_occurrences)
        report_text = path.read_text(encoding="utf-8")

    verified_count = sum(1 for v in verifying_items if v["status"] == "verified")
    verifying_count = sum(1 for v in verifying_items if v["status"] == "verifying")

    return {
        "total": len(items),
        "verifying_count": verifying_count,
        "verified_count": verified_count,
        "min_occurrences": min_occurrences,
        "report_path": str(DEFAULT_REPORT_PATH),
        "full_report_markdown": report_text,
        "items": items,
        "verifying_items": verifying_items,
    }


def report_failure_incident(
    platform: str,
    source_file: str,
    function_name: str,
    error_message: str,
    url: str = "",
    page=None,
    error_code: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    min_occurrences_for_report: int = 2,
    report_path: Optional[Path] = None,
    use_llm: bool = True,
    dedupe_seconds: float = 60.0,
) -> Dict[str, Any]:
    """
    Фиксирует инцидент ошибки в SQLite (с семантической группировкой через LLM и безопасным фолбэком).
    При достижении порога повторений или регрессии после фикса обновляет `reports/recurring_errors_report.md`.
    """
    try:
        snap = capture_page_diagnostic_snapshot(page) if page is not None else {}
        effective_url = url or (snap.get("url") if isinstance(snap, dict) else "") or ""
        if _should_skip_recent_duplicate(effective_url, source_file, dedupe_seconds):
            return {"deduplicated": True}

        effective_platform = _canonical_platform_label(platform, effective_url)
        fallback_sig = normalize_error_signature(
            platform=effective_platform,
            function_name=function_name,
            error_message=error_message,
            error_code=error_code,
        )

        sig = fallback_sig
        human_summary = ""
        is_actionable = True
        if use_llm:
            sig, human_summary, is_actionable = _classify_incident_with_llm(
                platform=effective_platform,
                source_file=source_file,
                function_name=function_name,
                error_message=error_message,
                dom_snapshot=snap,
                fallback_signature=fallback_sig,
            )

        if not is_actionable:
            print(
                f"[Error Reporter] Не инцидент (внешний ресурс недоступен): "
                f"{human_summary or error_message[:140]}"
            )
            return {
                "skipped": True,
                "is_actionable_incident": False,
                "human_summary": human_summary,
            }

        rec = db.record_error_incident(
            error_signature=sig,
            platform=effective_platform,
            source_file=source_file,
            function_name=function_name,
            url=effective_url,
            error_message=error_message,
            dom_snapshot=snap,
            extra=extra,
            human_summary=human_summary,
        )
        occ = int(rec.get("occurrence_count") or 0)
        reg = int(rec.get("regression_count") or 0)
        is_immediate = bool((extra or {}).get("immediate_report"))
        if occ >= min_occurrences_for_report or reg > 0 or is_immediate:
            out_file = generate_recurring_error_report(
                out_path=report_path,
                min_occurrences=min_occurrences_for_report,
            )
            tag = f"РЕГРЕССИЯ #{reg}" if reg > 0 else f"#{occ}"
            print(
                f"[Error Reporter] Зафиксирована ошибка ({tag}): {sig} -> "
                f"отчёт для облачной LLM обновлён: {out_file}"
            )
        else:
            print(
                f"[Error Reporter] Инцидент зафиксирован (#{occ}/{min_occurrences_for_report}): {sig} "
                f"(попадёт в красную панель и отчёт при повторении)"
            )
        return rec
    except Exception as e_rep:
        print(f"[Error Reporter] Не удалось записать инцидент: {e_rep}")
        return {}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Генератор отчёта о повторяющихся ошибках для облачной LLM")
    parser.add_argument("--min-count", type=int, default=2, help="Минимум повторений ошибки для включения в отчёт")
    parser.add_argument("--out", type=str, default=str(DEFAULT_REPORT_PATH), help="Путь к итоговому .md файлу")
    parser.add_argument("--resolve", type=str, default="", help="Перевести инцидент в статус наблюдения после фикса")
    parser.add_argument("--note", type=str, default="", help="Заметка о внесённой правке (для --resolve)")
    parser.add_argument("--dismiss", type=str, default="", help="Скрыть подтверждённый инцидент")
    args = parser.parse_args()

    if args.resolve:
        ok = db.resolve_error_incident(args.resolve, resolution_note=args.note)
        print(f"{'Переведено на проверку (verifying):' if ok else 'Сигнатура не найдена:'} {args.resolve}")
    if args.dismiss:
        ok = db.dismiss_error_incident(args.dismiss)
        print(f"{'Скрыто (dismissed):' if ok else 'Сигнатура не найдена:'} {args.dismiss}")

    path = generate_recurring_error_report(out_path=Path(args.out), min_occurrences=args.min_count)
    print(f"Отчёт сформирован: {path}")
