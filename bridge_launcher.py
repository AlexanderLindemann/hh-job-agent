#!/usr/bin/env python3
"""
Cross-platform launcher and URI-protocol registrar (hhagent://) for HH Job Agent Bridge.
Starts app_server.py --bridge in the background, waits for /api/health,
and opens the web frontend with #token=<BRIDGE_TOKEN> so users never touch a terminal.
"""

import argparse
import os
import plistlib
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.request import Request, urlopen

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_WEB_URL = os.environ.get("JOB_AGENT_WEB_URL", "https://hh-job-agent.vercel.app").rstrip("/")
DEFAULT_PORT = int(os.environ.get("PORT", 8000))


def _resolve_python() -> str:
    candidates = (
        [PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe", PROJECT_DIR / ".venv" / "Scripts" / "python.exe"]
        if sys.platform == "win32"
        else [PROJECT_DIR / ".venv" / "bin" / "python3", PROJECT_DIR / ".venv" / "bin" / "python"]
    )
    for c in candidates:
        if c.exists():
            return str(c)
    return sys.executable


def _resolve_cli_python() -> str:
    candidates = (
        [PROJECT_DIR / ".venv" / "Scripts" / "python.exe"]
        if sys.platform == "win32"
        else [PROJECT_DIR / ".venv" / "bin" / "python3", PROJECT_DIR / ".venv" / "bin" / "python"]
    )
    for c in candidates:
        if c.exists():
            return str(c)
    return sys.executable


def is_bridge_alive(port: int = DEFAULT_PORT) -> bool:
    try:
        req = Request(f"http://127.0.0.1:{port}/api/health", headers={"User-Agent": "JobAgentLauncher/1.0"})
        with urlopen(req, timeout=1.2) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_bridge_running(port: int = DEFAULT_PORT, wait_seconds: float = 18.0) -> bool:
    if is_bridge_alive(port):
        return True

    py_exec = _resolve_cli_python()
    log_path = PROJECT_DIR / "studio_bridge.log"
    log_f = open(log_path, "a", encoding="utf-8")

    popen_kwargs = {
        "cwd": str(PROJECT_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": log_f,
        "stderr": subprocess.STDOUT,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen(
        [py_exec, "-u", str(PROJECT_DIR / "app_server.py"), "--bridge", "--port", str(port)],
        **popen_kwargs,
    )

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if is_bridge_alive(port):
            return True
        time.sleep(0.4)
    return is_bridge_alive(port)


def _bridge_failure_reason(port: int) -> str:
    """Краткая причина, почему мост не поднялся (AGENTS.md §4: сущность + причина + итог)."""
    try:
        os.listdir(PROJECT_DIR)
    except OSError as exc:
        return (
            f"нет доступа к папке проекта {PROJECT_DIR} ({exc}); "
            "на macOS это TCC-защита Desktop/Documents — мост должен стоять в ~/hh-job-agent"
        )
    if not (PROJECT_DIR / ".venv").exists():
        return f"нет .venv в {PROJECT_DIR} — повторите команду установки"
    tail = ""
    log_path = PROJECT_DIR / "studio_bridge.log"
    if log_path.exists():
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 300))
                tail = fh.read().strip()
        except OSError:
            tail = ""
    reason = f"мост не ответил на порт {port}"
    if tail:
        reason += f"; хвост studio_bridge.log: {tail}"
    return reason


def read_bridge_token() -> str:
    token_path = PROJECT_DIR / ".bridge_token"
    if token_path.exists():
        return token_path.read_text(encoding="utf-8").strip()
    return ""


def open_web_ui(web_url: str = DEFAULT_WEB_URL, port: int = DEFAULT_PORT) -> str:
    ensure_bridge_running(port=port)
    token = read_bridge_token()
    target = f"{web_url.rstrip('/')}/"
    if token:
        target = f"{target}#token={token}"
    webbrowser.open(target)
    return target


def _build_macos_applescript(cli_py: str, script_path: str) -> str:
    """AppleScript для HHJobAgentBridge.app.

    hhagent:// будит мост и НЕ открывает браузер заново (иначе страница Web UI перезагружается).
    ВАЖНО: this_URL — переменная AppleScript-обработчика; она конкатенируется в shell-команду
    через & и не должна интерполироваться f-строкой Python (иначе NameError при регистрации).
    """
    return (
        "on open location this_URL\n"
        f'  do shell script "\\"" & "{cli_py}" & "\\" \\"" & "{script_path}" & "\\" \\"" & this_URL & "\\" >/dev/null 2>&1 &"\n'
        "end open location\n"
        "on run\n"
        f'  do shell script "\\"" & "{cli_py}" & "\\" \\"" & "{script_path}" & " --open >/dev/null 2>&1 &"\n'
        "end run\n"
    )


def register_protocol_handler() -> str:
    """Регистрирует обработчик hhagent:// в текущей ОС (macOS / Linux / Windows)."""
    cli_py = _resolve_cli_python()
    gui_py = _resolve_python()
    script_path = str(Path(__file__).resolve())

    if sys.platform == "darwin":
        apps_dir = Path.home() / "Applications"
        apps_dir.mkdir(parents=True, exist_ok=True)
        app_path = apps_dir / "HHJobAgentBridge.app"
        if app_path.exists():
            import shutil
            shutil.rmtree(app_path, ignore_errors=True)

        applescript = _build_macos_applescript(cli_py, script_path)
        subprocess.run(["osacompile", "-o", str(app_path), "-e", applescript], check=True)

        plist_path = app_path / "Contents" / "Info.plist"
        with open(plist_path, "rb") as f:
            plist_data = plistlib.load(f)
        plist_data["CFBundleIdentifier"] = "com.hhjobagent.bridge"
        plist_data["CFBundleName"] = "HH Job Agent Bridge"
        plist_data["LSUIElement"] = True
        plist_data["CFBundleURLTypes"] = [
            {
                "CFBundleURLName": "HH Job Agent Bridge URL",
                "CFBundleURLSchemes": ["hhagent"],
            }
        ]
        with open(plist_path, "wb") as f:
            plistlib.dump(plist_data, f)

        lsregister = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
        if os.path.exists(lsregister):
            subprocess.run([lsregister, "-f", str(app_path)], check=False)
        return str(app_path)

    if sys.platform.startswith("linux"):
        desktop_dir = Path.home() / ".local" / "share" / "applications"
        desktop_dir.mkdir(parents=True, exist_ok=True)
        desktop_file = desktop_dir / "hhagent-bridge.desktop"
        desktop_file.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=HH Job Agent Bridge\n"
            f'Exec="{cli_py}" "{script_path}" --open %u\n'
            "Terminal=false\n"
            "NoDisplay=true\n"
            "MimeType=x-scheme-handler/hhagent;\n",
            encoding="utf-8",
        )
        subprocess.run(["xdg-mime", "default", "hhagent-bridge.desktop", "x-scheme-handler/hhagent"], check=False)
        return str(desktop_file)

    if sys.platform == "win32":
        import winreg
        cmd = f'"{gui_py}" "{script_path}" --open "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\hhagent") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:HH Job Agent Bridge")
            winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\hhagent\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
        return r"HKCU\Software\Classes\hhagent"

    return "unsupported"


def main():
    parser = argparse.ArgumentParser(description="HH Job Agent Bridge Launcher")
    parser.add_argument("uri", nargs="?", default="", help="Optional hhagent:// URI")
    parser.add_argument("--open", action="store_true", help="Start bridge and open Web UI with #token=")
    parser.add_argument("--register-protocol", action="store_true", help="Register hhagent:// URI handler")
    parser.add_argument("--web-url", default=DEFAULT_WEB_URL)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args, _ = parser.parse_known_args()

    if args.register_protocol:
        res = register_protocol_handler()
        print(f"Registered hhagent:// handler: {res}")

    if args.uri.startswith("hhagent://"):
        uri_action = args.uri[len("hhagent://"):].strip("/").lower()
        if uri_action in ("pair", "auth", "open"):
            url = open_web_ui(web_url=args.web_url, port=args.port)
            print(f"Bridge paired. Opened: {url.split('#')[0]}")
        else:
            ok = ensure_bridge_running(port=args.port)
            print("Bridge running" if ok else f"Failed to start bridge: {_bridge_failure_reason(args.port)}")
    elif args.open:
        url = open_web_ui(web_url=args.web_url, port=args.port)
        print(f"Bridge ready. Opened: {url.split('#')[0]}")
    elif not args.register_protocol:
        ok = ensure_bridge_running(port=args.port)
        print("Bridge running" if ok else f"Failed to start bridge: {_bridge_failure_reason(args.port)}")


if __name__ == "__main__":
    main()
