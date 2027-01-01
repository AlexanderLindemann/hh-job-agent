

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

import app_server
from core import db
from core import error_reporter
from agents import getmatch_agent
from agents import gmail_inbox_agent
from agents import habr_agent
from agents import hh_chats_processor
from agents import hirify_agent
from core import logger
from agents import telegram_job_agent
from ats import vision_inspector


class _TempDbMixin:
    """Переключает db.py на изолированную временную SQLite БД для реальной цепочки вызовов."""

    def _setup_temp_db(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_db_path = db.DB_PATH
        db.close_thread_connection()
        db.DB_PATH = Path(self._tmp_dir.name) / "test_job_agent.db"
        db.init_db()

    def _teardown_temp_db(self):
        db.close_thread_connection()
        db.DB_PATH = self._orig_db_path
        self._tmp_dir.cleanup()


class TestStageDeduplicationRealChains(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    def test_hirify_seen_urls_includes_multichannel_queue_across_restarts(self):
        """Вакансия Hirify в multichannel_queue (без записи в vacancies) не должна переанализироваться."""
        vac_url = "https://hirify.me/jobs/1183760-ai-engineer-kotlin-fintech"
        db.enqueue_multichannel_items(
            [
                {
                    "vac_url": vac_url,
                    "title": "AI Engineer (Kotlin)",
                    "company": "Yandex",
                    "score": 10,
                    "lang": "ru",
                    "cover_letter": "Привет!",
                    "pdf_path": "/tmp/cv.pdf",
                    "external_urls": ["https://yandex.ru/jobs/vacancies/1"],
                    "emails": [],
                    "telegrams": [],
                }
            ],
            source="hirify",
        )

        seen_default = hirify_agent.load_hirify_seen_urls(retry_failed=False)
        seen_retry = hirify_agent.load_hirify_seen_urls(retry_failed=True)
        canon = db.canonical_url(vac_url)

        self.assertIn(vac_url, seen_default)
        self.assertIn(canon, seen_default)
        self.assertIn(vac_url, seen_retry)

    def test_closed_habr_and_getmatch_vacancies_persist_as_settled(self):
        """Закрытые вакансии (apply_type='none') сохраняются в SQLite и попадают в settled."""
        habr_url = "https://career.habr.com/vacancies/1000179999"
        gm_url = "https://getmatch.ru/vacancies/99999-java-dev"

        logger.log_application(
            platform="Хабр Карьера",
            title="Java Dev",
            company="TestCo",
            url=habr_url,
            score=0,
            status="ПРОПУЩЕНО (закрыта)",
            reason="Вакансия в архиве",
        )
        logger.log_application(
            platform="GetMatch",
            title="Kotlin Dev",
            company="TestCo2",
            url=gm_url,
            score=0,
            status="ПРОПУЩЕНО (закрыта)",
            reason="Вакансия закрыта",
        )

        settled, _ = db.get_settled_and_failed_urls()
        self.assertIn(habr_url, settled)
        self.assertIn(gm_url, settled)


class TestTelegramPersistenceAndDomRealChain(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    def test_telegram_extract_skips_negative_mid_and_persists_non_vacancies_and_dups(self):
        """Реальный DOM Telegram Web + реальная SQLite БД: mid=-1 отфильтрован, не-вакансии и дубли запоминаются между запусками."""
        now_ts = int(datetime.now().timestamp())
        html = f"""
        <html><body>
          <div class="chat active">
            <div class="bubble service is-date"><div class="service-msg">Today</div></div>
            <div class="bubble" data-mid="-1" data-timestamp="{now_ts - 86400 * 30}">
              <div class="bubble-content">Закреплённое правило канала длиннее пятнадцати символов</div>
            </div>
            <div class="bubble" data-mid="4294967396" data-timestamp="{now_ts - 600}">
              <div class="bubble-content">Всем привет, подскажите хороший курс по Spring Boot!</div>
              <div class="time" title="Today at 12:00"><div class="time-inner">12:00</div></div>
            </div>
            <div class="bubble" data-mid="4294967397" data-timestamp="{now_ts - 300}">
              <div class="bubble-content">Ищем Java Developer в Aston, стек Spring, Kafka, отклик @hr_aston</div>
              <div class="time" title="Today at 12:05"><div class="time-inner">12:05</div></div>
            </div>
          </div>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            extracted = telegram_job_agent.extract_channel_posts(page, "test_chan")
            self.assertEqual(len(extracted), 2)
            self.assertTrue(all(post["real_msg_id"] > 0 for post in extracted))

            triage_calls = []

            def fake_triage(client, model_name, posts_batch, channel_label):
                triage_calls.append(len(posts_batch))
                items = []
                for item in posts_batch:
                    if "курс" in item["text"]:
                        items.append({"index": item["index"], "is_vacancy": False, "reason": "chatter"})
                    else:
                        items.append({
                            "index": item["index"],
                            "is_vacancy": True,
                            "title": "Java Developer",
                            "company": "Aston",
                            "needs_external_fetch": False,
                        })
                return {"items": items}

            applied_hashes_run1 = telegram_job_agent.load_telegram_seen_hashes([], set())
            processed_vacancies_run1 = {("aston", "java developer")}

            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "TestChan")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", side_effect=fake_triage):
                q1, s1, p1 = telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="test_chan",
                    ch_label="TestChan",
                    tg_period="1",
                    streamer=None,
                    cfg={},
                    applied_hashes=applied_hashes_run1,
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=processed_vacancies_run1,
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                )

            self.assertEqual(len(triage_calls), 1)
            self.assertEqual(triage_calls[0], 2)
            self.assertEqual((q1, s1, p1), (0, 1, 1))

            applied_hashes_run2 = telegram_job_agent.load_telegram_seen_hashes(
                db.get_all_vacancies(), db.get_queued_vac_urls("telegram")
            )
            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "TestChan")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", side_effect=fake_triage):
                q2, s2, p2 = telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="test_chan",
                    ch_label="TestChan",
                    tg_period="1",
                    streamer=None,
                    cfg={},
                    applied_hashes=applied_hashes_run2,
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies={("aston", "java developer")},
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                )

            self.assertEqual(len(triage_calls), 1)
            self.assertEqual((q2, s2, p2), (0, 0, 0))
            browser.close()

    def test_low_score_telegram_post_written_to_vacancies_and_counted_in_stats(self):
        """Проанализированный LLM низкоскорной пост Telegram пишется в vacancies (ПРОПУЩЕНО) и считается в статистике как analyzed; не-вакансионный шум остаётся только в telegram_seen_posts."""
        now_dt = datetime.now()
        today_iso = now_dt.isoformat()
        now_ts = int(now_dt.timestamp())

        html = f"""
        <html><body>
          <div class="chat active">
            <div class="bubble service is-date"><div class="service-msg">Today</div></div>
            <div class="bubble" data-mid="4294967401" data-timestamp="{now_ts - 120}">
              <div class="bubble-content">Ищем 1С-разработчика в БухгалтерияПлюс на поддержку</div>
              <div class="time" title="Today at 12:10"><div class="time-inner">12:10</div></div>
            </div>
          </div>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            triage_calls = []

            def fake_triage(client, model_name, posts_batch, channel_label):
                triage_calls.append(len(posts_batch))
                return {
                    "items": [{
                        "index": 0,
                        "is_vacancy": True,
                        "title": "1С-разработчик",
                        "company": "БухгалтерияПлюс",
                        "needs_external_fetch": False,
                    }]
                }

            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "TestChan")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", side_effect=fake_triage), \
                 patch.object(
                     telegram_job_agent,
                     "analyze_vacancy",
                     return_value={"fit_score": 1, "verdict": "1С не подходит", "language": "ru"},
                 ):
                q1, s1, p1 = telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="test_chan",
                    ch_label="TestChan",
                    tg_period="1",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                )

            self.assertEqual((q1, s1, p1), (0, 1, 1))
            self.assertEqual(db.get_vacancies_count(), 1)
            low_score_vac = db.get_vacancy_by_url("https://t.me/test_chan/105")
            self.assertIsNotNone(low_score_vac)
            self.assertEqual(low_score_vac["status"], "ПРОПУЩЕНО")
            self.assertEqual(low_score_vac["score"], 1)
            self.assertIn("Скор 1/10", low_score_vac["reason"])
            self.assertIn("https://t.me/test_chan/105", db.get_seen_telegram_post_keys())

            applied_run2 = telegram_job_agent.load_telegram_seen_hashes(
                db.get_all_vacancies(), db.get_queued_vac_urls("telegram")
            )
            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "TestChan")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", side_effect=fake_triage):
                telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="test_chan",
                    ch_label="TestChan",
                    tg_period="1",
                    streamer=None,
                    cfg={},
                    applied_hashes=applied_run2,
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                )
            self.assertEqual(len(triage_calls), 1)
            browser.close()

        db.upsert_vacancy({
            "url": "tg://@ITposting/4295472405",
            "platform": "Telegram (@ITposting)",
            "title": "Помощница для работы с WB",
            "company": "@ITposting",
            "status": "Пропущено",
            "applied_at": today_iso,
        })
        db.upsert_vacancy({
            "url": "tg://@cvjobge/4295047001",
            "platform": "Telegram (@cvjobge)",
            "title": "Java Dev",
            "company": "Co",
            "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
            "applied_at": today_iso,
        })
        db.upsert_vacancy({
            "url": "https://t.me/cvjobge/79783",
            "platform": "Telegram (Telegram)",
            "title": "Senior Java Engineer",
            "company": "@cvjobge",
            "status": "Успешно",
            "applied_at": today_iso,
        })
        db.upsert_vacancy({
            "url": "https://hh.ru/vacancy/123456",
            "platform": "HeadHunter",
            "title": "PHP Dev",
            "company": "HH Co",
            "status": "ПРОПУЩЕНО (не Java)",
            "applied_at": today_iso,
        })

        stats_days = app_server.compute_daily_stats()
        today_stat = next(d for d in stats_days if d["date"] == today_iso[:10])

        # Telegram теперь считается целиком: проанализированные/пропущенные посты + успешные отклики.
        # 1 проанализированный low-score пост из реального прогона + 3 ручных TG-записи + 1 HH.
        self.assertEqual(today_stat["applied"], 1)
        self.assertEqual(today_stat["scanned"], 5)
        self.assertEqual(today_stat["platforms"]["Telegram"]["applied"], 1)
        self.assertEqual(today_stat["platforms"]["Telegram"]["scanned"], 4)
        self.assertEqual(len(today_stat["platforms"]["Telegram"]["vacancies"]), 4)
        self.assertEqual(today_stat["platforms"]["HeadHunter"]["scanned"], 1)

    def test_compute_daily_stats_deduplicates_city_clones_cross_platform_and_already_applied(self):
        """Повторы одной вакансии по городам/площадкам и статусы УЖЕ_ОТКЛИКНУЛИСЬ не искажают статистику."""
        now_dt = datetime.now()
        day1_iso = (now_dt - timedelta(days=1)).isoformat()
        day2_iso = now_dt.isoformat()

        for idx, comp in enumerate(["Алабуга. Строительство", "Алабуга.\xa0Строительство", "Алабуга. Строительство"]):
            db.upsert_vacancy({
                "url": f"https://hh.ru/vacancy/91000{idx}",
                "platform": "HeadHunter",
                "title": "Разработчик Python (AI/LLM)",
                "company": comp,
                "status": "ПРОПУЩЕНО (не Java)",
                "applied_at": day2_iso,
            })

        db.upsert_vacancy({
            "url": "https://career.habr.com/vacancies/1000999",
            "platform": "Хабр Карьера",
            "title": "Senior Java Developer",
            "company": "FinTechCorp",
            "status": "НЕ УДАЛОСЬ ОТКЛИКНУТЬСЯ",
            "applied_at": day1_iso,
        })
        db.upsert_vacancy({
            "url": "https://hh.ru/vacancy/920001",
            "platform": "HeadHunter",
            "title": "Senior Java Developer",
            "company": "FinTechCorp",
            "status": "УСПЕШНО ОТПРАВЛЕНО",
            "applied_at": day2_iso,
        })

        db.upsert_vacancy({
            "url": "https://hh.ru/vacancy/930001",
            "platform": "HeadHunter",
            "title": "Kotlin Backend",
            "company": "Из поисковой выдачи",
            "status": "УЖЕ ОТКЛИКНУЛИСЬ",
            "applied_at": day2_iso,
        })

        for i in range(2):
            db.upsert_vacancy({
                "url": f"https://career.habr.com/vacancies/100088{i}",
                "platform": "Хабр Карьера",
                "title": "Java Developer",
                "company": "IT-компания",
                "status": "ПРОПУЩЕНО (не Java)",
                "applied_at": day2_iso,
            })

        stats_days = app_server.compute_daily_stats()
        day2_stat = next(d for d in stats_days if d["date"] == day2_iso[:10])
        day1_stat = next((d for d in stats_days if d["date"] == day1_iso[:10]), None)

        self.assertIsNone(day1_stat)
        self.assertEqual(day2_stat["applied"], 1)
        self.assertEqual(day2_stat["scanned"], 4)
        self.assertEqual(day2_stat["platforms"]["HeadHunter"]["scanned"], 2)
        self.assertEqual(day2_stat["platforms"]["HeadHunter"]["applied"], 1)
        self.assertEqual(day2_stat["platforms"]["Хабр"]["scanned"], 2)

    def test_status_updates_preserve_applied_at_and_keep_rejections_in_original_day_stats(self):
        """Смена статуса (МОЛЧАЛИВЫЙ_ОТКАЗ / ОТКАЗ_В_ЧАТЕ / upsert) не перезаписывает applied_at, обновляет updated_at и сохраняет отклик в исходном дне."""
        old_dt = (datetime.now() - timedelta(days=10)).replace(microsecond=0).isoformat()
        today_dt = datetime.now().replace(microsecond=0).isoformat()

        url_existing = "https://hh.ru/vacancy/950001"
        created = db.upsert_vacancy({
            "url": url_existing,
            "platform": "HeadHunter",
            "title": "Senior Java Engineer",
            "company": "OldApplyCorp",
            "score": 9,
            "status": "УСПЕШНО ОТПРАВЛЕНО",
            "applied_at": old_dt,
        })
        self.assertEqual(created["applied_at"], old_dt)

        # Повторный upsert с новой датой не затирает исходный applied_at
        reupserted = db.upsert_vacancy({
            "url": url_existing,
            "platform": "HeadHunter",
            "title": "Senior Java Engineer",
            "company": "OldApplyCorp",
            "status": "УСПЕШНО ОТПРАВЛЕНО",
            "applied_at": today_dt,
        })
        self.assertEqual(reupserted["applied_at"], old_dt)

        # Перевод в МОЛЧАЛИВЫЙ_ОТКАЗ обновляет updated_at, но оставляет applied_at на исходной дате
        updated = db.update_vacancy_status(
            url=url_existing,
            status="МОЛЧАЛИВЫЙ_ОТКАЗ",
            reason="Нет ответа в течение недели",
            company="OldApplyCorp",
        )
        self.assertEqual(updated["applied_at"], old_dt)
        self.assertNotEqual(updated["updated_at"], old_dt)

        # Старый чат без записи в vacancies при передаче fallback_date создаётся с датой чата, а не today
        url_old_chat = "https://hh.ru/vacancy/950002"
        inserted_old = db.update_vacancy_status(
            url=url_old_chat,
            status="ОТКАЗ_В_ЧАТЕ",
            reason="Отказ в чате",
            platform="HeadHunter",
            company="OldChatCorp",
            title="Java Lead",
            fallback_date=old_dt,
        )
        self.assertEqual(inserted_old["applied_at"], old_dt)

        # Сегодняшний реальный скан
        db.upsert_vacancy({
            "url": "https://hh.ru/vacancy/950003",
            "platform": "HeadHunter",
            "title": "Java Backend",
            "company": "TodayCorp",
            "status": "ПРОПУЩЕНО (не Java)",
            "applied_at": today_dt,
        })

        stats_days = app_server.compute_daily_stats()
        old_day_stat = next(d for d in stats_days if d["date"] == old_dt[:10])
        today_stat = next(d for d in stats_days if d["date"] == today_dt[:10])

        # Старые отказы остались в исходном дне и учтены в applied, а сегодняшний scanned = 1
        self.assertEqual(old_day_stat["scanned"], 2)
        self.assertEqual(old_day_stat["applied"], 2)
        self.assertEqual(today_stat["scanned"], 1)
        self.assertEqual(today_stat["applied"], 0)

    def test_private_telegram_channel_tme_c_parsing_open_and_enqueue_real_chain(self):
        """Приватные каналы/группы (t.me/c/<id>/<msg>, web.telegram.org/k/#-<id>): парсинг API, открытие в DOM и постановка в multichannel_queue."""
        import app_server
        from agents import telegram_sender

        info_post = app_server.parse_telegram_target_info("https://t.me/c/1511126068/3644")
        self.assertEqual(info_post["id"], "tg_c_1511126068")
        self.assertEqual(info_post["channel_target"], "c_1511126068")
        self.assertEqual(info_post["substage_id"], "c_1511126068")

        info_web_k = telegram_sender.parse_telegram_channel_target("https://web.telegram.org/k/#-1511126068")
        self.assertEqual(info_web_k["channel_target"], "c_1511126068")
        self.assertEqual(info_web_k["peer_id"], "-1511126068")
        self.assertEqual(info_web_k["web_hash"], "#-1511126068")
        self.assertEqual(info_web_k["post_url_prefix"], "https://t.me/c/1511126068")

        info_bot_api = telegram_sender.parse_telegram_channel_target("-1001511126068")
        self.assertEqual(info_bot_api["channel_target"], "c_1511126068")
        self.assertEqual(info_bot_api["peer_id"], "-1511126068")

        info_ten_digit = telegram_sender.parse_telegram_channel_target("https://web.telegram.org/k/#-1007302005")
        self.assertEqual(info_ten_digit["channel_target"], "c_1007302005")
        self.assertEqual(info_ten_digit["peer_id"], "-1007302005")

        info_preview = app_server.parse_telegram_target_info("https://t.me/s/alljvmjobs/4942")
        self.assertEqual(info_preview["channel_target"], "alljvmjobs")

        now_ts = int(datetime.now().timestamp())
        mid_3644 = telegram_job_agent.TG_MID_OFFSET + 3644
        html = f"""
        <html><body>
          <div class="sidebar">
            <a class="chatlist-chat" data-peer-id="-999999999" href="#-999999999" onclick="switchTo('-999999999', 'Другой чат', false); return false;">
              <span class="peer-title">Другой чат</span>
            </a>
            <a class="chatlist-chat" data-peer-id="-1511126068" href="#-1511126068" onclick="switchTo('-1511126068', 'Аутстаффинг-проекты в IT для фрилансеров', true); return false;">
              <span class="peer-title">Аутстаффинг-проекты в IT для фрилансеров</span>
            </a>
          </div>
          <div id="chat-container">
            <div class="chat active">
              <div class="chat-info"><span class="peer-title" data-peer-id="-999999999">Другой чат</span></div>
              <div class="bubbles"><div class="scrollable"></div></div>
            </div>
          </div>
          <script>
            function switchTo(peerId, title, showTarget) {{
              const c = document.getElementById('chat-container');
              if (!showTarget) return;
              c.innerHTML = `
                <div class="chat active">
                  <div class="chat-info">
                    <span class="peer-title" data-peer-id="${{peerId}}">${{title}}</span>
                    <div class="bottom"><div class="info">2 422 subscribers</div></div>
                  </div>
                  <div class="bubbles"><div class="scrollable">
                    <div class="bubble service is-date"><div class="service-msg">Today</div></div>
                    <div class="bubble" data-mid="{mid_3644}" data-timestamp="{now_ts - 60}">
                      <div class="bubble-content">Мы в поиске Senior Java Developer в финтех. Стек: Java 21, Spring Boot, Kafka. Контакт: @Olga_Ya_73</div>
                      <a class="reply-markup-button" href="https://t.me/Olga_Ya_73">@Olga_Ya_73</a>
                      <a class="reply-markup-button" href="https://careers.example.com/java-3644">Откликнуться</a>
                      <div class="time" title="Today at 18:00"><div class="time-inner">18:00</div></div>
                    </div>
                  </div></div>
                </div>
              `;
            }}
          </script>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            def fake_triage(client, model_name, posts_batch, channel_label):
                return {
                    "items": [
                        {
                            "index": 0,
                            "is_vacancy": True,
                            "title": "Senior Java Developer",
                            "company": "FinTech Outstaff",
                            "needs_external_fetch": False,
                        }
                    ]
                }

            def fake_analyze(client, model_name, title, company, text, resume_text):
                return {
                    "fit_score": 9,
                    "verdict": "Отличное совпадение Java/Spring/Kafka",
                    "language": "ru",
                    "cover_letter": "Добрый день! Готов присоединиться к проекту на Java/Spring.",
                }

            def fake_extract_contacts(**kwargs):
                return {
                    "contacts": [
                        {"network": "telegram", "account": "@Olga_Ya_73"},
                        {"network": "external_apply", "account": "https://careers.example.com/java-3644"},
                    ]
                }

            with patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", side_effect=fake_triage), \
                 patch.object(telegram_job_agent, "analyze_vacancy", side_effect=fake_analyze), \
                 patch("agents.telegram_job_agent.llm_extract_recruiter_contacts", side_effect=fake_extract_contacts):
                q_cnt, s_cnt, p_cnt = telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="https://t.me/c/1511126068/3644",
                    ch_label="Канал/группа (t.me/c/1511126068)",
                    tg_period="1",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                )

            self.assertEqual((q_cnt, s_cnt, p_cnt), (1, 0, 1))
            queued = db.get_deferred_queue_items(source="telegram")
            self.assertEqual(len(queued), 2)
            self.assertTrue(all(item["vac_url"] == "https://t.me/c/1511126068/3644" for item in queued))
            targets_by_type = {item["channel_type"]: item["target"] for item in queued}
            self.assertEqual(targets_by_type.get("telegram"), "@Olga_Ya_73")
            self.assertEqual(targets_by_type.get("ats"), "https://careers.example.com/java-3644")
            browser.close()


class TestHhChatsVirtualizedFollowupRealChain(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    def test_virtualized_scroll_collects_old_chats_and_sends_followup_for_canned_ack(self):
        """Реальная цепочка: скролл виртуализированного списка находит чат > 7 дн. с дежурным ответом и отправляет follow-up."""
        now = datetime(2026, 12, 6, 14, 0, 0)
        old_dt = now - timedelta(days=9)
        old_label = f"{old_dt.day} ноября"

        html = f"""
        <html><body>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto; border: 1px solid #ccc;">
            <div id="spacer" style="height: 1200px; position: relative;">
              <div id="list-window" style="position: relative;"></div>
            </div>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <textarea data-qa="text-input"></textarea>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            const listEl = document.querySelector('[data-qa="chatik-chat-list"]');
            const winEl = document.getElementById('list-window');
            const freshRows = Array.from({{length: 12}}, (_, idx) => ({{
              qa: `chatik-open-chat-${{1000 + idx}}`,
              chatId: `${{1000 + idx}}`,
              title: `Fresh Role ${{idx}}`,
              company: `FreshCo ${{idx}}`,
              dateStr: 'Сегодня',
              snippet: 'Отклик на вакансию',
              vacUrl: `https://hh.ru/vacancy/${{9000 + idx}}`,
              msgs: [{{out: true, text: 'Здравствуйте, отклик!'}}]
            }}));
            const oldRows = [
              {{
                qa: 'chatik-open-chat-777',
                chatId: '777',
                title: 'Senior Java Engineer',
                company: 'OldAckBank',
                dateStr: '{old_label}',
                snippet: 'Ваш отклик на рассмотрении',
                vacUrl: 'https://hh.ru/vacancy/777001',
                msgs: [
                  {{out: true, text: 'Здравствуйте! Меня заинтересовала вакансия.'}},
                  {{out: false, text: 'Спасибо за отклик! Ваш отклик на рассмотрении.'}}
                ]
              }},
              {{
                qa: 'chatik-open-chat-888',
                chatId: '888',
                title: 'Kotlin Lead',
                company: 'SilentCo',
                dateStr: '{(now - timedelta(days=15)).day} ноября',
                snippet: 'Напоминаю о себе',
                vacUrl: 'https://hh.ru/vacancy/888001',
                msgs: [
                  {{out: true, text: 'Добрый день! Напоминаю о своём отклике.'}}
                ]
              }}
            ];

            window.__sentMessages = [];

            function openChat(row) {{
              document.getElementById('chat-header').innerHTML =
                `<a data-qa="chatik-header-vacancy-link" href="${{row.vacUrl}}">${{row.title}}</a>`;
              document.getElementById('chat-messages').innerHTML = row.msgs.map((m, i) => `
                <div data-qa="chatik-chat-message-${{i}}" class="${{m.out ? 'outgoing' : 'incoming'}}">
                  <div data-qa="bubble" class="${{m.out ? 'outgoing' : 'incoming'}}">${{m.text}}</div>
                  <div data-qa="date">${{row.dateStr}}</div>
                </div>
              `).join('');
              const sendBtn = document.querySelector('[data-qa="chatik-send-message"]');
              const ta = document.querySelector('textarea[data-qa="text-input"]');
              sendBtn.onclick = () => {{
                window.__sentMessages.push({{chatId: row.chatId, text: ta.value}});
              }};
            }}

            function renderWindow() {{
              const top = listEl.scrollTop || 0;
              const rows = top < 250 ? freshRows : oldRows;
              winEl.innerHTML = rows.map(r => `
                <a data-qa="${{r.qa}}" href="/chat/${{r.chatId}}" style="display:block; height:40px;">
                  <span data-qa="chat-cell-title">${{r.title}}</span>
                  <span data-qa="chat-cell-subtitle">${{r.company}}</span>
                  <span data-qa="chat-cell-creation-time">${{r.dateStr}}</span>
                  <span data-qa="chat-cell-last-message">${{r.snippet}}</span>
                </a>
              `).join('');
              rows.forEach(r => {{
                const a = winEl.querySelector(`a[data-qa="${{r.qa}}"]`);
                if (a) a.onclick = (e) => {{ e.preventDefault(); openChat(r); }};
              }});
            }}

            listEl.addEventListener('scroll', renderWindow);
            renderWindow();
          </script>
        </body></html>
        """

        ack_hash = hh_chats_processor.compute_message_hash(
            f"Спасибо за отклик! Ваш отклик на рассмотрении. {old_label}"
        )
        qa_hash = hh_chats_processor.get_qa_answers_hash()
        chat_states = db.get_chat_states()
        hh_chats_processor.save_or_update_chat_state(
            chat_states,
            "https://hh.ru/vacancy/777001",
            url="https://hh.ru/vacancy/777001",
            qa="chatik-open-chat-777",
            chat_id="777",
            company="OldAckBank",
            title="Senior Java Engineer",
            status="waiting",
            remind_count=0,
            last_incoming_hash=ack_hash,
            next_check_not_before=(now - timedelta(days=2)).isoformat(),
            qa_hash=qa_hash,
        )
        hh_chats_processor.save_or_update_chat_state(
            chat_states,
            "https://hh.ru/vacancy/888001",
            url="https://hh.ru/vacancy/888001",
            qa="chatik-open-chat-888",
            chat_id="888",
            company="SilentCo",
            title="Kotlin Lead",
            status="reminded",
            remind_count=1,
            applied_at=(now - timedelta(days=16)).isoformat(),
            reminded_at=(now - timedelta(days=8)).isoformat(),
            next_check_not_before=(now - timedelta(days=1)).isoformat(),
        )
        for idx in range(12):
            hh_chats_processor.save_or_update_chat_state(
                chat_states,
                f"https://hh.ru/vacancy/{9000 + idx}",
                url=f"https://hh.ru/vacancy/{9000 + idx}",
                qa=f"chatik-open-chat-{1000 + idx}",
                chat_id=f"{1000 + idx}",
                company=f"FreshCo {idx}",
                title=f"Fresh Role {idx}",
                status="waiting",
                remind_count=0,
                last_msg_snippet="Отклик на вакансию",
                next_check_not_before=(now + timedelta(days=6)).isoformat(),
                qa_hash=qa_hash,
            )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(hh_chats_processor, "set_chats_unread_filter", return_value={"ok": True}), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(
                     hh_chats_processor,
                     "analyze_and_reply_hh_chat",
                     side_effect=AssertionError("analyze_and_reply_hh_chat не должен вызываться повторно при совпадении hash"),
                 ), \
                 patch.object(
                     hh_chats_processor,
                     "generate_followup_reminder",
                     return_value="Здравствуйте! Подскажите, пожалуйста, удалось ли рассмотреть моё резюме?",
                 ):
                answered, reminded, _ = hh_chats_processor.process_reminders_phase(
                    page=page,
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java",
                    qa_cfg={"answers": []},
                    candidate_cfg={},
                    history=[],
                    history_map={},
                    chat_states=db.get_chat_states(),
                    now=now,
                )

            sent = page.evaluate("() => window.__sentMessages")
            browser.close()

        self.assertEqual(answered, 0)
        self.assertEqual(reminded, 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["chatId"], "777")

        persisted_states = db.get_chat_states()
        self.assertEqual(persisted_states["https://hh.ru/vacancy/777001"]["status"], "reminded")
        self.assertEqual(persisted_states["https://hh.ru/vacancy/777001"]["remind_count"], 1)
        self.assertEqual(persisted_states["https://hh.ru/vacancy/888001"]["status"], "forgotten")

        silent_vac = db.get_vacancy_by_url("https://hh.ru/vacancy/888001")
        self.assertIsNotNone(silent_vac)
        self.assertEqual(silent_vac["status"], "МОЛЧАЛИВЫЙ_ОТКАЗ")


class TestGmailInboxAndFollowupsDedupRealChain(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    def test_inbox_skips_already_processed_threads_until_new_reply_arrives(self):
        """Реальный DOM Gmail + SQLite: письма (вкл. оставшиеся во Входящих и рекламу) не перепроверяются до нового ответа."""
        html = """
        <html><body>
          <div id="toolbar" class="D E G-atb" style="display:none;">
            <div class="G-atb"><div act="19" role="button" title="Назад к входящим">Назад</div></div>
          </div>
          <div id="list-view" role="main">
            <table><tbody id="rows-body"></tbody></table>
          </div>
          <div id="thread-view" style="display:none;">
            <h2 class="hP" id="thread-subj"></h2>
            <div id="thread-messages"></div>
          </div>
          <script>
            window.__openedThreads = [];
            window.__threads = [
              {
                rowTid: '193b0001',
                lastMsgId: 'msg_news_1',
                unread: true,
                sender: 'Tech Digest',
                email: 'digest@news.example.com',
                subject: 'Weekly Backend News',
                snippet: 'Top 10 Java articles this week',
                dateStr: '5 дек.',
                dateTitle: '5 дек. 2026 г., 10:00',
                msgCount: 1,
                urlHash: '#inbox/FMfcgzNews1',
                isAd: false,
                msgs: [{sender: 'digest@news.example.com', body: 'Top 10 Java articles this week'}]
              },
              {
                rowTid: '193b0002',
                lastMsgId: 'msg_wait_1',
                unread: true,
                sender: 'Acme HR',
                email: 'hr@acme.example.com',
                subject: 'Your application to Acme',
                snippet: 'Thank you for applying, we received your resume',
                dateStr: '5 дек.',
                dateTitle: '5 дек. 2026 г., 11:00',
                msgCount: 1,
                urlHash: '#inbox/FMfcgzWait2',
                isAd: false,
                msgs: [{sender: 'hr@acme.example.com', body: 'Thank you for applying, we received your resume'}]
              },
              {
                rowTid: '',
                lastMsgId: '',
                unread: false,
                sender: 'Global Plus',
                email: 'promo@globalplus.example.com',
                subject: 'Реклама·Global Plus: 50% Off',
                snippet: 'Limited time offer for new users',
                dateStr: '',
                dateTitle: '',
                msgCount: 1,
                urlHash: '#inbox/135',
                isAd: true,
                msgs: [{sender: 'promo@globalplus.example.com', body: 'Limited time offer for new users'}]
              }
            ];

            function renderInbox() {
              document.getElementById('list-view').style.display = 'block';
              document.getElementById('thread-view').style.display = 'none';
              document.getElementById('toolbar').style.display = 'none';
              if (location.hash !== '#inbox') {
                history.replaceState(null, '', '#inbox');
              }
              const tbody = document.getElementById('rows-body');
              tbody.innerHTML = window.__threads.map((t, idx) => `
                <tr class="zA ${t.unread ? 'zE' : 'yO'}"
                    ${t.rowTid ? `data-legacy-thread-id="${t.rowTid}"` : ''}
                    ${t.lastMsgId ? `data-legacy-last-message-id="${t.lastMsgId}"` : ''}
                    data-idx="${idx}">
                  <td class="yX xY">
                    <div class="yW">
                      <span class="bA4"><span class="${t.unread ? 'zF' : 'yP'}" email="${t.email}">${t.sender}</span></span>
                      ${t.msgCount > 1 ? `<span class="bx0">${t.msgCount}</span>` : ''}
                    </div>
                  </td>
                  <td>
                    <span class="bog">${t.subject}</span>
                    <span class="y2"> - ${t.snippet}</span>
                  </td>
                  <td class="xW xY"><span title="${t.dateTitle}">${t.dateStr}</span></td>
                </tr>
              `).join('');

              tbody.querySelectorAll('tr.zA').forEach((tr) => {
                const idx = parseInt(tr.getAttribute('data-idx'), 10);
                const openFn = () => {
                  const t = window.__threads[idx];
                  t.unread = false;
                  window.__openedThreads.push(t.urlHash);
                  history.replaceState(null, '', t.urlHash);
                  document.getElementById('list-view').style.display = 'none';
                  document.getElementById('toolbar').style.display = 'block';
                  document.getElementById('thread-view').style.display = 'block';
                  document.getElementById('thread-subj').innerText = t.subject;
                  document.getElementById('thread-messages').innerHTML = t.msgs.map(m => `
                    <div role="listitem">
                      <span class="gD" email="${m.sender}">${m.sender}</span>
                      <div class="a3s aiL">${m.body}</div>
                    </div>
                  `).join('');
                };
                tr.onclick = openFn;
              });
            }

            document.querySelector('[act="19"]').onclick = () => {
              renderInbox();
            };
            history.replaceState(null, '', '#inbox');
            renderInbox();
          </script>
        </body></html>
        """

        llm_calls = []

        def fake_analyze(client, model_name, cfg, email_data):
            llm_calls.append(email_data["subject"])
            subj = email_data["subject"]
            body = email_data["body"]
            if "Weekly Backend News" in subj or "Реклама" in subj:
                return {"is_job_related": False, "classification": "other", "company": "", "reason": "рассылка", "action_details": {}}
            if "Приглашаем на техническое интервью" in body:
                return {
                    "is_job_related": True,
                    "classification": "requires_action",
                    "company": "Acme",
                    "reason": "Приглашение на интервью",
                    "action_details": {"action_type": "uncertain_manual_review", "confidence": "low", "suggested_reply": ""},
                }
            return {"is_job_related": True, "classification": "confirmation", "company": "Acme", "reason": "автоподтверждение", "action_details": {}}

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            context.route(
                "https://mail.google.com/**",
                lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html),
            )
            page = context.new_page()
            page.goto("https://mail.google.com/mail/u/0/#inbox", wait_until="domcontentloaded")

            with patch.object(gmail_inbox_agent, "analyze_email_with_llm", side_effect=fake_analyze), \
                 patch.object(gmail_inbox_agent, "apply_label_and_remove_inbox", return_value=False), \
                 patch.object(gmail_inbox_agent, "notify_user_macos"):
                cache1 = gmail_inbox_agent.load_processed_threads()
                idx1 = gmail_inbox_agent._build_gmail_cache_index(cache1)
                res1 = {"total_scanned": 0, "rejections": 0, "attentions": 0, "waiting": 0, "replied": 0, "skipped": 0, "errors": 0}
                context, page = gmail_inbox_agent.scan_gmail_inbox_pages(
                    context=context, page=page, llm_client=object(), model_name="test-model", cfg={},
                    cache=cache1, cache_index=idx1, results=res1, streamer=None,
                )

                self.assertEqual(res1["total_scanned"], 3)
                self.assertEqual(len(llm_calls), 3)
                opened_run1 = page.evaluate("() => window.__openedThreads")
                self.assertEqual(len(opened_run1), 3)

                page.evaluate("""() => {
                  window.__openedThreads = [];
                  window.__threads[2].urlHash = '#inbox/999';
                  renderInbox();
                }""")
                cache2 = gmail_inbox_agent.load_processed_threads()
                idx2 = gmail_inbox_agent._build_gmail_cache_index(cache2)
                res2 = {"total_scanned": 0, "rejections": 0, "attentions": 0, "waiting": 0, "replied": 0, "skipped": 0, "errors": 0}
                context, page = gmail_inbox_agent.scan_gmail_inbox_pages(
                    context=context, page=page, llm_client=object(), model_name="test-model", cfg={},
                    cache=cache2, cache_index=idx2, results=res2, streamer=None,
                )

                self.assertEqual(res2["total_scanned"], 0)
                self.assertEqual(res2["skipped"], 3)
                self.assertEqual(len(llm_calls), 3)
                self.assertEqual(page.evaluate("() => window.__openedThreads"), [])

                page.evaluate("""() => {
                  window.__openedThreads = [];
                  const t = window.__threads[1];
                  t.unread = true;
                  t.msgCount = 2;
                  t.lastMsgId = 'msg_wait_2';
                  t.snippet = 'Приглашаем на техническое интервью во вторник!';
                  t.dateStr = '6 дек.';
                  t.dateTitle = '6 дек. 2026 г., 15:00';
                  t.msgs.push({sender: 'hr@acme.example.com', body: 'Приглашаем на техническое интервью во вторник!'});
                  renderInbox();
                }""")
                cache3 = gmail_inbox_agent.load_processed_threads()
                idx3 = gmail_inbox_agent._build_gmail_cache_index(cache3)
                res3 = {"total_scanned": 0, "rejections": 0, "attentions": 0, "waiting": 0, "replied": 0, "skipped": 0, "errors": 0}
                context, page = gmail_inbox_agent.scan_gmail_inbox_pages(
                    context=context, page=page, llm_client=object(), model_name="test-model", cfg={},
                    cache=cache3, cache_index=idx3, results=res3, streamer=None,
                )

                self.assertEqual(res3["total_scanned"], 1)
                self.assertEqual(res3["attentions"], 1)
                self.assertEqual(res3["skipped"], 2)
                self.assertEqual(len(llm_calls), 4)
                self.assertEqual(page.evaluate("() => window.__openedThreads"), ["#inbox/FMfcgzWait2"])

                persisted = db.get_gmail_threads()
                self.assertEqual(persisted["FMfcgzWait2"]["status"], "attention_required")
                self.assertEqual(persisted["FMfcgzWait2"]["msg_count"], 2)

            browser.close()

    def test_sent_followups_accounted_once_and_skip_replied_or_done_until_reminder_or_timeout(self):
        """Реальный DOM #sent + SQLite: письма с ответом/no-reply/отправленным follow-up не открываются повторно до таймаута."""
        now_base = datetime(2026, 12, 6, 15, 0, 0)
        d2 = (now_base - timedelta(days=2)).strftime("%-d дек. %Y г., 12:00")
        d6 = (now_base - timedelta(days=6)).strftime("%-d нояб. %Y г., 12:00")
        month_ru = {11: "нояб.", 12: "дек."}
        dt2 = now_base - timedelta(days=2)
        dt6 = now_base - timedelta(days=6)
        d2_str = f"{dt2.day} {month_ru[dt2.month]}"
        d2_title = f"{dt2.day} {month_ru[dt2.month]} {dt2.year} г., 12:00"
        d6_str = f"{dt6.day} {month_ru[dt6.month]}"
        d6_title = f"{dt6.day} {month_ru[dt6.month]} {dt6.year} г., 12:00"

        html = f"""
        <html><body>
          <div id="toolbar" class="D E G-atb" style="display:none;">
            <div class="G-atb"><div act="19" role="button" title="Назад к отправленным">Назад</div></div>
          </div>
          <div role="main">
            <div id="sent-list">
              <table><tbody id="sent-body"></tbody></table>
            </div>
            <div id="thread-view" style="display:none;">
              <h2 class="hP" id="thread-subj"></h2>
              <div id="thread-to"></div>
              <div id="thread-messages"></div>
            </div>
          </div>
          <script>
            window.__openedSent = [];
            window.__sentThreads = [
              {{
                rowTid: 'sent_fresh_1',
                lastMsgId: 'm_fresh',
                subject: 'Отклик на вакансию: Java Dev в FreshCo — Александр Линдеманн',
                snippet: 'Добрый день! Направляю резюме',
                dateStr: '{d2_str}',
                dateTitle: '{d2_title}',
                msgCount: 1,
                urlHash: '#sent/KtbxFresh1',
                toEmail: 'hr@freshco.example.com',
                msgs: [{{sender: 'contact.lindemann@gmail.com', body: 'Резюме'}}]
              }},
              {{
                rowTid: 'sent_replied_2',
                lastMsgId: 'm_rep_2',
                subject: 'Отклик на вакансию: Senior Java в RepliedCo — Александр Линдеманн',
                snippet: 'Здравствуйте, спасибо за отклик!',
                dateStr: '{d6_str}',
                dateTitle: '{d6_title}',
                msgCount: 2,
                urlHash: '#sent/KtbxReplied2',
                toEmail: 'hr@repliedco.example.com',
                msgs: [
                  {{sender: 'contact.lindemann@gmail.com', body: 'Резюме'}},
                  {{sender: 'hr@repliedco.example.com', body: 'Здравствуйте, спасибо за отклик!'}}
                ]
              }},
              {{
                rowTid: 'sent_noreply_3',
                lastMsgId: 'm_nr_1',
                subject: 'Отклик на вакансию: Kotlin Dev в NoReplyCo — Александр Линдеманн',
                snippet: 'Добрый день! Отклик',
                dateStr: '{d6_str}',
                dateTitle: '{d6_title}',
                msgCount: 1,
                urlHash: '#sent/KtbxNoReply3',
                toEmail: 'no-reply@ats.noreply.example.com',
                msgs: [{{sender: 'contact.lindemann@gmail.com', body: 'Резюме'}}]
              }},
              {{
                rowTid: 'sent_fu_4',
                lastMsgId: 'm_fu_1',
                subject: 'Отклик на вакансию: Tech Lead в FollowCo — Александр Линдеманн',
                snippet: 'Добрый день! Отклик',
                dateStr: '{d6_str}',
                dateTitle: '{d6_title}',
                msgCount: 1,
                urlHash: '#sent/KtbxFollow4',
                toEmail: 'hr@followco.example.com',
                msgs: [{{sender: 'contact.lindemann@gmail.com', body: 'Резюме'}}]
              }}
            ];

            function renderSent() {{
              document.getElementById('sent-list').style.display = 'block';
              document.getElementById('thread-view').style.display = 'none';
              document.getElementById('toolbar').style.display = 'none';
              if (location.hash !== '#sent') {{
                history.replaceState(null, '', '#sent');
              }}
              const tbody = document.getElementById('sent-body');
              tbody.innerHTML = window.__sentThreads.map((t, idx) => `
                <tr class="zA yO" data-legacy-thread-id="${{t.rowTid}}" data-legacy-last-message-id="${{t.lastMsgId}}" data-idx="${{idx}}">
                  <td class="yX xY">
                    <div class="yW">
                      <span class="bA4"><span class="yP">Кому: ${{t.toEmail}}</span></span>
                      ${{t.msgCount > 1 ? `<span class="bx0">${{t.msgCount}}</span>` : ''}}
                    </div>
                  </td>
                  <td>
                    <span class="bog">${{t.subject}}</span>
                    <span class="y2"> - ${{t.snippet}}</span>
                  </td>
                  <td class="xW xY"><span title="${{t.dateTitle}}">${{t.dateStr}}</span></td>
                </tr>
              `).join('');

              tbody.querySelectorAll('tr.zA').forEach((tr) => {{
                const idx = parseInt(tr.getAttribute('data-idx'), 10);
                const openFn = () => {{
                  const t = window.__sentThreads[idx];
                  window.__openedSent.push(t.urlHash);
                  history.replaceState(null, '', t.urlHash);
                  document.getElementById('sent-list').style.display = 'none';
                  document.getElementById('toolbar').style.display = 'block';
                  document.getElementById('thread-view').style.display = 'block';
                  document.getElementById('thread-subj').innerText = t.subject;
                  document.getElementById('thread-to').innerHTML = `<span email="${{t.toEmail}}">${{t.toEmail}}</span>`;
                  document.getElementById('thread-messages').innerHTML = t.msgs.map(m => `
                    <div role="listitem">
                      <span class="gD" email="${{m.sender}}">${{m.sender}}</span>
                      <div class="a3s aiL">${{m.body}}</div>
                    </div>
                  `).join('');
                }};
                tr.onclick = openFn;
              }});
            }}

            document.querySelector('[act="19"]').onclick = () => {{
              renderSent();
            }};
            history.replaceState(null, '', '#sent');
            renderSent();
          </script>
        </body></html>
        """

        sent_replies = []
        applied_labels = []

        def fake_reply(page, reply_text, attach_cv=False, cv_lang="ru", cfg=None):
            sent_replies.append(reply_text)
            return True

        def fake_label(page, label_name):
            applied_labels.append((page.url, label_name))
            return True

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            context.route(
                "https://mail.google.com/**",
                lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html),
            )
            page = context.new_page()
            page.goto("https://mail.google.com/mail/u/0/#sent", wait_until="domcontentloaded")

            with patch.object(gmail_inbox_agent, "reply_to_thread", side_effect=fake_reply), \
                 patch.object(gmail_inbox_agent, "apply_label_to_thread", side_effect=fake_label), \
                 patch.object(gmail_inbox_agent, "notify_user_macos"):
                _, page, st1 = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context, page=page, cfg={}, followup_min_days=5.0, timeout_days=14.0,
                    max_followups=5, dry_run=False, streamer=None, now=now_base,
                )
                self.assertEqual(st1["followups_sent"], 1)
                self.assertEqual(st1["auto_rejected"], 0)
                self.assertEqual(len(sent_replies), 1)
                opened_1 = page.evaluate("() => window.__openedSent")
                self.assertEqual(opened_1, ["#sent/KtbxReplied2", "#sent/KtbxNoReply3", "#sent/KtbxFollow4"])

                fu_prefix = sent_replies[0][:60]
                page.evaluate(
                    """([fuPrefix]) => {
                      window.__openedSent = [];
                      const fu = window.__sentThreads[3];
                      fu.msgCount = 2;
                      fu.lastMsgId = 'm_fu_2';
                      fu.snippet = fuPrefix;
                      fu.dateStr = '6 дек.';
                      fu.dateTitle = '6 дек. 2026 г., 15:05';
                      fu.msgs.push({sender: 'contact.lindemann@gmail.com', body: fuPrefix});
                      renderSent();
                    }""",
                    [fu_prefix],
                )

                _, page, st2 = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context, page=page, cfg={}, followup_min_days=5.0, timeout_days=14.0,
                    max_followups=5, dry_run=False, streamer=None, now=now_base + timedelta(days=1),
                )
                self.assertEqual(st2["followups_sent"], 0)
                self.assertEqual(st2["auto_rejected"], 0)
                self.assertEqual(page.evaluate("() => window.__openedSent"), [])

                _, page, st3 = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context, page=page, cfg={}, followup_min_days=5.0, timeout_days=14.0,
                    max_followups=5, dry_run=False, streamer=None, now=now_base + timedelta(days=2),
                )
                self.assertEqual(page.evaluate("() => window.__openedSent"), [])

                page.evaluate("""() => {
                  window.__sentThreads[0].dateStr = '5 дек.';
                  window.__sentThreads[0].dateTitle = '5 дек. 2026 г., 12:00';
                  window.__openedSent = [];
                  renderSent();
                }""")
                page.evaluate("""() => {
                  window.__sentThreads[0].dateStr = '12 дек.';
                  window.__sentThreads[0].dateTitle = '12 дек. 2026 г., 12:00';
                  renderSent();
                }""")
                _, page, st4 = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context, page=page, cfg={}, followup_min_days=5.0, timeout_days=14.0,
                    max_followups=5, dry_run=False, streamer=None, now=now_base + timedelta(days=9),
                )
                self.assertEqual(st4["auto_rejected"], 1)
                self.assertEqual(page.evaluate("() => window.__openedSent"), ["#sent/KtbxFollow4"])

                page.evaluate("() => { window.__openedSent = []; renderSent(); }")
                _, page, st5 = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context, page=page, cfg={}, followup_min_days=5.0, timeout_days=14.0,
                    max_followups=5, dry_run=False, streamer=None, now=now_base + timedelta(days=10),
                )
                self.assertEqual(st5["auto_rejected"], 0)
                self.assertEqual(page.evaluate("() => window.__openedSent"), [])

                persisted = db.get_gmail_threads()
                self.assertEqual(persisted["KtbxReplied2"]["status"], "employer_replied")
                self.assertEqual(persisted["KtbxNoReply3"]["status"], "no_reply_skipped")
                self.assertEqual(persisted["KtbxFollow4"]["status"], "auto_rejected_timeout")

            browser.close()


class TestHhUnreadFilterAndUnlimitedFollowupsRealChain(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()
        self._orig_report_path = error_reporter.DEFAULT_REPORT_PATH
        error_reporter.DEFAULT_REPORT_PATH = Path(self._tmp_dir.name) / "recurring_errors_report.md"

    def tearDown(self):
        error_reporter.DEFAULT_REPORT_PATH = self._orig_report_path
        self._teardown_temp_db()

    @staticmethod
    def _vision_resp(payload: dict):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
        )

    def test_hh_magritte_nested_label_unread_filter_and_vision_verification(self):
        """Реальный Magritte DOM (двойной label + dummy checkbox): кликает только внутреннюю ячейку и подтверждает Vision."""
        html = """
        <html><body>
          <label class="magritte-card" data-interactive="true">
            <input type="checkbox" id="outer-dummy-cb" />
            <div class="magritte-content">
              <label class="magritte-cell" data-qa="cell">
                <span data-qa="checkbox-container">
                  <input data-qa="chatik-checkbox-only-unread"
                         class="magritte-checkbox-input magritte-checkbox-input-unchecked"
                         type="checkbox" />
                  <span data-qa="checkbox"></span>
                </span>
                <span data-qa="cell-text-content" style="cursor:pointer;">Только непрочитанные</span>
              </label>
            </div>
          </label>
          <div id="chat-list"></div>
          <script>
            window.__onlyUnread = false;
            const rows = [
              { qa: 'chatik-open-chat-1', id: '1', title: 'Java Dev', company: 'UnreadCo', unread: 2, date: 'Сегодня' },
              { qa: 'chatik-open-chat-2', id: '2', title: 'Kotlin Dev', company: 'ReadCo', unread: 0, date: 'Вчера' }
            ];
            function render() {
              const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
              cb.checked = window.__onlyUnread;
              cb.className = window.__onlyUnread
                ? 'magritte-checkbox-input magritte-checkbox-input-checked'
                : 'magritte-checkbox-input magritte-checkbox-input-unchecked';
              const list = window.__onlyUnread ? rows.filter(r => r.unread > 0) : rows;
              document.getElementById('chat-list').innerHTML = list.map(r => `
                <a data-qa="${r.qa}" href="/chat/${r.id}">
                  <span data-qa="chat-cell-title">${r.title}</span>
                  <span data-qa="chat-cell-subtitle">${r.company}</span>
                  <span data-qa="chat-cell-creation-time">${r.date}</span>
                  ${r.unread > 0 ? `<span data-qa="chatik-info-badges">${r.unread}</span>` : ''}
                </a>
              `).join('');
            }
            // Имитируем реальный баг внешнего label: клик по outer-dummy-cb НЕ переключает фильтр,
            // а клик по [data-qa="cell-text-content"] корректно переключает React-состояние фильтра.
            document.querySelector('[data-qa="cell-text-content"]').addEventListener('click', (e) => {
              e.preventDefault();
              e.stopPropagation();
              window.__onlyUnread = !window.__onlyUnread;
              render();
            });
            render();
          </script>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch("ats.captcha_solver.resolve_vision_model", return_value="test-vision"), \
                 patch.object(
                     vision_inspector,
                     "safe_chat_completion",
                     return_value=self._vision_resp({
                         "checkbox_visible": True,
                         "is_unread_checkbox_checked": True,
                         "blocking_overlay": False,
                         "confirmed": True,
                         "reason": "Галочка 'Только непрочитанные' отмечена",
                     }),
                 ):
                res = hh_chats_processor.set_chats_unread_filter(page, enable=True, llm_client=object())

            items = hh_chats_processor.extract_chat_list_items(page)
            browser.close()

        self.assertTrue(res["confirmed"])
        self.assertTrue(res["dom_confirmed"])
        self.assertTrue(res["vision_confirmed"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["company"], "UnreadCo")
        self.assertEqual(db.get_recurring_error_incidents(min_occurrences=1), [])

    def test_hh_unread_filter_vision_failure_reports_incident_immediately_and_falls_back(self):
        """Если галочка не сработала по Vision, инцидент сразу регистрируется, а непрочитанные всё равно читаются."""
        html = """
        <html><body>
          <label class="magritte-cell" data-qa="cell">
            <input data-qa="chatik-checkbox-only-unread"
                   class="magritte-checkbox-input magritte-checkbox-input-unchecked"
                   type="checkbox" />
            <span data-qa="cell-text-content">Только непрочитанные</span>
          </label>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto;">
            <a data-qa="chatik-open-chat-101" href="/chat/101" style="display:block;">
              <span data-qa="chat-cell-title">Senior Java</span>
              <span data-qa="chat-cell-subtitle">AlertCo</span>
              <span data-qa="chat-cell-creation-time">Сегодня</span>
              <span data-qa="chat-cell-last-message">Какой у вас стек?</span>
              <span data-qa="chatik-info-badges">1</span>
            </a>
            <a data-qa="chatik-open-chat-102" href="/chat/102" style="display:block;">
              <span data-qa="chat-cell-title">Kotlin Dev</span>
              <span data-qa="chat-cell-subtitle">OldReadCo</span>
              <span data-qa="chat-cell-creation-time">Сегодня</span>
              <span data-qa="chat-cell-last-message">Спасибо</span>
            </a>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <textarea data-qa="text-input"></textarea>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            window.__opened = [];
            document.querySelector('a[data-qa="chatik-open-chat-101"]').onclick = (e) => {
              e.preventDefault();
              window.__opened.push('101');
              document.getElementById('chat-header').innerHTML = '<a data-qa="chatik-header-vacancy-link" href="https://hh.ru/vacancy/101001">Senior Java</a>';
              document.getElementById('chat-messages').innerHTML = '<div data-qa="chatik-chat-message-0" class="incoming"><div data-qa="bubble" class="incoming">Какой у вас стек?</div></div>';
            };
            document.querySelector('a[data-qa="chatik-open-chat-102"]').onclick = (e) => {
              e.preventDefault();
              window.__opened.push('102');
            };
          </script>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch("ats.captcha_solver.resolve_vision_model", return_value="test-vision"), \
                 patch.object(
                     vision_inspector,
                     "safe_chat_completion",
                     return_value=self._vision_resp({
                         "checkbox_visible": True,
                         "is_unread_checkbox_checked": False,
                         "blocking_overlay": False,
                         "confirmed": False,
                         "reason": "Галочка 'Только непрочитанные' осталась снятой",
                     }),
                 ), \
                 patch.object(error_reporter, "_classify_incident_with_llm", return_value=("hh:set_chats_unread_filter:hh_unread_checkbox_toggle_failed", "Перестала нажиматься галочка 'Только непрочитанные'", True)), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(hh_chats_processor, "confirm_or_edit_chat_reply", return_value=(True, "Java и Kotlin.")), \
                 patch.object(
                     hh_chats_processor,
                     "analyze_and_reply_hh_chat",
                     return_value={
                         "is_rejection": False,
                         "is_canned_ack": False,
                         "is_interview_or_meeting": False,
                         "is_unknown_question": False,
                         "has_question": True,
                         "question_summary": "Стек",
                         "needs_reply": True,
                         "action_type": "send_text",
                         "selected_option": None,
                         "reply_text": "Java и Kotlin.",
                     },
                 ):
                answered, page = hh_chats_processor.process_unread_chats_phase(
                    page=page,
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java",
                    qa_cfg={"answers": []},
                    candidate_cfg={},
                    history=[],
                    history_urls=set(),
                    chat_states=db.get_chat_states(),
                    now=datetime(2026, 12, 7, 15, 0, 0),
                )

            opened = page.evaluate("() => window.__opened")
            browser.close()

        self.assertEqual(answered, 1)
        self.assertEqual(opened, ["101"])
        payload = error_reporter.get_recurring_errors_payload(min_occurrences=2)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["occurrence_count"], 1)
        self.assertEqual(payload["items"][0]["error_signature"], "hh:set_chats_unread_filter:hh_unread_checkbox_toggle_failed")
        self.assertTrue(error_reporter.DEFAULT_REPORT_PATH.exists())

    def test_hh_unread_filter_vision_audit_waits_for_full_page_load(self):
        """Регрессия инцидента hh_checkbox_state_mismatch_after_click: Vision-аудит фильтра
        вызывается только после полной загрузки страницы (browser_resilience.wait_for_page_ready),
        а не на пустом экране загрузки SPA."""
        import http.server
        import threading
        from functools import partial

        html = """
        <html><head><title>\u0427\u0430\u0442\u044b</title></head><body>
          <div class="spinner" id="loader">\u0417\u0430\u0433\u0440\u0443\u0437\u043a\u0430...</div>
          <label class="magritte-cell" data-qa="cell">
            <input data-qa="chatik-checkbox-only-unread"
                   class="magritte-checkbox-input magritte-checkbox-input-unchecked"
                   type="checkbox" />
            <span data-qa="checkbox"></span>
            <span data-qa="cell-text-content" style="cursor:pointer;">\u0422\u043e\u043b\u044c\u043a\u043e \u043d\u0435\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043d\u044b\u0435</span>
          </label>
          <div data-qa="chatik-chat-list" id="chat-list"></div>
          <script>
            window.__onlyUnread = false;
            const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
            document.querySelector('[data-qa="cell-text-content"]').addEventListener('click', () => {
              window.__onlyUnread = !window.__onlyUnread;
              cb.checked = window.__onlyUnread;
              cb.className = window.__onlyUnread
                ? 'magritte-checkbox-input magritte-checkbox-input-checked'
                : 'magritte-checkbox-input magritte-checkbox-input-unchecked';
            });
            // \u0418\u043c\u0438\u0442\u0430\u0446\u0438\u044f \u043c\u0435\u0434\u043b\u0435\u043d\u043d\u043e\u0439 \u0437\u0430\u0433\u0440\u0443\u0437\u043a\u0438 hh.ru/chat: \u0447\u0435\u043a\u0431\u043e\u043a\u0441 \u0435\u0441\u0442\u044c \u0432 DOM \u0441\u0440\u0430\u0437\u0443,
            // \u043d\u043e \u0441\u0442\u0440\u0430\u043d\u0438\u0446\u0430 \u043e\u0441\u0442\u0430\u0435\u0442\u0441\u044f \u00ab\u043d\u0435\u0433\u043e\u0442\u043e\u0432\u043e\u0439\u00bb (\u0441\u043f\u0438\u043d\u043d\u0435\u0440 + \u043c\u0430\u043b\u043e \u0442\u0435\u043a\u0441\u0442\u0430) \u0435\u0449\u0435 3 \u0441\u0435\u043a\u0443\u043d\u0434\u044b.
            setTimeout(() => {
              document.getElementById('loader').remove();
              const rows = [
                { qa: 'chatik-open-chat-101', title: 'Senior Java', company: 'UnreadCo', unread: 1, date: '\u0421\u0435\u0433\u043e\u0434\u043d\u044f', msg: '\u0417\u0434\u0440\u0430\u0432\u0441\u0442\u0432\u0443\u0439\u0442\u0435!' },
                { qa: 'chatik-open-chat-102', title: 'Kotlin Dev', company: 'ReadCo', unread: 0, date: '\u0412\u0447\u0435\u0440\u0430', msg: '\u0421\u043f\u0430\u0441\u0438\u0431\u043e' }
              ];
              document.getElementById('chat-list').innerHTML = rows.map(r => `
                <a data-qa="${r.qa}" href="/chat/101" style="display:block;">
                  <span data-qa="chat-cell-title">${r.title}</span>
                  <span data-qa="chat-cell-subtitle">${r.company}</span>
                  <span data-qa="chat-cell-creation-time">${r.date}</span>
                  <span data-qa="chat-cell-last-message">${r.msg}</span>
                  ${r.unread ? '<span data-qa="chatik-info-badges">' + r.unread + '</span>' : ''}
                </a>`).join('');
              document.body.insertAdjacentHTML('beforeend',
                '<p>' + '\u041b\u0435\u043d\u0442\u0430 \u0434\u0438\u0430\u043b\u043e\u0433\u043e\u0432 HeadHunter: \u0447\u0430\u0442\u044b, \u043e\u0442\u043a\u043b\u0438\u043a\u0438 \u0438 \u0444\u0438\u043b\u044c\u0442\u0440\u044b \u043d\u0435\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043d\u044b\u0445 \u0441\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0439. '.repeat(12) + '</p>');
              window.__pageLoadedAt = Date.now();
            }, 3000);
          </script>
        </body></html>
        """

        class _QuietHTTPHandler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "index.html").write_text(html, encoding="utf-8")
            handler = partial(_QuietHTTPHandler, directory=tmp)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    page = browser.new_page()
                    page.goto(f"http://127.0.0.1:{port}/index.html")

                    audit_states = []

                    def _fake_vision(**kwargs):
                        audit_states.append({
                            "spinner_present": page.evaluate("() => Boolean(document.querySelector('.spinner'))"),
                            "body_len": page.evaluate("() => document.body.innerText.length"),
                        })
                        return self._vision_resp({
                            "checkbox_visible": True,
                            "is_unread_checkbox_checked": True,
                            "blocking_overlay": False,
                            "confirmed": True,
                            "reason": "\u0413\u0430\u043b\u043e\u0447\u043a\u0430 \u0422\u043e\u043b\u044c\u043a\u043e \u043d\u0435\u043f\u0440\u043e\u0447\u0438\u0442\u0430\u043d\u043d\u044b\u0435 \u043e\u0442\u043c\u0435\u0447\u0435\u043d\u0430",
                        })

                    with patch("ats.captcha_solver.resolve_vision_model", return_value="test-vision"), \
                         patch.object(vision_inspector, "safe_chat_completion", side_effect=_fake_vision):
                        res = hh_chats_processor.set_chats_unread_filter(
                            page=page, enable=True, llm_client=object(),
                        )

                    browser.close()
            finally:
                server.shutdown()
                server.server_close()

        self.assertTrue(res["confirmed"], res)
        self.assertTrue(res["dom_confirmed"])
        self.assertTrue(res["vision_confirmed"])
        self.assertTrue(audit_states)
        for st in audit_states:
            self.assertFalse(st["spinner_present"], "Vision-\u0430\u0443\u0434\u0438\u0442 \u0432\u044b\u0437\u0432\u0430\u043d \u0434\u043e \u043f\u043e\u043b\u043d\u043e\u0439 \u0437\u0430\u0433\u0440\u0443\u0437\u043a\u0438 \u0441\u0442\u0440\u0430\u043d\u0438\u0446\u044b")
            self.assertGreaterEqual(st["body_len"], 600)

    def test_hh_stealth_srcdoc_iframe_does_not_corrupt_body_width(self):
        """Регрессия hh_chats_messenger_not_loaded_wrong_page: browser_resilience.apply_stealth()
        (iframe_content_window=False) не подменяет contentWindow у srcdoc-iframe на верхний window,
        поэтому скрипт фингерпринтинга (FingerprintJS) не растягивает document.body до 4000px."""
        from core import browser_resilience

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1080, "height": 1920})
            page = ctx.new_page()
            browser_resilience.apply_stealth(page)
            page.set_content(
                "<html><body style='margin:0;'><div style='width:960px;margin:0 auto;'>"
                "<input data-qa='chatik-checkbox-only-unread' type='checkbox' />"
                "</div></body></html>"
            )
            result = page.evaluate("""async () => {
                const iframe = document.createElement('iframe');
                iframe.style.display = 'none';
                iframe.srcdoc = '<!doctype html><html><body></body></html>';
                document.body.appendChild(iframe);
                await new Promise(r => setTimeout(r, 80));
                const sameAsTop = (iframe.contentWindow === window);
                if (iframe.contentWindow && iframe.contentWindow.document && iframe.contentWindow.document.body) {
                    const ib = iframe.contentWindow.document.body;
                    ib.style.width = '4000px';
                    ib.style.webkitTextSizeAdjust = 'none';
                    ib.style.zoom = '1';
                }
                iframe.remove();
                const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
                return {
                    sameAsTop,
                    bodyInlineWidth: document.body.style.width,
                    bodyClientWidth: document.body.clientWidth,
                    cbX: cb ? Math.round(cb.getBoundingClientRect().x) : -1,
                };
            }""")
            ctx.close()
            browser.close()

        self.assertFalse(result["sameAsTop"])
        self.assertEqual(result["bodyInlineWidth"], "")
        self.assertEqual(result["bodyClientWidth"], 1080)
        self.assertLess(result["cbX"], 1080)

    def test_hh_unread_filter_retry_recovers_offscreen_layout_without_untoggling(self):
        """Если после клика DOM уже подтвердил галочку (dom_confirmed=True), а Vision вернул
        checkbox_visible=False из-за улёта верстки (body.style.width='4000px'), ретрай восстанавливает
        вьюпорт и НЕ кликает чекбокс повторно (не снимает галочку обратно)."""
        html = """<!DOCTYPE html>
        <html><head><title>Чаты</title></head>
        <body style="margin:0;">
          <div style="width:960px; margin:0 auto;">
            <label class="magritte-card">
              <input type="checkbox" />
              <label class="magritte-cell" data-qa="cell">
                <input data-qa="chatik-checkbox-only-unread"
                       class="magritte-checkbox-input magritte-checkbox-input-unchecked"
                       type="checkbox" />
                <span data-qa="cell-text-content" style="cursor:pointer;">Только непрочитанные</span>
              </label>
            </label>
            <div data-qa="chatik-chat-list">
              <a data-qa="chatik-open-chat-101" href="/chat/101" style="display:block;">
                <span data-qa="chat-cell-title">Senior Java</span>
                <span data-qa="chat-cell-subtitle">UnreadCo</span>
                <span data-qa="chat-cell-creation-time">Сегодня</span>
                <span data-qa="chat-cell-last-message">Добрый день!</span>
                <span data-qa="chatik-info-badges">1</span>
              </a>
            </div>
            <p>""" + ("Лента диалогов HeadHunter для проверки фильтра непрочитанных. " * 8) + """</p>
          </div>
          <script>
            window.__onlyUnread = false;
            window.__clickCount = 0;
            const cb = document.querySelector('input[data-qa="chatik-checkbox-only-unread"]');
            document.querySelector('[data-qa="cell-text-content"]').addEventListener('click', () => {
              window.__clickCount += 1;
              window.__onlyUnread = !window.__onlyUnread;
              cb.checked = window.__onlyUnread;
              cb.className = window.__onlyUnread
                ? 'magritte-checkbox-input magritte-checkbox-input-checked'
                : 'magritte-checkbox-input magritte-checkbox-input-unchecked';
            });
          </script>
        </body></html>
        """

        vision_calls = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1080, "height": 1920})
            page = ctx.new_page()
            page.set_content(html)

            def _fake_vision(**kwargs):
                call_idx = len(vision_calls)
                if call_idx == 0:
                    # Имитируем асинхронный сбой верстки прямо перед первым снимком Vision
                    page.evaluate("() => { document.body.style.width = '4000px'; document.body.style.zoom = '1'; }")
                    st = hh_chats_processor._read_hh_unread_filter_state(page)
                    vision_calls.append({"call": 1, "inViewport": st.get("inViewport"), "bodyWidth": st.get("bodyWidth")})
                    return self._vision_resp({
                        "checkbox_visible": False,
                        "is_unread_checkbox_checked": False,
                        "blocking_overlay": False,
                        "confirmed": False,
                        "reason": "Чекбокс не виден на скриншоте (видно пустое белое пространство).",
                    })
                st = hh_chats_processor._read_hh_unread_filter_state(page)
                vision_calls.append({"call": 2, "inViewport": st.get("inViewport"), "bodyWidth": st.get("bodyWidth")})
                return self._vision_resp({
                    "checkbox_visible": bool(st.get("inViewport")),
                    "is_unread_checkbox_checked": bool(st.get("isChecked")),
                    "blocking_overlay": False,
                    "confirmed": bool(st.get("inViewport") and st.get("isChecked")),
                    "reason": "Чекбокс виден и отмечен.",
                })

            with patch("ats.captcha_solver.resolve_vision_model", return_value="test-vision"), \
                 patch.object(vision_inspector, "safe_chat_completion", side_effect=_fake_vision):
                res = hh_chats_processor.set_chats_unread_filter(page=page, enable=True, llm_client=object())

            click_count = page.evaluate("() => window.__clickCount")
            final_dom = hh_chats_processor._read_hh_unread_filter_state(page)
            ctx.close()
            browser.close()

        self.assertEqual(len(vision_calls), 2)
        self.assertFalse(vision_calls[0]["inViewport"])
        self.assertEqual(vision_calls[0]["bodyWidth"], 4000)
        self.assertTrue(vision_calls[1]["inViewport"])
        self.assertEqual(vision_calls[1]["bodyWidth"], 1080)
        self.assertEqual(click_count, 1, "Ретрай не должен снимать уже установленную в DOM галочку повторным кликом")
        self.assertTrue(res["confirmed"], res)
        self.assertTrue(res["dom_confirmed"])
        self.assertTrue(res["vision_confirmed"])
        self.assertTrue(final_dom["isChecked"])
        self.assertTrue(final_dom["inViewport"])
        self.assertEqual(db.get_recurring_error_incidents(min_occurrences=1), [])

    def test_hh_unread_phase_analyzes_chat_even_when_input_unavailable(self):
        """Если поле ввода недоступно и готовых кнопок нет — сообщение ВСЁ РАВНО анализируется LLM;
        откладывается только текстовая отправка (без prompting пользователя), статус нейтрален для ретрая."""
        html = """
        <html><body>
          <label class="magritte-cell" data-qa="cell">
            <input data-qa="chatik-checkbox-only-unread"
                   class="magritte-checkbox-input magritte-checkbox-input-checked"
                   type="checkbox" />
            <span data-qa="cell-text-content">Только непрочитанные</span>
          </label>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto;">
            <a data-qa="chatik-open-chat-101" href="/chat/101" style="display:block;">
              <span data-qa="chat-cell-title">Senior Java</span>
              <span data-qa="chat-cell-subtitle">NoInputCo</span>
              <span data-qa="chat-cell-creation-time">Сегодня</span>
              <span data-qa="chat-cell-last-message">Какой у вас стек?</span>
              <span data-qa="chatik-info-badges">1</span>
            </a>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            window.__opened = [];
            document.querySelector('a[data-qa="chatik-open-chat-101"]').onclick = (e) => {
              e.preventDefault();
              window.__opened.push('101');
              document.getElementById('chat-header').innerHTML = '<a data-qa="chatik-header-vacancy-link" href="https://hh.ru/vacancy/101001">Senior Java</a>';
              document.getElementById('chat-messages').innerHTML = '<div data-qa="chatik-chat-message-0" class="incoming"><div data-qa="bubble" class="incoming">Какой у вас стек?</div></div>';
            };
          </script>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(
                vision_inspector,
                "verify_hh_unread_filter_visually",
                return_value={"checked": True, "confirmed": True, "reason": ""},
            ), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(
                     hh_chats_processor,
                     "analyze_and_reply_hh_chat",
                     return_value={
                         "is_rejection": False,
                         "is_canned_ack": False,
                         "is_interview_or_meeting": False,
                         "is_unknown_question": False,
                         "has_question": True,
                         "question_summary": "Какой стек?",
                         "needs_reply": True,
                         "action_type": "send_text",
                         "selected_option": None,
                         "reply_text": "Java и Kotlin.",
                     },
                 ) as mock_analyze, \
                 patch.object(hh_chats_processor, "confirm_or_edit_chat_reply", return_value=(True, "Java и Kotlin.")) as mock_confirm:
                answered, page = hh_chats_processor.process_unread_chats_phase(
                    page=page,
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java",
                    qa_cfg={"answers": []},
                    candidate_cfg={},
                    history=[],
                    history_urls=set(),
                    chat_states=db.get_chat_states(),
                    now=datetime(2026, 12, 7, 15, 0, 0),
                )

            opened = page.evaluate("() => window.__opened")
            browser.close()

        self.assertEqual(opened, ["101"])
        self.assertEqual(mock_analyze.call_count, 1)
        self.assertEqual(answered, 0)
        mock_confirm.assert_not_called()
        states = db.get_chat_states()
        self.assertFalse(
            any(s.get("status") in ("rejected", "interview", "forgotten") for s in states.values())
        )
        self.assertFalse(
            any(s.get("company") == "NoInputCo" and s.get("last_incoming_hash") for s in states.values())
        )

    def test_hh_unread_phase_continues_when_input_unavailable_but_option_buttons_exist(self):
        """Если поле ввода заблокировано, но есть готовые кнопки-ответов — обработка продолжается через кнопки (LLM вызывается)."""
        html = """
        <html><body>
          <label class="magritte-cell" data-qa="cell">
            <input data-qa="chatik-checkbox-only-unread"
                   class="magritte-checkbox-input magritte-checkbox-input-checked"
                   type="checkbox" />
            <span data-qa="cell-text-content">Только непрочитанные</span>
          </label>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto;">
            <a data-qa="chatik-open-chat-101" href="/chat/101" style="display:block;">
              <span data-qa="chat-cell-title">Senior Java</span>
              <span data-qa="chat-cell-subtitle">BotCo</span>
              <span data-qa="chat-cell-creation-time">Сегодня</span>
              <span data-qa="chat-cell-last-message">Пройдите интервью с ботом</span>
              <span data-qa="chatik-info-badges">1</span>
            </a>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <textarea data-qa="text-input" disabled></textarea>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            window.__opened = [];
            document.querySelector('a[data-qa="chatik-open-chat-101"]').onclick = (e) => {
              e.preventDefault();
              window.__opened.push('101');
              document.getElementById('chat-header').innerHTML = '<a data-qa="chatik-header-vacancy-link" href="https://hh.ru/vacancy/101001">Senior Java</a>';
              document.getElementById('chat-messages').innerHTML = '<div data-qa="chatik-chat-message-0" class="incoming"><div data-qa="bubble" class="incoming">Пройдите интервью с ботом</div><button data-qa="quick-repl-option">Готов созвониться</button></div>';
            };
          </script>
        </body></html>
        """

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(
                vision_inspector,
                "verify_hh_unread_filter_visually",
                return_value={"checked": True, "confirmed": True, "reason": ""},
            ), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(
                     hh_chats_processor,
                     "analyze_and_reply_hh_chat",
                     return_value={
                         "is_rejection": False,
                         "is_canned_ack": True,
                         "is_interview_or_meeting": False,
                         "is_unknown_question": False,
                         "has_question": False,
                         "question_summary": "",
                         "needs_reply": False,
                         "action_type": None,
                         "selected_option": None,
                         "reply_text": "",
                     },
                 ) as mock_analyze, \
                 patch.object(hh_chats_processor, "confirm_or_edit_chat_reply", return_value=(True, "")):
                answered, page = hh_chats_processor.process_unread_chats_phase(
                    page=page,
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java",
                    qa_cfg={"answers": []},
                    candidate_cfg={},
                    history=[],
                    history_urls=set(),
                    chat_states=db.get_chat_states(),
                    now=datetime(2026, 12, 7, 15, 0, 0),
                )

            opened = page.evaluate("() => window.__opened")
            browser.close()

        self.assertEqual(opened, ["101"])
        self.assertGreaterEqual(mock_analyze.call_count, 1)
        self.assertEqual(answered, 0)
        states = db.get_chat_states()
        self.assertTrue(any(s.get("status") == "waiting" for s in states.values()))

    def test_hh_reminders_scrolls_beyond_40_and_sends_followup_for_28_day_old_chat(self):
        """Без лимита 40 скроллов / 21 дня: доходит до >45 скроллов и шлёт напоминание чату старше 3 недель без ответа."""
        now = datetime(2026, 12, 7, 14, 0, 0)
        old_dt = now - timedelta(days=28)
        month_names = {10: "октября", 11: "ноября", 12: "декабря"}
        old_label = f"{old_dt.day} {month_names[old_dt.month]}"

        html = f"""
        <html><body>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto;">
            <div id="spacer" style="height: 12000px; position: relative;">
              <div id="list-window" style="position: relative;"></div>
            </div>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <textarea data-qa="text-input"></textarea>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            const listEl = document.querySelector('[data-qa="chatik-chat-list"]');
            const winEl = document.getElementById('list-window');
            const rows = Array.from({{length: 99}}, (_, idx) => ({{
              qa: `chatik-open-chat-${{2000 + idx}}`,
              chatId: `${{2000 + idx}}`,
              title: `Role ${{idx}}`,
              company: `FreshCo ${{idx}}`,
              dateStr: 'Сегодня',
              snippet: 'Отклик на вакансию',
              vacUrl: `https://hh.ru/vacancy/${{5000 + idx}}`,
              msgs: [{{out: true, text: 'Отклик!'}}]
            }}));
            rows.push({{
              qa: 'chatik-open-chat-9999',
              chatId: '9999',
              title: 'Principal Java',
              company: 'DeepArchiveCo',
              dateStr: '{old_label}',
              snippet: 'Отклик на вакансию',
              vacUrl: 'https://hh.ru/vacancy/9999001',
              msgs: [{{out: true, text: 'Здравствуйте! Отклик на вакансию.'}}]
            }});
            window.__sentMessages = [];

            function openChat(row) {{
              document.getElementById('chat-header').innerHTML = `<a data-qa="chatik-header-vacancy-link" href="${{row.vacUrl}}">${{row.title}}</a>`;
              document.getElementById('chat-messages').innerHTML = row.msgs.map((m, i) => `
                <div data-qa="chatik-chat-message-${{i}}" class="outgoing">
                  <div data-qa="bubble" class="outgoing">${{m.text}}</div>
                  <div data-qa="date">${{row.dateStr}}</div>
                </div>
              `).join('');
              const sendBtn = document.querySelector('[data-qa="chatik-send-message"]');
              const ta = document.querySelector('textarea[data-qa="text-input"]');
              sendBtn.onclick = () => {{ window.__sentMessages.push({{chatId: row.chatId, text: ta.value}}); }};
            }}

            function renderWindow() {{
              const top = listEl.scrollTop || 0;
              const startIdx = Math.min(rows.length - 5, Math.floor(top / 118));
              const slice = rows.slice(Math.max(0, startIdx), Math.max(0, startIdx) + 6);
              winEl.innerHTML = slice.map(r => `
                <a data-qa="${{r.qa}}" href="/chat/${{r.chatId}}" style="display:block; height:40px;">
                  <span data-qa="chat-cell-title">${{r.title}}</span>
                  <span data-qa="chat-cell-subtitle">${{r.company}}</span>
                  <span data-qa="chat-cell-creation-time">${{r.dateStr}}</span>
                  <span data-qa="chat-cell-last-message">${{r.snippet}}</span>
                </a>
              `).join('');
              slice.forEach(r => {{
                const a = winEl.querySelector(`a[data-qa="${{r.qa}}"]`);
                if (a) a.onclick = (e) => {{ e.preventDefault(); openChat(r); }};
              }});
            }}
            listEl.addEventListener('scroll', renderWindow);
            renderWindow();
          </script>
        </body></html>
        """

        qa_hash = hh_chats_processor.get_qa_answers_hash()
        chat_states = db.get_chat_states()
        for idx in range(99):
            hh_chats_processor.save_or_update_chat_state(
                chat_states,
                f"https://hh.ru/vacancy/{5000 + idx}",
                url=f"https://hh.ru/vacancy/{5000 + idx}",
                qa=f"chatik-open-chat-{2000 + idx}",
                chat_id=f"{2000 + idx}",
                company=f"FreshCo {idx}",
                title=f"Role {idx}",
                status="waiting",
                remind_count=0,
                last_msg_snippet="Отклик на вакансию",
                next_check_not_before=(now + timedelta(days=5)).isoformat(),
                qa_hash=qa_hash,
            )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(hh_chats_processor, "set_chats_unread_filter", return_value={"confirmed": True}), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(hh_chats_processor, "generate_followup_reminder", return_value="Напоминаю о резюме!"):
                answered, reminded, _ = hh_chats_processor.process_reminders_phase(
                    page=page,
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java",
                    qa_cfg={"answers": []},
                    candidate_cfg={},
                    history=[],
                    history_map={},
                    chat_states=db.get_chat_states(),
                    now=now,
                )

            sent = page.evaluate("() => window.__sentMessages")
            browser.close()

        self.assertEqual(answered, 0)
        self.assertEqual(reminded, 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["chatId"], "9999")
        persisted = db.get_chat_states()
        self.assertEqual(persisted["https://hh.ru/vacancy/9999001"]["status"], "reminded")
        self.assertEqual(persisted["https://hh.ru/vacancy/9999001"]["remind_count"], 1)

    def test_gmail_sent_followups_unlimited_paginates_and_reminds_older_than_14_days(self):
        """Gmail #sent: без лимита 5/40, пагинирует на стр. 2 и шлёт напоминания даже письмам старше 14 дней без follow-up."""
        now_base = datetime(2026, 12, 7, 15, 0, 0)
        month_ru = {11: "нояб.", 12: "дек."}

        def make_entry(idx, days_old):
            dt = now_base - timedelta(days=days_old)
            return {
                "rowTid": f"sent_old_{idx}",
                "lastMsgId": f"m_old_{idx}",
                "subject": f"Отклик на вакансию: Java Dev {idx} в OldCo{idx} — Александр Линдеманн",
                "snippet": "Добрый день! Резюме",
                "dateStr": f"{dt.day} {month_ru[dt.month]}",
                "dateTitle": f"{dt.day} {month_ru[dt.month]} {dt.year} г., 12:00",
                "msgCount": 1,
                "urlHash": f"#sent/KtbxOld{idx}",
                "toEmail": f"hr{idx}@oldco{idx}.example.com",
                "msgs": [{"sender": "contact.lindemann@gmail.com", "body": "Резюме"}],
            }

        page1_items = [make_entry(i, 9) for i in range(1, 5)]
        page2_items = [make_entry(5, 10), make_entry(6, 18)]

        html = f"""
        <html><body>
          <div id="toolbar" class="D E G-atb" style="display:none;">
            <div class="G-atb"><div act="19" role="button" title="Назад к отправленным">Назад</div></div>
          </div>
          <div id="pager">
            <div id="older-btn" role="button" aria-label="Старые">Старые</div>
          </div>
          <div role="main">
            <div id="sent-list"><table><tbody id="sent-body"></tbody></table></div>
            <div id="thread-view" style="display:none;">
              <h2 class="hP" id="thread-subj"></h2>
              <div id="thread-to"></div>
              <div id="thread-messages"></div>
            </div>
          </div>
          <script>
            window.__page = 1;
            window.__pages = {{
              1: {json.dumps(page1_items, ensure_ascii=False)},
              2: {json.dumps(page2_items, ensure_ascii=False)}
            }};
            function renderSent() {{
              document.getElementById('sent-list').style.display = 'block';
              document.getElementById('thread-view').style.display = 'none';
              document.getElementById('toolbar').style.display = 'none';
              const targetHash = window.__page === 1 ? '#sent' : '#sent/p2';
              if (location.hash !== targetHash) history.replaceState(null, '', targetHash);
              const older = document.getElementById('older-btn');
              older.setAttribute('aria-disabled', window.__page >= 2 ? 'true' : 'false');
              const rows = window.__pages[window.__page] || [];
              const tbody = document.getElementById('sent-body');
              tbody.innerHTML = rows.map((t, idx) => `
                <tr class="zA yO" data-legacy-thread-id="${{t.rowTid}}" data-legacy-last-message-id="${{t.lastMsgId}}" data-idx="${{idx}}">
                  <td class="yX xY"><div class="yW"><span class="bA4"><span class="yP">Кому: ${{t.toEmail}}</span></span></div></td>
                  <td><span class="bog">${{t.subject}}</span><span class="y2"> - ${{t.snippet}}</span></td>
                  <td class="xW xY"><span title="${{t.dateTitle}}">${{t.dateStr}}</span></td>
                </tr>
              `).join('');
              tbody.querySelectorAll('tr.zA').forEach((tr) => {{
                const idx = parseInt(tr.getAttribute('data-idx'), 10);
                tr.onclick = () => {{
                  const t = rows[idx];
                  history.replaceState(null, '', t.urlHash);
                  document.getElementById('sent-list').style.display = 'none';
                  document.getElementById('toolbar').style.display = 'block';
                  document.getElementById('thread-view').style.display = 'block';
                  document.getElementById('thread-subj').innerText = t.subject;
                  document.getElementById('thread-to').innerHTML = `<span email="${{t.toEmail}}">${{t.toEmail}}</span>`;
                  document.getElementById('thread-messages').innerHTML = t.msgs.map(m => `
                    <div role="listitem"><span class="gD" email="${{m.sender}}">${{m.sender}}</span><div class="a3s aiL">${{m.body}}</div></div>
                  `).join('');
                }};
              }});
            }}
            document.getElementById('older-btn').onclick = () => {{
              if (window.__page < 2) {{ window.__page += 1; renderSent(); }}
            }};
            document.querySelector('[act="19"]').onclick = () => {{ renderSent(); }};
            history.replaceState(null, '', '#sent');
            renderSent();
          </script>
        </body></html>
        """

        sent_replies = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            context.route(
                "https://mail.google.com/**",
                lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html),
            )
            page = context.new_page()
            page.goto("https://mail.google.com/mail/u/0/#sent", wait_until="domcontentloaded")

            with patch.object(gmail_inbox_agent, "reply_to_thread", side_effect=lambda pg, txt, **kw: sent_replies.append(txt) or True), \
                 patch.object(gmail_inbox_agent, "apply_label_to_thread", return_value=True), \
                 patch.object(gmail_inbox_agent, "notify_user_macos"):
                _, page, st = gmail_inbox_agent.process_followups_and_stale_applications(
                    context=context,
                    page=page,
                    cfg={},
                    followup_min_days=7.0,
                    timeout_days=14.0,
                    max_followups=0,
                    dry_run=False,
                    streamer=None,
                    now=now_base,
                )
            browser.close()

        self.assertEqual(st["followups_sent"], 6)
        self.assertEqual(st["auto_rejected"], 0)
        self.assertEqual(len(sent_replies), 6)
        persisted = db.get_gmail_threads()
        self.assertEqual(persisted["KtbxOld6"]["status"], "followed_up")
        self.assertTrue(persisted["KtbxOld6"]["follow_up_sent"])

    def test_hh_chats_never_reanalyze_unchanged_messages_across_date_and_read_changes(self):
        """Не переоткрывает и не переанализирует HH-чаты при смене 'Сегодня'/'Вчера'/'Непрочитанные сообщения' и правке Q&A."""
        now0 = datetime(2026, 12, 7, 15, 0, 0)
        html = """
        <html><body>
          <div data-qa="chatik-chat-list" style="height: 300px; overflow-y: auto;">
            <a data-qa="chatik-open-chat-555" href="/chat/555" style="display:block;">
              <span data-qa="chat-cell-title">Senior Java</span>
              <span data-qa="chat-cell-subtitle">StableCo</span>
              <span id="card-date" data-qa="chat-cell-creation-time">Сегодня</span>
              <span id="card-snippet" data-qa="chat-cell-last-message">Рассмотрим ваше\u00a0резюме.</span>
              <span id="card-badge" data-qa="chatik-info-badges">1</span>
            </a>
          </div>
          <div data-qa="chatik-layout">
            <div id="chat-header"></div>
            <div id="chat-messages"></div>
            <textarea data-qa="text-input"></textarea>
            <button data-qa="chatik-send-message">Отправить</button>
          </div>
          <script>
            window.__opened = 0;
            window.__sent = [];
            window.__msgState = {
              msgId: '16513383545',
              headerLine: 'Сегодня',
              unreadBanner: 'Непрочитанные сообщения',
              bodyText: 'Рассмотрим ваше резюме.'
            };
            function renderChat() {
              const s = window.__msgState;
              document.getElementById('chat-header').innerHTML =
                '<a data-qa="chatik-header-vacancy-link" href="https://hh.ru/vacancy/555001">Senior Java</a>';
              document.getElementById('chat-messages').innerHTML = `
                <div data-qa="chatik-chat-message-${s.msgId}" class="incoming">
                  ${s.headerLine ? `<div>${s.headerLine}</div>` : ''}
                  ${s.unreadBanner ? `<div>${s.unreadBanner}</div>` : ''}
                  <div data-qa="bubble" class="incoming">
                    <span data-qa="chat-bubble-label">Виктория</span>
                    <span data-qa="chat-bubble-text">${s.bodyText}</span>
                    <span data-qa="chat-bubble-display-time">17:28</span>
                  </div>
                  <div data-qa="date">${s.headerLine || '29 ноября'}</div>
                </div>
              `;
            }
            document.querySelector('a[data-qa="chatik-open-chat-555"]').onclick = (e) => {
              e.preventDefault();
              window.__opened += 1;
              renderChat();
            };
            document.querySelector('[data-qa="chatik-send-message"]').onclick = () => {
              window.__sent.push(document.querySelector('textarea').value);
            };
          </script>
        </body></html>
        """

        llm_calls = []

        def fake_analyze(**kwargs):
            llm_calls.append(kwargs.get("incoming_messages_text"))
            if len(llm_calls) == 1:
                return {
                    "is_rejection": False,
                    "is_canned_ack": True,
                    "is_interview_or_meeting": False,
                    "is_unknown_question": False,
                    "has_question": False,
                    "question_summary": "Дежурный автоответ",
                    "needs_reply": False,
                    "reply_text": "",
                }
            return {
                "is_rejection": False,
                "is_canned_ack": False,
                "is_interview_or_meeting": False,
                "is_unknown_question": False,
                "has_question": True,
                "question_summary": "Новый вопрос про релокацию",
                "needs_reply": True,
                "action_type": "send_text",
                "selected_option": None,
                "reply_text": "Рассматриваю удалёнку.",
            }

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(hh_chats_processor, "set_chats_unread_filter", return_value={"confirmed": True}), \
                 patch.object(hh_chats_processor, "update_stream"), \
                 patch.object(hh_chats_processor, "notify_user_macos"), \
                 patch.object(hh_chats_processor, "confirm_or_edit_chat_reply", return_value=(True, "Рассматриваю удалёнку.")), \
                 patch.object(hh_chats_processor, "generate_followup_reminder", return_value="Напоминаю о резюме!"), \
                 patch.object(hh_chats_processor, "analyze_and_reply_hh_chat", side_effect=fake_analyze):

                hh_chats_processor.process_unread_chats_phase(
                    page=page, llm_client=object(), model_name="m", resume_text="Java",
                    qa_cfg={"answers": []}, candidate_cfg={}, history=[], history_urls=set(),
                    chat_states=db.get_chat_states(), now=now0,
                )
                self.assertEqual(len(llm_calls), 1)
                self.assertEqual(page.evaluate("() => window.__opened"), 1)

                page.evaluate("""() => {
                  window.__opened = 0;
                  document.getElementById('card-badge').remove();
                  document.getElementById('card-date').innerText = 'Вчера';
                  window.__msgState.headerLine = 'Вчера';
                  window.__msgState.unreadBanner = '';
                }""")
                with patch.object(hh_chats_processor, "get_qa_answers_hash", return_value="changed_qa_hash"):
                    ans2, rem2, page = hh_chats_processor.process_reminders_phase(
                        page=page, llm_client=object(), model_name="m", resume_text="Java",
                        qa_cfg={"answers": []}, candidate_cfg={}, history=[], history_map={},
                        chat_states=db.get_chat_states(), now=now0 + timedelta(days=1),
                    )
                self.assertEqual((ans2, rem2), (0, 0))
                self.assertEqual(page.evaluate("() => window.__opened"), 0)
                self.assertEqual(len(llm_calls), 1)

                page.evaluate("""() => {
                  document.getElementById('card-date').innerText = '29 ноября';
                  window.__msgState.headerLine = '29 ноября';
                }""")
                with patch.object(hh_chats_processor, "get_qa_answers_hash", return_value="changed_qa_hash"):
                    ans3, rem3, page = hh_chats_processor.process_reminders_phase(
                        page=page, llm_client=object(), model_name="m", resume_text="Java",
                        qa_cfg={"answers": []}, candidate_cfg={}, history=[], history_map={},
                        chat_states=db.get_chat_states(), now=now0 + timedelta(days=8),
                    )
                self.assertEqual((ans3, rem3), (0, 1))
                self.assertEqual(len(llm_calls), 1)
                self.assertEqual(len(page.evaluate("() => window.__sent")), 1)

                page.evaluate("""() => {
                  window.__opened = 0;
                  document.getElementById('card-snippet').innerText = 'Готовы к удалёнке?';
                  window.__msgState.msgId = '16519999999';
                  window.__msgState.bodyText = 'Готовы к удалёнке?';
                }""")
                ans4, rem4, page = hh_chats_processor.process_reminders_phase(
                    page=page, llm_client=object(), model_name="m", resume_text="Java",
                    qa_cfg={"answers": []}, candidate_cfg={}, history=[], history_map={},
                    chat_states=db.get_chat_states(), now=now0 + timedelta(days=9),
                )
                self.assertEqual(ans4, 1)
                self.assertEqual(len(llm_calls), 2)

            browser.close()


class TestHabrResilienceAndAdBlocking(unittest.TestCase):
    def test_habr_ad_blocker_unblocks_render_blocking_yandex_script_and_preserves_captcha(self):
        """Реальный Playwright + HTTP-сервер: битый <script src='https://yandex.ru/ads/system/context.js'>async</script>
        без блокировщика вешает domcontentloaded, а с install_habr_ad_blocker() страница загружается мгновенно."""
        import http.server
        import socketserver
        import threading
        from core import browser_resilience

        html_bytes = (
            "<!doctype html><html><head>"
            '<script src="https://yandex.ru/ads/system/context.js">async</script>'
            "</head><body>"
            '<div class="vacancy-card"><a class="vacancy-card__title-link" href="/vacancies/1000171039">Java Backend Developer</a></div>'
            "</body></html>"
        ).encode("utf-8")
        flaky_attempts = {"count": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/flaky":
                    flaky_attempts["count"] += 1
                    if flaky_attempts["count"] == 1:
                        self.send_response(500)
                        self.end_headers()
                        return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)

            def log_message(self, format, *args):
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    try:
                        ctx = browser.new_context()
                        pending_routes = []
                        ctx.route("**/*yandex.ru/ads/**", lambda route: pending_routes.append(route))

                        page = ctx.new_page()
                        with self.assertRaises(Exception):
                            page.goto(f"http://127.0.0.1:{port}/vacancies", wait_until="domcontentloaded", timeout=1200)
                        for r in pending_routes:
                            try:
                                r.abort()
                            except Exception:
                                pass
                        pending_routes.clear()

                        self.assertTrue(habr_agent.install_habr_ad_blocker(ctx))
                        self.assertFalse(habr_agent.install_habr_ad_blocker(ctx))

                        ok, page, reason = browser_resilience.navigate_and_verify(
                            lambda: page,
                            f"http://127.0.0.1:{port}/flaky",
                            max_attempts=2,
                            timeout_ms=5000,
                            min_text_len=10,
                            label="тест Хабр",
                        )
                        self.assertTrue(ok, reason)
                        self.assertEqual(len(page.query_selector_all(".vacancy-card")), 1)
                        self.assertEqual(len(pending_routes), 0)
                    finally:
                        browser.close()
            finally:
                srv.shutdown()

        self.assertIsNotNone(habr_agent.HABR_BLOCKED_AD_URL_RE.match("https://yandex.ru/ads/system/context.js"))
        self.assertIsNotNone(habr_agent.HABR_BLOCKED_AD_URL_RE.match("https://an.yandex.ru/system/context.js"))
        self.assertIsNotNone(habr_agent.HABR_BLOCKED_AD_URL_RE.match("https://ads.adfox.ru/123/getCode"))
        self.assertIsNone(habr_agent.HABR_BLOCKED_AD_URL_RE.match("https://smartcaptcha.yandexcloud.net/captcha.js"))
        self.assertIsNone(habr_agent.HABR_BLOCKED_AD_URL_RE.match("https://career.habr.com/vacancies?q=Java"))
        # Shared Webpack vendor chunks on assets.habr.com contain 'adfox_banner' alongside 'application'
        # (Vue.js core + VueUse) and MUST NOT be blocked, otherwise Vue never hydrates and buttons are dead.
        self.assertIsNone(
            habr_agent.HABR_BLOCKED_AD_URL_RE.match(
                "https://assets.habr.com/career/assets/packs/js/_vendors~active_admin~adfox_banner~application~company_context_menu~1a860d4c-714b70b0db69c83b61c6.chunk.js"
            )
        )
        self.assertIsNone(
            habr_agent.HABR_BLOCKED_AD_URL_RE.match(
                "https://assets.habr.com/career/assets/packs/js/_vendors~active_admin~adfox_banner~application~connect_tg_to_account~59794813-d4552b1eb07b34f79965.chunk.js"
            )
        )

    def test_habr_wait_for_vue_hydration_before_apply_click(self):
        """Реальный Playwright: submit_habr_application_on_page ждёт монтирования Vue (__vue__),
        прежде чем кликнуть «Откликнуться», чтобы клик не ушёл в пустой SSR-элемент."""
        html = """<!doctype html><html><body>
        <article class="vacancy-show">
          <h1>AI-first, fullstack разработчик</h1>
          <button id="apply-btn" class="button-comp button-comp--appearance-main">Откликнуться</button>
          <div id="form-host"></div>
        </article>
        <script>
          window.__clickedBeforeHydration = 0;
          window.__responseSubmitted = false;
          const btn = document.getElementById('apply-btn');
          btn.addEventListener('click', () => {
            if (!btn.__vue__) {
              window.__clickedBeforeHydration += 1;
            }
          });
          setTimeout(() => {
            const art = document.querySelector('article.vacancy-show');
            art.__vue__ = { $options: { name: 'VacancyShow' } };
            btn.__vue__ = { $options: { name: 'ButtonComp' } };
            btn.addEventListener('click', () => {
              document.getElementById('form-host').innerHTML =
                '<textarea name="body"></textarea><button id="send-btn" type="submit">Дополнить отклик</button>';
              document.getElementById('send-btn').addEventListener('click', () => {
                window.__responseSubmitted = true;
              });
            });
          }, 450);
        </script>
        </body></html>"""

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context()
                habr_agent.install_habr_ad_blocker(ctx)
                ctx.route(
                    "https://career.habr.com/vacancies/1000171105",
                    lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html),
                )
                page = ctx.new_page()
                page.goto("https://career.habr.com/vacancies/1000171105", wait_until="domcontentloaded")
                with patch.object(habr_agent, "audit_submission_visual_proof", return_value=(True, "Отклик успешно изменен", "ok")), \
                     patch.object(habr_agent.time, "sleep"):
                    ok, reason, tag = habr_agent.submit_habr_application_on_page(
                        page=page,
                        vacancy_title="AI-first, fullstack разработчик",
                        company="MobileUp",
                        chosen_letter="Здравствуйте! Отклик на вакансию.",
                        pdf_path="",
                        lang="ru",
                        candidate_cfg={},
                        qa_cfg={},
                        cfg={},
                        llm_client=object(),
                        check_button_state=False,
                    )
                self.assertTrue(ok, reason)
                self.assertEqual(tag, "Хабр Карьера")
                self.assertEqual(page.evaluate("() => window.__clickedBeforeHydration"), 0)
                self.assertTrue(page.evaluate("() => window.__responseSubmitted"))
                self.assertEqual(
                    page.evaluate("() => document.querySelector('textarea[name=\"body\"]').value"),
                    "Здравствуйте!\nОткликаюсь на вакансию «AI-first, fullstack разработчик».\nОтклик на вакансию.",
                )
            finally:
                browser.close()

    def test_attach_streamer_if_needed_avoids_redundant_reattach(self):
        """_attach_streamer_if_needed не переподключает CDP на той же живой странице."""
        class FakePage:
            def is_closed(self):
                return False

        class FakeStreamer:
            def __init__(self):
                self.active_page = None
                self.cdp_session = None
                self.attach_calls = 0

            def attach(self, page, context=None):
                self.attach_calls += 1
                self.active_page = page
                self.cdp_session = object()

        p1 = FakePage()
        p2 = FakePage()
        st = FakeStreamer()
        habr_agent._attach_streamer_if_needed(st, p1, "ctx")
        habr_agent._attach_streamer_if_needed(st, p1, "ctx")
        self.assertEqual(st.attach_calls, 1)
        habr_agent._attach_streamer_if_needed(st, p2, "ctx")
        self.assertEqual(st.attach_calls, 2)


class TestTelegramDialogueRealChain(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    @staticmethod
    def _build_telegram_chat_html(peer_id: str, title: str, subtitle: str, bubbles_html: str) -> str:
        return f"""
        <html><body>
          <div class="chat active">
            <div class="chat-info">
              <span class="peer-title" data-peer-id="{peer_id}">{title}</span>
              <div class="bottom"><span class="info">{subtitle}</span></div>
            </div>
            <div class="bubbles">
              <div class="scrollable">
                {bubbles_html}
              </div>
            </div>
            <div class="chat-input">
              <div class="input-message-input" contenteditable="true"></div>
              <button class="btn-send" title="Send Message">Send</button>
            </div>
          </div>
          <script>
            const btn = document.querySelector('.btn-send');
            const inp = document.querySelector('.input-message-input');
            const scroller = document.querySelector('.bubbles .scrollable');
            let nextMid = 900000;
            btn.addEventListener('click', () => {{
              const txt = (inp.innerText || inp.textContent || '').trim();
              if (!txt) return;
              nextMid += 1;
              const div = document.createElement('div');
              div.className = 'bubble is-out';
              div.setAttribute('data-mid', String(nextMid));
              div.setAttribute('data-timestamp', String(Math.floor(Date.now() / 1000)));
              div.innerHTML = '<div class="message">' + txt + '</div><div class="time"><div class="time-inner">12:30</div></div>';
              scroller.appendChild(div);
              inp.textContent = '';
            }});
          </script>
        </body></html>
        """

    def test_telegram_personal_chat_replies_with_history_and_dedups_second_run(self):
        """Личный чат HR (@ilgiz_recrut): учитывает историю [Вы], отвечает по резюме/Q&A и не дублирует на 2-м прогоне."""
        now_ts = int(datetime.now().timestamp())
        bubbles = f"""
        <div class="bubble service is-date"><div class="service-msg">Today</div></div>
        <div class="bubble is-out" data-mid="489617" data-timestamp="{now_ts - 600}">
          <div class="message">Здравствуйте! Меня зовут Александр, опыт на Java/Kotlin в Сбербанке и Дом.РФ более 7 лет.</div>
          <div class="time" title="Today at 12:00"><div class="time-inner">12:00</div></div>
        </div>
        <div class="bubble" data-mid="490483" data-timestamp="{now_ts - 120}">
          <div class="name"><span class="peer-title">Ilgiz</span></div>
          <div class="message">Привет! Подскажите пожалуйста зарплатные ожидания и формат работы?</div>
          <div class="time" title="Today at 12:08"><div class="time-inner">12:08</div></div>
        </div>
        """
        html = self._build_telegram_chat_html("777123", "Ilgiz", "last seen recently", bubbles)

        captured_prompts = []

        def fake_safe_chat_completion(client, model, messages, **kwargs):
            user_prompt = messages[-1]["content"]
            captured_prompts.append(user_prompt)
            payload = {
                "is_work_related": True,
                "is_addressed_to_me": True,
                "is_rejection": False,
                "is_canned_ack": False,
                "is_interview_or_meeting": False,
                "is_unknown_question": False,
                "has_question": True,
                "addressed_msg_id": "490483",
                "question_summary": "Зарплатные ожидания и формат работы",
                "reason": "HR задал прямой вопрос по условиям",
                "needs_reply": True,
                "reply_text": "Рассматриваю полную удалёнку, по доходу ориентируюсь от 200 000 руб. на руки.",
            }
            fake_msg = MagicMock()
            fake_msg.content = json.dumps(payload, ensure_ascii=False)
            fake_msg.reasoning_content = ""
            fake_choice = MagicMock()
            fake_choice.message = fake_msg
            fake_resp = MagicMock()
            fake_resp.choices = [fake_choice]
            return fake_resp

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html)

            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "Ilgiz")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts") as mock_triage, \
                 patch("core.llm.safe_chat_completion", side_effect=fake_safe_chat_completion), \
                 patch("core.llm.auto_learn_and_save_qa_answer"):
                states1 = db.get_chat_states()
                stats1 = {"replied": 0}
                q1, s1, p1 = telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="ilgiz_recrut",
                    ch_label="@ilgiz_recrut",
                    tg_period="all",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java Developer",
                    candidate_cfg={"name": "Александр Линдеманн", "telegram": "@A_lindemann"},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                    chat_states=states1,
                    reply_stats=stats1,
                )

                self.assertEqual((q1, s1, p1), (0, 0, 0))
                self.assertEqual(stats1["replied"], 1)
                mock_triage.assert_not_called()
                self.assertEqual(len(captured_prompts), 1)
                self.assertIn("Сбербанке и Дом.РФ", captured_prompts[0])
                self.assertIn("зарплатные ожидания и формат работы", captured_prompts[0])

                out_texts = page.eval_on_selector_all(".bubble.is-out .message", "els => els.map(e => e.innerText.trim())")
                self.assertEqual(len(out_texts), 2)
                self.assertIn("полную удалёнку", out_texts[-1])

                persisted = db.get_chat_states().get("tg_chat:@ilgiz_recrut")
                self.assertIsNotNone(persisted)
                self.assertEqual(persisted["status"], "replied")
                self.assertEqual(persisted["last_incoming_mid"], "490483")
                self.assertGreaterEqual(db.get_employer_questions_count(), 1)

                states2 = db.get_chat_states()
                stats2 = {"replied": 0}
                telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="ilgiz_recrut",
                    ch_label="@ilgiz_recrut",
                    tg_period="all",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Senior Java Developer",
                    candidate_cfg={"name": "Александр Линдеманн", "telegram": "@A_lindemann"},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                    chat_states=states2,
                    reply_stats=stats2,
                )
                self.assertEqual(len(captured_prompts), 1)
                self.assertEqual(stats2["replied"], 0)
            browser.close()

    def test_telegram_group_chat_replies_only_when_personally_addressed(self):
        """Группа Telegram: игнорирует общие сообщения, отвечает при личном reply/упоминании по работе."""
        now_ts = int(datetime.now().timestamp())
        bubbles_general = f"""
        <div class="bubble service is-date"><div class="service-msg">Today</div></div>
        <div class="bubble is-out" data-mid="5001" data-timestamp="{now_ts - 900}">
          <div class="message">Всем привет, работаю с Spring Boot и Kafka</div>
          <div class="time" title="Today at 11:00"><div class="time-inner">11:00</div></div>
        </div>
        <div class="bubble" data-mid="5002" data-timestamp="{now_ts - 300}">
          <div class="name"><span class="peer-title">Petr</span></div>
          <div class="message">Коллеги, подскажите кто сегодня идёт на митап?</div>
          <div class="time" title="Today at 11:50"><div class="time-inner">11:50</div></div>
        </div>
        """
        html1 = self._build_telegram_chat_html("-100999888", "Java Hiring Group", "12 members", bubbles_general)

        llm_calls = []

        def fake_group_analyze(**kwargs):
            llm_calls.append(kwargs["incoming_messages_text"])
            if "митап" in kwargs["incoming_messages_text"]:
                return {
                    "is_work_related": False,
                    "is_addressed_to_me": False,
                    "is_rejection": False,
                    "is_canned_ack": False,
                    "is_interview_or_meeting": False,
                    "is_unknown_question": False,
                    "has_question": True,
                    "question_summary": "Вопрос про митап всей группе",
                    "reason": "Не личное рабочее обращение",
                    "needs_reply": False,
                    "reply_text": "",
                }
            return {
                "is_work_related": True,
                "is_addressed_to_me": True,
                "is_rejection": False,
                "is_canned_ack": False,
                "is_interview_or_meeting": False,
                "is_unknown_question": False,
                "has_question": True,
                "addressed_msg_id": "5003",
                "question_summary": "Опыт с микросервисами и Kafka",
                "reason": "Прямой ответ на сообщение кандидата с рабочим вопросом",
                "needs_reply": True,
                "reply_text": "Да, настраивал продюсеры/консьюмеры Kafka с идемпотентностью и DLQ.",
            }

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content(html1)

            with patch.object(telegram_job_agent, "open_telegram_channel", return_value=(True, "Java Hiring Group")), \
                 patch.object(telegram_job_agent, "_scroll_to_bottom_and_load_period"), \
                 patch.object(telegram_job_agent, "analyze_and_reply_telegram_chat", side_effect=fake_group_analyze), \
                 patch.object(telegram_job_agent, "llm_triage_telegram_posts", return_value={"items": []}):
                stats1 = {"replied": 0}
                telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="java_hiring_group",
                    ch_label="Java Hiring Group",
                    tg_period="all",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={"name": "Александр Линдеманн", "telegram": "@A_lindemann"},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                    chat_states=db.get_chat_states(),
                    reply_stats=stats1,
                )
                self.assertEqual(stats1["replied"], 0)
                self.assertEqual(db.get_chat_states()["tg_chat:@java_hiring_group"]["status"], "ignored_non_work")
                self.assertEqual(len(page.query_selector_all(".bubble.is-out")), 1)

                page.evaluate(f"""() => {{
                    const scroller = document.querySelector('.bubbles .scrollable');
                    const div = document.createElement('div');
                    div.className = 'bubble';
                    div.setAttribute('data-mid', '5003');
                    div.setAttribute('data-timestamp', '{now_ts - 60}');
                    div.innerHTML = `
                      <div class="name"><span class="peer-title">HR Elena</span></div>
                      <div class="reply" data-mid="5001">
                        <div class="reply-title">Александр Линдеманн</div>
                        <div class="reply-subtitle">Всем привет, работаю с Spring Boot и Kafka</div>
                      </div>
                      <div class="message">Александр, а настраивали отказоустойчивость в Kafka?</div>
                      <div class="time" title="Today at 12:15"><div class="time-inner">12:15</div></div>
                    `;
                    scroller.appendChild(div);
                }}""")

                stats2 = {"replied": 0}
                telegram_job_agent.process_telegram_channel(
                    page=page,
                    context=page.context,
                    ch_target="java_hiring_group",
                    ch_label="Java Hiring Group",
                    tg_period="all",
                    streamer=None,
                    cfg={},
                    applied_hashes=set(),
                    queued_vac_urls=set(),
                    contacted_tgs=set(),
                    contacted_emails=set(),
                    contacted_ext_urls=set(),
                    processed_vacancies=set(),
                    contacts_cache={},
                    llm_client=object(),
                    model_name="test-model",
                    resume_text="Java",
                    candidate_cfg={"name": "Александр Линдеманн", "telegram": "@A_lindemann"},
                    min_score=7,
                    default_pdf_ru="/tmp/ru.pdf",
                    default_pdf_en="/tmp/en.pdf",
                    chat_states=db.get_chat_states(),
                    reply_stats=stats2,
                )
                self.assertEqual(stats2["replied"], 1)
                self.assertIn("в ответ на ваше сообщение", llm_calls[-1])
                out_texts = page.eval_on_selector_all(".bubble.is-out .message", "els => els.map(e => e.innerText.trim())")
                self.assertEqual(len(out_texts), 2)
                self.assertIn("DLQ", out_texts[-1])
            browser.close()


class TestLinkedInLaunchAndResilience(unittest.TestCase, _TempDbMixin):
    def setUp(self):
        self._setup_temp_db()

    def tearDown(self):
        self._teardown_temp_db()

    def test_launch_auth_browser_supports_locale_timezone_and_offscreen(self):
        from auth import auth_verifier

        captured = {}
        fake_ctx = MagicMock()
        fake_ctx.pages = []
        fake_p = MagicMock()

        def _fake_launch(**kwargs):
            captured.update(kwargs)
            return fake_ctx

        fake_p.chromium.launch_persistent_context.side_effect = _fake_launch
        with patch.object(auth_verifier, "cleanup_stale_singleton_lock"), \
             patch.object(auth_verifier, "_find_chrome_browser_pid", return_value=None), \
             patch.object(auth_verifier, "_hide_macos_chrome_by_pid"), \
             patch.object(auth_verifier, "_schedule_hide_macos_chrome"):
            ctx = auth_verifier.launch_auth_browser(
                fake_p,
                user_data_dir=self._tmp_dir.name,
                headless=True,
                offscreen_mode=True,
                locale="en-US",
                timezone_id="Europe/Moscow",
            )

        self.assertIs(ctx, fake_ctx)
        self.assertEqual(captured.get("locale"), "en-US")
        self.assertEqual(captured.get("timezone_id"), "Europe/Moscow")
        if auth_verifier.sys.platform == "darwin":
            self.assertFalse(captured.get("headless"))
            self.assertIn("--start-minimized", captured.get("args", []))
            self.assertNotIn("--window-position=-3200,-3200", captured.get("args", []))

    def test_launch_persistent_context_uses_headless_chromium_without_windows(self):
        from core import browser_resilience

        captured = {}
        fake_ctx = MagicMock()
        fake_p = MagicMock()

        def _fake_launch(**kwargs):
            captured.update(kwargs)
            return fake_ctx

        fake_p.chromium.launch_persistent_context.side_effect = _fake_launch
        with patch.object(browser_resilience, "arm_macos_early_hide") as m_early, \
             patch.object(browser_resilience, "hide_agent_window") as m_hide:
            ctx = browser_resilience.launch_persistent_context_prefer_system_chrome(
                fake_p,
                user_data_dir=self._tmp_dir.name,
                headless=True,
                args=["--test-type", "--start-maximized"],
            )

        self.assertIs(ctx, fake_ctx)
        self.assertTrue(captured.get("headless"))
        self.assertEqual(captured.get("channel"), "chromium")
        self.assertNotIn("--start-maximized", captured.get("args", []))
        self.assertNotIn("--start-minimized", captured.get("args", []))
        m_early.assert_not_called()
        m_hide.assert_not_called()

    def test_launch_persistent_context_headed_strips_start_maximized_on_macos(self):
        from core import browser_resilience

        captured = {}
        fake_ctx = MagicMock()
        fake_p = MagicMock()

        def _fake_launch(**kwargs):
            captured.update(kwargs)
            return fake_ctx

        fake_p.chromium.launch_persistent_context.side_effect = _fake_launch
        with patch.object(browser_resilience, "arm_macos_early_hide") as m_early, \
             patch.object(browser_resilience, "hide_agent_window") as m_hide:
            ctx = browser_resilience.launch_persistent_context_prefer_system_chrome(
                fake_p,
                user_data_dir=self._tmp_dir.name,
                headless=False,
                args=["--test-type", "--start-maximized"],
            )

        self.assertIs(ctx, fake_ctx)
        self.assertFalse(captured.get("headless"))
        self.assertEqual(captured.get("channel"), "chrome")
        if browser_resilience.sys.platform == "darwin":
            self.assertNotIn("--start-maximized", captured.get("args", []))
            self.assertIn("--start-minimized", captured.get("args", []))
        m_early.assert_called_once()
        m_hide.assert_called_once()

    def test_launch_auth_browser_defaults_to_silent_headless_chromium_without_windows(self):
        from auth import auth_verifier

        captured = {}
        fake_ctx = MagicMock()
        fake_ctx.pages = []
        fake_p = MagicMock()

        def _fake_launch(**kwargs):
            captured.update(kwargs)
            return fake_ctx

        fake_p.chromium.launch_persistent_context.side_effect = _fake_launch
        with patch.object(auth_verifier, "cleanup_stale_singleton_lock"):
            ctx = auth_verifier.launch_auth_browser(
                fake_p,
                user_data_dir=self._tmp_dir.name,
                headless=True,
            )

        self.assertIs(ctx, fake_ctx)
        self.assertTrue(captured.get("headless"))
        self.assertEqual(captured.get("channel"), "chromium")
        self.assertNotIn("--window-position=-3200,-3200", captured.get("args", []))

    def test_linkedin_agent_recovers_from_connection_closed_via_navigate_and_verify(self):
        import sys
        from core import browser_resilience
        from agents import linkedin_agent
        from core import check_llm_status

        self.assertTrue(
            browser_resilience.is_transient_network_error(
                RuntimeError("Page.goto: net::ERR_CONNECTION_CLOSED at https://www.linkedin.com/jobs")
            )
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context()
            attempts = {"jobs": 0, "search": 0}

            def _route_linkedin(route):
                url = route.request.url
                if url == "https://www.linkedin.com/jobs" or url == "https://www.linkedin.com/jobs/":
                    attempts["jobs"] += 1
                    if attempts["jobs"] == 1:
                        route.abort("connectionreset")
                        return
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><body>"
                            "<nav class='global-nav'><a href='/in/test-user/'>Profile</a></nav>"
                            "<div>LinkedIn Jobs Portal Loaded Successfully - Explore Open Positions</div>"
                            "</body></html>"
                        ),
                    )
                    return
                if "linkedin.com/jobs/search" in url:
                    attempts["search"] += 1
                    if attempts["search"] == 1:
                        route.abort("connectionreset")
                        return
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><body>"
                            "<nav class='global-nav'><a href='/in/test-user/'>Profile</a></nav>"
                            "<div>No matching jobs found right now in this search feed</div>"
                            "</body></html>"
                        ),
                    )
                    return
                route.abort()

            ctx.route("**/*linkedin.com/**", _route_linkedin)
            ctx.new_page()

            fake_pw = MagicMock()
            fake_pw.__enter__.return_value = MagicMock()
            fake_pw.__exit__.return_value = False

            cfg_file = Path(self._tmp_dir.name) / "config.json"
            cfg_file.write_text(
                json.dumps({
                    "linkedin": {
                        "search_queries": ["Java Developer"],
                        "locations": ["Worldwide"],
                        "time_filter": "r86400",
                        "max_applications_per_run": 1,
                    },
                    "candidate": {"name_en": "Test User"},
                }),
                encoding="utf-8",
            )
            qa_file = Path(self._tmp_dir.name) / "qa.json"
            qa_file.write_text("{}", encoding="utf-8")

            import time as _time
            _real_sleep = _time.sleep
            with patch.object(linkedin_agent, "sync_playwright", return_value=fake_pw), \
                 patch.object(linkedin_agent, "launch_auth_browser", return_value=ctx), \
                 patch.object(linkedin_agent, "CONFIG_PATH", str(cfg_file)), \
                 patch.object(linkedin_agent, "QA_PATH", str(qa_file)), \
                 patch.object(check_llm_status, "ensure_llm_ready_or_exit"), \
                 patch.object(linkedin_agent, "get_llm_client", return_value=MagicMock()), \
                 patch.object(browser_resilience.time, "sleep", side_effect=lambda _s: _real_sleep(0.25)), \
                 patch.object(sys, "argv", ["linkedin_agent.py", "--period", "1"]):
                linkedin_agent.run_linkedin_agent()

            self.assertEqual(attempts["jobs"], 2)
            self.assertEqual(attempts["search"], 2)
            browser.close()

    def test_linkedin_agent_opens_and_validates_cards_sequentially_without_pointless_scroll(self):
        import sys
        from core import db
        from agents import linkedin_agent
        from core import check_llm_status
        from core import browser_resilience

        sdui_search_html = """<!doctype html>
        <html>
        <head><style>
          body { margin: 0; font-family: sans-serif; height: 2600px; }
          .layout { display: flex; height: 900px; }
          .left-list { width: 400px; height: 900px; overflow-y: auto; border-right: 1px solid #ccc; }
          .right-pane { flex: 1; height: 900px; overflow-y: auto; padding: 16px; }
          .card { padding: 16px; margin-bottom: 12px; border: 1px solid #ddd; cursor: pointer; }
          .desc-spacer { height: 1400px; }
        </style></head>
        <body>
          <nav class="global-nav"><a href="/in/test-user/">Profile</a><h1>Notifications</h1></nav>
          <main>
          <div class="layout">
            <div class="left-list" id="left-list">
              <div role="button" class="card" componentkey="job-card-component-ref-1001" onclick="selectJob('1001')">
                <div>Java Backend Engineer</div><div>AlphaCorp</div><div>Applied</div>
              </div>
              <div role="button" class="card" componentkey="job-card-component-ref-1002" onclick="selectJob('1002')">
                <div>Kotlin Senior Engineer</div><div>BetaLabs</div>
              </div>
              <div role="button" class="card" componentkey="job-card-component-ref-1003" onclick="selectJob('1003')">
                <div>AI LLM Java Developer</div><div>GammaAI</div>
              </div>
            </div>
            <div class="right-pane" id="right-pane">
              <a id="rp-company-logo" href="/company/alphacorp/"><span style="display:inline-block;width:32px;height:32px"></span></a>
              <h1 id="rp-title">Java Backend Engineer</h1>
              <a id="rp-company" href="/company/alphacorp/">AlphaCorp</a>
              <a id="rp-apply" href="https://ats.example.com/1001" aria-label="Apply on company website">Apply</a>
              <div id="rp-spinner" role="progressbar" style="display:none;width:24px;height:24px">Loading...</div>
              <div class="sdui-about-section">
                <h2>About the job</h2>
                <p id="rp-desc">Initial preselected job 1001 description with microservices and Java 21.</p>
                <span id="rp-more" style="cursor:pointer" onclick="expandJob()">… more</span>
                <div class="desc-spacer"></div>
              </div>
            </div>
          </div>
          </main>
          <script>
            window.__events = [];
            let currentId = '1001';
            const LONG_FILLER = 'Detailed engineering requirements and microservices architecture. '.repeat(90);
            const JOBS = {
              '1001': {
                title: 'Java Backend Engineer',
                company: 'AlphaCorp',
                companyHref: '/company/alphacorp/',
                applyHref: 'https://ats.example.com/1001',
                desc: 'Initial preselected job 1001 description with microservices and Java 21.',
                extra: ' FULL_EXPANDED_DETAILS_1001 ' + LONG_FILLER + ' TAIL_END_1001'
              },
              '1002': {
                title: 'Kotlin Senior Engineer',
                company: 'BetaLabs',
                companyHref: '/company/betalabs/',
                applyHref: 'https://ats.example.com/1002',
                desc: 'Job 1002 working on Applied AI platform with Kotlin Coroutines and Spring Boot.',
                extra: ' FULL_EXPANDED_DETAILS_1002 ' + LONG_FILLER + ' TAIL_END_1002'
              },
              '1003': {
                title: 'AI LLM Java Developer',
                company: 'GammaAI',
                companyHref: '/company/gammaai/',
                applyHref: 'https://ats.example.com/1003',
                desc: 'Job 1003 building LLM agents in Java 21 and vector search.',
                extra: ' FULL_EXPANDED_DETAILS_1003 ' + LONG_FILLER + ' TAIL_VISA_SPONSORSHIP_1003'
              }
            };
            function expandJob() {
              const idSnapshot = currentId;
              setTimeout(() => {
                const j = JOBS[idSnapshot];
                document.getElementById('rp-desc').innerText = j.desc + j.extra;
                document.getElementById('rp-more').style.display = 'none';
              }, 450);
            }
            function selectJob(id) {
              currentId = id;
              const j = JOBS[id];
              window.__events.push({
                id,
                winScrollY: window.scrollY,
                leftScrollTop: document.getElementById('left-list').scrollTop,
                rightScrollTop: document.getElementById('right-pane').scrollTop
              });
              history.replaceState({}, '', '/jobs/search/?keywords=Java&currentJobId=' + id);
              document.getElementById('rp-spinner').style.display = 'block';
              document.getElementById('rp-title').innerText = '';
              document.getElementById('rp-company').innerText = '';
              document.getElementById('rp-desc').innerText = '';
              document.getElementById('rp-more').style.display = 'none';
              setTimeout(() => {
                document.getElementById('rp-spinner').style.display = 'none';
                document.getElementById('rp-title').innerText = j.title;
                document.getElementById('rp-company').innerText = j.company;
                document.getElementById('rp-company-logo').setAttribute('href', j.companyHref);
                document.getElementById('rp-company').setAttribute('href', j.companyHref);
                document.getElementById('rp-apply').setAttribute('href', j.applyHref);
                document.getElementById('rp-desc').innerText = j.desc;
                document.getElementById('rp-more').style.display = 'inline';
              }, 700);
            }
          </script>
        </body>
        </html>"""

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1080, "height": 1920})

            def _route_linkedin(route):
                url = route.request.url
                if url == "https://www.linkedin.com/jobs" or url == "https://www.linkedin.com/jobs/":
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><body>"
                            "<nav class='global-nav'><a href='/in/test-user/'>Profile</a></nav>"
                            "<div>LinkedIn Jobs Portal Loaded Successfully - Explore Open Positions</div>"
                            "</body></html>"
                        ),
                    )
                    return
                if "linkedin.com/jobs/search" in url:
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=sdui_search_html,
                    )
                    return
                route.abort()

            ctx.route("**/*linkedin.com/**", _route_linkedin)
            page = ctx.new_page()

            fake_pw = MagicMock()
            fake_pw.__enter__.return_value = MagicMock()
            fake_pw.__exit__.return_value = False

            cfg_file = Path(self._tmp_dir.name) / "config.json"
            cfg_file.write_text(
                json.dumps({
                    "linkedin": {
                        "search_queries": ["Java Developer"],
                        "locations": ["Worldwide"],
                        "time_filter": "r86400",
                        "max_applications_per_run": 5,
                    },
                    "min_fit_score": 7,
                    "candidate": {"name_en": "Test User"},
                    "cover_letters": {"en": "Hello team, please find my CV attached."},
                }),
                encoding="utf-8",
            )
            qa_file = Path(self._tmp_dir.name) / "qa.json"
            qa_file.write_text("{}", encoding="utf-8")

            analyzed_calls = []

            def _fake_analyze(**kwargs):
                analyzed_calls.append({
                    "title": kwargs["vacancy_title"],
                    "company": kwargs["company_name"],
                    "text": kwargs["vacancy_text"],
                    "win_scroll_y": page.evaluate("() => window.scrollY"),
                    "right_scroll_top": page.evaluate("() => document.getElementById('right-pane').scrollTop"),
                    "left_scroll_top": page.evaluate("() => document.getElementById('left-list').scrollTop"),
                    "events_snapshot": page.evaluate("() => window.__events"),
                })
                if "Kotlin" in kwargs["vacancy_title"]:
                    return {"fit_score": 5, "verdict": "Too few Java details", "language": "en"}
                return {
                    "fit_score": 9,
                    "verdict": "Strong fit",
                    "language": "en",
                    "cover_letter": "Dear hiring team, I am excited to apply for this backend engineering role.",
                }

            expand_llm_prompts = []

            def _fake_safe_chat_completion(client, **kwargs):
                user_msg = kwargs.get("messages", [{}, {}])[1].get("content", "")
                expand_llm_prompts.append(user_msg)
                import re as _re
                m = _re.search(r'"id":\s*(\d+)[^}]*"in_description_block":\s*true', user_msg)
                tid = int(m.group(1)) if m else None
                resp = MagicMock()
                msg = MagicMock()
                msg.content = json.dumps({
                    "should_click": tid is not None,
                    "target_id": tid,
                    "reason": "Нажимаем кнопку раскрытия описания в блоке About the job",
                })
                msg.reasoning_content = ""
                resp.choices = [MagicMock(message=msg)]
                return resp

            from core import llm
            import time as _time
            _real_sleep = _time.sleep
            with patch.object(linkedin_agent, "sync_playwright", return_value=fake_pw), \
                 patch.object(linkedin_agent, "launch_auth_browser", return_value=ctx), \
                 patch.object(linkedin_agent, "CONFIG_PATH", str(cfg_file)), \
                 patch.object(linkedin_agent, "QA_PATH", str(qa_file)), \
                 patch.object(check_llm_status, "ensure_llm_ready_or_exit"), \
                 patch.object(linkedin_agent, "get_llm_client", return_value=MagicMock()), \
                 patch.object(llm, "safe_chat_completion", side_effect=_fake_safe_chat_completion), \
                 patch.object(linkedin_agent, "analyze_linkedin_vacancy", side_effect=_fake_analyze), \
                 patch.object(linkedin_agent.random, "uniform", return_value=0.05), \
                 patch.object(browser_resilience.time, "sleep", side_effect=lambda _s: _real_sleep(0.05)), \
                 patch.object(sys, "argv", ["linkedin_agent.py", "--period", "1"]):
                linkedin_agent.run_linkedin_agent()

            self.assertEqual(len(expand_llm_prompts), 3)
            self.assertNotIn("Kotlin Senior Engineer", expand_llm_prompts[0])
            self.assertNotIn("GammaAI", expand_llm_prompts[0])

            self.assertEqual(
                [(c["title"], c["company"]) for c in analyzed_calls],
                [
                    ("Java Backend Engineer", "AlphaCorp"),
                    ("Kotlin Senior Engineer", "BetaLabs"),
                    ("AI LLM Java Developer", "GammaAI"),
                ],
            )
            self.assertIn("FULL_EXPANDED_DETAILS_1001", analyzed_calls[0]["text"])
            self.assertIn("TAIL_END_1001", analyzed_calls[0]["text"])
            self.assertGreater(len(analyzed_calls[0]["text"]), 5000)
            self.assertIn("Job 1002 working on Applied AI", analyzed_calls[1]["text"])
            self.assertIn("TAIL_END_1002", analyzed_calls[1]["text"])
            self.assertIn("Job 1003 building LLM agents", analyzed_calls[2]["text"])
            self.assertIn("TAIL_VISA_SPONSORSHIP_1003", analyzed_calls[2]["text"])

            captured_intl_prompt = []
            def _fake_intl_chat(client, **kwargs):
                if kwargs.get("task_name") == "qa_scoring_digest":
                    r = MagicMock()
                    r.usage = MagicMock(completion_tokens=40, prompt_tokens=200, total_tokens=240)
                    m = MagicMock()
                    m.content = json.dumps({"scoring_digest": "- Формат: Remote / релокация с визой.\n- Зарплата: от 2400 USD."}, ensure_ascii=False)
                    m.reasoning_content = ""
                    r.choices = [MagicMock(message=m)]
                    return r
                captured_intl_prompt.append(kwargs["messages"][1]["content"])
                r = MagicMock()
                r.usage = MagicMock(completion_tokens=100, prompt_tokens=500, total_tokens=600)
                m = MagicMock()
                m.content = json.dumps({
                    "is_target_stack": True,
                    "is_primary_stack": True,
                    "language": "en",
                    "english_and_local_lang_ok": True,
                    "work_format": "office_no_sponsor",
                    "has_visa_or_citizenship_barrier": True,
                    "fit_score": 8,
                    "verdict": "Отличный стек",
                    "cover_letter": "",
                })
                m.reasoning_content = ""
                r.choices = [MagicMock(message=m)]
                return r

            with patch.object(llm, "safe_chat_completion", side_effect=_fake_intl_chat):
                scored = llm._score_international_vacancy(
                    MagicMock(), "gemma-4", "Java Backend", "GammaAI",
                    analyzed_calls[2]["text"], "", vac_lang="en"
                )
            self.assertIn("TAIL_VISA_SPONSORSHIP_1003", captured_intl_prompt[0])
            self.assertEqual(scored["fit_score"], 4)
            self.assertIn("Оценка снижена с 8 до 4", scored["verdict"])

            for c in analyzed_calls:
                self.assertEqual(c["win_scroll_y"], 0)
                self.assertEqual(c["left_scroll_top"], 0)
                self.assertGreater(c["right_scroll_top"], 0)

            events = analyzed_calls[-1]["events_snapshot"]
            self.assertEqual([e["id"] for e in events], ["1001", "1002", "1003"])
            self.assertEqual(events[0]["winScrollY"], 0)
            self.assertEqual(events[0]["leftScrollTop"], 0)

            queued = db.get_pending_queue_items(channel_type="ats", source="linkedin")
            self.assertEqual([q["target"] for q in queued], [
                "https://ats.example.com/1001",
                "https://ats.example.com/1003",
            ])
            all_vacs = db.get_all_vacancies()
            vac_urls = {v.get("url") for v in all_vacs}
            self.assertNotIn("https://www.linkedin.com/jobs/view/1001/", vac_urls)
            self.assertNotIn("https://www.linkedin.com/jobs/view/1003/", vac_urls)
            settled, _failed = db.get_settled_and_failed_urls()
            self.assertIn("https://www.linkedin.com/jobs/view/1002/", settled)

            analyzed_count_before = len(analyzed_calls)
            ctx2 = browser.new_context(viewport={"width": 1080, "height": 1920})
            ctx2.route("**/*linkedin.com/**", _route_linkedin)
            ctx2.new_page()
            with patch.object(linkedin_agent, "sync_playwright", return_value=fake_pw), \
                 patch.object(linkedin_agent, "launch_auth_browser", return_value=ctx2), \
                 patch.object(linkedin_agent, "CONFIG_PATH", str(cfg_file)), \
                 patch.object(linkedin_agent, "QA_PATH", str(qa_file)), \
                 patch.object(check_llm_status, "ensure_llm_ready_or_exit"), \
                 patch.object(linkedin_agent, "get_llm_client", return_value=MagicMock()), \
                 patch.object(llm, "safe_chat_completion", side_effect=_fake_safe_chat_completion), \
                 patch.object(linkedin_agent, "analyze_linkedin_vacancy", side_effect=_fake_analyze), \
                 patch.object(linkedin_agent.random, "uniform", return_value=0.05), \
                 patch.object(browser_resilience.time, "sleep", side_effect=lambda _s: _real_sleep(0.05)), \
                 patch.object(sys, "argv", ["linkedin_agent.py", "--period", "1"]):
                linkedin_agent.run_linkedin_agent()
            self.assertEqual(len(analyzed_calls), analyzed_count_before)

            browser.close()

    def test_linkedin_share_profile_modal_enables_toggle_and_saves_ats_url(self):
        import sys
        from core import db
        from core import llm
        from agents import linkedin_agent
        from core import check_llm_status
        from core import browser_resilience

        search_html = """<!doctype html>
        <html>
        <body>
          <nav class="global-nav"><a href="/in/test-user/">Profile</a></nav>
          <main>
            <div style="display:flex">
              <div class="left-list">
                <div role="button" componentkey="job-card-component-ref-4500022569" onclick="openJob('4500022569')">
                  <div>Senior Software Engineer (Backend-focused)</div><div>GetYourGuide</div>
                </div>
                <div role="button" componentkey="job-card-component-ref-4500022570" onclick="openJob('4500022570')">
                  <div>Java Platform Engineer</div><div>LeverCorp</div>
                </div>
              </div>
              <div class="right-pane" style="flex:1;padding:16px">
                <h1 id="rp-title">Senior Software Engineer (Backend-focused)</h1>
                <a id="rp-company" href="/company/getyourguide/">GetYourGuide</a>
                <button id="rp-apply-btn" aria-label="Apply on company website" onclick="openShareModal()">Apply</button>
                <div id="job-details">
                  <h2>About the job</h2>
                  <p id="rp-desc">Senior Java Backend role working on distributed microservices, Kafka, Kubernetes, and AI workflows.</p>
                </div>
              </div>
            </div>
          </main>
          <div id="share-modal" role="dialog" style="display:none;position:fixed;top:100px;left:100px;width:480px;height:260px;background:#fff;z-index:999">
            <h2>Share your profile?</h2>
            <p>Increase your chance of being viewed. Share your full profile with the job poster when you click apply.</p>
            <button id="share-toggle" role="switch" aria-checked="false" onclick="toggleShare()">Off</button>
            <a id="continue-link" role="button" href="#" onclick="handleContinue(event)">Continue</a>
            <button aria-label="Dismiss" onclick="closeModal()">X</button>
          </div>
          <script>
            let curJob = '4500022569';
            window.__shareEvents = [];
            function openJob(id) {
              curJob = id;
              document.getElementById('rp-title').innerText = id === '4500022569'
                ? 'Senior Software Engineer (Backend-focused)'
                : 'Java Platform Engineer';
              document.getElementById('rp-company').innerText = id === '4500022569' ? 'GetYourGuide' : 'LeverCorp';
              document.getElementById('rp-desc').innerText = 'Full backend description for job ' + id + ' with Java 21, Spring Boot, Kafka, Kubernetes.';
              closeModal();
            }
            function openShareModal() {
              const modal = document.getElementById('share-modal');
              const toggle = document.getElementById('share-toggle');
              const cont = document.getElementById('continue-link');
              if (curJob === '4500022569') {
                // Вариант 1: тумблер выключен, а после включения на кнопке Continue появляется редирект-ссылка
                toggle.setAttribute('aria-checked', 'false');
                toggle.innerText = 'Off';
                cont.setAttribute('href', '#');
              } else {
                // Вариант 2: тумблер уже включён, а Continue открывает новую вкладку при клике
                toggle.setAttribute('aria-checked', 'true');
                toggle.innerText = 'On';
                cont.removeAttribute('href');
              }
              modal.style.display = 'block';
            }
            function toggleShare() {
              const toggle = document.getElementById('share-toggle');
              const next = toggle.getAttribute('aria-checked') !== 'true';
              toggle.setAttribute('aria-checked', next ? 'true' : 'false');
              toggle.innerText = next ? 'On' : 'Off';
              window.__shareEvents.push({ job: curJob, toggledOn: next });
              if (curJob === '4500022569' && next) {
                document.getElementById('continue-link').setAttribute(
                  'href',
                  'https://www.linkedin.com/redir/redirect?url=' + encodeURIComponent('https://boards.greenhouse.io/getyourguide/jobs/4500022569')
                );
              }
            }
            function handleContinue(e) {
              if (curJob === '4500022570') {
                e.preventDefault();
                window.open('https://jobs.lever.co/levercorp/4500022570', '_blank');
              }
            }
            function closeModal() {
              document.getElementById('share-modal').style.display = 'none';
            }
          </script>
        </body>
        </html>"""

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1080, "height": 1920})

            def _route_linkedin(route):
                url = route.request.url
                if url == "https://www.linkedin.com/jobs" or url == "https://www.linkedin.com/jobs/":
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><body>"
                            "<nav class='global-nav'><a href='/in/test-user/'>Profile</a></nav>"
                            "<div>LinkedIn Jobs Portal Loaded Successfully - Explore Open Positions</div>"
                            "</body></html>"
                        ),
                    )
                    return
                if "linkedin.com/jobs/search" in url:
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=search_html)
                    return
                if "jobs.lever.co" in url:
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body>Lever Job</body></html>")
                    return
                route.abort()

            ctx.route("**/*", _route_linkedin)
            page = ctx.new_page()

            fake_pw = MagicMock()
            fake_pw.__enter__.return_value = MagicMock()
            fake_pw.__exit__.return_value = False

            cfg_file = Path(self._tmp_dir.name) / "config.json"
            cfg_file.write_text(
                json.dumps({
                    "linkedin": {
                        "search_queries": ["Java Developer"],
                        "locations": ["Worldwide"],
                        "time_filter": "r86400",
                        "max_applications_per_run": 5,
                    },
                    "min_fit_score": 7,
                    "candidate": {"name_en": "Test User"},
                    "cover_letters": {"en": "Hello team, please find my CV attached."},
                }),
                encoding="utf-8",
            )
            qa_file = Path(self._tmp_dir.name) / "qa.json"
            qa_file.write_text("{}", encoding="utf-8")

            share_events_snapshots = []

            def _fake_safe_chat(client, **kwargs):
                task = kwargs.get("task_name", "")
                user_msg = kwargs.get("messages", [{}, {}])[1].get("content", "")
                resp = MagicMock()
                resp.usage = MagicMock(completion_tokens=60, prompt_tokens=200, total_tokens=260)
                msg = MagicMock()
                msg.reasoning_content = ""
                if task == "linkedin_expand_description":
                    msg.content = json.dumps({"should_click": False, "target_id": None, "reason": "Already expanded"})
                elif task == "modal_action_analysis":
                    import re as _re
                    m_sw = _re.search(r'"id":\s*(\d+)[^}]*"role":\s*"switch"[^}]*"checked":\s*false', user_msg)
                    m_cont = _re.search(r'"id":\s*(\d+)[^}]*"text":\s*"Continue"', user_msg)
                    msg.content = json.dumps({
                        "share_toggle_id": int(m_sw.group(1)) if m_sw else None,
                        "continue_target_id": int(m_cont.group(1)) if m_cont else None,
                        "reason": "Согласие поделиться профилем и переход к отклику",
                    })
                else:
                    msg.content = "{}"
                resp.choices = [MagicMock(message=msg)]
                return resp

            def _fake_analyze(**kwargs):
                share_events_snapshots.append(page.evaluate("() => window.__shareEvents"))
                return {
                    "fit_score": 9,
                    "verdict": "Strong fit",
                    "language": "en",
                    "cover_letter": "I have extensive Java, Kafka, Kubernetes, and AI experience.",
                }

            import time as _time
            _real_sleep = _time.sleep
            with patch.object(linkedin_agent, "sync_playwright", return_value=fake_pw), \
                 patch.object(linkedin_agent, "launch_auth_browser", return_value=ctx), \
                 patch.object(linkedin_agent, "CONFIG_PATH", str(cfg_file)), \
                 patch.object(linkedin_agent, "QA_PATH", str(qa_file)), \
                 patch.object(check_llm_status, "ensure_llm_ready_or_exit"), \
                 patch.object(linkedin_agent, "get_llm_client", return_value=MagicMock()), \
                 patch.object(llm, "safe_chat_completion", side_effect=_fake_safe_chat), \
                 patch.object(linkedin_agent, "analyze_linkedin_vacancy", side_effect=_fake_analyze), \
                 patch.object(linkedin_agent, "notify_user_macos") as mock_notify, \
                 patch.object(linkedin_agent.random, "uniform", return_value=0.05), \
                 patch.object(browser_resilience.time, "sleep", side_effect=lambda _s: _real_sleep(0.05)), \
                 patch.object(sys, "argv", ["linkedin_agent.py", "--period", "1"]):
                linkedin_agent.run_linkedin_agent()

            queued = db.get_pending_queue_items(channel_type="ats", source="linkedin")
            self.assertEqual([q["target"] for q in queued], [
                "https://boards.greenhouse.io/getyourguide/jobs/4500022569",
                "https://jobs.lever.co/levercorp/4500022570",
            ])
            self.assertEqual(db.get_all_vacancies(), [])
            mock_notify.assert_not_called()
            browser.close()

    def test_linkedin_search_url_includes_verified_geo_id_and_resolves_custom_location(self):
        from agents import linkedin_agent

        expected_pairs = [
            ("Worldwide", "92000000"),
            ("Cyprus", "106774002"),
            ("Serbia", "101855366"),
            ("Georgia", "106315325"),
            ("Armenia", "103030111"),
            ("United Arab Emirates", "104305776"),
            ("European Union", "91000000"),
        ]
        for loc, expected_geo in expected_pairs:
            url = linkedin_agent.build_linkedin_search_url("Java Developer", location=loc)
            self.assertIn(f"geoId={expected_geo}", url, msg=f"Missing geoId for {loc}: {url}")
            self.assertIn("sortBy=DD", url)

        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        fake_resp.read.return_value = json.dumps([
            {"id": "105848515", "displayName": "Tbilisi, Georgia"},
            {"id": "119628469", "displayName": "K'alak'i T'bilisi, Georgia"},
        ]).encode("utf-8")

        linkedin_agent._LINKEDIN_GEO_ID_CACHE.pop("tbilisi, georgia", None)
        with patch.object(linkedin_agent.urllib.request, "urlopen", return_value=fake_resp) as m_open:
            url_custom = linkedin_agent.build_linkedin_search_url(
                "Java Developer",
                location="Tbilisi, Georgia",
                resolve_geo_id=True,
            )
            url_cached = linkedin_agent.build_linkedin_search_url(
                "Kotlin Developer",
                location="Tbilisi, Georgia",
                resolve_geo_id=True,
            )

        self.assertIn("geoId=105848515", url_custom)
        self.assertIn("geoId=105848515", url_cached)
        self.assertEqual(m_open.call_count, 1)

    def test_linkedin_skip_logs_distinguish_current_session_from_previous_db_run(self):
        import io
        import sys
        import contextlib
        from core import db
        from core import llm
        from agents import linkedin_agent
        from core import check_llm_status
        from core import browser_resilience

        # Кладём в реальную SQLite БД одну старую пропущенную вакансию от 2026-12-09
        db.upsert_vacancy({
            "url": "https://www.linkedin.com/jobs/view/2001/",
            "platform": "LinkedIn",
            "title": "Old Skipped Java Role",
            "company": "OldCorp",
            "score": 3,
            "lang": "en",
            "status": "Пропущено",
            "reason": "Низкий скор (3/7): Не подходит стек",
            "verdict": "Не подходит стек",
            "applied_at": "2026-12-09T10:00:00",
        })
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE vacancies SET applied_at = ?, updated_at = ? WHERE url = ?",
                ("2026-12-09T10:00:00", "2026-12-09T10:00:00", "https://www.linkedin.com/jobs/view/2001/"),
            )

        search_html = """<!doctype html>
        <html><body>
          <nav class="global-nav"><a href="/in/test-user/">Profile</a></nav>
          <main><div style="display:flex">
            <div class="left-list">
              <div role="button" componentkey="job-card-component-ref-2001" onclick="openJob('2001')">
                <div>Old Skipped Java Role</div><div>OldCorp</div>
              </div>
              <div role="button" componentkey="job-card-component-ref-2002" onclick="openJob('2002')">
                <div>Session Skipped Role</div><div>MidCorp</div>
              </div>
              <div role="button" componentkey="job-card-component-ref-2003" onclick="openJob('2003')">
                <div>Session Queued Role</div><div>GoodCorp</div>
              </div>
            </div>
            <div class="right-pane" style="flex:1;padding:16px">
              <h1 id="rp-title">Old Skipped Java Role</h1>
              <a id="rp-company" href="/company/oldcorp/">OldCorp</a>
              <a id="rp-apply" href="https://ats.example.com/2001" aria-label="Apply on company website">Apply</a>
              <div id="job-details">
                <h2>About the job</h2>
                <p id="rp-desc">Java 21 Spring Boot backend role with microservices and PostgreSQL in detail.</p>
              </div>
            </div>
          </div></main>
          <script>
            const JOBS = {
              '2001': { title: 'Old Skipped Java Role', company: 'OldCorp', href: 'https://ats.example.com/2001', desc: 'Old job 2001 Java backend description with details.' },
              '2002': { title: 'Session Skipped Role', company: 'MidCorp', href: 'https://ats.example.com/2002', desc: 'Session job 2002 Java Fullstack with Angular requirement.' },
              '2003': { title: 'Session Queued Role', company: 'GoodCorp', href: 'https://ats.example.com/2003', desc: 'Session job 2003 Senior Java Kotlin AI/LLM remote role.' }
            };
            function openJob(id) {
              const j = JOBS[id];
              document.getElementById('rp-title').innerText = j.title;
              document.getElementById('rp-company').innerText = j.company;
              document.getElementById('rp-apply').setAttribute('href', j.href);
              document.getElementById('rp-desc').innerText = j.desc;
            }
          </script>
        </body></html>"""

        requested_search_urls = []
        analyzed_titles = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1080, "height": 1920})

            def _route_linkedin(route):
                url = route.request.url
                if url == "https://www.linkedin.com/jobs" or url == "https://www.linkedin.com/jobs/":
                    route.fulfill(
                        status=200,
                        content_type="text/html; charset=utf-8",
                        body=(
                            "<html><body>"
                            "<nav class='global-nav'><a href='/in/test-user/'>Profile</a></nav>"
                            "<div>LinkedIn Jobs Portal Loaded Successfully - Explore Open Positions</div>"
                            "</body></html>"
                        ),
                    )
                    return
                if "linkedin.com/jobs/search" in url:
                    requested_search_urls.append(url)
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=search_html)
                    return
                route.abort()

            ctx.route("**/*linkedin.com/**", _route_linkedin)
            ctx.new_page()

            fake_pw = MagicMock()
            fake_pw.__enter__.return_value = MagicMock()
            fake_pw.__exit__.return_value = False

            cfg_file = Path(self._tmp_dir.name) / "config.json"
            cfg_file.write_text(
                json.dumps({
                    "linkedin": {
                        "search_queries": ["Java Developer"],
                        "locations": ["Serbia", "Georgia"],
                        "time_filter": "r86400",
                        "max_applications_per_run": 5,
                    },
                    "min_fit_score": 7,
                    "candidate": {"name_en": "Test User"},
                    "cover_letters": {"en": "Hello team, please find my CV."},
                }),
                encoding="utf-8",
            )
            qa_file = Path(self._tmp_dir.name) / "qa.json"
            qa_file.write_text("{}", encoding="utf-8")

            def _fake_analyze(**kwargs):
                title = kwargs["vacancy_title"]
                analyzed_titles.append(title)
                if "Session Skipped" in title or "Old Skipped" in title:
                    return {"fit_score": 4, "verdict": "Frontend required", "language": "en"}
                return {
                    "fit_score": 9,
                    "verdict": "Strong fit",
                    "language": "en",
                    "cover_letter": "Strong Java/Kotlin backend background.",
                }

            def _fake_expand(client, **kwargs):
                resp = MagicMock()
                msg = MagicMock()
                msg.content = json.dumps({"should_click": False, "target_id": None, "reason": "Full text visible"})
                msg.reasoning_content = ""
                resp.choices = [MagicMock(message=msg)]
                return resp

            import time as _time
            _real_sleep = _time.sleep
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), \
                 patch.object(linkedin_agent, "sync_playwright", return_value=fake_pw), \
                 patch.object(linkedin_agent, "launch_auth_browser", return_value=ctx), \
                 patch.object(linkedin_agent, "CONFIG_PATH", str(cfg_file)), \
                 patch.object(linkedin_agent, "QA_PATH", str(qa_file)), \
                 patch.object(check_llm_status, "ensure_llm_ready_or_exit"), \
                 patch.object(linkedin_agent, "get_llm_client", return_value=MagicMock()), \
                 patch.object(llm, "safe_chat_completion", side_effect=_fake_expand), \
                 patch.object(linkedin_agent, "analyze_linkedin_vacancy", side_effect=_fake_analyze), \
                 patch.object(linkedin_agent.random, "uniform", return_value=0.05), \
                 patch.object(browser_resilience.time, "sleep", side_effect=lambda _s: _real_sleep(0.05)), \
                 patch.object(sys, "argv", ["linkedin_agent.py", "--period", "1"]):
                linkedin_agent.run_linkedin_agent()

            out = buf.getvalue()
            self.assertEqual(len(requested_search_urls), 2)
            self.assertIn("geoId=101855366", requested_search_urls[0])
            self.assertIn("geoId=106315325", requested_search_urls[1])

            # 2001 — из прошлого запуска в БД (не перепроверялась LLM)
            self.assertEqual(analyzed_titles, ["Session Skipped Role", "Session Queued Role"])
            self.assertIn(
                "Пропущена в прошлом запуске (2026-12-09, скор 3/10, порог 7): https://www.linkedin.com/jobs/view/2001/",
                out,
            )
            # 2002 — пропущена в этой же сессии на локации Serbia, при повторе на Georgia логируется честно
            georgia_lines = out.split("Локация: 'Georgia'")[1].splitlines()
            line_2002 = next((ln for ln in georgia_lines if "/jobs/view/2002/" in ln), "")
            self.assertIn("Уже просмотрена в этой сессии (скор 4/10, порог 7, локация 'Serbia')", line_2002)
            self.assertNotIn("Пропущена в прошлом запуске", line_2002)
            # 2003 — добавлена в отложенные в этой же сессии
            self.assertIn(
                "Уже добавлена в отложенные в этой сессии: https://www.linkedin.com/jobs/view/2003/",
                out,
            )
            browser.close()


if __name__ == "__main__":
    unittest.main()
