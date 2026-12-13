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


if __name__ == "__main__":
    unittest.main()