#!/usr/bin/env python3
"""
Job Agent Studio - Native macOS Desktop Application Entrypoint
Runs FastAPI backend in a daemon thread and launches native WebKit Cocoa window.
"""

import os
import sys
import time
import socket
import threading
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
os.chdir(PROJECT_DIR)
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import uvicorn
import webview
from app_server import app, cleanup_browser_processes, release_all_system_resources

def find_free_port(preferred_port=8000):
    """Проверяет предпочитаемый порт или находит свободный."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(('127.0.0.1', preferred_port)) != 0:
            return preferred_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]

def run_uvicorn(port):
    config = uvicorn.Config(
        app=app,
        host="0.0.0.0",
        port=port,
        log_level="warning",
        access_log=False
    )
    server = uvicorn.Server(config)
    server.run()

def main():
    port = find_free_port(8000)
    os.environ["PORT"] = str(port)
    server_thread = threading.Thread(target=run_uvicorn, args=(port,), daemon=True)
    server_thread.start()

    # Ждем старта локального сервера
    app_url = f"http://127.0.0.1:{port}"
    for _ in range(30):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex(('127.0.0.1', port)) == 0:
                    break
        except Exception:
            pass
        time.sleep(0.1)

    # Запуск нативного окна macOS WebKit
    window = webview.create_window(
        title="Job Agent Studio",
        url=app_url,
        width=1340,
        height=900,
        min_size=(980, 650),
        text_select=True,
        zoomable=True
    )

    try:
        webview.start(debug=False)
    finally:
        release_all_system_resources()

if __name__ == "__main__":
    main()
