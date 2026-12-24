#!/usr/bin/env python3
"""
Локальный E2E-тест (реальная цепочка с локальной нейросетью Qwen4 + Vision):
проверяет заполнение и отправку формы с:
- полем Date of Birth с маской `dd/mm/yy` (2 цифры года), всплывающим jQuery-like
  календарём `#ui-datepicker-div` и строгой валидацией `DD/MM/YY`;
- условно скрытым `input[type="file"]` (`display:none`), который агент не должен трогать;
- асинхронными Select2-списками (`Searching…` -> опции) и мультиселект-чипами (`.select2-selection__choice`);
- реальным Vision Checkpoint (`verify_microbatch_visually`) и нейро-пруфом отправки.

Поднимает локальный HTTP-сервер на 127.0.0.1 (ничего не отправляет во внешнюю сеть).
НЕ включайте две нейронки одновременно (Gemma + Qwen) — не хватит ОЗУ!
"""
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT)
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

print("=" * 72)
print("ЛОКАЛЬНЫЙ E2E-ТЕСТ: форма с датой dd/mm/yy, Select2 (Searching…) и скрытым file-полем")
print("Реальная цепочка: локальный HTTP-сервис + Playwright + Qwen4 (Text + Vision)")
print("=" * 72)


def ensure_single_qwen_loaded() -> str:
    ps = subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=10)
    loaded = [m["modelKey"] for m in json.loads(ps.stdout or "[]") if m.get("type") == "llm"]
    if len(loaded) == 0:
        print("[1] В памяти нет загруженной LLM — загружаем активную модель из config.json...")
        from core.check_llm_status import get_llm_detailed_status
        st = get_llm_detailed_status(auto_fix=True, run_inference=True)
        if not (st.get("ready") or st.get("both_ready") or st.get("ok")):
            print(f"ОСТАНОВЛЕНО: не удалось поднять локальную LLM: {st}")
            sys.exit(1)
        ps = subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=10)
        loaded = [m["modelKey"] for m in json.loads(ps.stdout or "[]") if m.get("type") == "llm"]
    print(f"[1] Загруженные LLM в памяти: {loaded}")
    if len(loaded) != 1:
        print(f"ОСТАНОВЛЕНО: в памяти {len(loaded)} LLM — выгрузите лишние (lms unload <model>).")
        sys.exit(1)
    if "gemma" in loaded[0].lower():
        print("ОСТАНОВЛЕНО: загружена Gemma — тест должен идти на Qwen.")
        sys.exit(1)
    return loaded[0]


FORM_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Apply | Emirates-Style Local ATS</title>
<style>
  body { font-family: -apple-system, sans-serif; max-width: 720px; margin: 24px auto; padding: 0 16px; color: #222; }
  .field { margin-bottom: 16px; position: relative; }
  label { display: block; font-weight: 600; margin-bottom: 4px; }
  input[type="text"], input[type="email"], input[type="tel"], select {
    width: 100%; box-sizing: border-box; padding: 8px 10px; font-size: 14px; border: 1px solid #bbb; border-radius: 4px;
  }
  .alert-error { background: #fee; border: 1px solid #d33; color: #900; padding: 10px 12px; margin-bottom: 16px; display: none; }
  .field-error { color: #c00; font-size: 12px; margin-top: 4px; display: none; }
  .select2-container { display: block; width: 100%; }
  .select2-selection { display: flex; flex-wrap: wrap; align-items: center; min-height: 38px; padding: 4px 8px; border: 1px solid #bbb; border-radius: 4px; background: #fff; cursor: pointer; }
  .select2-selection__rendered { list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 4px; width: 100%; align-items: center; }
  .select2-selection__choice { background: #eef3ff; border: 1px solid #aac; border-radius: 3px; padding: 2px 6px; font-size: 13px; }
  .select2-search__field { border: none !important; outline: none; padding: 4px !important; min-width: 120px; width: auto !important; flex: 1; }
  .select2-dropdown { position: absolute; left: 0; right: 0; top: 100%; background: #fff; border: 1px solid #999; z-index: 99; display: none; max-height: 180px; overflow-y: auto; }
  .select2-results { list-style: none; margin: 0; padding: 0; }
  .select2-results__option { padding: 7px 10px; cursor: pointer; }
  .select2-results__option:hover { background: #f0f5ff; }
  #ui-datepicker-div { display: none; position: absolute; top: 68px; left: 0; width: 250px; background: #fff; border: 1px solid #888; padding: 8px; z-index: 120; box-shadow: 0 4px 12px rgba(0,0,0,.15); }
  #ui-datepicker-div a { display: inline-block; width: 28px; text-align: center; padding: 4px 0; text-decoration: none; color: #333; }
  button[type="submit"] { background: #d71921; color: #fff; border: none; padding: 12px 24px; font-size: 15px; font-weight: 600; border-radius: 4px; cursor: pointer; }
</style>
</head>
<body>
  <h1>Senior Software Engineer - Customer Applications</h1>
  <div id="top-alert" class="alert-error" role="alert"></div>

  <form id="app-form" novalidate>
    <div class="field">
      <label for="title">Title *</label>
      <select id="title" name="title" required>
        <option value="">Select a title</option>
        <option value="Mr.">Mr.</option>
        <option value="Ms.">Ms.</option>
        <option value="Dr.">Dr.</option>
      </select>
    </div>

    <div class="field">
      <label for="fname">First name *</label>
      <input id="fname" name="fname" type="text" value="Aleksandr" required />
    </div>

    <div class="field">
      <label for="lname">Last name *</label>
      <input id="lname" name="lname" type="text" value="Lindemann" required />
    </div>

    <div class="field">
      <label for="email">Email address *</label>
      <input id="email" name="email" type="email" value="a_lindemann@icloud.com" required />
    </div>

    <div class="field">
      <label for="phone">Mobile phone number *</label>
      <input id="phone" name="phone" type="tel" required />
    </div>

    <div class="field">
      <label for="country">Country of Residence *</label>
      <select id="country" name="country" required>
        <option value="">Select an option</option>
        <option value="Vietnam">Vietnam</option>
        <option value="Russian Federation">Russian Federation</option>
        <option value="United Arab Emirates">United Arab Emirates</option>
      </select>
    </div>

    <div class="field">
      <label for="city">City of Residence *</label>
      <select id="city" name="city" required>
        <option value="">Select an option</option>
        <option value="Da Nang">Da Nang</option>
        <option value="Moscow">Moscow</option>
        <option value="Dubai">Dubai</option>
      </select>
    </div>

    <div class="field">
      <label for="dob">Date of Birth *</label>
      <input id="dob" name="dob" type="text" class="DateFormField hasDatepicker" placeholder="dd/mm/yy" required aria-required="true" />
      <div id="dob-error" class="field-error" role="alert"></div>
      <div id="ui-datepicker-div">
        <div>May 1990</div>
        <a href="#">1</a><a href="#">2</a><a href="#">3</a><a href="#">4</a><a href="#">5</a>
        <a href="#">6</a><a href="#">7</a><a href="#">8</a><a href="#">9</a><a href="#">10</a>
      </div>
    </div>

    <div class="field">
      <label id="nat-label">Nationality *</label>
      <span class="select2 select2-container">
        <span class="selection">
          <span id="nat-combo" class="select2-selection select2-selection--multiple" role="combobox" aria-labelledby="nat-label" aria-expanded="false" aria-required="true" required="true">
            <ul id="nat-rendered" class="select2-selection__rendered">
              <li class="select2-search select2-search--inline">
                <input id="nat-search" class="select2-search__field" type="search" role="searchbox" autocomplete="off" placeholder="Select an option" aria-labelledby="nat-label" />
              </li>
            </ul>
          </span>
        </span>
      </span>
      <div id="nat-dd" class="select2-dropdown">
        <ul id="nat-results" class="select2-results" role="listbox"></ul>
      </div>
      <div id="nat-error" class="field-error" role="alert"></div>
    </div>

    <!-- Условно скрытый input[type="file"] (как Emirati Family Book на Emirates) -->
    <div class="fieldSpec FileField isRequired" style="display:none;">
      <label id="1076-label" for="1076">Please upload the document specified. *</label>
      <input type="file" id="1076" name="file_1076" data-required="true" aria-labelledby="1076-label" />
    </div>

    <div class="field">
      <label for="other-vac">Would you like to be contacted for other vacancies? *</label>
      <select id="other-vac" name="other_vac" required>
        <option value="">Select an option</option>
        <option value="Yes">Yes</option>
        <option value="No">No</option>
      </select>
    </div>

    <button id="submit-btn" type="submit">Submit Application</button>
  </form>

  <div id="confirmation" style="display:none; padding:24px; background:#efe; border:1px solid #4a4; border-radius:6px;">
    <h1>Thank you! Your application has been received.</h1>
    <p>We have received your application for Senior Software Engineer - Customer Applications at Emirates.</p>
  </div>

<script>
  const dobEl = document.getElementById('dob');
  const dpEl = document.getElementById('ui-datepicker-div');
  dobEl.addEventListener('focus', () => { dpEl.style.display = 'block'; });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      dpEl.style.display = 'none';
      closeNat();
    }
  });

  const natCombo = document.getElementById('nat-combo');
  const natSearch = document.getElementById('nat-search');
  const natDd = document.getElementById('nat-dd');
  const natUl = document.getElementById('nat-results');
  const natRendered = document.getElementById('nat-rendered');
  const selectedNats = [];

  function openNat() {
    natDd.style.display = 'block';
    natCombo.setAttribute('aria-expanded', 'true');
  }
  function closeNat() {
    natDd.style.display = 'none';
    natCombo.setAttribute('aria-expanded', 'false');
  }
  natCombo.addEventListener('click', () => { openNat(); natSearch.focus(); });
  natSearch.addEventListener('focus', openNat);
  let natTimer = null;
  natSearch.addEventListener('input', () => {
    openNat();
    natUl.innerHTML = '<li role="option" class="select2-results__option">Searching…</li>';
    if (natTimer) clearTimeout(natTimer);
    const q = natSearch.value.trim().toLowerCase();
    natTimer = setTimeout(() => {
      const all = ['Belorussian', 'Russian', 'Vietnamese', 'Emirati', 'German'];
      const filtered = all.filter(x => !q || x.toLowerCase().includes(q));
      natUl.innerHTML = filtered.map(x => `<li role="option" class="select2-results__option">${x}</li>`).join('');
      natUl.querySelectorAll('li').forEach(li => {
        li.addEventListener('click', (ev) => {
          ev.stopPropagation();
          const v = li.textContent.trim();
          if (!selectedNats.includes(v)) {
            selectedNats.push(v);
            const chip = document.createElement('li');
            chip.className = 'select2-selection__choice';
            chip.innerHTML = '<span class="select2-selection__choice__remove">×</span> ' + v;
            natRendered.insertBefore(chip, natRendered.firstChild);
          }
          natSearch.value = '';
        });
      });
    }, 450);
  });

  document.getElementById('app-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errs = [];
    const topAlert = document.getElementById('top-alert');
    const dobErr = document.getElementById('dob-error');
    const natErr = document.getElementById('nat-error');
    dobErr.style.display = 'none';
    natErr.style.display = 'none';

    const payload = {
      title: document.getElementById('title').value.trim(),
      fname: document.getElementById('fname').value.trim(),
      lname: document.getElementById('lname').value.trim(),
      email: document.getElementById('email').value.trim(),
      phone: document.getElementById('phone').value.trim(),
      country: document.getElementById('country').value.trim(),
      city: document.getElementById('city').value.trim(),
      dob: dobEl.value.trim(),
      nationalities: selectedNats.slice(),
      hidden_file_count: (document.getElementById('1076').files || []).length,
      other_vac: document.getElementById('other-vac').value.trim(),
    };

    if (!payload.title) errs.push('Title: This field is required');
    if (!payload.phone) errs.push('Mobile phone number: This field is required');
    if (!payload.country) errs.push('Country of Residence: This field is required');
    if (!payload.city) errs.push('City of Residence: This field is required');
    if (!/^\\d{2}\\/\\d{2}\\/\\d{2}$/.test(payload.dob)) {
      const msg = '(!) The date must have this format: DD/MM/YY';
      dobErr.textContent = msg;
      dobErr.style.display = 'block';
      dobEl.value = '';
      errs.push('Date of Birth: The date must have this format: DD/MM/YY');
    }
    if (payload.nationalities.length === 0) {
      natErr.textContent = 'This field is required';
      natErr.style.display = 'block';
      errs.push('Nationality: This field is required');
    }
    if (!payload.other_vac) errs.push('Other vacancies: This field is required');

    if (errs.length > 0) {
      topAlert.textContent = 'There are some errors, please correct them. ' + errs.join(' | ');
      topAlert.style.display = 'block';
      window.scrollTo({top: 0, behavior: 'auto'});
      return;
    }

    topAlert.style.display = 'none';
    await fetch('/submit', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    document.getElementById('app-form').style.display = 'none';
    document.getElementById('confirmation').style.display = 'block';
    window.scrollTo({top: 0, behavior: 'auto'});
  });
</script>
</body>
</html>
"""


def main():
    ensure_single_qwen_loaded()

    submitted_payloads = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            html = FORM_HTML
            if "mode=recovery" in self.path:
                # Предзаполненная форма после отклонённого Submit с ошибкой формата даты (как на Emirates)
                html = html.replace(
                    '<option value="Mr.">Mr.</option>',
                    '<option value="Mr." selected>Mr.</option>',
                ).replace(
                    '<input id="phone" name="phone" type="tel" required />',
                    '<input id="phone" name="phone" type="tel" value="+84833018523" required />',
                ).replace(
                    '<option value="Vietnam">Vietnam</option>',
                    '<option value="Vietnam" selected>Vietnam</option>',
                ).replace(
                    '<option value="Da Nang">Da Nang</option>',
                    '<option value="Da Nang" selected>Da Nang</option>',
                ).replace(
                    '<option value="No">No</option>',
                    '<option value="No" selected>No</option>',
                ).replace(
                    'id="dob" name="dob" type="text" class="DateFormField hasDatepicker" placeholder="dd/mm/yy" required aria-required="true" />',
                    'id="dob" name="dob" type="text" class="DateFormField hasDatepicker" placeholder="dd/mm/yy" value="11/04/1990" required aria-required="true" />',
                ).replace(
                    '<div id="dob-error" class="field-error" role="alert"></div>',
                    '<div id="dob-error" class="field-error" role="alert" style="display:block;">(!) The date must have this format: DD/MM/YY</div>',
                ).replace(
                    '<div id="top-alert" class="alert-error" role="alert"></div>',
                    '<div id="top-alert" class="alert-error" role="alert" style="display:block;">There are some errors, please correct them. Date of Birth: The date must have this format: DD/MM/YY</div>',
                ).replace(
                    'const selectedNats = [];',
                    "const selectedNats = ['Russian'];",
                ).replace(
                    '<ul id="nat-rendered" class="select2-selection__rendered">',
                    '<ul id="nat-rendered" class="select2-selection__rendered"><li class="select2-selection__choice"><span class="select2-selection__choice__remove">×</span> Russian</li>',
                )
            self.wfile.write(html.encode("utf-8"))

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                submitted_payloads.append(json.loads(raw))
            except Exception:
                submitted_payloads.append({"raw": raw})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    url = f"http://127.0.0.1:{port}/apply"
    print(f"[2] Локальный ATS-сервер запущен: {url}")

    from playwright.sync_api import sync_playwright
    from agents.universal_agent import run_universal_react_agent, load_config

    cfg = load_config()
    cand_cfg = cfg.get("candidate", {})
    pdf_path = cfg.get("cv_files", {}).get("en", os.path.join(PROJECT, "cv", "CV_en.pdf"))
    cover_letter = cfg.get("cover_letters", {}).get("en", "Hello! Please review my resume.")

    started = time.time()
    ok_rec = False
    reason_rec = ""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            ctx = browser.new_context(viewport={"width": 1280, "height": 1000}, locale="en-US")
            page = ctx.new_page()

            print("\n--- СЦЕНАРИЙ 1: Полное заполнение формы с нуля (dd/mm/yy + Select2 + скрытый file) ---")
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            ok, reason = run_universal_react_agent(
                page=page,
                candidate_cfg=cand_cfg,
                cover_letter=cover_letter,
                pdf_path=pdf_path,
                vacancy_title="Senior Software Engineer - Customer Applications",
                company="Emirates",
                max_steps=12,
                dry_run=False,
                lang="en",
                enforce_discovered_vacancy_fit=False,
            )

            print("\n--- СЦЕНАРИЙ 2: Восстановление после ошибки валидации DD/MM/YY (11/04/1990 -> 11/04/90) ---")
            page.goto(f"{url}?mode=recovery", wait_until="domcontentloaded", timeout=15000)
            ok_rec, reason_rec = run_universal_react_agent(
                page=page,
                candidate_cfg=cand_cfg,
                cover_letter=cover_letter,
                pdf_path=pdf_path,
                vacancy_title="Senior Software Engineer - Customer Applications",
                company="Emirates",
                max_steps=6,
                dry_run=False,
                lang="en",
                enforce_discovered_vacancy_fit=False,
            )
            browser.close()
    finally:
        server.shutdown()
        try:
            from core import db
            with db.get_connection() as conn:
                conn.execute("DELETE FROM ats_playbooks WHERE domain = '127.0.0.1'")
                conn.execute("DELETE FROM ats_action_telemetry WHERE domain = '127.0.0.1'")
        except Exception:
            pass

    elapsed = round(time.time() - started, 1)
    print("\n" + "=" * 72)
    print(f"ИТОГ ЛОКАЛЬНОГО E2E-ТЕСТА ({elapsed}с):")
    print(f"  Сценарий 1 (с нуля): ok={ok} | {reason}")
    print(f"  Сценарий 2 (recovery DD/MM/YY): ok={ok_rec} | {reason_rec}")
    print(f"Отправленные payloads ({len(submitted_payloads)}): {json.dumps(submitted_payloads, ensure_ascii=False)}")
    print("=" * 72)

    failures = []
    if not ok:
        failures.append(f"Сценарий 1 не подтвердил отправку: {reason}")
    if not ok_rec:
        failures.append(f"Сценарий 2 (recovery) не подтвердил отправку: {reason_rec}")
    if len(submitted_payloads) < 2:
        failures.append(f"Ожидалось 2 отправки (/submit), получено {len(submitted_payloads)}")
    else:
        for idx_p, pl in enumerate(submitted_payloads[:2], 1):
            if str(pl.get("dob") or "") != "11/04/90":
                failures.append(f"Сценарий {idx_p}: ожидалась дата из Q&A '11/04/90', получено {pl.get('dob')!r}")
            if "Russian" not in (pl.get("nationalities") or []):
                failures.append(f"Сценарий {idx_p}: Nationality не содержит Russian: {pl.get('nationalities')}")
            if int(pl.get("hidden_file_count") or 0) != 0:
                failures.append(f"Сценарий {idx_p}: агент прикрепил файл в скрытое display:none поле")

    if failures:
        print("E2E-ТЕСТ ПРОВАЛЕН:")
        for f in failures:
            print(f"  - {f}")
        sys.exit(1)

    print("E2E-ТЕСТ ПРОЙДЕН УСПЕШНО: дата введена строго в DD/MM/YY, Select2 выбран без застревания, скрытое поле проигнорировано!")


if __name__ == "__main__":
    main()
