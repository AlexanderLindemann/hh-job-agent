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

import browser_resilience
import browser_streamer
import form_auditor
import universal_agent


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

                # 1. capture_page_screenshot обновляет latest_frame
                png_bytes = browser_streamer.capture_page_screenshot(page, type="png")
                assert png_bytes and len(png_bytes) > 100
                assert streamer.latest_frame is not None
                img1 = _decode_b64_image(streamer.latest_frame)
                assert img1.format == "JPEG"
                px_before = img1.getpixel((100, 100))

                # 2. Изменение DOM во время паузы (как во время вызова LLM) захватывается при resume_screencast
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

                # 3. 3-секундный idle refresh при активном CDP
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
                assert px_after_idle[1] > px_after_idle[0], px_after_idle  # green dominant

                # 4. Взаимодействие refresh_frame из UI принудительно обновляет кадр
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
                assert px_after_ui[2] > px_after_ui[0], px_after_ui  # blue dominant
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
                with patch("universal_agent.load_config", return_value={"lm_studio_url": "http://127.0.0.1:1235/v1"}), \
                     patch("universal_agent.get_llm_client", return_value=dummy_client), \
                     patch("universal_agent.safe_chat_completion", side_effect=fake_react_llm), \
                     patch("form_auditor.safe_chat_completion", side_effect=fake_vision_llm), \
                     patch("form_auditor.audit_step_visually", return_value=(True, [], "OK")), \
                     patch("universal_agent.wait_for_page_hydration"), \
                     patch("universal_agent.is_any_captcha_on_page", return_value=(False, "")), \
                     patch("universal_agent.verify_submission_with_neural_proof", return_value=(True, "Application submitted", "Thank You")), \
                     patch("universal_agent._finalize_playbook_learning"), \
                     patch("db.get_ats_playbook", return_value=None):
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


if __name__ == "__main__":
    test_browser_streamer_idle_refresh_and_resume_capture()
    test_wait_for_visual_settle_waits_for_spinner_and_dom()
    test_delayed_server_response_triggers_vision_recheck()
    print("ALL STREAMER & VISUAL SETTLE TESTS PASSED!")
