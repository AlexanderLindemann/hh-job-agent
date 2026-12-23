

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import base64
import io
import json
import os
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import sync_playwright

from core import browser_resilience
from core import browser_streamer
from ats import form_auditor
from agents import universal_agent


def _make_llm_response(payload):
    content = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, reasoning_content=""))]
    )


def _decode_b64_image(b64_str: str) -> Image.Image:
    raw = base64.b64decode(b64_str)
    return Image.open(io.BytesIO(raw))


def test_browser_streamer_idle_refresh_and_resume_capture():
    """
    Проверяет на реальной странице Playwright + CDP:
    1) capture_page_screenshot синхронизирует свежий viewport JPEG в streamer.latest_frame;
    2) pause_screencast -> изменение DOM -> resume_screencast захватывает актуальный кадр;
    3) при простое >= 3с (needs_idle_refresh / maybe_refresh_if_idle / refresh_frame) кадр обновляется даже при активном CDP.
    """
    html = """
    <html><body style="background:#ffffff; margin:0; padding:40px; font-family:sans-serif;">
      <div id="status" style="width:400px; height:200px; background:#111111; color:#ffffff; font-size:32px; padding:20px;">
        INITIAL STATE
      </div>
    </body></html>
    """
    streamer = browser_streamer.BrowserStreamer(stage_name="TestStage")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 720, "height": 900})
                page.goto("about:blank")
                from urllib.parse import quote
                page.goto("data:text/html," + quote(html))
                streamer.attach(page)
                page.wait_for_timeout(300)

                png_bytes = browser_streamer.capture_page_screenshot(page, type="png")
                assert png_bytes and len(png_bytes) > 100
                assert streamer.latest_frame is not None
                img1 = _decode_b64_image(streamer.latest_frame)
                assert img1.format == "JPEG"
                px_before = img1.getpixel((100, 100))

                streamer.pause_screencast()
                with streamer.lock:
                    streamer._pause_started_at = time.time() - 1.2
                page.evaluate("""() => {
                    const el = document.getElementById('status');
                    el.style.background = '#e11d48';
                    el.textContent = 'UPDATED DURING LLM';
                }""")
                streamer.resume_screencast(capture_if_stale=True)
                img2 = _decode_b64_image(streamer.latest_frame)
                px_after_resume = img2.getpixel((100, 100))
                assert px_after_resume != px_before, (px_before, px_after_resume)

                page.evaluate("""() => {
                    const el = document.getElementById('status');
                    el.style.background = '#16a34a';
                    el.textContent = 'ASYNC SERVER RESPONSE';
                }""")
                with streamer.lock:
                    streamer.last_frame_time = time.time() - 3.5
                    streamer.last_idle_refresh_attempt = 0.0
                assert streamer.needs_idle_refresh(3.0) is True
                refreshed = streamer.maybe_refresh_if_idle(page, idle_sec=3.0)
                assert refreshed is True
                img3 = _decode_b64_image(streamer.latest_frame)
                px_after_idle = img3.getpixel((100, 100))
                assert px_after_idle != px_after_resume, (px_after_resume, px_after_idle)
                assert px_after_idle[1] > px_after_idle[0], px_after_idle

                page.evaluate("""() => {
                    const el = document.getElementById('status');
                    el.style.background = '#2563eb';
                    el.textContent = 'UI REFRESH TRIGGERED';
                }""")
                with streamer.lock:
                    streamer.interaction_queue.append({"type": "refresh_frame"})
                    streamer.last_idle_refresh_attempt = 0.0
                streamer.process_interactions(page)
                img4 = _decode_b64_image(streamer.latest_frame)
                px_after_ui = img4.getpixel((100, 100))
                assert px_after_ui[2] > px_after_ui[0], px_after_ui
            finally:
                browser.close()
    finally:
        streamer.stop()
    print("✓ test_browser_streamer_idle_refresh_and_resume_capture")


def test_wait_for_visual_settle_waits_for_spinner_and_dom():
    """Проверяет, что wait_for_visual_settle дожидается исчезновения спиннера и стабилизации DOM."""
    html = """
    <html><body>
      <div class="spinner" aria-busy="true" style="width:40px; height:40px; background:#000;">Loading...</div>
      <div id="result">Waiting</div>
      <script>
        setTimeout(() => {
          document.querySelector('.spinner').style.display = 'none';
          document.querySelector('.spinner').removeAttribute('aria-busy');
          document.getElementById('result').textContent = 'Server Response Ready';
        }, 700);
      </script>
    </body></html>
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html)
            settled = browser_resilience.wait_for_visual_settle(page, min_quiet_ms=250, max_wait_ms=2500, poll_ms=150)
            assert settled is True
            assert "Server Response Ready" in page.inner_text("#result")
        finally:
            browser.close()
    print("✓ test_wait_for_visual_settle_waits_for_spinner_and_dom")


def test_delayed_server_response_triggers_vision_recheck():
    """
    Проверяет сквозную цепочку:
    1) Поле заполняется через batch_fill, но серверный ответ с визуальным бейджем приходит с задержкой (~1.4с);
    2) Первый Vision-снимок получает статус unconfirmed;
    3) _apply_vision_checkpoint ждёт 3с, замечает изменение скриншота и повторно вызывает Vision;
    4) Второй вызов Vision подтверждает поле, не помечая рабочую стратегию как FAILED.
    """
    html = """
    <html><body>
      <form id="app-form">
        <label for="f1">Full Name*</label><input id="f1" type="text" required />
        <div id="badge" style="display:none; width:300px; height:60px; background:#16a34a; color:#fff; font-size:24px;">
          SAVED ON SERVER
        </div>
        <button id="sub" type="button" onclick="document.getElementById('thanks').style.display='block'; document.getElementById('app-form').style.display='none';">Submit</button>
      </form>
      <div id="thanks" style="display:none;">
        <h1>Thank You</h1>
        <p>Application submitted</p>
      </div>
      <script>
        const f1 = document.getElementById('f1');
        f1.addEventListener('blur', () => {
          setTimeout(() => {
            document.getElementById('badge').style.display = 'block';
          }, 1400);
        });
      </script>
    </body></html>
    """
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(b"%PDF-1.4 test")
        pdf_path = tf.name

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 900, "height": 700})
                page.set_content(html)
                elements, _, _, _ = universal_agent.extract_semantic_state(page)
                f1_id = next(e["id"] for e in elements if "Full Name" in (e.get("label") or ""))
                sub_id = next(e["id"] for e in elements if e.get("text") == "Submit")

                react_calls = []

                def fake_react_llm(client, model, messages, **kwargs):
                    react_calls.append(messages[0]["content"])
                    if len(react_calls) == 1:
                        return _make_llm_response({
                            "thought": "Fill Full Name",
                            "action": "batch_fill",
                            "fields": [{"element_id": f1_id, "value": "Aleksandr Lindemann", "action": "fill"}],
                        })
                    elems_now, _, _, _ = universal_agent.extract_semantic_state(page)
                    sub_now = next(e["id"] for e in elems_now if e.get("text") == "Submit")
                    return _make_llm_response({
                        "thought": "Submit application",
                        "action": "click",
                        "element_id": sub_now,
                        "value": "",
                        "is_advancing": True,
                        "is_final_submit": True,
                    })

                vision_calls = []

                def fake_vision_llm(client, **kwargs):
                    vision_calls.append(kwargs.get("task_name"))
                    if len(vision_calls) == 1:
                        return _make_llm_response({
                            "page_state": "form",
                            "items": [
                                {"element_id": f1_id, "action": "TEXT_FILL", "field": "Full Name*", "status": "unconfirmed", "note": "ожидается ответ"}
                            ],
                        })
                    return _make_llm_response({
                        "page_state": "form",
                        "items": [
                            {"element_id": f1_id, "action": "TEXT_FILL", "field": "Full Name*", "status": "confirmed", "note": "подтверждено"}
                        ],
                    })

                dummy_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: None)))
                with patch("agents.universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("agents.universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("agents.universal_agent.safe_chat_completion", side_effect=fake_react_llm), \
                     patch("ats.form_auditor.safe_chat_completion", side_effect=fake_vision_llm), \
                     patch("ats.form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("agents.universal_agent.wait_for_page_hydration"), \
                     patch("agents.universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("agents.universal_agent.verify_submission_with_neural_proof", return_value=(True, "Application submitted", "Thank You")), \
                     patch("agents.universal_agent._finalize_playbook_learning"), \
                     patch("core.db.get_ats_playbook", return_value=None):
                    ok, reason = universal_agent.run_universal_react_agent(
                        page=page,
                        candidate_cfg={"email": "a@b.c", "name_en": "Aleksandr Lindemann"},
                        cover_letter="Hi",
                        pdf_path=pdf_path,
                        qa_cfg={},
                        vacancy_title="Software Engineer",
                        company="TestCo",
                        max_steps=3,
                        dry_run=False,
                        lang="en",
                    )

                assert ok is True, reason
                assert len(vision_calls) == 2, f"Expected 2 microbatch vision calls (initial + recheck after delayed render), got {vision_calls}"
                assert "[OK] TEXT_FILL 'Full Name*': ПОДТВЕРЖДЕНО" in react_calls[1], react_calls[1]
                assert "[VISION_CONFIRMED:" in react_calls[1], react_calls[1]
                assert "[FAIL]" not in react_calls[1], react_calls[1]
            finally:
                browser.close()
    finally:
        if os.path.exists(pdf_path):
            os.remove(pdf_path)
    print("✓ test_delayed_server_response_triggers_vision_recheck")


def test_navigate_and_verify_http_404_semantic_live_content_check():
    """
    Реальный Playwright + локальный HTTP-сервер + реальная цепочка navigate_and_verify ->
    _check_http_error_page_has_live_content -> core.llm.classify_http_error_page_content
    (мокается только внешний вызов safe_chat_completion):
    1) Ложный HTTP 404 (SSR/SPA отрендерил живую вакансию и форму, кейс people.uzum.com) -> ok=True;
    2) Ложный HTTP 404 со stale <title>404 Not Found</title> -> navigate_and_verify и повторный is_page_loaded дают ok=True;
    3) Настоящий брендированный HTTP 404 (шапка+меню+«страница не найдена»+футер) -> ok=False, 'Страница недоступна (HTTP 404)';
    4) Голый короткий HTTP 404 (<50 симв.) -> ok=False БЕЗ вызова LLM;
    5) Сбой LLM / противоречивый page_type='error_not_found' -> безопасный отказ ok=False без эвристик.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from core import llm

    routes = {
        "/uzum-live-404": (
            404,
            """<!doctype html><html><head><title>Senior Java разработчик | Uzum People</title></head><body>
            <header><nav>Вакансии Команды О нас</nav></header>
            <main>
              <h1>Senior Java разработчик</h1>
              <p>Ташкент • Удалённая работа • От 3 лет. Разработка высоконагруженных финтех-сервисов Uzum Bank на Java, Spring, Kafka и PostgreSQL.</p>
              <button type="button">Откликнуться</button>
              <form id="apply-form">
                <input name="name" placeholder="Имя" />
                <input name="email" placeholder="Email" />
                <input name="phone" placeholder="Телефон" />
                <button type="submit">Отправить отклик</button>
              </form>
            </main></body></html>""",
        ),
        "/spa-stale-title-404": (
            404,
            """<!doctype html><html><head><title>404 Not Found</title></head><body>
            <main>
              <h1>Backend Engineer (Java)</h1>
              <p>Полное описание открытой вакансии с задачами по микросервисам и формой подачи резюме.</p>
              <form><input name="name" /><button type="submit">Apply</button></form>
            </main></body></html>""",
        ),
        "/uzum-real-404": (
            404,
            """<!doctype html><html><head><title>Uzum People</title></head><body>
            <header><nav>Вакансии Команды О нас Новости Стажировки</nav></header>
            <main>
              <h1>К сожалению, страница не найдена</h1>
              <p>404</p>
              <a href="/">Перейти на главную</a>
            </main>
            <footer>© 2026 Uzum. Все права защищены. Пользовательское соглашение.</footer>
            </body></html>""",
        ),
        "/bare-404": (404, "<html><body>404 Not Found</body></html>"),
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = routes.get(self.path, (404, "Not Found"))
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                captured_prompts = []

                def _make_completion(payload):
                    content = json.dumps(payload, ensure_ascii=False)
                    return SimpleNamespace(
                        choices=[SimpleNamespace(
                            message=SimpleNamespace(content=content, reasoning_content=""),
                            finish_reason="stop",
                        )],
                        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=30),
                    )

                dummy_client = SimpleNamespace(base_url="http://127.0.0.1:1235/v1")

                # 1) False HTTP 404 with real vacancy + form -> ok=True
                def fake_live(client, **kwargs):
                    captured_prompts.append(kwargs["messages"][1]["content"])
                    return _make_completion({
                        "has_live_content": True,
                        "page_type": "live_vacancy_or_form",
                        "reason": "Отображена открытая вакансия Senior Java разработчик с формой отклика",
                    })

                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=fake_live):
                    ok, ret_page, reason = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/uzum-live-404",
                        max_attempts=1,
                        timeout_ms=10000,
                        label="тест Uzum",
                    )
                assert ok is True and reason == "ok", (ok, reason)
                assert len(captured_prompts) == 1
                assert "HTTP status: 404" in captured_prompts[0]
                assert "Senior Java разработчик" in captured_prompts[0]
                assert "Forms count: 1" in captured_prompts[0]

                # 2) False HTTP 404 with stale <title>404 Not Found</title> -> both navigate_and_verify & is_page_loaded pass
                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=fake_live):
                    ok2, _, reason2 = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/spa-stale-title-404",
                        max_attempts=1,
                        timeout_ms=10000,
                    )
                assert ok2 is True and reason2 == "ok", (ok2, reason2)
                loaded_ok, loaded_reason = browser_resilience.is_page_loaded(page, min_text_len=0, check_spinners=False)
                assert loaded_ok is True, (loaded_ok, loaded_reason)

                # 3) Real branded HTTP 404 -> ok=False (и ровно 1 вызов LLM, без лишнего JSON Recovery на False)
                real_404_calls = []

                def fake_real_404(client, **kwargs):
                    real_404_calls.append(kwargs["messages"][1]["content"])
                    captured_prompts.append(kwargs["messages"][1]["content"])
                    return _make_completion({
                        "has_live_content": False,
                        "page_type": "error_not_found",
                        "reason": "Отображена страница 404 («страница не найдена»)",
                    })

                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=fake_real_404):
                    ok3, _, reason3 = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/uzum-real-404",
                        max_attempts=1,
                        timeout_ms=10000,
                    )
                assert ok3 is False and "HTTP 404" in reason3, (ok3, reason3)
                assert len(real_404_calls) == 1, f"Expected 1 LLM call for boolean False JSON, got {len(real_404_calls)}"

                # 4) Bare short HTTP 404 (<50 chars) -> ok=False with ZERO LLM calls
                llm_called_for_bare = []

                def fail_if_called(*args, **kwargs):
                    llm_called_for_bare.append(True)
                    raise AssertionError("LLM must not be called for <50 char bare 404")

                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=fail_if_called):
                    ok4, _, reason4 = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/bare-404",
                        max_attempts=1,
                        timeout_ms=10000,
                    )
                assert ok4 is False and "HTTP 404" in reason4, (ok4, reason4)
                assert llm_called_for_bare == []

                # 5a) LLM exception -> safe fallback False (no keyword heuristics)
                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=RuntimeError("LLM offline")):
                    ok5, _, reason5 = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/uzum-live-404",
                        max_attempts=1,
                        timeout_ms=10000,
                    )
                assert ok5 is False and "HTTP 404" in reason5, (ok5, reason5)

                # 5b) Contradictory JSON (has_live_content=true + page_type=error_not_found) -> forced False
                def fake_contradictory(client, **kwargs):
                    return _make_completion({
                        "has_live_content": True,
                        "page_type": "error_not_found",
                        "reason": "Страница не найдена",
                    })

                with patch.object(llm, "get_llm_client", return_value=dummy_client), \
                     patch.object(llm, "safe_chat_completion", side_effect=fake_contradictory):
                    ok6, _, reason6 = browser_resilience.navigate_and_verify(
                        page,
                        f"http://127.0.0.1:{port}/uzum-real-404",
                        max_attempts=1,
                        timeout_ms=10000,
                    )
                assert ok6 is False and "HTTP 404" in reason6, (ok6, reason6)
            finally:
                browser.close()
    finally:
        srv.shutdown()
    print("✓ test_navigate_and_verify_http_404_semantic_live_content_check")


def test_navigate_and_verify_http_403_captcha_retry_once():
    """HTTP 403 с Cloudflare-капчей: navigate_and_verify сначала пробует существующий
    решатель чекбокса (_try_solve_403_captcha, внешняя граница — мокается), и только
    если капча решена, повторяем загрузку один раз. Если не решена — прежний failed."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    calls = {"n": 0}
    LIVE = """<!doctype html><html><head><title>Careers</title></head><body><h1>Open Roles</h1><p>Вакансии компании и форма отклика.</p><form><input name='name' /></form></body></html>"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls["n"] += 1
            status, body = (403, "Just a moment...") if calls["n"] == 1 else (200, LIVE)
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                with patch.object(browser_resilience, "_check_http_error_page_has_live_content", return_value=(False, "нет живого контента")), \
                     patch.object(browser_resilience, "_try_solve_403_captcha", return_value=True) as solve:
                    ok, _, reason = browser_resilience.navigate_and_verify(
                        page, f"http://127.0.0.1:{port}/careers", max_attempts=2, timeout_ms=10000)
                assert solve.call_count == 1, solve.call_count
                assert ok is True and reason == "ok", (ok, reason)
                assert calls["n"] == 2, calls

                calls["n"] = 0
                with patch.object(browser_resilience, "_check_http_error_page_has_live_content", return_value=(False, "нет живого контента")), \
                     patch.object(browser_resilience, "_try_solve_403_captcha", return_value=False) as solve2:
                    ok2, _, reason2 = browser_resilience.navigate_and_verify(
                        page, f"http://127.0.0.1:{port}/careers", max_attempts=2, timeout_ms=10000)
                assert solve2.call_count == 1
                assert ok2 is False and "HTTP 403" in reason2, (ok2, reason2)
            finally:
                browser.close()
    finally:
        srv.shutdown()
    print("✓ test_navigate_and_verify_http_403_captcha_retry_once")


if __name__ == "__main__":
    test_browser_streamer_idle_refresh_and_resume_capture()
    test_wait_for_visual_settle_waits_for_spinner_and_dom()
    test_delayed_server_response_triggers_vision_recheck()
    test_navigate_and_verify_http_404_semantic_live_content_check()
    test_navigate_and_verify_http_403_captcha_retry_once()
    print("ALL STREAMER & VISUAL SETTLE TESTS PASSED!")
