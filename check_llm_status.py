#!/Users/aleksandrlindemann/Desktop/hh-job-agent/.venv/bin/python
import os
import sys
import json
import time
import subprocess
from typing import Callable, Optional
from urllib.request import Request, urlopen
from urllib.error import URLError

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(PROJECT_DIR)
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
LMS_BIN = os.path.expanduser("~/.lmstudio/bin/lms")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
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
    # 1. Запрос к HTTP endpoint LM Studio /api/v0/models (только если API-сервер поднят)
    if server_up:
        try:
            root_url = base_url.replace("/v1", "").rstrip("/") + "/api/v0/models"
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

    # 2. Напрямую опрашиваем Bionic / LM Studio через lms ps --json (работает даже когда HTTP-сервер остановлен)
    if os.path.exists(LMS_BIN):
        try:
            res = subprocess.run([LMS_BIN, "ps", "--json"], capture_output=True, text=True, timeout=1.5)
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
    print(f"🔄 [LM Studio] Попытка автозапуска сервера на порту {port} через lms CLI...")
    try:
        subprocess.run([LMS_BIN, "server", "start", "--port", str(port), "--cors"], check=True, capture_output=True, text=True, timeout=15)
        time.sleep(2)
        return True
    except Exception as e:
        print(f"⚠️ Не удалось автоматически запустить сервер: {e}")
        return False

def try_autoload_model(model_name):
    if not os.path.exists(LMS_BIN):
        return False
    print(f"🔄 [LM Studio] Модель '{model_name}' не загружена в память. Загружаем через Metal/Apple Silicon...")
    try:
        cmd = [LMS_BIN, "load", model_name, "--identifier", model_name, "-y"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        time.sleep(2)
        return p.returncode == 0
    except Exception as e:
        print(f"⚠️ Не удалось автоматически загрузить модель: {e}")
        return False

def run_test_inference(base_url, model_name, model_type: Optional[str] = None):
    try:
        import llm_tracker
        llm_tracker.start_inference(model_name, "Тест инференса", model_type=model_type)
    except Exception:
        pass

    t0 = time.time()
    try:
        from openai import OpenAI
        client = OpenAI(base_url=base_url, api_key="lm-studio", timeout=45.0)
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "Ты быстрый помощник. Отвечай кратко."},
                    {"role": "user", "content": "Скажи одно слово: РАБОТАЕТ"}
                ],
                temperature=0.1,
                max_tokens=60,
                extra_body={"reasoning_effort": "none"}
            )
        except Exception:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "Ты быстрый помощник. Отвечай кратко."},
                    {"role": "user", "content": "Скажи одно слово: РАБОТАЕТ"}
                ],
                temperature=0.1,
                max_tokens=60
            )
        elapsed = time.time() - t0
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = (getattr(msg, "reasoning_content", "") or "").strip()
        final_ans = content
        if not final_ans:
            import re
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
            import llm_tracker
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
            import llm_tracker
            llm_tracker.end_inference(model=model_name, elapsed_sec=elapsed, error=True, model_type=model_type)
        except Exception:
            pass
        return False, str(e)

def get_model_short_name(model_name: str) -> str:
    if not model_name:
        return "Unknown"
    lower = model_name.lower()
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
        return "Apple Silicon"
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
            from captcha_solver import resolve_vision_model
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
    # Системные метаданные из LM Studio API и Bionic lms CLI (работает даже при выключенном API-сервере)
    metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
    bionic_online = bool(is_up or lms_ok)

    def is_model_actually_loaded(model_id):
        if not bionic_online:
            return False
        # Проверяем по state в /api/v0/models или статусу в lms ps
        for mid, mdata in metadata.items():
            if model_id in mid or mid in model_id:
                if mdata.get("state") == "loaded" or mdata.get("status") in ("idle", "busy", "ready"):
                    return True
        # Резервный поиск в models_list только если metadata пуста
        if is_up and not metadata:
            return any(model_id in mid or mid in model_id for mid in loaded_ids)
        return False

    is_text_loaded = is_model_actually_loaded(text_model)
    is_vision_loaded = is_model_actually_loaded(vision_model)

    if auto_fix and is_up:
        need_text = target_model in (None, "all", "text")
        need_vision = target_model in (None, "all", "vision")
        if (need_text or (is_unified and need_vision)) and not is_text_loaded:
            emit("loading", "Загрузка модели...")
            if try_autoload_model(text_model):
                metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
                bionic_online = bool(is_up or lms_ok)
                is_text_loaded = is_model_actually_loaded(text_model)
                is_vision_loaded = is_model_actually_loaded(vision_model)
        if need_vision and not is_unified and not is_vision_loaded:
            emit("loading", "Загрузка Vision...")
            if try_autoload_model(vision_model):
                metadata, lms_ok = get_lmstudio_metadata(lm_url, server_up=is_up)
                bionic_online = bool(is_up or lms_ok)
                is_vision_loaded = is_model_actually_loaded(vision_model)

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
                    lat = res.get("elapsed_sec", 0.0)
                    spd = res.get("speed_tok_s", 0.0)
                    text_info["latency_sec"] = lat
                    text_info["speed_tok_s"] = spd
                    text_info["checked_at"] = checked_ts
                    vision_info["latency_sec"] = lat
                    vision_info["speed_tok_s"] = spd
                    vision_info["checked_at"] = checked_ts
        else:
            if test_text and is_text_loaded:
                emit("prompting", "Тест промпта...")
                ok, res = run_test_inference(lm_url, text_model, model_type="text")
                if ok and isinstance(res, dict):
                    text_info["latency_sec"] = res.get("elapsed_sec", 0.0)
                    text_info["speed_tok_s"] = res.get("speed_tok_s", 0.0)
                    text_info["checked_at"] = checked_ts
            if test_vision and is_vision_loaded:
                emit("prompting", "Тест Vision...")
                v_ok, v_res = run_test_inference(lm_url, vision_model, model_type="vision")
                if v_ok and isinstance(v_res, dict):
                    vision_info["latency_sec"] = v_res.get("elapsed_sec", 0.0)
                    vision_info["speed_tok_s"] = v_res.get("speed_tok_s", 0.0)
                    vision_info["checked_at"] = checked_ts

    emit("done", "Готово")
    overall_ready = bool(is_up and is_text_loaded)
    both_ready = bool(is_up and is_text_loaded and is_vision_loaded)

    return {
        "server_online": is_up,
        "bionic_online": bionic_online,
        "is_unified": is_unified,
        "server_url": lm_url,
        "ready": overall_ready,
        "both_ready": both_ready,
        "loaded_models_count": len(loaded_ids) or len(metadata),
        "models": {
            "text": text_info,
            "vision": vision_info
        }
    }

def check_llm_health(auto_fix=True, prompt_on_fail=False):
    cfg = load_config()
    lm_url = cfg.get("lm_studio_url", "http://127.0.0.1:1235/v1")
    model_name = cfg.get("model_name", "qwen/qwen3.5-9b")

    print("\n" + "=" * 70)
    print("🧠 ПРОВЕРКА СОСТОЯНИЯ ЛОКАЛЬНОЙ НЕЙРОСЕТИ (LM STUDIO)...")
    print(f"📍 Эндпоинт: {lm_url}")
    print(f"🤖 Целевая модель: {model_name}")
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
        print("\n❌ [ОШИБКА] Локальный сервер LM Studio НЕ отвечает!")
        return False

    loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
    is_loaded = any(model_name in mid or mid in model_name for mid in loaded_model_ids)

    if not is_loaded and auto_fix:
        if try_autoload_model(model_name):
            _, models_list = is_server_responding(lm_url)
            loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
            is_loaded = any(model_name in mid or mid in model_name for mid in loaded_model_ids)

    from captcha_solver import resolve_vision_model
    vision_model = resolve_vision_model(cfg_model=cfg.get("vision_model", ""), lm_studio_url=lm_url)
    is_vision_loaded = False
    if vision_model:
        is_vision_loaded = any(vision_model in mid or mid in vision_model for mid in loaded_model_ids)
        if not is_vision_loaded and auto_fix:
            if try_autoload_model(vision_model):
                _, models_list = is_server_responding(lm_url)
                loaded_model_ids = [m.get("id") for m in models_list if isinstance(m, dict)]
                is_vision_loaded = any(vision_model in mid or mid in vision_model for mid in loaded_model_ids)

    if not is_loaded:
        print(f"\n⚠️ Модель '{model_name}' НЕ загружена в память LM Studio.")
        return False

    ok, res = run_test_inference(lm_url, model_name, model_type="text")
    if not ok:
        print(f"❌ Ошибка тестового ответа нейросети: {res}")
        return False

    print("\n✅ НЕЙРОСЕТИ АКТИВНЫ И ГОТОВЫ К РАБОТЕ!")
    print(f"   • {model_name} (Текст): {res.get('speed_tok_s')} ток/сек ({res.get('elapsed_sec')}с)")
    if is_vision_loaded:
        print(f"   • {vision_model} (Vision): Готова к визуальному аудиту и капче")
    else:
        print(f"   • {vision_model} (Vision): Не загружена в память LM Studio (опционально)")
    return True

if __name__ == "__main__":
    success = check_llm_health(auto_fix=True)
    sys.exit(0 if success else 1)
