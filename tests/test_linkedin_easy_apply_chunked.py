#!/usr/bin/env python3
"""
Интеграционные тесты пакетного заполнения и визуальной верификации LinkedIn Easy Apply
(ats/form_auditor.py + ats/ats_action_skills.py + agents/linkedin_agent.py).

Проверяет сквозную цепочку:
- реальный Chromium Playwright + реалистичный скроллируемый Easy Apply modal;
- реальный extract_modal_fields_state (сортировка сверху вниз, data-agent-id, max_length из
  HTML-атрибута и структурного счетчика '0/20', combobox, живые ошибки валидации);
- пакетные ответы в локальную LLM по 5 вопросов с общим KV-кэшируемым system-промптом;
- поблочную вставку по 3 поля через ats/ats_action_skills.py, внутренний скролл модала,
  Vision Checkpoint (verify_microbatch_visually) на каждый блок и точечный ремонт при
  'Invalid input' / переполнении длины;
- защиту от ложного автовыбора первого скринингового radio как резюме;
- восстановление при ошибках валидации, появляющихся только после клика 'Next'.

Мокается только внешняя граница LLM/Vision (safe_chat_completion).
"""

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

from playwright.sync_api import sync_playwright

from ats import form_auditor
from agents import linkedin_agent


def _make_llm_resp(payload: dict):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))]
    )


EASY_APPLY_MODAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>LinkedIn Easy Apply Test</title>
<style>
  body { font-family: -apple-system, sans-serif; margin: 0; background: #f3f2ef; }
  .jobs-easy-apply-modal {
    position: fixed; top: 40px; left: 50%; transform: translateX(-50%);
    width: 580px; background: #fff; border-radius: 10px;
    box-shadow: 0 8px 32px rgba(0,0,0,.22); display: flex; flex-direction: column;
    max-height: 520px; overflow: hidden;
  }
  .modal-header { padding: 14px 20px; border-bottom: 1px solid #ddd; font-weight: 700; }
  .modal-body { padding: 16px 20px; overflow-y: auto; height: 340px; }
  .modal-footer { padding: 12px 20px; border-top: 1px solid #ddd; display: flex; justify-content: flex-end; gap: 10px; }
  .fb-dash-form-element { margin-bottom: 18px; }
  label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 5px; color: #222; }
  input[type="text"], select, textarea {
    width: 100%; box-sizing: border-box; padding: 8px 10px; font-size: 14px;
    border: 1px solid #888; border-radius: 4px;
  }
  input.is-invalid { border: 2px solid #cc1016 !important; }
  .artdeco-inline-feedback--error { color: #cc1016; font-size: 12px; margin-top: 4px; display: none; }
  .artdeco-inline-feedback--error.visible { display: block; }
  .char-counter { font-size: 11px; color: #666; text-align: right; margin-top: 2px; }
  .char-counter.over { color: #cc1016; font-weight: 700; }
  .btn-primary { background: #0a66c2; color: #fff; border: none; padding: 8px 18px; border-radius: 18px; font-weight: 600; cursor: pointer; }
  .btn-secondary { background: #fff; color: #0a66c2; border: 1px solid #0a66c2; padding: 8px 18px; border-radius: 18px; font-weight: 600; cursor: pointer; }
  .step { display: none; }
  .step.active { display: block; }
  fieldset { border: none; padding: 0; margin: 0; }
  fieldset label { display: inline-flex; align-items: center; gap: 6px; margin-right: 16px; font-weight: 400; }
  #submitted-banner { display: none; padding: 40px; text-align: center; font-size: 20px; color: #057642; font-weight: 700; }
</style>
</head>
<body>
<div id="submitted-banner">Application submitted! Your application was sent to HireAlpha.</div>

<div class="jobs-easy-apply-modal" role="dialog" aria-modal="true" id="ea-modal">
  <div class="modal-header">Apply to HireAlpha — Senior Integration Engineer</div>
  <div class="modal-body" id="modal-scroller">
    <!-- STEP 1: 9 screening fields reproducing HireAlpha + FR Consultancy failures -->
    <div class="step active" id="step-1">
      <div class="fb-dash-form-element">
        <label for="q1">How many years of work experience do you have in Core Banking?*</label>
        <input id="q1" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q1"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q2">How many years of work experience do you have with Java / Spring Boot?*</label>
        <input id="q2" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q2"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q3">How many years of work experience do you have with BIAN APIs?*</label>
        <input id="q3" type="text" required data-numeric="1" />
        <div class="artdeco-inline-feedback--error" id="err-q3"></div>
      </div>

      <div class="fb-dash-form-element">
        <label for="q4">How many years of work experience do you have with Kafka &amp; Docker?*</label>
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
          <legend>Do you require visa sponsorship to work in the EU?*</legend>
          <label><input type="radio" name="visa_q9" value="No" /> No</label>
          <label><input type="radio" name="visa_q9" value="Yes" /> Yes</label>
        </fieldset>
        <div class="artdeco-inline-feedback--error" id="err-q9"></div>
      </div>
    </div>

    <!-- STEP 2: Review -->
    <div class="step" id="step-2">
      <h3>Review your application</h3>
      <p>All answers are complete and ready to submit.</p>
    </div>
  </div>
  <div class="modal-footer">
    <button type="button" class="btn-secondary" id="btn-back" style="display:none;">Back</button>
    <button type="button" class="btn-primary" id="btn-next">Review</button>
    <button type="button" class="btn-primary" id="btn-submit" style="display:none;">Submit application</button>
  </div>
</div>

<script>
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

  document.getElementById('btn-next').addEventListener('click', () => {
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
    if (!ok) return;
    document.getElementById('step-1').classList.remove('active');
    document.getElementById('step-2').classList.add('active');
    document.getElementById('btn-next').style.display = 'none';
    document.getElementById('btn-back').style.display = 'inline-block';
    document.getElementById('btn-submit').style.display = 'inline-block';
  });

  document.getElementById('btn-submit').addEventListener('click', () => {
    document.getElementById('ea-modal').style.display = 'none';
    document.getElementById('submitted-banner').style.display = 'block';
  });
</script>
</body>
</html>
"""


POST_NEXT_ERROR_HTML = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Post-Next Validation Test</title>
<style>
  .jobs-easy-apply-modal { position: fixed; top: 40px; left: 40px; width: 520px; background: #fff; padding: 20px; border: 1px solid #ccc; }
  .artdeco-inline-feedback--error { color: #cc1016; display: none; }
  .artdeco-inline-feedback--error.visible { display: block; }
  .step { display: none; }
  .step.active { display: block; }
  #submitted-banner { display: none; font-size: 20px; color: green; }
</style>
</head>
<body>
<div id="submitted-banner">Application submitted</div>
<div class="jobs-easy-apply-modal" role="dialog" id="ea-modal">
  <div class="step active" id="step-1">
    <div class="fb-dash-form-element">
      <label for="sal">Expected monthly salary (numbers only)*</label>
      <input id="sal" type="text" required />
      <div class="artdeco-inline-feedback--error" id="err-sal"></div>
    </div>
  </div>
  <div class="modal-footer">
    <button type="button" id="btn-submit">Submit application</button>
  </div>
</div>
<script>
  document.getElementById('btn-submit').addEventListener('click', () => {
    const el = document.getElementById('sal');
    const err = document.getElementById('err-sal');
    // Валидация срабатывает ТОЛЬКО на клике кнопки (имитация серверной валидации LinkedIn)
    if (!/^\\d+$/.test((el.value || '').trim())) {
      el.setAttribute('aria-invalid', 'true');
      err.textContent = 'Enter a whole number larger than 0';
      err.classList.add('visible');
      return;
    }
    el.removeAttribute('aria-invalid');
    err.classList.remove('visible');
    document.getElementById('ea-modal').style.display = 'none';
    document.getElementById('submitted-banner').style.display = 'block';
  });
</script>
</body>
</html>
"""


class TestLinkedInEasyApplyChunked(unittest.TestCase):
    def setUp(self):
        self.cand_cfg = {
            "candidate": {
                "name": "Aleksandr Lindemann",
                "email": "a_lindemann@icloud.com",
                "phone_en": "+84 833 018 523",
                "phone_vn_digits": "833018523",
                "phone_vn_country_code": "Vietnam (+84)",
                "visa_sponsorship_required": True,
            }
        }
        self.qa_cfg = {"answers": []}
        self.resume_text = "Senior Java Backend Developer with 6 years experience in Spring Boot, Kafka, Docker, AWS."

    def test_extract_constraints_top_to_bottom_and_counter_limit(self):
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(EASY_APPLY_MODAL_HTML)
                modal = page.query_selector("#ea-modal")

                fields = form_auditor.extract_modal_fields_state(page, modal)
                self.assertEqual(len(fields), 9)

                # Порядок строго сверху вниз: q1..q8, затем fieldset q9
                ys = [f["y_offset"] for f in fields]
                self.assertEqual(ys, sorted(ys), f"Поля не отсортированы сверху вниз: {ys}")
                self.assertEqual(fields[7]["id"], "q8")
                # Структурный счетчик '0/20' корректно распарсил max_length=20
                self.assertEqual(fields[7]["max_length"], 20)
                # У радиогруппы q9 есть option_agent_ids для каждой опции
                self.assertEqual(fields[8]["kind"], "radio")
                self.assertEqual(len(fields[8]["option_agent_ids"]), 2)
                self.assertFalse(fields[8]["is_resume_group"])

                # Проверяем разбивку на пачки ответов (5 + 4) и визуальные блоки (<=3)
                ans_batches = form_auditor.chunk_fields_for_answering(fields, batch_size=5)
                self.assertEqual([len(b) for b in ans_batches], [5, 4])

                fill_chunks = form_auditor.chunk_fields_for_viewport_filling(fields, max_chunk_size=3, max_vertical_span=300)
                self.assertGreaterEqual(len(fill_chunks), 3)
                self.assertTrue(all(len(c) <= 3 for c in fill_chunks))
            finally:
                b.close()

    def test_end_to_end_chunked_fill_vision_and_self_healing_repair(self):
        """
        Сквозной тест handle_linkedin_easy_apply на 9-польной скроллируемой форме:
        - Первичные ответы специально дают текстовые 'Prefer not to disclose', '2200 USD net',
          '1-2 weeks' и 175-символьную строку для поля с лимитом '0/20';
        - Проактивная проверка max_length укорачивает 175-символьный ответ ДО ввода;
        - Блок 2 и Блок 3 ловят живой 'Invalid input' + Vision unconfirmed и чинятся точечным ремонтом;
        - Радиокнопка 'Yes' (visa sponsorship) выбирается осознанно (а не автокликом первой 'No' как резюме);
        - Переход Review -> Submit -> Application submitted успешен.
        """
        call_log = {"semantic_batches": [], "repairs": [], "vision_checks": [], "system_prompts": set()}

        def fake_llm(client, model, messages, **kwargs):
            task = kwargs.get("task_name", "")
            sys_msg = messages[0]["content"] if messages and messages[0].get("role") == "system" else ""
            user_msg = messages[-1]["content"] if messages else ""

            if task == "form_semantic_audit":
                call_log["system_prompts"].add(sys_msg)
                call_log["semantic_batches"].append(user_msg)
                if "Field #0" in user_msg:
                    # Batch 1: fields 0..4 (field 4 intentionally gets non-numeric text to trigger repair!)
                    return _make_llm_resp({
                        "all_valid": False,
                        "corrections": [
                            {"field_index": 0, "question": "Core Banking", "correct_value": "0", "reason": "No experience", "is_new_qa_fact": False},
                            {"field_index": 1, "question": "Java", "correct_value": "6", "reason": "6 yrs", "is_new_qa_fact": False},
                            {"field_index": 2, "question": "BIAN", "correct_value": "0", "reason": "No experience", "is_new_qa_fact": False},
                            {"field_index": 3, "question": "Kafka", "correct_value": "3", "reason": "3 yrs", "is_new_qa_fact": False},
                            {"field_index": 4, "question": "Current Salary", "correct_value": "Prefer not to disclose", "reason": "Text first", "is_new_qa_fact": False},
                        ],
                        "audit_summary": "Batch 1 planned",
                    })
                else:
                    # Batch 2: fields 5..8 (5 & 6 get text that fails numeric validation, 7 overflows 20 chars!)
                    return _make_llm_resp({
                        "all_valid": False,
                        "corrections": [
                            {"field_index": 5, "question": "Expected Salary", "correct_value": "2200 USD net per month", "reason": "From QA", "is_new_qa_fact": False},
                            {"field_index": 6, "question": "Notice period", "correct_value": "1-2 weeks", "reason": "From QA", "is_new_qa_fact": False},
                            {"field_index": 7, "question": "AWS", "correct_value": "I have over three years of extensive hands-on production experience building and operating cloud microservices on AWS ECS, EKS, RDS, S3, and Lambda across multiple fintech systems.", "reason": "Too verbose", "is_new_qa_fact": False},
                            {"field_index": 8, "question": "visa sponsorship", "correct_value": "Yes", "reason": "Requires sponsorship", "is_new_qa_fact": False},
                        ],
                        "audit_summary": "Batch 2 planned",
                    })

            if task == "form_chunk_repair":
                call_log["system_prompts"].add(sys_msg)
                call_log["repairs"].append(user_msg)
                repairs = []
                if "Field #4" in user_msg:
                    repairs.append({"field_index": 4, "correct_value": "2000", "reason": "Pure numeric required"})
                if "Field #5" in user_msg:
                    repairs.append({"field_index": 5, "correct_value": "2200", "reason": "Pure numeric required"})
                if "Field #6" in user_msg:
                    repairs.append({"field_index": 6, "correct_value": "14", "reason": "Numeric days required"})
                if "Field #7" in user_msg:
                    repairs.append({"field_index": 7, "correct_value": "3", "reason": "Shortened under 20 chars"})
                return _make_llm_resp({"repairs": repairs})

            if task == "microbatch_vision_check":
                # Извлекаем compact_actions из user_content
                txt_part = user_msg[0]["text"] if isinstance(user_msg, list) else str(user_msg)
                call_log["vision_checks"].append(txt_part)
                # Симулируем честный Vision: если dom_status == FAILED_RETRYABLE -> unconfirmed, иначе confirmed
                start = txt_part.find("[")
                end = txt_part.find("]\n", start)
                actions = json.loads(txt_part[start:end + 1]) if start >= 0 and end > start else []
                items = []
                for a in actions:
                    is_fail = str(a.get("dom_status") or "").upper() == "FAILED_RETRYABLE"
                    items.append({
                        "element_id": a.get("element_id"),
                        "action": a.get("action"),
                        "field": a.get("field"),
                        "status": "unconfirmed" if is_fail else "confirmed",
                        "note": "Красная рамка Invalid input" if is_fail else "Заполнено верно",
                        "visible_options": [],
                    })
                return _make_llm_resp({
                    "page_state": "form",
                    "items": items,
                    "form_scan": {"unfilled_fields": [], "visible_buttons": ["Review"], "observations": []},
                })

            if task == "form_visual_audit":
                return _make_llm_resp({
                    "is_visually_ready": True,
                    "has_visual_errors": False,
                    "error_descriptions": [],
                    "summary": "Экран Review чист",
                })

            if task == "select_modal_button":
                if "Submit application" in user_msg:
                    return _make_llm_resp({"button_index": 1, "action_type": "submit", "reason": "Final submit"})
                return _make_llm_resp({"button_index": 0, "action_type": "review", "reason": "Advance to review"})

            return _make_llm_resp({})

        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(EASY_APPLY_MODAL_HTML)

                with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.linkedin_agent.load_json", return_value={"vision_model": "mock-qwen4-vl"}), \
                     patch("core.db.get_preferred_strategies_for_domain", return_value=[]), \
                     patch("core.db.record_action_strategy_outcome"):
                    ok, msg, logs = linkedin_agent.handle_linkedin_easy_apply(
                        page=page,
                        candidate_cfg=self.cand_cfg,
                        qa_cfg=self.qa_cfg,
                        llm_client=SimpleNamespace(chat=True),
                        model_name="mock-qwen4",
                        resume_text=self.resume_text,
                        vacancy_title="Senior Integration Engineer",
                        company="HireAlpha",
                        lang="en",
                    )

                self.assertTrue(ok, f"Easy Apply должен завершиться успешно, получили: {msg} | {logs}")
                # 2 пачки ответов (5 + 4) с ОДНИМ и тем же KV-кэшируемым system prompt
                self.assertEqual(len(call_log["semantic_batches"]), 2)
                self.assertEqual(len(call_log["system_prompts"]), 1, "System prompt должен быть идентичен для KV-кэша!")
                # Был проактивный ремонт поля #7 (max_length=20) + точечный ремонт Invalid input для #4, #5, #6
                self.assertGreaterEqual(len(call_log["repairs"]), 2)
                # Vision Checkpoint запускался многократно (по блокам + после ремонтов)
                self.assertGreaterEqual(len(call_log["vision_checks"]), 4)
                # Итоговые значения в DOM: все исправлены, радио выбрано 'Yes' (не ложное 'No'!)
                final_vals = page.evaluate("""() => ({
                    q1: document.getElementById('q1').value,
                    q5: document.getElementById('q5').value,
                    q6: document.getElementById('q6').value,
                    q7: document.getElementById('q7').value,
                    q8: document.getElementById('q8').value,
                    q9: document.querySelector('input[name="visa_q9"]:checked')?.value || '',
                    submitted: document.getElementById('submitted-banner').style.display
                })""")
                self.assertEqual(final_vals["q5"], "2000")
                self.assertEqual(final_vals["q6"], "2200")
                self.assertEqual(final_vals["q7"], "14")
                self.assertEqual(final_vals["q8"], "3")
                self.assertEqual(final_vals["q9"], "Yes")
                self.assertEqual(final_vals["submitted"], "block")
            finally:
                b.close()

    def test_post_next_validation_error_triggers_targeted_repair(self):
        """Если валидация LinkedIn срабатывает только при клике Next/Review, агент не падает, а чинит ошибочное поле."""
        repair_calls = []

        def fake_llm(client, model, messages, **kwargs):
            task = kwargs.get("task_name", "")
            user_msg = messages[-1]["content"] if messages else ""
            if task == "form_semantic_audit":
                if "Enter a whole number" in user_msg:
                    repair_calls.append(user_msg)
                    return _make_llm_resp({
                        "all_valid": False,
                        "corrections": [{"field_index": 0, "question": "salary", "correct_value": "2200", "reason": "Numeric only", "is_new_qa_fact": False}],
                        "audit_summary": "Fixed",
                    })
                return _make_llm_resp({
                    "all_valid": False,
                    "corrections": [{"field_index": 0, "question": "salary", "correct_value": "2200 USD", "reason": "Initial", "is_new_qa_fact": False}],
                    "audit_summary": "Initial",
                })
            if task == "microbatch_vision_check":
                txt_part = user_msg[0]["text"] if isinstance(user_msg, list) else str(user_msg)
                start = txt_part.find("[")
                end = txt_part.find("]\n", start)
                actions = json.loads(txt_part[start:end + 1]) if start >= 0 and end > start else []
                return _make_llm_resp({
                    "page_state": "form",
                    "items": [{"element_id": a.get("element_id"), "action": a.get("action"), "field": a.get("field"), "status": "confirmed", "note": "OK"} for a in actions],
                    "form_scan": {"unfilled_fields": [], "visible_buttons": ["Next"], "observations": []},
                })
            if task == "select_modal_button":
                return _make_llm_resp({"button_index": 0, "action_type": "next", "reason": "Advance"})
            return _make_llm_resp({})

        # Делаем кнопку 'Next' на step-1, которая переводит на step-2 только при чисто числовом значении
        html_two_step = POST_NEXT_ERROR_HTML.replace(
            'id="btn-submit">Submit application</button>',
            'id="btn-next">Next</button><button type="button" id="btn-submit" style="display:none;">Submit application</button>'
        ).replace(
            "document.getElementById('btn-submit').addEventListener('click', () => {",
            "document.getElementById('btn-next').addEventListener('click', () => {"
        )

        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(html_two_step)
                with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.linkedin_agent.load_json", return_value={"vision_model": "mock-qwen4-vl"}), \
                     patch("core.db.get_preferred_strategies_for_domain", return_value=[]), \
                     patch("core.db.record_action_strategy_outcome"):
                    ok, msg, _ = linkedin_agent.handle_linkedin_easy_apply(
                        page=page,
                        candidate_cfg=self.cand_cfg,
                        qa_cfg=self.qa_cfg,
                        llm_client=SimpleNamespace(chat=True),
                        model_name="mock-qwen4",
                        resume_text=self.resume_text,
                        vacancy_title="Senior Java Engineer",
                        company="Acme",
                        lang="en",
                    )
                self.assertTrue(ok, f"Должен восстановиться после ошибки при клике Next: {msg}")
                self.assertEqual(len(repair_calls), 1)
                self.assertEqual(page.evaluate("() => document.getElementById('sal').value"), "2200")
            finally:
                b.close()

    def test_sdui_react_remounting_radio_buttons_both_blocks_confirmed(self):
        """
        Регрессия LinkedIn SDUI (Forte Group Step 3):
        Скрытый 0x0 opacity:0 pointer-events:none <input type='radio'> с пустым <label for=...>
        и текстом опции в соседнем <p>Yes</p>/<p>No</p>, который при клике размонтируется React'ом
        и заменяется новым <input id='_r_remount_N_' checked> БЕЗ data-agent-id.
        Проверяем оба блока (4 поля: input, select, radio #1 в блоке 1/2, radio #2 в блоке 2/2):
        - execute_toggle_check восстанавливает data-agent-id и возвращает DONE (не None);
        - read_modal_chunk_validation_state возвращает реальный текст опции ('Yes' / 'No');
        - neural_repair_chunk_fields НЕ вызывается и не переворачивает Yes -> No;
        - блок 2/2 ('Are you located in European Union?*') тоже успешно заполняется.
        """
        sdui_html = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>LinkedIn SDUI Radio Remount</title>
<style>
  .jobs-easy-apply-modal { position: fixed; top: 20px; left: 50%; transform: translateX(-50%); width: 560px; background: #fff; border: 1px solid #ccc; }
  .modal-body { padding: 16px; overflow-y: auto; height: 320px; }
  .fb-dash-form-element { margin-bottom: 18px; }
  .sdui-radio-input { display: block; width: 0; height: 0; opacity: 0; pointer-events: none; margin: 0; padding: 0; }
  .sdui-radio-label { display: inline-block; width: 18px; height: 18px; border: 2px solid #666; border-radius: 50%; cursor: pointer; vertical-align: middle; }
  .sdui-opt-row { display: flex; align-items: center; gap: 8px; margin: 6px 0; }
  .step { display: none; }
  .step.active { display: block; }
  #submitted-banner { display: none; font-size: 20px; color: green; }
</style>
</head>
<body>
<div id="submitted-banner">Application submitted!</div>
<div class="jobs-easy-apply-modal" role="dialog" aria-modal="true" id="ea-modal">
  <div class="modal-body">
    <div class="step active" id="step-1">
      <div class="fb-dash-form-element">
        <label for="java-yrs">How many years of work experience do you have with Java?</label>
        <input id="java-yrs" type="text" value="5" />
      </div>
      <div class="fb-dash-form-element">
        <label for="eng-lvl">What is your level of proficiency in English?*</label>
        <select id="eng-lvl" required>
          <option value="Conversational" selected>Conversational</option>
          <option value="Professional">Professional</option>
        </select>
      </div>
      <div class="fb-dash-form-element">
        <label>Do you have work experience with coding agents (e.g., Claude Code, Cursor)? *</label>
        <fieldset role="radiogroup" id="fs-agents">
          <div class="sdui-opt-row">
            <div class="sdui-box"><input id="_r_2u_" class="sdui-radio-input" type="radio" name="radio-group-_r_2s_" /><label class="sdui-radio-label" for="_r_2u_"></label></div>
            <div><p>Yes</p></div>
          </div>
          <div class="sdui-opt-row">
            <div class="sdui-box"><input id="_r_30_" class="sdui-radio-input" type="radio" name="radio-group-_r_2s_" /><label class="sdui-radio-label" for="_r_30_"></label></div>
            <div><p>No</p></div>
          </div>
        </fieldset>
      </div>
      <div class="fb-dash-form-element">
        <label>Are you located in European Union?*</label>
        <fieldset role="radiogroup" id="fs-eu">
          <div class="sdui-opt-row">
            <div class="sdui-box"><input id="_r_32_" class="sdui-radio-input" type="radio" name="radio-group-_r_31_" /><label class="sdui-radio-label" for="_r_32_"></label></div>
            <div><p>Yes</p></div>
          </div>
          <div class="sdui-opt-row">
            <div class="sdui-box"><input id="_r_34_" class="sdui-radio-input" type="radio" name="radio-group-_r_31_" /><label class="sdui-radio-label" for="_r_34_"></label></div>
            <div><p>No</p></div>
          </div>
        </fieldset>
      </div>
    </div>
  </div>
  <div class="modal-footer">
    <button type="button" id="btn-submit">Submit application</button>
  </div>
</div>
<script>
  let remountSeq = 100;
  function wireRemount(inputEl) {
    inputEl.addEventListener('change', () => {
      const box = inputEl.parentElement;
      const gName = inputEl.name;
      const newId = '_r_remount_' + (++remountSeq) + '_';
      // Симулируем React SDUI: удаляем кликнутый input (теряется data-agent-id) и монтируем новый checked=true
      const fresh = document.createElement('input');
      fresh.id = newId;
      fresh.className = 'sdui-radio-input';
      fresh.type = 'radio';
      fresh.name = gName;
      fresh.checked = true;
      const lbl = box.querySelector('label');
      box.replaceChild(fresh, inputEl);
      if (lbl) {
        lbl.setAttribute('for', newId);
        lbl.style.background = '#0a66c2';
      }
      wireRemount(fresh);
    });
  }
  document.querySelectorAll('input[type="radio"]').forEach(wireRemount);
  document.getElementById('btn-submit').addEventListener('click', () => {
    document.getElementById('ea-modal').style.display = 'none';
    document.getElementById('submitted-banner').style.display = 'block';
  });
</script>
</body>
</html>"""

        repair_calls = []

        def fake_llm(client, model, messages, **kwargs):
            task = kwargs.get("task_name", "")
            user_msg = messages[-1]["content"] if messages else ""
            if task == "form_semantic_audit":
                return _make_llm_resp({
                    "all_valid": False,
                    "corrections": [
                        {"field_index": 1, "question": "English", "correct_value": "Professional", "reason": "B2", "is_new_qa_fact": False},
                        {"field_index": 2, "question": "coding agents", "correct_value": "Yes", "reason": "Extensive experience with Codex, Antigravity, Claude Code", "is_new_qa_fact": False},
                        {"field_index": 3, "question": "European Union", "correct_value": "No", "reason": "Located in Vietnam", "is_new_qa_fact": False},
                    ],
                    "audit_summary": "Planned all 3 changes",
                })
            if task == "form_chunk_repair":
                repair_calls.append(user_msg)
                return _make_llm_resp({"repairs": []})
            if task == "microbatch_vision_check":
                txt_part = user_msg[0]["text"] if isinstance(user_msg, list) else str(user_msg)
                start = txt_part.find("[")
                end = txt_part.find("]\n", start)
                actions = json.loads(txt_part[start:end + 1]) if start >= 0 and end > start else []
                return _make_llm_resp({
                    "page_state": "form",
                    "items": [{"element_id": a.get("element_id"), "action": a.get("action"), "field": a.get("field"), "status": "confirmed", "note": "OK"} for a in actions],
                    "form_scan": {"unfilled_fields": [], "visible_buttons": ["Submit application"], "observations": []},
                })
            if task == "select_modal_button":
                return _make_llm_resp({"button_index": 0, "action_type": "submit", "reason": "Ready to submit"})
            return _make_llm_resp({})

        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(sdui_html)
                with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_llm), \
                     patch("agents.linkedin_agent.load_json", return_value={"vision_model": "mock-qwen4-vl"}), \
                     patch("core.db.get_preferred_strategies_for_domain", return_value=[]), \
                     patch("core.db.record_action_strategy_outcome"):
                    ok, msg, _ = linkedin_agent.handle_linkedin_easy_apply(
                        page=page,
                        candidate_cfg=self.cand_cfg,
                        qa_cfg=self.qa_cfg,
                        llm_client=SimpleNamespace(chat=True),
                        model_name="mock-qwen4",
                        resume_text=self.resume_text,
                        vacancy_title="AI Practitioner (Java)",
                        company="Forte Group",
                        lang="en",
                    )
                self.assertTrue(ok, f"SDUI remounting radio form should pass cleanly: {msg}")
                self.assertEqual(len(repair_calls), 0, "Не должно быть лишних вызовов LLM-ремонта")
                dom_res = page.evaluate("""() => {
                    const getRadioTxt = (fsId) => {
                        const checked = document.querySelector(`#${fsId} input[type="radio"]:checked`);
                        if (!checked) return '';
                        const row = checked.closest('.sdui-opt-row');
                        return row ? (row.querySelector('p')?.innerText || '').trim() : '';
                    };
                    return {
                        eng: document.getElementById('eng-lvl').value,
                        agents: getRadioTxt('fs-agents'),
                        eu: getRadioTxt('fs-eu'),
                        agents_aid: document.querySelector('#fs-agents input[type="radio"]:checked')?.getAttribute('data-agent-id'),
                        eu_aid: document.querySelector('#fs-eu input[type="radio"]:checked')?.getAttribute('data-agent-id'),
                    };
                }""")
                self.assertEqual(dom_res["eng"], "Professional")
                self.assertEqual(dom_res["agents"], "Yes")
                self.assertEqual(dom_res["eu"], "No")
                self.assertTrue(dom_res["agents_aid"], "data-agent-id должен быть восстановлен после React-ремаунта")
                self.assertTrue(dom_res["eu_aid"], "data-agent-id должен быть восстановлен для блока 2/2")
            finally:
                b.close()

    def test_ui_toggle_failure_retries_same_truthful_value_without_flipping_yes_to_no(self):
        """
        Если первый клик по радиокнопке не сработал технически (DOM без ошибок валидации, Vision: unconfirmed),
        аудитор должен повторить клик по ТОМУ ЖЕ правдивому ответу ('Yes'), не вызывая LLM-ремонт
        с правилом 'DO NOT REPEAT Yes', который раньше переворачивал правдивый 'Yes' в ложный 'No'.
        """
        html = """<!DOCTYPE html><html><body>
        <div class="jobs-easy-apply-modal" role="dialog" aria-modal="true" id="ea-modal">
          <fieldset role="radiogroup" id="fs-q">
            <legend>Do you have work experience with coding agents?*</legend>
            <label><input type="radio" name="ag" value="Yes" /> Yes</label>
            <label><input type="radio" name="ag" value="No" /> No</label>
          </fieldset>
        </div></body></html>"""

        repair_calls = []
        apply_attempts = []
        orig_apply = form_auditor.apply_field_with_action_skills

        def flaky_apply(*args, **kwargs):
            apply_attempts.append(kwargs.get("correct_value"))
            if len(apply_attempts) == 1:
                from ats.ats_action_skills import ActionResult
                return False, ActionResult(
                    status="FAILED_RETRYABLE",
                    action_name="TOGGLE_CHECK",
                    element_id=kwargs["field_info"].get("agent_id"),
                    field_label="coding agents",
                    intended_value="Yes",
                    strategy_id="S5_focus_space",
                    detail="Checkbox state remained None (wanted True)",
                ), kwargs["field_info"].get("agent_id")
            return orig_apply(*args, **kwargs)

        def fake_llm(client, model, messages, **kwargs):
            task = kwargs.get("task_name", "")
            if task == "form_semantic_audit":
                return _make_llm_resp({
                    "all_valid": False,
                    "corrections": [{"field_index": 0, "question": "coding agents", "correct_value": "Yes", "reason": "Yes", "is_new_qa_fact": False}],
                    "audit_summary": "Need Yes",
                })
            if task == "form_chunk_repair":
                repair_calls.append(messages[-1]["content"])
                return _make_llm_resp({"repairs": [{"field_index": 0, "correct_value": "No", "reason": "Flipped"}]})
            if task == "microbatch_vision_check":
                status = "unconfirmed" if len(apply_attempts) == 1 else "confirmed"
                return _make_llm_resp({
                    "page_state": "form",
                    "items": [{"element_id": 2, "action": "TOGGLE_CHECK", "field": "coding agents", "status": status, "note": "Not selected yet" if status == "unconfirmed" else "Yes selected"}],
                    "form_scan": {"unfilled_fields": [], "visible_buttons": [], "observations": []},
                })
            return _make_llm_resp({})

        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page(viewport={"width": 1280, "height": 800})
                page.set_content(html)
                modal = page.query_selector("#ea-modal")
                with patch("ats.form_auditor.safe_chat_completion", side_effect=fake_llm), \
                     patch("ats.form_auditor.apply_field_with_action_skills", side_effect=flaky_apply), \
                     patch("core.db.get_preferred_strategies_for_domain", return_value=[]), \
                     patch("core.db.record_action_strategy_outcome"):
                    ok, msg, _ = form_auditor.audit_and_verify_step_fields(
                        page=page,
                        container=modal,
                        candidate_cfg=self.cand_cfg,
                        qa_cfg=self.qa_cfg,
                        llm_client=SimpleNamespace(chat=True),
                        model_name="mock-qwen4",
                        resume_text=self.resume_text,
                        step_num=3,
                        vision_model="mock-qwen4-vl",
                        lang="en",
                    )
                self.assertTrue(ok, f"Повтор UI-клика по правдивому 'Yes' должен был успешно пройти: {msg}")
                self.assertEqual(apply_attempts, ["Yes", "Yes"], "Повтор должен кликать ТОТ ЖЕ ответ 'Yes', не 'No'")
                self.assertEqual(len(repair_calls), 0, "LLM-ремонт не должен вызываться для чистого UI-сбоя toggle")
                self.assertEqual(page.evaluate("() => document.querySelector('input[name=\"ag\"]:checked')?.value"), "Yes")
            finally:
                b.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
