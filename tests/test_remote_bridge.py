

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

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True) as ensure, \
             patch.object(bridge_launcher, "read_bridge_token", return_value="tok123"), \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "--open"]):
            bridge_launcher.main()
        ensure.assert_called_once_with(port=8000, force_restart=False)
        wb_open.assert_called_once()
        self.assertIn("#token=tok123", wb_open.call_args[0][0])

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True) as ensure_r, \
             patch.object(bridge_launcher, "read_bridge_token", return_value="tok123"), \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open_r, \
             patch.object(sys, "argv", ["bridge_launcher.py", "--restart", "--open"]):
            bridge_launcher.main()
        ensure_r.assert_called_once_with(port=8000, force_restart=True)
        wb_open_r.assert_called_once()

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

    def test_health_returns_503_degraded_when_db_unavailable_with_cors_headers(self):
        client = TestClient(app_server.app)

        ok = client.get("/api/health", headers={"Origin": "https://hh-job-agent.vercel.app"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json().get("db_ok"))

        with patch.object(app_server.db, "check_db_health", return_value=(False, "unable to open database file")):
            degraded = client.get(
                "/api/health",
                headers={"Origin": "https://hh-job-agent.vercel.app"},
            )
        self.assertEqual(degraded.status_code, 503)
        payload = degraded.json()
        self.assertEqual(payload["status"], "degraded")
        self.assertFalse(payload["db_ok"])
        self.assertIn("unable to open database file", payload["detail"])
        self.assertEqual(
            degraded.headers.get("access-control-allow-origin"),
            "https://hh-job-agent.vercel.app",
        )
        self.assertEqual(
            degraded.headers.get("access-control-allow-private-network"),
            "true",
        )

    def test_bridge_idle_shutdown_respects_http_activity_ws_and_pipeline(self):
        # Активный пайплайн — не выгружаем
        stop, _ = app_server._should_shutdown_for_idle(
            now=2000.0, server_started_at=0.0, last_activity_at=0.0,
            no_clients_since=None, is_running=True, active_ws=0,
            is_bridge=True, idle_timeout=900, initial_grace=60,
        )
        self.assertFalse(stop)

        # Есть недавний HTTP-запрос (polling fallback при заблокированном WS) — не выгружаем
        stop, _ = app_server._should_shutdown_for_idle(
            now=1500.0, server_started_at=0.0, last_activity_at=1000.0,
            no_clients_since=None, is_running=False, active_ws=0,
            is_bridge=True, idle_timeout=900, initial_grace=60,
        )
        self.assertFalse(stop)

        # Прошло >= 900 сек без HTTP, без WS и без пайплайна — штатная выгрузка
        stop, _ = app_server._should_shutdown_for_idle(
            now=2000.0, server_started_at=0.0, last_activity_at=1000.0,
            no_clients_since=None, is_running=False, active_ws=0,
            is_bridge=True, idle_timeout=900, initial_grace=60,
        )
        self.assertTrue(stop)

        # Явное отключение (idle_timeout=0)
        stop, _ = app_server._should_shutdown_for_idle(
            now=99999.0, server_started_at=0.0, last_activity_at=0.0,
            no_clients_since=None, is_running=False, active_ws=0,
            is_bridge=True, idle_timeout=0, initial_grace=60,
        )
        self.assertFalse(stop)

    def test_db_connection_pool_does_not_leak_fds_across_worker_threads(self):
        import threading
        from core import db

        orig_path = db.DB_PATH
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db.DB_PATH = Path(tmp) / "pool_test.db"
                db.close_thread_connection()
                db.init_db()
                fd_dir = Path("/dev/fd")
                baseline = len(list(fd_dir.iterdir())) if fd_dir.exists() else 0

                def _worker():
                    with db.get_connection() as conn:
                        conn.execute("SELECT 1").fetchone()

                for _ in range(60):
                    t = threading.Thread(target=_worker)
                    t.start()
                    t.join()

                if fd_dir.exists():
                    after = len(list(fd_dir.iterdir()))
                    self.assertLessEqual(after - baseline, 10)
        finally:
            db.close_thread_connection()
            db.DB_PATH = orig_path

    def test_bridge_launcher_recovers_unhealthy_bridge_and_supports_restart_uri(self):
        import bridge_launcher

        # Порт занят, но /api/health деградирован -> _terminate_bridge_on_port вызывается до запуска
        with patch.object(bridge_launcher, "is_bridge_alive", side_effect=[False, True]), \
             patch.object(bridge_launcher, "is_port_listening", return_value=True), \
             patch.object(bridge_launcher, "_terminate_bridge_on_port", return_value=True) as term, \
             patch.object(bridge_launcher.subprocess, "Popen") as popen:
            ok = bridge_launcher.ensure_bridge_running(port=8000, wait_seconds=2.0)
        self.assertTrue(ok)
        term.assert_called_once_with(8000)
        popen.assert_called_once()

        # hhagent://restart принудительно перезапускает без повторного открытия браузера
        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True) as ensure, \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "hhagent://restart"]):
            bridge_launcher.main()
        ensure.assert_called_once_with(port=8000, force_restart=True)
        wb_open.assert_not_called()

    def test_bridge_launcher_windows_env_and_protocol_registration(self):
        import types
        import bridge_launcher

        with patch.object(bridge_launcher.sys, "platform", "win32"), \
             patch.object(bridge_launcher, "is_bridge_alive", side_effect=[False, True]), \
             patch.object(bridge_launcher, "is_port_listening", return_value=False), \
             patch.object(bridge_launcher.subprocess, "Popen") as popen:
            ok = bridge_launcher.ensure_bridge_running(port=8000, wait_seconds=2.0)
        self.assertTrue(ok)
        kwargs = popen.call_args[1]
        self.assertEqual(kwargs["env"].get("PYTHONUTF8"), "1")
        self.assertEqual(kwargs["env"].get("PYTHONIOENCODING"), "utf-8")
        self.assertNotIn("start_new_session", kwargs)
        self.assertIn("creationflags", kwargs)

        # Windows URI protocol handler passes "%1" without redundant --open
        recorded_values = []

        class _FakeKey:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            REG_SZ=1,
            CreateKey=lambda root, path: _FakeKey(),
            SetValueEx=lambda key, name, reserved, typ, val: recorded_values.append((name, val)),
        )
        with patch.object(bridge_launcher.sys, "platform", "win32"), \
             patch.dict(sys.modules, {"winreg": fake_winreg}):
            res = bridge_launcher.register_protocol_handler()
        self.assertEqual(res, r"HKCU\Software\Classes\hhagent")
        cmd_val = recorded_values[-1][1]
        self.assertIn('"%1"', cmd_val)
        self.assertNotIn("--open", cmd_val)

    def test_install_ps1_has_no_utf8_bom_for_irm_iex(self):
        ps1 = Path(__file__).resolve().parent.parent / "frontend" / "public" / "install" / "install.ps1"
        raw = ps1.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "install.ps1 must not have UTF-8 BOM (breaks irm | iex in PowerShell 5.1)")
        self.assertTrue(raw.startswith(b"$ErrorActionPreference"))


if __name__ == "__main__":
    unittest.main()
