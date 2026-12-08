import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import check_llm_status
import llm


class TestLlmHealthAndRecovery(unittest.TestCase):
    def test_check_llm_health_does_not_trust_v1_models_when_not_loaded(self):
        cfg = {
            "lm_studio_url": "http://127.0.0.1:1235/v1",
            "model_name": "google/gemma-4-26b-a4b-qat",
            "vision_model": "google/gemma-4-26b-a4b-qat",
        }
        with patch.object(check_llm_status, "load_config", return_value=cfg), \
             patch.object(check_llm_status, "is_server_responding", return_value=(True, [{"id": "google/gemma-4-26b-a4b-qat"}])), \
             patch.object(check_llm_status, "get_lmstudio_metadata", return_value=({"google/gemma-4-26b-a4b-qat": {"state": "not-loaded"}}, True)), \
             patch.object(check_llm_status, "try_autoload_model_with_reason", return_value=(False, "CAUSE: dynamic memory ceiling (13.73GB)")) as mock_load:
            ok = check_llm_status.check_llm_health(auto_fix=True, run_inference=True)
            self.assertFalse(ok)
            mock_load.assert_called_once_with("google/gemma-4-26b-a4b-qat", unload_others=True)

    def test_get_llm_detailed_status_fails_ready_when_inference_fails(self):
        cfg = {
            "lm_studio_url": "http://127.0.0.1:1235/v1",
            "model_name": "google/gemma-4-26b-a4b-qat",
            "vision_model": "google/gemma-4-26b-a4b-qat",
        }
        with patch.object(check_llm_status, "load_config", return_value=cfg), \
             patch.object(check_llm_status, "is_server_responding", return_value=(True, [{"id": "google/gemma-4-26b-a4b-qat"}])), \
             patch.object(check_llm_status, "get_lmstudio_metadata", return_value=({"google/gemma-4-26b-a4b-qat": {"state": "loaded"}}, True)), \
             patch.object(check_llm_status, "run_test_inference", return_value=(False, "Error code: 400 - Failed to load model")):
            res = check_llm_status.get_llm_detailed_status(auto_fix=False, run_inference=True)
            self.assertTrue(res["server_online"])
            self.assertFalse(res["ready"])
            self.assertFalse(res["both_ready"])
            self.assertEqual(res["models"]["text"]["status"], "error")
            self.assertIn("Failed to load model", res["inference_error"])

    def test_try_autoload_unloads_other_llms_and_verifies_lms_ps(self):
        calls = []

        def fake_subprocess_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1] == "ps":
                # До загрузки в памяти висит только qwen4, после load — только gemma
                if any(c[1] == "load" for c in calls):
                    payload = [{"type": "llm", "modelKey": "google/gemma-4-26b-a4b-qat", "identifier": "google/gemma-4-26b-a4b-qat"}]
                else:
                    payload = [{"type": "llm", "modelKey": "qwen4-35b", "identifier": "qwen4-35b"}]
                return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(check_llm_status.os.path, "exists", return_value=True), \
             patch.object(check_llm_status.subprocess, "run", side_effect=fake_subprocess_run), \
             patch.object(check_llm_status.time, "sleep"):
            ok, err = check_llm_status.try_autoload_model_with_reason("google/gemma-4-26b-a4b-qat", unload_others=True)
            self.assertTrue(ok)
            self.assertEqual(err, "")
            unload_idx = next(i for i, c in enumerate(calls) if c[1] == "unload")
            load_idx = next(i for i, c in enumerate(calls) if c[1] == "load")
            self.assertEqual(calls[unload_idx][2], "qwen4-35b")
            self.assertLess(unload_idx, load_idx)

    def test_try_autoload_detects_silent_zero_exit_when_not_in_lms_ps(self):
        def fake_subprocess_run(cmd, **kwargs):
            if cmd[1] == "ps":
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            return SimpleNamespace(returncode=0, stdout="Error: Failed to load model.\nCAUSE Model does not fit", stderr="")

        with patch.object(check_llm_status.os.path, "exists", return_value=True), \
             patch.object(check_llm_status.subprocess, "run", side_effect=fake_subprocess_run), \
             patch.object(check_llm_status.time, "sleep"):
            ok, err = check_llm_status.try_autoload_model_with_reason("google/gemma-4-26b-a4b-qat", unload_others=True)
            self.assertFalse(ok)
            self.assertIn("CAUSE", err)

    def test_safe_chat_completion_recovers_unloaded_model(self):
        fake_ok = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, completion_tokens_details=None),
        )
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            RuntimeError('Error code: 400 - Failed to load model "google/gemma-4-26b-a4b-qat". Error: Failed to load model.'),
            fake_ok,
        ]

        with patch.object(check_llm_status, "try_autoload_model_with_reason", return_value=(True, "")) as mock_reload, \
             patch.object(llm, "hardware_inference_lock"), \
             patch.object(llm.llm_tracker, "start_inference"), \
             patch.object(llm.llm_tracker, "end_inference"), \
             patch.object(llm.time, "sleep"):
            resp = llm.safe_chat_completion(
                client,
                model="google/gemma-4-26b-a4b-qat",
                messages=[{"role": "user", "content": "ping"}],
                retries=2,
            )
            self.assertIs(resp, fake_ok)
            mock_reload.assert_called_once_with("google/gemma-4-26b-a4b-qat", unload_others=True)
            self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_safe_chat_completion_stops_retrying_when_reload_fails(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = RuntimeError('Error code: 400 - Failed to load model "google/gemma-4-26b-a4b-qat".')

        with patch.object(check_llm_status, "try_autoload_model_with_reason", return_value=(False, "RAM ceiling")) as mock_reload, \
             patch.object(llm, "hardware_inference_lock"), \
             patch.object(llm.llm_tracker, "start_inference"), \
             patch.object(llm.llm_tracker, "end_inference"):
            with self.assertRaises(RuntimeError):
                llm.safe_chat_completion(
                    client,
                    model="google/gemma-4-26b-a4b-qat",
                    messages=[{"role": "user", "content": "ping"}],
                    retries=3,
                )
            mock_reload.assert_called_once()
            self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_ensure_llm_ready_or_exit_exits_with_code_2(self):
        with patch.object(check_llm_status, "check_llm_health", return_value=False):
            with self.assertRaises(SystemExit) as ctx:
                check_llm_status.ensure_llm_ready_or_exit("Hirify.me")
            self.assertEqual(ctx.exception.code, 2)

    def test_app_server_execute_pipeline_aborts_when_llm_not_ready(self):
        import app_server
        mgr = app_server.PipelineManager()
        mgr.broadcast_status = AsyncMock()
        mgr.broadcast_stats = AsyncMock()
        mgr.broadcast_log = AsyncMock()
        mgr.broadcast_llm_activity = AsyncMock()
        mgr.run_single_stage_process = AsyncMock()

        not_ready = {
            "server_online": True,
            "ready": False,
            "error": "Model does not fit under dynamic memory ceiling (13.73GB)",
            "models": {"text": {"name": "google/gemma-4-26b-a4b-qat"}},
        }
        import importlib
        with patch.object(app_server, "cleanup_browser_processes"), \
             patch.object(importlib, "reload", side_effect=lambda m: m), \
             patch.object(check_llm_status, "get_llm_detailed_status", return_value=not_ready):
            asyncio.run(mgr.execute_pipeline(["hirify"]))

        mgr.run_single_stage_process.assert_not_called()
        error_logs = [c.args[0] for c in mgr.broadcast_log.await_args_list if len(c.args) >= 3 and c.args[2] == "error"]
        self.assertTrue(any("13.73GB" in msg and "остановлен" in msg for msg in error_logs))


if __name__ == "__main__":
    unittest.main()
