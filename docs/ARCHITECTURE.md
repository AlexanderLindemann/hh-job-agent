# HH Job Agent Architecture

Автономный агентный комплекс для поиска работы, скоринга вакансий и подачи откликов на карьерных платформах (HeadHunter, Habr, GetMatch, Hirify, Telegram, LinkedIn, Gmail, сторонние ATS). Стек: Python (Playwright + FastAPI + pywebview), React + Vite (`frontend/`), SQLite (WAL) и локальные нейросети (LM Studio / Bionic / Ollama).

Read this before adding a system. If something below already does what you need, extend it instead of adding a new one.

**How to read this file (don't read everything):** always read §1, §2 and §5. Then read only the §3 card + linked file in `docs/architecture/` for the systems your task touches.

| § | What | Details file | Read when the task touches… |
|---|---|---|---|
| 1 | Layout | — | always |
| 2 | Runtime flow | — | always |
| 3.1 | Core Orchestration & UI | [`ui_bridge.md`](architecture/ui_bridge.md) | desktop app, web server, bridge, onboarding, `app_server.py`, `main_app.py`, `run_all.py`, `frontend/` |
| 3.2 | Database & State Storage | [`database.md`](architecture/database.md) | SQLite, migrations, history, stats, `core/db.py`, `job_agent.db` |
| 3.3 | LLM Engine & Knowledge Base | [`llm_engine.md`](architecture/llm_engine.md) | prompts, model client, Q&A learning, cover letter, `core/llm.py`, `qa_answers.json` |
| 3.4 | Browser & Session Resilience | [`browser_and_captcha.md`](architecture/browser_and_captcha.md) | Playwright, browser locks, cookies, auth check, `core/browser_resilience.py`, `auth/auth_verifier.py` |
| 3.5 | Anti-Bot, Captcha & Vision Proof | [`browser_and_captcha.md`](architecture/browser_and_captcha.md) | captcha tactics, DataDome, OCR vision, screencast, `ats/captcha_solver.py`, `ats/vision_inspector.py` |
| 3.6 | Platform Job Agents | [`platform_agents.md`](architecture/platform_agents.md) | HH, Habr, GetMatch, Hirify, LinkedIn, Telegram, Gmail agents & chats |
| 3.7 | External ATS & Platform Router | [`external_ats.md`](architecture/external_ats.md) | external career sites, Greenhouse/Lever/Workday, `ats/platform_router.py`, `ats/ats_handler.py`, `agents/universal_agent.py` |
| 3.8 | Deferred Messages & Outreach Hub | [`deferred_hub.md`](architecture/deferred_hub.md) | `agents/deferred_agent.py`, `DeferredDetailsPanel.tsx`, `/api/deferred_messages`, `multichannel_queue` |
| 4 | Configuration & Schemas | — | `config.json`, `stages_settings.json`, `stages_order.json`, `qa_answers.json` |
| 5 | Global gaps and gotchas | — | always |

> **Бюджет размера:** держите этот файл компактным (≤ 30 KB; раздел §3.x ≤ 3 KB; §5 ≤ 5 KB). Подробности подсистем и частные gotchas добавляйте в соответствующий файл в `docs/architecture/`. Проверка: `.venv/bin/python scripts/check_docs_budget.py`.

## 1. Layout

| Folder / Files | Purpose |
|---|---|
| Корень: `main_app.py`, `app_server.py`, `bridge_launcher.py`, `launcher.py`, `run_all.py` | Точки входа: десктопное окно (pywebview), бэкенд FastAPI (пайплайн, WebSocket, мастер настройки), протокол `hhagent://` и CLI-оркестратор автопилота. |
| Конфиги: `config.json`, `qa_answers.json`, `custom_stages.json`, `stages_order.json`, `stages_settings.json` | Параметры поиска, база Q&A кандидата, кастомные этапы, порядок и флаги этапов (`*.example.json` — шаблоны). |
| `agents/` | Платформенные агенты (`search_and_apply.py`, `habr_agent.py`, `getmatch_agent.py`, `hirify_agent.py`, `linkedin_agent.py`, `telegram_job_agent.py`, `gmail_inbox_agent.py`), чаты HH (`hh_chats_processor.py`, `hh_messages.py`), отложенные (`deferred_agent.py`, `retry_failed_agent.py`, `telegram_sender.py`, `email_sender.py`), универсальный агент (`universal_agent.py`, `custom_url_agent.py`). |
| `ats/` | Платформенный роутер (`platform_router.py`), очередь внешних ATS (`ats_handler.py`), Action-модули форм (`ats_action_skills.py`, `dropdown_handler.py`, `form_auditor.py`), капчи (`captcha_solver.py`), визуальная верификация (`vision_inspector.py`). |
| `auth/` | Вход на платформы (`*_login.py`, `login.py`) и проверка/запуск авторизованных сессий (`auth_verifier.py`). |
| `core/` | SQLite (`db.py`, WAL), слой LLM/Vision (`llm.py`, `llm_modules.py`, `llm_tracker.py`, `check_llm_status.py`), браузер и стример (`browser_resilience.py`, `browser_streamer.py`), оркестратор этапов (`stage_runner.py`), онбординг (`onboarding.py`), логи и инциденты (`logger.py`, `error_reporter.py`). |
| `frontend/` | UI на React + Vite + Tailwind (собирается в `frontend/dist`, также деплоится на Vercel с подключением к локальному мосту). |
| `tests/`, `scripts/`, `docs/` | Юнит/e2e-тесты (`.venv/bin/python tests/<file>.py`), служебные скрипты и документация архитектуры (`docs/ARCHITECTURE.md`, `docs/architecture/*.md`). |
| Рантайм-данные: `job_agent.db`, `llm_runtime_state.json`, `*_auth_state.json`, `*browser_data/` | SQLite, состояние LLM, cookies и профили Chromium по платформам. |

**Каноническая папка проекта:** `/Users/aleksandrlindemann/Projects/hh-job-agent`. При переезде папки требуется перерегистрация `hhagent://` (`.venv/bin/python bridge_launcher.py --register-protocol`) и пересборка/обновление shebang в `.venv`.

**Правила зависимостей:**
- Все запросы к БД — **только через `core/db.py`** (прямой `sqlite3` в агентах запрещён).
- Все вызовы LLM — через `llm.get_llm_client()` с `hardware_inference_lock`.
- Внешние формы компаний из платформенных агентов делегируются в `ats_handler.apply_to_external_site()` / `multichannel_queue`.

## 2. Runtime flow

1. **Запуск и preflight LLM:**
   - *UI*: `main_app.py` поднимает `app_server.py:app` (порт 8000) и WebKit-окно. Перед стартом этапов `PipelineManager.execute_pipeline()` вызывает `get_llm_detailed_status(auto_fix=True, run_inference=True)`; при провале пайплайн останавливается. Подпроцессам передаётся `LLM_PREFLIGHT_VERIFIED=1`.
   - *CLI*: `run_all.py` и каждый агент через `ensure_llm_ready_or_exit()` проверяют LLM (exit `2` при сбое, работа без LLM запрещена) и чистят stale-блокировки (`cleanup_browser_processes()`).
2. **Пайплайн платформ:**
   - Последовательный цикл: `hh_chats` → `hh` → `habr` → `getmatch` → `hirify` → `telegram` → `gmail` → `linkedin`.
   - Найденные прямые контакты (Telegram, Email), внешние ATS-ссылки и неуспешные веб-отклики (`db.enqueue_failed_application()`) накапливаются в `multichannel_queue`.
   - **Отложенные сообщения (`agents/deferred_agent.py`)** исключены из автоцикла и запускаются только вручную (`--channel telegram|email|ats|failed`).
3. **Цикл обработки вакансии:** `db.get_settled_and_failed_urls()` → загрузка страницы + `check_and_solve_captcha()` → `llm.analyze_vacancy()` → при `score >= min_fit_score` нативный отклик или внешняя маршрутизация → `vision_inspector.audit_submission_visual_proof()` → `db.upsert_vacancy()`.
4. **Остановка:** `PipelineManager.stop()` шлёт `SIGINT`; все скрипты обёрнуты в `stage_runner.stage_entry()` (чистый выход `0` без трейсбека).

## 3. Systems

### 3.1 Core Orchestration & UI (`main_app.py`, `app_server.py`, `core/onboarding.py`, `bridge_launcher.py`, `frontend/`)
Жизненный цикл приложения, REST/WebSocket API (`/ws`, `/api/health`, `/api/stages`, `/api/logs`, `/api/onboarding/*`, `/api/restart_agent`, `/api/agent/check_update_stream`, `/api/switch_model`), локальный мост (`--bridge`, `hhagent://`, LAN QR-доступ) и React UI с 3-шаговым мастером настройки.
- **Ключевые инварианты:** перед браузерными подпроцессами вызывать `cleanup_browser_processes()`; статус ОНЛАЙН определяется по HTTP `/api/health`, а не по WS; инсталляторы всегда ставят мост в `~/hh-job-agent` (TCC на macOS).
- **Тесты:** `.venv/bin/python -m unittest tests/test_remote_bridge.py tests/test_onboarding.py tests/test_restart_agent.py`.
- **Подробности и gotchas:** [`docs/architecture/ui_bridge.md`](architecture/ui_bridge.md).

### 3.2 Database & State Storage (`core/db.py`, `job_agent.db`)
Централизованная SQLite (WAL, `busy_timeout=30000`, реентерабельный пул `_MAX_POOL_SIZE = 4`) для вакансий, чатов (`chat_states`, `gmail_threads`), очереди `multichannel_queue`, плейбуков ATS (`ats_playbooks`, `ats_action_telemetry`), дедупа Telegram (`telegram_seen_posts`) и кластеризации сбоев (`error_incidents`).
- **Ключевые инварианты:** никакого прямого `sqlite3` вне `core/db.py`; колонка `vacancies.applied_at` неизменяема после создания (`keep_date=True`).
- **Тесты:** `tests/test_sqlite_integration.py`, `tests/test_ats_playbook.py`, `tests/test_error_reporter.py`, `tests/test_stage_dedup_and_followups.py`.
- **Подробности и gotchas:** [`docs/architecture/database.md`](architecture/database.md).

### 3.3 LLM Engine & Knowledge Base (`core/llm.py`, `core/check_llm_status.py`, `qa_answers.json`)
Двухэтапный скоринг вакансий (`classify_vacancy_market()` → `_score_rf_domestic_vacancy()` / `_score_international_vacancy()`), генерация и проверка сопроводительных писем (`ensure_vacancy_in_cover_letter()`), анализ чатов/писем, автообучение Q&A (`qa_answers.json` + кэшируемый дайджест `get_qa_scoring_digest()`), восстановление JSON (`llm_json_call_with_recovery()`) и автоподъём/переключение моделей (`try_autoload_model_with_reason()`).
- **Ключевые инварианты:** все вызовы под `hardware_inference_lock`; формат работы/графика и интенты сообщений определяет строго LLM; загрузка модели выполняется с `unload_others=True`.
- **Тесты:** `tests/test_qa_knowledge.py`, `tests/test_llm_health_and_recovery.py`, `tests/test_llm_json_recovery.py`, `tests/test_schedule_screening.py`, `tests/test_cover_letter_vacancy_title.py`, `scripts/test_llm.sh`.
- **Подробности и gotchas:** [`docs/architecture/llm_engine.md`](architecture/llm_engine.md).

### 3.4 Browser & Session Resilience (`core/browser_resilience.py`, `auth/auth_verifier.py`, `core/browser_streamer.py`)
Запуск и защита контекстов Playwright Chromium (`launch_auth_browser()`, `launch_persistent_context_prefer_system_chrome()`), обход антибота, единая навигация и проверка готовности (`navigate_and_verify()`, `wait_for_page_ready()`), восстановление страниц (`ensure_active_page`, `is_renderer_crash_error()`) и CDP-стриминг в UI.
- **Ключевые инварианты:** рабочие этапы по умолчанию используют `channel="chromium"` (`--headless=new`, переживает macOS BTM); системный `channel="chrome"` с `offscreen_mode=True` — только для Gmail; краш рендерера пробрасывается наверх для пересоздания вкладки.
- **Подробности и gotchas:** [`docs/architecture/browser_and_captcha.md`](architecture/browser_and_captcha.md).

### 3.5 Anti-Bot, Captcha & Vision Proof (`ats/captcha_solver.py`, `ats/vision_inspector.py`)
Единый диспетчер тактик капчи (`detect_captcha_tactic()` → `check_and_solve_captcha()`: `text_image`, `interactive_image`, `datadome_slider`, `robot_checkbox`) и визуальный аудит отправки / застрявших форм (`audit_submission_visual_proof()`, `advise_stuck_agent_visually()`) на динамической локальной Vision-модели.
- **Ключевые инварианты:** максимум 2 попытки Vision AI до `wait_for_user_captcha` со звуком; внутри DataDome (`geo.captcha-delivery.com`) никогда не кликать скрытый чекбокс.
- **Тесты:** `tests/test_captcha_tactics.py`, `tests/test_datadome_slider_mock.py`, `tests/test_datadome_slider_e2e.py`.
- **Подробности и gotchas:** [`docs/architecture/browser_and_captcha.md`](architecture/browser_and_captcha.md).

### 3.6 Platform Job Agents (`agents/search_and_apply.py`, `hh_chats_processor.py`, `habr_agent.py`, `getmatch_agent.py`, `hirify_agent.py`, `linkedin_agent.py`, `telegram_job_agent.py`, `gmail_inbox_agent.py`)
Специализированные сборщики вакансий, обработчики чатов/входящих и follow-up напоминаний (через 7 дней) с изолированными профилями `*browser_data`, кэшем просмотренных переписок/постов и передачей внешних контактов и ATS в `multichannel_queue`.
- **Ключевые инварианты:** дефолтных Telegram-каналов нет; внешние анкеты из HH-чатов уходят в очередь (`enqueue_interview_form_for_autofill()`); на LinkedIn обязателен числовой `geoId=`; Gmail-цепочки кэшируются в `gmail_threads` до клика.
- **Тесты:** `tests/test_hh_chat_options.py`, `tests/test_stage_dedup_and_followups.py`, `tests/test_interview_form_autofill.py`, `tests/test_hirify_agent.py`, `tests/test_telegram_crash_recovery.py`.
- **Подробности и gotchas:** [`docs/architecture/platform_agents.md`](architecture/platform_agents.md).

### 3.7 External ATS & Platform Router (`ats/platform_router.py`, `ats/ats_handler.py`, `agents/universal_agent.py`, `ats/ats_action_skills.py`, `ats/form_auditor.py`, `agents/custom_url_agent.py`)
Маршрутизация ссылок (`detect_platform()`, `route_and_apply()`), переключение профилей (`BrowserContextManager`), rescue-фолбэк при падении быстрых адаптеров (`rescue_with_universal_react()`) и универсальный ReAct-заполнитель внешних форм с KV-кэшируемым разделением фаз (навигация vs форма), микро-пакетами Action-модулей (`MAX_MICROBATCH_ACTIONS = 8` с Viewport Span Guard под кадр Vision), Vision Checkpoint и семантическими плейбуками (`ats_playbooks`).
- **Ключевые инварианты:** `external_form` (Google/Yandex Forms, Typeform) не проходит fit-скоринг; на сайтах с обязательной регистрацией возвращается `skipped_auth` без сбоя; внешние переходы откладываются в `multichannel_queue`; отклик подтверждается нейро-пруфом.
- **Тесты:** `tests/test_ats_playbook.py`, `tests/test_action_skills_and_microbatch.py`.
- **Подробности и gotchas:** [`docs/architecture/external_ats.md`](architecture/external_ats.md).

### 3.8 Deferred Messages & Outreach Hub (`agents/deferred_agent.py`, `agents/telegram_sender.py`, `agents/email_sender.py`, `agents/retry_failed_agent.py`, `DeferredDetailsPanel.tsx`)
Ручной хаб обработки очереди `multichannel_queue` по 4 каналам (`telegram`, `email`, `ats`, `failed`) с обратной стороной 3D-карточки этапов в UI, двойной проверкой переписки за 365 дней (SQLite + живая история Telegram/Gmail) и восстановлением Telegram Web после краша рендерера.
- **Ключевые инварианты:** первый сбой ATS-элемента возвращает `pending`, в `failed` и `error_reporter` элемент уходит только со 2-го сбоя (`fail_count >= 2`); плановый пропуск по существующей переписке ставит `dismissed`/`ПРОПУЩЕНО` (не ошибку).
- **Тесты:** `tests/test_deferred_checks.py`, `tests/test_telegram_crash_recovery.py`, `tests/e2e_email_skip_test.py`.
- **Подробности и gotchas:** [`docs/architecture/deferred_hub.md`](architecture/deferred_hub.md).

## 4. Configuration & Schemas

- `config.json`: параметры поиска (`target_query`, `min_fit_score`, `only_remote`), URL/имена локальных моделей (`lm_studio_url`, `model_name`, `vision_model`), профиль кандидата, тон/шаблоны писем и пути к резюме.
- `stages_settings.json`: флаги активности этапов, подэтапы Telegram (по умолчанию пусто) и Отложенных сообщений (`telegram`, `email`, `ats`, `failed`).
- `stages_order.json`: порядок выполнения этапов пайплайна.
- `qa_answers.json`: база проверенных ответов кандидата (`auto_learned`, `source_questions`), редактируется через UI (`QuestionsAnswersView.tsx`) и синхронизируется с профилем.

## 5. Known gaps and gotchas (глобальные)

> Сюда попадают **только сквозные** инварианты и грабли уровня всего проекта. Частные баги конкретных площадок/форм/компонентов записывайте в соответствующий файл в `docs/architecture/`.

- **Запрет Keyword-Matching:** никогда не использовать regex или `in text.lower()` для анализа смысла писем/сообщений/вакансий — вся семантика идёт строго через JSON-вызовы LLM (`AGENTS.md` §1).
- **Запрет мессенджера MAX:** ссылки `max.ru` / `*.max.ru` и вакансии с обязательным откликом через MAX полностью игнорируются (не попадают в очередь, скоринг снижает балл).
- **Лимит RAM на 36 GB (1 модель в памяти):** Qwen4 (~28.7 GB) и Gemma (~14.6 GB) не помещаются вместе; всегда выгружать предыдущую модель перед загрузкой новой и проверять `lms ps --json` (детали: [`llm_engine.md`](architecture/llm_engine.md)).
- **macOS BTM убивает headless системный Chrome:** для рабочих этапов использовать Playwright `channel="chromium"` (`--headless=new`), а системный `channel="chrome"` с `offscreen_mode=True` — только для Gmail (детали: [`browser_and_captcha.md`](architecture/browser_and_captcha.md)).
- **Конфликт CDP Screencast и `page.screenshot()`:** не вызывать `page.screenshot()` параллельно с активным стримингом без паузы и не вызывать блокирующие методы Playwright в колбэках скринкаста (детали: [`browser_and_captcha.md`](architecture/browser_and_captcha.md)).
- **Изоляция `applied_at` и SQLite-пул:** `vacancies.applied_at` не перезаписывать при пост-обновлениях статусов (`keep_date=True`), все запросы вести через `core/db.py` (детали: [`database.md`](architecture/database.md)).
- **Инсталлятор и `hhagent://` на macOS:** TCC блокирует доступ LaunchServices к `Desktop`/`Documents`/`Downloads` — мост всегда устанавливается в `~/hh-job-agent`, а в dev-клоне при переезде пути перерегистрируется `bridge_launcher.py --register-protocol` (детали: [`ui_bridge.md`](architecture/ui_bridge.md)).
