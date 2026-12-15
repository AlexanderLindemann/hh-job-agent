#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты восстановления Telegram Web после краша рендерера Chromium ('Target crashed'):
1. Классификация ошибок краша рендерера (is_renderer_crash_error) и зонд живости страницы.
2. Восстановление страницы новой вкладкой в том же контексте (recover_page_after_renderer_crash).
3. Пакетная отправка (batch_send_telegram_applications): краш между задачами больше не отравляет
   всю пачку — страница восстанавливается и остальные задачи отправляются.
4. Краш во время диалога: задача либо повторяется на восстановленной странице, либо gracefully
   помечается.failed, но остальные задачи пачки продолжают отправляться.
5. Одиночная отправка (_execute_telegram_web_flow): зонд + восстановление перед диалогом.

Мокается только браузерная граница (Playwright Page/Context) и UI-стример;
бизнес-логика, SQLite и маршрутизация статусов — реальные (временная БД).
LLM-анализ переписки не вызывается (история чата пустая), инференс не задействуется.
"""

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import tempfile
import unittest
from unittest.mock import patch, MagicMock

from core import db
from core.browser_resilience import is_renderer_crash_error
from agents import telegram_sender
from agents import telegram_job_agent


# ---------- Браузерная граница (fake Playwright) ----------

class FakeCrashError(Exception):
    """Имитация ошибки Playwright при падении рендерера вкладки."""
    def __init__(self, op="evaluate"):
        super().__init__(f"Page.{op}: Target crashed")


class FakeElementHandle:
    def __init__(self):
        self.filled = None
        self.clicks = 0
        self.enters = 0

    def click(self, **kwargs):
        self.clicks += 1

    def fill(self, text):
        self.filled = text

    def press(self, key):
        self.enters += 1

    def focus(self):
        pass

    def evaluate(self, js, arg=None):
        return False


class FakeHandle:
    def __init__(self, elem=None):
        self._elem = elem

    def as_element(self):
        return self._elem

    def dispose(self):
        pass


class FakeButton:
    def __init__(self):
        self.clicks = 0

    def is_visible(self):
        return True

    def evaluate(self, js):
        return False

    def click(self, **kwargs):
        self.clicks += 1


class FakePage:
    """Fake-страница Telegram Web: диспатчит evaluate по содержимому JS, как в проде."""

    def __init__(self, url="https://web.telegram.org/k/"):
        self.url = url
        self.closed = False
        self.crashed = False
        self.goto_urls = []
        self.timeout_calls = 0
        self.crash_after_timeouts = None  # крашнуть после N-го wait_for_timeout
        self.crash_query_selector = False  # evaluate жив, но DOM-вызовы падают крашем
        self.fail_goto = False
        self.send_state_calls = 0
        self.button = FakeButton()

    def _guard(self):
        if self.crashed:
            raise FakeCrashError("evaluate")

    def evaluate(self, js, *args):
        self._guard()
        js = js or ""
        if js.strip() == "() => 1":
            return 1
        if "hasActiveChat:" in js:  # detect_telegram_chat_peer_type
            return {
                "hasActiveChat": True, "peerId": "123456", "subtitle": "last seen recently",
                "title": "Viktoria", "buttons": [], "controlText": "",
                "hasVisibleControl": False, "isCenteringToControl": False,
                "isBroadcast": False, "hasEditableInput": True,
            }
        if "outCount" in js:  # _get_active_chat_send_state
            self.send_state_calls += 1
            if self.send_state_calls == 1:
                return {"outCount": 2, "inputText": "письмо"}
            return {"outCount": 3, "inputText": ""}
        if "exists:" in js:  # _get_active_chat_header_meta
            return {"exists": True, "peerId": "123456", "title": "Viktoria", "bubbles": 3}
        if "const bubbles = chat.querySelectorAll('.bubble')" in js:  # extract_telegram_chat_messages
            return []
        raise AssertionError(f"Неожиданный evaluate JS: {js[:100]}")

    def evaluate_handle(self, js):
        self._guard()
        return FakeHandle(FakeElementHandle())

    def query_selector(self, sel):
        # В проде патч resilience на крашеной вкладке query_selector глотает и возвращает None;
        # краш прорезается через evaluate (см. инцидент #33). crash_query_selector имитирует
        # альтернативный вариант — ошибку, прорвавшуюся из DOM-вызова (проверка retry-пути).
        if self.crash_query_selector:
            raise FakeCrashError("query_selector")
        if self.crashed:
            return None
        if sel == '.chat.active .btn-send':
            return self.button
        return None

    def query_selector_all(self, sel):
        if self.crash_query_selector:
            raise FakeCrashError("query_selector_all")
        if self.crashed:
            return []
        return []

    def goto(self, url, **kwargs):
        if self.fail_goto:
            raise RuntimeError("Page.goto: Page crashed")
        self.goto_urls.append(url)
        self.url = url
        self.send_state_calls = 0  # новый чат = свой список сообщений (счётчик сбрасывается)

    def wait_for_timeout(self, ms):
        self.timeout_calls += 1
        if self.crash_after_timeouts is not None and self.timeout_calls >= self.crash_after_timeouts:
            self.crashed = True

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, pages):
        self.pages = list(pages)
        self.new_pages_created = []
        self.fail_new_page = False
        self.fail_goto_on_new = False
        self.closed = False
        self._page_listeners = []

    def on(self, event, cb):
        if event == "page":
            self._page_listeners.append(cb)

    def new_page(self):
        if self.fail_new_page:
            raise RuntimeError("Не удалось создать новую вкладку")
        pg = FakePage(url="about:blank")
        if self.fail_goto_on_new:
            pg.fail_goto = True
        self.new_pages_created.append(pg)
        self.pages.append(pg)
        for cb in list(self._page_listeners):
            cb(pg)
        return pg

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, ctx):
        self._ctx = ctx
        self.launch_calls = []

    def launch_persistent_context(self, *args, **kwargs):
        self.launch_calls.append(kwargs)
        return self._ctx


class FakePlaywright:
    def __init__(self, ctx):
        self.chromium = FakeChromium(ctx)


class FakeStreamer:
    def __init__(self):
        self.attached = []
        self.updates = []
        self.stage_name = ""

    def attach(self, page, context=None, target_url=None):
        self.attached.append((page, context))

    def update(self, **kwargs):
        self.updates.append(kwargs)


# ---------- Тесты ----------

class TestCrashClassification(unittest.TestCase):
    def test_is_renderer_crash_error_recognizes_crashes(self):
        self.assertTrue(is_renderer_crash_error(Exception("Page.evaluate: Target crashed")))
        self.assertTrue(is_renderer_crash_error(Exception("Page.goto: Page crashed")))

    def test_is_renderer_crash_error_ignores_other_errors(self):
        self.assertFalse(is_renderer_crash_error(Exception("Page.evaluate: Target closed")))
        self.assertFalse(is_renderer_crash_error(Exception("Timeout 30000ms exceeded")))
        self.assertFalse(is_renderer_crash_error(Exception("Execution context was destroyed")))

    def test_probe_healthy_and_crashed_page(self):
        healthy = FakePage()
        self.assertFalse(telegram_sender.page_renderer_is_crashed(healthy))

        crashed = FakePage()
        crashed.crashed = True
        self.assertTrue(telegram_sender.page_renderer_is_crashed(crashed))

        self.assertTrue(telegram_sender.page_renderer_is_crashed(None))


class TestPageRecovery(unittest.TestCase):
    def test_recovery_creates_new_page_and_reattaches_streamer(self):
        ctx = FakeContext([FakePage()])
        old_page = ctx.pages[0]
        streamer = FakeStreamer()

        new_page = telegram_sender.recover_page_after_renderer_crash(ctx, old_page, streamer=streamer)

        self.assertIsInstance(new_page, FakePage)
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertEqual(ctx.new_pages_created[0].goto_urls, [telegram_sender.TG_ROOT_URL])
        self.assertTrue(old_page.closed)
        self.assertFalse(new_page.closed)
        self.assertIn((new_page, ctx), streamer.attached)

    def test_recovery_failure_returns_none_and_closes_partial_page(self):
        ctx = FakeContext([])
        ctx.fail_new_page = True
        streamer = FakeStreamer()

        result = telegram_sender.recover_page_after_renderer_crash(ctx, FakePage(), streamer=streamer)

        self.assertIsNone(result)
        self.assertEqual(streamer.attached, [])

    def test_recovery_goto_failure_closes_new_page_and_returns_none(self):
        ctx = FakeContext([])
        ctx.fail_goto_on_new = True
        streamer = FakeStreamer()

        result = telegram_sender.recover_page_after_renderer_crash(ctx, FakePage(), streamer=streamer)

        self.assertIsNone(result)
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertTrue(ctx.new_pages_created[0].closed)


class TestBatchCrashRecovery(unittest.TestCase):
    def setUp(self):
        db.close_thread_connection()
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = db.Path(self.tmp.name)
        db.init_db()
        self.streamer_patch = patch("agents.telegram_sender.update_stream", MagicMock())
        self.streamer_patch.start()
        self.stealth_patch = patch("agents.telegram_sender.Stealth", MagicMock())
        self.stealth_patch.start()

    def tearDown(self):
        self.streamer_patch.stop()
        self.stealth_patch.stop()
        db.close_thread_connection()
        db.DB_PATH = self.orig_db_path
        try:
            os.unlink(self.tmp.name)
        except Exception:
            pass

    def _tasks(self):
        return [
            {"target": "@viktoria_a", "vacancy_title": "QA Engineer", "company": "Alpha",
             "message_text": "Здравствуйте! Откликаюсь на вакансию.", "cv_file": None},
            {"target": "@viktoria_b", "vacancy_title": "Backend Developer", "company": "Beta",
             "message_text": "Здравствуйте! Откликаюсь на вакансию.", "cv_file": None},
        ]

    def _run_batch(self, ctx):
        return telegram_sender.batch_send_telegram_applications(
            tasks=self._tasks(), streamer=FakeStreamer(), playwright_instance=FakePlaywright(ctx)
        )

    def test_crash_between_tasks_recovers_and_sends_rest(self):
        # Краш после завершения первой задачи (wait_for_timeout 2000 в конце итерации пачки).
        page_a = FakePage()
        page_a.crash_after_timeouts = 4
        ctx = FakeContext([page_a])

        results = self._run_batch(ctx)

        self.assertTrue(results[0]["success"], results[0].get("reason"))
        self.assertTrue(results[1]["success"], results[1].get("reason"))
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertTrue(page_a.closed)
        self.assertFalse(ctx.new_pages_created[0].closed)
        self.assertTrue(ctx.closed)

    def test_crash_during_flow_still_recovers_next_task(self):
        # Краш во времяnavigation первой задачи: detect/evaluate падают 'Target crashed'
        # (инцидент #33). Задача1 gracefully падает с 'поле ввода не найдено',
        # но задача2 восстанавливается на новой вкладке и отправляется успешно.
        page_a = FakePage()
        page_a.crash_after_timeouts = 1
        ctx = FakeContext([page_a])

        results = self._run_batch(ctx)

        self.assertFalse(results[0]["success"])
        self.assertIn("поле ввода", results[0]["reason"])
        self.assertIn("Target crashed", results[0]["reason"])
        self.assertTrue(results[1]["success"], results[1].get("reason"))
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertTrue(page_a.closed)

    def test_crash_during_flow_triggers_retry_on_recovered_page(self):
        # Страница «зонд-жива» (evaluate работает), но DOM-вызовы падают крашем:
        # ошибка пробрасывается из flow -> recovery -> один повтор на новой вкладке.
        # После recovery пачка продолжает уже на восстановленной странице (вторая задача
        # зонд-жива -> без повторного восстановления).
        page_a = FakePage()
        page_a.crash_query_selector = True
        ctx = FakeContext([page_a])

        results = self._run_batch(ctx)

        self.assertTrue(results[0]["success"], results[0].get("reason"))
        self.assertTrue(results[1]["success"], results[1].get("reason"))
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertTrue(page_a.closed)

    def test_recovery_failure_marks_task_failed_without_poisoning_batch(self):
        page_a = FakePage()
        page_a.crash_after_timeouts = 4
        ctx = FakeContext([page_a])
        ctx.fail_new_page = True

        results = self._run_batch(ctx)

        self.assertTrue(results[0]["success"], results[0].get("reason"))
        self.assertFalse(results[1]["success"])
        self.assertIn("краша рендерера", results[1]["reason"])


class TestSingleFlowCrashRecovery(unittest.TestCase):
    def setUp(self):
        db.close_thread_connection()
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.orig_db_path = db.DB_PATH
        db.DB_PATH = db.Path(self.tmp.name)
        db.init_db()
        self.streamer_patch = patch("agents.telegram_sender.update_stream", MagicMock())
        self.streamer_patch.start()
        self.stealth_patch = patch("agents.telegram_sender.Stealth", MagicMock())
        self.stealth_patch.start()
        self.active_streamer_patch = patch(
            "core.browser_streamer.get_active_streamer", return_value=FakeStreamer()
        )
        self.active_streamer_patch.start()

    def tearDown(self):
        self.active_streamer_patch.stop()
        self.streamer_patch.stop()
        self.stealth_patch.stop()
        db.close_thread_connection()
        db.DB_PATH = self.orig_db_path
        try:
            os.unlink(self.tmp.name)
        except Exception:
            pass

    def _run_single(self, ctx):
        return telegram_sender._execute_telegram_web_flow(
            p=FakePlaywright(ctx), username="viktoria_stihina",
            message_text="Здравствуйте! Откликаюсь на вакансию.", cv_file=None,
            vacancy_title="QA Engineer", company="Gamma", llm_client=None,
        )

    def test_single_flow_with_healthy_page(self):
        ctx = FakeContext([FakePage()])
        ok, reason = self._run_single(ctx)
        self.assertTrue(ok, reason)
        self.assertTrue(ctx.closed)
        self.assertEqual(len(ctx.new_pages_created), 0)

    def test_single_flow_recovers_pre_crashed_page(self):
        page_a = FakePage()
        page_a.crashed = True
        ctx = FakeContext([page_a])

        ok, reason = self._run_single(ctx)

        self.assertTrue(ok, reason)
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertTrue(page_a.closed)
        self.assertTrue(ctx.closed)

    def test_single_flow_recovery_failure_returns_graceful_error(self):
        page_a = FakePage()
        page_a.crashed = True
        ctx = FakeContext([page_a])
        ctx.fail_new_page = True

        ok, reason = self._run_single(ctx)

        self.assertFalse(ok)
        self.assertIn("краша рендерера", reason)
        self.assertTrue(ctx.closed)

    def test_sender_launches_with_chromium_channel(self):
        ctx = FakeContext([FakePage()])
        fp = FakePlaywright(ctx)
        ok, reason = telegram_sender._execute_telegram_web_flow(
            p=fp, username="viktoria_stihina",
            message_text="Здравствуйте! Откликаюсь на вакансию.", cv_file=None,
            vacancy_title="QA Engineer", company="Gamma", llm_client=None,
        )
        self.assertTrue(ok, reason)
        self.assertGreaterEqual(len(fp.chromium.launch_calls), 1)
        self.assertEqual(fp.chromium.launch_calls[0].get("channel"), "chromium")


class TestTelegramJobAgentCrashRecovery(unittest.TestCase):
    def setUp(self):
        self.stealth_patch = patch("agents.telegram_sender.Stealth", MagicMock())
        self.stealth_patch.start()

    def tearDown(self):
        self.stealth_patch.stop()

    def test_recover_page_protects_new_tab_from_on_extra_page_listener(self):
        old_page = FakePage()
        old_page.crashed = True
        ctx = FakeContext([old_page])
        active_ref = {"page": old_page}

        def on_extra_page(p_extra):
            if getattr(ctx, "_recovering_page", False) or getattr(p_extra, "_is_intentional", False):
                return
            if "telegram.org" in (getattr(p_extra, "url", "") or ""):
                return
            if p_extra != active_ref["page"] and not p_extra.is_closed():
                p_extra.close()

        ctx.on("page", on_extra_page)

        new_page = telegram_sender.recover_page_after_renderer_crash(ctx, old_page)

        self.assertIsNotNone(new_page)
        self.assertFalse(new_page.is_closed())
        self.assertFalse(getattr(ctx, "_recovering_page", False))
        self.assertTrue(old_page.is_closed())

    def test_ensure_active_page_recovers_crashed_tab_even_when_not_closed(self):
        crashed = FakePage()
        crashed.crashed = True
        ctx = FakeContext([crashed])
        streamer = FakeStreamer()

        recovered = telegram_job_agent.ensure_active_page(ctx, crashed, streamer=streamer)

        self.assertIsNotNone(recovered)
        self.assertIsNot(recovered, crashed)
        self.assertTrue(crashed.is_closed())
        self.assertFalse(recovered.is_closed())
        self.assertIn((recovered, ctx), streamer.attached)

    def test_get_active_chat_meta_propagates_renderer_crash(self):
        crashed = FakePage()
        crashed.crashed = True

        with self.assertRaises(FakeCrashError):
            telegram_job_agent._get_active_chat_meta(crashed)

    def test_run_telegram_channel_with_recovery_handles_mid_channel_crash_and_continues(self):
        page_a = FakePage()
        ctx = FakeContext([page_a])
        streamer = FakeStreamer()
        call_pages = []

        def fake_process_channel(**kwargs):
            pg = kwargs["page"]
            ch = kwargs["ch_target"]
            call_pages.append((ch, pg))
            if pg is page_a:
                pg.crashed = True
                raise FakeCrashError("query_selector")
            return 1, 2, 3

        common_kwargs = dict(
            tg_period="1",
            streamer=streamer,
            cfg={},
            applied_hashes=set(),
            queued_vac_urls=set(),
            contacted_tgs=set(),
            contacted_emails=set(),
            contacted_ext_urls=set(),
            processed_vacancies=set(),
            contacts_cache={},
            llm_client=None,
            model_name="test-model",
            resume_text="",
            candidate_cfg={},
            min_score=7,
            default_pdf_ru="",
            default_pdf_en="",
            chat_states={},
            reply_stats={"replied": 0},
        )

        with patch.object(telegram_job_agent, "process_telegram_channel", side_effect=fake_process_channel):
            page, q1, s1, p1 = telegram_job_agent.run_telegram_channel_with_recovery(
                page_a, ctx, ch_target="alljvmjobs", ch_label="Geekjob", **common_kwargs
            )
            page, q2, s2, p2 = telegram_job_agent.run_telegram_channel_with_recovery(
                page, ctx, ch_target="job_javadevs", ch_label="Java Job", **common_kwargs
            )

        self.assertEqual((q1, s1, p1), (1, 2, 3))
        self.assertEqual((q2, s2, p2), (1, 2, 3))
        self.assertEqual(len(ctx.new_pages_created), 1)
        recovered_page = ctx.new_pages_created[0]
        self.assertIs(page, recovered_page)
        self.assertTrue(page_a.is_closed())
        self.assertEqual(
            call_pages,
            [("alljvmjobs", page_a), ("alljvmjobs", recovered_page), ("job_javadevs", recovered_page)],
        )

    def test_run_telegram_channel_with_recovery_recovers_pre_crashed_page_before_channel(self):
        page_a = FakePage()
        page_a.crashed = True
        ctx = FakeContext([page_a])
        streamer = FakeStreamer()
        seen_pages = []

        def fake_process_channel(**kwargs):
            seen_pages.append(kwargs["page"])
            return 0, 1, 1

        with patch.object(telegram_job_agent, "process_telegram_channel", side_effect=fake_process_channel):
            page, q, s, p_cnt = telegram_job_agent.run_telegram_channel_with_recovery(
                page_a,
                ctx,
                ch_target="job_javadevs",
                ch_label="Java Job",
                tg_period="1",
                streamer=streamer,
                cfg={},
                applied_hashes=set(),
                queued_vac_urls=set(),
                contacted_tgs=set(),
                contacted_emails=set(),
                contacted_ext_urls=set(),
                processed_vacancies=set(),
                contacts_cache={},
                llm_client=None,
                model_name="test-model",
                resume_text="",
                candidate_cfg={},
                min_score=7,
                default_pdf_ru="",
                default_pdf_en="",
                chat_states={},
                reply_stats={"replied": 0},
            )

        self.assertEqual((q, s, p_cnt), (0, 1, 1))
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertIs(page, ctx.new_pages_created[0])
        self.assertEqual(seen_pages, [ctx.new_pages_created[0]])
        self.assertTrue(page_a.is_closed())


    def test_end_to_end_real_process_and_open_channel_recovers_after_query_selector_crash(self):
        """Реальная цепочка: run_telegram_channel_with_recovery -> process_telegram_channel -> open_telegram_channel."""
        class ScannerFakePage(FakePage):
            def evaluate(self, js, *args):
                self._guard()
                js = js or ""
                if js.strip() == "() => 1":
                    return 1
                if "bubblesCount" in js:  # _get_active_chat_meta
                    return {
                        "exists": True,
                        "peerId": "-100123456",
                        "title": "JVM Jobs",
                        "hash": "#@alljvmjobs",
                        "bubblesCount": 3,
                    }
                if "hasActiveChat:" in js:  # detect_telegram_chat_peer_type
                    return {
                        "hasActiveChat": True, "peerId": "-100123456", "subtitle": "1000 subscribers",
                        "title": "JVM Jobs", "buttons": [], "controlText": "Mute",
                        "hasVisibleControl": True, "isCenteringToControl": False,
                        "isBroadcast": True, "hasEditableInput": False,
                    }
                if "maxPosts" in js or "results.slice" in js:  # extract_channel_posts
                    return []
                if "scroller.scrollTop" in js or "atTop" in js:  # _scroll_to_bottom_and_load_period
                    return {"atTop": True}
                return None

            def wait_for_selector(self, sel, **kwargs):
                self._guard()
                return None

        class ScannerFakeContext(FakeContext):
            def new_page(self):
                pg = ScannerFakePage(url="about:blank")
                self.new_pages_created.append(pg)
                self.pages.append(pg)
                for cb in list(self._page_listeners):
                    cb(pg)
                return pg

        page_a = ScannerFakePage()
        page_a.crash_query_selector = True
        ctx = ScannerFakeContext([page_a])
        streamer = FakeStreamer()

        page, q, s, p_cnt = telegram_job_agent.run_telegram_channel_with_recovery(
            page_a,
            ctx,
            ch_target="alljvmjobs",
            ch_label="Geekjob (@alljvmjobs)",
            tg_period="1",
            streamer=streamer,
            cfg={},
            applied_hashes=set(),
            queued_vac_urls=set(),
            contacted_tgs=set(),
            contacted_emails=set(),
            contacted_ext_urls=set(),
            processed_vacancies=set(),
            contacts_cache={},
            llm_client=None,
            model_name="test-model",
            resume_text="",
            candidate_cfg={},
            min_score=7,
            default_pdf_ru="",
            default_pdf_en="",
            chat_states={},
            reply_stats={"replied": 0},
        )

        self.assertEqual((q, s, p_cnt), (0, 0, 0))
        self.assertEqual(len(ctx.new_pages_created), 1)
        self.assertIs(page, ctx.new_pages_created[0])
        self.assertTrue(page_a.is_closed())
        self.assertIn("https://web.telegram.org/k/#@alljvmjobs", page.goto_urls)


if __name__ == "__main__":
    unittest.main(verbosity=2)