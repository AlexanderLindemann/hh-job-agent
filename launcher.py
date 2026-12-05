#!/usr/bin/env python3
"""
Job Agent Studio - macOS Preflight & Application Launcher
Provides instant visual feedback, cleans zombie ports, checks & auto-builds frontend,
starts app_server.py, and activates Google Chrome with automatic tab reload (preventing cache issues).
"""

import os
import sys
import time
import socket
import signal
import subprocess
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError

PROJECT_DIR = Path(__file__).resolve().parent
os.chdir(PROJECT_DIR)

LAUNCH_LOG_PATH = PROJECT_DIR / "app_launch.log"
SERVER_LOG_PATH = PROJECT_DIR / "studio_server.log"
FRONTEND_DIR = PROJECT_DIR / "frontend"
DIST_DIR = FRONTEND_DIR / "dist"
PYTHON_EXEC = PROJECT_DIR / ".venv" / "bin" / "python"
PORT = int(os.environ.get("PORT", 8000))
APP_URL = f"http://127.0.0.1:{PORT}"

def log(msg: str):
    ts = time.strftime("%H:%M:%S")
    formatted = f"[{ts}] {msg}"
    print(formatted)
    try:
        with open(LAUNCH_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(formatted + "\n")
    except Exception:
        pass

def notify_user(title: str, message: str):
    """Мгновенное уведомление в Центре Уведомлений macOS."""
    clean_msg = message.replace('"', '\\"')
    clean_title = title.replace('"', '\\"')
    script = f'display notification "{clean_msg}" with title "{clean_title}"'
    try:
        subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

def show_error_dialog(title: str, message: str):
    """Показывает нативное модальное окно с ошибкой в macOS."""
    clean_msg = message.replace('"', '\\"').replace("'", "")
    clean_title = title.replace('"', '\\"')
    script = f'display dialog "{clean_msg}" buttons {{"OK"}} default button "OK" with icon stop with title "{clean_title}"'
    try:
        subprocess.run(["osascript", "-e", script], check=False)
    except Exception:
        pass

def is_server_alive(timeout: float = 0.8) -> bool:
    """Проверяет, отвечает ли уже существующий сервер по API."""
    try:
        req = Request(f"{APP_URL}/api/status", headers={"User-Agent": "HHJobAgent-Launcher/1.0"})
        with urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False

def clean_port_if_needed(port: int = PORT):
    """Если порт занят зависшим процессом (но сервер не отвечает), завершает его."""
    try:
        res = subprocess.run(["lsof", "-ti", f":{port}"], capture_output=True, text=True)
        pids = [p.strip() for p in res.stdout.split() if p.strip()]
        for pid in pids:
            # Не убиваем себя
            if int(pid) == os.getpid():
                continue
            log(f"⚠️ Порт {port} занят зависшим процессом (PID: {pid}). Завершение...")
            try:
                os.kill(int(pid), signal.SIGTERM)
                time.sleep(0.3)
                # Если все еще жив, принудительно убиваем
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception as e:
                log(f"⚠️ Ошибка при завершении процесса {pid}: {e}")
    except Exception as e:
        log(f"⚠️ Ошибка проверки lsof: {e}")

def activate_chrome_tab(url: str) -> bool:
    """Ищет уже открытое окно/вкладку в Google Chrome и выводит на передний план (без дубликатов)."""
    apple_script = '''
    tell application "Google Chrome"
        -- Быстрая проверка 1: по заголовку окна (работает моментально и надежно для окон --app)
        repeat with w in windows
            try
                set wTitle to title of w
                if wTitle contains "Job Agent" or wTitle contains "127.0.0.1:8000" or wTitle contains "localhost:8000" then
                    set index of w to 1
                    activate
                    return "activated"
                end if
            end try
        end repeat

        -- Проверка 2: по активной вкладке каждого окна
        repeat with w in windows
            try
                set aTab to active tab of w
                set tUrl to URL of aTab
                if tUrl contains "127.0.0.1:8000" or tUrl contains "localhost:8000" then
                    set index of w to 1
                    activate
                    return "activated"
                end if
            end try
        end repeat
    end tell
    return "not_found"
    '''
    try:
        res = subprocess.run(["osascript", "-e", apple_script], capture_output=True, text=True, timeout=2.0)
        return "activated" in res.stdout
    except Exception:
        return False

def open_in_chrome(url: str):
    """Открывает URL в отдельном окне приложения Google Chrome (--app), гарантированно без дубликатов."""
    if activate_chrome_tab(url):
        log("✅ Существующее окно Job Agent Studio найдено и выведено на передний план.")
        return

    chrome_app = Path("/Applications/Google Chrome.app")
    if chrome_app.exists():
        log(f"🌐 Запуск Google Chrome в режиме отдельного приложения (--app={url})...")
        # Флаг -na открывает отдельное окно веб-приложения, только если окно еще не открыто
        subprocess.run(["open", "-na", "Google Chrome", "--args", f"--app={url}"])
        time.sleep(0.4)
        try:
            subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to activate'], timeout=2.0)
        except Exception:
            pass
    else:
        log(f"🌐 Открытие {url} через системный браузер...")
        subprocess.Popen(["open", url])

def check_and_build_frontend():
    """Проверяет, были ли изменения в frontend/src после последней сборки dist."""
    if not FRONTEND_DIR.exists():
        return

    src_dir = FRONTEND_DIR / "src"
    dist_index = DIST_DIR / "index.html"

    needs_build = False
    if not dist_index.exists():
        needs_build = True
    elif src_dir.exists():
        dist_mtime = dist_index.stat().st_mtime
        for root, _, files in os.walk(src_dir):
            for f in files:
                f_path = Path(root) / f
                if f_path.suffix in [".ts", ".tsx", ".js", ".jsx", ".css", ".html"]:
                    if f_path.stat().st_mtime > dist_mtime:
                        needs_build = True
                        break
            if needs_build:
                break

    if needs_build:
        log("🔨 Обнаружены новые изменения в frontend/src. Сборка интерфейса (npm run build)...")
        notify_user("Job Agent", "Сборка обновленного интерфейса...")
        t0 = time.time()
        try:
            res = subprocess.run(["npm", "run", "build"], cwd=str(FRONTEND_DIR), capture_output=True, text=True, timeout=60)
            elapsed = time.time() - t0
            if res.returncode == 0:
                log(f"✅ Интерфейс успешно скомпилирован за {elapsed:.1f}s")
            else:
                log(f"⚠️ Ошибка сборки интерфейса:\n{res.stderr or res.stdout}")
        except Exception as e:
            log(f"⚠️ Не удалось запустить npm run build: {e}")
    else:
        log("📦 Фронтенд актуален, сборка не требуется.")

def main():
    # Очищаем или инициализируем лог запуска
    with open(LAUNCH_LOG_PATH, "w", encoding="utf-8") as f:
        f.write(f"=== Запуск Job Agent ({time.strftime('%Y-%m-%d %H:%M:%S')}) ===\n")

    log("🚀 Запуск лаунчера Job Agent...")
    notify_user("Job Agent", "Запуск приложения...")

    # 1. Проверяем виртуальное окружение Python
    if not PYTHON_EXEC.exists():
        err_msg = f"Виртуальное окружение Python не найдено:\n{PYTHON_EXEC}\n\nПожалуйста, выполните: python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt"
        log(f"❌ {err_msg}")
        show_error_dialog("Ошибка окружения", err_msg)
        sys.exit(1)

    force_restart = "--restart" in sys.argv or "-r" in sys.argv

    # 2. Проверяем, запущен ли уже сервер и отвечает ли он
    if is_server_alive(timeout=0.6) and not force_restart:
        log("⚡ Сервер уже активен. Активация окна Google Chrome...")
        if activate_chrome_tab(APP_URL):
            log("✅ Существующая вкладка найдена, обновлена и выведена на экран.")
            sys.exit(0)
        else:
            log("🌐 Вкладка не найдена в текущих окнах. Открываем новое окно Chrome...")
            open_in_chrome(APP_URL)
            sys.exit(0)

    # 3. Если сервер не отвечает, освобождаем порт от возможных зависших процессов
    clean_port_if_needed(PORT)

    # 4. Проверяем и при необходимости компилируем фронтенд
    check_and_build_frontend()

    # 5. Запускаем сервер app_server.py
    log(f"🐍 Запуск локального сервера (порт {PORT})...")
    server_env = os.environ.copy()
    server_env["PORT"] = str(PORT)
    server_env["PYTHONUNBUFFERED"] = "1"

    with open(SERVER_LOG_PATH, "w", encoding="utf-8") as s_log:
        server_proc = subprocess.Popen(
            [str(PYTHON_EXEC), str(PROJECT_DIR / "app_server.py")],
            cwd=str(PROJECT_DIR),
            stdout=s_log,
            stderr=subprocess.STDOUT,
            env=server_env
        )

    # 6. Ожидаем старта сервера с быстрым поллингом
    log("⏳ Ожидание готовности сервера...")
    t_start = time.time()
    server_ready = False
    for i in range(50):  # До 5.0 секунд с интервалом 0.1с
        time.sleep(0.1)
        if server_proc.poll() is not None:
            log(f"❌ Процесс сервера неожиданно завершился с кодом {server_proc.returncode}!")
            break
        if is_server_alive(timeout=0.3):
            server_ready = True
            break

    startup_duration = time.time() - t_start

    if not server_ready:
        log(f"❌ Сервер не ответил за {startup_duration:.1f} сек!")
        # Читаем последние строки studio_server.log
        server_err = "Неизвестная ошибка"
        if SERVER_LOG_PATH.exists():
            try:
                with open(SERVER_LOG_PATH, "r", encoding="utf-8") as f:
                    lines = f.readlines()
                    server_err = "".join(lines[-15:])
            except Exception:
                pass
        show_error_dialog(
            "Ошибка запуска Job Agent",
            f"Сервер не смог запуститься.\n\nКод ошибки/лог:\n{server_err}\n\nСмотрите полный лог в studio_server.log"
        )
        if server_proc.poll() is None:
            server_proc.terminate()
        sys.exit(1)

    log(f"✅ Сервер готов за {startup_duration:.2f} сек!")

    # 7. Открываем интерфейс в Chrome
    open_in_chrome(APP_URL)

    # 8. Обработчик сигналов для корректного выхода
    def shutdown_handler(signum, frame):
        log(f"⏹️ Получен сигнал {signum}. Завершение сервера (PID {server_proc.pid})...")
        if server_proc.poll() is None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                server_proc.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    # 9. Держим лаунчер активным, пока работает сервер
    try:
        server_proc.wait()
    except KeyboardInterrupt:
        shutdown_handler(signal.SIGINT, None)

if __name__ == "__main__":
    main()
