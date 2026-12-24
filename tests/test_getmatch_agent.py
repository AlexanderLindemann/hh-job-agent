

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import json
import tempfile
import types
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from agents import getmatch_agent as gm
from auth.auth_verifier import AuthCheckResult, AuthState
from core import db, llm


class _FakeResponse:
    def __init__(self, url: str, payload: dict, status: int = 200):
        self.url = url
        self._payload = payload
        self.status = status

    def json(self):
        return self._payload


class _FakeLink:
    def __init__(self, href: str, text: str):
        self._href = href
        self._text = text

    def get_attribute(self, name: str):
        if name == "href":
            return self._href
        return None

    def inner_text(self):
        return self._text


class _FakePage:
    def __init__(self, api_responses=None, dom_links=None):
        self._listeners = {}
        self._api_responses = api_responses or []
        self._dom_links = dom_links or []

    def on(self, event: str, fn):
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn):
        if event in self._listeners and fn in self._listeners[event]:
            self._listeners[event].remove(fn)

    def goto(self, url: str, wait_until: str = "domcontentloaded"):
        for resp in self._api_responses:
            for fn in list(self._listeners.get("response", [])):
                fn(resp)

    def wait_for_timeout(self, ms: int):
        pass

    def query_selector_all(self, selector: str):
        return list(self._dom_links)


class TestGetMatchPeriodFiltering(unittest.TestCase):
    def test_map_period_to_pa(self):
        self.assertEqual(gm.map_getmatch_period_to_pa("1"), "1d")
        self.assertEqual(gm.map_getmatch_period_to_pa("24h"), "1d")
        self.assertEqual(gm.map_getmatch_period_to_pa("2"), "3d")
        self.assertEqual(gm.map_getmatch_period_to_pa("3"), "3d")
        self.assertEqual(gm.map_getmatch_period_to_pa("7"), "7d")
        self.assertEqual(gm.map_getmatch_period_to_pa("14"), "30d")
        self.assertEqual(gm.map_getmatch_period_to_pa("21"), "30d")
        self.assertEqual(gm.map_getmatch_period_to_pa("30"), "30d")
        self.assertEqual(gm.map_getmatch_period_to_pa("all"), "all")
        self.assertEqual(gm.map_getmatch_period_to_pa("inf"), "all")
        self.assertEqual(gm.map_getmatch_period_to_pa("0"), "all")
        self.assertEqual(gm.map_getmatch_period_to_pa(None), "all")

    def test_build_getmatch_search_url(self):
        self.assertEqual(
            gm.build_getmatch_search_url("java_scala", page_num=2, period="1"),
            "https://getmatch.ru/vacancies/java_scala?p=2&sa=any&pa=1d&sp=java_scala",
        )
        self.assertEqual(
            gm.build_getmatch_search_url("machine_learning", page_num=1, period="all"),
            "https://getmatch.ru/vacancies/machine_learning?p=1&sa=any&pa=all&sp=machine_learning",
        )

    def test_is_offer_within_period(self):
        now = datetime(2026, 11, 29, 6, 0, 0, tzinfo=timezone.utc)
        fresh = (now - timedelta(hours=18)).replace(tzinfo=None).isoformat()
        stale_2d = (now - timedelta(hours=40)).replace(tzinfo=None).isoformat()
        pinned_18d = (now - timedelta(days=18)).replace(tzinfo=None).isoformat()

        ok, diff = gm.is_offer_within_period(fresh, 1.0, now_dt=now)
        self.assertTrue(ok)
        self.assertAlmostEqual(diff, 0.75, places=2)

        ok, _ = gm.is_offer_within_period(stale_2d, 1.0, now_dt=now)
        self.assertFalse(ok)

        ok, _ = gm.is_offer_within_period(stale_2d, 2.0, now_dt=now)
        self.assertTrue(ok)

        ok, _ = gm.is_offer_within_period(pinned_18d, 14.0, now_dt=now)
        self.assertFalse(ok)

        ok, _ = gm.is_offer_within_period(pinned_18d, None, now_dt=now)
        self.assertTrue(ok)

        ok, diff_none = gm.is_offer_within_period(None, 1.0, now_dt=now)
        self.assertTrue(ok)
        self.assertIsNone(diff_none)

    def test_collect_api_offers_filters_old_and_detects_last_page(self):
        now = datetime.now(timezone.utc)
        fresh_iso = (now - timedelta(hours=6)).replace(tzinfo=None).isoformat()
        old_iso = (now - timedelta(days=5)).replace(tzinfo=None).isoformat()

        payload = {
            "meta": {"total": 3, "offset": 0, "limit": 20},
            "offers": [
                {"id": 37223, "position": "Pinned Old", "url": "/vacancies/37223-pinned", "published_at": old_iso},
                {"id": 35902, "position": "Fresh Seen", "url": "/vacancies/35902-fresh-seen", "published_at": fresh_iso},
                {"id": 36541, "position": "Fresh New", "url": "/vacancies/36541-fresh-new", "published_at": fresh_iso},
            ],
        }
        api_url = "https://getmatch.ru/api/offers?sa=any&p=1&offset=0&limit=20&pa=1d&sp=java_scala"
        page = _FakePage(api_responses=[_FakeResponse(api_url, payload)])

        applied = {"https://getmatch.ru/vacancies/35902"}
        res = gm.collect_getmatch_page_vacancies(
            page=page,
            search_url="https://getmatch.ru/vacancies/java_scala?p=1&sa=any&pa=1d&sp=java_scala",
            spec="java_scala",
            page_num=1,
            applied_urls=applied,
            max_days=1.0,
            api_wait_timeout_s=0.0,
        )

        self.assertEqual(res["source"], "api")
        self.assertEqual(res["total_on_page"], 3)
        self.assertEqual(res["skipped_old"], 1)
        self.assertEqual(res["in_period_count"], 2)
        self.assertFalse(res["has_more_pages"])
        self.assertEqual(len(res["vacancy_links"]), 1)
        self.assertEqual(res["vacancy_links"][0]["url"], "https://getmatch.ru/vacancies/36541-fresh-new")

    def test_collect_api_empty_offers_stops_immediately(self):
        payload = {"meta": {"total": 0, "offset": 0, "limit": 20}, "offers": []}
        api_url = "https://getmatch.ru/api/offers?sa=any&p=1&offset=0&limit=20&pa=1d&sp=java_scala"
        page = _FakePage(api_responses=[_FakeResponse(api_url, payload)])

        res = gm.collect_getmatch_page_vacancies(
            page=page,
            search_url="https://getmatch.ru/vacancies/java_scala?p=1&sa=any&pa=1d&sp=java_scala",
            spec="java_scala",
            page_num=1,
            applied_urls=set(),
            max_days=1.0,
        )
        self.assertEqual(res["total_on_page"], 0)
        self.assertEqual(res["vacancy_links"], [])
        self.assertFalse(res["has_more_pages"])

    def test_collect_dom_fallback_ignores_non_numeric_links(self):
        dom_links = [
            _FakeLink("/vacancies/", "Все вакансии"),
            _FakeLink("/vacancies/java_scala/__seo?s=breadcrumbs", "java_scala"),
            _FakeLink("/vacancies/analytics", "Аналитика"),
            _FakeLink("/vacancies/35902-java-dev", "Java Developer"),
            _FakeLink("/vacancies/36541-scala-dev", "Scala Developer"),
        ]
        page = _FakePage(api_responses=[], dom_links=dom_links)
        applied = {"https://getmatch.ru/vacancies/35902"}

        res = gm.collect_getmatch_page_vacancies(
            page=page,
            search_url="https://getmatch.ru/vacancies/java_scala?p=1&sa=any&pa=1d&sp=java_scala",
            spec="java_scala",
            page_num=1,
            applied_urls=applied,
            max_days=1.0,
            api_wait_timeout_s=0.0,
        )
        self.assertEqual(res["source"], "dom")
        self.assertEqual(res["total_on_page"], 2)
        self.assertEqual(len(res["vacancy_links"]), 1)
        self.assertEqual(res["vacancy_links"][0]["url"], "https://getmatch.ru/vacancies/36541-scala-dev")


class _MainFlowFakePage(_FakePage):
    def __init__(self, api_responses=None):
        super().__init__(api_responses=api_responses)
        self.visited_urls = []
        self._closed = False

    def is_closed(self):
        return self._closed

    def goto(self, url: str, wait_until: str = "domcontentloaded", **kwargs):
        self.visited_urls.append(url)
        if "/vacancies/" in url:
            super().goto(url, wait_until=wait_until)


class _MainFlowFakeContext:
    def __init__(self, page):
        self._page = page
        self.pages = [page]
        self.closed = False

    def add_cookies(self, cookies):
        pass

    def add_init_script(self, script):
        pass

    def new_page(self):
        return self._page

    def close(self):
        self.closed = True


class _FakeSyncPlaywrightCM:
    def __enter__(self):
        return MagicMock()

    def __exit__(self, exc_type, exc, tb):
        return False


class TestGetMatchMainFlow(unittest.TestCase):
    def test_main_initializes_active_model_before_resolve_getmatch_specs(self):
        orig_data_dir = db.DATA_DIR
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db.set_active_data_dir(tmp_path)
            llm.invalidate_runtime_caches()
            try:
                cfg_path = tmp_path / "config.json"
                qa_path = tmp_path / "qa_answers.json"
                cfg_data = {
                    "model_name": "qwen4-35b-a3b",
                    "lm_studio_url": "http://127.0.0.1:1235/v1",
                    "min_fit_score": 7,
                    "dry_run": False,
                    "search_queries": ["Java", "Kotlin"],
                    "candidate": {"name": "Test Candidate", "title": "Senior Java Developer"},
                    "resume": "Senior Java/Kotlin backend developer.",
                    "cover_letters": {"ru": "Привет"},
                }
                cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")
                qa_path.write_text(json.dumps({"answers": []}, ensure_ascii=False), encoding="utf-8")

                api_url = "https://getmatch.ru/api/offers?sa=any&p=1&offset=0&limit=20&pa=1d&sp=java_scala"
                empty_payload = {"meta": {"total": 0, "offset": 0, "limit": 20}, "offers": []}
                fake_page = _MainFlowFakePage(api_responses=[_FakeResponse(api_url, empty_payload)])
                fake_context = _MainFlowFakeContext(fake_page)

                captured_models = []

                def fake_completion(client, **kwargs):
                    captured_models.append(kwargs.get("model"))
                    msg = types.SimpleNamespace(content='{"specs": ["java_scala"]}', reasoning_content="")
                    choice = types.SimpleNamespace(message=msg, finish_reason="stop")
                    return types.SimpleNamespace(choices=[choice], usage=None)

                fake_streamer = MagicMock()

                with (
                    patch.object(gm, "CONFIG_PATH", str(cfg_path)),
                    patch.object(gm, "QA_PATH", str(qa_path)),
                    patch.object(gm, "GETMATCH_USER_DATA_DIR", str(tmp_path / "gm_profile")),
                    patch.object(gm, "sync_playwright", return_value=_FakeSyncPlaywrightCM()),
                    patch.object(gm, "launch_persistent_context_prefer_system_chrome", return_value=fake_context),
                    patch.object(gm, "Stealth", return_value=MagicMock()),
                    patch.object(gm, "BrowserStreamer", return_value=fake_streamer),
                    patch.object(
                        gm,
                        "check_getmatch_structure",
                        return_value=AuthCheckResult(AuthState.LOGGED_IN, "getmatch", "OK"),
                    ),
                    patch.object(gm, "get_llm_client", return_value=MagicMock()),
                    patch("core.check_llm_status.ensure_llm_ready_or_exit", return_value=True),
                    patch.object(llm, "safe_chat_completion", side_effect=fake_completion),
                    patch.object(sys, "argv", ["getmatch_agent.py", "--period", "1"]),
                ):
                    gm.main()

                self.assertEqual(captured_models, ["qwen4-35b-a3b"])
                self.assertIn(
                    "https://getmatch.ru/vacancies/java_scala?p=1&sa=any&pa=1d&sp=java_scala",
                    fake_page.visited_urls,
                )
                self.assertTrue(fake_context.closed)
            finally:
                db.set_active_data_dir(orig_data_dir)
                llm.invalidate_runtime_caches()


if __name__ == "__main__":
    unittest.main()
