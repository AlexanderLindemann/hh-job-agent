#!/Users/aleksandrlindemann/Projects/hh-job-agent/.venv/bin/python
import os
import re
import shutil
import sys
import json
import time
import subprocess
from typing import Callable, Optional, Tuple
from urllib.request import Request, urlopen
from urllib.error import URLError

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")


def _win_no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _run_lms(args: list, timeout: float = 10.0, check: bool = False):
    """Запускает CLI `lms` с UTF-8 декодированием и без всплывающего окна консоли на Windows."""
    return subprocess.run(
        [LMS_BIN, *args],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_win_no_window_flags(),
    )


def _resolve_lms_bin() -> str:
    """Путь к CLI `lms` с учётом платформы (Windows: `lms.exe`/`lms.cmd`) и PATH-фолбэка."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        candidates = [
            os.path.join(home, ".lmstudio", "bin", "lms.exe"),
            os.path.join(home, ".lmstudio", "bin", "lms.cmd"),
        ]
    else:
        candidates = [os.path.join(home, ".lmstudio", "bin", "lms")]
    for c in candidates:
        if os.path.exists(c):
            return c
    return shutil.which("lms") or candidates[0]


LMS_BIN = _resolve_lms_bin()


def find_lmstudio_app() -> Optional[str]:
    """Путь к установленному приложению LM Studio / Bionic (работает даже без lms CLI)."""
    candidates = []
    if sys.platform == "darwin":
        candidates = [
            "/Applications/LM Studio.app",
            "/Applications/Bionic.app",
            os.path.expanduser("~/Applications/LM Studio.app"),
        ]
    elif sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", "")
        if local_appdata:
            candidates.append(os.path.join(local_appdata, "Programs", "LM Studio", "LM Studio.exe"))
            candidates.append(os.path.join(local_appdata, "LM-Studio", "LM Studio.exe"))
            candidates.append(os.path.join(local_appdata, "Programs", "Bionic", "Bionic.exe"))
        if program_files:
            candidates.append(os.path.join(program_files, "LM Studio", "LM Studio.exe"))
            candidates.append(os.path.join(program_files, "Bionic", "Bionic.exe"))
    else:
        candidates = ["/usr/bin/lm-studio", "/opt/LMStudio/lm-studio"]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _hide_macos_llm_app() -> None:
    """Скрывает GUI-окно Bionic / LM Studio на macOS, оставляя фоновый сервис API активным."""
    if sys.platform != "darwin":
        return
    script = (
        'tell application "System Events"\n'
        '  repeat with procName in {"Bionic", "LM Studio"}\n'
        '    if exists process procName then\n'
        '      set visible of process procName to false\n'
        '    end if\n'
        '  end repeat\n'
        'end tell'
    )
    try:
        subprocess.run(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except Exception:
        pass


def launch_lmstudio_app() -> bool:
    """Запускает сервис LM Studio / Bionic в фоне (без всплывающего окна на macOS)."""
    app = find_lmstudio_app()
    if not app:
        return False
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        if sys.platform == "darwin":
            service_bin = os.path.join(app, "Contents", "MacOS", "Bionic")
            if os.path.exists(service_bin):
                subprocess.Popen(
                    [service_bin, "--run-as-service"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            else:
                subprocess.Popen(["open", "-g", "-j", app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.0)
            _hide_macos_llm_app()
        else:
            subprocess.Popen([app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags)
        return True
    except Exception:
        return False

def _get_config_path() -> str:
    try:
        from core import db
        return str(db.get_data_path("config.json"))
    except Exception:
        return CONFIG_PATH


def load_config():
    cfg_path = _get_config_path()
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def is_server_responding(url, timeout=3.0):
    try:
        models_url = url.rstrip("/") + "/models"
        req = Request(models_url, headers={"User-Agent": "JobAgent/1.0"})
        with urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return True, data.get("data", [])
    except Exception:
        return False, []
    return False, []

def get_lmstudio_metadata(base_url="http://127.0.0.1:1235", server_up: bool = True):
    """
    Извлекает системную информацию о моделях из API v0 LM Studio и Bionic lms CLI:
    - архитектура (arch: gemma4, qwen3_5, qwen2vl, llama, etc.)
    - квантование (quantization: 4bit, Q4_K_M, etc.)
    - среда исполнения / бэкенд (mlx, omlx, gguf, metal)
    - контекстное окно (context_length / max_context_length)
    - размер в памяти/VRAM (sizeBytes -> GB)
    Возвращает (meta_dict, lms_ok).
    """
    meta = {}
    lms_ok = False
    if server_up:
        root_base = base_url.replace("/v1", "").rstrip("/")
        if ":11434" in root_base.lower() or "ollama" in root_base.lower():
            try:
                req = Request(f"{root_base}/api/ps", headers={"User-Agent": "JobAgent/1.0"})
                with urlopen(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        ps_payload = json.loads(resp.read().decode("utf-8"))
                        for item in ps_payload.get("models", []) or []:
                            mid = item.get("name") or item.get("model")
                            if not mid:
                                continue
                            details = item.get("details") if isinstance(item.get("details"), dict) else {}
                            sb = item.get("size") or 0
                            meta[mid] = {
                                "arch": details.get("family"),
                                "quantization": details.get("quantization_level"),
                                "compatibility_type": "ollama",
                                "state": "loaded",
                                "status": "idle",
                                "context_length": item.get("context_length"),
                                "size_bytes": sb,
                                "size_formatted": f"{round(sb / (1024**3), 2)} GB" if sb else None,
                            }
            except Exception:
                pass
        else:
            try:
                root_url = root_base + "/api/v0/models"
                req = Request(root_url, headers={"User-Agent": "JobAgent/1.0"})
                with urlopen(req, timeout=1.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        for m in data.get("data", []):
                            mid = m.get("id")
                            if mid:
                                meta[mid] = {
                                    "arch": m.get("arch"),
                                    "quantization": m.get("quantization"),
                                    "compatibility_type": m.get("compatibility_type"),
                                    "state": m.get("state"),
                                    "max_context_length": m.get("max_context_length"),
                                    "loaded_context_length": m.get("loaded_context_length"),
                                    "type": m.get("type")
                                }
            except Exception:
                pass

    if os.path.exists(LMS_BIN):
        try:
            res = _run_lms(["ps", "--json"], timeout=1.5)
            if res.returncode == 0:
                lms_ok = True
                ps_data = json.loads(res.stdout)
                for item in ps_data:
                    mid = item.get("identifier") or item.get("modelKey")
                    if mid:
                        if mid not in meta:
                            meta[mid] = {}
                        sb = item.get("sizeBytes")
                        if sb:
                            meta[mid]["size_bytes"] = sb
                            meta[mid]["size_formatted"] = f"{round(sb / (1024**3), 2)} GB"
                        meta[mid]["status"] = item.get("status")
                        meta[mid]["state"] = "loaded"
                        meta[mid]["parallel"] = item.get("parallel")
                        if item.get("architecture") and not meta[mid].get("arch"):
                            meta[mid]["arch"] = item.get("architecture")
                        q_obj = item.get("quantization")
                        if isinstance(q_obj, dict) and q_obj.get("name") and not meta[mid].get("quantization"):
                            meta[mid]["quantization"] = q_obj.get("name")
                        if item.get("engine") and not meta[mid].get("compatibility_type"):
                            meta[mid]["compatibility_type"] = item.get("engine")
                        if item.get("contextLength"):
                            meta[mid]["context_length"] = item.get("contextLength")
                        if item.get("maxContextLength") and not meta[mid].get("max_context_length"):
                            meta[mid]["max_context_length"] = item.get("maxContextLength")
        except Exception:
            pass

    return meta, lms_ok

def try_autostart_server(port=1235):
    if not os.path.exists(LMS_BIN):
        return False
    print(f"[LM Studio] Попытка автозапуска сервера на порту {port} через lms CLI...")
    try:
        _run_lms(["server", "start", "--port", str(port), "--cors"], timeout=15, check=True)
        time.sleep(2)
        _hide_macos_llm_app()
        return True
    except Exception as e:
        print(f"Не удалось автоматически запустить сервер: {e}")
        return False

def _clean_lms_error(raw_text: str) -> str:
    """Извлекает читаемое сообщение об ошибке из вывода lms CLI (без ANSI/спиннеров)."""
    if not raw_text:
        return ""
    no_ansi = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw_text)
    lines = []
    for chunk in no_ansi.replace("\r", "\n").splitlines():
        s = chunk.strip()
        if not s or s.startswith("Loading "):
            continue
        lines.append(s)
    if not lines:
        return ""
    joined = " ".join(lines)
    if "CAUSE" in joined:
        idx = joined.find("CAUSE")
        joined = joined[idx:]
    return re.sub(r"\s+", " ", joined).strip()[:500]


def _get_loaded_llm_instances() -> list:
    """Возвращает список загруженных в память LLM-инстансов из `lms ps --json` (без эмбеддингов)."""
    if not os.path.exists(LMS_BIN):
        return []
    try:
        ps_res = _run_lms(["ps", "--json"], timeout=5)
        if ps_res.returncode == 0:
            data = json.loads(ps_res.stdout)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and item.get("type") == "llm"]
    except Exception:
        pass
    return []


def _verify_model_loaded_in_lms(model_key: str) -> bool:
    """Проверяет по `lms ps --json`, что целевая LLM реально загружена в память."""
    if not model_key:
        return False
    target = model_key.strip().lower()
    for item in _get_loaded_llm_instances():
        mk = (item.get("modelKey") or "").strip().lower()
        ident = (item.get("identifier") or "").strip().lower()
        if target in (mk, ident) or (mk and (target in mk or mk in target)):
            return True
    return False


def _unload_other_llms(keep_model_key: Optional[str] = None) -> int:
    """Выгружает из памяти все загруженные LLM, кроме keep_model_key. Эмбеддинги не трогает."""
    unloaded = 0
    keep_low = (keep_model_key or "").strip().lower()
    for item in _get_loaded_llm_instances():
        mk = (item.get("modelKey") or "").strip()
        ident = (item.get("identifier") or mk).strip()
        if not ident:
            continue
        if keep_low and (mk.lower() == keep_low or ident.lower() == keep_low):
            continue
        try:
            _run_lms(["unload", ident], timeout=30)
            unloaded += 1
        except Exception:
            pass
    if unloaded > 0:
        time.sleep(1.5)
    return unloaded


def _is_model_loaded_in_metadata(
    model_id: str,
    metadata: dict,
    is_up: bool,
    loaded_ids: list,
    bionic_online: bool
) -> bool:
    """Проверяет фактическую загрузку модели в память по /api/v0/models и lms ps (не по /v1/models)."""
    if not bionic_online or not model_id:
        return False
    for mid, mdata in metadata.items():
        if model_id in mid or mid in model_id:
            if mdata.get("state") == "loaded" or mdata.get("status") in ("idle", "busy", "ready"):
                return True
    if is_up and not metadata:
        return any(model_id in mid or mid in model_id for mid in loaded_ids)
    return False


def try_autoload_model_with_reason(model_name: str, unload_others: bool = True) -> Tuple[bool, str]:
    """Пытается загрузить модель в память Bionic/LM Studio. Возвращает (ok, reason_on_fail)."""
    if not os.path.exists(LMS_BIN):
        return False, "CLI-утилита lms не найдена (~/.lmstudio/bin/lms)"

    if unload_others:
        unloaded = _unload_other_llms(keep_model_key=model_name)
        if unloaded > 0:
            print(f"[LM Studio] Выгружено конкурирующих моделей из памяти: {unloaded}")

    if _verify_model_loaded_in_lms(model_name):
        return True, ""

    backend_label = "Metal/Apple Silicon" if sys.platform == "darwin" else "локальный бэкенд"
    print(f"[LM Studio] Модель '{model_name}' не загружена в память. Загружаем ({backend_label})...")
    try:
        p = _run_lms(["load", model_name, "--identifier", model_name, "-y"], timeout=240)
        time.sleep(1.5)
        raw_err = "\n".join(part for part in (p.stderr, p.stdout) if part)
        clean_err = _clean_lms_error(raw_err)
        if p.returncode != 0:
            reason = clean_err or f"lms load завершился с кодом {p.returncode}"
            print(f"[LM Studio] Ошибка загрузки '{model_name}': {reason}")
            return False, reason
        if not _verify_model_loaded_in_lms(model_name):
            reason = clean_err or (
                f"Модель '{model_name}' не появилась в `lms ps --json` "
                "(вероятно, не хватает свободной RAM под лимитом oMLX/Memory Guard)"
            )
            print(f"[LM Studio] Не удалось загрузить '{model_name}': {reason}")
            return False, reason
        return True, ""
    except subprocess.TimeoutExpired:
        reason = f"Таймаут загрузки модели '{model_name}' (> 4 минут)"
        print(f"{reason}")
        return False, reason
    except Exception as e:
        reason = str(e)
        print(f"Не удалось автоматически загрузить модель: {reason}")
        return False, reason


def try_autoload_model(model_name, unload_others: bool = True):
    ok, _ = try_autoload_model_with_reason(model_name, unload_others=unload_others)
    return ok

def list_available_models():
    """Список LLM-моделей, установленных в Bionic/LM Studio, с флагом загруженности в память.
    Эмбеддинг-модели в список не входят (они служебные для RAG)."""
    models = []
    if not os.path.exists(LMS_BIN):
        return models
    try:
        res = _run_lms(["ls", "--json"], timeout=10)
        if res.returncode != 0:
            return models
        ls_data = json.loads(res.stdout)
    except Exception:
        return models

    loaded_keys = set()
    try:
        ps_res = _run_lms(["ps", "--json"], timeout=5)
        if ps_res.returncode == 0:
            for item in json.loads(ps_res.stdout):
                if item.get("type") == "llm":
                    loaded_keys.add(item.get("identifier") or item.get("modelKey"))
    except Exception:
        pass

    for item in ls_data:
        if item.get("type") != "llm":
            continue
        key = item.get("modelKey")
        if not key:
            continue
        size_bytes = item.get("sizeBytes") or 0
        quant = item.get("quantization")
        quant_name = quant.get("name") if isinstance(quant, dict) else None
        models.append({
            "key": key,
            "display_name": item.get("displayName") or key,
            "short_name": get_model_short_name(key),
            "size_formatted": f"{round(size_bytes / (1024**3), 2)} GB" if size_bytes else None,
            "quantization": quant_name,
            "vision": bool(item.get("vision")),
            "tool_use": bool(item.get("trainedForToolUse")),
            "loaded": key in loaded_keys,
        })
    return models

def switch_active_model(target_key: str, progress_cb: Optional[Callable[[str, str], None]] = None):
    """Переключение активной нейросети: выгрузка старой LLM из памяти и загрузка новой.

    Модель-эмбеддинг (RAG) остаётся в памяти — она лёгкая и нужна для поиска.
    progress_cb(stage, label) вызывается на каждой стадии.
    Возвращает (ok, message).
    """
    available = list_available_models()
    target = next((m for m in available if m["key"] == target_key), None)
    if target is None:
        return False, f"Модель '{target_key}' не найдена в Bionic"

    def emit(stage, label):
        if progress_cb:
            try:
                progress_cb(stage, label)
            except Exception:
                pass

    emit("unloading", "Выгружаем старую нейросеть из памяти...")
    _unload_other_llms(keep_model_key=None)

    emit("loading", f"Загружаем {target['display_name']}...")
    try:
        p = _run_lms(["load", target_key, "--identifier", target_key, "-y"], timeout=240)
        raw_out = "\n".join(part for part in (p.stderr, p.stdout) if part)
        clean_out = _clean_lms_error(raw_out)
        if p.returncode != 0:
            return False, f"Не удалось загрузить модель '{target_key}': {clean_out[:240]}"
    except subprocess.TimeoutExpired:
        return False, f"Загрузка модели '{target_key}' заняла больше 4 минут"
    time.sleep(2)

    if not _verify_model_loaded_in_lms(target_key):
        detail = f": {clean_out[:220]}" if clean_out else ""
        return False, (
            f"Модель '{target_key}' не загрузилась в память{detail} "
            "(возможно, не хватает свободной RAM — проверьте, что старая нейросеть выгружена)"
        )

    emit("config", "Обновляем config.json...")
    try:
        cfg_path = _get_config_path()
        cfg = load_config()
        cfg["model_name"] = target_key
        cfg["vision_model"] = target_key
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        return False, f"Модель загружена, но не удалось обновить config.json: {e}"

    emit("done", "Переключение завершено")
    return True, f"Активная модель переключена на {target['display_name']}"

def run_test_inference(base_url, model_name, model_type: Optional[str] = None):
    try:
        from core import llm_tracker
        llm_tracker.start_inference(model_name, "Тест инференса", model_type=model_type)
    except Exception:
        pass

    t0 = time.time()
    try:
        from openai import OpenAI
        from core.llm import is_muse_model, normalize_reasoning_effort
        client = OpenAI(base_url=base_url, api_key="lm-studio", timeout=45.0)
        eff = normalize_reasoning_effort(model_name, "none")
        test_max_tokens = 256 if is_muse_model(model_name) else 60
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "Ты быстрый помощник. Отвечай кратко."},
                    {"role": "user", "content": "Скажи одно слово: РАБОТАЕТ"}
                ],
                temperature=0.1,
                max_tokens=test_max_tokens,
                extra_body={"reasoning_effort": eff}
            )
        except Exception:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "Ты быстрый помощник. Отвечай кратко."},
                    {"role": "user", "content": "Скажи одно слово: РАБОТАЕТ"}
                ],
                temperature=0.1,
                max_tokens=test_max_tokens
            )
        elapsed = time.time() - t0
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = (getattr(msg, "reasoning_content", "") or "").strip()
        final_ans = content
        if not final_ans:
            cleaned = re.sub(r'<think>.*?</think>', '', reasoning, flags=re.DOTALL).strip()
            final_ans = cleaned or (reasoning.split('\n')[-1].strip() if reasoning else "OK")

        usage = getattr(resp, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        completion_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
        
        reasoning_tokens = 0
        if usage:
            details = getattr(usage, "completion_tokens_details", None)
            if details:
                if isinstance(details, dict):
                    reasoning_tokens = details.get("reasoning_tokens", 0)
                else:
                    reasoning_tokens = getattr(details, "reasoning_tokens", 0)

        speed = round(completion_tokens / elapsed, 1) if elapsed > 0 and completion_tokens > 0 else 0

        try:
            from core import llm_tracker
            llm_tracker.end_inference(
                model=model_name,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
                elapsed_sec=elapsed,
                task="Тест инференса",
                model_type=model_type
            )
        except Exception:
            pass

        return True, {
            "answer": final_ans,
            "elapsed_sec": round(elapsed, 2),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "speed_tok_s": speed
        }
    except Exception as e:
        elapsed = time.time() - t0
        try:
            from core import llm_tracker
            llm_tracker.end_inference(model=model_name, elapsed_sec=elapsed, error=True, model_type=model_type)
        except Exception:
            pass
        return False, str(e)

def get_model_short_name(model_name: str) -> str:
    if not model_name:
        return "Unknown"
    lower = model_name.lower()
    if "muse-glimmer" in lower or "muse_glimmer" in lower:
        return "Muse Glimmer 1.5"
    if "qwen4" in lower or "qwen-4" in lower:
        return "Qwen 4"
    if "qwen3.8" in lower or "qwen-3.8" in lower:
        return "Qwen 3.8"
    if "qwen3.6" in lower or "qwen-3.6" in lower:
        return "Qwen 3.6"
    if "qwen3.5" in lower or "qwen-3.5" in lower:
        return "Qwen 3.5"
    if "qwen2.5-vl" in lower:
        return "Qwen 2.5-VL"
    if "inkling" in lower:
        return "Inkling 2"
    if "nemotron" in lower:
        return "Nemotron 3"
    if "gemma-4" in lower or "gemma 4" in lower or "gemma4" in lower:
        return "Gemma 4"
    if "paligemma" in lower:
        return "PaliGemma"
    if "gemma" in lower:
        return "Gemma"
    if "minicpm" in lower:
        return "MiniCPM-V"
    if "pixtral" in lower:
        return "Pixtral"
    if "llava" in lower:
        return "LLaVA"
    if "internvl" in lower:
        return "InternVL"
    if "phi-3" in lower or "phi-4" in lower:
        return "Phi-Vision"
    if "deepseek-vl" in lower:
        return "DeepSeek-VL"
    if "vl" in lower:
        return "Vision-VL"
    if "qwen" in lower:
        return "Qwen"
    if "deepseek" in lower:
        return "DeepSeek"
    if "llama" in lower:
        return "Llama"
    parts = model_name.split("/")
    return parts[-1][:14]

def _format_context(ctx: Optional[int]) -> str:
    if not ctx:
        return "—"
    if ctx >= 1024:
        return f"{ctx // 1024}k"
    return str(ctx)

def _format_runtime(compat: Optional[str]) -> str:
    if not compat:
        return "Apple Silicon" if sys.platform == "darwin" else "Local GPU/CPU"
    c_lower = compat.lower()
    if "omlx" in c_lower or "mlx" in c_lower:
        return "Apple MLX (Metal)"
    if "gguf" in c_lower or "llama" in c_lower:
        return "llama.cpp (GGUF)"
    return compat.upper()

def get_llm_detailed_status(
    auto_fix=False,
    run_inference=False,
    target_model=None,
    progress_cb: Optional[Callable[[str, str], None]] = None
):
    """
    Быстрая или подробная диагностика обеих нейросетей (Text + Vision).
    Без run_inference опрашивает LM Studio / Bionic, не блокируя UI.
    """
    def emit(stage: str, label: str):
        if progress_cb:
            try:
                progress_cb(stage, label)
            except Exception:
                pass

    cfg = load_config()
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    text_model = cfg.get("model_name", "qwen/qwen3.5-9b")
    vision_model = cfg.get("vision_model", text_model)
    is_unified = (vision_model.strip().lower() == text_model.strip().lower()) or (vision_model.strip().lower() == "auto")
    if vision_model.strip().lower() == "auto":
        try:
            from ats.captcha_solver import resolve_vision_model
            vision_model = resolve_vision_model(cfg_model=vision_model, lm_studio_url=lm_url)
            is_unified = (vision_model.strip().lower() == text_model.strip().lower())
        except Exception:
            vision_model = text_model
            is_unified = True

    emit("server", "Связь с Bionic...")
    is_up, models_list = is_server_responding(lm_url)
    if not is_up and auto_fix:
        emit("server", "Запуск API Bionic...")
        port = 1235
        try:
            from urllib.parse import urlparse
            p_parsed = urlparse(lm_url).port
            if p_parsed:
                port = p_parsed
        except Exception:
            pass
        if try_autostart_server(port=port):
            is_up, models_list = is_server_responding(lm_url)

    loaded_ids = [m.get("id") for m in models_list if isinstance(m, dict)]

    emit("loading", "Проверка модели...")
    metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
    bionic_online = bool(is_up or lms_ok)

    is_text_loaded = _is_model_loaded_in_metadata(text_model, metadata, is_up, loaded_ids, bionic_online)
    is_vision_loaded = _is_model_loaded_in_metadata(vision_model, metadata, is_up, loaded_ids, bionic_online)
    autoload_error = ""
    inference_error = ""

    if auto_fix and is_up:
        need_text = target_model in (None, "all", "text")
        need_vision = target_model in (None, "all", "vision")
        if (need_text or (is_unified and need_vision)) and not is_text_loaded:
            emit("loading", "Загрузка модели...")
            ok_load, load_err = try_autoload_model_with_reason(text_model, unload_others=True)
            if ok_load:
                metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
                bionic_online = bool(is_up or lms_ok)
                is_text_loaded = _is_model_loaded_in_metadata(text_model, metadata, is_up, loaded_ids, bionic_online)
                is_vision_loaded = _is_model_loaded_in_metadata(vision_model, metadata, is_up, loaded_ids, bionic_online)
            else:
                autoload_error = load_err
        if need_vision and not is_unified and not is_vision_loaded:
            emit("loading", "Загрузка Vision...")
            ok_v_load, v_load_err = try_autoload_model_with_reason(vision_model, unload_others=False)
            if ok_v_load:
                metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
                bionic_online = bool(is_up or lms_ok)
                is_vision_loaded = _is_model_loaded_in_metadata(vision_model, metadata, is_up, loaded_ids, bionic_online)
            elif not autoload_error:
                autoload_error = v_load_err

    def find_meta(model_id):
        if model_id in metadata:
            return metadata[model_id]
        for k, v in metadata.items():
            if model_id in k or k in model_id:
                return v
        return {}

    t_meta = find_meta(text_model)
    v_meta = find_meta(vision_model)

    def _model_status(loaded: bool) -> str:
        if is_up and loaded:
            return "ready"
        if not is_up and loaded:
            return "sleeping"
        if bionic_online:
            return "not_loaded"
        return "offline"

    text_info = {
        "name": text_model,
        "short_name": get_model_short_name(text_model),
        "role": "Текст & Логика",
        "description": "Анализ вакансий, генерация писем, ответы на вопросы",
        "loaded": is_text_loaded,
        "status": _model_status(is_text_loaded),
        "latency_sec": 0.0,
        "speed_tok_s": 0.0,
        "system_info": {
            "arch": t_meta.get("arch") or "—",
            "quantization": t_meta.get("quantization") or "—",
            "runtime": _format_runtime(t_meta.get("compatibility_type")),
            "size": t_meta.get("size_formatted") or "—",
            "context": _format_context(t_meta.get("context_length") or t_meta.get("max_context_length")),
            "state": t_meta.get("state") or ("loaded" if is_text_loaded else "not-loaded"),
            "status": t_meta.get("status") or ("idle" if is_text_loaded else "offline")
        }
    }

    vision_info = {
        "name": vision_model,
        "short_name": get_model_short_name(vision_model),
        "role": "Vision & Экран (единая модель)" if is_unified else "Vision & Экран",
        "description": "Визуальный аудит страницы, оверлеи, подтверждение отклика",
        "loaded": is_vision_loaded,
        "status": _model_status(is_vision_loaded),
        "latency_sec": 0.0,
        "speed_tok_s": 0.0,
        "system_info": {
            "arch": v_meta.get("arch") or (t_meta.get("arch") if is_unified else "—"),
            "quantization": v_meta.get("quantization") or (t_meta.get("quantization") if is_unified else "—"),
            "runtime": _format_runtime(v_meta.get("compatibility_type") or (t_meta.get("compatibility_type") if is_unified else None)),
            "size": v_meta.get("size_formatted") or (t_meta.get("size_formatted") if is_unified else "—"),
            "context": _format_context(v_meta.get("context_length") or v_meta.get("max_context_length") or (t_meta.get("context_length") if is_unified else None)),
            "state": v_meta.get("state") or ("loaded" if is_vision_loaded else "not-loaded"),
            "status": v_meta.get("status") or ("idle" if is_vision_loaded else "offline")
        }
    }

    text_inference_ok = not run_inference
    vision_inference_ok = not run_inference

    if run_inference and is_up:
        test_text = target_model in (None, "all", "text")
        test_vision = target_model in (None, "all", "vision")
        checked_ts = time.strftime("%H:%M:%S")

        if is_unified:
            if (test_text or test_vision) and is_text_loaded:
                emit("prompting", "Тест промпта...")
                m_type = target_model if target_model in ("text", "vision") else "text"
                ok, res = run_test_inference(lm_url, text_model, model_type=m_type)
                if ok and isinstance(res, dict):
                    text_inference_ok = True
                    vision_inference_ok = True
                    lat = res.get("elapsed_sec", 0.0)
                    spd = res.get("speed_tok_s", 0.0)
                    text_info["latency_sec"] = lat
                    text_info["speed_tok_s"] = spd
                    text_info["checked_at"] = checked_ts
                    vision_info["latency_sec"] = lat
                    vision_info["speed_tok_s"] = spd
                    vision_info["checked_at"] = checked_ts
                else:
                    text_inference_ok = False
                    vision_inference_ok = False
                    inference_error = str(res)
                    text_info["status"] = "error"
                    text_info["error"] = inference_error
                    vision_info["status"] = "error"
                    vision_info["error"] = inference_error
        else:
            if test_text and is_text_loaded:
                emit("prompting", "Тест промпта...")
                ok, res = run_test_inference(lm_url, text_model, model_type="text")
                if ok and isinstance(res, dict):
                    text_inference_ok = True
                    text_info["latency_sec"] = res.get("elapsed_sec", 0.0)
                    text_info["speed_tok_s"] = res.get("speed_tok_s", 0.0)
                    text_info["checked_at"] = checked_ts
                else:
                    text_inference_ok = False
                    inference_error = str(res)
                    text_info["status"] = "error"
                    text_info["error"] = inference_error
            elif not test_text:
                text_inference_ok = is_text_loaded

            if test_vision and is_vision_loaded:
                emit("prompting", "Тест Vision...")
                v_ok, v_res = run_test_inference(lm_url, vision_model, model_type="vision")
                if v_ok and isinstance(v_res, dict):
                    vision_inference_ok = True
                    vision_info["latency_sec"] = v_res.get("elapsed_sec", 0.0)
                    vision_info["speed_tok_s"] = v_res.get("speed_tok_s", 0.0)
                    vision_info["checked_at"] = checked_ts
                else:
                    vision_inference_ok = False
                    if not inference_error:
                        inference_error = str(v_res)
                    vision_info["status"] = "error"
                    vision_info["error"] = str(v_res)
            elif not test_vision:
                vision_inference_ok = is_vision_loaded

    if autoload_error and not text_info.get("error") and not is_text_loaded:
        text_info["error"] = autoload_error
        if is_unified and not is_vision_loaded:
            vision_info["error"] = autoload_error

    emit("done", "Готово")
    overall_ready = bool(is_up and is_text_loaded and (text_inference_ok if run_inference else True))
    both_ready = bool(overall_ready and is_vision_loaded and (vision_inference_ok if run_inference else True))

    return {
        "server_online": is_up,
        "bionic_online": bionic_online,
        "is_unified": is_unified,
        "server_url": lm_url,
        "ready": overall_ready,
        "both_ready": both_ready,
        "error": autoload_error or inference_error or "",
        "autoload_error": autoload_error,
        "inference_error": inference_error,
        "loaded_models_count": len(loaded_ids) or len(metadata),
        "models": {
            "text": text_info,
            "vision": vision_info
        }
    }

def check_llm_health(auto_fix=True, prompt_on_fail=False, run_inference=True):
    cfg = load_config()
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    print("\n" + "=" * 70)
    print("ПРОВЕРКА СОСТОЯНИЯ ЛОКАЛЬНОЙ НЕЙРОСЕТИ (LM STUDIO)...")
    print(f"Эндпоинт: {lm_url}")
    print(f"Целевая модель: {model_name}")
    print("=" * 70)

    is_up, models_list = is_server_responding(lm_url)
    if not is_up and auto_fix:
        port = 1235
        try:
            from urllib.parse import urlparse
            p_parsed = urlparse(lm_url).port
            if p_parsed:
                port = p_parsed
        except Exception:
            pass
        if try_autostart_server(port=port):
            is_up, models_list = is_server_responding(lm_url)

    if not is_up:
        print("\n [ОШИБКА] Локальный сервер LM Studio НЕ отвечает!")
        return False

    loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
    metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
    bionic_online = bool(is_up or lms_ok)

    is_loaded = _is_model_loaded_in_metadata(model_name, metadata, is_up, loaded_model_ids, bionic_online)

    autoload_err = ""
    if not is_loaded and auto_fix:
        ok_load, autoload_err = try_autoload_model_with_reason(model_name, unload_others=True)
        if ok_load:
            _, models_list = is_server_responding(lm_url)
            loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
            metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
            bionic_online = bool(is_up or lms_ok)
            is_loaded = _is_model_loaded_in_metadata(model_name, metadata, is_up, loaded_model_ids, bionic_online)

    raw_vision_cfg = (cfg.get("vision_model") or "").strip()
    is_unified = (raw_vision_cfg.lower() == model_name.strip().lower())
    vision_model = model_name
    if not is_unified:
        try:
            from ats.captcha_solver import resolve_vision_model
            vision_model = resolve_vision_model(cfg_model=raw_vision_cfg, lm_studio_url=lm_url)
            is_unified = (vision_model.strip().lower() == model_name.strip().lower())
        except Exception:
            vision_model = raw_vision_cfg or model_name
            is_unified = (vision_model.strip().lower() == model_name.strip().lower())

    is_vision_loaded = is_loaded if is_unified else False
    if not is_unified and vision_model:
        is_vision_loaded = _is_model_loaded_in_metadata(vision_model, metadata, is_up, loaded_model_ids, bionic_online)
        if not is_vision_loaded and auto_fix and is_loaded:
            if try_autoload_model(vision_model, unload_others=False):
                _, models_list = is_server_responding(lm_url)
                loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
                metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
                bionic_online = bool(is_up or lms_ok)
                is_vision_loaded = _is_model_loaded_in_metadata(vision_model, metadata, is_up, loaded_model_ids, bionic_online)

    if not is_loaded:
        err_suffix = f" Причина: {autoload_err}" if autoload_err else ""
        print(f"\n Модель '{model_name}' НЕ загружена в память LM Studio.{err_suffix}")
        return False

    if not run_inference:
        print(f"\n Модель '{model_name}' загружена в память и готова к работе.")
        return True

    ok, res = run_test_inference(lm_url, model_name, model_type="text")
    if not ok:
        print(f"Ошибка тестового ответа нейросети: {res}")
        return False

    print("\n НЕЙРОСЕТИ АКТИВНЫ И ГОТОВЫ К РАБОТЕ!")
    print(f"   • {model_name} (Текст): {res.get('speed_tok_s')} ток/сек ({res.get('elapsed_sec')}с)")
    if is_vision_loaded:
        print(f"   • {vision_model} (Vision): Готова к визуальному аудиту и капче")
    else:
        print(f"   • {vision_model} (Vision): Не загружена в память LM Studio (опционально)")
    return True


def ensure_llm_ready_or_exit(stage_name: str = "") -> bool:
    """Предстартовая проверка LLM для агентов. Останавливает процесс (exit code 2), если нейросеть недоступна."""
    already_verified = os.environ.get("LLM_PREFLIGHT_VERIFIED") == "1"
    ready = check_llm_health(auto_fix=True, run_inference=not already_verified)
    if not ready:
        prefix = f"[{stage_name}] " if stage_name else ""
        print(f"\n {prefix}Запуск остановлен: локальная нейросеть недоступна или не загрузилась в память. Работа без LLM невозможна.")
        sys.exit(2)
    return True

if __name__ == "__main__":
    success = check_llm_health(auto_fix=True)
    sys.exit(0 if success else 1)
