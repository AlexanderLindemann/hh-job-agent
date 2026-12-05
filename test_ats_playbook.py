"""
Tests for ATS self-learning playbook memory (db.py, llm.py, universal_agent.py).
Uses mocked LLM responses and cleans up temporary test rows from job_agent.db.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import db
import llm
import universal_agent


def _cleanup_test_playbooks():
    with db.get_connection() as conn:
        conn.execute(
            "DELETE FROM ats_playbooks WHERE playbook_key LIKE 'domain:test-ats-%' OR playbook_key = 'ats:test_family'"
        )


def test_domain_and_family_normalization():
    dom, fam = db.normalize_ats_domain_and_family("https://www.boards.greenhouse.io/acme/jobs/123?gh_src=abc")
    assert dom == "boards.greenhouse.io", dom
    assert fam == "greenhouse", fam

    dom2, fam2 = db.normalize_ats_domain_and_family("https://jobs.lever.co/example/abc")
    assert dom2 == "jobs.lever.co"
    assert fam2 == "lever"

    dom3, fam3 = db.normalize_ats_domain_and_family("https://careers.customcompany.io:8443/vacancy/42")
    assert dom3 == "careers.customcompany.io"
    assert fam3 == ""
    print("✓ test_domain_and_family_normalization")


def test_db_playbook_crud_and_fallback():
    _cleanup_test_playbooks()
    try:
        # 1. Navigation-only playbook on custom domain
        pb_nav = {
            "site_pattern": "vacancy_page_to_form",
            "navigation_steps": ["Click button 'Откликнуться' without scrolling"],
            "form_filling_rules": [],
            "submit_rule": "",
            "avoid": [],
        }
        rec1 = db.upsert_ats_playbook(
            playbook_key="domain:test-ats-acme.example",
            domain="test-ats-acme.example",
            ats_family="test_family",
            scope="navigation",
            playbook_data=pb_nav,
            steps_count=5,
            outcome="partial",
        )
        assert rec1["scope"] == "navigation"
        assert rec1["partial_count"] == 1
        assert rec1["success_count"] == 0

        # 2. Full playbook on ATS family -> get_ats_playbook merges domain navigation + family full
        pb_fam = {
            "site_pattern": "direct_form",
            "navigation_steps": ["Generic click Apply"],
            "form_filling_rules": ["Use local phone digits"],
            "submit_rule": "Click 'Submit application'",
            "avoid": ["Do not click Share"],
        }
        db.upsert_ats_playbook(
            playbook_key="ats:test_family",
            domain="test-ats-other.example",
            ats_family="test_family",
            scope="full",
            playbook_data=pb_fam,
            steps_count=3,
            outcome="success",
        )

        # Fake normalize to return test_family for test-ats-acme.example
        with patch.object(db, "normalize_ats_domain_and_family", return_value=("test-ats-acme.example", "test_family")):
            fetched = db.get_ats_playbook("https://test-ats-acme.example/jobs/1")
        assert fetched is not None
        assert fetched["playbook_key"] == "ats:test_family"
        assert fetched["playbook"]["navigation_steps"] == ["Click button 'Откликнуться' without scrolling"]
        assert fetched["playbook"]["submit_rule"] == "Click 'Submit application'"

        # 3. Full playbook on exact domain overrides family and never downgrades to navigation
        db.upsert_ats_playbook(
            playbook_key="domain:test-ats-acme.example",
            domain="test-ats-acme.example",
            ats_family="test_family",
            scope="full",
            playbook_data={
                "site_pattern": "vacancy_page_to_form",
                "navigation_steps": ["Click 'Откликнуться'"],
                "form_filling_rules": ["Attach PDF"],
                "submit_rule": "Click 'Отправить'",
                "avoid": [],
            },
            steps_count=4,
            outcome="success",
        )
        rec_full = db.upsert_ats_playbook(
            playbook_key="domain:test-ats-acme.example",
            domain="test-ats-acme.example",
            ats_family="test_family",
            scope="navigation",
            playbook_data=pb_nav,
            steps_count=2,
            outcome="partial",
        )
        assert rec_full["scope"] == "full"
        assert rec_full["success_count"] == 1
        assert rec_full["partial_count"] == 2
        assert rec_full["avg_steps"] == 4.0

        # 4. Outcome tracking + unhealthy filtering
        db.record_ats_playbook_outcome("domain:test-ats-acme.example", "success", steps_count=2)
        updated = db.get_ats_playbook_by_key("domain:test-ats-acme.example")
        assert updated["success_count"] == 2
        assert updated["avg_steps"] == 3.0

        # 3 failures with 0 successes hides unhealthy playbook
        db.upsert_ats_playbook(
            playbook_key="domain:test-ats-bad.example",
            domain="test-ats-bad.example",
            ats_family="",
            scope="navigation",
            playbook_data=pb_nav,
            steps_count=6,
            outcome="fail",
        )
        db.record_ats_playbook_outcome("domain:test-ats-bad.example", "fail", steps_count=6)
        db.record_ats_playbook_outcome("domain:test-ats-bad.example", "fail", steps_count=6)
        assert db.get_ats_playbook("https://test-ats-bad.example/vac/1") is None
        print("✓ test_db_playbook_crud_and_fallback")
    finally:
        _cleanup_test_playbooks()


def test_distill_and_format_playbook():
    fake_payload = {
        "site_pattern": "vacancy_page_to_new_tab",
        "navigation_steps": ["Click button 'Открыть вакансию / Откликнуться' (opens form in new tab)"],
        "form_filling_rules": ["Fill Name/Email/Phone via batch_fill and check consent checkbox"],
        "submit_rule": "Click 'Отправить отклик'",
        "avoid": ["Do not scroll before clicking Apply", "Do not select job-title string in country dropdown"],
        "efficiency_notes": "batch_fill + submit = 2 steps optimal",
    }
    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(fake_payload, ensure_ascii=False)))]
    )
    events = [
        {
            "step": 1,
            "action": "SCROLL DOWN",
            "action_type": "scroll",
            "result": "NO-OP FAILED",
            "has_form_before": False,
            "has_form_after": False,
            "is_progress": False,
        },
        {
            "step": 2,
            "action": "CLICK id=14",
            "action_type": "click",
            "result": "SUCCESS",
            "url_before": "https://test-ats-distill.example/vac/1",
            "url_after": "https://test-ats-distill.example/apply/1",
            "has_form_before": False,
            "has_form_after": True,
            "opened_new_tab": True,
            "element_meta": {"tag": "a", "text": "Откликнуться", "href": "/apply/1"},
            "is_progress": True,
        },
        {
            "step": 3,
            "action": "BATCH_FILL (9 fields)",
            "action_type": "batch_fill",
            "result": "FILL id=1: ok; FAIL id=20: Option not found",
            "has_form_before": True,
            "has_form_after": True,
            "element_meta": [
                {"action": "fill", "tag": "input", "label": "Имя", "status": "ok"},
                {
                    "action": "select",
                    "tag": "button",
                    "label": "Страна",
                    "status": "fail",
                    "value_hint": "Senior Java",
                    "error": "Option not found in visible dropdown",
                },
            ],
            "is_progress": True,
        },
    ]

    captured_prompts = []

    def _mock_chat(**kwargs):
        captured_prompts.append(kwargs["messages"][1]["content"])
        return fake_resp

    with patch.object(llm, "safe_chat_completion", side_effect=_mock_chat):
        pb = llm.distill_ats_playbook(
            client=object(),
            model_name="mock-model",
            target_domain="test-ats-distill.example",
            entry_url="https://test-ats-distill.example/vac/1",
            final_url="https://test-ats-distill.example/apply/1",
            trajectory_events=events,
            scope="full",
            run_metrics={"steps_taken": 3, "outcome": "success", "prev_avg_steps": 5.0, "prev_last_steps": 5, "prev_success_count": 1},
        )
        assert pb is not None
        assert pb["site_pattern"] == "vacancy_page_to_new_tab"
        assert len(pb["navigation_steps"]) == 1
        assert pb["submit_rule"] == "Click 'Отправить отклик'"
        assert pb["efficiency_notes"] == "batch_fill + submit = 2 steps optimal"
        assert "FAILED=[select:Страна val='Senior Java' err='Option not found in visible dropdown']" in captured_prompts[0]
        assert "CURRENT RUN WAS FASTER/MORE OPTIMAL!" in captured_prompts[0]

        pb_nav = llm.distill_ats_playbook(
            client=object(),
            model_name="mock-model",
            target_domain="test-ats-distill.example",
            entry_url="https://test-ats-distill.example/vac/1",
            final_url="https://test-ats-distill.example/apply/1",
            trajectory_events=events,
            scope="navigation",
        )
        assert pb_nav is not None
        assert pb_nav["submit_rule"] == ""
        assert pb_nav["efficiency_notes"] == ""

    formatted = llm.format_ats_playbook_for_prompt({
        "playbook_key": "domain:test-ats-distill.example",
        "scope": "full",
        "success_count": 2,
        "partial_count": 0,
        "avg_steps": 3.0,
        "last_steps": 3,
        "playbook": pb,
    })
    assert "Source=domain:test-ats-distill.example" in formatted
    assert "Открыть вакансию" in formatted
    assert "Optimal flow: batch_fill + submit = 2 steps optimal" in formatted
    assert len(formatted) <= 1600
    print("✓ test_distill_and_format_playbook")


def test_universal_agent_progress_and_finalize():
    _cleanup_test_playbooks()
    try:
        assert universal_agent._compute_step_progress({
            "action_type": "click",
            "has_form_before": False,
            "has_form_after": True,
            "step_success": True,
        }) is True
        assert universal_agent._compute_step_progress({
            "action_type": "scroll",
            "has_form_before": False,
            "has_form_after": False,
            "step_success": False,
        }) is False
        assert universal_agent._compute_step_progress({
            "action_type": "fill",
            "duplicate_skipped": True,
            "step_success": True,
        }) is False

        # Simulate partial run that opened the form on step 2 then failed on step 4
        fake_nav_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "site_pattern": "vacancy_page_to_form",
                "navigation_steps": ["Click button 'Откликнуться' immediately"],
                "form_filling_rules": [],
                "submit_rule": "",
                "avoid": ["Do not scroll down first"],
            }, ensure_ascii=False)))]
        )
        trajectory = [
            {
                "step": 1,
                "action": "SCROLL DOWN",
                "action_type": "scroll",
                "result": "NO-OP",
                "url_before": "https://test-ats-nav.example/jobs/1",
                "url_after": "https://test-ats-nav.example/jobs/1",
                "has_form_before": False,
                "has_form_after": False,
                "step_success": False,
            },
            {
                "step": 2,
                "action": "CLICK id=9",
                "action_type": "click",
                "result": "SUCCESS",
                "url_before": "https://test-ats-nav.example/jobs/1",
                "url_after": "https://test-ats-nav.example/jobs/1#apply",
                "has_form_before": False,
                "has_form_after": True,
                "element_meta": {"tag": "button", "text": "Откликнуться"},
                "step_success": True,
            },
        ]
        with patch.object(llm, "safe_chat_completion", return_value=fake_nav_resp):
            universal_agent._finalize_playbook_learning(
                client=object(),
                model_name="mock-model",
                entry_url="https://test-ats-nav.example/jobs/1",
                final_url="https://test-ats-nav.example/jobs/1#apply",
                trajectory_history=trajectory,
                used_playbooks={},
                is_confirmed=False,
                dry_run=False,
                steps_taken=2,
            )

        saved = db.get_ats_playbook("https://test-ats-nav.example/jobs/2")
        assert saved is not None
        assert saved["scope"] == "navigation"
        assert saved["partial_count"] == 1
        assert "Откликнуться" in saved["playbook"]["navigation_steps"][0]

        # Now simulate second run using saved navigation playbook and succeeding
        fake_full_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "site_pattern": "vacancy_page_to_form",
                "navigation_steps": ["Click button 'Откликнуться' immediately"],
                "form_filling_rules": ["Fill fields with batch_fill"],
                "submit_rule": "Click 'Отправить'",
                "avoid": [],
            }, ensure_ascii=False)))]
        )
        trajectory.append({
            "step": 3,
            "action": "CLICK id=20",
            "action_type": "submit",
            "result": "SUCCESS",
            "url_before": "https://test-ats-nav.example/jobs/1#apply",
            "url_after": "https://test-ats-nav.example/thanks",
            "has_form_before": True,
            "has_form_after": False,
            "confirmed_submission": True,
            "step_success": True,
        })
        with patch.object(llm, "safe_chat_completion", return_value=fake_full_resp):
            universal_agent._finalize_playbook_learning(
                client=object(),
                model_name="mock-model",
                entry_url="https://test-ats-nav.example/jobs/1",
                final_url="https://test-ats-nav.example/thanks",
                trajectory_history=trajectory,
                used_playbooks={saved["playbook_key"]: {"scope": "navigation", "domain": "test-ats-nav.example"}},
                is_confirmed=True,
                dry_run=False,
                steps_taken=3,
            )

        upgraded = db.get_ats_playbook("https://test-ats-nav.example/jobs/3")
        assert upgraded is not None
        assert upgraded["scope"] == "full"
        assert upgraded["success_count"] == 1  # No double counting!
        assert upgraded["partial_count"] == 1
        assert upgraded["avg_steps"] == 3.0
        print("✓ test_universal_agent_progress_and_finalize")
    finally:
        _cleanup_test_playbooks()


def test_resolve_iframe_wrapper_ignores_google_proxy_and_non_empty_pages():
    from unittest.mock import MagicMock

    # 1. Основная страница Greenhouse с контентом и скрытым Google API proxy iframe (?origin=greenhouse)
    proxy_frame = MagicMock()
    proxy_frame.url = "https://content.googleapis.com/static/proxy.html?usegapi=1&jsh=m%3B%2F_%2Fscs%2F#origin=https%3A%2F%2Fjob-boards.greenhouse.io"
    proxy_el = MagicMock()
    proxy_el.bounding_box.return_value = {"width": 0, "height": 0}
    proxy_frame.frame_element.return_value = proxy_el

    page_real = MagicMock()
    page_real.frames = [MagicMock(), proxy_frame]
    page_real.evaluate.return_value = {"bodyLen": 2400, "interactive": 18}
    universal_agent.resolve_iframe_wrapper_if_needed(page_real)
    page_real.goto.assert_not_called()

    # 2. Даже если основная страница пустая, Google proxy iframe всё равно должен игнорироваться
    page_empty_with_proxy = MagicMock()
    page_empty_with_proxy.frames = [MagicMock(), proxy_frame]
    page_empty_with_proxy.evaluate.return_value = {"bodyLen": 20, "interactive": 0}
    universal_agent.resolve_iframe_wrapper_if_needed(page_empty_with_proxy)
    page_empty_with_proxy.goto.assert_not_called()

    # 3. Пустая страница-враппер с большим видимым Greenhouse iframe -> переходим
    ats_frame = MagicMock()
    ats_frame.url = "https://boards.greenhouse.io/embed/job_app?for=acme&token=123"
    ats_el = MagicMock()
    ats_el.bounding_box.return_value = {"width": 900, "height": 1200}
    ats_frame.frame_element.return_value = ats_el

    page_wrapper = MagicMock()
    page_wrapper.frames = [MagicMock(), ats_frame]
    page_wrapper.evaluate.return_value = {"bodyLen": 0, "interactive": 0}
    universal_agent.resolve_iframe_wrapper_if_needed(page_wrapper)
    page_wrapper.goto.assert_called_once_with(ats_frame.url, wait_until="domcontentloaded", timeout=15000)
    print("✓ test_resolve_iframe_wrapper_ignores_google_proxy_and_non_empty_pages")


def test_partial_form_failure_saves_form_domain_and_family_lessons():
    with db.get_connection() as conn:
        conn.execute("DELETE FROM ats_playbooks WHERE playbook_key IN ('domain:test-ats-form.ashbyhq.com', 'ats:ashby')")
    _cleanup_test_playbooks()
    try:
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({
                "site_pattern": "vacancy_page_to_new_tab",
                "navigation_steps": ["Click 'Apply now'"],
                "form_filling_rules": ["Answer Yes/No visa buttons explicitly"],
                "submit_rule": "",
                "avoid": ["Do not skip Yes/No buttons"],
            }, ensure_ascii=False)))]
        )
        traj = [
            {
                "step": 1,
                "action": "CLICK id=13",
                "action_type": "click",
                "result": "SUCCESS",
                "url_before": "https://test-ats-entry.example/careers/staff",
                "url_after": "https://test-ats-form.ashbyhq.com/lovable/123/application",
                "has_form_before": False,
                "has_form_after": True,
                "opened_new_tab": True,
                "step_success": True,
            },
            {
                "step": 2,
                "action": "CLICK id=40",
                "action_type": "submit",
                "result": "FAILED",
                "url_before": "https://test-ats-form.ashbyhq.com/lovable/123/application",
                "url_after": "https://test-ats-form.ashbyhq.com/lovable/123/application",
                "has_form_before": True,
                "has_form_after": True,
                "step_success": False,
            },
        ]
        with patch.object(llm, "safe_chat_completion", return_value=fake_resp):
            universal_agent._finalize_playbook_learning(
                client=object(),
                model_name="mock-model",
                entry_url="https://test-ats-entry.example/careers/staff",
                final_url="https://test-ats-form.ashbyhq.com/lovable/123/application",
                trajectory_history=traj,
                used_playbooks={},
                is_confirmed=False,
                dry_run=False,
                steps_taken=2,
            )

        form_dom_pb = db.get_ats_playbook_by_key("domain:test-ats-form.ashbyhq.com")
        fam_pb = db.get_ats_playbook_by_key("ats:ashby")
        assert form_dom_pb is not None and form_dom_pb["scope"] == "navigation"
        assert fam_pb is not None and fam_pb["scope"] == "navigation"
        assert "Do not skip Yes/No buttons" in fam_pb["playbook"]["avoid"]
        print("✓ test_partial_form_failure_saves_form_domain_and_family_lessons")
    finally:
        with db.get_connection() as conn:
            conn.execute("DELETE FROM ats_playbooks WHERE playbook_key IN ('domain:test-ats-form.ashbyhq.com', 'ats:ashby')")
        _cleanup_test_playbooks()


if __name__ == "__main__":
    test_domain_and_family_normalization()
    test_db_playbook_crud_and_fallback()
    test_distill_and_format_playbook()
    test_universal_agent_progress_and_finalize()
    test_resolve_iframe_wrapper_ignores_google_proxy_and_non_empty_pages()
    test_partial_form_failure_saves_form_domain_and_family_lessons()
    print("\n🎉 ALL ATS PLAYBOOK TESTS PASSED!")
