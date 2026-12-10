"""
Tests for stage_runner.py: graceful KeyboardInterrupt handling on user stop.

Проверяем реальную цепочку: отдельный подпроцесс Python запускает тело этапа
внутри stage_entry(), внутри которого поднимается KeyboardInterrupt (как при
SIGINT от PipelineManager.stop()). Ожидаем краткое сообщение вместо трейсбека
и код выхода 0 (оркестратор трактует остановку по stop_requested).
"""

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent

from stage_runner import STOP_MESSAGE

SCRIPT_TEMPLATE = """
import sys
sys.path.insert(0, {project_root!r})
from stage_runner import stage_entry

with stage_entry():
    print("stage started")
    def deep_call():
        def deeper():
            raise KeyboardInterrupt
        deeper()
    deep_call()
"""

OK_SCRIPT_TEMPLATE = """
import sys
sys.path.insert(0, {project_root!r})
from stage_runner import stage_entry

with stage_entry():
    print("stage finished normally")
"""


def _run_script(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-u", "-c", code],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        timeout=30,
    )


def test_keyboard_interrupt_produces_concise_message_without_traceback():
    res = _run_script(SCRIPT_TEMPLATE.format(project_root=str(PROJECT_ROOT)))
    assert res.returncode == 0, f"exit code {res.returncode}, stderr: {res.stderr}"
    assert "stage started" in res.stdout
    assert STOP_MESSAGE in res.stdout
    assert "Traceback" not in res.stdout
    assert "Traceback" not in res.stderr
    assert "KeyboardInterrupt" not in res.stderr


def test_normal_completion_is_unaffected():
    res = _run_script(OK_SCRIPT_TEMPLATE.format(project_root=str(PROJECT_ROOT)))
    assert res.returncode == 0, f"exit code {res.returncode}, stderr: {res.stderr}"
    assert "stage finished normally" in res.stdout
    assert STOP_MESSAGE not in res.stdout


def test_real_stage_scripts_have_stage_entry_guard():
    """Все скрипты этапов из STAGES_CONFIG обёрнуты в stage_entry()."""
    stage_scripts = [
        "hh_messages.py", "search_and_apply.py", "habr_agent.py", "getmatch_agent.py",
        "hirify_agent.py", "telegram_job_agent.py", "retry_failed_agent.py",
        "gmail_inbox_agent.py", "linkedin_agent.py", "deferred_agent.py",
        "custom_url_agent.py", "reapply_targeted.py",
    ]
    for name in stage_scripts:
        text = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        assert "from stage_runner import stage_entry" in text, f"{name}: guard missing"
        assert "with stage_entry():" in text, f"{name}: stage_entry() wrapper missing"