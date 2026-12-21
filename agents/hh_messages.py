

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import os
import sys
import json
import time
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from core.llm import get_llm_client
from agents.hh_chats_processor import process_all_unread_chats, load_json
from core.browser_streamer import BrowserStreamer
from core import browser_resilience
from core import db

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
USER_DATA_DIR = os.path.abspath("./browser_data")

def cleanup_stale_singleton_lock(data_dir):
    lock_file = os.path.join(data_dir, "SingletonLock")
    if os.path.exists(lock_file) or os.path.islink(lock_file):
        try:
            os.remove(lock_file)
        except Exception:
            pass

def process_hh_negotiations():
    from core.check_llm_status import ensure_llm_ready_or_exit
    ensure_llm_ready_or_exit("Чаты HeadHunter")
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    settled, _ = db.get_settled_and_failed_urls()
    applied_urls = set(settled)
    llm_client = get_llm_client(cfg.get("lm_studio_url"))

    print("=" * 70)
    print("Проверка сообщений и откликов на hh.ru (Нейросеть + Stealth)")
    hh_chat_period = "3"
    if "--period" in sys.argv:
        try:
            p_idx = sys.argv.index("--period")
            hh_chat_period = sys.argv[p_idx + 1]
        except Exception:
            pass
    print(f"Период проверки диалогов: {hh_chat_period} (дней/режим)")
    print("=" * 70)

    cleanup_stale_singleton_lock(USER_DATA_DIR)
    is_headless = os.environ.get("AGENT_HEADLESS", "0") == "1"
    if "--headless" in sys.argv:
        is_headless = True
    elif "--no-headless" in sys.argv or "--headful" in sys.argv:
        is_headless = False

    hh_auth_state = os.path.join(USER_DATA_DIR, "auth_state.json")
    if not os.path.exists(hh_auth_state):
        hh_auth_state = os.path.abspath("./hh_auth_state.json")
    storage_state_arg = hh_auth_state if os.path.exists(hh_auth_state) else None

    with sync_playwright() as p:
        browser_resilience.arm_macos_early_hide(USER_DATA_DIR, is_headless)
        # Headed на macOS: launch-флаги подавления окна — окно не появляется на
        # экране (вспышки/перехват фокуса исключены); CGS-скрытие — запасной контур.
        window_flags = (
            ["--start-minimized"]
            if (not is_headless and sys.platform == "darwin")
            else ["--start-maximized"]
        )
        kwargs = {
            "user_data_dir": USER_DATA_DIR,
            "headless": is_headless,
            "chromium_sandbox": True,
            "viewport": {"width": 1080, "height": 1920},
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "ignore_default_args": ["--enable-automation"],
            "args": [
                "--test-type",
                "--disable-blink-features=AutomationControlled",
                *window_flags,
                "--no-default-browser-check",
                "--no-first-run",
                "--disable-dev-shm-usage",
                "--disable-gpu"
            ]
        }
        context = p.chromium.launch_persistent_context(**kwargs)
        if not is_headless:
            browser_resilience.hide_agent_window(context, user_data_dir=kwargs.get("user_data_dir"))
        if storage_state_arg and os.path.exists(storage_state_arg):
            try:
                with open(storage_state_arg, "r", encoding="utf-8") as f:
                    state_data = json.load(f)
                    if "cookies" in state_data:
                        context.add_cookies(state_data["cookies"])
            except Exception:
                pass
        context.add_init_script("""
            const _origOpen = window.open;
            window.open = function(url, target, features) {
                return _origOpen.call(this, url, target || '_blank');
            };
            window.close = function() {
                console.log('[Autopilot] Intercepted window.close() call');
            };
        """)

        page = context.pages[0] if (context.pages and not context.pages[0].is_closed()) else context.new_page()
        Stealth().apply_stealth_sync(page)

        streamer = BrowserStreamer(stage_name="Чаты HeadHunter")
        streamer.attach(page, context)

        auth_required = False
        try:
            chat_res = process_all_unread_chats(
                page=page,
                llm_client=llm_client,
                model_name=cfg.get("model_name"),
                resume_text=cfg.get("resume", ""),
                qa_cfg=qa_cfg,
                applied_urls=applied_urls
            )
            if isinstance(chat_res, dict) and chat_res.get("auth_required"):
                auth_required = True
        except Exception as e:
            print(f"Ошибка обработки сообщений в чатах: {e}")
        finally:
            try:
                context.close()
            except Exception:
                pass
        if auth_required:
            sys.exit(3)

if __name__ == "__main__":
    from core.stage_runner import stage_entry
    with stage_entry():
        process_hh_negotiations()
