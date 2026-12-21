#!/usr/bin/env python3
"""
auth/gmail_api_login.py — одноразовая OAuth-авторизация Gmail API (Desktop app).

Логика:
  1. Читает client_secret.json (OAuth-клиент "Desktop app" из Google Cloud Console).
  2. Открывает браузер на Google consent screen (scope gmail.modify, access_type=offline).
  3. Ловит redirect-код локальным http.server на localhost:8765.
  4. Обменивает код на токены через https://oauth2.googleapis.com/token и
     сохраняет gmail_api_token.json (с refresh_token для автопродления).

Запуск:  .venv/bin/python auth/gmail_api_login.py
"""

import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

import requests

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENT_SECRET_PATH = os.path.join(PROJECT_DIR, "client_secret.json")
TOKEN_PATH = os.path.join(PROJECT_DIR, "gmail_api_token.json")

REDIRECT_PORT = 8765
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


def _load_client_info() -> dict:
    if not os.path.exists(CLIENT_SECRET_PATH):
        from core.gmail_api import auth_instructions
        print(auth_instructions())
        sys.exit(2)
    with open(CLIENT_SECRET_PATH, "r", encoding="utf-8") as f:
        info = json.load(f)
    inst = info.get("installed") or info.get("web")
    if not inst or not inst.get("client_id"):
        print(f"client_secret.json не содержит корректного OAuth-клиента: {CLIENT_SECRET_PATH}")
        sys.exit(2)
    return inst


class _CallbackHandler(BaseHTTPRequestHandler):
    """Один раз принимает redirect от Google и сохраняет код."""

    auth_code = None
    auth_error = None

    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        if "code" in qs:
            _CallbackHandler.auth_code = qs["code"][0]
            body = b"<h1>OK</h1><p>Gmail API авторизован. Можно закрыть эту вкладку.</p>"
        elif "error" in qs:
            _CallbackHandler.auth_error = qs["error"][0]
            body = b"<h1>Ошибка</h1><p>Авторизация отклонена. Закройте вкладку.</p>"
        else:
            body = b"<h1>Ожидание...</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # тихий сервер


def main():
    inst = _load_client_info()
    client_id = inst.get("client_id", "")
    client_secret = inst.get("client_secret", "")

    server = HTTPServer(("localhost", REDIRECT_PORT), _CallbackHandler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()

    from urllib.parse import urlencode
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
    })
    url = f"{AUTH_URL}?{params}"

    print("=" * 70)
    print("[Gmail API Login] Откройте браузер и подтвердите доступ к Gmail.")
    print(f"[Gmail API Login] Если браузер не открылся автоматически:\n  {url}")
    print("=" * 70)
    try:
        webbrowser.open(url)
    except Exception:
        pass

    thread.join(timeout=300)
    server.server_close()

    if _CallbackHandler.auth_error:
        print(f"[Gmail API Login] Авторизация отклонена: {_CallbackHandler.auth_error}")
        sys.exit(1)
    if not _CallbackHandler.auth_code:
        print("[Gmail API Login] Не получен код авторизации (таймаут 300 сек).")
        sys.exit(1)

    resp = requests.post(TOKEN_URL, data={
        "code": _CallbackHandler.auth_code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }, timeout=30)
    if resp.status_code != 200:
        print(f"[Gmail API Login] Ошибка обмена кода на токены: HTTP {resp.status_code} {resp.text[:300]}")
        sys.exit(1)

    data = resp.json()
    refresh_token = data.get("refresh_token")
    if not refresh_token and os.path.exists(TOKEN_PATH):
        # Google не выдаёт refresh_token повторно при prompt=consent только иногда;
        # сохраняем старый refresh_token если новый не пришёл.
        try:
            with open(TOKEN_PATH, "r", encoding="utf-8") as f:
                refresh_token = json.load(f).get("refresh_token")
        except Exception:
            refresh_token = None

    token_data = {
        "token": data.get("access_token", ""),
        "refresh_token": refresh_token or "",
        "token_uri": TOKEN_URL,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": SCOPES,
    }
    with open(TOKEN_PATH, "w", encoding="utf-8") as f:
        json.dump(token_data, f, ensure_ascii=False, indent=2)

    print(f"[Gmail API Login] Успешно! Токены сохранены: {TOKEN_PATH}")
    print("Gmail-агент теперь может работать через Gmail API.")


if __name__ == "__main__":
    sys.path.insert(0, PROJECT_DIR)
    main()