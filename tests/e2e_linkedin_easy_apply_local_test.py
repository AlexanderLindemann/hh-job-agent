#!/usr/bin/env python3
"""
Локальный E2E-тест LinkedIn Easy Apply с РЕАЛЬНОЙ локальной нейросетью Qwen4 (Text + Vision):
поднимает локальный HTTP-сервер с точной копией многошагового модального окна LinkedIn Easy Apply
(включая реальные сбои HireAlpha 'Invalid input' на Expected Salary / Current Salary / Notice period
и FR Consultancy с лимитом '0/20' символов + радио-вопрос и скролл).

НИЧЕГО не отправляет в сеть, НЕ загружает и НЕ переключает модели — использует строго уже
активную Qwen4 в LM Studio (проверка через `lms ps --json`).
"""

import http.server
import json
import os
import subprocess
import sys
import threading
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT)
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

print("=" * 74)
print("ЛОКАЛЬНЫЙ E2E-ТЕСТ: LinkedIn Easy Apply (пакетные ответы + блоки по 3 + Vision)")
print("Реальная цепочка: локальный HTTP-сервер + Playwright + активная Qwen4 (Text + Vision)")
print("=" * 74)


def ensure_single_active_qwen() -> str:
    ps = subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=10)
    loaded = [m["modelKey"] for m in json.loads(ps.stdout or "[]") if m.get("type") == "llm"]
    print(f"[1] Загруженные LLM в памяти: {loaded}")
    if len(loaded) != 1:
        print(f"ОСТАНОВЛЕНО: ожидалась ровно 1 загруженная модель, найдено {len(loaded)}: {loaded}")
        sys.exit(1)
    if "gemma" in loaded[0].lower():
        print("ОСТАНОВЛЕНО: загружена Gemma — тест должен выполняться на активной Qwen.")
        sys.exit(1)
    return loaded[0]


MODAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Senior Integration Engineer | HireAlpha | LinkedIn</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #f3f2ef; color: #191919; }
  .jobs-easy-apply-modal {
    position: fixed; top: 36px; left: 50%; transform: translateX(-50%);
    width: 620px; background: #fff; border-radius: 10px;
    box-shadow: 0 10px 36px rgba(0,0,0,.22); display: flex; flex-direction: column;
    max-height: 580px; overflow: hidden;
  }
  .modal-header { padding: 16px 24px; border-bottom: 1px solid #e0e0e0; font-size: 18px; font-weight: 600; }
  .modal-body { padding: 18px 24px; overflow-y: auto; height: 400px; }
  .modal-footer { padding: 14px 24px; border-top: 1px solid #e0e0e0; display: flex; justify-content: flex-end; gap: 10px; }
  .fb-dash-form-element { margin-bottom: 20px; }
  label { display: block; font-size: 14px; font-weight: 500; margin-bottom: 6px; color: #191919; }
  input[type="text"], input[type="email"], input[type="tel"], select {
    width: 100%; box-sizing: border-box; padding: 9px 11px; font-size: 14px;
    border: 1px solid #777; border-radius: 4px; background: #fff;
  }
  input.is-invalid { border: 2px solid #cc1016 !important; }
  .artdeco-inline-feedback--error { color: #cc1016; font-size: 12px; margin-top: 5px; display: none; font-weight: 500; }
  .artdeco-inline-feedback--error.visible { display: block; }
  .char-counter { font-size: 12px; color: #666; text-align: right; margin-top: 3px; }
  .char-counter.over { color: #cc1016; font-weight: 700; }
  .btn-primary { background: #0a66c2; color: #fff; border: none; padding: 9px 22px; border-radius: 20px; font-weight: 600; font-size: 14px; cursor: pointer; }
  .btn-secondary { background: #fff; color: #0a66c2; border: 1px solid #0a66c2; padding: 9px 20px; border-radius: 20px; font-weight: 600; font-size: 14px; cursor: pointer; }
  .step { display: none; }
  .step.active { display: block; }
  fieldset { border: none; padding: 0; margin: 0; }
  fieldset legend { font-size: 14px; font-weight: 500; margin-bottom: 8px; }
  fieldset label { display: inline-flex; align-items: center; gap: 6px; margin-right: 18px; font-weight: 400; }
  .resume-card { border: 1px solid #0a66c2; border-radius: 8px; padding: 12px; background: #eef6ff; display: flex; align-items: center; gap: 10px; }
  #submitted-banner { display: none; margin: 80px auto; max-width: 520px; background: #fff; padding: 36px; border-radius: 12px; text-align: center; box-shadow: 0 4px 18px rgba(0,0,0,.12); }
  #submitted-banner h2 { color: #057642; margin: 0 0 8px; }
</style>
</head>
<body>
<div id="submitted-banner">
  <h2>Application submitted</h2>
  <p>Your application was sent to HireAlpha.</p>
</div>

<div class="jobs-easy-apply-modal" role="dialog" aria-modal="true" id="ea-modal">
  <div class="modal-header">Apply to HireAlpha</div>
  <div class="modal-body" id="modal-scroller">
    <!-- STEP 1: Contact info -->
    <div class="step active" id="step-1">
      <h3>Contact info</h3>
      <div class="fb-dash-form-element">
        <label for="email">Email address*</label>
        <select id="email" required>
          <option value="a_lindemann@icloud.com" selected>a_lindemann@icloud.com</option>
        </select>
      </div>
      <div class="fb-dash-form-element">
        <label for="country-code">Phone country code*</label>
        <select id="country-code" required>
          <option value="">Select an option</option>
          <option value="Russia (+7)">Russia (+7)</option>
          <option value="Vietnam (+84)" selected>Vietnam (+84)</option>
        </select>
      </div>
      <div class="fb-dash-form-element">
        <label for="phone">Mobile phone number*</label>
        <input id="phone" type="tel" value="833018523" required />
      </div>
    </div>

    <!-- STEP 2: Resume -->
    <div class="step" id="step-2">
      <h3>Resume</h3>
      <div class="resume-card" data-test-document-upload-card="true" aria-checked="true">
        <input type="radio" name="resume_choice" value="CV_en.pdf" checked />
        <div>
          <div class="jobs-document-upload__title">CV_en.pdf</div>
          <small>Last used on 12/28/2026</small>
        </div>
      </div>
    </div>

    <!-- STEP 3: 9 Additional Questions (exact HireAlpha + FR Consultancy failure modes) -->
    <div class="step" id="step-3">
      <h3>Additional Questions</h3>

      <div class="fb-dash-form-element">
        <label for="q1">How many years of work experience do you have in a large core banking transformation?*</label>
        <input id="q1" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q1"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q2">How many years of work experience do you have with Java / Spring Boot?*</label>
        <input id="q2" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q2"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q3">How many years of work experience do you have designing or consuming BIAN-aligned APIs?*</label>
        <input id="q3" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q3"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q4">How many years of work experience do you have with Kafka, microservices, and containers?*</label>
        <input id="q4" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q4"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q5">What is your Current Salary ?*</label>
        <input id="q5" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q5"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q6">What is your Expected Salary?*</label>
        <input id="q6" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q6"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q7">What is your Notice period ?*</label>
        <input id="q7" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q7"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q8">How many years of hands-on experience do you have with AWS cloud services?*</label>
        <input id="q8" type="text" required data-maxchars="20" />
        <div class="char-counter" id="cnt-q8">0/20</div>
        <div class="artdeco-inline-feedback--error" id="err-q8"></div>
      </div>

      <div class="fb-dash-form-element">
        <fieldset id="q9-fs" aria-required="true">
          <legend>Will you now or in the future require sponsorship for employment visa status?*</legend>
          <label><input type="radio" name="visa_q9" value="No" /> No</label>
          <label><input type="radio" name="visa_q9" value="Yes" /> Yes</label>
        </fieldset>
        <div class="artdeco-inline-feedback--error" id="err-q9"></div>
      </div>
    </div>

    <!-- STEP 4: Review -->
    <div class="step" id="step-4">
      <h3>Review your application</h3>
      <p>Be sure to include an updated resume and verify your answers above.</p>
    </div>
  </div>
  <div class="modal-footer">
    <button type="button" class="btn-secondary" id="btn-back" style="display:none;">Back</button>
    <button type="button" class="btn-primary" id="btn-next">Next</button>
    <button type="button" class="btn-primary" id="btn-review" style="display:none;">Review</button>
    <button type="button" class="btn-primary" id="btn-submit" style="display:none;">Submit application</button>
  </div>
</div>

<script>
  let curStep = 1;
  const numericIds = ['q1', 'q2', 'q3', 'q4', 'q5', 'q6', 'q7'];

  function validateNumeric(el) {
    const err = document.getElementById('err-' + el.id);
    const v = (el.value || '').trim();
    if (!v || !/^\\d+(\\.\\d+)?$/.test(v)) {
      el.classList.add('is-invalid');
      el.setAttribute('aria-invalid', 'true');
      err.textContent = 'Invalid input';
      err.classList.add('visible');
      return false;
    }
    el.classList.remove('is-invalid');
    el.removeAttribute('aria-invalid');
    err.textContent = '';
    err.classList.remove('visible');
    return true;
  }

  numericIds.forEach(id => {
    const el = document.getElementById(id);
    el.addEventListener('blur', () => validateNumeric(el));
    el.addEventListener('change', () => validateNumeric(el));
  });

  const q8 = document.getElementById('q8');
  const cnt8 = document.getElementById('cnt-q8');
  const err8 = document.getElementById('err-q8');
  function validateQ8() {
    const len = (q8.value || '').length;
    cnt8.textContent = len + '/20';
    if (len === 0 || len > 20) {
      cnt8.classList.toggle('over', len > 20);
      q8.classList.add('is-invalid');
      q8.setAttribute('aria-invalid', 'true');
      err8.textContent = len > 20 ? 'Must be 20 characters or fewer' : 'This field is required';
      err8.classList.add('visible');
      return false;
    }
    cnt8.classList.remove('over');
    q8.classList.remove('is-invalid');
    q8.removeAttribute('aria-invalid');
    err8.textContent = '';
    err8.classList.remove('visible');
    return true;
  }
  q8.addEventListener('input', validateQ8);
  q8.addEventListener('blur', validateQ8);

  function showStep(n) {
    curStep = n;
    for (let i = 1; i <= 4; i++) {
      document.getElementById('step-' + i).classList.toggle('active', i === n);
    }
    document.getElementById('modal-scroller').scrollTop = 0;
    document.getElementById('btn-back').style.display = n > 1 ? 'inline-block' : 'none';
    document.getElementById('btn-next').style.display = (n === 1 || n === 2) ? 'inline-block' : 'none';
    document.getElementById('btn-review').style.display = (n === 3) ? 'inline-block' : 'none';
    document.getElementById('btn-submit').style.display = (n === 4) ? 'inline-block' : 'none';
  }

  document.getElementById('btn-next').addEventListener('click', () => {
    showStep(curStep + 1);
  });

  document.getElementById('btn-review').addEventListener('click', () => {
    let ok = true;
    numericIds.forEach(id => { if (!validateNumeric(document.getElementById(id))) ok = false; });
    if (!validateQ8()) ok = false;
    const checkedVisa = document.querySelector('input[name="visa_q9"]:checked');
    const err9 = document.getElementById('err-q9');
    if (!checkedVisa) {
      err9.textContent = 'Please select an option';
      err9.classList.add('visible');
      ok = false;
    } else {
      err9.textContent = '';
      err9.classList.remove('visible');
    }
    if (ok) showStep(4);
  });

  document.getElementById('btn-submit').addEventListener('click', () => {
    document.getElementById('ea-modal').style.display = 'none';
    document.getElementById('submitted-banner').style.display = 'block';
  });
</script>
</body>
</html>
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(MODAL_HTML.encode("utf-8"))

    def log_message(self, format, *args):
        return


def main():
    active_model = ensure_single_active_qwen()

    with open("config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    with open("qa_answers.json", "r", encoding="utf-8") as f:
        qa_cfg = json.load(f)

    from core.llm import get_llm_client
    from agents.linkedin_agent import handle_linkedin_easy_apply
    from playwright.sync_api import sync_playwright

    llm_client = get_llm_client(cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1"))

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}/jobs/view/4505565054/"
    print(f"[2] Локальный тестовый сервер запущен: {url}")

    t0 = time.time()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.goto(url, wait_until="domcontentloaded")
                ok, reason, step_logs = handle_linkedin_easy_apply(
                    page=page,
                    candidate_cfg=cfg,
                    qa_cfg=qa_cfg,
                    llm_client=llm_client,
                    model_name=active_model,
                    resume_text=cfg.get("resume", ""),
                    vacancy_title="Senior Integration Engineer",
                    company="HireAlpha",
                    lang="en",
                )
                vals = page.evaluate("""() => ({
                    q1: document.getElementById('q1').value,
                    q2: document.getElementById('q2').value,
                    q3: document.getElementById('q3').value,
                    q4: document.getElementById('q4').value,
                    q5: document.getElementById('q5').value,
                    q6: document.getElementById('q6').value,
                    q7: document.getElementById('q7').value,
                    q8: document.getElementById('q8').value,
                    q9: document.querySelector('input[name="visa_q9"]:checked')?.value || '',
                    submitted: document.getElementById('submitted-banner').style.display
                })""")
                elapsed = time.time() - t0
                print("\n" + "=" * 74)
                print(f"ИТОГ E2E ({elapsed:.1f}с): ok={ok} | reason={reason}")
                print(f"Введённые значения: {json.dumps(vals, ensure_ascii=False)}")
                print("=" * 74)
                assert ok, f"E2E провален: {reason}"
                assert vals["submitted"] == "block", f"Форма не отправлена: {vals}"
                assert len(vals["q8"]) <= 20 and len(vals["q8"]) > 0, f"Лимит 20 символов нарушен: {vals['q8']!r}"
                assert vals["q9"] == "Yes", f"Неверный выбор visa sponsorship: {vals['q9']!r}"
                print("E2E-ТЕСТ УСПЕШНО ПРОЙДЕН!")
            finally:
                browser.close()
    finally:
        srv.shutdown()


if __name__ == "__main__":
    main()
