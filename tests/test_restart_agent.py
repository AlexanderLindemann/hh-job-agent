"""Тесты кнопки перезапуска агента: POST /api/restart_agent и хелперы сервера."""
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

import app_server


class RestartAgentEndpointTests(unittest.TestCase):
    def test_restart_stops_pipeline_spawns_server_and_schedules_shutdown(self):
        client = TestClient(app_server.app)
        with patch.object(app_server, "_spawn_restarted_server") as spawn_mock, \
             patch.object(app_server, "_schedule_self_shutdown") as kill_mock, \
             patch.object(app_server, "_frontend_build_needed", return_value=False), \
             patch.object(app_server.pipeline_mgr, "stop", new=AsyncMock()) as stop_mock:
            app_server.pipeline_mgr.is_running = True
            try:
                res = client.post("/api/restart_agent")
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertEqual(body["status"], "restarting")
                stop_mock.assert_awaited_once()
                spawn_mock.assert_called_once()
                kill_mock.assert_called_once()
            finally:
                app_server.pipeline_mgr.is_running = False

    def test_restart_rebuilds_frontend_when_src_is_newer(self):
        client = TestClient(app_server.app)
        with patch.object(app_server, "_spawn_restarted_server"), \
             patch.object(app_server, "_schedule_self_shutdown"), \
             patch.object(app_server, "_frontend_build_needed", return_value=True), \
             patch.object(app_server, "_run_frontend_build", new=AsyncMock(return_value=(True, "built"))) as build_mock:
            res = client.post("/api/restart_agent")
            self.assertEqual(res.status_code, 200)
            build_mock.assert_awaited_once()


class RestartSpawnTests(unittest.TestCase):
    def test_spawn_restarted_server_builds_delayed_detached_command(self):
        env_backup = {k: os.environ.get(k) for k in ("PORT", "HOST", "JOB_AGENT_KEEP_ALIVE")}
        try:
            os.environ["PORT"] = "8123"
            os.environ.pop("JOB_AGENT_KEEP_ALIVE", None)
            with tempfile.TemporaryDirectory() as tmp:
                fake_project = Path(tmp)
                with patch.object(app_server, "PROJECT_DIR", fake_project), \
                     patch.object(app_server, "LAUNCH_LOG_PATH", fake_project / "app_launch.log"), \
                     patch.object(app_server.subprocess, "Popen") as popen_mock:
                    app_server._spawn_restarted_server()
                    args, kwargs = popen_mock.call_args
                    cmd = args[0][2]
                    self.assertTrue(cmd.startswith("sleep "))
                    self.assertIn("--port 8123", cmd)
                    self.assertIn(str(fake_project / "app_server.py"), cmd)
                    self.assertNotIn("--bridge", cmd)
                    self.assertTrue(kwargs.get("start_new_session"))
                    self.assertEqual(kwargs.get("cwd"), str(fake_project))
                    self.assertTrue((fake_project / "app_launch.log").exists())

                    os.environ["JOB_AGENT_KEEP_ALIVE"] = "1"
                    app_server._spawn_restarted_server()
                    cmd_bridge = popen_mock.call_args[0][0][2]
                    self.assertTrue(cmd_bridge.endswith("--bridge"))
        finally:
            for key, value in env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_spawn_restarted_server_on_windows_uses_python_helper_without_bin_sh(self):
        env_backup = {k: os.environ.get(k) for k in ("PORT", "HOST", "JOB_AGENT_KEEP_ALIVE")}
        try:
            os.environ["PORT"] = "8124"
            os.environ["JOB_AGENT_KEEP_ALIVE"] = "1"
            with tempfile.TemporaryDirectory() as tmp:
                fake_project = Path(tmp)
                with patch.object(app_server, "PROJECT_DIR", fake_project), \
                     patch.object(app_server, "LAUNCH_LOG_PATH", fake_project / "app_launch.log"), \
                     patch.object(app_server.sys, "platform", "win32"), \
                     patch.object(app_server.subprocess, "Popen") as popen_mock:
                    app_server._spawn_restarted_server(delay_seconds=1.5)
                    args, kwargs = popen_mock.call_args
                    argv = args[0]
                    self.assertEqual(argv[0], sys.executable)
                    self.assertEqual(argv[1], "-c")
                    # Проверяем, что инлайн-код хелпера синтаксически валиден (без SyntaxError)
                    compile(argv[2], "<win_restart_helper>", "exec")
                    self.assertNotIn("/bin/sh", argv[0])
                    self.assertIn("--port", argv)
                    self.assertIn("8124", argv)
                    self.assertIn("--bridge", argv)
                    self.assertIn(str(fake_project / "app_server.py"), argv)
                    self.assertNotIn("start_new_session", kwargs)
                    self.assertIn("creationflags", kwargs)
                    self.assertEqual(kwargs["env"].get("PYTHONUTF8"), "1")
                    self.assertEqual(kwargs["env"].get("PYTHONIOENCODING"), "utf-8")
        finally:
            for key, value in env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_pipeline_stop_on_windows_terminates_without_sigint(self):
        import asyncio

        mgr = app_server.PipelineManager()
        fake_proc = Mock()
        fake_proc.returncode = None
        fake_proc.pid = 4242
        fake_proc.stdin = None

        def _term():
            fake_proc.returncode = 0

        fake_proc.terminate.side_effect = _term
        mgr.current_process = fake_proc
        mgr.is_running = True

        with patch.object(app_server.sys, "platform", "win32"), \
             patch.object(app_server, "cleanup_browser_processes"), \
             patch.object(mgr, "broadcast_status", new=AsyncMock()), \
             patch.object(mgr, "broadcast_log", new=AsyncMock()):
            asyncio.run(mgr.stop())

        fake_proc.send_signal.assert_not_called()
        fake_proc.terminate.assert_called_once()

    def test_resolve_npm_executable_on_windows_uses_npm_cmd(self):
        with patch.object(app_server.sys, "platform", "win32"), \
             patch.object(app_server.shutil, "which", side_effect=[None, r"C:\Program Files\nodejs\npm.cmd"]):
            self.assertEqual(app_server._resolve_npm_executable(), r"C:\Program Files\nodejs\npm.cmd")


class FrontendBuildNeededTests(unittest.TestCase):
    def test_detects_newer_src_and_clean_dist(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "frontend"
            src_dir = frontend / "src"
            src_dir.mkdir(parents=True)
            (src_dir / "App.tsx").write_text("export default 1")
            (frontend / "dist").mkdir()
            dist_index = frontend / "dist" / "index.html"
            dist_index.write_text("<html></html>")

            self.assertFalse(app_server._frontend_build_needed(frontend))

            stale = time.time() - 30
            os.utime(dist_index, (stale, stale))
            self.assertTrue(app_server._frontend_build_needed(frontend))

    def test_missing_dist_needs_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(app_server._frontend_build_needed(Path(tmp)))


class AgentAutoUpdateTests(unittest.TestCase):
    def test_check_update_pulls_from_real_bare_remote_and_triggers_restart(self):
        import json
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            remote_repo = tmp_path / "remote.git"
            work_repo = tmp_path / "work"
            other_repo = tmp_path / "other"

            def _run(cmd, cwd):
                subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)

            _run(["git", "init", "--bare", str(remote_repo)], tmp_path)
            _run(["git", "clone", str(remote_repo), str(work_repo)], tmp_path)
            _run(["git", "config", "user.email", "test@example.com"], work_repo)
            _run(["git", "config", "user.name", "Test"], work_repo)
            (work_repo / "app.txt").write_text("v1\n", encoding="utf-8")
            _run(["git", "add", "app.txt"], work_repo)
            _run(["git", "commit", "-m", "init"], work_repo)
            _run(["git", "branch", "-M", "develop"], work_repo)
            _run(["git", "push", "-u", "origin", "develop"], work_repo)

            boot_sha = app_server._get_git_head_sha(work_repo)

            # Up-to-date case: no restart
            events_clean = list(
                app_server._check_and_apply_agent_update_stream(
                    project_dir=work_repo, boot_commit=boot_sha, is_busy=False
                )
            )
            self.assertEqual(events_clean[-1]["type"], "result")
            self.assertFalse(events_clean[-1]["updated"])
            self.assertFalse(events_clean[-1]["restarting"])

            # Push a new commit to origin/develop from a second clone
            _run(["git", "clone", "-b", "develop", str(remote_repo), str(other_repo)], tmp_path)
            _run(["git", "config", "user.email", "test@example.com"], other_repo)
            _run(["git", "config", "user.name", "Test"], other_repo)
            (other_repo / "app.txt").write_text("v2\n", encoding="utf-8")
            _run(["git", "add", "app.txt"], other_repo)
            _run(["git", "commit", "-m", "v2"], other_repo)
            _run(["git", "push", "origin", "develop"], other_repo)

            # Endpoint pulls v2 and triggers restart
            client = TestClient(app_server.app)
            with patch.object(app_server, "PROJECT_DIR", work_repo), \
                 patch.object(app_server, "SERVER_BOOT_COMMIT", boot_sha), \
                 patch.object(app_server, "_spawn_restarted_server") as spawn_mock, \
                 patch.object(app_server, "_schedule_self_shutdown") as shutdown_mock:
                res = client.post("/api/agent/check_update_stream")
                self.assertEqual(res.status_code, 200)
                lines = [json.loads(line) for line in res.text.splitlines() if line.strip()]
                self.assertEqual(lines[-1]["type"], "result")
                self.assertTrue(lines[-1]["updated"])
                self.assertTrue(lines[-1]["restarting"])
                self.assertEqual(lines[-1]["commits"], 1)
                spawn_mock.assert_called_once()
                shutdown_mock.assert_called_once()
            self.assertEqual((work_repo / "app.txt").read_text(encoding="utf-8"), "v2\n")

            # Untracked runtime file (e.g. Thumbs.db on Windows) must NOT block auto-update
            (work_repo / "Thumbs.db").write_text("windows cache\n", encoding="utf-8")
            (other_repo / "app.txt").write_text("v3\n", encoding="utf-8")
            _run(["git", "add", "app.txt"], other_repo)
            _run(["git", "commit", "-m", "v3"], other_repo)
            _run(["git", "push", "origin", "develop"], other_repo)

            mid_sha = app_server._get_git_head_sha(work_repo)
            events_untracked = list(
                app_server._check_and_apply_agent_update_stream(
                    project_dir=work_repo, boot_commit=mid_sha, is_busy=False
                )
            )
            self.assertTrue(events_untracked[-1]["updated"])
            self.assertTrue(events_untracked[-1]["restarting"])
            self.assertEqual((work_repo / "app.txt").read_text(encoding="utf-8"), "v3\n")

            # Dirty tracked file must NOT pull or clobber local edits
            (work_repo / "app.txt").write_text("local dirty\n", encoding="utf-8")
            new_sha = app_server._get_git_head_sha(work_repo)
            events_dirty = list(
                app_server._check_and_apply_agent_update_stream(
                    project_dir=work_repo, boot_commit=new_sha, is_busy=False
                )
            )
            self.assertFalse(events_dirty[-1]["updated"])
            self.assertFalse(events_dirty[-1]["restarting"])
            self.assertEqual(events_dirty[-1]["status"], "local_changes")


if __name__ == "__main__":
    unittest.main()