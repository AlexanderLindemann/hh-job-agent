import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app_server
import llm


class TestRemoteBridgeAndCrossPlatform(unittest.TestCase):
    def test_health_and_pna_preflight_for_vercel_origin(self):
        client = TestClient(app_server.app)

        # Preflight OPTIONS с публичного Vercel origin + Private Network Access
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

        # /api/health открыт для обнаружения моста с Vercel без токена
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

        # Локальный origin проходит без токена
        local_res = client.get(
            "/api/status",
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        self.assertEqual(local_res.status_code, 200)

        # Внешний Vercel origin без токена -> 401 с CORS и PNA заголовками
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

        # Внешний Vercel origin с неверным токеном -> 401
        wrong_res = client.get(
            "/api/status",
            headers={
                "Origin": "https://hh-job-agent.vercel.app",
                "X-Bridge-Token": "wrong-token",
            },
        )
        self.assertEqual(wrong_res.status_code, 401)

        # Внешний Vercel origin с валидным токеном -> 200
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

        # Реальная цепочка: запись в буфер PipelineManager -> чтение через HTTP-эндпоинт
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

            # limit обрезает хвост буфера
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

        # Без токена с Vercel origin соединение должно быть отклонено
        with self.assertRaises(Exception):
            with client.websocket_connect(
                "/ws",
                headers={"Origin": "https://hh-job-agent.vercel.app"},
            ) as ws:
                ws.receive_json()

        # С валидным токеном через query ?token= должен прийти init payload
        with client.websocket_connect(
            f"/ws?token={app_server.BRIDGE_TOKEN}",
            headers={"Origin": "https://hh-job-agent.vercel.app"},
        ) as ws:
            msg = ws.receive_json()
            self.assertEqual(msg.get("type"), "init")
            self.assertIn("stages", msg)

    def test_cross_platform_hardware_inference_lock_and_python_resolver(self):
        with tempfile.TemporaryDirectory() as lock_tmp:
            with patch("llm.tempfile.gettempdir", return_value=lock_tmp), \
                 patch("llm.LAST_VISION_TS_FILE", os.path.join(lock_tmp, "last_vision.time")):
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

        # Не-loopback клиент без Origin (например, GET с телефона в Wi-Fi) обязан передавать токен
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
        # Вызов через protocol-handler (hhagent://start): только будим мост, браузер НЕ открываем заново —
        # иначе страница Web UI перезагружается и диагностика подключения прерывается
        import bridge_launcher

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True) as ensure, \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "hhagent://start"]):
            bridge_launcher.main()
        ensure.assert_called_once()
        wb_open.assert_not_called()

    def test_open_flag_starts_bridge_and_opens_web_ui_with_token(self):
        # Инсталляторный поток (--open без URI): запускаем мост и открываем Web UI с #token=
        import bridge_launcher

        with patch.object(bridge_launcher, "ensure_bridge_running", return_value=True), \
             patch.object(bridge_launcher, "read_bridge_token", return_value="tok123"), \
             patch.object(bridge_launcher.webbrowser, "open") as wb_open, \
             patch.object(sys, "argv", ["bridge_launcher.py", "--open"]):
            bridge_launcher.main()
        wb_open.assert_called_once()
        self.assertIn("#token=tok123", wb_open.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
