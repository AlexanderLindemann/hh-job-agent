

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app_server
from core import llm


class TestRemoteBridgeAndCrossPlatform(unittest.TestCase):
    def test_health_and_pna_preflight_for_vercel_origin(self):
        client = TestClient(app_server.app)

        preflight = client.options(
            "/api/status",
            headers={
                "Origin": "https://hh-job-agent.vercel.app",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-bridge-token",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(
            preflight.headers.get("access-control-allow-origin"),
            "https://hh-job-agent.vercel.app",
        )
        self.assertEqual(
            preflight.headers.get("access-control-allow-private-network"),
            "true",
        )

        health = client.get(
            "/api/health",
            headers={"Origin": "https://hh-job-agent.vercel.app"},
        )
        self.assertEqual(health.status_code, 200)
        data = health.json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["requires_token"])

    def test_external_origin_requires_bridge_token_while_localhost_does_not(self):
        client = TestClient(app_server.app)

        local_res = client.get(
            "/api/status",
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        self.assertEqual(local_res.status_code, 200)

        denied_res = client.get(
            "/api/status",
            headers={"Origin": "https://hh-job-agent.vercel.app"},
        )
        self.assertEqual(denied_res.status_code, 401)
        self.assertEqual(
            denied_res.headers.get("access-control-allow-origin"),
            "https://hh-job-agent.vercel.app",
        )
        self.assertEqual(
            denied_res.headers.get("access-control-allow-private-network"),
            "true",
        )

        wrong_res = client.get(
            "/api/status",
            headers={
                "Origin": "https://hh-job-agent.vercel.app",
                "X-Bridge-Token": "wrong-token",
            },
        )
        self.assertEqual(wrong_res.status_code, 401)

        ok_res = client.get(
            "/api/status",
            headers={
                "Origin": "https://hh-job-agent.vercel.app",
                "X-Bridge-Token": app_server.BRIDGE_TOKEN,
            },
        )
        self.assertEqual(ok_res.status_code, 200)
        self.assertIn("is_running", ok_res.json())

    def test_logs_endpoint_returns_buffer_with_token_protection(self):
        client = TestClient(app_server.app)

        buffer = app_server.pipeline_mgr.logs_buffer
        backup = list(buffer)
        try:
            buffer.append({
                "type": "log",
                "text": "test log line",
                "stage": None,
                "level": "info",
                "timestamp": "00:00:00",
            })

            denied = client.get("/api/logs", headers={"Origin": "https://hh-job-agent.vercel.app"})
            self.assertEqual(denied.status_code, 401)

            ok = client.get(
                "/api/logs",
                headers={
                    "Origin": "https://hh-job-agent.vercel.app",
                    "X-Bridge-Token": app_server.BRIDGE_TOKEN,
                },
            )
            self.assertEqual(ok.status_code, 200)
            logs = ok.json()["logs"]
            self.assertTrue(any(entry.get("text") == "test log line" for entry in logs))

            capped = client.get(
                "/api/logs?limit=1",
                headers={"X-Bridge-Token": app_server.BRIDGE_TOKEN},
            )
            self.assertEqual(capped.status_code, 200)
            self.assertEqual(len(capped.json()["logs"]), 1)
        finally:
            buffer[:] = backup

    def test_websocket_auth_for_external_origin(self):
        client = TestClient(app_server.app)

        with self.assertRaises(Exception):
            with client.websocket_connect(
                "/ws",
                headers={"Origin": "https://hh-job-agent.vercel.app"},
            ) as ws:
                ws.receive_json()

        with client.websocket_connect(
            f"/ws?token={app_server.BRIDGE_TOKEN}",
            headers={"Origin": "https://hh-job-agent.vercel.app"},
        ) as ws:
            msg = ws.receive_json()
            self.assertEqual(msg.get("type"), "init")
            self.assertIn("stages", msg)

    def test_cross_platform_hardware_inference_lock_and_python_resolver(self):
        with tempfile.TemporaryDirectory() as lock_tmp:
            with patch("core.llm.tempfile.gettempdir", return_value=lock_tmp), \
                 patch("core.llm.LAST_VISION_TS_FILE", os.path.join(lock_tmp, "last_vision.time")):
                with llm.hardware_inference_lock("google/gemma-4-26b-a4b-qat"):
                    lock_path = os.path.join(lock_tmp, "hh_job_agent_gpu.lock")
                    self.assertTrue(os.path.exists(lock_path))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            win_py = root / ".venv" / "Scripts" / "python.exe"
            win_py.parent.mkdir(parents=True)
            win_py.write_text("", encoding="utf-8")

            with patch.object(app_server.sys, "platform", "win32"):
                resolved = app_server._resolve_python_executable(root)
                self.assertEqual(Path(resolved), win_py)

    def test_lan_access_endpoint_and_non_loopback_client_auth(self):
        with patch("app_server._get_lan_ip", return_value="192.168.1.42"):
            client = TestClient(app_server.app)
            lan_res = client.get("/api/lan_access")
            self.assertEqual(lan_res.status_code, 200)
            payload = lan_res.json()
            self.assertEqual(payload["ip"], "192.168.1.42")
            self.assertEqual(payload["base_url"], "http://192.168.1.42:8000")
            self.assertEqual(
                payload["url"],
                f"http://192.168.1.42:8000/#token={app_server.BRIDGE_TOKEN}",
            )
            self.assertTrue(payload["is_lan_available"])

        lan_client = TestClient(app_server.app, client=("192.168.1.77", 54321))
        denied = lan_client.get("/api/status")
        self.assertEqual(denied.status_code, 401)

        allowed = lan_client.get(
            "/api/status",
            headers={"X-Bridge-Token": app_server.BRIDGE_TOKEN},
        )
        self.assertEqual(allowed.status_code, 200)

        with self.assertRaises(Exception):
            with lan_client.websocket_connect("/ws") as ws:
                ws.receive_json()

        with lan_client.websocket_connect(f"/ws?token={app_server.BRIDGE_TOKEN}") as ws:
            msg = ws.receive_json()
            self.assertEqual(msg.get("type"), "init")

        unknown_api = client.get("/api/nonexistent_endpoint")
        self.assertEqual(unknown_api.status_code, 404)
        self.assertIn("application/json", unknown_api.headers.get("content-type", ""))

    def test_protocol_uri_wakes_bridge_without_reopening_browser(self):
        import bridge_launcher

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True) as ensure, \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "hhagent://start"]):
            bridge_launcher.main()
        ensure.assert_called_once()
        wb_open.assert_not_called()

    def test_open_flag_starts_bridge_and_opens_web_ui_with_token(self):
        import bridge_launcher

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True), \
             patch.object(bridge_launcher, "read_bridge_token", return_value="tok123"), \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "--open"]):
            bridge_launcher.main()
        wb_open.assert_called_once()
        self.assertIn("#token=tok123", wb_open.call_args[0][0])

    def test_macos_applescript_passes_url_as_applescript_variable(self):
        import bridge_launcher

        script = bridge_launcher._build_macos_applescript("/usr/bin/python3", "/tmp/bridge_launcher.py")
        self.assertIn("on open location this_URL", script)
        self.assertIn('" & this_URL & "', script)
        self.assertNotIn("{this_URL}", script)
        self.assertIn("on run", script)
        self.assertIn("--open", script)

    @unittest.skipUnless(sys.platform == "darwin", "osacompile доступен только на macOS")
    def test_generated_applescript_compiles_with_osacompile(self):
        import subprocess

        import bridge_launcher

        script = bridge_launcher._build_macos_applescript(sys.executable, str(Path(__file__).resolve()))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "TestBridge.app"
            subprocess.run(["osacompile", "-o", str(out), "-e", script], check=True)
            self.assertTrue(out.exists())

    def test_protocol_uri_reports_failure_reason(self):
        import bridge_launcher

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            with patch.object(bridge_launcher, "PROJECT_DIR", proj), \
                 patch.object(bridge_launcher, "ensure_bridge_running", return_value=False), \
                 patch.object(sys, "argv", ["bridge_launcher.py", "hhagent://start"]), \
                 patch("sys.stdout", new_callable=io.StringIO) as out:
                bridge_launcher.main()
            text = out.getvalue()
            self.assertIn("Failed to start bridge", text)
            self.assertIn(".venv", text)

    def test_install_sh_targets_home_project_dir(self):
        import subprocess

        script = Path(__file__).resolve().parent.parent / "frontend" / "public" / "install" / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            desktop_proj = root / "Desktop" / "hh-job-agent"
            desktop_proj.mkdir(parents=True)
            (desktop_proj / "app_server.py").write_text("")
            (desktop_proj / "bridge_launcher.py").write_text("")
            stub_bin = root / "bin"
            stub_bin.mkdir()
            git_stub = stub_bin / "git"
            git_stub.write_text('#!/bin/sh\nmkdir -p "$HOME/hh-job-agent"\nexit 0\n')
            git_stub.chmod(0o755)
            py_stub = stub_bin / "python3"
            py_stub.write_text("#!/bin/sh\nexit 1\n")
            py_stub.chmod(0o755)
            env = dict(os.environ, HOME=str(home), PATH=f"{stub_bin}:/usr/bin:/bin")

            proc = subprocess.run(
                ["bash", str(script)],
                cwd=str(desktop_proj), env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertIn("Клонирование репозитория", proc.stdout)
            self.assertIn(str(home / "hh-job-agent"), proc.stdout)
            self.assertNotIn(str(desktop_proj), proc.stdout)

            (home / "hh-job-agent" / "app_server.py").write_text("")
            (home / "hh-job-agent" / "bridge_launcher.py").write_text("")
            proc2 = subprocess.run(
                ["bash", str(script)],
                cwd=str(desktop_proj), env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertIn("Использование существующей установки", proc2.stdout)
            self.assertIn(str(home / "hh-job-agent"), proc2.stdout)


if __name__ == "__main__":
    unittest.main()
