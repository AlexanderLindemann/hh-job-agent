import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from playwright.sync_api import sync_playwright

from core import db
from agents import search_and_apply as hh
from ats import vision_inspector


def _make_stub_llm_client(responses):
    """Создаёт стаб OpenAI-совместимого клиента только на границе инференса LLM/Vision."""
    queue = list(responses)

    class _Completions:
        def create(self, **kwargs):
            if not queue:
                raise RuntimeError("No more stubbed LLM responses")
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    return SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))


class _MockHHServer:
    """Локальный HTTP-сервер с реальной DOM-структурой главной hh.ru и /applicant/profile/me."""

    def __init__(self, mode="can_boost"):
        self.mode = mode
        self.hits = {
            "home": 0,
            "profile": 0,
            "batch_update": 0,
            "resume_touch": 0,
            "paid_autoupdate_clicked": 0,
        }
        self._httpd = None
        self._thread = None

    def start(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/":
                    parent.hits["home"] += 1
                    body = parent._render_home()
                    self._send_html(body)
                elif path == "/applicant/profile/me":
                    parent.hits["profile"] += 1
                    body = parent._render_profile()
                    self._send_html(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                path = self.path.split("?")[0]
                if path == "/shards/resume/batch_update":
                    parent.hits["batch_update"] += 1
                    self._send_json(200, {})
                elif path == "/applicant/resumes/touch":
                    parent.hits["resume_touch"] += 1
                    self._send_json(200, {"ok": True})
                elif path == "/paid_autoupdate_trap":
                    parent.hits["paid_autoupdate_clicked"] += 1
                    self._send_json(200, {"trap": True})
                else:
                    self.send_response(404)
                    self.end_headers()

            def _send_html(self, html: str):
                data = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_json(self, code: int, obj: dict):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        socketserver.TCPServer.allow_reuse_address = True
        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    def _render_home(self) -> str:
        if self.mode == "can_boost":
            card_html = """
            <div id="boost-wrap" role="button" style="width:300px;padding:16px;border:1px solid #ccc;cursor:pointer;">
              <div data-qa="applicant-index-nba-action_update-resumes">
                <div>Поднимите резюме в поиске</div>
                <div>Поднять</div>
              </div>
            </div>
            <div id="toast-box"></div>
            <script>
              document.getElementById('boost-wrap').addEventListener('click', async () => {
                await fetch('/shards/resume/batch_update', { method: 'POST' });
                document.getElementById('boost-wrap').innerHTML = `
                  <div data-qa="applicant-index-nba-action_enable-resume-autoupdate">
                    <div>Вы подняли резюме</div>
                    <div>В следующий раз можно будет через 4 часа.</div>
                    <button onclick="fetch('/paid_autoupdate_trap', {method:'POST'})">Поднимать автоматически</button>
                  </div>`;
                document.getElementById('toast-box').innerHTML = `
                  <div data-qa="bloko-notification" style="padding:12px;background:#efe;">
                    Готово, вы подняли резюме. Поднять снова можно через 4 часа
                  </div>`;
              });
            </script>
            """
        elif self.mode == "cooldown":
            card_html = """
            <div role="button" style="width:300px;padding:16px;border:1px solid #ccc;"
                 onclick="fetch('/paid_autoupdate_trap', {method:'POST'})">
              <div data-qa="applicant-index-nba-action_enable-resume-autoupdate">
                <div>Вы подняли резюме</div>
                <div>В следующий раз можно будет через 3 часа.</div>
                <div>Поднимать автоматически</div>
              </div>
            </div>
            """
        elif self.mode in ("no_home_card_profile_boost", "no_home_card_profile_cooldown", "broken_empty"):
            card_html = """
            <div data-qa="profileAndResumes-button" style="padding:10px;">Резюме и профиль</div>
            """
        elif self.mode == "broken_click":
            card_html = """
            <div role="button" style="width:300px;padding:16px;border:1px solid #ccc;">
              <div data-qa="applicant-index-nba-action_update-resumes">
                <div>Поднимите резюме в поиске</div>
                <div>Поднять</div>
              </div>
            </div>
            """
        else:
            card_html = ""
        return f"<!doctype html><html><body><main>{card_html}</main></body></html>"

    def _render_profile(self) -> str:
        if self.mode == "no_home_card_profile_boost":
            return """<!doctype html><html><body>
            <div data-qa="compact-resume-title">Мои резюме</div>
            <div class="resume-card" id="r1">
              <div data-qa="resume-title">Senior Java/Kotlin Engineer</div>
              <a data-qa="resume-update-button" href="javascript:void(0)" onclick="touchResume('r1', this)">Поднять в поиске</a>
            </div>
            <div class="resume-card" id="r2">
              <div data-qa="resume-title">Senior Java/Kotlin Разработчик</div>
              <a data-qa="resume-update-button" href="javascript:void(0)" onclick="touchResume('r2', this)">Поднять в поиске</a>
            </div>
            <script>
              async function touchResume(id, el) {
                await fetch('/applicant/resumes/touch', { method: 'POST' });
                const span = document.createElement('span');
                span.textContent = 'Поднять в 19:39';
                el.replaceWith(span);
              }
            </script>
            </body></html>"""
        if self.mode == "no_home_card_profile_cooldown":
            return """<!doctype html><html><body>
            <div data-qa="compact-resume-title">Мои резюме</div>
            <div class="resume-card">
              <div data-qa="resume-title">Senior Java/Kotlin Engineer</div>
              <span>Поднять в 19:39</span>
            </div>
            <div class="resume-card">
              <div data-qa="resume-title">Senior Java/Kotlin Разработчик</div>
              <span>Поднять в 19:39</span>
            </div>
            </body></html>"""
        return """<!doctype html><html><body>
        <div data-qa="compact-resume-title">Мои резюме</div>
        <div>Список резюме недоступен</div>
        </body></html>"""


class TestHHResumeBoostTimingAndDB(unittest.TestCase):
    def setUp(self):
        self._orig_dir = Path(db.DATA_DIR)
        self._tmp = tempfile.TemporaryDirectory()
        db.set_active_data_dir(Path(self._tmp.name))

    def tearDown(self):
        db.set_active_data_dir(self._orig_dir)
        self._tmp.cleanup()

    def test_compute_next_boost_timing_rules(self):
        base = datetime(2027, 1, 2, 15, 39, 0)

        # Свежее поднятие: 4 часа + 2 мин буфер
        dt_fresh = hh.compute_next_hh_resume_boost_at(now=base, boosted_just_now=True, next_boost_in_minutes=240)
        self.assertEqual(dt_fresh, base + timedelta(minutes=242))

        # Свежее поднятие без Vision-минут: дефолтные 240 + 2
        dt_fresh_default = hh.compute_next_hh_resume_boost_at(now=base, boosted_just_now=True)
        self.assertEqual(dt_fresh_default, base + timedelta(minutes=242))

        # Активный кулдаун с точным временем HH:MM с профиля ("Поднять в 19:39")
        dt_hhmm = hh.compute_next_hh_resume_boost_at(now=base, boosted_just_now=False, next_boost_time_hhmm="19:39")
        self.assertEqual(dt_hhmm, datetime(2027, 1, 2, 19, 41, 0))

        # Переход через полночь ("Поднять в 01:15" при now=22:00)
        late = datetime(2027, 1, 2, 22, 0, 0)
        dt_midnight = hh.compute_next_hh_resume_boost_at(now=late, boosted_just_now=False, next_boost_time_hhmm="01:15")
        self.assertEqual(dt_midnight, datetime(2027, 1, 3, 1, 17, 0))

        # Относительный кулдаун с главной ("через 3 часа" -> 180 + 2)
        dt_rel = hh.compute_next_hh_resume_boost_at(now=base, boosted_just_now=False, next_boost_in_minutes=180)
        self.assertEqual(dt_rel, base + timedelta(minutes=182))

        # Фолбэк без Vision при активном кулдауне -> консервативные 60 минут
        dt_fb = hh.compute_next_hh_resume_boost_at(now=base, boosted_just_now=False)
        self.assertEqual(dt_fb, base + timedelta(minutes=60))

    def test_sqlite_state_and_cooldown_gate(self):
        base = datetime(2027, 1, 2, 15, 0, 0)
        should_run, _, _ = hh.should_attempt_hh_resume_boost(now=base)
        self.assertTrue(should_run)

        next_dt = base + timedelta(minutes=242)
        db.save_hh_resume_boost_state(
            last_boost_at=base.isoformat(),
            next_boost_at=next_dt.isoformat(),
            status="boosted",
            reason="ok",
        )

        # Через 2 часа — пропускаем
        should_run_2h, saved_next, _ = hh.should_attempt_hh_resume_boost(now=base + timedelta(hours=2))
        self.assertFalse(should_run_2h)
        self.assertEqual(saved_next, next_dt)

        # С --force-boost — запускаем принудительно
        should_run_force, _, _ = hh.should_attempt_hh_resume_boost(now=base + timedelta(hours=2), force=True)
        self.assertTrue(should_run_force)

        # Через 4ч 3м — пора снова поднимать
        should_run_after, _, _ = hh.should_attempt_hh_resume_boost(now=base + timedelta(minutes=243))
        self.assertTrue(should_run_after)

        # Синхронизация cooldown_active не затирает исходный last_boost_at
        db.save_hh_resume_boost_state(
            next_boost_at=(base + timedelta(hours=5)).isoformat(),
            status="cooldown_active",
            reason="sync",
        )
        st = db.get_hh_resume_boost_state()
        self.assertEqual(st["last_boost_at"], base.isoformat())
        self.assertEqual(st["status"], "cooldown_active")


class TestHHResumeBoostPlaywrightE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls._browser.close()
        finally:
            cls._pw.stop()

    def setUp(self):
        self._orig_dir = Path(db.DATA_DIR)
        self._tmp = tempfile.TemporaryDirectory()
        db.set_active_data_dir(Path(self._tmp.name))
        self._orig_report_incident = hh.error_reporter.report_failure_incident

        def _report_no_llm(*args, **kwargs):
            kwargs["use_llm"] = False
            return self._orig_report_incident(*args, **kwargs)

        hh.error_reporter.report_failure_incident = _report_no_llm
        self._context = self._browser.new_context(viewport={"width": 1280, "height": 900})
        self._page = self._context.new_page()

    def tearDown(self):
        hh.error_reporter.report_failure_incident = self._orig_report_incident
        try:
            self._context.close()
        except Exception:
            pass
        db.set_active_data_dir(self._orig_dir)
        self._tmp.cleanup()

    def test_home_boost_click_vision_confirm_and_second_run_skips(self):
        srv = _MockHHServer(mode="can_boost").start()
        try:
            fixed_now = datetime(2027, 1, 2, 15, 39, 0)
            client = _make_stub_llm_client([
                {
                    "status": "boosted",
                    "confirmed_boosted": True,
                    "next_boost_in_minutes": 240,
                    "next_boost_time_hhmm": None,
                    "blocking_overlay": False,
                    "reason": "На экране тост 'Готово, вы подняли резюме' и карточка 'Вы подняли резюме'",
                }
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertEqual(res["status"], "boosted")
            self.assertEqual(res["source"], "home")
            self.assertTrue(res["confirmed_by_vision"])
            self.assertTrue(res["http_confirmed"])
            self.assertEqual(srv.hits["batch_update"], 1)
            self.assertEqual(srv.hits["paid_autoupdate_clicked"], 0)

            st = db.get_hh_resume_boost_state()
            self.assertIsNotNone(st)
            self.assertEqual(st["status"], "boosted")
            self.assertEqual(st["last_boost_at"], fixed_now.isoformat())
            self.assertEqual(st["next_boost_at"], (fixed_now + timedelta(minutes=242)).isoformat())

            # Повторный запуск через 1 час: должен пропуститься по таймеру SQLite вообще без открытия страницы
            home_hits_before = srv.hits["home"]
            res2 = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now + timedelta(hours=1),
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )
            self.assertEqual(res2["status"], "skipped_cooldown")
            self.assertEqual(srv.hits["home"], home_hits_before)
        finally:
            srv.stop()

    def test_home_cooldown_never_clicks_paid_autoupdate(self):
        srv = _MockHHServer(mode="cooldown").start()
        try:
            fixed_now = datetime(2027, 1, 2, 16, 0, 0)
            client = _make_stub_llm_client([
                {
                    "status": "cooldown_active",
                    "confirmed_boosted": True,
                    "next_boost_in_minutes": 180,
                    "next_boost_time_hhmm": None,
                    "blocking_overlay": False,
                    "reason": "Карточка 'Вы подняли резюме', следующее поднятие через 3 часа",
                }
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertEqual(res["status"], "cooldown_active")
            self.assertEqual(srv.hits["paid_autoupdate_clicked"], 0)
            self.assertEqual(srv.hits["batch_update"], 0)
            st = db.get_hh_resume_boost_state()
            self.assertEqual(st["next_boost_at"], (fixed_now + timedelta(minutes=182)).isoformat())
        finally:
            srv.stop()

    def test_profile_fallback_boosts_both_resumes(self):
        srv = _MockHHServer(mode="no_home_card_profile_boost").start()
        try:
            fixed_now = datetime(2027, 1, 2, 15, 39, 0)
            client = _make_stub_llm_client([
                {
                    "status": "boosted",
                    "confirmed_boosted": True,
                    "next_boost_in_minutes": None,
                    "next_boost_time_hhmm": "19:39",
                    "blocking_overlay": False,
                    "reason": "Оба резюме перешли в статус 'Поднять в 19:39'",
                }
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertEqual(res["status"], "boosted")
            self.assertEqual(res["source"], "profile")
            self.assertEqual(srv.hits["resume_touch"], 2)
            st = db.get_hh_resume_boost_state()
            self.assertEqual(st["status"], "boosted")
            self.assertEqual(st["last_boost_at"], fixed_now.isoformat())
        finally:
            srv.stop()

    def test_profile_fallback_cooldown_parses_exact_hhmm(self):
        srv = _MockHHServer(mode="no_home_card_profile_cooldown").start()
        try:
            fixed_now = datetime(2027, 1, 2, 16, 15, 0)
            client = _make_stub_llm_client([
                {
                    "status": "cooldown_active",
                    "confirmed_boosted": True,
                    "next_boost_in_minutes": None,
                    "next_boost_time_hhmm": "19:39",
                    "blocking_overlay": False,
                    "reason": "Под обоими резюме указано 'Поднять в 19:39'",
                }
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertEqual(res["status"], "cooldown_active")
            self.assertEqual(res["source"], "profile")
            st = db.get_hh_resume_boost_state()
            self.assertEqual(st["next_boost_at"], datetime(2027, 1, 2, 19, 41, 0).isoformat())
        finally:
            srv.stop()

    def test_vision_offline_falls_back_to_structural_dom_and_http(self):
        srv = _MockHHServer(mode="can_boost").start()
        try:
            fixed_now = datetime(2027, 1, 2, 15, 39, 0)
            client = _make_stub_llm_client([
                RuntimeError("LM Studio offline"),
                RuntimeError("LM Studio offline"),
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertEqual(res["status"], "boosted")
            self.assertFalse(res["confirmed_by_vision"])
            self.assertTrue(res["http_confirmed"])
            self.assertEqual(srv.hits["batch_update"], 1)
            st = db.get_hh_resume_boost_state()
            self.assertEqual(st["status"], "boosted")
        finally:
            srv.stop()

    def test_unconfirmed_boost_does_not_block_and_records_incident(self):
        srv = _MockHHServer(mode="broken_click").start()
        try:
            fixed_now = datetime(2027, 1, 2, 15, 39, 0)
            client = _make_stub_llm_client([
                {
                    "status": "can_boost",
                    "confirmed_boosted": False,
                    "next_boost_in_minutes": None,
                    "next_boost_time_hhmm": None,
                    "blocking_overlay": False,
                    "reason": "Кнопка 'Поднять' осталась активной",
                },
                {
                    "status": "can_boost",
                    "confirmed_boosted": False,
                    "next_boost_in_minutes": None,
                    "next_boost_time_hhmm": None,
                    "blocking_overlay": False,
                    "reason": "Кнопка 'Поднять' всё ещё активна после повтора",
                },
                {
                    "status": "unknown",
                    "confirmed_boosted": False,
                    "next_boost_in_minutes": None,
                    "next_boost_time_hhmm": None,
                    "blocking_overlay": False,
                    "reason": "Резюме не найдены на странице профиля",
                },
            ])

            res = hh.ensure_hh_resumes_boosted(
                get_valid_page=lambda: self._page,
                llm_client=client,
                model_name="qwen4-35b-a3b",
                vision_model="qwen4-35b-a3b",
                now_fn=lambda: fixed_now,
                home_url=f"{srv.base_url}/",
                profile_url=f"{srv.base_url}/applicant/profile/me",
                check_auth=False,
            )

            self.assertNotIn(res["status"], ("boosted", "cooldown_active"))
            # Не должен сохранять ложный кулдаун
            self.assertIsNone(db.get_hh_resume_boost_state())
            # Должен зарегистрировать инцидент
            incidents = db.get_error_incidents_for_matching()
            self.assertTrue(any("ensure_hh_resumes_boosted" in str(i.get("function_name", "")) for i in incidents))
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
