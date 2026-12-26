import os
import sys
import json
import re
import time
import tempfile
import threading
import contextlib
from datetime import datetime
from typing import Optional
from openai import OpenAI
from core import llm_tracker

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

LAST_VISION_TS_FILE = os.path.join(tempfile.gettempdir(), "hh_job_agent_last_vision.time")
VISION_COOLDOWN_SEC = 7.0
_INFERENCE_THREAD_LOCK = threading.Lock()

def _get_data_file(filename: str) -> str:
    try:
        from core import db
        return str(db.get_data_path(filename))
    except Exception:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), filename)


def _load_configured_models() -> tuple[str, str]:
    """Читает настроенные имена текстовой и vision-модели из config.json / окружения."""
    text_m = os.environ.get("LLM_MODEL", "").strip().lower()
    vision_m = os.environ.get("VISION_MODEL", "").strip().lower()
    try:
        from pathlib import Path
        cfg_path = Path(_get_data_file("config.json"))
        if not cfg_path.exists():
            cfg_path = Path("./config.json").resolve()
        if cfg_path.exists():
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if not text_m:
                    text_m = (cfg.get("model_name") or "").strip().lower()
                if not vision_m:
                    vision_m = (cfg.get("vision_model") or "").strip().lower()
    except Exception:
        pass
    return text_m, vision_m


def is_unified_model_mode(model_name: str = "") -> bool:
    """
    Возвращает True, если для текста и зрения используется одна и та же единая модель
    (например, qwen/qwen3.5-9b, Gemma 4 или Inkling 2 Mini).
    В этом режиме нет конфликта двух моделей за память GPU и 7с cooldown не нужен.
    """
    text_m, vision_m = _load_configured_models()
    if not text_m:
        return False
    if vision_m == text_m or (vision_m == "auto" and is_vision_model(text_m)):
        if not model_name:
            return True
        m_low = str(model_name).strip().lower()
        return m_low == text_m or text_m in m_low or m_low in text_m
    return False


def is_vision_model(model_name: str) -> bool:
    """
    Определяет, является ли переданная модель мультимодальной моделью компьютерного зрения (Vision/VLM):
    1. Проверяет расширенный перечень сигнатур VLM-моделей (qwen3.5/3.6/3.8, gemma-4, inkling, vl, vision, etc.).
    2. Сопоставляет с активной vision_model из config.json или переменной окружения VISION_MODEL,
       гарантируя, что любая вручную прописанная пользователем модель корректно определяется как VLM.
    """
    if not model_name:
        return False
    lower = str(model_name).lower().strip()

    vision_signatures = (
        "vl", "vision", "clip", "image", "ocr", "llava", "minicpm",
        "pixtral", "internvl", "paligemma", "smolvlm", "glm-4v", "deepseek-vl",
        "cogvlm", "phi-3-vision", "phi-4-multimodal", "gemma-3", "gemma-4",
        "gemma 4", "gemma4", "qwen3.5", "qwen3_5", "qwen3.6", "qwen3.8",
        "qwen4", "qwen4_moe", "inkling", "nemotron-3-nano-omni", "omni", "molmo",
        "muse-glimmer", "muse_glimmer", "muse"
    )
    if any(sig in lower for sig in vision_signatures):
        return True

    try:
        _, cfg_v = _load_configured_models()
        if cfg_v and cfg_v != "auto":
            if lower == cfg_v or cfg_v in lower or lower in cfg_v:
                return True
    except Exception:
        pass

    return False


def is_muse_model(model_name: str) -> bool:
    """Определяет семейство Meta Muse (например meta/muse-glimmer-1.5), у которого нет режима reasoning_effort='none'."""
    if not model_name:
        return False
    lower = str(model_name).lower().strip()
    return any(sig in lower for sig in ("muse-glimmer", "muse_glimmer", "/muse")) or lower.startswith("muse")


def normalize_reasoning_effort(model_name: str, effort: Optional[str]) -> str:
    """
    Приводит reasoning_effort к реально поддерживаемому уровню модели.
    В шаблоне Meta Muse Glimmer 1.5 допустимы только 'low' (8), 'medium' (32), 'high' (256), 'xhigh' (512);
    передача 'none' не поддерживается и молча откатывает движок в дефолтный 'xhigh' (512).
    """
    eff = str(effort or "none").strip().lower()
    if is_muse_model(model_name):
        if eff in ("none", "off", "false", "0", ""):
            return "low"
        if eff not in ("low", "medium", "high", "xhigh"):
            return "low"
    return eff

def _messages_have_images(messages) -> bool:
    """Проверяет, содержит ли запрос изображения (мультимодальный вызов Vision)."""
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False

def wait_for_vision_cooldown():
    """Гарантирует, что тяжелые Metal-буферы после Vision-модели успели сброситься."""
    try:
        if os.path.exists(LAST_VISION_TS_FILE):
            with open(LAST_VISION_TS_FILE, "r") as f:
                content = f.read().strip()
                if content:
                    ts = float(content)
                    elapsed = time.time() - ts
                    if 0 <= elapsed < VISION_COOLDOWN_SEC:
                        rem = VISION_COOLDOWN_SEC - elapsed
                        print(f"[GPU Memory Barrier] Разведение нейросетей во времени: пауза {rem:.1f}с для сброса Metal-буферов после Vision...")
                        time.sleep(rem)
    except Exception:
        pass

def mark_vision_completed():
    """Фиксирует момент завершения инференса модели зрения."""
    try:
        with open(LAST_VISION_TS_FILE, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass

def _acquire_file_lock(lock_file) -> None:
    """Захватывает межпроцессную блокировку файла (POSIX fcntl / Windows msvcrt)."""
    if fcntl is not None:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    elif msvcrt is not None and sys.platform == "win32":
        while True:
            try:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.1)


def _release_file_lock(lock_file) -> None:
    """Освобождает межпроцессную блокировку файла."""
    if fcntl is not None:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
    elif msvcrt is not None and sys.platform == "win32":
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def hardware_inference_lock(model_name: str, is_vision_call: bool = None):
    """
    Глобальный шлюз аппаратного инференса:
    1. Исключает одновременную работу нескольких процессов с локальным GPU.
    2. В режиме двух раздельных моделей выдерживает cooldown между Vision и Text.
    3. В режиме единой мультимодальной модели пропускает 7с cooldown (конфликта моделей нет).
    """
    lock_path = os.path.join(tempfile.gettempdir(), "hh_job_agent_gpu.lock")
    unified = is_unified_model_mode(model_name)
    vision_active = bool(is_vision_call) if is_vision_call is not None else is_vision_model(model_name)

    if not unified and not vision_active:
        wait_for_vision_cooldown()

    lock_file = None
    with _INFERENCE_THREAD_LOCK:
        try:
            lock_file = open(lock_path, "a+", encoding="utf-8")
            _acquire_file_lock(lock_file)
            if not unified and not vision_active:
                wait_for_vision_cooldown()
            yield
        finally:
            if not unified and vision_active:
                mark_vision_completed()
            if lock_file is not None:
                try:
                    _release_file_lock(lock_file)
                except Exception:
                    pass
                try:
                    lock_file.close()
                except Exception:
                    pass

def get_llm_client(base_url="http://127.0.0.1:1235/v1"):
    return OpenAI(base_url=base_url, api_key="lm-studio", timeout=240.0)


_OLLAMA_DEFAULT_CTX_CACHE: Optional[int] = None


def _get_ollama_root_url(client) -> str:
    """Возвращает корневой URL Ollama (например http://127.0.0.1:11434), если клиент указывает на Ollama."""
    raw = str(getattr(client, "base_url", "") or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    low = raw.lower()
    if ":11434" not in low and "ollama" not in low:
        return ""
    root = raw.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3].rstrip("/")
    return root


def _is_ollama_client(client) -> bool:
    return bool(_get_ollama_root_url(client))


def _resolve_ollama_num_ctx() -> int:
    """Выбирает стабильное окно контекста для Ollama (в /v1/chat/completions по умолчанию лишь 4096).
    Константа на машину, чтобы Ollama не выгружал/перезагружал модель между запросами."""
    global _OLLAMA_DEFAULT_CTX_CACHE
    try:
        cfg = _load_config()
        explicit = cfg.get("ollama_num_ctx")
        if isinstance(explicit, int) and explicit >= 4096:
            return min(explicit, 131072)
    except Exception:
        pass
    if _OLLAMA_DEFAULT_CTX_CACHE is not None:
        return _OLLAMA_DEFAULT_CTX_CACHE
    ram_gb = 16.0
    try:
        from core.onboarding import get_system_ram_gb
        ram_gb = float(get_system_ram_gb())
    except Exception:
        ram_gb = 16.0
    if ram_gb >= 20.0:
        _OLLAMA_DEFAULT_CTX_CACHE = 24576
    elif ram_gb >= 10.0:
        _OLLAMA_DEFAULT_CTX_CACHE = 16384
    else:
        _OLLAMA_DEFAULT_CTX_CACHE = 8192
    return _OLLAMA_DEFAULT_CTX_CACHE


def _convert_openai_messages_to_ollama(messages: list) -> list:
    """Преобразует OpenAI-сообщения (включая Vision image_url data URI) в формат Ollama /api/chat."""
    converted = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            text_parts = []
            images = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    text_parts.append(str(part.get("text") or ""))
                elif ptype == "image_url":
                    img_obj = part.get("image_url")
                    img_url = img_obj.get("url", "") if isinstance(img_obj, dict) else str(img_obj or "")
                    if img_url.startswith("data:") and ";base64," in img_url:
                        images.append(img_url.split(";base64,", 1)[1])
                    elif img_url:
                        images.append(img_url)
            entry = {"role": role, "content": "\n".join(p for p in text_parts if p)}
            if images:
                entry["images"] = images
            converted.append(entry)
        else:
            converted.append({"role": role, "content": str(content or "")})
    return converted


def _call_ollama_native_chat(root_url: str, kwargs: dict, num_ctx: int, timeout: float = 240.0):
    """Вызывает нативный Ollama /api/chat с явным options.num_ctx и возвращает OpenAI-совместимый объект."""
    from types import SimpleNamespace
    from urllib.request import Request, urlopen

    options: dict = {"num_ctx": int(num_ctx)}
    if kwargs.get("temperature") is not None:
        options["temperature"] = kwargs["temperature"]
    if kwargs.get("top_p") is not None:
        options["top_p"] = kwargs["top_p"]
    if isinstance(kwargs.get("max_tokens"), int):
        options["num_predict"] = kwargs["max_tokens"]

    payload: dict = {
        "model": kwargs.get("model"),
        "messages": _convert_openai_messages_to_ollama(kwargs.get("messages") or []),
        "stream": False,
        "options": options,
    }
    resp_fmt = kwargs.get("response_format")
    if isinstance(resp_fmt, dict) and resp_fmt.get("type") == "json_object":
        payload["format"] = "json"

    req = Request(
        f"{root_url.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "JobAgent/1.0"},
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    msg_obj = data.get("message") or {}
    content = msg_obj.get("content") or ""
    thinking = msg_obj.get("thinking") or ""
    raw_reason = str(data.get("done_reason") or "stop").lower()
    finish_reason = "length" if raw_reason == "length" else "stop"

    prompt_tokens = int(data.get("prompt_eval_count") or 0)
    completion_tokens = int(data.get("eval_count") or 0)
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, reasoning_content=thinking),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            completion_tokens_details=None,
        ),
    )

def is_model_unloaded_error(err_str: str) -> bool:
    """Определяет ошибки выгруженной или незагруженной модели на сервере Bionic/LM Studio."""
    low = (err_str or "").lower()
    return any(k in low for k in (
        "failed to load model",
        "model is not loaded",
        "no models loaded",
        "model has been unloaded",
        "model unloaded",
        "model not found",
    ))


def safe_chat_completion(client, **kwargs):
    """
    Отказоустойчивая обертка над client.chat.completions.create:
    1. Управляет режимом размышлений (reasoning_effort): по умолчанию 'none' (быстро для скоринга,
       писем и чатов), но допускает точечное включение ('low'/'medium') для сложной навигации.
    2. При включенном reasoning гарантирует достаточный лимит max_tokens, чтобы <think> не съел ответ.
    3. При временной перегрузке Metal/движка (400, 503, changing ownership) делает
       до 3 повторов с паузой (backoff), автоматически очищая несовместимые параметры (extra_body).
    4. Автоматически логирует метрики реального времени через llm_tracker (раздельно Text / Vision).
    5. Авто-эскалация бюджета: если ответ обрезан лимитом токенов (finish_reason='length'),
       повторяет запрос с удвоенным max_tokens (до 8192). Это критично для reasoning-моделей
       (например oq3e-mtp), которые игнорируют reasoning_effort='none' и могут съесть весь
       бюджет на размышления, оставив пустой content.
    """
    explicit_effort = kwargs.pop("reasoning_effort", None)
    model = kwargs.get("model", "qwen/qwen3.5-9b")
    if "extra_body" not in kwargs or not isinstance(kwargs["extra_body"], dict):
        requested_effort = str(explicit_effort or "none").strip().lower()
        kwargs["extra_body"] = {"reasoning_effort": normalize_reasoning_effort(model, requested_effort)}
    elif explicit_effort is not None:
        requested_effort = str(explicit_effort).strip().lower()
        kwargs["extra_body"]["reasoning_effort"] = normalize_reasoning_effort(model, requested_effort)
    elif "reasoning_effort" not in kwargs["extra_body"]:
        requested_effort = "none"
        kwargs["extra_body"]["reasoning_effort"] = normalize_reasoning_effort(model, requested_effort)
    else:
        requested_effort = str(kwargs["extra_body"].get("reasoning_effort", "none")).strip().lower()
        kwargs["extra_body"]["reasoning_effort"] = normalize_reasoning_effort(model, requested_effort)

    active_effort = str(kwargs["extra_body"].get("reasoning_effort", "none")).lower()
    if "max_tokens" in kwargs and isinstance(kwargs["max_tokens"], int):
        if requested_effort not in ("none", "off", "false", "0", ""):
            if kwargs["max_tokens"] < 2048:
                kwargs["max_tokens"] = 2048
        elif active_effort != "none":
            # Модель не поддерживает 'none' (например Muse -> 'low'): гарантируем запас
            # на короткую цепочку мыслей + JSON, чтобы не триггерить Auto-Budget.
            if kwargs["max_tokens"] < 512:
                kwargs["max_tokens"] = 512

    max_retries = kwargs.pop("retries", 3)
    task_desc = kwargs.pop("task_name", "") or ""
    has_images = _messages_have_images(kwargs.get("messages"))
    call_model_type = "vision" if has_images else "text"
    
    t0 = time.time()
    llm_tracker.start_inference(model=model, task=task_desc, model_type=call_model_type)
    last_err = None

    attempt = 0
    max_attempts = max_retries
    model_reload_attempted = False

    while attempt < max_attempts:
        try:
            streamer = None
            try:
                from core.browser_streamer import get_active_streamer
                streamer = get_active_streamer()
            except Exception:
                pass

            if streamer:
                streamer.pause_screencast()
            try:
                ollama_root = _get_ollama_root_url(client)
                with hardware_inference_lock(model, is_vision_call=has_images):
                    if ollama_root:
                        try:
                            resp = _call_ollama_native_chat(
                                ollama_root,
                                kwargs,
                                num_ctx=_resolve_ollama_num_ctx(),
                            )
                        except Exception as ollama_err:
                            if getattr(ollama_err, "code", None) == 404:
                                resp = client.chat.completions.create(**kwargs)
                            else:
                                raise
                    else:
                        resp = client.chat.completions.create(**kwargs)
            finally:
                if streamer:
                    streamer.resume_screencast()
            elapsed = time.time() - t0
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

            # Авто-эскалация бюджета при обрезке по лимиту токенов (finish=length):
            # reasoning-модель могла съесть весь max_tokens на размышления и оставить пустой content.
            choice0 = resp.choices[0] if getattr(resp, "choices", None) else None
            finish_reason = getattr(choice0, "finish_reason", None) if choice0 else None
            if finish_reason == "length" and isinstance(kwargs.get("max_tokens"), int) and kwargs["max_tokens"] < 8192 and attempt < max_attempts - 1:
                old_budget = kwargs["max_tokens"]
                kwargs["max_tokens"] = min(old_budget * 2, 8192)
                llm_tracker.end_inference(
                    model=model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    reasoning_tokens=reasoning_tokens,
                    elapsed_sec=elapsed,
                    task=task_desc,
                    model_type=call_model_type
                )
                print(f"[LLM Auto-Budget] Ответ '{task_desc}' обрезан лимитом {old_budget} токенов (finish=length) — повтор с max_tokens={kwargs['max_tokens']}...")
                attempt += 1
                llm_tracker.start_inference(model=model, task=task_desc, model_type=call_model_type)
                t0 = time.time()
                continue

            llm_tracker.end_inference(
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
                elapsed_sec=elapsed,
                task=task_desc,
                model_type=call_model_type
            )
            return resp
        except Exception as e:
            last_err = e
            err_details = str(e)
            if hasattr(e, "response") and getattr(e.response, "text", None):
                err_details += f" | Response: {e.response.text}"
            elif hasattr(e, "body") and getattr(e, "body", None):
                err_details += f" | Body: {e.body}"
            err_str = err_details.lower()

            if any(k in err_str for k in ["prefill memory guard", "memory guard", "memory pressure", "dynamic ceiling"]):
                if max_attempts < 5:
                    max_attempts = 5
                if attempt < max_attempts - 1:
                    wait_time = 5.0 + attempt * 2.5
                    print(f"[oMLX Memory Pressure] Память кратковременно занята (Metal/VLM буферы). Ожидание сброса ({wait_time:.1f}с, попытка {attempt + 1}/{max_attempts})...")
                    time.sleep(wait_time)
                    attempt += 1
                    continue

            if attempt == 0 and "extra_body" in kwargs:
                if any(k in err_str for k in ["reasoning_effort", "unrecognized", "extra_body", "unexpected keyword"]):
                    kwargs.pop("extra_body", None)
                    time.sleep(1.0)
                    attempt += 1
                    continue

            if attempt == 0 and ("connection error" in err_str or "connection refused" in err_str or "failed to connect" in err_str):
                try:
                    if _is_ollama_client(client):
                        from core.onboarding import _find_ollama_binary, _ensure_ollama_running
                        ollama_bin = _find_ollama_binary()
                        if ollama_bin and _ensure_ollama_running(ollama_bin):
                            time.sleep(1.5)
                            attempt += 1
                            continue
                    else:
                        from core.check_llm_status import try_autostart_server
                        if try_autostart_server(1235):
                            time.sleep(2.5)
                            attempt += 1
                            continue
                except Exception:
                    pass

            if is_model_unloaded_error(err_str):
                if not model_reload_attempted:
                    model_reload_attempted = True
                    try:
                        from core.check_llm_status import try_autoload_model_with_reason
                        with hardware_inference_lock(model, is_vision_call=has_images):
                            ok_reload, reload_err = try_autoload_model_with_reason(model, unload_others=True)
                        if ok_reload:
                            print(f"[LLM Recovery] Модель '{model}' восстановлена в памяти, повторяем запрос...")
                            time.sleep(1.0)
                            attempt += 1
                            if attempt >= max_attempts:
                                max_attempts = attempt + 1
                            continue
                        print(f"[LLM Recovery] Не удалось загрузить '{model}': {reload_err}")
                    except Exception as rec_err:
                        print(f"[LLM Recovery] Ошибка автовосстановления '{model}': {rec_err}")
                attempt = max_attempts - 1

            if attempt < max_attempts - 1:
                wait_time = (attempt + 1) * 2.0
                time.sleep(wait_time)
                attempt += 1
                continue
            else:
                elapsed = time.time() - t0
                llm_tracker.end_inference(model=model, elapsed_sec=elapsed, error=True, model_type=call_model_type)
                print(f"[LLM Error Details] {model}: {err_details}")
                raise last_err

def _build_llm_recovery_stats(model_name: str, t_start: float, prompt_tokens: int, completion_tokens: int) -> dict:
    """Суммарная метрика LLM за все попытки восстановительного вызова (совместима с _merge_llm_stats)."""
    elapsed = time.time() - t_start
    tok_per_sec = round(completion_tokens / elapsed, 1) if elapsed > 0 and completion_tokens > 0 else 0
    return {
        "model": model_name,
        "time_sec": round(elapsed, 2),
        "speed_tok_s": tok_per_sec,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }

def _report_llm_incident(error_message: str):
    """
    Фиксирует инцидент сбоя LLM в реестре ошибок (error_reporter).
    LLM-кластеризация при этом отключена (use_llm=False), чтобы не вызывать нейросеть
    во время её же сбоя; группировка идёт по детерминированной сигнатуре.
    """
    try:
        from core import error_reporter
        error_reporter.report_failure_incident(
            platform="llm",
            source_file="llm.py",
            function_name="llm_json_call_with_recovery",
            error_message=error_message,
            use_llm=False,
            dedupe_seconds=300,
        )
    except Exception as e:
        print(f"[JSON Failure] Не удалось зафиксировать инцидент в error_reporter: {e}")

def llm_json_call_with_recovery(client, model_name, messages, parse_fn, *, temperature=0.15, max_tokens=1200, task_name="", context_label="", max_repair_attempts=2, required_fields=()):
    """
    Единый инструмент LLM-вызовов с гарантией валидного JSON-результата.

    Что делает при невалидном/обрезанном JSON (типичная причина — finish_reason=length,
    ответ упирается в max_tokens и JSON обрывается на середине):
    1. Логирует точную причину сбоя: finish_reason и начало сырого ответа модели.
    2. Делает до max_repair_attempts восстановительных повторов с ремонт-промптом:
       модель видит свой предыдущий ответ и обязана вернуть полный валидный JSON,
       а лимит токенов увеличивается на 400 за каждую попытку.
    3. Если fit_score извлечён regex-фолбэком parse-функции (ответ обрезан до основной структуры),
       сохраняет его как последний резерв и использует при исчерпании повторов.
    4. Если валидный JSON так и не получен — фиксирует инцидент через error_reporter
       (с сырым ответом для диагностики) и возвращает (None, stats).

    Возвращает (data, stats): data — распарсенный JSON или None; stats — суммарные
    метрики за все попытки (model/time_sec/speed_tok_s/prompt_tokens/completion_tokens).
    """
    total_prompt_tokens = 0
    total_completion_tokens = 0
    t_start = time.time()
    current_messages = list(messages)
    current_max_tokens = max_tokens
    last_raw = ""
    last_finish_reason = ""
    salvaged_data = None

    use_ollama_json_mode = _is_ollama_client(client)
    for attempt in range(max_repair_attempts + 1):
        call_kwargs = {
            "model": model_name,
            "messages": current_messages,
            "temperature": temperature,
            "max_tokens": current_max_tokens,
            "task_name": task_name,
        }
        if use_ollama_json_mode:
            call_kwargs["response_format"] = {"type": "json_object"}
        response = safe_chat_completion(client, **call_kwargs)
        usage = getattr(response, "usage", None)
        if usage:
            total_prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
            total_completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)

        choice = response.choices[0]
        content = choice.message.content or ""
        reasoning = getattr(choice.message, "reasoning_content", "") or ""
        last_finish_reason = str(getattr(choice, "finish_reason", "") or "")
        last_raw = content or reasoning

        data = parse_fn(content) or parse_fn(reasoning)
        incomplete = False
        if last_finish_reason == "length":
            incomplete = True
        elif isinstance(data, dict):
            if str(data.get("verdict") or "") == "Извлечено из ответа модели":
                incomplete = True
            elif any(
                (f not in data) or (not isinstance(data.get(f), bool) and not data.get(f))
                for f in required_fields
            ):
                incomplete = True
        if data is not None and not incomplete:
            return data, _build_llm_recovery_stats(model_name, t_start, total_prompt_tokens, total_completion_tokens)
        if data is not None and incomplete and salvaged_data is None:
            salvaged_data = data

        if attempt >= max_repair_attempts:
            break

        print(f"[JSON Recovery] {context_label}: ответ модели не является полным валидным JSON (finish_reason={last_finish_reason or 'stop'}). Восстановительная попытка {attempt + 1}/{max_repair_attempts}...")
        req_hint = f" Обязательные ключи JSON: {', '.join(required_fields)}." if required_fields else ""
        current_messages = current_messages + [
            {"role": "assistant", "content": last_raw},
            {"role": "user", "content": (
                "Предыдущий ответ был обрезан, содержал неверные ключи или не является валидным JSON."
                f"{req_hint} "
                "Верни ТОЛЬКО полный валидный JSON строго по требуемой структуре из исходного промпта — без markdown, пояснений и размышлений. "
                "Сократи текстовые поля (verdict, cover_letter и др.) до 1-2 коротких предложений, "
                "чтобы ответ гарантированно поместился в лимит токенов."
            )},
        ]
        current_max_tokens = min(current_max_tokens + 600, 4096)

    stats = _build_llm_recovery_stats(model_name, t_start, total_prompt_tokens, total_completion_tokens)
    snippet = (last_raw or "").strip()[:400]

    if salvaged_data is not None:
        print(f"[JSON Recovery] {context_label}: полный JSON не получен после {max_repair_attempts + 1} попыток, используется резервный fit_score из обрезанного ответа.")
        return salvaged_data, stats

    print(f"[JSON Failure] {context_label}: валидный JSON не получен после {max_repair_attempts + 1} попыток (finish_reason={last_finish_reason or 'stop'}).")
    print(f"[JSON Failure] Сырой ответ (начало): {snippet!r}")
    _report_llm_incident(f"LLM не вернула валидный JSON ({context_label}, finish_reason={last_finish_reason or 'stop'}): {snippet[:200]}")
    return None, stats

def _repair_truncated_json(raw_text):
    """
    Восстанавливает валидный JSON из обрезанного ответа LLM (finish_reason=length).
    Сохраняет все завершённые пары верхнеуровневого объекта, отбрасывает незавершённую
    строку/пару и закрывает открытые скобки. Для полностью сбалансированного JSON
    возвращает None (ремонт не требуется).
    """
    if not raw_text:
        return None
    text = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
    start = text.find('{')
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape = False
    string_start = -1
    stack = []
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
                string_start = i
            elif ch in '{[':
                stack.append(ch)
                depth += 1
            elif ch in '}]':
                if stack:
                    stack.pop()
                depth -= 1
                if depth == 0:
                    return None
        i += 1

    candidate = text[start:string_start] if in_string else text[start:]
    for _ in range(3):
        candidate = candidate.rstrip()
        candidate = re.sub(r',\s*$', '', candidate)
        candidate = re.sub(r'"[^"\\]*(?:\\.[^"\\])*"\s*:\s*$', '', candidate)
        candidate = candidate.rstrip()
        candidate = re.sub(r',\s*$', '', candidate)

    open_stack = []
    in_s = False
    esc = False
    for ch in candidate:
        if in_s:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_s = False
        else:
            if ch == '"':
                in_s = True
            elif ch in '{[':
                open_stack.append(ch)
            elif ch in '}]':
                if open_stack:
                    open_stack.pop()
    if in_s:
        return None
    suffix = ''.join('}' if b == '{' else ']' for b in reversed(open_stack))
    try:
        data = json.loads(candidate + suffix)
    except Exception:
        return None
    return data if isinstance(data, dict) else None

def extract_json_safely(raw_text):
    if not raw_text:
        return None
        
    clean = raw_text.strip()
    if "```json" in clean:
        clean = clean.split("```json")[1].split("```")[0].strip()
    elif "```" in clean:
        clean = clean.split("```")[1].split("```")[0].strip()
        
    try:
        data = json.loads(clean)
        if "fit_score" in data:
            return data
    except Exception:
        pass

    repaired = _repair_truncated_json(clean)
    if repaired and "fit_score" in repaired:
        return repaired

    match = re.search(r'\{[^{}]*"fit_score"\s*:\s*\d+[^}]*\}', raw_text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            pass
            
    score_match = re.search(r'"fit_score"\s*:\s*(\d+)', raw_text)
    if score_match:
        return {
            "fit_score": int(score_match.group(1)),
            "verdict": "Извлечено из ответа модели"
        }
        
    return None

def _try_load_json(candidate: str, expected_types):
    if not candidate:
        return None
    for raw_cand in (candidate, re.sub(r',\s*([}\]])', r'\1', candidate)):
        try:
            data = json.loads(raw_cand)
            if isinstance(data, expected_types) and not isinstance(data, bool):
                return data
        except Exception:
            pass
    if dict in expected_types:
        repaired = _repair_truncated_json(candidate)
        if isinstance(repaired, dict) and not isinstance(repaired, bool):
            return repaired
    return None


def _parse_json_value(raw_text, expected_types=(dict, list)):
    """
    Универсальное извлечение валидного JSON (dict и/или list) из ответа LLM.
    Корректно обрабатывает <think>, markdown-блоки ```json и висячие запятые.
    """
    if not raw_text:
        return None

    raw_cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
    if not raw_cleaned:
        raw_cleaned = raw_text.strip()

    for fence in ("```json", "```"):
        if fence in raw_cleaned:
            for b in raw_cleaned.split(fence)[1:]:
                cand = b.split("```")[0].strip()
                data = _try_load_json(cand, expected_types)
                if data is not None:
                    return data

    pairs = []
    if dict in expected_types:
        pairs.append(('{', '}'))
    if list in expected_types:
        pairs.append(('[', ']'))

    for open_ch, close_ch in pairs:
        start = raw_cleaned.find(open_ch)
        end = raw_cleaned.rfind(close_ch)
        if start != -1 and end > start:
            data = _try_load_json(raw_cleaned[start:end + 1], expected_types)
            if data is not None:
                return data

    candidates = []
    for open_ch, close_ch in pairs:
        pos = raw_cleaned.find(open_ch)
        if pos != -1:
            candidates.append((pos, open_ch, close_ch))
    candidates.sort(key=lambda item: item[0])

    for first_pos, open_ch, close_ch in candidates:
        depth = 0
        in_string = False
        escape = False
        for i in range(first_pos, len(raw_cleaned)):
            ch = raw_cleaned[i]
            if escape:
                escape = False
                continue
            if ch == '\\':
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if not in_string:
                if ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        data = _try_load_json(raw_cleaned[first_pos:i + 1], expected_types)
                        if data is not None:
                            return data
                        break

    return None


def parse_general_json(raw_text):
    """
    Универсальное извлечение любого валидного JSON словаря из ответа LLM.
    Корректно обрабатывает:
    - Размышления (<think>...</think>) reasoning-моделей
    - Markdown-блоки ```json ... ```
    - Вложенные словари любой глубины (без обрезки по regex { [^{}]* })
    - Опечатки с висячими запятыми перед } и ]
    """
    return _parse_json_value(raw_text, expected_types=(dict,))


def classify_http_error_page_content(
    *,
    url: str,
    http_status: int,
    page_title: str = "",
    headings: Optional[list] = None,
    forms_count: int = 0,
    inputs_count: int = 0,
    buttons: Optional[list] = None,
    body_text: str = "",
    body_len: int = 0,
    client=None,
    model_name: str = "",
) -> dict:
    """
    Семантически проверяет страницу, вернувшую HTTP >= 400 (например, HTTP 404 у SPA/Next.js
    с некорректным статусом ответа): действительно ли это страница ошибки/недоступности,
    или браузер отрендерил полноценный рабочий контент (открытую вакансию, форму отклика,
    карьерный портал и т.п.).

    Возвращает dict:
      {
        "has_live_content": bool,
        "page_type": "live_vacancy_or_form" | "live_content" | "error_not_found"
                     | "closed_or_archived" | "access_denied_or_bot_wall"
                     | "empty_or_broken" | "llm_unavailable",
        "reason": str,
      }
    При недоступности LLM безопасно возвращает has_live_content=False (без эвристик).
    """
    try:
        resolved_model = (model_name or os.environ.get("LLM_MODEL", "")).strip()
        base_url = "http://127.0.0.1:1235/v1"
        if client is None or not resolved_model:
            from pathlib import Path
            cfg_path = Path(_get_data_file("config.json"))
            if not cfg_path.exists():
                cfg_path = Path("./config.json").resolve()
            cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
            base_url = (cfg.get("lm_studio_url") or base_url).strip()
            if not resolved_model:
                resolved_model = (cfg.get("model_name") or "").strip()
        if not resolved_model:
            return {
                "has_live_content": False,
                "page_type": "llm_unavailable",
                "reason": "Не настроена модель LLM для проверки страницы",
            }
        if client is None:
            client = get_llm_client(base_url)

        headings_list = [str(h).strip()[:160] for h in (headings or []) if str(h).strip()][:8]
        buttons_list = [str(b).strip()[:80] for b in (buttons or []) if str(b).strip()][:15]
        snippet = (body_text or "").strip()[:2200]
        total_len = int(body_len or len(snippet))

        prompt = (
            "Ты семантический валидатор загрузки веб-страниц для браузерного агента поиска работы.\n"
            f"Сервер вернул HTTP {http_status} при переходе на URL, но иногда SPA/SSR-сайты (Next.js, Nuxt и др.) "
            "отдают HTTP 404/4xx по ошибке роутинга, одновременно рендеря в браузере полноценную рабочую страницу.\n"
            "Определи по фактическому содержимому DOM, загрузилась ли реальная рабочая страница или это настоящая страница ошибки.\n\n"
            f"URL: {url}\n"
            f"HTTP status: {http_status}\n"
            f"Title: {page_title[:200]}\n"
            f"Headings (h1-h3): {json.dumps(headings_list, ensure_ascii=False)}\n"
            f"Forms count: {int(forms_count)}, visible inputs/selects/textareas: {int(inputs_count)}, body text length: {total_len}\n"
            f"Visible buttons/CTA: {json.dumps(buttons_list, ensure_ascii=False)}\n"
            f"Visible page text excerpt:\n{snippet}\n\n"
            "КРИТЕРИИ:\n"
            "- has_live_content = true ТОЛЬКО если ОСНОВНОЙ контент страницы — это реальная рабочая страница "
            "(открытая вакансия с описанием и/или формой отклика, рабочий карьерный портал, список вакансий или целевой контент, с которым можно работать).\n"
            "- has_live_content = false если ОСНОВНОЕ сообщение страницы — это ошибка/недоступность: "
            "страница не найдена (404), вакансия удалена/закрыта/в архиве, доступ запрещён (403), антибот/Cloudflare/WAF-заглушка, "
            "ошибка сервера (5xx) или пустой/сломанный экран — ДАЖЕ ЕСЛИ вокруг сообщения об ошибке есть шапка сайта, меню навигации, поиск, футер или ссылка «Перейти на главную / другие вакансии».\n\n"
            "Верни строго JSON:\n"
            '{"has_live_content": true/false, '
            '"page_type": "live_vacancy_or_form" | "live_content" | "error_not_found" | "closed_or_archived" | "access_denied_or_bot_wall" | "empty_or_broken", '
            '"reason": "1 короткое предложение на русском"}'
        )

        parsed, _stats = llm_json_call_with_recovery(
            client,
            resolved_model,
            [
                {"role": "system", "content": "Анализируй содержимое страницы по смыслу и отвечай строго валидным JSON."},
                {"role": "user", "content": prompt},
            ],
            parse_general_json,
            temperature=0.0,
            max_tokens=500,
            task_name="http_error_page_check",
            context_label=f"HTTP {http_status} {url[:80]}",
            max_repair_attempts=1,
            required_fields=("has_live_content",),
        )
        if not isinstance(parsed, dict) or "has_live_content" not in parsed:
            return {
                "has_live_content": False,
                "page_type": "llm_unavailable",
                "reason": "LLM не вернула валидный JSON при проверке HTTP-ошибки",
            }

        page_type = str(parsed.get("page_type") or "").strip().lower()
        error_types = {
            "error_not_found",
            "closed_or_archived",
            "access_denied_or_bot_wall",
            "empty_or_broken",
        }
        raw_flag = parsed.get("has_live_content")
        if isinstance(raw_flag, str):
            has_live = raw_flag.strip().lower() == "true"
        else:
            has_live = bool(raw_flag)
        if page_type in error_types:
            has_live = False
        if not page_type:
            page_type = "live_content" if has_live else "error_not_found"

        reason = str(parsed.get("reason") or "").strip()[:240]
        return {
            "has_live_content": has_live,
            "page_type": page_type,
            "reason": reason,
        }
    except Exception as e:
        print(f"[Navigation] Ошибка LLM при проверке содержимого HTTP {http_status} ({url}): {e}")
        return {
            "has_live_content": False,
            "page_type": "llm_unavailable",
            "reason": str(e),
        }


def llm_analyze_ats_page(client, model_name, page_url, page_title, page_snippet, interactive_elements):
    """
    Автономный LLM веб-навигатор:
    Анализирует выжимку элементов DOM сторонней страницы работодателя (с учетом модальных окон) и определяет:
    - Закрыта ли вакансия (404, архив, снята с публикации)
    - Требуется ли предварительная регистрация / вход
    - Требуется ли подтверждение номера телефона / SMS-код (need_user_sms)
    - Требуется ли решение капчи с картинками (need_user_captcha)
    - Является ли страница не формой отклика, а постом/статьей (not_an_ats)
    - Какой элемент нажать для раскрытия формы или подтверждения
    - Готова ли форма к отправке
    """
    prompt = f"""
Ты автономный веб-агент для подачи резюме и отклика на вакансии. Наша цель — ОТПРАВИТЬ РЕЗЮМЕ РАБОТОДАТЕЛЮ.
Мы находимся на внешней странице сайта компании или ATS.

URL страницы: {page_url}
Заголовок: {page_title}
Контекст страницы / активного модального окна:
{page_snippet[:2200]}

Интерактивные элементы страницы (пронумерованы с id):
{json.dumps(interactive_elements[:40], ensure_ascii=False)}

Определи состояние страницы и выбери следующее действие:
1. Если на странице есть подтверждение успешной отправки заявки, верни state="success".
2. Если открыто модальное окно или есть кнопка, которую нужно нажать (например: 'Откликнуться', 'Подать заявку', 'Заполнить анкету', 'Получить код', 'Подтвердить', 'Далее', 'Next', 'Продолжить', 'Готово', 'Понятно', закрыть предупреждение), верни state="need_click_to_open" и укажи click_target_id.
3. Если сайт запрашивает ввод SMS-кода или подтверждение номера телефона, верни state="need_user_sms".
4. If there is an image captcha (выбор светофоров, гидрантов, картинок), верни state="need_user_captcha".
5. Если на странице видна открытая форма отклика с полями ввода, верни state="form_ready".
6. Если вакансия закрыта, архивирована или 404, верни state="closed".
7. Если страница требует обязательной авторизации в личный кабинет (логин/пароль/Госуслуги), верни state="need_login".
8. Если это вообще не страница отклика (например, публикация в соцсети, статья в блоге, пост на LinkedIn без формы), верни state="not_an_ats".

ВЕРНИ ТОЛЬКО JSON строго по структуре:
{{
  "state": "success" | "need_click_to_open" | "need_user_sms" | "need_user_captcha" | "form_ready" | "closed" | "need_login" | "not_an_ats" | "unknown",
  "click_target_id": <число id элемента из списка или null>,
  "reason": "<понятное пояснение на русском языке>"
}}
"""
    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный веб-агент. Анализируй элементы страницы и возвращай только валидный JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=600,
            reasoning_effort="low",
            task_name="ats_page_analysis"
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        return res
    except Exception as e:
        print(f"Ошибка LLM веб-навигатора: {e}")
        return None

def llm_analyze_modal_action(client, model_name, page_title, dialog_text, interactive_elements):
    """
    Автономный LLM навигатор по модальным окнам:
    Анализирует всплывающее окно (предупреждение о мошенниках, согласие, дисклеймер, подтверждение, SMS-код)
    и определяет, какой интерактивный элемент нужно нажать для перехода к контактам или отклику.
    """
    prompt = f"""
Ты экспертный автономный агент поиска работы. Наша главная цель — ДОСТАВИТЬ РЕЗЮМЕ РАБОТОДАТЕЛЮ.
На экране появилось активное модальное окно / всплывающий диалог / оверлей.

Заголовок страницы: {page_title}
Текст модального окна / оверлея:
{dialog_text[:1500]}

Интерактивные элементы модального окна (пронумерованы с id):
{json.dumps(interactive_elements[:35], ensure_ascii=False)}

ЗАДАЧА:
Определи, какое действие требуется выполнить в модальном окне:
1. Если в модальном окне ПРЯМО и однозначно сказано, что для просмотра контактов требуется покупка платной подписки / тарифа (например: 'Hirify Plus', 'доступно только в подписке Plus', 'оформите подписку', 'Upgrade to Premium'), и НЕТ бесплатной кнопки раскрытия контактов — верни action="paywall" и опиши причину в reason. НИКОГДА не возвращай action="click" для кнопок оплаты или перехода к покупке подписки ('Оформить Plus', 'Подробнее о Plus')!
2. Если требуется подтверждение по SMS / проверочный код, верни action="need_user_sms".
3. Если на экране открыто предупреждение о мошенниках, дисклеймер безопасности, запрос подтверждения или кнопка показа уже доступных контактов (например: 'Показать контакты', 'Понятно, показать контакты', 'Я понимаю риски', 'Получить код', 'Подтвердить', 'Понятно', 'Продолжить', 'Согласен', 'Отправить', 'Закрыть'), верни action="click" и click_target_id.
4. Если окно сообщает об успехе ('Заявка принята', 'Спасибо'), верни action="success".

ВЕРНИ ТОЛЬКО JSON:
{{
  "action": "click" | "paywall" | "need_user_sms" | "success" | "none",
  "click_target_id": <число id элемента из списка или null>,
  "reason": "<краткое пояснение на русском языке>"
}}
"""
    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный веб-агент. Анализируй элементы страницы и возвращай только валидный JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=2048,
            reasoning_effort="low",
            task_name="modal_action_analysis"
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        return res
    except Exception as e:
        print(f"Ошибка LLM анализа модального окна: {e}")
        return None


def llm_find_linkedin_expand_button(client, model_name, desc_preview: str, candidates: list):
    """
    Определяет через LLM, нужно ли нажать на кнопку раскрытия полного описания
    вакансии LinkedIn (например, 'more', '...more', 'Show more', 'See more' в блоке 'About the job').
    """
    if not candidates:
        return {"should_click": False, "target_id": None, "reason": "Нет кандидатов"}

    prompt = f"""
Ты веб-агент на странице вакансии LinkedIn (правая панель с описанием).
Часто описание вакансии в блоке "About the job" показано в сокращённом виде и обрывается кнопкой/ссылкой раскрытия полного текста (например, "more", "… more", "Show more", "See more", "Показать больше" и т.п.).

Фрагмент текста описания (начало и конец):
\"\"\"{desc_preview[:1400]}\"\"\"

Интерактивные элементы в правой панели карточки (с id и окружающим контекстом):
{json.dumps(candidates[:20], ensure_ascii=False)}

ЗАДАЧА:
Определи, есть ли среди элементов кнопка или ссылка, нажатие на которую раскроет ПОЛНЫЙ текст описания вакансии.
Правила:
1. Выбирай элемент (should_click=true, target_id=<id>) ТОЛЬКО если он относится к раскрытию/разворачиванию текста описания вакансии (обычно находится внутри блока описания или сразу в конце обрезанного текста "About the job", имеет in_description_block=true или явное назначение раскрыть описание).
2. НИКОГДА не выбирай кнопки отклика (Apply / Easy Apply), сохранения (Save), ссылки на компанию, профиль, фильтры, жалобы (Report), меню действий (More options / Share) или "See more jobs".
3. Если описание уже раскрыто полностью или кнопки раскрытия описания нет — верни should_click=false, target_id=null.

ВЕРНИ ТОЛЬКО JSON:
{{
  "should_click": true | false,
  "target_id": <число id из списка или null>,
  "reason": "<краткое пояснение на русском языке>"
}}
"""
    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный веб-агент. Возвращай строго валидный JSON без пояснений."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.05,
            max_tokens=512,
            task_name="linkedin_expand_description",
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        if isinstance(res, dict):
            return res
        return None
    except Exception as e:
        print(f"Ошибка LLM поиска кнопки раскрытия описания LinkedIn: {e}")
        return None


def llm_analyze_linkedin_external_modal(client, model_name, modal_text: str, interactive_elements: list):
    """
    Анализирует модальное окно LinkedIn перед внешним переходом (например, 'Share your profile?'):
    - находит переключатель согласия поделиться профилем (если он выключен),
    - находит кнопку/ссылку продолжения перехода к отклику на сайте работодателя ('Continue', 'Apply' и т.п.).
    """
    if not interactive_elements:
        return None

    prompt = f"""
Ты веб-агент на странице вакансии LinkedIn. После нажатия кнопки 'Apply' открылось модальное окно перед переходом на внешний сайт работодателя (например, "Share your profile?").

Текст модального окна:
\"\"\"{modal_text[:1500]}\"\"\"

Интерактивные элементы модального окна:
{json.dumps(interactive_elements[:25], ensure_ascii=False)}

ЗАДАЧА:
1. Если в модальном окне есть переключатель / тумблер / чекбокс согласия поделиться профилем с автором вакансии ("Share your profile", "Increase your chance of being viewed", "Share your full profile...") и сейчас он ВЫКЛЮЧЕН (`checked: false`), укажи его id в `share_toggle_id`, чтобы включить его. Если он уже включён (`checked: true`) или его нет — верни `share_toggle_id: null`.
2. Укажи `continue_target_id` для основной кнопки или ссылки, которая подтверждает и продолжает переход к отклику (например: "Continue", "Apply", "Proceed"). НЕ выбирай кнопку закрытия (Dismiss / Close / X) и ссылки на настройки приватности ("privacy settings").

ВЕРНИ ТОЛЬКО JSON:
{{
  "share_toggle_id": <число id или null>,
  "continue_target_id": <число id или null>,
  "reason": "<краткое пояснение на русском>"
}}
"""
    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный веб-агент. Возвращай строго валидный JSON."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.05,
            max_tokens=512,
            reasoning_effort="low",
            task_name="modal_action_analysis",
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        return res if isinstance(res, dict) else None
    except Exception as e:
        print(f"Ошибка LLM анализа модального окна LinkedIn: {e}")
        return None

def llm_analyze_next_step(client, model_name, page_url, page_title, page_snippet, interactive_elements, last_action="", validation_errors=None):
    """
    Автономный LLM веб-анализатор следующего шага:
    Анализирует страницу после заполнения формы, клика или подтверждения
    и определяет следующее действие (клик кнопки отправки/подтверждения, SMS-код, капча, успех, ошибка валидации).
    """
    err_snippet = ""
    if validation_errors:
        err_lines = []
        for e in validation_errors:
            f_name = e.get('field') or e.get('label') or 'Поле ввода'
            m_text = e.get('message', 'Не заполнено')
            t_type = e.get('type') or e.get('tag') or 'input'
            err_lines.append(f"- Поле: '{f_name}' (тип: {t_type}): {m_text}")
        err_snippet = f"\n[ОШИБКИ ВАЛИДАЦИИ ФОРМЫ (САЙТ ПОДТВЕРДИЛ НЕЗАПОЛНЕННЫЕ ПОЛЯ, ТРЕБУЕТСЯ ИХ ЗАПОЛНЕНИЕ!)]:\n" + "\n".join(err_lines) + "\n"

    prompt = f"""
Ты автономный веб-агент для подачи резюме и отклика на вакансии. Наша главная цель — ДОСТАВИТЬ РЕЗЮМЕ РАБОТОДАТЕЛЮ.
Мы находимся на странице вакансии или сторонней карьерной страницы/ATS компании.
{f'Предыдущее действие: {last_action}' if last_action else ''}
{err_snippet}
URL страницы: {page_url}
Заголовок: {page_title}
Фрагмент текста страницы / активного модального окна:
{page_snippet[:2200]}

Интерактивные элементы страницы (пронумерованы с id, указаны type, value, placeholder, is_filled, is_invalid, in_modal):
{json.dumps(interactive_elements[:45], ensure_ascii=False)}

Определи СЛЕДУЮЩИЙ ШАГ для завершения отправки заявки:
1. Если на странице видно подтверждение успешной отправки отклика (например: 'спасибо', 'отклик принят', 'резюме отправлено', 'thank you', 'application submitted', 'мы свяжемся с вами', 'ваша заявка принята', 'успешно'), верни action="success".
2. Если сайт РЕАЛЬНО требует подтверждения номера телефона или ввода проверочного кода из SMS (на форме есть видимое поле ввода кода из СМС, 'Введите код из СМС', 'Enter SMS code', 'Verification code', 'OTP') И НЕТ сообщений об ограничении по стране — верни action="need_user_sms" (если нужно сначала нажать кнопку 'Получить код', укажи action="click" с ее click_target_id или action="need_user_sms"). НИКОГДА не возвращай need_user_sms при сообщении об ограничении доступа по стране или согласии на cookies!
3. Если сайт или модальное окно блокирует доступ или ограничивает прием заявок по стране, региону, гражданству или требует местного резидентства (например: 'You\'re visiting from a foreign country', 'We can only assist candidates with residence in...', 'Only open to residents of...', 'Not hiring from outside...', 'Not available in your country/region', 'Недоступно в вашей стране/регионе', 'Только для резидентов'), верни action="geo_restricted" и укажи причину в reason!
4. Если на странице появилась капча с выбором картинок (гидранты, светофоры, переходы), верни action="need_user_captcha".
5. Если на странице есть ошибки валидации (красные поля, незаполненный пароль, адрес, штат, 'can\'t be blank') ИЛИ в списке элементов есть незаполненные поля (is_filled=false, is_invalid=true):
   - Если нужно выбрать вариант (Yes/No переключатель, кнопка, чекбокс) — верни action="click" с ее click_target_id!
   - Если нужно заполнить текстовые поля, пароли, адреса, выпадающие списки — верни action="fill_form" с кратким перечнем незаполненных полей в reason!
   НИ В КОЕМ СЛУЧАЕ НЕ НАЖИМАЙ КНОПКУ Submit повторно, пока ошибки валидации не устранены!
6. Если поля формы заполнены (или форма не требует дополнительных полей) и нужно нажать кнопку отправки или перехода (например: 'Submit application', 'Submit', 'Откликнуться без регистрации', 'Откликнуться', 'Отправить', 'Подать заявку', 'Send', 'Далее', 'Next', 'Продолжить', 'Готово', 'Понятно', 'Войти и откликнуться'), верни action="click" и ОБЯЗАТЕЛЬНО укажи ее click_target_id!
7. Если в списке элементов есть РЕАЛЬНО ПУСТЫЕ незаполненные поля ввода (is_filled=false), которые требуют данных соискателя, верни action="fill_form".
ВАЖНО: Анализируй ТОЛЬКО реально существующие элементы из списка! Ни в коем случае НЕ придумывай поля, которых нет в списке. Если все имеющиеся поля формы уже заполнены (is_filled=true) и нет ошибок валидации, НЕ возвращай fill_form — возвращай action="click" на кнопку отправки (например 'Submit application' с ее click_target_id)!
8. Если сайт требует обязательной предварительной авторизации в личный кабинет (логин/пароль, SSO, Госуслуги), верни action="need_login".
9. Если вакансия в архиве, снята с публикации или 404, верни action="closed".
10. Если это не сайт отклика (пост в соцсети, статья), верни action="not_an_ats".

ВЕРНИ ТОЛЬКО JSON строго по структуре:
{{
  "action": "success" | "click" | "need_user_sms" | "need_user_captcha" | "fill_form" | "need_login" | "closed" | "geo_restricted" | "not_an_ats" | "none",
  "click_target_id": <число id элемента из списка или null>,
  "reason": "<краткое понятное пояснение на русском языке>"
}}
"""
    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный веб-агент. Анализируй страницу и возвращай только валидный JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=2048,
            reasoning_effort="low",
            task_name="web_next_step_analysis"
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        return res
    except Exception as e:
        print(f"Ошибка LLM анализа следующего шага: {e}")
        return None

def llm_diagnose_application_failure(client, model_name, vacancy_title, company_name, page_url, page_snippet, interactive_elements):
    """
    Нейросеть анализирует страницу, на которой не удалось отправить отклик,
    и устанавливает точную, реальную причину отказа или способ отправить отклик:
    - Вакансия закрыта / архив / 404
    - Требуется предварительная авторизация (логин, SSO, SMS-код)
    - Отклик уже отправлен соискателем ранее
    - Форма требует обязательного заполнения полей, которых нет у соискателя (ИНН, паспорт, гражданство)
    - Кнопка заблокирована из-за валидации (не проставлен чекбокс согласия, не прикреплен файл)
    - Сторонний сайт или редирект не работает (таймаут шлюза)
    """
    prompt = f"""
Ты экспертный автономный агент поиска работы.
Мы перешли на страницу вакансии или внешнего сайта компании, где ранее не удалось отправить отклик.

ВАКАНСИЯ:
Должность: {vacancy_title}
Компания: {company_name}
URL: {page_url}

ФРАГМЕНТ ТЕКСТА СТРАНИЦЫ:
{page_snippet[:1200]}

ИНТЕРАКТИВНЫЕ ЭЛЕМЕНТЫ СТРАНИЦЫ:
{json.dumps(interactive_elements[:35], ensure_ascii=False) if interactive_elements else "[]"}

ЗАДАЧА:
Тщательно и логически проанализируй страницу и установи:
1. Можно ли отправить отклик прямо сейчас через интерфейс?
2. Если да, какое действие нужно совершить (кликнуть селектор / заполнить поле)?
3. Если на экране открыто модальное окно (предупреждение о мошенниках, дисклеймер, запрос подтверждения) и есть кнопка для продолжения (например: 'Понятно, показать контакты', 'Показать контакты', 'Понятно', 'Продолжить', 'Согласен') — can_apply ОБЯЗАТЕЛЬНО должно быть true! action="click"! Укажи target_selector для клика этой кнопки, чтобы закрыть предупреждение и открыть контакты работодателя!
4. Если отправить отклик действительно невозможно или он уже отправлен - установи ТОЧНУЮ, КОНКРЕТНУЮ ПРИЧИНУ.
   Примеры причин:
   - "Вакансия удалена или перемещена в архив на сайте работодателя (404 Not Found)"
   - "Отклик уже отправлен кандидатом ранее (ожидает доставки рекрутеру)"
   - "Внешний сайт требует авторизации через Госуслуги / SMS / корпоративный SSO"
   - "Форма требует обязательного указания паспортных данных или ИНН"
   - "Работодатель приостановил прием откликов на данную позицию"
   - "Внешний портал компании недоступен (таймаут ответа сервера)"

ТРЕБОВАНИЯ:
- Ни в коем случае НЕ констатируй отказ или нестандартную форму, пока на экране есть доступная кнопка (включая кнопки в модальных окнах) для перехода к контактам!
- Краткая, емкая и конкретная формулировка
- БЕЗ длинных тире (—)
- БЕЗ точки в конце предложения

ВЕРНИ ТОЛЬКО JSON строго по структуре:
{{
  "can_apply": <true/false>,
  "is_already_applied": <true/false>,
  "is_archived_or_closed": <true/false>,
  "action": "<click / fill / none>",
  "target_selector": "<css селектор элемента для клика или null>",
  "exact_failure_reason": "<точная человекопонятная причина>"
}}
"""
    print(f"[LLM Диагностика] Анализируем состояние страницы через {model_name}...")
    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты экспертный аналитический веб-агент. Анализируй состояние страницы строго логически и возвращай валидный JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=1500,
            timeout=45.0,
            reasoning_effort="low",
            task_name="ats_failure_diagnosis"
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        res = parse_general_json(content) or parse_general_json(reasoning)
        if res and isinstance(res, dict):
            reason_txt = res.get("exact_failure_reason") or res.get("exact_reason") or ""
            if reason_txt:
                cleaned = clean_screening_answer(reason_txt)
                res["exact_failure_reason"] = cleaned
                res["exact_reason"] = cleaned
            return res
    except Exception as e:
        print(f"Ошибка LLM диагностики страницы: {e}")
    return None

def log_question_to_queue(question_text, answer_text, source="questionnaire"):
    try:
        from core import db
        db.log_employer_question(question_text, answer_text, source=source)
        llm_tracker.record_question_processed()
    except Exception:
        pass

def clean_screening_answer(text):
    """
    Очищает ответ от типичных маркеров нейросети и утечек рассуждений (CoT):
    - Убирает <think> теги
    - Убирает английские служебные инструкции ('Need answer...', 'Could say:', 'Could be:')
    - Убирает длинное тире (—)
    - Убирает точку в самом конце предложения
    - Срезает шаблонные вступления ('Здравствуйте', 'Являясь специалистом...', 'Ответ:')
    """
    if not text:
        return ""
    s = str(text).strip()
    
    s = re.sub(r'<think>.*?</think>', '', s, flags=re.DOTALL)
    s = re.sub(r'<think>.*', '', s, flags=re.DOTALL)
    
    s = re.sub(r'^```[a-zA-Z]*\n?', '', s)
    s = re.sub(r'\n?```$', '', s)
    
    s = s.strip().strip('"\'«»')
    
    cot_patterns = [
        r'^(Need\s+[^:\n]*[:\.\-]\s*)',
        r'^(Could say[:\s]*|Could be[:\s]*|Answer[:\s]*|Here is[^:\n]*[:\.\-]\s*)',
        r'^(Russian[\.\s,]*|Avoid long dash[\.\s,]*|Use hyphen[\.\s,]*|No final dot[\.\s,]*)+',
        r'^(In Russian[:\s]*|Candidate response[:\s]*)',
        r'^(Ответ\s*[:\-]\s*|Предварительный ответ\s*[:\-]\s*)'
    ]
    changed = True
    while changed:
        changed = False
        s = s.strip().strip('"\'«»')
        for pat in cot_patterns:
            new_s = re.sub(pat, '', s, flags=re.IGNORECASE).strip().strip('"\'«»')
            if new_s != s:
                s = new_s
                changed = True

    s = s.replace('—', '-').replace('–', '-')
    
    s = re.sub(r'[\.\s]+$', '', s)
    
    s = re.sub(r'^(Здравствуйте!?\s*|Добрый день!?\s*|Приветствую!?\s*)', '', s, flags=re.IGNORECASE)
    s = re.sub(r'^(Являясь[^,]+,\s*|Как опытный[^,]+,\s*|Будучи[^,]+,\s*)', '', s, flags=re.IGNORECASE)
    s = re.sub(r'^(В рамках своей профессиональной деятельности\s*,?\s*)', '', s, flags=re.IGNORECASE)
    
    s = s.strip().strip('"\'«»')

    if re.search(r'\b(need\b|sentences\b|avoid\b|could be\b|hyphen\b|final dot\b)', s, re.IGNORECASE):
        if not re.search(r'[А-Яа-я]', s):
            return ""

    return s

def is_technical_question(question_text: str) -> bool:
    """
    Определяет, является ли вопрос техническим заданием, вопросом по коду, синтаксису,
    теории Java/SQL/Postgres или алгоритмической задачей.
    Ответы на такие вопросы НЕ ДОЛЖНЫ сохраняться в qa_answers.json!
    """
    if not question_text:
        return False
    q_low = question_text.lower()
    
    code_markers = [
        "public class", "static {", "public static", "system.out", "void main",
        "create index", "select *", "select ", "from public.", "group by",
        "transient", "volatile", "synchronized", "serializable",
        "a--", "--a", "++a", "a++", "==", "!=", "->", "{", "}", ";",
        "b-tree", "acid", "multithreading", "garbage collector", "jvm",
        "clientpayment", "tab1", "tab2", "byte ", "byte x", "byte y", "byte z",
        "(byte)", "overflow", "переполнение"
    ]
    if any(m in q_low for m in code_markers):
        return True

    tech_keywords = [
        "субд", "postgres", "индекс", "таблиц", "запрос", "sql", "джоин", "join",
        "класс ", "метод", "аннотац", "сериализац", "jpa", "hibernate",
        "компиляц", "исключен", "exception", "stream api", "коллекци",
        "многопоточ", "поток", "дедлок", "deadlock", "партици",
        "какое значение будет выведено", "что выведет", "для чего используется ключевое слово",
        "с какими проблемами, можно столкнуться", "для каких целей мы можем использовать данный индекс",
        "какое значение будет в переменной"
    ]
    if any(k in q_low for k in tech_keywords):
        return True
        
    return False

def solve_known_technical_question(question_text: str, options: list = None):
    """
    Детерминированное решение типовых технических задач работодателей
    с математической и синтаксической точностью (Java overflow, SQL Cartesian, Class A increment и т.д.)
    """
    if not question_text:
        return None
    q = question_text.lower()
    
    if "byte" in q and ("120" in q or "100" in q or "x + y" in q or "x+y" in q or "переменной z" in q):
        if options:
            match = next((opt for opt in options if opt.strip() == "-36"), None)
            if match:
                return match
        return "-36"

    if ("tab1" in q or "таблиц" in q) and ("10" in q and "20" in q) and ("select" in q or "вернет" in q or "запрос" in q):
        if options:
            match = next((opt for opt in options if opt.strip() == "200"), None)
            if match:
                return match
        return "200"

    if ("class a" in q or "класс a" in q or "класс а" in q or "111" in q) and ("a--" in q or "--a" in q):
        if options:
            match = next((opt for opt in options if opt.strip() in ["2", "2: сначала a--"]), None)
            if match:
                return match
        return "Будет выведено 2: a-- возвращает 111 и уменьшает a до 110, затем --a уменьшает a до 109, в результате 111 - 109 = 2"

    if "transient" in q and any(k in q for k in ["для чего", "ключевое слово", "используется", "зачем"]):
        return "Ключевое слово transient исключает поле из стандартной сериализации Java: его значение не сохраняется в поток байтов и при десериализации инициализируется значением по умолчанию"

    if "postgres" in q and ("tab1_code_idx" in q or ("createdatetime" in q and "desc" in q and "индекс" in q)):
        return "Индекс оптимизирует выборки с фильтрацией по code и сортировкой по createdatetime DESC (например, получение последних записей по коду ORDER BY createdatetime DESC), а также ускоряет многоколоночные сортировки с разным направлением в PostgreSQL"

    if "clientpayment" in q or ("top-10" in q and "сумме платежей" in q):
        return "Основные проблемы: отсутствие составного индекса (paydate, client_id, amount), тяжелая группировка и сортировка большого объема данных в памяти (Sort/HashAggregate), а также неоднозначность 10-й позиции при совпадении сумм (требуется выбор между LIMIT, RANK() или DENSE_RANK())"

    return None

def is_personal_candidate_question(question_text: str) -> bool:
    """
    Определяет, относится ли вопрос к соискателю, его опыту, стеку, условиям или процессам
    (опыт с технологиями, зарплата, удаленка, срок выхода, гражданство, английский, формат и т.д.).
    Исключает: технические задачи по коду/переполнению (is_technical_question), капчи, чекбоксы согласия.
    """
    if not question_text or len(question_text.strip()) < 4:
        return False
    if is_technical_question(question_text):
        return False
        
    q_low = question_text.lower()
    
    junk_markers = [
        "согласен", "обработк", "персональн", "политик", "privacy policy", "terms of",
        "captcha", "капч", "введите код", "sms code", "sms-код", "номер телефона для подтверждения"
    ]
    if any(m in q_low for m in junk_markers):
        return False

    personal_keywords = [
        "зарплат", "доход", "вилка", "денег", "компенсац", "gross", "net", "ожидани", "salary", "compensation", "rate", "hourly",
        "удален", "формат", "офис", "гибрид", "график", "remote", "локаци", "город", "location", "relocation",
        "проживан", "гражданство", "часовой пояс", "таймзон", "релокац", "citizenship", "timezone", "visa", "sponsorship",
        "приступить", "выйти", "срок", "когда готовы", "быстро сможете", "notice period", "start date", "availability",
        "английск", "english", "язык", "language", "level",
        "сколько лет опыта", "общий стаж", "лет коммерческ", "years of experience", "experience with", "опыт с", "опыт работы",
        "работали ли вы", "have you worked with", "hands-on experience", "background in",
        "ип", "самозанят", "гпх", "тк рф", "оформлен", "аутстаф", "outstaff", "contract", "b2b", "employment",
        "командировк", "дежурств", "воинск", "военный билет", "business trip", "travel", "military",
        "трудовая", "документ", "диплом", "рекомендац", "degree", "diploma", "reference",
        "соотношение фронт/бэк", "соотношение в %", "ручного/авто", "ratio", "unit test", "code review", "agile", "scrum", "kanban",
        "camunda", "zeebe", "bpmn", "dmn", "kafka", "postgres", "docker", "kubernetes", "k8s", "spring", "microservices",
        "grpc", "redis", "rabbitmq", "rest api", "ci/cd", "gitlab", "github actions", "liquibase", "flyway"
    ]
    return any(k in q_low for k in personal_keywords)

def extract_keywords_from_question(question_text):
    """Извлекает 3-5 ключевых корней/слов из вопроса для базы знаний"""
    words = [w.lower() for w in re.findall(r'[а-яa-z]{4,}', question_text.lower())]
    stop_words = {"какой", "какие", "когда", "сколько", "укажите", "пожалуйста", "работы", "время", "вас", "было", "если", "можете", "хотите", "будет", "быть"}
    meaningful = [w for w in words if w not in stop_words]
    return list(dict.fromkeys(meaningful))[:5]

def save_qa_answer(
    keywords,
    answer,
    file_path="qa_answers.json",
    auto_learned: bool = False,
    source_question: Optional[str] = None,
    merge_index: Optional[int] = None,
    allow_keyword_merge: bool = True,
):
    """Сохраняет новую или объединяет существующую запись в qa_answers.json."""
    try:
        data = {"answers": [], "default_fallback": ""}
        if os.path.exists(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)

        answers_list = data.setdefault("answers", [])
        clean_kw = [str(k).strip().lower() for k in (keywords or []) if str(k).strip()]
        clean_src = str(source_question or "").strip()

        if merge_index is not None and 0 <= merge_index < len(answers_list):
            target = answers_list[merge_index]
            existing_kws = [str(k).lower() for k in target.get("keywords", [])]
            max_kw = 6 if not target.get("auto_learned") else 10
            for k in clean_kw:
                if k not in existing_kws and len(target.get("keywords", [])) < max_kw:
                    target.setdefault("keywords", []).append(k)
                    existing_kws.append(k)
            if clean_src:
                srcs = target.setdefault("source_questions", [])
                if clean_src not in srcs:
                    srcs.append(clean_src)
            print(f"База Q&A: вопрос объединён с существующей записью #{merge_index + 1} ({target.get('keywords', [])[:2]})")
        else:
            existing = None
            if allow_keyword_merge:
                for item in answers_list:
                    item_kw = [str(k).lower() for k in item.get("keywords", [])]
                    if any(k in item_kw for k in clean_kw):
                        existing = item
                        break

            if existing:
                if not existing.get("answer"):
                    existing["answer"] = answer
                existing_kws = [str(x).lower() for x in existing.get("keywords", [])]
                max_kw = 6 if not existing.get("auto_learned") else 10
                for k in clean_kw:
                    if k not in existing_kws and len(existing.get("keywords", [])) < max_kw:
                        existing.setdefault("keywords", []).append(k)
                        existing_kws.append(k)
                if clean_src:
                    srcs = existing.setdefault("source_questions", [])
                    if clean_src not in srcs:
                        srcs.append(clean_src)
            else:
                new_entry = {
                    "keywords": clean_kw or ["вопрос соискателю"],
                    "answer": answer,
                    "auto_learned": bool(auto_learned),
                    "source_questions": [clean_src] if clean_src else [],
                }
                answers_list.append(new_entry)
                print(f"База Q&A пополнена ({file_path}): {clean_kw[:3]} -> '{answer[:60]}...'")

        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения в qa_answers.json: {e}")


def _format_qa_entries_for_dedup(existing_items: list, max_kw: int = 6, max_ans_chars: int = 240) -> str:
    """Компактная, но информативная сводка всех записей Q&A для семантической дедупликации LLM."""
    lines = []
    for idx, it in enumerate(existing_items or []):
        if not isinstance(it, dict):
            continue
        kws = ", ".join(str(k).strip() for k in (it.get("keywords") or [])[:max_kw] if str(k).strip())
        ans_short = str(it.get("answer", "")).strip().replace("\n", " ")[:max_ans_chars]
        origin = "auto" if it.get("auto_learned") else "manual"
        rev_tag = ", needs_review" if it.get("needs_review") else ""
        lines.append(f"{idx}. [{kws}] ({origin}{rev_tag}) -> {ans_short}")
    return "\n".join(lines) if lines else "(база пока пуста)"


def auto_learn_and_save_qa_answer(
    client,
    model_name: str,
    question_text: str,
    answer_text: str,
    candidate_cfg: Optional[Dict[str, Any]] = None,
    qa_cfg: Optional[Dict[str, Any]] = None,
    file_path: Optional[str] = None,
    chosen_option: Optional[str] = None,
) -> bool:
    """
    100% семантическое автообучение базы Q&A через LLM (без keyword-фильтров):
    - Оценивает вопрос и ответ: относится ли вопрос к профилю/условиям/опыту/предпочтениям кандидата
      (а не к одноразовому согласию GDPR/капче/приветствию).
    - Сверяет со всеми текущими записями qa_answers.json (до 6 ключевых фраз + ответ + статус manual/auto):
      * Если факт уже полностью покрыт существующей записью (или комбинацией записей) -> пропускает (skip).
      * Если это та же тема новой формулировкой -> объединяет с существующей записью (сохраняя проверенный
        ответ пользователя и добавляя исходный вопрос в source_questions).
      * Если тема действительно новая -> создаёт лаконичную универсальную запись с меткой auto_learned=True.
    """
    q_clean = re.sub(r'\s+', ' ', str(question_text or "")).strip()
    a_clean = re.sub(r'\s+', ' ', str(answer_text or chosen_option or "")).strip()
    if len(q_clean) < 4 or len(a_clean) < 1:
        return False
    if not client or not model_name:
        return False

    target_path = file_path or _get_data_file("qa_answers.json")
    data = load_qa_answers(target_path)
    existing_items = data.get("answers", [])

    q_low = q_clean.lower()
    for it in existing_items:
        if any(str(sq).strip().lower() == q_low for sq in it.get("source_questions", [])):
            return False

    existing_block = _format_qa_entries_for_dedup(existing_items, max_kw=6, max_ans_chars=220)

    learn_prompt = f"""Проанализируй вопрос работодателя/формы и ответ, который был дан от имени кандидата.

ВОПРОС: "{q_clean}"
ДАННЫЙ ОТВЕТ: "{a_clean}"

СУЩЕСТВУЮЩИЕ ЗАПИСИ БАЗЫ Q&A (индекс 0..{max(len(existing_items) - 1, 0)}):
{existing_block}

ЗАДАЧА (ПРИОРИТЕТ — НЕ ДОПУСКАТЬ ДУБЛЕЙ В БАЗЕ!):
1. Сначала проверь, ЕСТЬ ЛИ УЖЕ ОТВЕТ на этот вопрос (по смыслу, на любом языке RU/EN, даже если формулировка чуть шире или уже) в СУЩЕСТВУЮЩИХ ЗАПИСЯХ БАЗЫ Q&A выше:
   - `should_save`: `false` (действие `"skip"`), если:
     * смысл ответа УЖЕ полностью покрыт одной или несколькими существующими записями базы (например: повтор вопроса про зарплату в RUB/USD/EUR, образование/вуз/год выпуска, ФИО/обращение, телефон, город/локацию, релокацию, удалённый формат, уровень английского, стаж в годах по Java/backend/PostgreSQL/Kafka/Docker/K8s/Redis/LLM, микросервисы, техлидство — НЕ создавай вторую карточку!);
     * это технический чекбокс согласия на обработку персональных данных / GDPR / политику конфиденциальности, капча, ввод пароля;
     * это ситуативная реплика вежливости или статуса («Здравствуйте, сейчас напишу», «Вопросов нет, ожидаю обратную связь», «Принял, заполню форму и буду ждать звонка от <имя>», «Ошибок в вакансии не обнаружил»);
     * это разовый контекстный ответ под конкретную вакансию/компанию/рекрутера (имя конкретного рекрутера/бота, разовый бюджет/сроки пилота, согласие на нестандартную сдельную оплату или отсутствие оклада в 1-й месяц конкретной компании, отказ от офиса в одном конкретном городе, если общий отказ от офиса уже есть в базе);
     * это ответ на теоретический экзаменационный/тестовый вопрос или практический кейс (жизненный цикл Spring-бина, SQL/алгоритм, архитектура конкретной задачи парсинга);
     * это громоздкая «простыня»-ответ сразу на большой блок разнородных скрининговых вопросов;
     * это ответ по локации/стране/городу/контактам/зарплате, если в базе уже есть правило (особенно с разделением для РФ и зарубежных вакансий — не создавай противоречащих дублей!).
   - `should_save`: `true` ТОЛЬКО если вопрос фиксирует ценный устойчивый переиспользуемый факт о кандидате (включая ответы «Да»/«Нет» на закрытые вопросы — тогда сформулируй из пары «вопрос + Да/Нет» полноценный понятный факт).
2. Если `should_save` == `true`, выбери `"action"`:
   - `"merge"` + `"merge_index": <int>` — если существующая запись отвечает на **ту же тему и тот же аспект** (её `answer` уже даёт ответ на ВОПРОС, но новая формулировка/язык полезна как `source_question` или синоним). При этом НЕ объединяй принципиально разные аспекты (например: вопрос про срок/годы опыта не склеивай с записью, где указано только количество проектов; запрет отдельного мессенджера MAX не склеивай с ФИО).
   - `"create"` + `"merge_index": null` — ТОЛЬКО если в базе реально НЕТ записи, покрывающей этот факт или политику кандидата! Если сомневаешься между `"create"` и уже существующей записью — выбирай `"should_save": false` (или `"merge"`), НЕ плоди дубль!
3. Поле `"keywords"`: 1-3 конкретные (НЕ общие вроде «связь» или «опыт работы») ключевые формулировки (в нижнем регистре, RU и/или EN), точно отражающие суть и аспект вопроса.
4. Поле `"concise_answer"`: один лаконичный, самодостаточный ответ-факт от 1-го лица (1-2 коротких предложения, до ~220 символов) без воды, без имён конкретных рекрутеров/компаний, без длинных тире («—») и без точки в конце; НЕ додумывай факты (например, страну или город), которых не было в `ДАННЫЙ ОТВЕТ`.

Ответь СТРОГО валидным JSON:
{{
  "should_save": true/false,
  "action": "skip" | "merge" | "create",
  "merge_index": <int или null>,
  "keywords": ["тема 1", "topic 2"],
  "concise_answer": "лаконичный ответ-факт"
}}"""

    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты строгий редактор базы знаний кандидата. Твоя главная задача — не допускать дубликатов и противоречий. Всегда возвращай строго валидный JSON без пояснений."},
                {"role": "user", "content": learn_prompt},
            ],
            temperature=0.0,
            max_tokens=700,
            task_name="auto_learn_qa",
        )
        msg = resp.choices[0].message
        content = msg.content or ""
        reasoning = getattr(msg, "reasoning_content", "") or ""
        parsed = parse_general_json(content) or parse_general_json(reasoning)
        if not isinstance(parsed, dict) or not parsed.get("should_save"):
            return False

        action = str(parsed.get("action") or "create").lower().strip()
        if action == "skip":
            return False
        merge_idx = parsed.get("merge_index")
        kws = [str(k).lower().strip() for k in (parsed.get("keywords") or []) if str(k).strip()]
        concise_ans = clean_screening_answer(parsed.get("concise_answer") or a_clean)
        if not concise_ans:
            concise_ans = a_clean

        if action == "merge" and isinstance(merge_idx, int) and 0 <= merge_idx < len(existing_items):
            save_qa_answer(
                kws,
                concise_ans,
                file_path=target_path,
                auto_learned=False,
                source_question=q_clean[:300],
                merge_index=merge_idx,
            )
        else:
            save_qa_answer(
                kws or [q_clean.lower()[:80]],
                concise_ans,
                file_path=target_path,
                auto_learned=True,
                source_question=q_clean[:300],
                merge_index=None,
                allow_keyword_merge=False,
            )

        global _QA_ANSWERS_CACHE, _QA_ANSWERS_MTIME
        _QA_ANSWERS_CACHE = None
        _QA_ANSWERS_MTIME = 0
        return True
    except Exception as e_learn:
        print(f"Ошибка семантического автообучения Q&A: {e_learn}")
        return False


def semantic_merge_new_qa_items(
    client,
    model_name: str,
    existing_answers: List[Dict[str, Any]],
    new_items: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    100% семантическое слияние пачки новых Q&A-кандидатов с существующей базой через LLM (без keyword-матчинга).
    - Для каждого кандидата LLM решает: skip (уже покрыто базой), merge (добавить формулировки/синонимы
      к существующей записи без перезаписи проверенного ответа) или create (действительно новая тема).
    - При пустой базе дедуплицирует только внутри новой пачки (или безопасно добавляет уникальные записи).
    - При сбое LLM при непустой базе НЕ подменяет решение keyword-эвристикой — безопасно пропускает пачку.
    """
    merged = [dict(x) for x in (existing_answers or []) if isinstance(x, dict)]
    clean_candidates: List[Dict[str, Any]] = []
    for raw in (new_items or []):
        if not isinstance(raw, dict):
            continue
        kws = [str(k).strip().lower() for k in (raw.get("keywords") or []) if str(k).strip()]
        if not kws:
            continue
        ans = str(raw.get("answer") or "").strip()
        needs_rev = bool(raw.get("needs_review")) or not ans
        src_qs = [str(q).strip() for q in (raw.get("source_questions") or []) if str(q).strip()][:5]
        clean_candidates.append({
            "keywords": kws[:8],
            "answer": ans,
            "auto_learned": True,
            "needs_review": needs_rev,
            "source_questions": src_qs,
        })

    if not clean_candidates:
        needs_rev_cnt = sum(1 for item in merged if item.get("needs_review"))
        return merged, 0, needs_rev_cnt

    if not merged and (len(clean_candidates) == 1 or not client or not model_name):
        merged.extend(clean_candidates)
        needs_rev_cnt = sum(1 for item in merged if item.get("needs_review"))
        return merged, len(clean_candidates), needs_rev_cnt

    if not client or not model_name:
        needs_rev_cnt = sum(1 for item in merged if item.get("needs_review"))
        return merged, 0, needs_rev_cnt

    existing_block = _format_qa_entries_for_dedup(merged, max_kw=6, max_ans_chars=220)
    cand_lines = []
    for ci, cand in enumerate(clean_candidates):
        kws_str = ", ".join(cand["keywords"][:6])
        ans_str = (cand["answer"] or "(пусто, needs_review)").replace("\n", " ")[:220]
        sq_str = "; ".join(cand["source_questions"][:2])
        cand_lines.append(f"C{ci}. [{kws_str}] -> {ans_str}" + (f" | Q: {sq_str}" if sq_str else ""))
    cand_block = "\n".join(cand_lines)

    prompt = f"""Сверь список НОВЫХ КАНДИДАТОВ Q&A с СУЩЕСТВУЮЩЕЙ БАЗОЙ Q&A и прими семантическое решение по КАЖДОМУ кандидату (C0..C{len(clean_candidates) - 1}).

СУЩЕСТВУЮЩАЯ БАЗА Q&A (индексы 0..{max(len(merged) - 1, 0)}):
{existing_block}

НОВЫЕ КАНДИДАТЫ ДЛЯ ДОБАВЛЕНИЯ:
{cand_block}

ПРАВИЛА (СТРОГО БЕЗ ДУБЛЕЙ И ПРОТИВОРЕЧИЙ!):
1. `"skip"` (`target_index: <int или null>`):
   - Если тема/вопрос кандидата УЖЕ покрыт по смыслу одной из существующих записей базы (на русском ИЛИ английском, даже с другими словами/ключами — например: зарплата в RUB/USD/EUR, образование/вуз/степень/год выпуска, ФИО/обращение, телефон, город/локация, релокация, удалённый формат, стаж в годах по Java/backend/PostgreSQL/Kafka/Docker/K8s/Redis/LLM, микросервисы, архитектура, роль в команде).
   - ИЛИ если кандидат повторяет другого кандидата из этой же пачки с меньшим индексом.
2. `"merge"` (`target_index: <int>`):
   - Если кандидат описывает ТУ ЖЕ тему, что и существующая запись `target_index`, и стоит добавить его `source_questions` / 1–2 узких синонима (либо заполнить пустой `answer`, если у `target_index` стоит `needs_review`).
3. `"create"` (`target_index: null`):
   - ТОЛЬКО если тема кандидата действительно НОВАЯ и отсутствует в существующей базе и среди предыдущих кандидатов текущей пачки.

Верни СТРОГО валидный JSON со списком `decisions` (по одному на каждого кандидата 0..{len(clean_candidates) - 1}):
{{
  "decisions": [
    {{"candidate_index": 0, "action": "skip" | "merge" | "create", "target_index": null}}
  ]
}}"""

    added_count = 0
    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {
                    "role": "system",
                    "content": "Ты строгий семантический дедупликатор базы знаний Q&A. Не допускай дублей и противоречий. Отвечай только валидным JSON.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            max_tokens=1500,
            task_name="qa_semantic_batch_merge",
        )
        msg = resp.choices[0].message if getattr(resp, "choices", None) else None
        raw_content = (getattr(msg, "content", None) or "") if msg else ""
        raw_reasoning = (getattr(msg, "reasoning_content", None) or "") if msg else ""
        parsed = parse_general_json(raw_content) or parse_general_json(raw_reasoning)
        decisions = parsed.get("decisions") if isinstance(parsed, dict) and isinstance(parsed.get("decisions"), list) else None
        if decisions is None:
            if not merged:
                merged.extend(clean_candidates)
                added_count = len(clean_candidates)
            else:
                print("[QA Semantic Merge] Невалидный JSON от LLM — пропускаю пачку без создания дублей.")
            needs_rev_cnt = sum(1 for item in merged if item.get("needs_review"))
            return merged, added_count, needs_rev_cnt

        seen_cand = set()
        for dec in decisions:
            if not isinstance(dec, dict):
                continue
            ci = dec.get("candidate_index")
            if not isinstance(ci, int) or ci < 0 or ci >= len(clean_candidates) or ci in seen_cand:
                continue
            seen_cand.add(ci)
            cand = clean_candidates[ci]
            action = str(dec.get("action") or "skip").strip().lower()
            t_idx = dec.get("target_index")

            if action == "merge" and isinstance(t_idx, int) and 0 <= t_idx < len(merged):
                target = merged[t_idx]
                if target.get("needs_review") and cand.get("answer") and not cand.get("needs_review"):
                    target["answer"] = cand["answer"]
                    target["needs_review"] = False
                ex_kws = [str(k).strip().lower() for k in (target.get("keywords") or []) if str(k).strip()]
                max_kw = 6 if not target.get("auto_learned") else 8
                for kw in cand["keywords"]:
                    if kw not in ex_kws and len(target.get("keywords", [])) < max_kw:
                        target.setdefault("keywords", []).append(kw)
                        ex_kws.append(kw)
                ex_srcs = target.setdefault("source_questions", [])
                ex_srcs_low = {str(s).strip().lower() for s in ex_srcs}
                for sq in cand["source_questions"]:
                    if sq.lower() not in ex_srcs_low:
                        ex_srcs.append(sq)
                        ex_srcs_low.add(sq.lower())
            elif action == "create":
                merged.append(cand)
                added_count += 1
    except Exception as e_sem:
        print(f"[QA Semantic Merge] Ошибка LLM при слиянии новых Q&A ({e_sem})")
        if not merged:
            merged.extend(clean_candidates)
            added_count = len(clean_candidates)

    needs_rev_cnt = sum(1 for item in merged if item.get("needs_review"))
    return merged, added_count, needs_rev_cnt


def deduplicate_qa_database(
    client,
    model_name: str,
    file_path: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    100% семантическая ревизия и объединение дублирующихся карточек в qa_answers.json через LLM.
    - Перед перезаписью создаёт резервную копию в data_backups/.
    - При слиянии сохраняет приоритет проверенных ручных ответов (auto_learned=False),
      правила разделения РФ/зарубеж, привязки candidate_field и объединяет source_questions.
    - Никаких keyword-эвристик: группировку дублей выполняет строго LLM.
    """
    target_path = file_path or _get_data_file("qa_answers.json")
    data = load_qa_answers(target_path)
    answers = data.get("answers", []) if isinstance(data, dict) else []
    before_count = len(answers)

    if before_count < 2:
        return {
            "status": "ok",
            "before_count": before_count,
            "after_count": before_count,
            "removed_count": 0,
            "merged_groups": [],
            "backup_path": None,
            "answers": answers,
        }

    if not client or not model_name:
        return {
            "status": "error",
            "message": "Локальная нейросеть не настроена.",
            "before_count": before_count,
            "after_count": before_count,
            "removed_count": 0,
            "merged_groups": [],
            "answers": answers,
        }

    entries_block = _format_qa_entries_for_dedup(answers, max_kw=6, max_ans_chars=280)
    dedup_prompt = f"""Проведи аудит базы знаний кандидата Q&A (индексы 0..{before_count - 1}) и найди ВСЕ группы повторяющихся, дублирующихся или сильно пересекающихся карточек, отвечающих на один и тот же вопрос / факт о кандидате.

ТЕКУЩАЯ БАЗА Q&A:
{entries_block}

ПРАВИЛА ОБЪЕДИНЕНИЯ:
1. Объединяй в одну группу карточки, которые отвечают на ОДИН И ТОТ ЖЕ вопрос/факт (включая RU+EN дубли, разные формулировки зарплаты, образования/вуза/года окончания, ФИО/обращения, телефона, города/локации, релокации, стажа по одной и той же технологии, описания одного и того же проекта/опыта).
2. НЕ объединяй принципиально разные вопросы (например: готовность к командировкам vs релокация, воинский учёт vs гражданство, отказ от тестовых vs отказ от ИИ-рекрутера, разные несвязанные технологии).
3. Внутри каждой группы:
   - `keep_index`: предпочитай проверенную ручную запись `(manual)` с наиболее полным и точным ответом.
   - `remove_indices`: индексы остальных дублей этой группы (НЕ включай туда `keep_index`; один индекс не может встречаться в двух группах).
   - `merged_answer`: итоговый чистый, самодостаточный, непротиворечивый ответ, сохраняющий все важные детали и правила разделения (например РФ vs зарубежные вакансии). Если ответ `keep_index` уже идеален и полон — можно вернуть его без изменений (или пустую строку `""`).
   - `merged_keywords`: 3–6 точных ключевых фраз (RU и EN, нижний регистр) БЕЗ мусорных/посторонних слов.
   - `reason`: короткая причина объединения (до 80 символов).
4. Если дубликатов нет — верни `{{"groups": []}}`.

Ответь СТРОГО валидным JSON:
{{
  "groups": [
    {{
      "keep_index": 0,
      "remove_indices": [10],
      "merged_answer": "итоговый ответ или пустая строка",
      "merged_keywords": ["ключ 1", "keyword 2"],
      "reason": "Дубли по теме ..."
    }}
  ]
}}"""

    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {
                    "role": "system",
                    "content": "Ты эксперт по качеству базы знаний кандидата. Находишь и аккуратно объединяешь смысловые дубли в Q&A без потери важных фактов и правил. Всегда возвращай строго валидный JSON.",
                },
                {"role": "user", "content": dedup_prompt},
            ],
            temperature=0.0,
            max_tokens=4096,
            task_name="qa_semantic_deduplicate",
        )
        msg = resp.choices[0].message if getattr(resp, "choices", None) else None
        raw_content = (getattr(msg, "content", None) or "") if msg else ""
        raw_reasoning = (getattr(msg, "reasoning_content", None) or "") if msg else ""
        parsed = parse_general_json(raw_content) or parse_general_json(raw_reasoning)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("groups"), list):
            return {
                "status": "error",
                "message": "Нейросеть вернула некорректный формат ответа при поиске дублей.",
                "before_count": before_count,
                "after_count": before_count,
                "removed_count": 0,
                "merged_groups": [],
                "answers": answers,
            }

        raw_groups = parsed["groups"]
        used_indices = set()
        valid_groups = []
        for g in raw_groups:
            if not isinstance(g, dict):
                continue
            keep_idx = g.get("keep_index")
            rem_list = g.get("remove_indices")
            if not isinstance(keep_idx, int) or not (0 <= keep_idx < before_count):
                continue
            if not isinstance(rem_list, list) or not rem_list:
                continue
            clean_rem = []
            for r in rem_list:
                if isinstance(r, int) and 0 <= r < before_count and r != keep_idx and r not in used_indices and r not in clean_rem:
                    clean_rem.append(r)
            if not clean_rem or keep_idx in used_indices:
                continue
            used_indices.add(keep_idx)
            used_indices.update(clean_rem)
            valid_groups.append({
                "keep_index": keep_idx,
                "remove_indices": clean_rem,
                "merged_answer": str(g.get("merged_answer") or "").strip(),
                "merged_keywords": [str(k).strip().lower() for k in (g.get("merged_keywords") or []) if str(k).strip()],
                "reason": str(g.get("reason") or "").strip(),
            })

        if not valid_groups:
            return {
                "status": "ok",
                "before_count": before_count,
                "after_count": before_count,
                "removed_count": 0,
                "merged_groups": [],
                "backup_path": None,
                "answers": answers,
            }

        updated = [dict(it) for it in answers]
        removed_set = set()
        applied_summary = []

        for g in valid_groups:
            keep_idx = g["keep_index"]
            rem_indices = g["remove_indices"]
            group_entries = [updated[keep_idx]] + [updated[r] for r in rem_indices]

            target = dict(updated[keep_idx])
            if g["merged_answer"]:
                target["answer"] = g["merged_answer"]
            if g["merged_keywords"]:
                target["keywords"] = list(dict.fromkeys(g["merged_keywords"]))[:10]
            else:
                merged_kws = []
                for ent in group_entries:
                    for kw in (ent.get("keywords") or []):
                        kw_s = str(kw).strip().lower()
                        if kw_s and kw_s not in merged_kws:
                            merged_kws.append(kw_s)
                target["keywords"] = merged_kws[:10]

            # Если хотя бы одна карточка в группе подтверждена вручную — сохраняем статус manual
            has_manual = any(not ent.get("auto_learned") for ent in group_entries)
            target["auto_learned"] = not has_manual
            target["needs_review"] = not bool(str(target.get("answer") or "").strip())

            # Сохраняем привязку candidate_field, если была
            if not target.get("candidate_field"):
                for ent in group_entries:
                    if ent.get("candidate_field"):
                        target["candidate_field"] = ent["candidate_field"]
                        break

            # Объединяем source_questions без дублей
            merged_sqs = []
            seen_sq = set()
            for ent in group_entries:
                for sq in (ent.get("source_questions") or []):
                    sq_s = str(sq).strip()
                    if sq_s and sq_s.lower() not in seen_sq:
                        seen_sq.add(sq_s.lower())
                        merged_sqs.append(sq_s)
            target["source_questions"] = merged_sqs

            updated[keep_idx] = target
            removed_set.update(rem_indices)
            applied_summary.append({
                "kept_title": (target.get("keywords") or [""])[0],
                "merged_count": len(rem_indices) + 1,
                "removed_count": len(rem_indices),
                "reason": g["reason"],
            })

        final_answers = [item for idx, item in enumerate(updated) if idx not in removed_set]
        backup_path = None

        if not dry_run:
            try:
                base_dir = os.path.dirname(os.path.abspath(target_path))
                backup_dir = os.path.join(base_dir, "data_backups")
                os.makedirs(backup_dir, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup_path = os.path.join(backup_dir, f"qa_answers_before_dedup_{ts}.json")
                with open(backup_path, "w", encoding="utf-8") as bf:
                    json.dump(data, bf, ensure_ascii=False, indent=2)
            except Exception as e_bk:
                print(f"[QA Dedup] Не удалось создать бэкап: {e_bk}")

            new_data = dict(data)
            new_data["answers"] = final_answers
            with open(target_path, "w", encoding="utf-8") as f:
                json.dump(new_data, f, ensure_ascii=False, indent=2)
            invalidate_runtime_caches()
            print(
                f"[QA Dedup] Объединено дублей: {len(removed_set)} "
                f"({before_count} -> {len(final_answers)}, групп: {len(applied_summary)})"
            )

        return {
            "status": "ok",
            "before_count": before_count,
            "after_count": len(final_answers),
            "removed_count": len(removed_set),
            "merged_groups": applied_summary,
            "backup_path": backup_path,
            "answers": final_answers,
        }
    except Exception as e_dedup:
        print(f"[QA Dedup] Ошибка семантической дедупликации Q&A: {e_dedup}")
        return {
            "status": "error",
            "message": f"Ошибка анализа дублей: {e_dedup}",
            "before_count": before_count,
            "after_count": before_count,
            "removed_count": 0,
            "merged_groups": [],
            "answers": answers,
        }


QA_DATABASE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "qa_answers.json")
_QA_ANSWERS_CACHE = None
_QA_ANSWERS_MTIME = 0
_QA_ANSWERS_PATH_CACHED = None
_QA_SCORING_DIGEST_CACHE_VERSION = 1
_QA_SCORING_DIGEST_MIN_SOURCE_CHARS = 1800
_QA_SCORING_DIGEST_MEM_CACHE = {}
_QA_SCORING_DIGEST_LOCK = threading.Lock()
_CONFIG_CACHE = None
_CONFIG_MTIME = 0
_CONFIG_PATH_CACHED = None


def invalidate_runtime_caches() -> None:
    """Сбрасывает кэши Q&A и config.json при переключении профиля."""
    global _QA_ANSWERS_CACHE, _QA_ANSWERS_MTIME, _QA_ANSWERS_PATH_CACHED
    global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_PATH_CACHED, _CANDIDATE_CONFIG
    _QA_ANSWERS_CACHE = None
    _QA_ANSWERS_MTIME = 0
    _QA_ANSWERS_PATH_CACHED = None
    _QA_SCORING_DIGEST_MEM_CACHE.clear()
    _CONFIG_CACHE = None
    _CONFIG_MTIME = 0
    _CONFIG_PATH_CACHED = None
    _CANDIDATE_CONFIG = None


def load_qa_answers(file_path=None) -> dict:
    """
    Загружает базу проверенных ответов соискателя из qa_answers.json.
    Кэширует результат в памяти, автоматически обновяя при изменении файла на диске.
    """
    global _QA_ANSWERS_CACHE, _QA_ANSWERS_MTIME, _QA_ANSWERS_PATH_CACHED
    target_path = file_path or _get_data_file("qa_answers.json")
    if not os.path.isabs(target_path):
        target_path = os.path.abspath(target_path)

    if os.path.exists(target_path):
        try:
            mtime = os.path.getmtime(target_path)
            if (
                _QA_ANSWERS_CACHE is not None
                and mtime == _QA_ANSWERS_MTIME
                and _QA_ANSWERS_PATH_CACHED == target_path
                and file_path is None
            ):
                return _QA_ANSWERS_CACHE
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if file_path is None:
                    _QA_ANSWERS_CACHE = data
                    _QA_ANSWERS_MTIME = mtime
                    _QA_ANSWERS_PATH_CACHED = target_path
                return data
        except Exception as e:
            print(f"Ошибка загрузки базы проверенных ответов {target_path}: {e}")

    if _QA_ANSWERS_CACHE is not None and _QA_ANSWERS_PATH_CACHED == target_path and file_path is None:
        return _QA_ANSWERS_CACHE
    return {"answers": [], "default_fallback": ""}


def get_qa_answers_hash(file_path=None) -> str:
    """Возвращает короткий MD5-хэш актуального содержимого qa_answers.json для отслеживания правок."""
    import hashlib
    data = load_qa_answers(file_path)
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()[:16]


def _compute_qa_cfg_hash(qa_cfg: dict) -> str:
    import hashlib
    raw = json.dumps(qa_cfg or {}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()[:16]


def _get_qa_scoring_digest_cache_path(qa_file_path: Optional[str] = None) -> str:
    if qa_file_path:
        base_dir = os.path.dirname(os.path.abspath(qa_file_path))
        return os.path.join(base_dir, "qa_scoring_digest_cache.json")
    return _get_data_file("qa_scoring_digest_cache.json")


def _format_qa_scoring_digest_block(digest_text: str, lang: str = "ru") -> str:
    clean = str(digest_text or "").strip()
    if not clean:
        return ""
    if lang == "en":
        return (
            "=== COMPACT CANDIDATE RULES, RESTRICTIONS & Q&A FACTS (FOR VACANCY EVALUATION) ===\n"
            f"{clean}"
        )
    return (
        "=== СВОДКА ПРАВИЛ, ОГРАНИЧЕНИЙ И ФАКТОВ КАНДИДАТА ИЗ БАЗЫ Q&A (ДЛЯ ОЦЕНКИ ВАКАНСИЙ) ===\n"
        f"{clean}"
    )


def _read_qa_scoring_digest_cache(cache_path: str, qa_hash: str, lang: str) -> Optional[str]:
    if not cache_path or not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != _QA_SCORING_DIGEST_CACHE_VERSION:
            return None
        if payload.get("qa_hash") != qa_hash:
            return None
        digests = payload.get("digests")
        if not isinstance(digests, dict):
            return None
        entry = digests.get(lang)
        if isinstance(entry, dict):
            text = str(entry.get("text") or "").strip()
            if len(text) >= 40:
                return text
    except Exception:
        return None
    return None


def _write_qa_scoring_digest_cache(
    cache_path: str,
    qa_hash: str,
    lang: str,
    digest_text: str,
    model_name: str,
    source_entries: int,
    source_chars: int,
) -> None:
    if not cache_path:
        return
    try:
        parent = os.path.dirname(os.path.abspath(cache_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        existing_digests = {}
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    prev = json.load(f)
                if (
                    isinstance(prev, dict)
                    and prev.get("version") == _QA_SCORING_DIGEST_CACHE_VERSION
                    and prev.get("qa_hash") == qa_hash
                    and isinstance(prev.get("digests"), dict)
                ):
                    existing_digests = dict(prev["digests"])
            except Exception:
                existing_digests = {}

        existing_digests[lang] = {
            "text": digest_text,
            "model": str(model_name or ""),
            "source_entries": int(source_entries),
            "source_chars": int(source_chars),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        payload = {
            "version": _QA_SCORING_DIGEST_CACHE_VERSION,
            "qa_hash": qa_hash,
            "digests": existing_digests,
        }
        tmp_path = f"{cache_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cache_path)
    except Exception as e_write:
        print(f"[QA Digest] Не удалось сохранить кэш {cache_path}: {e_write}")


def get_qa_scoring_digest(
    client,
    model_name: str,
    qa_cfg=None,
    lang: str = "ru",
    qa_file_path: Optional[str] = None,
    force_refresh: bool = False,
) -> str:
    """
    Возвращает компактную LLM-выжимку базы qa_answers.json для промптов скоринга вакансий
    (_score_rf_domestic_vacancy / _score_international_vacancy) с кэшированием по MD5-хэшу базы.

    - Не использует эвристики или фильтрацию по ключевым словам: сжатие выполняет сама LLM.
    - Если база пуста или уже компактная (<= 1800 симв.), возвращает build_qa_knowledge_context() без вызова LLM.
    - При сбое LLM или невалидном JSON безопасно откатывается к полному build_qa_knowledge_context().
    """
    eff_lang = "en" if str(lang or "").strip().lower() == "en" else "ru"
    if not isinstance(qa_cfg, dict) or "answers" not in qa_cfg:
        qa_cfg = load_qa_answers(qa_file_path)

    answers = qa_cfg.get("answers", []) if isinstance(qa_cfg, dict) else []
    if not isinstance(answers, list) or not answers:
        return ""

    full_qa_context = build_qa_knowledge_context(qa_cfg, lang=eff_lang, max_items=None)
    if not full_qa_context or len(full_qa_context) <= _QA_SCORING_DIGEST_MIN_SOURCE_CHARS:
        return full_qa_context

    qa_hash = _compute_qa_cfg_hash(qa_cfg)
    cache_path = _get_qa_scoring_digest_cache_path(qa_file_path)
    mem_key = (cache_path, qa_hash, eff_lang)

    if not force_refresh:
        cached_mem = _QA_SCORING_DIGEST_MEM_CACHE.get(mem_key)
        if cached_mem:
            return cached_mem
        cached_disk = _read_qa_scoring_digest_cache(cache_path, qa_hash, eff_lang)
        if cached_disk:
            formatted = _format_qa_scoring_digest_block(cached_disk, lang=eff_lang)
            _QA_SCORING_DIGEST_MEM_CACHE[mem_key] = formatted
            return formatted

    with _QA_SCORING_DIGEST_LOCK:
        if not force_refresh:
            cached_mem = _QA_SCORING_DIGEST_MEM_CACHE.get(mem_key)
            if cached_mem:
                return cached_mem
            cached_disk = _read_qa_scoring_digest_cache(cache_path, qa_hash, eff_lang)
            if cached_disk:
                formatted = _format_qa_scoring_digest_block(cached_disk, lang=eff_lang)
                _QA_SCORING_DIGEST_MEM_CACHE[mem_key] = formatted
                return formatted

        target_lang_hint = "английском" if eff_lang == "en" else "русском (сохраняя англоязычные термины стека и виз как в оригинале)"
        distill_prompt = f"""Сожми базу ответов соискателя (Q&A) в компактную сводку правил и фактов, нужную ТОЛЬКО для оценки релевантности вакансий (подходит вакансия кандидату или нет).

ОБЯЗАТЕЛЬНО СОХРАНИ (100% точно, без искажений цифр и условий):
1. Формат работы, локация, гражданство, готовность к релокации, визовые ограничения и work authorization (РФ vs зарубеж).
2. Ожидания по зарплате (в RUB / USD / EUR), форматы оформления (ТК РФ, ИП, ГПХ, B2B) и сроки выхода.
3. Все жёсткие запреты, отказы и стоп-факторы кандидата (например, отказ от тестовых заданий, отказ от ИИ-рекрутеров/ботов, запрещённые мессенджеры, нецелевые стеки/роли вроде 1С/ERP/PHP/Ruby/чистого фронтенда).
4. Уровень языков, ключевые границы и особенности технического опыта (годы по основным технологиям, соотношение backend/frontend, открытость к сферам вроде финтеха/беттинга, явные пробелы опыта).

ОБЯЗАТЕЛЬНО ИСКЛЮЧИ (шум для скоринга вакансий):
1. Персональные контакты и анкетные реквизиты: ФИО, номера телефонов, коды стран, email, ссылки на Telegram/GitHub/LinkedIn/сайт, адрес, индекс, возраст, пол, военный билет, готовность к background check.
2. Разовые ситуативные ответы конкретным рекрутерам/компаниям из прошлых переписок (упоминания конкретных имён рекрутеров, отдельных звонков/опросников, разовых пилотных бюджетов, отдельных вакансий/городов, теории с техсобесов).
3. Дублирующиеся записи и многословные формулировки.

ТРЕБОВАНИЯ К ФОРМАТУ:
- Язык сводки: {target_lang_hint}.
- Короткие плотные буллеты, сгруппированные по смыслу (Формат и визы / Зарплата и оформление / Запреты и стоп-факторы / Границы опыта и стека).
- Объём: 700–1600 символов (максимум ~1800 символов), без воды и вводных фраз.

ВЕРНИ СТРОГО ВАЛИДНЫЙ JSON:
{{
  "scoring_digest": "<компактная структурированная сводка>"
}}

ИСХОДНАЯ БАЗА Q&A:
{full_qa_context}
"""
        try:
            resp = safe_chat_completion(
                client=client,
                model=model_name,
                messages=[
                    {
                        "role": "system",
                        "content": "Ты технический редактор базы знаний кандидата. Возвращай строго валидный JSON с ключом scoring_digest. Не придумывай факты и не теряй ни одного запрета или ограничения кандидата.",
                    },
                    {"role": "user", "content": distill_prompt},
                ],
                temperature=0.1,
                max_tokens=1100,
                reasoning_effort="none",
                retries=2,
                task_name="qa_scoring_digest",
            )
            msg = resp.choices[0].message if getattr(resp, "choices", None) else None
            raw_content = (getattr(msg, "content", None) or "") if msg else ""
            raw_reasoning = (getattr(msg, "reasoning_content", None) or "") if msg else ""
            parsed = parse_general_json(raw_content) or parse_general_json(raw_reasoning)
            digest_text = str(parsed.get("scoring_digest") or "").strip() if isinstance(parsed, dict) else ""
            if len(digest_text) >= 40 and len(digest_text) < len(full_qa_context):
                formatted = _format_qa_scoring_digest_block(digest_text, lang=eff_lang)
                _QA_SCORING_DIGEST_MEM_CACHE[mem_key] = formatted
                _write_qa_scoring_digest_cache(
                    cache_path=cache_path,
                    qa_hash=qa_hash,
                    lang=eff_lang,
                    digest_text=digest_text,
                    model_name=model_name,
                    source_entries=len(answers),
                    source_chars=len(full_qa_context),
                )
                print(
                    f"[QA Digest] Сформирована выжимка Q&A для скоринга "
                    f"(lang={eff_lang}, hash={qa_hash}): {len(full_qa_context)} -> {len(formatted)} симв."
                )
                return formatted
            print(
                f"[QA Digest] Невалидная выжимка Q&A от LLM (hash={qa_hash}, len={len(digest_text)}) — "
                "использую полный контекст Q&A."
            )
        except Exception as e_dig:
            print(f"[QA Digest] Ошибка сжатия Q&A ({e_dig}) — использую полный контекст Q&A.")

        return full_qa_context


def _load_config_cached() -> dict:
    global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_PATH_CACHED
    cfg_path = _get_data_file("config.json")
    if os.path.exists(cfg_path):
        try:
            mtime = os.path.getmtime(cfg_path)
            if _CONFIG_CACHE is not None and mtime == _CONFIG_MTIME and _CONFIG_PATH_CACHED == cfg_path:
                return _CONFIG_CACHE
            with open(cfg_path, "r", encoding="utf-8") as f:
                _CONFIG_CACHE = json.load(f)
                _CONFIG_MTIME = mtime
                _CONFIG_PATH_CACHED = cfg_path
                return _CONFIG_CACHE
        except Exception:
            pass
    return _CONFIG_CACHE if _CONFIG_PATH_CACHED == cfg_path else {}


def get_structured_resume_context(lang: str = "ru", resume_text: str = "") -> str:
    """
    Возвращает структурированную выжимку резюме соискателя (~2600 симв.) на нужном языке.
    Если передан кастомный длинный resume_text (>900 симв.), использует его;
    иначе берет актуальную структурированную выжимку из config.json (resume_structured_en / resume_structured_ru / resume).
    """
    passed = str(resume_text or "").strip()
    if len(passed) > 900:
        return passed
    cfg = _load_config_cached()
    if lang == "en":
        structured = str(cfg.get("resume_structured_en") or cfg.get("resume_structured_ru") or cfg.get("resume") or "").strip()
    else:
        structured = str(cfg.get("resume_structured_ru") or cfg.get("resume") or cfg.get("resume_structured_en") or "").strip()
    return structured or passed


def build_qa_knowledge_context(
    qa_cfg=None,
    lang="ru",
    target_query: Optional[str] = None,
    max_items: Optional[int] = None,
) -> str:
    """
    Формирует ПОЛНЫЙ структурированный контекст базы проверенных ответов соискателя (qa_answers.json)
    для передачи в промпт нейросети.
    По умолчанию max_items=None — передаются ВСЕ записи базы без обрезки.
    Записи разделяются на 2 приоритетных блока:
      1) Проверенные пользователем правила, директивы и факты (auto_learned=False) — высший приоритет.
      2) Автосохранённые ИИ факты (auto_learned=True) — вторичный приоритет.
    При наличии target_query более релевантные записи поднимаются вверх внутри своего приоритетного блока,
    но ни одна запись не отбрасывается. Каждая запись получает стабильный тег [QA#N] для явного цитирования.
    """
    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()

    answers = qa_cfg.get("answers", [])
    if not isinstance(answers, list) or not answers:
        return ""

    manual_items = [it for it in answers if isinstance(it, dict) and not it.get("auto_learned")]
    auto_items = [it for it in answers if isinstance(it, dict) and it.get("auto_learned")]

    if target_query:
        q_low = str(target_query).lower()
        q_words = set(re.findall(r'[a-zA-Zа-яА-ЯёЁ0-9]{2,}', q_low))

        def relevance_score(item):
            kws = [str(k).lower() for k in (item.get("keywords") or [])]
            ans_low = str(item.get("answer", "")).lower()
            src_low = " ".join(str(sq).lower() for sq in (item.get("source_questions") or [])[:3])
            score = 0
            for kw in kws:
                if kw and kw in q_low:
                    score += 6
                kw_tokens = set(re.findall(r'[a-zA-Zа-яА-ЯёЁ0-9]{2,}', kw))
                for w in q_words:
                    if w in kw_tokens:
                        score += 4
                    elif len(w) >= 3 and w in kw:
                        score += 2
            for w in q_words:
                if len(w) >= 3:
                    if w in ans_low:
                        score += 1
                    if w in src_low:
                        score += 1
            return score

        manual_items.sort(key=relevance_score, reverse=True)
        auto_items.sort(key=relevance_score, reverse=True)

    if max_items:
        if len(manual_items) >= max_items:
            manual_items = manual_items[:max_items]
            auto_items = []
        else:
            auto_items = auto_items[: max_items - len(manual_items)]

    lines = []
    is_en = (lang == "en")
    idx = 1
    if is_en:
        lines.append("=== MANDATORY CANDIDATE RULES & VERIFIED Q&A KNOWLEDGE BASE (HIGHEST PRIORITY — CHECK EVERY ENTRY!) ===")
        lines.append(
            "IMPORTANT: Entries below contain both verified facts AND binding candidate policies/prohibitions/directives:\n"
            "- Any rule, refusal, or restriction from the candidate (e.g. refusing a messenger/channel, test task, AI recruiter, or office work) is MANDATORY and overrides default polite agreement.\n"
            "- If an entry contains a meta-instruction for you (e.g. 'offer the candidate's known contacts from the knowledge base'), NEVER echo the instruction text to the employer — EXECUTE it using the candidate's real contacts/data from the knowledge base.\n"
            "- NEVER blindly copy a Q&A answer that addresses a different aspect than asked (e.g. copying project count when asked 'how many years/how long'). Answer the exact requested aspect using resume dates and Q&A facts."
        )
        for item in manual_items:
            kw_list = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
            kw = ", ".join(kw_list[:2]) if kw_list else "general"
            ans = str(item.get("answer", "")).strip()
            lines.append(f"[QA#{idx}] [{kw}] -> \"{ans}\"")
            idx += 1
        if auto_items:
            lines.append("")
            lines.append("=== ADDITIONAL AUTO-SAVED FACTS (SECONDARY PRIORITY) ===")
            for item in auto_items:
                kw_list = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
                kw = ", ".join(kw_list[:2]) if kw_list else "general"
                ans = str(item.get("answer", "")).strip()
                lines.append(f"[QA#{idx}] [{kw}] -> \"{ans}\"")
                idx += 1
        fallback = qa_cfg.get("default_fallback")
        if fallback:
            lines.append(f"General Profile Summary: \"{fallback}\"")
    else:
        lines.append("=== ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА И ПРОВЕРЕННЫЕ ОТВЕТЫ СОИСКАТЕЛЯ (ВЫСШИЙ ПРИОРИТЕТ — ПРОЧИТАЙ КАЖДЫЙ ПУНКТ!) ===")
        lines.append(
            "ВАЖНО: Записи ниже содержат как проверенные факты, так и ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА / ЗАПРЕТЫ / ДИРЕКТИВЫ соискателя:\n"
            "- Любое правило, отказ или ограничение соискателя (например, запрет/отказ от мессенджера, тестового задания, ИИ-рекрутера, офиса) ОБЯЗАТЕЛЬНО К ИСПОЛНЕНИЮ и ВСЕГДА важнее стандартной вежливости («Хорошо, сейчас напишу»).\n"
            "- Если в записи написана директива для тебя (например, «предложи известные контакты соискателя из базы знаний»), НИКОГДА не копируй саму инструкцию работодателю — ВЫПОЛНИ её, подставив реальные контакты/данные кандидата из базы знаний!\n"
            "- НИКОГДА не копируй ответ из Q&A вслепую, если он отвечает на другой аспект вопроса (например, спрашивают СРОК/СКОЛЬКО ЛЕТ, а в записи указано только количество проектов) — отвечай строго на заданный аспект с опорой на даты резюме и факты Q&A."
        )
        for item in manual_items:
            kw_list = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
            kw = ", ".join(kw_list[:2]) if kw_list else "общие вопросы"
            ans = str(item.get("answer", "")).strip()
            lines.append(f"[QA#{idx}] [{kw}] -> \"{ans}\"")
            idx += 1
        if auto_items:
            lines.append("")
            lines.append("=== ДОПОЛНИТЕЛЬНЫЕ АВТОСОХРАНЁННЫЕ ФАКТЫ (ВТОРИЧНЫЙ ПРИОРИТЕТ) ===")
            for item in auto_items:
                kw_list = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
                kw = ", ".join(kw_list[:2]) if kw_list else "общие вопросы"
                ans = str(item.get("answer", "")).strip()
                lines.append(f"[QA#{idx}] [{kw}] -> \"{ans}\"")
                idx += 1
        fallback = qa_cfg.get("default_fallback")
        if fallback:
            lines.append(f"Базовый профиль: \"{fallback}\"")

    return "\n".join(lines)

def ask_user_or_refine_answer(client, model_name, question_text, draft_answer, options=None, qa_cfg=None):
    """
    Если скрипт запущен в интерактивном терминале — дает 15 секунд на ввод ответа/указания.
    Если пользователь нажал Enter или прошло 15 секунд — автоматически принимает draft_answer.
    В автономном режиме (auto_apply=True) не блокирует процесс и возвращает ответ нейросети сразу.
    """
    import sys
    import select

    try:
        cfg_path = _get_data_file("config.json")
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if cfg.get("auto_apply", True) and not cfg.get("interactive_screening", False):
                return clean_screening_answer(draft_answer)
    except Exception:
        pass

    is_interactive_stream = os.environ.get("BROWSER_STREAM") == "1"
    if not (sys.stdin and (sys.stdin.isatty() or is_interactive_stream)):
        return clean_screening_answer(draft_answer)

    print("\n" + "=" * 70)
    print("ВНИМАНИЕ: Нестандартный вопрос в анкете/чате (нет в базе знаний):")
    print(f"   Вопрос: {question_text}")
    if options:
        print(f"   Варианты: {options}")
    print(f"   Предварительный ответ LLM:\n   \"{draft_answer}\"")
    print("-" * 70)
    print("   • Нажмите [Enter] или подождите 15 сек — ответ подтвердится автоматически.")
    print("   • Или введите краткий тезис (например: '80% бэк, 20% фронт'),")
    print("     нейросеть сформулирует его в лучшем виде:")
    print("Ваш ответ (автоподтверждение через 15 сек) > ", end="", flush=True)

    user_input = ""
    try:
        rlist, _, _ = select.select([sys.stdin], [], [], 15.0)
        if rlist:
            user_input = sys.stdin.readline().strip()
        else:
            print("\n Таймаут (15 сек) — автоматически подтверждаем ответ нейросети и продолжаем.")
    except Exception:
        pass

    if not user_input:
        clean_draft = clean_screening_answer(draft_answer)
        return clean_draft

    print("Формулируем экспертный ответ на основе ваших указаний...")
    cand = get_candidate_profile()
    cand_name = str(cand.get("name") or cand.get("name_en") or "соискателя").strip()
    cand_role = str(cand.get("title") or "").strip()
    cand_desc = f"{cand_name} ({cand_role})" if cand_role else cand_name
    refine_prompt = f"""
Ты представляешь соискателя {cand_desc}.
Работодатель задал вопрос: "{question_text}"
{f"Варианты ответа: {options}" if options else ""}
Кандидат дал краткое указание, как ответить: "{user_input}"

ТРЕБОВАНИЯ К ОТВЕТУ:
- Отвечай естественным языком живого разработчика, уверенно и профессионально на русском языке.
- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать английские служебные инструкции ('Need answer...', 'Could say:').
- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать шаблоны нейросетей («являясь специалистом», «богатый опыт» и т.п.).
- НЕ используй длинное тире («—») — пиши дефис («-») или формулируй без тире.
- НЕ ставь точку в самом конце предложения.
{'ВЫБЕРИ ТОЧНЫЙ ВАРИАНТ ИЗ СПИСКА ВАРИАНТОВ' if options else 'Ответ должен быть кратким (1-2 емких предложения), емким и отражать суть указания кандидата.'}
"""
    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Отвечай строго на русском языке живым естественным стилем без штампов нейросетей, без английских инструкций и без вводных рассуждений."},
                {"role": "user", "content": refine_prompt}
            ],
            temperature=0.2,
            max_tokens=1000,
            task_name="answer_screening_refine"
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip().strip('"')
        reasoning = getattr(msg, "reasoning_content", "") or ""
        
        if content:
            ans = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
            ans = re.sub(r'<think>.*', '', ans, flags=re.DOTALL).strip()
        else:
            clean_res = re.sub(r'<think>.*?</think>', '', reasoning, flags=re.DOTALL).strip()
            ru_quotes = re.findall(r'["«]([А-Яа-я0-9\s\-\.,:!?]+)["»]', clean_res)
            ans = ru_quotes[-1] if ru_quotes else user_input

        ans = clean_screening_answer(ans)
        print(f"Сформирован ответ: \"{ans}\"")
        try:
            auto_learn_and_save_qa_answer(
                client,
                model_name,
                question_text,
                ans,
                qa_cfg=qa_cfg,
            )
        except Exception:
            pass
        return ans
    except Exception as e:
        print(f"Ошибка обработки тезиса: {e}")
        return clean_screening_answer(user_input)

_CANDIDATE_CONFIG = None

def get_candidate_profile():
    global _CANDIDATE_CONFIG
    if _CANDIDATE_CONFIG is not None:
        return _CANDIDATE_CONFIG
    cfg_path = _get_data_file("config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                c = json.load(f)
                _CANDIDATE_CONFIG = c.get("candidate", {})
                return _CANDIDATE_CONFIG
        except Exception:
            pass
    _CANDIDATE_CONFIG = {}
    return _CANDIDATE_CONFIG

def get_cover_letter_tone() -> str:
    """Возвращает пользовательскую настройку тона и акцентов сопроводительных писем из config.json."""
    cfg = _load_config_cached()
    raw = str(cfg.get("cover_letter_tone") or "").strip()
    if not raw or (raw.startswith("<") and raw.endswith(">")) or "CHANGE_ME" in raw:
        return ""
    return raw


def get_cover_letter_template(lang: str = "ru") -> str:
    """Возвращает базовый шаблон сопроводительного письма для заданного языка из config.json."""
    cfg = _load_config_cached()
    letters = cfg.get("cover_letters")
    if not isinstance(letters, dict):
        return ""
    lang_norm = "en" if str(lang).lower().startswith("en") else "ru"
    raw = str(letters.get(lang_norm) or "").strip()
    if not raw or (raw.startswith("<") and raw.endswith(">")) or "CHANGE_ME" in raw:
        return ""
    return raw


def _is_config_placeholder(val: Any) -> bool:
    s = str(val or "").strip()
    if not s:
        return True
    if (s.startswith("<") and s.endswith(">")) or "CHANGE_ME" in s:
        return True
    low = s.lower()
    if low.startswith("/path/to/your/") or low in (
        "имя фамилия",
        "first last",
        "you@example.com",
        "@your_telegram",
        "https://linkedin.com/in/your-profile",
        "https://github.com/your-username",
        "https://your-portfolio.example.com",
        "+0 (000) 000-00-00",
        "+00 000 000 000",
        "+0000000000",
        "+00000000000",
        "0000000000",
        "000000000",
    ):
        return True
    return False


_ITU_DIAL_COUNTRY_MAP = {
    "1": ("United States", "United States (+1)"),
    "7": ("Russia", "Russia (+7)"),
    "31": ("Netherlands", "Netherlands (+31)"),
    "33": ("France", "France (+33)"),
    "34": ("Spain", "Spain (+34)"),
    "39": ("Italy", "Italy (+39)"),
    "44": ("United Kingdom", "United Kingdom (+44)"),
    "48": ("Poland", "Poland (+48)"),
    "49": ("Germany", "Germany (+49)"),
    "61": ("Australia", "Australia (+61)"),
    "62": ("Indonesia", "Indonesia (+62)"),
    "63": ("Philippines", "Philippines (+63)"),
    "65": ("Singapore", "Singapore (+65)"),
    "66": ("Thailand", "Thailand (+66)"),
    "81": ("Japan", "Japan (+81)"),
    "82": ("South Korea", "South Korea (+82)"),
    "84": ("Vietnam", "Vietnam (+84)"),
    "90": ("Turkey", "Turkey (+90)"),
    "91": ("India", "India (+91)"),
    "357": ("Cyprus", "Cyprus (+357)"),
    "374": ("Armenia", "Armenia (+374)"),
    "375": ("Belarus", "Belarus (+375)"),
    "380": ("Ukraine", "Ukraine (+380)"),
    "381": ("Serbia", "Serbia (+381)"),
    "382": ("Montenegro", "Montenegro (+382)"),
    "971": ("United Arab Emirates", "United Arab Emirates (+971)"),
    "972": ("Israel", "Israel (+972)"),
    "995": ("Georgia", "Georgia (+995)"),
    "998": ("Uzbekistan", "Uzbekistan (+998)"),
}


def _clean_cand_val(cand: Optional[dict], *keys: str) -> str:
    if not isinstance(cand, dict):
        return ""
    for k in keys:
        v = cand.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s and not _is_config_placeholder(s):
            return s
    return ""


def get_candidate_phone_info(cand: Optional[dict] = None, lang: str = "en") -> dict:
    """
    Универсально извлекает номер телефона, локальные цифры без кода страны, dial-код
    и страну телефона из профиля кандидата (config.json['candidate']) без хардкода.
    """
    eff_cand = cand if isinstance(cand, dict) else get_candidate_profile()
    is_ru = str(lang or "en").strip().lower().startswith("ru")

    selected_key = ""
    raw_phone = ""
    if is_ru:
        search_keys = ("phone_ru_raw", "phone_ru", "phone", "phone_en", "phone_international", "phone_vn_raw", "phone_vn")
    else:
        search_keys = ("phone_international", "phone_en", "phone_vn_raw", "phone_vn", "phone", "phone_ru_raw", "phone_ru")

    for k in search_keys:
        val = _clean_cand_val(eff_cand, k)
        if val:
            selected_key = k
            raw_phone = val
            break

    full_digits = re.sub(r"\D", "", raw_phone)
    dial_code = ""
    country_name = ""
    country_code_label = ""

    if selected_key in ("phone_ru_raw", "phone_ru"):
        country_code_label = _clean_cand_val(eff_cand, "phone_ru_country_code")
        explicit_local = _clean_cand_val(eff_cand, "phone_ru_digits")
    elif selected_key in ("phone_vn_raw", "phone_vn"):
        country_code_label = _clean_cand_val(eff_cand, "phone_vn_country_code")
        explicit_local = _clean_cand_val(eff_cand, "phone_vn_digits")
    else:
        country_code_label = _clean_cand_val(eff_cand, "phone_country_code")
        explicit_local = _clean_cand_val(eff_cand, "phone_digits")

    if raw_phone.startswith("+") and full_digits:
        for cc_len in (3, 2, 1):
            pref = full_digits[:cc_len]
            if pref in _ITU_DIAL_COUNTRY_MAP:
                dial_code = pref
                country_name, mapped_label = _ITU_DIAL_COUNTRY_MAP[pref]
                if not country_code_label:
                    country_code_label = mapped_label
                break
        if not dial_code and len(full_digits) > 9:
            dial_code = full_digits[: max(1, len(full_digits) - 10)]
    elif country_code_label:
        m_cc = re.search(r"\+(\d{1,3})", country_code_label)
        if m_cc:
            dial_code = m_cc.group(1)
        m_name = re.match(r"^\s*([A-Za-zА-Яа-яЁё\s\-]+?)(?:\s*\(|$)", country_code_label)
        if m_name:
            country_name = m_name.group(1).strip()

    if not country_name and country_code_label:
        m_name = re.match(r"^\s*([A-Za-zА-Яа-яЁё\s\-]+?)(?:\s*\(|$)", country_code_label)
        if m_name:
            country_name = m_name.group(1).strip()

    if explicit_local and re.sub(r"\D", "", explicit_local):
        local_digits = re.sub(r"\D", "", explicit_local)
    elif dial_code and full_digits.startswith(dial_code) and len(full_digits) > len(dial_code) + 5:
        local_digits = full_digits[len(dial_code):]
    else:
        local_digits = full_digits

    e164 = f"+{full_digits}" if full_digits and raw_phone.startswith("+") else (raw_phone or (f"+{dial_code}{local_digits}" if dial_code and local_digits else local_digits))

    return {
        "raw": raw_phone,
        "e164": e164,
        "full_digits": full_digits,
        "local_digits": local_digits,
        "dial_code": f"+{dial_code}" if dial_code else "",
        "country_name": country_name,
        "country_code_label": country_code_label,
    }


def get_candidate_date_of_birth(cand: Optional[dict] = None, qa_cfg: Optional[dict] = None) -> str:
    """Возвращает дату рождения кандидата с приоритетом базы Q&A («Вопросы и ответы») и фолбэком в config.json['candidate']."""
    eff_qa = qa_cfg if isinstance(qa_cfg, dict) and isinstance(qa_cfg.get("answers"), list) else load_qa_answers()
    answers = eff_qa.get("answers", []) if isinstance(eff_qa, dict) else []
    dob_exact_kws = {"дата рождения", "date of birth", "birth date", "birthday", "dob"}
    fallback_ans = ""
    for item in answers:
        if not isinstance(item, dict):
            continue
        ans = str(item.get("answer") or "").strip()
        if not ans or _is_config_placeholder(ans):
            continue
        if str(item.get("candidate_field") or "").strip() == "date_of_birth":
            return ans
        kws = {str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()}
        if kws & dob_exact_kws and not fallback_ans:
            fallback_ans = ans
    if fallback_ans:
        return fallback_ans
    eff_cand = cand if isinstance(cand, dict) else get_candidate_profile()
    return _clean_cand_val(eff_cand, "date_of_birth", "birth_date", "dob")


def get_candidate_own_identifiers(cand: Optional[dict] = None, cfg: Optional[dict] = None) -> dict:
    """Возвращает собственные email, telegram-ники и контакты кандидата строго из config.json."""
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    eff_cand = cand if isinstance(cand, dict) else (eff_cfg.get("candidate") if isinstance(eff_cfg.get("candidate"), dict) else get_candidate_profile())

    emails = set()
    for em in (
        _clean_cand_val(eff_cand, "email"),
        _clean_cand_val(eff_cand, "email_secondary"),
        _clean_cand_val(eff_cfg.get("linkedin") if isinstance(eff_cfg.get("linkedin"), dict) else {}, "login"),
    ):
        if em and "@" in em and "." in em:
            emails.add(em.lower())

    telegrams = set()
    raw_tg = _clean_cand_val(eff_cand, "telegram")
    if raw_tg:
        tg_clean = re.sub(r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/", "", raw_tg, flags=re.I)
        tg_clean = tg_clean.split("?")[0].strip("/").lstrip("@").strip().lower()
        if tg_clean:
            telegrams.add(tg_clean)

    portfolio = _clean_cand_val(eff_cand, "portfolio")
    cv_url = _clean_cand_val(eff_cand, "cv_url") or portfolio
    return {
        "emails": emails,
        "telegrams": telegrams,
        "email": _clean_cand_val(eff_cand, "email"),
        "telegram": raw_tg,
        "name_ru": _clean_cand_val(eff_cand, "name", "name_ru", "name_en"),
        "name_en": _clean_cand_val(eff_cand, "name_en", "name"),
        "title": _clean_cand_val(eff_cand, "title"),
        "portfolio": portfolio,
        "cv_url": cv_url,
        "linkedin": _clean_cand_val(eff_cand, "linkedin"),
        "github": _clean_cand_val(eff_cand, "github"),
    }


def get_candidate_cv_path(lang: str = "ru", cfg: Optional[dict] = None) -> str:
    """Возвращает путь к резюме кандидата из config.json['cv_files'] без хардкода автора."""
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    cv_files = eff_cfg.get("cv_files") if isinstance(eff_cfg.get("cv_files"), dict) else {}
    lang_norm = "en" if str(lang or "").strip().lower().startswith("en") else "ru"
    other_lang = "ru" if lang_norm == "en" else "en"
    for k in (lang_norm, other_lang):
        p = str(cv_files.get(k) or "").strip()
        if p and not _is_config_placeholder(p):
            return p
    return ""


def get_candidate_resume_title(lang: str = "ru", cfg: Optional[dict] = None) -> str:
    """Возвращает заголовок резюме кандидата из config.json без хардкода автора."""
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    titles = eff_cfg.get("resume_titles") if isinstance(eff_cfg.get("resume_titles"), dict) else {}
    cand = eff_cfg.get("candidate") if isinstance(eff_cfg.get("candidate"), dict) else {}
    lang_norm = "en" if str(lang or "").strip().lower().startswith("en") else "ru"
    other_lang = "ru" if lang_norm == "en" else "en"
    for candidate_val in (titles.get(lang_norm), titles.get(other_lang), cand.get("title")):
        s = str(candidate_val or "").strip()
        if s and not _is_config_placeholder(s):
            return s
    return ""


def detect_cv_language(pdf_path: str, default_lang: str = "ru", cfg: Optional[dict] = None) -> str:
    """Определяет язык файла резюме по сопоставлению с config.json['cv_files'] или суффиксу _en/_ru."""
    eff_default = "en" if str(default_lang or "").strip().lower().startswith("en") else "ru"
    p = str(pdf_path or "").strip()
    if not p:
        return eff_default
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    cv_files = eff_cfg.get("cv_files") if isinstance(eff_cfg.get("cv_files"), dict) else {}
    p_norm = os.path.normpath(p).lower()
    en_cfg = str(cv_files.get("en") or "").strip()
    ru_cfg = str(cv_files.get("ru") or "").strip()
    if en_cfg and os.path.normpath(en_cfg).lower() == p_norm:
        return "en"
    if ru_cfg and os.path.normpath(ru_cfg).lower() == p_norm:
        return "ru"
    base = os.path.basename(p_norm)
    if re.search(r"(?:^|[_\-\s])en(?:\.[^.]+)?$", base):
        return "en"
    if re.search(r"(?:^|[_\-\s])ru(?:\.[^.]+)?$", base):
        return "ru"
    return eff_default


def build_default_vacancy_validation_prompt(scope: str = "ru", cfg: Optional[dict] = None) -> str:
    """Формирует базовый промпт критериев валидации вакансии из резюме и профиля кандидата."""
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    cand = eff_cfg.get("candidate") if isinstance(eff_cfg.get("candidate"), dict) else {}
    titles = eff_cfg.get("resume_titles") if isinstance(eff_cfg.get("resume_titles"), dict) else {}
    queries = [str(q).strip() for q in (eff_cfg.get("search_queries") or []) if str(q).strip()]
    scope_norm = "en" if str(scope).lower() in ("en", "international", "international_or_relocation") else "ru"

    if scope_norm == "ru":
        role_title = str(titles.get("ru") or cand.get("title") or "").strip()
        queries_line = f"Ключевые направления поиска: {', '.join(queries)}." if queries else ""
        role_line = f"Целевая специализация кандидата: {role_title}." if role_title else ""
        return "\n".join(
            p for p in [
                "КРИТЕРИИ ВАЛИДАЦИИ ДЛЯ РОССИЙСКИХ КОМПАНИЙ (РЫНОК РФ):",
                role_line,
                queries_line,
                "1. ЦЕЛЕВОЙ СТЕК, ДОМЕН И ТИП РОЛИ (is_target_stack = true, fit_score 7-10):",
                "   - Вакансия соответствует не только языку программирования, но и ИНЖЕНЕРНОМУ ДОМЕНУ, платформе, экосистеме и проектному опыту из структурированного резюме кандидата.",
                "   - Грейд задач соответствует уровню кандидата (без стажёрских позиций и обучения с нуля).",
                "2. ДИСКВАЛИФИЦИРУЮЩИЕ И НЕЦЕЛЕВЫЕ ВАКАНСИИ (is_target_stack = false, fit_score <= 4):",
                "   - Позиции на чужой основной стек или роль (не соответствующие опыту и ограничениям стека в резюме), стажировки, реклама курсов или резюме соискателя.",
                "   - ДОМЕННОЕ НЕСОВПАДЕНИЕ ПРИ ТОМ ЖЕ ЯЗЫКЕ: если язык программирования совпадает (например, C++ или Python), но вакансия относится к принципиально другому инженерному домену/платформе, чьи ключевые технологии отсутствуют в резюме (например, Embedded Linux/Kernel/Yocto/Firmware vs GameDev/Unreal Engine; системное программирование/драйверы vs веб-бэкенд; QA/DevOps vs продуктовая разработка) -> is_target_stack = false, fit_score <= 4.",
                "3. ГРАФИК И ФОРМАТ РАБОТЫ (строго по ЯВНО указанному в тексте вакансии):",
                "   - Проверяй, указан ли в тексте вакансии ЯВНО график работы (офис / гибрид / сменный / удалёнка).",
                "   - Явно указанный график офис/гибрид/сменный при предпочтении кандидата только удалённой работой -> is_target_stack = false, fit_score <= 4, schedule_conflicts_with_profile = true.",
                "   - График в тексте вакансии НЕ указан -> НЕ снижай оценку за формат работы (формат может обсуждаться); schedule_conflicts_with_profile = false.",
                "   - НЕ применяй проверки зарубежного разрешения на работу, визового спонсорства и международного языкового барьера.",
            ] if p
        )

    role_title = str(titles.get("en") or cand.get("title") or "").strip()
    li_cfg = eff_cfg.get("linkedin") if isinstance(eff_cfg.get("linkedin"), dict) else {}
    en_queries = [str(q).strip() for q in (li_cfg.get("search_queries") or queries) if str(q).strip()]
    cand_english = _clean_cand_val(cand, "english_level") or "указан в резюме"
    cand_citizenship = _clean_cand_val(cand, "citizenship", "citizenship_ru") or "указано в резюме / Q&A"
    cand_auth = _clean_cand_val(cand, "work_authorization") or "указано в резюме / Q&A"
    role_line = f"Target role & specialization: {role_title}." if role_title else ""
    queries_line = f"Target keywords: {', '.join(en_queries)}." if en_queries else ""
    return "\n".join(
        p for p in [
            "КРИТЕРИИ ВАЛИДАЦИИ ДЛЯ ЗАРУБЕЖНЫХ КОМПАНИЙ И РЕЛОКАЦИИ (МЕЖДУНАРОДНЫЙ РЫНОК):",
            role_line,
            queries_line,
            f"Гражданство и разрешение на работу: {cand_citizenship}; {cand_auth}.",
            f"Уровень английского кандидата: {cand_english} (ориентируйся на языки из резюме и Q&A).",
            "1. ОСЬ 1 — СТЕК, ДОМЕН И РОЛЬ (ОБЯЗАТЕЛЬНЫЙ ПОТОЛОК ОЦЕНКИ):",
            "   - Вакансия должна совпадать с резюме кандидата по ОСНОВНОМУ языку/стеку, ИНЖЕНЕРНОМУ ДОМЕНУ/ПЛАТФОРМЕ/ЭКОСИСТЕМЕ и грейду (7-10 только при реальном совпадении стека и домена).",
            "   - ДИСКВАЛИФИКАЦИЯ ПО ДОМЕНУ И СТЕКУ (is_target_stack = false, fit_score <= 4): чужой основной стек/роль, стажировки, А ТАКЖЕ чужой инженерный домен/платформа при формальном совпадении одного языка программирования (например, Embedded Linux / Kernel / Yocto / Firmware / Drivers на C/C++ для GameDev / Unreal Engine C++ разработчика, или наоборот — если ключевые платформы и технологии вакансии отсутствуют в резюме кандидата).",
            "2. ОСЬ 2 — ФОРМАТ РАБОТЫ, ГЕО-ОГРАНИЧЕНИЯ И РЕЛОКАЦИЯ (НЕ ПОВЫШАЕТ ОЦЕНКУ ВЫШЕ ОСИ 1):",
            "   - Global Remote / Work from anywhere / Worldwide / Remote B2B / Contractor / EOR (Deel, Remote.com, Oyster) без требования местного ВНЖ: нет гео-штрафа; итоговый fit_score может быть 9-10 ТОЛЬКО если Ось 1 (стек + домен + роль) также совпадает на 9-10! Сам по себе Global Remote НИКОГДА не делает нерелевантную по домену вакансию подходящей.",
            "   - ЛОВУШКА «ЛОКАЛЬНЫЙ REMOTE» (ДИСКВАЛИФИКАЦИЯ, fit_score <= 4, has_visa_or_citizenship_barrier = true, work_format = \"remote_geo_locked\"): Remote в рамках EU/US/UK only или требование местного разрешения на работу без спонсорства (если у кандидата нет такого разрешения по профилю/Q&A), W2 only / no B2B.",
            "   - Офис или гибрид с реальной релокацией и визовым спонсорством (Visa Sponsorship / Relocation package / Blue Card) в дружественные и комфортные хабы (Кипр, Сербия, Черногория, Грузия, Армения, Казахстан, ОАЭ, Таиланд, Вьетнам, ЕС, Великобритания, Швейцария, США, Канада, Сингапур и др.): допустимо (fit_score до 7-9 при совпадении Оси 1).",
            f"   - ДИСКВАЛИФИКАЦИЯ (fit_score <= 4): зарубежный офис/гибрид без визового спонсорства (office_no_sponsor), если кандидату требуется виза, либо физическая релокация в небезопасные/нежелательные юрисдикции (relocation_undesirable).",
            "3. ОСЬ 3 — ЯЗЫКОВОЙ БАРЬЕР (english_and_local_lang_ok):",
            f"   - Сопоставь требования языка в вакансии с реальными языками кандидата ({cand_english} и языки в резюме). Если уровня кандидата достаточно и не требуется отсутствующий у него местный язык -> english_and_local_lang_ok = true.",
            "   - Жёсткое требование уровня выше имеющегося у кандидата (например, Native/C2 при B2) либо обязательное знание местного языка страны, которого нет в резюме (немецкий, польский, нидерландский, французский и т.д.) -> english_and_local_lang_ok = false, fit_score <= 4.",
            "4. ОСЬ 4 — ДРУЖЕЛЮБНАЯ СРЕДА (бонус +1..+2 ТОЛЬКО при совпадении Оси 1, is_russian_friendly = true):",
            "   - Русскоязычная команда/фаундеры, компании с корнями из РФ/СНГ в дружественных хабах, готовность к международному B2B/EOR или явная визовая поддержка.",
            "   - ВАЖНО: бонус Оси 4 НЕ отменяет проверку Оси 1 (стек + домен) и Оси 2 (виза/разрешение на работу).",
        ] if p
    )


def get_vacancy_validation_prompt(scope: str = "ru", cfg: Optional[dict] = None) -> str:
    """Возвращает пользовательский промпт валидации вакансии из config.json или базовый шаблон."""
    eff_cfg = cfg if isinstance(cfg, dict) else _load_config_cached()
    scope_norm = "en" if str(scope).lower() in ("en", "international", "international_or_relocation") else "ru"
    key = f"vacancy_validation_prompt_{scope_norm}"
    raw = str(eff_cfg.get(key) or "").strip()
    if not _is_config_placeholder(raw):
        return raw
    return build_default_vacancy_validation_prompt(scope_norm, eff_cfg)


def build_candidate_knowledge_context(cand=None, lang="ru", resume_text: str = "") -> str:
    """
    Формирует структурированный контекст резюме, общих данных кандидата и поведенческих правил для LLM.
    Персональные факты берутся из qa_answers.json, config.json['candidate'] и структурированной выжимки резюме.
    """
    if not cand:
        cand = get_candidate_profile()
    is_en = (lang == "en")
    resume_digest = get_structured_resume_context(lang="en" if is_en else "ru", resume_text=resume_text)

    general_lines = []
    if isinstance(cand, dict):
        field_order = [
            ("name_en" if is_en else "name", "Name" if is_en else "Имя"),
            ("title", "Role" if is_en else "Должность"),
            ("email", "Email"),
            ("phone", "Phone" if is_en else "Телефон"),
            ("phone_ru", "Phone (RU)" if is_en else "Телефон (РФ)"),
            ("phone_vn", "Phone (Intl)" if is_en else "Телефон (международный)"),
            ("telegram", "Telegram"),
            ("github", "GitHub"),
            ("linkedin", "LinkedIn"),
            ("portfolio", "Portfolio" if is_en else "Портфолио"),
            ("city_en" if is_en else "city_ru", "City" if is_en else "Город"),
            (
                ("location" if cand.get("location") else "location_foreign")
                if is_en
                else ("location_ru" if cand.get("location_ru") else ("city_ru" if cand.get("city_ru") else "location")),
                "Location" if is_en else "Локация",
            ),
            ("citizenship" if is_en else "citizenship_ru", "Citizenship" if is_en else "Гражданство"),
            ("date_of_birth", "Date of Birth" if is_en else "Дата рождения"),
            ("work_authorization", "Work Authorization" if is_en else "Разрешение на работу"),
            ("english_level", "English" if is_en else "Английский"),
            ("current_employer", "Current company" if is_en else "Текущая компания"),
            ("current_title", "Current role" if is_en else "Текущая роль"),
            ("salary_expectation_usd" if is_en else "salary_expectation_rub", "Expected salary" if is_en else "Ожидаемая зарплата"),
        ]
        seen_keys = set()
        for key, label in field_order:
            if key in seen_keys:
                continue
            seen_keys.add(key)
            val = cand.get(key)
            if val is None:
                continue
            sval = str(val).strip()
            if not sval or (sval.startswith("<") and sval.endswith(">")) or "CHANGE_ME" in sval:
                continue
            general_lines.append(f"- {label}: {sval}")
        if "visa_sponsorship_required" in cand and cand.get("visa_sponsorship_required") is not None:
            need_sp = bool(cand.get("visa_sponsorship_required"))
            if is_en:
                sp_txt = (
                    "YES (requires employer visa sponsorship / relocation support for US/EU/foreign local employment)"
                    if need_sp else
                    "NO (does not require visa sponsorship)"
                )
                general_lines.append(f"- Visa Sponsorship Required: {sp_txt}")
            else:
                sp_txt = (
                    "ДА (требуется визовое спонсорство/релокационная поддержка для локального найма в США/ЕС/за рубежом)"
                    if need_sp else
                    "НЕТ (визовое спонсорство не требуется)"
                )
                general_lines.append(f"- Требуется визовое спонсорство: {sp_txt}")

    general_block = "\n".join(general_lines)
    today_str = datetime.now().strftime("%Y-%m-%d")
    if is_en:
        parts = [
            f"CURRENT DATE: {today_str} (use this date to calculate exact years/months of experience from resume ranges like '03/2023 – Present').",
            f"STRUCTURED CANDIDATE RESUME:\n{resume_digest}",
        ]
        if general_block:
            parts.append(f"GENERAL CANDIDATE INFO:\n{general_block}")
        parts.append(
            "CONTEXTUAL RULES (PHONE & LOCATION PRIVACY):\n"
            "- If separate domestic vs international phone/city entries exist in Q&A or General Info, pick the one matching the vacancy language/region.\n"
            "- Location rule: Do NOT mention city or country of residence unless explicitly asked! Never disclose foreign location in Russian-language applications."
        )
        return "\n\n".join(parts)
    else:
        parts = [
            f"СЕГОДНЯШНЯЯ ДАТА: {today_str} (используй её для точного расчёта стажа в годах/месяцах по датам из резюме, например «03/2023 – наст. время»).",
            f"СТРУКТУРИРОВАННОЕ РЕЗЮМЕ СОИСКАТЕЛЯ:\n{resume_digest}",
        ]
        if general_block:
            parts.append(f"ОБЩИЕ ДАННЫЕ СОИСКАТЕЛЯ:\n{general_block}")
        ru_loc_hint = _clean_cand_val(cand, "location_ru", "city_ru")
        ru_loc_suffix = f" ({ru_loc_hint})" if ru_loc_hint else ""
        if ru_loc_hint:
            loc_rule_block = (
                "КОНТЕКСТНЫЕ ПРАВИЛА (ТЕЛЕФОН И ПРИВАТНОСТЬ ЛОКАЦИИ):\n"
                "- Если в Q&A или общих данных указаны раздельные контакты/города для РФ и зарубежных вакансий, выбирай вариант под язык и регион компании.\n"
                f"- Локация для российских / русскоязычных компаний (РФ / СНГ): кандидат находится в РОССИИ{ru_loc_suffix} и работает с территории РФ. "
                "На любые вопросы о проживании или готовности работать с территории РФ / только из РФ / из РФ, РБ, Армении, Казахстана (в т.ч. кнопки «Да»/«Нет») — подтверждай работу с территории РФ (выбирай «Да»)!\n"
                "- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать зарубежную локацию в русскоязычных чатах, письмах и анкетах, даже если в других пунктах базы для EN-вакансий указана другая страна!\n"
                "- Если работодатель прямо НЕ спрашивал про город и страну проживания — НЕ упоминай их вообще."
            )
        else:
            loc_rule_block = (
                "КОНТЕКСТНЫЕ ПРАВИЛА (ТЕЛЕФОН И ПРИВАТНОСТЬ ЛОКАЦИИ):\n"
                "- Если в Q&A или общих данных указаны раздельные контакты/города для разных регионов, выбирай вариант под язык и регион компании.\n"
                "- В вопросах о локации и территории работы опирайся строго на факты из общих данных, резюме и базы Q&A кандидата.\n"
                "- Если работодатель прямо НЕ спрашивал про город и страну проживания — НЕ упоминай их вообще."
            )
        parts.append(loc_rule_block)
        return "\n\n".join(parts)


def _normalize_option_str(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _match_option_text(candidate_val: Any, options: List[str]) -> Optional[str]:
    """Сопоставляет строку/индекс с реальным вариантом из options без гадания."""
    if candidate_val is None or isinstance(candidate_val, bool):
        return None
    if isinstance(candidate_val, int):
        return options[candidate_val] if 0 <= candidate_val < len(options) else None

    c_norm = _normalize_option_str(str(candidate_val).strip().strip('"\x27'))
    if not c_norm:
        return None

    for opt in options:
        if _normalize_option_str(opt) == c_norm:
            return opt

    bracket_m = re.match(r'^\[(\d+)\]$', c_norm)
    if bracket_m:
        idx = int(bracket_m.group(1))
        if 0 <= idx < len(options):
            return options[idx]

    sub_matches = []
    for opt in options:
        o_norm = _normalize_option_str(opt)
        if not o_norm:
            continue
        if len(c_norm) >= 3 and c_norm in o_norm:
            sub_matches.append(opt)
        elif re.search(r'(?<!\w)' + re.escape(o_norm) + r'(?!\w)', c_norm):
            sub_matches.append(opt)
    if len(sub_matches) == 1:
        return sub_matches[0]
    return None


def _extract_option_from_llm_output(content: str, reasoning: str, options: List[str]) -> Tuple[Optional[str], str, bool]:
    """
    Извлекает выбранный вариант из ответа LLM (JSON с индексом/опцией или чистый текст).
    Возвращает (matched_opt, raw_picked_str, explicit_null).
    """
    clean_content = re.sub(r'<think>.*?</think>', '', (content or ""), flags=re.DOTALL)
    clean_content = re.sub(r'<think>.*', '', clean_content, flags=re.DOTALL).strip().strip('"\x27')

    parsed = _parse_json_value(content, expected_types=(dict, list))
    if parsed is None and reasoning:
        parsed = _parse_json_value(reasoning, expected_types=(dict, list))

    if isinstance(parsed, dict):
        has_idx_key = any(k in parsed for k in ("selected_index", "matched_index", "option_index", "index"))
        raw_idx = None
        for k in ("selected_index", "matched_index", "option_index", "index"):
            if k in parsed:
                raw_idx = parsed.get(k)
                break
        if isinstance(raw_idx, str) and raw_idx.strip().isdigit():
            raw_idx = int(raw_idx.strip())
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and 0 <= raw_idx < len(options):
            return options[raw_idx], options[raw_idx], False

        raw_opt = None
        for k in ("selected_option", "matched_option", "option", "answer"):
            if parsed.get(k) not in (None, ""):
                raw_opt = str(parsed.get(k)).strip()
                break
        if raw_opt:
            matched = _match_option_text(raw_opt, options)
            return matched, raw_opt, False
        if has_idx_key and raw_idx is None:
            return None, "", True

    if isinstance(parsed, list) and parsed:
        first_item = parsed[0]
        matched = _match_option_text(first_item, options)
        return matched, str(first_item), False

    picked = clean_content
    if not picked and reasoning:
        for opt in options:
            if opt.lower() in reasoning.lower():
                picked = opt
                break

    if picked:
        matched = _match_option_text(picked, options)
        if not matched and picked.isdigit():
            idx = int(picked)
            if 0 <= idx < len(options):
                matched = options[idx]
        return matched, picked, False

    return None, "", False


def _extract_multi_options_from_llm_output(content: str, reasoning: str, options: List[str]) -> Tuple[List[str], List[str]]:
    """
    Извлекает список выбранных вариантов из ответа LLM (JSON dict/list или текст).
    Возвращает (matched_options, raw_unmatched_items).
    """
    parsed = _parse_json_value(content, expected_types=(dict, list))
    if parsed is None and reasoning:
        parsed = _parse_json_value(reasoning, expected_types=(dict, list))

    matched_set = []
    unmatched = []

    def _add_matched(opt_val: Optional[str], raw_val: Any):
        if opt_val:
            if opt_val not in matched_set:
                matched_set.append(opt_val)
        elif raw_val not in (None, "") and not isinstance(raw_val, (int, bool)):
            unmatched.append(str(raw_val).strip())

    if isinstance(parsed, dict):
        indices = parsed.get("selected_indices")
        if indices is None:
            indices = parsed.get("matched_indices")
        if isinstance(indices, list):
            for idx in indices:
                if isinstance(idx, str) and idx.strip().isdigit():
                    idx = int(idx.strip())
                if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(options):
                    _add_matched(options[idx], idx)
        single_idx = parsed.get("selected_index")
        if isinstance(single_idx, int) and not isinstance(single_idx, bool) and 0 <= single_idx < len(options):
            _add_matched(options[single_idx], single_idx)

        opts_list = parsed.get("selected_options")
        if opts_list is None:
            opts_list = parsed.get("matched_options")
        if isinstance(opts_list, list):
            for item in opts_list:
                _add_matched(_match_option_text(item, options), item)
        single_opt = parsed.get("selected_option")
        if single_opt not in (None, ""):
            _add_matched(_match_option_text(single_opt, options), single_opt)
    elif isinstance(parsed, list):
        for item in parsed:
            _add_matched(_match_option_text(item, options), item)

    ordered = [opt for opt in options if opt in matched_set]
    if ordered:
        return ordered, unmatched

    clean_content = re.sub(r'<think>.*?</think>', '', (content or ""), flags=re.DOTALL).strip()
    text_picks = []
    for opt in options:
        opt_clean = opt.strip()
        if opt_clean and re.search(r'(?<!\w)' + re.escape(opt_clean.lower()) + r'(?!\w)', clean_content.lower()):
            text_picks.append(opt)
    return text_picks, unmatched


def _remap_answer_to_option_with_llm(
    client,
    model_name: str,
    question_text: str,
    candidate_position: str,
    options: List[str],
    is_non_ru: bool = False,
) -> Optional[str]:
    """
    Второй сфокусированный LLM-проход: если модель вернула свободный ответ из Q&A вместо пункта списка,
    семантически сопоставляет сформулированную позицию кандидата с одним из нумерованных вариантов.
    """
    if not client or not model_name or not candidate_position or not options:
        return None
    numbered = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(options))
    if is_non_ru:
        prompt = f"""Map the candidate's stated position to ONE exact option index from the numbered list below.

Question: "{question_text}"
Candidate's position: "{candidate_position}"

Available options:
{numbered}

Respond strictly in valid JSON:
{{
  "selected_index": <int 0..{len(options) - 1} or null>,
  "selected_option": "<exact option text or null>"
}}"""
        sys_p = "You map a candidate's stated position to the single semantically matching option index. Output valid JSON only."
    else:
        prompt = f"""Сопоставь уже сформулированную позицию соискателя с ОДНИМ вариантом из нумерованного списка ниже.

Вопрос: "{question_text}"
Позиция соискателя: "{candidate_position}"

Доступные варианты:
{numbered}

Верни строго валидный JSON:
{{
  "selected_index": <целое число 0..{len(options) - 1} или null>,
  "selected_option": "<точный текст варианта или null>"
}}"""
        sys_p = "Ты сопоставляешь позицию соискателя с одним подходящим по смыслу индексом из списка. Отвечай строго валидным JSON."

    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": sys_p},
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            max_tokens=200,
            task_name="answer_screening_option",
        )
        msg = resp.choices[0].message
        matched, _, _ = _extract_option_from_llm_output(
            msg.content or "",
            getattr(msg, "reasoning_content", "") or "",
            options,
        )
        return matched
    except Exception:
        return None


def answer_screening_question(
    client,
    model_name,
    question_text: str = "",
    resume_text: str = "",
    qa_cfg: Any = None,
    options: Optional[List[str]] = None,
    input_type: str = "text",
    lang: Optional[str] = None,
    vacancy_title: Optional[str] = None,
    company_name: Optional[str] = None,
    question: Optional[str] = None,
    qa_answers: Any = None,
    **kwargs
):
    """
    100% нейросетевой (LLM-first) ответ на вопросы анкеты, опросников, радиокнопок и списков:
    - БЕЗ эвристик по ключевым словам и БЕЗ жёстких шорткатов.
    - В промпт передаются ВСЕ записи qa_answers.json + структурированное резюме из .docx.
    - Даже при выборе из двух кнопок ('Да'/'Нет') решение принимает строго нейросеть на основе Q&A и резюме.
    - При сбое или недоступности LLM не гадает и не жмёт 'Да'/первый вариант — возвращает "".
    - При появлении нового вопроса семантически сохраняет или объединяет факт в qa_answers.json.
    """
    if not question_text and question:
        question_text = question
    if qa_cfg is None and qa_answers is not None:
        qa_cfg = qa_answers
    question_text = str(question_text or "").strip()
    if not question_text:
        return ""

    if not client or not model_name:
        print(f"[LLM Screening] Клиент или модель недоступны для вопроса '{question_text[:50]}'. Пропускаем без эвристик.")
        return ""

    job_context_ru = ""
    job_context_en = ""
    if vacancy_title:
        job_context_ru += f"ВАКАНСИЯ: {vacancy_title}\n"
        job_context_en += f"VACANCY: {vacancy_title}\n"
    if company_name:
        job_context_ru += f"КОМПАНИЯ: {company_name}\n"
        job_context_en += f"COMPANY: {company_name}\n"

    cand = get_candidate_profile()

    if lang == "ru":
        is_non_ru = False
    elif lang == "en":
        is_non_ru = True
    else:
        has_ru_chars = len(re.findall(r'[а-яА-ЯёЁ]', question_text)) > 0
        has_en_chars = len(re.findall(r'[a-zA-Z]', question_text)) > 0
        is_non_ru = False if has_ru_chars else (True if has_en_chars else True)

    eff_lang = "en" if is_non_ru else "ru"
    dossier = build_candidate_knowledge_context(cand, lang=eff_lang, resume_text=resume_text)

    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()
    # Стабильный порядок всей базы Q&A (target_query=None, max_items=None) + общий префикс
    # dossier + qa_context в начале system-сообщения обеспечивают попадание в KV Prefix Cache
    # между всеми вопросами анкеты (включая чередование number / options / text / checkbox).
    qa_context = build_qa_knowledge_context(qa_cfg, lang=eff_lang, target_query=None, max_items=None)
    shared_knowledge_prefix = f"{dossier}\n\n{qa_context}"

    if input_type == "number":
        try:
            if is_non_ru:
                sys_prompt = f"""{shared_knowledge_prefix}

ROLE: You are a precise data extractor representing the candidate above.
INSTRUCTIONS (for HTML input type="number"):
1. Analyze the employer field/question against ALL entries in the Q&A KNOWLEDGE BASE and Structured Resume above (note the CURRENT DATE for calculating experience duration from resume date ranges).
2. Determine the exact numeric value (e.g., years of experience — compute from resume dates if not explicit in Q&A, or 0 if the candidate has no experience with that technology; salary digits, phone subscriber digits, age, rating).
3. Output ONLY plain numeric digits (e.g., 6, 3, 0, 2400, 200000, 36, 5551234567). No words, currency, punctuation, or thoughts."""
                num_prompt = f"""Employer question / form field requiring ONLY plain digits (HTML input type="number"):
"{question_text}"
{job_context_en}"""
            else:
                sys_prompt = f"""{shared_knowledge_prefix}

РОЛЬ: Ты точный экстрактор числовых данных, представляющий соискателя выше.
ИНСТРУКЦИЯ (для HTML input type="number"):
1. Проанализируй вопрос и сопоставь его со ВСЕЙ БАЗОЙ ПРОВЕРЕННЫХ ОТВЕТОВ (Q&A) и Структурированным резюме выше (учитывай СЕГОДНЯШНЮЮ ДАТУ для расчёта стажа по датам резюме).
2. Определи точное число (например: годы опыта по технологии — вычисли по датам резюме, если в Q&A нет цифры, либо 0, если опыта с этой технологией нет; сумма зарплаты, возраст, оценка 1-10, цифры телефона).
3. Выведи ТОЛЬКО цифры (например: 6, 3, 0, 200000 или 36). Без слов, валют, точек и рассуждений."""
                num_prompt = f"""Вопрос или поле анкеты, требующее строго ЧИСЛОВОЕ значение (HTML input type="number"):
"{question_text}"
{job_context_ru}"""

            resp = safe_chat_completion(
                client,
                model=model_name,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": num_prompt},
                ],
                temperature=0.0,
                max_tokens=40,
                task_name="answer_screening_numeric",
            )
            msg = resp.choices[0].message
            num_content = re.sub(r'<think>.*?</think>', '', (msg.content or ""), flags=re.DOTALL).strip()
            dig_m = re.search(r'\d+', num_content)
            if dig_m:
                ans_num = dig_m.group(0)
                log_question_to_queue(question_text, ans_num, source="llm_numeric_verified")
                return ans_num
        except Exception as e_num:
            print(f"Ошибка LLM вычисления числа для '{question_text[:40]}': {e_num}")
        return ""

    if options and len(options) > 0:
        try:
            numbered_options = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(options))
            if is_non_ru:
                cand_en_label = (cand.get("name_en") or cand.get("name") or "the candidate").strip()
                sys_prompt = f"""{shared_knowledge_prefix}

ROLE: You represent candidate {cand_en_label}. Select strictly one option index from the numbered list as valid JSON based on Q&A and resume.
INSTRUCTIONS:
1. Carefully scan ALL `[QA#...]` entries in the Q&A KNOWLEDGE BASE (especially MANDATORY CANDIDATE RULES) and the Structured Resume (using CURRENT DATE to calculate exact years from resume date ranges).
2. First list matched `[QA#N]` rules/facts in `matched_qa_rules`, set `covered_by_existing_qa` to `true` if the answer is already covered by existing Q&A entries or standard resume facts (so no new Q&A entry is needed), and list relevant resume dates/facts in `resume_facts_used`. Obey any candidate rule/refusal/restriction in Q&A strictly.
3. Even for simple binary options like 'Yes'/'No' or 'Да'/'Нет', deduce the truthful answer strictly from the Q&A base and resume (e.g. choose 'No' if Q&A states the candidate declines test tasks, AI interviews, or a channel, or lacks a skill/permit; choose 'Yes' if Q&A/resume confirms it).
4. CRITICAL: Do NOT copy free-form answer sentences from Q&A if they are not in the numbered options list. Map the candidate's Q&A/resume position to the SINGLE best matching option index by semantic meaning.
5. Output strictly valid JSON:
{{
  "matched_qa_rules": ["QA#N: brief rule/fact"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "relevant resume dates/facts or empty string",
  "selected_index": <int or null>,
  "selected_option": "<exact text of the chosen option or null>"
}}"""
                opt_prompt = f"""Employer question / form field: "{question_text}"
{job_context_en}Available options (choose strictly by index 0..{len(options) - 1}):
{numbered_options}"""
            else:
                cand_ru_label = (cand.get("name") or cand.get("name_en") or "кандидата").strip()
                sys_prompt = f"""{shared_knowledge_prefix}

РОЛЬ: Ты представляешь соискателя {cand_ru_label}. Выбирай строго один индекс и точный вариант из нумерованного списка в формате JSON на основе базы Q&A и резюме.
ИНСТРУКЦИЯ:
1. Внимательно просмотри ВСЕ пункты `[QA#...]` (особенно ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА СОИСКАТЕЛЯ) и Структурированное резюме (учитывай СЕГОДНЯШНЮЮ ДАТУ для расчёта стажа по датам резюме).
2. Сначала выпиши подходящие правила/факты в `matched_qa_rules`, поставь `covered_by_existing_qa: true`, если ответ уже покрыт существующей базой Q&A или фактами резюме (новая карточка Q&A не нужна), и выпиши факты/даты резюме в `resume_facts_used`. Строго соблюдай любые запреты и отказы соискателя из Q&A.
3. Даже если вариантов всего два («Да» / «Нет»), выведи решение строго из фактов базы Q&A и резюме (например: если в Q&A указано, что кандидат НЕ делает тестовые задания, НЕ проходит ИИ-интервью, НЕ использует канал/формат или не имеет опыта с технологией — выбирай «Нет» / отрицательный вариант; если технология/формат подтверждены — выбирай «Да» / подходящий вариант).
4. КРИТИЧЕСКИ ВАЖНО: НЕ копируй длинный свободный текст из базы Q&A! Сопоставь смысл позиции соискателя из Q&A с нумерованным списком и выбери ОДИН наиболее подходящий индекс (например, если в Q&A указан только удаленный формат, а вариант [2] — «Нет, рассматриваю только полностью удаленную работу», выбирай индекс 2). Верни null только если ни один вариант не подходит по фактам.
5. Ответь строго валидным JSON:
{{
  "matched_qa_rules": ["QA#N: суть правила/факта"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "даты и факты из резюме или пустая строка",
  "selected_index": <целое число или null>,
  "selected_option": "<точный текст выбранного варианта или null>"
}}"""
                opt_prompt = f"""Вопрос работодателя / поле анкеты: "{question_text}"
{job_context_ru}Доступные варианты ответа (выбирай строго по индексу 0..{len(options) - 1}):
{numbered_options}"""

            resp = safe_chat_completion(
                client,
                model=model_name,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": opt_prompt},
                ],
                temperature=0.0,
                max_tokens=450,
                task_name="answer_screening_option",
            )
            choice = resp.choices[0]
            content = choice.message.content or ""
            reasoning = getattr(choice.message, "reasoning_content", "") or ""
            opt_parsed = parse_general_json(content) or parse_general_json(reasoning)
            opt_covered_by_qa = isinstance(opt_parsed, dict) and (opt_parsed.get("covered_by_existing_qa") is True)
            matched_opt, picked, explicit_null = _extract_option_from_llm_output(content, reasoning, options)

            if not matched_opt and picked and not explicit_null:
                matched_opt = _remap_answer_to_option_with_llm(
                    client=client,
                    model_name=model_name,
                    question_text=question_text,
                    candidate_position=picked,
                    options=options,
                    is_non_ru=is_non_ru,
                )

            if matched_opt:
                log_question_to_queue(question_text, matched_opt, source="llm_semantic_option_pick")
                if not opt_covered_by_qa:
                    try:
                        auto_learn_and_save_qa_answer(
                            client,
                            model_name,
                            question_text,
                            matched_opt,
                            candidate_cfg=cand,
                            qa_cfg=qa_cfg,
                            chosen_option=matched_opt,
                        )
                    except Exception:
                        pass
                return matched_opt
            print(f"[LLM Option] Модель вернула ответ '{picked}', не найденный среди вариантов {options}. Пропускаем без гадания.")
        except Exception as e_opt:
            print(f"Ошибка семантического выбора опции через LLM: {e_opt}")
        return ""

    if is_non_ru:
        cand_en_label = (cand.get("name_en") or cand.get("name") or "the candidate").strip()
        sys_prompt = f"""{shared_knowledge_prefix}

ROLE: You represent candidate {cand_en_label}. Ground your answer strictly in Q&A rules and Structured Resume and output valid JSON only.
STEP-BY-STEP GROUNDING REQUIREMENTS (OUTPUT AS STRICT JSON):
1. `question_dimension`: Identify the EXACT aspect/value being asked (e.g., exact years/duration of experience with a specific tech, direct personal contact field, refusal of a channel/condition, salary expectation).
2. `matched_qa_rules` and `covered_by_existing_qa`: Scan ALL `[QA#...]` entries above (especially MANDATORY CANDIDATE RULES) and list every applicable entry (including refusals, directives, and contacts if a directive asks to provide contacts). Set `covered_by_existing_qa` to `true` if existing Q&A entries or resume facts already cover this question (no new Q&A card needed), otherwise `false`.
3. `resume_facts_used`: If the question asks about experience, duration, or a technology, extract exact dates/facts from the Structured Resume (calculating duration against CURRENT DATE) or note that the technology is absent from the resume.
4. `draft_check`: Verify BEFORE writing `answer`:
   - If a matched Q&A entry contains a policy/refusal or meta-instruction (e.g., "cannot use this channel, offer known contacts"), OBEY and EXECUTE it using real candidate contacts/data — NEVER agree contrary to Q&A and NEVER paste the meta-instruction text verbatim!
   - If asked about DURATION / HOW MANY YEARS / HOW LONG — the `answer` MUST explicitly state the duration (years/months from resume dates or Q&A) or honestly state there is no commercial experience (0 years) with that technology. NEVER answer a duration question with only a project count or copy an unrelated Q&A snippet!
   - If the field asks for direct personal info (full name, Telegram, email, phone, GitHub, portfolio, LinkedIn, citizenship, city, age, salary, notice period), put the EXACT verified value in `answer` without extra chatter.
5. `answer`: The final clean value or natural 1st-person answer (1-2 concise sentences for open questions), without markdown, bullet points, robotic cliches, long dashes ('—'), or a trailing period.

Output strictly valid JSON:
{{
  "question_dimension": "exact aspect asked",
  "matched_qa_rules": ["QA#N: brief rule/fact"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "resume dates/facts or empty string",
  "draft_check": "brief verification",
  "answer": "final clean text value for the field"
}}"""
        prompt = f"""Employer question or application form field:
"{question_text}"
{job_context_en}"""
    else:
        cand_ru_label = (cand.get("name") or cand.get("name_en") or "кандидата").strip()
        sys_prompt = f"""{shared_knowledge_prefix}

РОЛЬ: Ты представляешь соискателя {cand_ru_label}. Строго опирайся на правила Q&A и резюме. Отвечай только валидным JSON.
АЛГОРИТМ ПРОВЕРЕННОГО ОТВЕТА (ВЫПОЛНЯЙ ПО ШАГАМ В СТРОГОМ JSON):
1. `question_dimension`: Точно определи, ЧТО ИМЕННО спрашивает поле/вопрос (например: конкретный срок/годы опыта по технологии, анкетное поле ФИО/контакта, отношение к формату/каналу связи, зарплата).
2. `matched_qa_rules` и `covered_by_existing_qa`: Просмотри ВСЕ пункты `[QA#...]` выше (особенно ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА СОИСКАТЕЛЯ) и выпиши подходящие правила, запреты, директивы и факты (включая контакты, если правило требует предложить контакты). Поставь `covered_by_existing_qa: true`, если ответ уже покрыт существующей базой Q&A или стандартными фактами резюме (новая карточка в Q&A не нужна), иначе `false`.
3. `resume_facts_used`: Если спрашивают про опыт, стаж или технологию — выпиши точные факты и даты из резюме (вычисли срок относительно СЕГОДНЯШНЕЙ ДАТЫ) либо укажи, что технологии нет в резюме.
4. `draft_check`: Проверь себя ДО написания `answer`:
   - Если в `matched_qa_rules` есть запрет, отказ или мета-инструкция (например, «не могу связаться этим способом, предложи известные контакты соискателя из базы знаний») — СТРОГО выполни её, подставив реальные данные/контакты кандидата. НЕ соглашайся вопреки Q&A и НЕ копируй саму инструкцию дословно!
   - Если спрашивают СРОК / СКОЛЬКО ЛЕТ / КАК ДОЛГО — в `answer` ОБЯЗАТЕЛЬНО должен быть явный ответ о сроке (годы/месяцы по датам резюме или Q&A) либо честное указание, что коммерческого опыта с этой технологией нет (0 лет). ЗАПРЕЩЕНО отвечать на вопрос о сроке только количеством проектов или слепым копированием смежной записи Q&A!
   - Если это короткое анкетное поле (ФИО, Telegram, email, телефон, GitHub, сайт, LinkedIn, возраст, город, гражданство, зарплата, срок выхода) — укажи в `answer` точное проверенное значение из базы Q&A без лишней воды.
5. `answer`: Готовый текст для поля ввода — точное значение или естественный ответ разработчика от 1-го лица (1-2 емких предложения) без штампов нейросетей, без длинных тире («—» — ставь обычный дефис «-») и без точки в конце.

Ответь строго валидным JSON:
{{
  "question_dimension": "какой именно аспект/значение запрашивается",
  "matched_qa_rules": ["QA#N: суть правила/факта"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "даты и факты из резюме или пустая строка",
  "draft_check": "короткая проверка соблюдения правил и полноты ответа",
  "answer": "готовый текст ответа для поля ввода"
}}"""
        prompt = f"""Вопрос работодателя или поле анкеты отклика:
"{question_text}"
{job_context_ru}"""

    ans = ""
    covered_by_existing_qa = False
    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=750,
            task_name="answer_screening_question",
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = getattr(msg, "reasoning_content", "") or ""
        parsed = parse_general_json(content) or parse_general_json(reasoning)
        if isinstance(parsed, dict) and parsed.get("answer") is not None:
            ans = str(parsed.get("answer") or "").strip()
            covered_by_existing_qa = parsed.get("covered_by_existing_qa") is True
        else:
            if content:
                content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
                content = re.sub(r'<think>.*', '', content, flags=re.DOTALL).strip()
            if content:
                ans = content
            elif reasoning:
                clean_res = re.sub(r'<think>.*?</think>', '', reasoning, flags=re.DOTALL).strip()
                quotes = re.findall(r'["«]([^"»]+)["»]', clean_res)
                ans = quotes[-1] if quotes else ""
    except Exception as e_llm:
        print(f"Ошибка вызова LLM для вопроса '{question_text[:40]}': {e_llm}")
        return ""

    draft = clean_screening_answer(ans)
    if not draft:
        print(f"[LLM Screening] Пустой ответ от модели для '{question_text[:40]}'. Пропускаем без эвристических заглушек.")
        return ""

    final_ans = ask_user_or_refine_answer(client, model_name, question_text, draft, options=options, qa_cfg=qa_cfg)
    final_ans = clean_screening_answer(final_ans)
    if not final_ans:
        return ""

    if not covered_by_existing_qa:
        try:
            auto_learn_and_save_qa_answer(
                client,
                model_name,
                question_text,
                final_ans,
                candidate_cfg=cand,
                qa_cfg=qa_cfg,
            )
        except Exception:
            pass
    log_question_to_queue(question_text, final_ans, source="llm_semantic_generated")
    return final_ans


def pick_checkbox_options(client, model_name, question_text, options, resume_text="", qa_cfg=None, lang="ru"):
    """
    100% нейросетевой выбор одного или нескольких вариантов для чекбоксов (Checkbox):
    - Использует ВСЮ базу qa_answers.json и структурированное резюме.
    - БЕЗ эвристических фолбэков и без принудительного согласия на тестовые/интервью.
    - При сбое LLM возвращает [] вместо гадания.
    """
    if not options:
        return []
    if not client or not model_name:
        print(f"[LLM Checkboxes] Клиент или модель недоступны для '{question_text[:40]}'. Пропускаем.")
        return []

    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()

    cand = get_candidate_profile()
    is_non_ru = (lang == "en") or (len(re.findall(r'[а-яА-ЯёЁ]', question_text)) == 0 and len(re.findall(r'[a-zA-Z]', question_text)) > 0)
    eff_lang = "en" if is_non_ru else "ru"
    dossier = build_candidate_knowledge_context(cand, lang=eff_lang, resume_text=resume_text)
    qa_context = build_qa_knowledge_context(qa_cfg, lang=eff_lang, target_query=None, max_items=None)

    cand_ru_label = (cand.get("name") or cand.get("name_en") or "кандидата").strip()
    numbered_options = "\n".join(f"[{idx}] {opt}" for idx, opt in enumerate(options))
    cb_sys_prompt = f"""{dossier}

{qa_context}

РОЛЬ: Ты представляешь соискателя {cand_ru_label}. Возвращай строго JSON-объект с selected_indices и selected_options из нумерованного списка на основе полной базы Q&A и резюме.
ИНСТРУКЦИЯ ПО ВЫБОРУ ВАРИАНТОВ (ЧЕКБОКСЫ):
1. Проанализируй смысл вопроса и каждый предложенный вариант ответа.
2. Строго сверяйся со ВСЕЙ БАЗОЙ ПРОВЕРЕННЫХ ОТВЕТОВ (Q&A) и Структурированным резюме выше:
   - Если это выбор технологий/навыков -> отметь ТОЛЬКО те технологии из списка, которыми соискатель реально владеет согласно резюме и Q&A.
   - Если это вопрос о готовности/условиях (включая тестовые задания, ИИ-интервью, локацию, формат работы, документы, ТК РФ/ИП/B2B, релокацию) -> выбери варианты строго в соответствии с позицией в Q&A (включая отказ от тестовых заданий и ИИ-рекрутеров).
   - Если это техническая задача по коду/SQL -> выбери правильный вариант ответа.
   - Если это согласие на обработку персональных данных / условия отклика -> отметь согласие, если не противоречит условиям.
3. НЕ копируй длинный текст ответа из Q&A вместо вариантов из списка! Сопоставь смысл позиции соискателя с индексами из нумерованного списка.
4. Выведи СТРОГО валидный JSON-объект:
{{
  "selected_indices": [0],
  "selected_options": ["точный текст выбранного варианта"]
}}"""
    prompt = f"""В анкете работодателя задан вопрос с вариантами выбора (чекбоксы).

Вопрос:
"{question_text}"

Варианты ответов (выбирай строго по индексам 0..{len(options) - 1}):
{numbered_options}"""

    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": cb_sys_prompt},
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            max_tokens=300,
            task_name="pick_checkbox_options",
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = getattr(msg, "reasoning_content", "") or ""

        valid_picks, unmatched_items = _extract_multi_options_from_llm_output(content, reasoning, options)
        if not valid_picks and unmatched_items:
            for item in unmatched_items:
                remapped = _remap_answer_to_option_with_llm(
                    client=client,
                    model_name=model_name,
                    question_text=question_text,
                    candidate_position=item,
                    options=options,
                    is_non_ru=is_non_ru,
                )
                if remapped and remapped not in valid_picks:
                    valid_picks.append(remapped)

        if valid_picks:
            log_question_to_queue(question_text, ", ".join(valid_picks), source="llm_checkboxes_verified")
            return valid_picks
    except Exception as e_cb:
        print(f"Ошибка выбора чекбоксов через LLM: {e_cb}")

    return []

def is_answer_problematic(answer_text: str, question_text: str = "") -> tuple:
    """
    Быстрая локальная проверка качества ответа на дефекты:
    - Английский CoT / служебные фразы
    - Шаблонный ответ о резюме в технических вопросах/задачах
    - Обрыв на полуслове
    - Слишком короткий или пустой
    """
    if not answer_text or len(str(answer_text).strip()) < 2:
        return True, "Ответ пустой или слишком короткий"
    
    s = str(answer_text).strip()

    if question_text and is_technical_question(question_text):
        resume_markers = [
            "коммерческой разработки", "техническом интервью",
            "более 5 лет", "более 4 лет", "более 6 лет",
            "детали на интервью", "мое резюме", "подробнее обсудить на"
        ]
        if any(rm in s.lower() for rm in resume_markers):
            return True, "Шаблонный ответ о резюме/опыте вместо решения технической задачи"
    
    q_lower = (question_text or "").lower()
    ans_lower = s.lower()

    is_arch_or_case = any(k in q_lower for k in [
        "проектирован", "архитектур", "пример", "реализовал", "спроектировал",
        "кейсы", "highload", "микросервис", "паттерн", "рефакторинг"
    ])
    if is_arch_or_case:
        if any(bad in ans_lower for bad in [
            "готов выйти", "в течение 1-2 недель", "недел", "дней на передачу",
            "зарплат"
        ]):
            return True, "Ответ про срок выхода/зарплату дан на вопрос об опыте/архитектуре"

    if any(k in q_lower for k in ["зарплат", "доход", "вилка", "компенсац", "salary", "compensation"]):
        if not any(k in ans_lower for k in ["000", "руб", "usd", "$", "eur", "евро", "net", "gross", "договор"]):
            return True, "Ответ на вопрос о зарплате не содержит суммы или валюты"

    if any(k in q_lower for k in ["когда готовы приступить", "срок выхода", "start date", "notice period", "how soon"]):
        if any(bad in ans_lower for bad in ["http://", "https://", "github.com"]):
            return True, "Ответ не содержит срока выхода на работу"

    cot_markers = [
        r'\bneed\b', r'\bconfident\b', r'\bsentences\b', r'\bperiod at end\b',
        r'\bcould say\b', r'\bcould be\b', r'\brussian\b', r'\bavoid\b',
        r'\bhyphen\b', r'\bfinal dot\b', r'\banswer as candidate\b', r'\bhere is\b'
    ]
    for m in cot_markers:
        if re.search(m, s, re.IGNORECASE):
            return True, f"Обнаружен служебный маркер мыслей CoT: '{m}'"

    is_link_or_contact = any(k in s.lower() for k in ["http://", "https://", "t.me", "@", "tg:", "+", "github.com", ".ru", ".com"])
    if not re.search(r'[А-Яа-я]', s) and not s.isdigit() and len(s) > 10 and not is_link_or_contact:
        return True, "Ответ на английском языке вместо русского"

    cut_endings = [
        r'\s+(и|а|но|что|чтобы|для|в|на|с|со|до|к|по|от|из|или|ли|как)\s*$',
        r'[,;:\-]\s*$',
        r'["«][^"»]*$'
    ]
    for pat in cut_endings:
        if re.search(pat, s, re.IGNORECASE):
            return True, "Ответ оборван на полуслове или знаке препинания"

    return False, ""

def fix_single_questionnaire_answer(client, model_name, question_text, current_answer, resume_text="", qa_cfg=None):
    """
    Целевое исправление одного конкретного дефектного ответа анкеты через LLM:
    - Использует ПОЛНУЮ базу проверенных ответов (qa_answers.json) и структурированное резюме.
    """
    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()
    qa_context = build_qa_knowledge_context(qa_cfg, lang="ru", target_query=question_text, max_items=None)
    cand = get_candidate_profile()
    dossier = build_candidate_knowledge_context(cand, lang="ru", resume_text=resume_text)

    cand_ru_label = (cand.get("name") or cand.get("name_en") or "кандидата").strip()
    cand_role_label = (cand.get("title") or "").strip()
    cand_desc = f"{cand_ru_label} ({cand_role_label})" if cand_role_label else cand_ru_label
    prompt = f"""Ты представляешь соискателя {cand_desc}.
Работодатель задал вопрос в анкете: "{question_text}"

{dossier}

{qa_context}

Предыдущий черновик был некорректен: "{current_answer}"

ИНСТРУКЦИЯ:
1. Сверь вопрос со ВСЕЙ базой проверенных ответов (Q&A) и Структурированным резюме.
2. Сформулируй точный, краткий (1-2 предложения) и уверенный ответ на русском языке строго по существу (для технических вопросов - точное решение; для вопросов о кандидате - факт из Q&A/резюме без выдумок).
3. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО:
   - Писать служебные инструкции или фразы на английском языке ('Need answer...', 'Could say:').
   - Использовать штампы нейросетей, длинные тире («—») и ставить точку в самом конце.
Выведи ТОЛЬКО готовый текст ответа:"""
    sys_prompt = "Отвечай строго на русском языке точно и естественно на основе полной базы Q&A и резюме, без штампов нейросетей и без точки в конце."

    try:
        resp = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=400,
            task_name="answer_screening_fix"
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip()
        reasoning = getattr(msg, "reasoning_content", "") or ""

        if content:
            content = re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
            content = re.sub(r'<think>.*', '', content, flags=re.DOTALL).strip()

        if content:
            ans = content
        else:
            clean_res = re.sub(r'<think>.*?</think>', '', reasoning, flags=re.DOTALL).strip()
            ru_quotes = re.findall(r'["«]([А-Яа-я0-9\s\-\.,:!?]+)["»]', clean_res)
            ans = ru_quotes[-1] if ru_quotes else ""

        clean_ans = clean_screening_answer(ans)
        return clean_ans if clean_ans else clean_screening_answer(current_answer)
    except Exception as e:
        print(f"Ошибка целевого исправления ответа: {e}")
        return clean_screening_answer(current_answer)

def check_answer_semantic_relevance(client, model_name, question_text: str, answer_text: str) -> bool:
    """
    Быстрая семантическая верификация через локальную LLM (Qwen3.5-9B):
    Отвечает ли сформированный ответ по существу на вопрос работодателя?
    """
    if not client or not model_name:
        return True

    q_str = str(question_text).strip()
    a_str = str(answer_text).strip()
    if len(q_str) < 10 or len(a_str) < 3:
        return True

    prompt = f"""Вопрос работодателя: "{q_str}"
Ответ соискателя: "{a_str}"

Отвечает ли ответ по существу на вопрос работодателя?
(Например, если вопрос про опыт, проектирование или архитектуру, а ответ про дату выхода или зарплату — это НЕ отвечает).
Ответь строго одним словом: ДА или НЕТ."""

    try:
        resp = safe_chat_completion(client,
            model=model_name,
            task_name="answer_screening_relevance",
            messages=[
                {"role": "system", "content": "Ты экспертный рекрутер-валидатор. Отвечай строго одним словом: ДА или НЕТ."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.0,
            max_tokens=20
        )
        msg = resp.choices[0].message
        content = (msg.content or "").strip().upper()
        if "НЕТ" in content or "NO" in content:
            return False
        return True
    except Exception:
        return True

def validate_questionnaire_answers(client, model_name, qa_list, resume_text="", qa_cfg=None):
    """
    Интеллектуальная проверка всех заполненных полей анкеты:
    - Локально анализирует каждый ответ на дефекты (английские CoT, обрывы, пустоту, смешение тем)
    - Проводит семантический аудит релевантности через нейросеть
    - Чистые корректные ответы одобряет мгновенно
    - Дефектные ответы исправляет точечными запросами к LLM на основе базы проверенных знаний (qa_answers.json) и резюме
    Возвращает словарь: {idx: corrected_answer}
    """
    if not qa_list:
        return {}

    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()

    corrections = {}
    for item in qa_list:
        idx = item.get("id", 0)
        q_text = item.get("question", "")
        cur_ans = item.get("current_answer", "")

        is_prob, reason = is_answer_problematic(cur_ans, question_text=q_text)

        if not is_prob and client and model_name and len(cur_ans) > 5 and len(q_text) > 12:
            is_rel = check_answer_semantic_relevance(client, model_name, q_text, cur_ans)
            if not is_rel:
                is_prob = True
                reason = "Семантический аудит: ответ не соответствует теме вопроса (off-topic)"

        if is_prob:
            print(f"  Найден дефект в поле '{q_text[:40]}...': {reason}")
            print(f"     Было:  '{cur_ans}'")
            if client and model_name:
                print(f"     Исправляем через нейросеть с опорой на полную базу qa_answers.json и резюме...")
                fixed = fix_single_questionnaire_answer(client, model_name, q_text, cur_ans, resume_text, qa_cfg=qa_cfg)
                if fixed and fixed != cur_ans:
                    corrections[idx] = fixed
                    print(f"     Стало: '{fixed}' ")
                else:
                    cleaned = clean_screening_answer(cur_ans)
                    if cleaned != cur_ans:
                        corrections[idx] = cleaned
                        print(f"     Очищено: '{cleaned}' ")
            else:
                cleaned = clean_screening_answer(cur_ans)
                if cleaned != cur_ans:
                    corrections[idx] = cleaned
        else:
            print(f"  • Вопрос: '{q_text[:40]}...' -> Ответ корректен ")

    return corrections

_GENERIC_VACANCY_TITLES = {
    "вакансия",
    "vacancy",
    "unknown",
    "не указано",
    "не указана",
    "без названия",
    "untitled",
    "n/a",
    "none",
    "job",
    "position",
    "позиция",
    "post",
    "application form",
    "форма отклика",
}


def _normalize_vacancy_title_for_letter(vacancy_title: str) -> str:
    """Нормализует название вакансии для естественной вставки в сопроводительное письмо."""
    raw = str(vacancy_title or "").strip()
    if not raw:
        return ""
    raw = raw.replace("—", "-").replace("–", "-")
    raw = re.sub(r"\s+", " ", raw).strip()
    raw = re.sub(r"^(?:вакансия|позиция|vacancy|position|role)\s*[:\-]?\s+", "", raw, flags=re.I).strip()
    raw = raw.strip(" \"'«»„“:;.,-")
    if not raw or len(raw) < 2 or raw.lower() in _GENERIC_VACANCY_TITLES:
        return ""
    if len(raw) > 140:
        clipped = raw[:140].rsplit(" ", 1)[0].strip(" \"'«»„“:;.,-")
        raw = clipped if len(clipped) >= 10 else raw[:140].strip()
    return raw


def _norm_text_for_vacancy_match(text: str) -> str:
    s = str(text or "").lower().replace("ё", "е")
    s = re.sub(r"[^0-9a-zа-я+#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _cover_letter_mentions_vacancy(cover_letter: str, clean_title: str) -> bool:
    """Проверяет, упоминается ли уже название вакансии в теле письма (до подписи)."""
    if not cover_letter or not clean_title:
        return False
    body_for_check = re.split(
        r"(?i)\b(?:best\s+regards|kind\s+regards|regards|с\s+уважением)\b",
        cover_letter,
        maxsplit=1,
    )[0]
    norm_body = _norm_text_for_vacancy_match(body_for_check)
    norm_title = _norm_text_for_vacancy_match(clean_title)
    if not norm_body or not norm_title:
        return False
    padded_body = f" {norm_body}"
    if f" {norm_title}" in padded_body:
        return True
    core_title = re.sub(r"\s*[\(\[\|].*$", "", clean_title).strip(" -:;.,")
    if core_title and core_title != clean_title:
        norm_core = _norm_text_for_vacancy_match(core_title)
        if norm_core and (len(norm_core.split()) >= 2 or len(norm_core) >= 8):
            if f" {norm_core}" in padded_body:
                return True
    return False


def ensure_vacancy_in_cover_letter(
    cover_letter: str,
    vacancy_title: str = "",
    lang: Optional[str] = None,
) -> str:
    """
    Гарантирует, что сопроводительное письмо явно содержит название вакансии,
    на которую идёт отклик. Если название уже есть в тексте или не задано — возвращает текст без изменений.
    """
    text = str(cover_letter or "").strip()
    if not text:
        return ""
    clean_title = _normalize_vacancy_title_for_letter(vacancy_title)
    if not clean_title:
        return text
    if _cover_letter_mentions_vacancy(text, clean_title):
        return text

    cyr_cnt = len(re.findall(r"[а-яА-ЯёЁ]", text))
    lat_cnt = len(re.findall(r"[a-zA-Z]", text))
    norm_lang = str(lang or "").strip().lower()
    if cyr_cnt >= 10:
        eff_lang = "ru"
    elif lat_cnt >= 20 and cyr_cnt == 0:
        eff_lang = "en"
    elif norm_lang in ("ru", "en"):
        eff_lang = norm_lang
    else:
        eff_lang = _detect_fallback_language(text)

    if eff_lang == "en":
        if re.search(r"\b(?:position|role)\s*$", clean_title, re.I):
            vacancy_line = f"Applying for the {clean_title}."
        else:
            vacancy_line = f"Applying for the {clean_title} position."
    else:
        vacancy_line = f"Откликаюсь на вакансию «{clean_title}»."

    lines = text.split("\n")
    first_line = lines[0].strip()
    standalone_greeting_re = re.compile(
        r"^(?:добрый\s+(?:день|вечер|утро)|доброе\s+утро|здравствуйте|привет(?:ствую)?|коллеги|"
        r"hello|hi(?:\s+there)?|hey(?:\s+there)?|good\s+(?:day|morning|afternoon|evening)|"
        r"dear\s+[^.!?\n]{1,40})[!.,:]?$",
        re.I,
    )
    if standalone_greeting_re.match(first_line):
        rest_lines = lines[1:]
        if rest_lines:
            return "\n".join([first_line, vacancy_line] + rest_lines)
        return f"{first_line}\n{vacancy_line}"

    inline_greeting_re = re.compile(
        r"^((?:добрый\s+(?:день|вечер|утро)|доброе\s+утро|здравствуйте|привет(?:ствую)?|"
        r"hello|hi(?:\s+there)?|hey(?:\s+there)?|good\s+(?:day|morning|afternoon|evening)|"
        r"dear\s+(?:hiring\s+team|team|recruiter|hr|sir/madam))[!.,:])\s+(.+)$",
        re.I,
    )
    m_inline = inline_greeting_re.match(first_line)
    if m_inline:
        greet_part = m_inline.group(1).strip()
        tail_part = m_inline.group(2).strip()
        if greet_part.endswith(",") and tail_part and tail_part[0].islower():
            tail_part = tail_part[0].upper() + tail_part[1:]
        new_lines = [greet_part, vacancy_line, tail_part] + lines[1:]
        return "\n".join(new_lines)

    return f"{vacancy_line}\n{text}"


def format_custom_cover_letter(body_text: str, lang: str = "ru", vacancy_title: str = "") -> str:
    """
    Форматирует сопроводительное письмо, делая его максимально естественным и живым:
    - Убирает длинные тире («—» заменяется на дефис или убирается).
    - Убирает навязчивые точки в конце предложений перед ссылками.
    - Очищает от лишних клише и дублей контактов.
    - Гарантирует упоминание названия вакансии (если передан vacancy_title).
    - Добавляет актуальные контакты соискателя строго из config.json['candidate'] (без хардкода).
    """
    if not body_text:
        body_text = ""
        
    cleaned = body_text.replace("—", "-").replace("–", "-")

    cleaned = re.sub(r'https?://\S+', '', cleaned)
    cleaned = re.sub(r'(?im)^\s*(telegram|email|резюме|resume|контакты|contacts|tg|mail):\s*', '', cleaned)
    cleaned = re.sub(r'[\w\.-]+@[\w\.-]+', '', cleaned)
    cleaned = re.sub(r'@[\w_]+', '', cleaned)

    cleaned = re.sub(r'(?i)\s*\b(?:откликаюсь|наш[её]л(?:\s+вакансию)?|увидел(?:\s+вакансию)?|переш[её]л|applying|found(?:\s+the\s+role)?)\s+(?:с\s+сайта|на\s+сайте|через\s+сайт|через|из\s+(?:канала|чата|группы)|в\s+(?:канале|чате)|via|from|on)\s+(?:hirify(?:\.me)?|getmatch(?:\.ru)?|habr(?:\s+career)?|хабр(?:\s+карьер[аыуе])?|hh\.ru|headhunter|linkedin|telegram)\b', lambda m: m.group(0).split()[0], cleaned)
    cleaned = re.sub(r'(?i)\s*\b(?:с\s+сайта|на\s+сайте|через\s+сайт|via)\s+(?:hirify(?:\.me)?|getmatch(?:\.ru)?|habr(?:\s+career)?|хабр(?:\s+карьер[аыуе])?|hh\.ru|headhunter|linkedin)\b', '', cleaned)
    cleaned = re.sub(r'\s{2,}', ' ', cleaned)

    lines = [l.strip() for l in cleaned.split("\n") if l.strip()]
    cleaned_body = " ".join(lines)

    cleaned_body = re.sub(r'[\.:;\s]+$', '', cleaned_body).strip()

    is_en = (lang == "en")
    cand = get_candidate_profile() or {}

    cand_portfolio = _clean_cand_val(cand, "cv_url", "portfolio")
    if cand_portfolio:
        resume_link = cand_portfolio
    else:
        resume_link = ""

    cand_tg = _clean_cand_val(cand, "telegram")
    if cand_tg:
        if cand_tg.startswith("http"):
            tg_link = cand_tg
        else:
            tg_link = f"https://t.me/{cand_tg.lstrip('@')}"
    else:
        tg_link = ""

    eff_email = _clean_cand_val(cand, "email")

    if is_en:
        if not re.match(r'^(hello|hi|good day|dear)\b', cleaned_body, re.I) or len(cleaned_body) <= 15:
            greeting = "Hello!"
        else:
            greeting = ""

        contact_lines = []
        if resume_link:
            contact_lines.append(f"Resume: {resume_link}")
        if tg_link:
            contact_lines.append(f"Telegram: {tg_link}")
        if eff_email:
            contact_lines.append(f"Email: {eff_email}")
        contacts = "\n".join(contact_lines)
    else:
        if not re.match(r'^(добрый день|привет|здравствуйте)\b', cleaned_body, re.I) or len(cleaned_body) <= 15:
            greeting = "Добрый день!"
        else:
            greeting = ""

        contact_lines = []
        if resume_link:
            contact_lines.append(f"Резюме: {resume_link}")
        if tg_link:
            contact_lines.append(f"Telegram: {tg_link}")
        if eff_email:
            contact_lines.append(f"Email: {eff_email}")
        contacts = "\n".join(contact_lines)

    parts = []
    if greeting:
        parts.append(greeting)
    if cleaned_body and len(cleaned_body) > 15:
        parts.append(cleaned_body)
    if contacts:
        parts.append(contacts)

    formatted = "\n".join(parts)
    if vacancy_title:
        formatted = ensure_vacancy_in_cover_letter(formatted, vacancy_title=vacancy_title, lang=lang)
    return formatted

def _detect_fallback_language(text: str) -> str:
    """Определяет базовый язык текста по соотношению кириллицы и латиницы."""
    cyrillic_cnt = len(re.findall(r'[а-яА-ЯёЁ]', text or ""))
    latin_cnt = len(re.findall(r'[a-zA-Z]', text or ""))
    total_letters = cyrillic_cnt + latin_cnt
    return "ru" if (total_letters > 0 and (cyrillic_cnt / total_letters) >= 0.15) else "en"


def _resolve_effective_language(raw_lang: str, text_to_check: str, fallback_lang: str) -> str:
    """Уточняет язык вакансии (ru / en) по алфавиту текста и ответу LLM."""
    cyr_letters = len(re.findall(r'[а-яА-ЯёЁ]', text_to_check or ""))
    lat_letters = len(re.findall(r'[a-zA-Z]', text_to_check or ""))
    if lat_letters > 60 and cyr_letters < 15:
        return "en"
    if cyr_letters >= 25:
        return "ru"
    norm = str(raw_lang or "").lower().strip()
    if norm in ("ru", "russian", "rus"):
        return "ru"
    if norm in ("en", "english", "eng"):
        return "en"
    return fallback_lang


def _extract_llm_usage_stats(response, model_name: str, elapsed: float) -> dict:
    usage = getattr(response, "usage", None)
    prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
    completion_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
    tok_per_sec = round(completion_tokens / elapsed, 1) if elapsed > 0 and completion_tokens > 0 else 0
    return {
        "model": model_name,
        "time_sec": round(elapsed, 2),
        "speed_tok_s": tok_per_sec,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def _merge_llm_stats(first: Optional[dict], second: Optional[dict], model_name: str) -> dict:
    a = first if isinstance(first, dict) else {}
    b = second if isinstance(second, dict) else {}
    total_time = round(float(a.get("time_sec", 0) or 0) + float(b.get("time_sec", 0) or 0), 2)
    prompt_tokens = int(a.get("prompt_tokens", 0) or 0) + int(b.get("prompt_tokens", 0) or 0)
    completion_tokens = int(a.get("completion_tokens", 0) or 0) + int(b.get("completion_tokens", 0) or 0)
    tok_per_sec = round(completion_tokens / total_time, 1) if total_time > 0 and completion_tokens > 0 else 0
    return {
        "model": b.get("model") or a.get("model") or model_name,
        "time_sec": total_time,
        "speed_tok_s": tok_per_sec,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def _build_cover_letter_rules_block(is_international: bool = False, vacancy_title: str = "") -> str:
    tone = get_cover_letter_tone()
    tone_instruction = (
        f"\n  * ТОН И АКЦЕНТЫ ПИСЬМА (настройка соискателя): {tone}"
        if tone
        else ""
    )
    clean_title = _normalize_vacancy_title_for_letter(vacancy_title)
    if clean_title:
        vacancy_title_rule = (
            f"    0. ОБЯЗАТЕЛЬНО укажи в письме точное название вакансии, на которую идёт отклик "
            f"(«{clean_title}»), например в начале обращения («Откликаюсь на вакансию «{clean_title}»...» / "
            f"«Applying for the {clean_title} position...»), чтобы рекрутер сразу понимал, о какой позиции речь.\n"
        )
    else:
        vacancy_title_rule = (
            "    0. ОБЯЗАТЕЛЬНО явно укажи в письме название вакансии/позиции, на которую идёт отклик, "
            "чтобы рекрутер сразу понимал, о какой позиции речь.\n"
        )
    tpl_ru = get_cover_letter_template("ru")
    tpl_en = get_cover_letter_template("en")
    tpl_parts = []
    if tpl_en and is_international:
        tpl_parts.append(f'EN-шаблон:\n"""\n{tpl_en}\n"""')
    if tpl_ru:
        tpl_parts.append(f'RU-шаблон:\n"""\n{tpl_ru}\n"""')
    if tpl_en and not is_international:
        tpl_parts.append(f'EN-шаблон:\n"""\n{tpl_en}\n"""')
    template_instruction = (
        "\n  * БАЗОВЫЙ ШАБЛОН ПИСЬМА СОИСКАТЕЛЯ (обязательная основа):\n"
        + "\n".join(tpl_parts)
        + "\n    Формируй cover_letter НА ОСНОВЕ подходящего по языку шаблона (сохраняя подачу, структуру и ключевые смыслы) и точечно адаптируй под вакансию."
        if tpl_parts
        else ""
    )
    return f"""ИНСТРУКЦИИ ДЛЯ ПОЛЕЙ "language" И "cover_letter":
- "language": определи язык вакансии. Строго "ru", если вакансия написана на русском языке. Строго "en", если на английском или любом другом иностранном языке.
- "cover_letter": если fit_score >= 7, напиши 1-2 коротких живых предложения от 1-го лица на языке вакансии (ru или en) по сути опыта под главные требования вакансии.{tone_instruction}{template_instruction}
  * ПРАВИЛА СТИЛЯ ДЛЯ cover_letter:
{vacancy_title_rule}    1. Пиши живо и естественно — как живой разработчик пишет тимлиду или рекрутеру.
    2. ЗАПРЕЩЕНЫ нейросетевые штампы («с интересом ознакомился», «хочу предложить свою кандидатуру», «мои навыки идеально подходят», "I am excited to apply", "I was thrilled").
    3. ЗАПРЕЩЕНЫ длинные тире «—» (используй дефис «-» или строй фразы без него).
    4. Не ставь точки в конце предложений перед ссылками.
    5. МАКСИМАЛЬНО ЛАКОНИЧНО: 1-2 коротких предложения по существу.
    6. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать страну или город текущего проживания в сопроводительном письме!
    7. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать сайт, площадку или канал, где найдена вакансия (Hirify, Telegram, LinkedIn, Хабр, GetMatch, hh.ru и т.д.).
    (Контакты и ссылки добавятся автоматически, напиши только суть обращения).
  * Если fit_score < 7, оставь "cover_letter": ""."""


def _finalize_cover_letter_for_result(
    cl_raw: str,
    vac_lang: str,
    fit_score: int,
    vacancy_title: str,
    company_name: str,
    resume_digest: str,
) -> str:
    if fit_score < 7:
        return ""
    cleaned = str(cl_raw or "").strip()
    if vac_lang == "en" and re.search(r'[а-яА-ЯёЁ]', cleaned):
        role_hint = str(vacancy_title or "this").strip()
        comp_hint = str(company_name or "your company").strip()
        cleaned = f"I have relevant commercial engineering experience matching the core requirements for the {role_hint} role at {comp_hint}."
    return format_custom_cover_letter(cleaned, lang=vac_lang, vacancy_title=vacancy_title)


def classify_vacancy_market(client, model_name, vacancy_title, company_name, vacancy_text) -> dict:
    """
    Шаг 1 (Подход А): компактная семантическая классификация рынка/юрисдикции вакансии через LLM
    без резюме и базы Q&A:
    - "rf_domestic": российская компания и работа в РФ / удалёнка по РФ (виза и разрешение на работу за рубежом не нужны).
    - "international_or_relocation": зарубежная компания ИЛИ русскоязычная команда/офис за пределами РФ (нужна релокация, виза или международный B2B/EOR).
    """
    raw_text = f"{vacancy_title or ''} {vacancy_text or ''}".strip()
    fallback_lang = _detect_fallback_language(raw_text)

    if len(raw_text) < 20:
        return {
            "is_error": True,
            "market_scope": None,
            "language": fallback_lang,
            "reason": "Слишком короткий текст для анализа вакансии",
            "llm_stats": {"model": model_name, "time_sec": 0.01, "speed_tok_s": 0, "tokens": 0},
        }

    cls_system = """Ты классификатор рынка найма вакансий. Отвечай строго валидным JSON.
Определи юрисдикцию (рынок найма) и язык вакансии строго по смыслу текста.

ПРАВИЛА КЛАССИФИКАЦИИ "market_scope":
1. "rf_domestic":
   - Российская компания / проект, нанимающий в России (работа в РФ, удалёнка по РФ, оформление по ТК РФ / ИП РФ / ГПХ, зарплата в рублях, российский рынок).
   - Гражданину РФ не требуется зарубежная виза, разрешение на работу в другой стране или международная релокация.
   - ВАЖНО: офисный или гибридный формат внутри РФ для российской компании — это ВСЁ РАВНО "rf_domestic" (формат работы офис/удалёнка здесь не проверяется).
2. "international_or_relocation":
   - Любая зарубежная компания (включая Global Remote / B2B / EOR / Contractor в иностранную компанию, ЕС, США, Великобританию, Азию, ОАЭ и т.д.).
   - ЛИБО русскоязычная компания/команда, находящаяся за пределами РФ или предлагающая/требующая релокацию/оформление в другой стране (Кипр, Сербия, Черногория, Грузия, Армения, Казахстан, ОАЭ, ЕС, США и т.д.), даже если текст написан на русском языке.

ВЕРНИ ТОЛЬКО JSON:
{
  "market_scope": "<rf_domestic | international_or_relocation>",
  "language": "<ru | en>",
  "reason": "<1 короткое предложение на русском>"
}"""

    prompt = f"""ВАКАНСИЯ:
Должность: {vacancy_title}
Компания: {company_name}
Фрагмент описания:
{str(vacancy_text or "")[:1400]}"""

    try:
        parsed, llm_stats = llm_json_call_with_recovery(
            client,
            model_name,
            [
                {"role": "system", "content": cls_system},
                {"role": "user", "content": prompt},
            ],
            parse_general_json,
            temperature=0.05,
            max_tokens=300,
            task_name="vacancy_market_classification",
            context_label=f"Классификация рынка вакансии '{vacancy_title}'",
            required_fields=("market_scope",),
        )
        if not isinstance(parsed, dict):
            return {
                "is_error": True,
                "market_scope": None,
                "language": fallback_lang,
                "reason": "Нейросеть не вернула валидный JSON при классификации рынка вакансии",
                "llm_stats": llm_stats,
            }

        raw_scope = str(parsed.get("market_scope") or "").strip().lower()
        if raw_scope in ("rf_domestic", "rf", "russia", "domestic"):
            market_scope = "rf_domestic"
        elif raw_scope in ("international_or_relocation", "international", "foreign", "abroad", "relocation"):
            market_scope = "international_or_relocation"
        else:
            return {
                "is_error": True,
                "market_scope": None,
                "language": fallback_lang,
                "reason": f"Неизвестное значение market_scope от LLM: {raw_scope!r}",
                "llm_stats": llm_stats,
            }

        eff_lang = _resolve_effective_language(parsed.get("language", ""), raw_text, fallback_lang)
        return {
            "is_error": False,
            "market_scope": market_scope,
            "language": eff_lang,
            "reason": str(parsed.get("reason") or "").strip(),
            "llm_stats": llm_stats,
        }
    except Exception as e:
        print(f"[LLM Error in classify_vacancy_market] Сбой классификации рынка: {e}")
        _report_llm_incident(f"Сбой инференса при классификации рынка вакансии '{vacancy_title}': {str(e)[:200]}")
        return {
            "is_error": True,
            "market_scope": None,
            "language": fallback_lang,
            "reason": f"Сбой вызова нейросети при классификации рынка: {str(e)[:120]}",
            "llm_stats": {"model": model_name, "time_sec": 0, "speed_tok_s": 0, "prompt_tokens": 0, "completion_tokens": 0},
        }


def _score_rf_domestic_vacancy(
    client,
    model_name: str,
    vacancy_title: str,
    company_name: str,
    vacancy_text: str,
    resume_text: str,
    vac_lang: str,
    market_info: dict,
) -> dict:
    """Шаг 2A (Подход А): валидация российской вакансии по готовому РФ-промпту; график, явно указанный в тексте вакансии, отбраковывается LLM по предпочтениям кандидата."""
    raw_text = f"{vacancy_title or ''} {vacancy_text or ''}".strip()
    eff_resume = get_structured_resume_context(lang=vac_lang, resume_text=resume_text)
    qa_context = get_qa_scoring_digest(client, model_name, qa_cfg=load_qa_answers(), lang="ru")
    validation_rules = get_vacancy_validation_prompt("ru")
    cand = get_candidate_profile()
    cand_name = str(cand.get("name") or cand.get("name_en") or "Соискатель").strip()
    cand_title = str(cand.get("title") or "").strip()
    # Держим статический блок правил cover_letter без названия конкретной вакансии
    # в префиксе (для попадания в KV Prefix Cache), а точное название передаём в блоке ВАКАНСИЯ.
    cover_rules = _build_cover_letter_rules_block(is_international=False, vacancy_title="")
    clean_title = _normalize_vacancy_title_for_letter(vacancy_title)
    title_reminder = (
        f"\nДля поля cover_letter обязательно укажи точное название этой вакансии («{clean_title}»)."
        if clean_title
        else ""
    )
    only_remote = bool(_load_config_cached().get("only_remote", False))
    format_pref = (
        "кандидат рассматривает ТОЛЬКО удалённый формат работы (Full Remote)"
        if only_remote
        else "кандидат готов рассмотреть любой формат работы"
    )

    rf_system = f"""Ты экспертный технический рекрутер по рынку РФ. Всегда возвращай валидный JSON строго по структуре. Оценивай вакансии строго логически по стеку, роли и грейду из резюме; график работы проверяй только по явно указанному в тексте вакансии.

Проведи строгую логическую оценку соответствия российской вакансии профилю соискателя и составь короткое сопроводительное письмо.

ПРОФИЛЬ СОИСКАТЕЛЯ:
- {cand_name}{f' — {cand_title}' if cand_title else ''}

СТРУКТУРИРОВАННОЕ РЕЗЮМЕ СОИСКАТЕЛЯ:
{eff_resume}

{qa_context}

{validation_rules}

{cover_rules}

ГРАФИК И ФОРМАТ РАБОТЫ (только по ЯВНО указанному в тексте вакансии):
- Предпочтение кандидата: {format_pref}. Сверь также с блоком «Вопросы и ответы».
- Определи график, который ЯВНО указан в тексте вакансии (поле schedule_in_text): "remote" / "office" / "hybrid" / "shift" / "not_specified". Значение "not_specified" — если в тексте вакансии прямо не упомянут конкретный график работы.
- schedule_conflicts_with_profile = true ТОЛЬКО если в тексте вакансии ЯВНО указан график офис/гибрид/сменный при предпочтении кандидата только удалённой работой. Если график в тексте не указан или указан удалённый — schedule_conflicts_with_profile = false (оценку за формат не снижай, формат может обсуждаться).

ОБЯЗАТЕЛЬНОЕ ПРАВИЛО ПРОВЕРКИ СТЕКА И ДОМЕНА:
- Проверяй совпадение НЕ ТОЛЬКО языка программирования, но и ИНЖЕНЕРНОГО ДОМЕНА / ПЛАТФОРМЫ / ЭКОСИСТЕМЫ вакансии с резюме кандидата.
- Если язык программирования совпадает (например, C++ или Python), но вакансия относится к чужому домену/платформе, чьих ключевых технологий нет в резюме (например, Embedded Linux / Kernel / Yocto / Firmware vs GameDev / Unreal Engine; системные драйверы vs веб-бэкенд), ОБЯЗАТЕЛЬНО ставь is_target_stack=false и fit_score<=4!

ВЕРНИ ТОЛЬКО JSON:
{{
  "is_target_stack": <true/false>,
  "is_primary_stack": <true/false>,
  "has_ai_or_llm_component": <true/false>,
  "role_type": "<developer / llm_engineer / ai_backend / devops / qa / teacher / other_language / pm>",
  "language": "<ru / en>",
  "schedule_in_text": "<remote / office / hybrid / shift / not_specified>",
  "schedule_conflicts_with_profile": <true/false>,
  "fit_score": <число от 1 до 10>,
  "verdict": "<логический аргументированный вывод на русском языке>",
  "cover_letter": "<1-2 коротких живых предложения по делу на языке вакансии>"
}}"""

    prompt = f"""ВАКАНСИЯ:
Должность: {vacancy_title}
Компания: {company_name}
Полное описание и требования:
{vacancy_text}{title_reminder}
"""
    try:
        data, recovery_stats = llm_json_call_with_recovery(
            client,
            model_name,
            [
                {"role": "system", "content": rf_system},
                {"role": "user", "content": prompt},
            ],
            extract_json_safely,
            temperature=0.15,
            max_tokens=2048,
            task_name="vacancy_matching",
            context_label=f"Скоринг РФ-вакансии '{vacancy_title}'",
            required_fields=("fit_score", "verdict"),
        )
        total_stats = _merge_llm_stats(market_info.get("llm_stats"), recovery_stats, model_name)
        if not data:
            return {
                "fit_score": None,
                "is_error": True,
                "verdict": "Нейросеть не сформировала валидный JSON результат",
                "language": vac_lang,
                "market_scope": "rf_domestic",
                "market_scope_reason": market_info.get("reason", ""),
                "cover_letter": "",
                "llm_stats": total_stats,
            }

        data["llm_stats"] = total_stats
        data["market_scope"] = "rf_domestic"
        data["market_scope_reason"] = market_info.get("reason", "")

        is_target = data.get("is_target_stack", data.get("is_primary_stack", True))
        if is_target is False and int(data.get("fit_score") or 0) > 4:
            data["fit_score"] = 4
            data["verdict"] = "Вакансия не соответствует целевому профилю соискателя"

        if data.get("schedule_conflicts_with_profile") is True:
            if int(data.get("fit_score") or 0) > 4:
                data["fit_score"] = 4
            sched = str(data.get("schedule_in_text") or "").strip() or "явно указанный график"
            data["verdict"] = f"Отклонено по формату: в тексте вакансии явно указан график «{sched}», несовместимый с предпочтениями кандидата по формату работы."

        eff_lang = _resolve_effective_language(data.get("language", ""), raw_text, vac_lang)
        data["language"] = eff_lang
        sc = int(data.get("fit_score") or 5)
        data["fit_score"] = sc
        data["cover_letter"] = _finalize_cover_letter_for_result(
            data.get("cover_letter", ""),
            eff_lang,
            sc,
            vacancy_title,
            company_name,
            eff_resume,
        )
        return data
    except Exception as e:
        total_stats = _merge_llm_stats(
            market_info.get("llm_stats"),
            {"model": model_name, "time_sec": 0, "speed_tok_s": 0, "prompt_tokens": 0, "completion_tokens": 0},
            model_name,
        )
        print(f"[LLM Error in _score_rf_domestic_vacancy] Сбой инференса нейросети: {e}")
        _report_llm_incident(f"Сбой инференса при скоринге РФ-вакансии '{vacancy_title}': {str(e)[:200]}")
        return {
            "fit_score": None,
            "is_error": True,
            "verdict": f"Сбой вызова нейросети: {str(e)[:120]}. Принятие решения без LLM запрещено правилами проекта.",
            "language": vac_lang,
            "market_scope": "rf_domestic",
            "market_scope_reason": market_info.get("reason", ""),
            "cover_letter": "",
            "llm_stats": total_stats,
        }


def _score_international_vacancy(
    client,
    model_name: str,
    vacancy_title: str,
    company_name: str,
    vacancy_text: str,
    resume_text: str,
    candidate_cfg=None,
    vac_lang: str = "en",
    market_info: Optional[dict] = None,
) -> dict:
    """Шаг 2B (Подход А): валидация международной вакансии / русскоязычной команды вне РФ по 4 осям."""
    raw_text = f"{vacancy_title or ''} {vacancy_text or ''}".strip()
    m_info = market_info if isinstance(market_info, dict) else {}
    cand = candidate_cfg if isinstance(candidate_cfg, dict) and candidate_cfg else get_candidate_profile()
    cand_name = _clean_cand_val(cand, "name_en", "name") or "Candidate"
    cand_title = _clean_cand_val(cand, "title")
    cand_english = _clean_cand_val(cand, "english_level") or "см. резюме и Q&A"
    cand_citizenship = _clean_cand_val(cand, "citizenship", "citizenship_ru") or "см. резюме и Q&A"
    cand_loc = _clean_cand_val(cand, "location_foreign", "location", "city_en", "city_ru") or "Remote"
    cand_auth = _clean_cand_val(cand, "work_authorization") or "см. резюме и Q&A"
    cand_salary_usd = _clean_cand_val(cand, "salary_expectation_usd")
    cand_salary_eur = _clean_cand_val(cand, "salary_expectation_eur")

    resume_block = get_structured_resume_context(lang=vac_lang, resume_text=resume_text)
    qa_context = get_qa_scoring_digest(client, model_name, qa_cfg=load_qa_answers(), lang="ru")
    validation_rules = get_vacancy_validation_prompt("en")
    # Статический блок правил в префиксе для KV Prefix Cache; название вакансии — в конце промпта.
    cover_rules = _build_cover_letter_rules_block(is_international=True, vacancy_title="")
    clean_title = _normalize_vacancy_title_for_letter(vacancy_title)
    title_reminder = (
        f"\nДля поля cover_letter обязательно укажи точное название этой вакансии («{clean_title}»)."
        if clean_title
        else ""
    )
    salary_line = f"- Ожидания по доходу: {' / '.join(p for p in [cand_salary_usd, cand_salary_eur] if p)}\n" if (cand_salary_usd or cand_salary_eur) else ""

    intl_system = f"""Ты экспертный международный IT-рекрутер. Всегда возвращай валидный JSON строго по структуре. Оценивай вакансии семантически с учетом стека, реальных гео- и визовых ограничений, языкового барьера и факторов дружественной среды.

Проведи строгий многофакторный анализ международной вакансии (или русскоязычной команды за пределами РФ) для кандидата.

ДОСЬЕ СОИСКАТЕЛЯ:
- Имя и роль: {cand_name}{f' — {cand_title}' if cand_title else ''}
- Гражданство: {cand_citizenship}. Текущая база: {cand_loc}.
- Статус разрешения на работу: {cand_auth}.
- Английский язык: {cand_english}.
{salary_line}
СТРУКТУРИРОВАННОЕ РЕЗЮМЕ СОИСКАТЕЛЯ:
{resume_block}

{qa_context}

{validation_rules}

{cover_rules}

ВЕРНИ ТОЛЬКО JSON СТРОГО ПО СТРУКТУРЕ:
{{
  "is_target_stack": <true/false>,
  "is_primary_stack": <true/false>,
  "has_ai_or_llm_component": <true/false>,
  "stack_verdict": "<краткое резюме по стеку на русском>",
  "language": "<ru / en>",
  "english_and_local_lang_ok": <true/false>,
  "work_format": "<global_remote / b2b_contractor / relocation_comfortable / remote_geo_locked / office_no_sponsor / relocation_undesirable / unknown>",
  "work_format_desc": "<краткое описание формата на русском; 'office_no_sponsor' ставь ТОЛЬКО если в тексте ЯВНО отказано в визовом спонсорстве или требуется уже имеющийся ВНЖ/гражданство>",
  "relocation_status": "<not_needed_remote / visa_sponsored_friendly_country / visa_sponsored_developed_country / geo_locked_no_permit / no_visa_sponsor / relocation_undesirable>",
  "relocation_desc": "<подробно: нужна ли релокация, какая страна, есть ли визовое спонсорство / B2B>",
  "has_visa_or_citizenship_barrier": <true ТОЛЬКО если в тексте ЯВНО запрещено визовое спонсорство ("no visa sponsorship", "must already have EU work permit/citizenship") либо это remote с жёсткой гео-блокировкой без B2B; false если спонсорство даётся или просто не оговорено в тексте>,
  "is_russian_friendly": <true/false>,
  "russian_bonus_desc": "<найденные факторы в пользу кандидата или 'Международная англоязычная среда'>",
  "fit_score": <число от 1 до 10>,
  "match_level": "<ИДЕАЛЬНО (9-10/10) | ХОРОШО (7-8/10) | СОМНИТЕЛЬНО (5-6/10) | НЕ ПОДХОДИТ (1-4/10)>",
  "verdict": "<аргументированный вывод на русском: стек, формат/гео-ограничения, виза/релокация, языковой барьер и шансы>",
  "cover_letter": "<1-2 коротких предложения по делу на языке вакансии или пустая строка>"
}}

НАПОМИНАНИЕ ПЕРЕД ОТВЕТОМ:
1. Строго сверь НЕ ТОЛЬКО основной язык программирования, но и ИНЖЕНЕРНЫЙ ДОМЕН / ПЛАТФОРМУ / ЭКОСИСТЕМУ и грейд вакансии с резюме кандидата выше:
   - Если вакансия требует чужой основной стек/язык, это стажировка/Intern при опытном резюме, ИЛИ язык программирования совпадает (например, C++ или Python), но домен и ключевые платформы/технологии вакансии принципиально чужие и отсутствуют в резюме (например, Embedded Linux / Kernel / Yocto / Firmware / Drivers для GameDev / Unreal Engine C++ разработчика, или наоборот) — ОБЯЗАТЕЛЬНО ставь is_target_stack=false и fit_score<=4!
   - Удобный формат работы (Global Remote / B2B), хороший английский или совпадение одного слова в заголовке («Optimisation», «Senior») НИКОГДА не могут поднять fit_score выше реального совпадения по стеку и домену (Ось 1). Оценку 9-10 ставь ТОЛЬКО при прямом и глубоком совпадении и стека, и инженерного домена/платформы, и формата работы.
2. Верни ТОЛЬКО валидный JSON-объект (без markdown) строго с ключами из схемы выше: is_target_stack, is_primary_stack, has_ai_or_llm_component, stack_verdict, language, english_and_local_lang_ok, work_format, work_format_desc, relocation_status, relocation_desc, has_visa_or_citizenship_barrier, is_russian_friendly, russian_bonus_desc, fit_score, match_level, verdict, cover_letter."""

    prompt = f"""ВАКАНСИЯ:
Должность: {vacancy_title}
Компания: {company_name}
Полное описание и требования:
{str(vacancy_text or "")[:10000]}{title_reminder}"""
    try:
        data, recovery_stats = llm_json_call_with_recovery(
            client,
            model_name,
            [
                {"role": "system", "content": intl_system},
                {"role": "user", "content": prompt},
            ],
            extract_json_safely,
            temperature=0.1,
            max_tokens=2048,
            task_name="vacancy_matching",
            context_label=f"Скоринг международной вакансии '{vacancy_title}'",
            required_fields=("fit_score", "verdict"),
        )
        total_stats = _merge_llm_stats(m_info.get("llm_stats"), recovery_stats, model_name) if m_info.get("llm_stats") else recovery_stats
        if not data:
            return {
                "fit_score": None,
                "is_error": True,
                "language": vac_lang,
                "market_scope": "international_or_relocation",
                "market_scope_reason": m_info.get("reason", ""),
                "match_level": "НЕ ОЦЕНЕНО",
                "verdict": "Нейросеть не сформировала валидный JSON результат анализа международной вакансии",
                "cover_letter": "",
                "llm_stats": total_stats,
            }

        data["llm_stats"] = total_stats
        data["market_scope"] = "international_or_relocation"
        data["market_scope_reason"] = m_info.get("reason", "")

        is_target = data.get("is_target_stack", data.get("is_primary_stack", True))
        cur_score = int(data.get("fit_score") or 5)
        existing_verdict = str(data.get("verdict") or "").strip()

        def _apply_score_cap(reason_text: str):
            data["fit_score"] = 4
            data["match_level"] = "НЕ ПОДХОДИТ (1-4/10)"
            data["verdict"] = f"Оценка снижена с {cur_score} до 4 ({reason_text}): {existing_verdict}" if existing_verdict else reason_text

        if is_target is False and cur_score > 4:
            _apply_score_cap("нецелевой стек или роль")
        elif data.get("has_visa_or_citizenship_barrier") is True and cur_score > 4:
            _apply_score_cap("требуется местное разрешение на работу/гражданство или нет визового спонсорства")
        elif data.get("english_and_local_lang_ok") is False and cur_score > 4:
            _apply_score_cap("языковой барьер: требуется Native/C2 английский или локальный язык")
        elif data.get("work_format") in ("relocation_undesirable", "remote_geo_locked", "office_no_sponsor") and cur_score > 4:
            _apply_score_cap(f"формат/гео-ограничение: {data.get('work_format')}")

        sc = int(data.get("fit_score") or 5)
        data["fit_score"] = sc
        if not data.get("match_level"):
            data["match_level"] = "ИДЕАЛЬНО (9-10/10)" if sc >= 9 else (
                "ХОРОШО (7-8/10)" if sc >= 7 else (
                    "СОМНИТЕЛЬНО (5-6/10)" if sc >= 5 else "НЕ ПОДХОДИТ (1-4/10)"
                )
            )
        if not data.get("stack_verdict"):
            if data.get("has_ai_or_llm_component") and not data.get("is_primary_stack"):
                data["stack_verdict"] = "LLM / AI Engineering (целевое направление)"
            else:
                data["stack_verdict"] = "Целевой стек" if is_target else "Стек не совпадает"

        wf = data.get("work_format", "")
        if not data.get("work_format_desc"):
            wf_map = {
                "global_remote": "Global Remote (удаленка без гео-привязки)",
                "b2b_contractor": "Remote B2B / Contractor",
                "remote": "Full Remote (полная удаленка)",
                "relocation_comfortable": "Релокация в комфортную/дружественную страну со спонсорством визы",
                "remote_geo_locked": "Локальный Remote (требуется местное разрешение на работу)",
                "office_no_sponsor": "Офис / Гибрид без визового спонсорства",
                "relocation_undesirable": "Неподходящая локация для релокации",
            }
            data["work_format_desc"] = wf_map.get(wf, "Офис / Гибрид")
        if not data.get("relocation_desc"):
            data["relocation_desc"] = (
                "Удаленно без релокации (гео-барьеров нет)"
                if wf in ("global_remote", "b2b_contractor", "remote")
                else "Требуется релокация / уточнение визовых условий"
            )

        eff_lang = _resolve_effective_language(data.get("language", ""), raw_text, vac_lang)
        data["language"] = eff_lang
        data["cover_letter"] = _finalize_cover_letter_for_result(
            data.get("cover_letter", ""),
            eff_lang,
            sc,
            vacancy_title,
            company_name,
            resume_block,
        )
        return data
    except Exception as e:
        total_stats = _merge_llm_stats(
            m_info.get("llm_stats"),
            {"model": model_name, "time_sec": 0, "speed_tok_s": 0, "prompt_tokens": 0, "completion_tokens": 0},
            model_name,
        ) if m_info.get("llm_stats") else {"model": model_name, "time_sec": 0, "speed_tok_s": 0, "prompt_tokens": 0, "completion_tokens": 0}
        print(f"[LLM Error in _score_international_vacancy] Ошибка модели: {e}")
        _report_llm_incident(f"Сбой инференса при скоринге международной вакансии '{vacancy_title}': {str(e)[:200]}")
        return {
            "fit_score": None,
            "is_error": True,
            "language": vac_lang,
            "market_scope": "international_or_relocation",
            "market_scope_reason": m_info.get("reason", ""),
            "match_level": "НЕ ОЦЕНЕНО",
            "verdict": f"Сбой вызова нейросети: {str(e)[:120]}. Принятие решения без LLM запрещено правилами проекта.",
            "cover_letter": "",
            "llm_stats": total_stats,
        }


def analyze_vacancy(client, model_name, vacancy_title, company_name, vacancy_text, resume_text):
    """
    Двухшаговая семантическая оценка соответствия вакансии (Подход А):
    1) classify_vacancy_market(): классифицирует юрисдикцию ("rf_domestic" vs "international_or_relocation") и язык.
    2) Направляет в соответствующий готовый промпт валидации:
       - rf_domestic -> _score_rf_domestic_vacancy() (без проверок визы и релокации; график, явно указанный в тексте вакансии, отбраковывается по предпочтениям кандидата).
       - international_or_relocation -> _score_international_vacancy() (4 оси: стек, релокация/B2B, язык B2, русскоязычный фактор).
    При сбое LLM на любом этапе НЕ подменяет решение эвристиками: возвращает is_error=True и fit_score=None.
    """
    raw_text = f"{vacancy_title or ''} {vacancy_text or ''}".strip()
    fallback_lang = _detect_fallback_language(raw_text)

    if len(raw_text) < 20:
        return {
            "fit_score": None,
            "is_error": True,
            "verdict": "Слишком короткий текст для анализа вакансии",
            "language": fallback_lang,
            "cover_letter": "",
            "llm_stats": {"model": model_name, "time_sec": 0.01, "speed_tok_s": 0, "tokens": 0},
        }

    market_info = classify_vacancy_market(client, model_name, vacancy_title, company_name, vacancy_text)
    if market_info.get("is_error") or not market_info.get("market_scope"):
        return {
            "fit_score": None,
            "is_error": True,
            "verdict": market_info.get("reason") or "Сбой LLM при классификации рынка вакансии",
            "language": market_info.get("language") or fallback_lang,
            "market_scope": None,
            "cover_letter": "",
            "llm_stats": market_info.get("llm_stats") or {"model": model_name, "time_sec": 0.0, "speed_tok_s": 0, "tokens": 0},
        }

    vac_lang = market_info.get("language") or fallback_lang
    if market_info["market_scope"] == "rf_domestic":
        return _score_rf_domestic_vacancy(
            client, model_name, vacancy_title, company_name, vacancy_text, resume_text, vac_lang, market_info
        )

    return _score_international_vacancy(
        client,
        model_name,
        vacancy_title,
        company_name,
        vacancy_text,
        resume_text,
        candidate_cfg=None,
        vac_lang=vac_lang,
        market_info=market_info,
    )


def check_discovered_vacancy_fit(
    client,
    model_name: str,
    page_url: str,
    page_title: str,
    page_h1: str,
    page_text: str,
    candidate_cfg=None,
    expected_title: str = "",
    expected_company: str = "",
    min_fit_score: int = 7,
) -> dict:
    """
    Семантически проверяет вакансию, найденную ReAct-агентом при навигации по стороннему карьерному порталу.
    Сначала отличает реальную страницу вакансии с описанием от голой формы отклика и от каталога/поиска вакансий,
    затем при наличии описания вакансии оценивает её через analyze_vacancy().
    """
    clean_text = re.sub(r"\s+", " ", str(page_text or "")).strip()
    if len(clean_text) < 400:
        return {"checked": False, "page_kind": "too_short", "should_skip": False}

    classify_prompt = f"""Analyze this web page that a job application agent navigated to on an external careers site.
Determine what kind of page this is:
- "vacancy_with_description": A specific job posting page containing an actual job description (role responsibilities, requirements, tech stack, location/work format). May also include an embedded application form.
- "bare_application_form": Only an application form (Name, Email, Phone, Resume upload, screening questions) WITHOUT a job description/requirements block.
- "directory_or_listing": A careers homepage, search results page, or list of multiple job openings without a single specific job description.

Page URL: {page_url}
Page Title: {page_title}
Main Heading (H1): {page_h1}
Expected Company: {expected_company or 'Unknown'}
Expected Role: {expected_title or 'Unknown'}
Page Text Excerpt:
{clean_text[:3500]}

Respond strictly in valid JSON:
{{
  "page_kind": "vacancy_with_description" | "bare_application_form" | "directory_or_listing",
  "vacancy_title": "<extracted job title or empty string>",
  "company": "<extracted company name or empty string>"
}}"""
    try:
        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[
                {"role": "system", "content": "Classify career portal pages strictly in JSON without heuristics."},
                {"role": "user", "content": classify_prompt},
            ],
            temperature=0.05,
            max_tokens=300,
            reasoning_effort="none",
            task_name="vacancy_matching",
        )
        msg = resp.choices[0].message
        cls_data = parse_general_json(msg.content or "") or parse_general_json(getattr(msg, "reasoning_content", "") or "")
    except Exception as e_cls:
        print(f"[Universal Agent] Ошибка классификации открытой страницы вакансии: {e_cls}")
        return {"checked": False, "page_kind": "llm_error", "should_skip": False, "is_error": True}

    if not isinstance(cls_data, dict):
        return {"checked": False, "page_kind": "llm_error", "should_skip": False, "is_error": True}

    page_kind = str(cls_data.get("page_kind") or "").strip().lower()
    if page_kind != "vacancy_with_description":
        return {"checked": False, "page_kind": page_kind or "unknown", "should_skip": False}

    eff_title = str(cls_data.get("vacancy_title") or page_h1 or expected_title or "Vacancy").strip()
    eff_company = str(cls_data.get("company") or expected_company or "").strip()
    cand = candidate_cfg if isinstance(candidate_cfg, dict) and candidate_cfg else get_candidate_profile()
    resume_ctx = get_structured_resume_context(lang="en", resume_text="")
    score_res = analyze_vacancy(
        client,
        model_name,
        eff_title,
        eff_company,
        clean_text[:5000],
        resume_ctx,
    )
    if not isinstance(score_res, dict) or score_res.get("is_error") or score_res.get("fit_score") is None:
        return {
            "checked": True,
            "page_kind": "vacancy_with_description",
            "should_skip": False,
            "is_error": True,
            "title": eff_title,
            "company": eff_company,
            "verdict": (score_res or {}).get("verdict", "Сбой LLM при проверке найденной вакансии"),
        }

    fit_score = int(score_res.get("fit_score") or 0)
    should_skip = fit_score < int(min_fit_score)
    return {
        "checked": True,
        "page_kind": "vacancy_with_description",
        "should_skip": should_skip,
        "is_error": False,
        "fit_score": fit_score,
        "verdict": str(score_res.get("verdict") or "").strip(),
        "language": str(score_res.get("language") or "").strip(),
        "cover_letter": str(score_res.get("cover_letter") or "").strip(),
        "title": eff_title,
        "company": eff_company,
    }


def analyze_recruiter_chat_history(client, model_name, chat_history_text, vacancy_title="", company="", qa_cfg=None, candidate_cfg=None):
    """
    Анализирует существующую переписку с рекрутером в Telegram через LLM:
    - Проверяет, общались ли соискатель и рекрутер за последний год (365 дней) по поводу работы.
    - Если общение было в пределах последних 365 дней -> should_skip = True (не спамить повторным откликом).
    - Если все сообщения строго старше 365 дней или переписки нет -> should_skip = False.
    - Если рекрутер задал недавний вопрос -> формирует ответ соискателя на основе qa_answers.json.
    """
    if not chat_history_text or len(chat_history_text.strip()) < 10:
        return {"should_skip": False, "reason": "История сообщений пуста", "has_question": False, "reply_text": ""}

    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()
    # max_items=None отдаёт всю базу Q&A целиком; без динамической пересортировки
    # префикс остаётся побайтово стабильным и попадает в KV Prefix Cache.
    qa_context = build_qa_knowledge_context(qa_cfg, lang="ru", target_query=None, max_items=None)
    cand = candidate_cfg or get_candidate_profile()
    dossier = build_candidate_knowledge_context(cand, lang="ru")

    from datetime import datetime, timedelta
    now_dt = datetime.now()
    today_str = now_dt.strftime("%Y-%m-%d")
    cutoff_str = (now_dt - timedelta(days=365)).strftime("%Y-%m-%d")

    cand_name_label = _clean_cand_val(cand, "name", "name_en") or "соискателя"
    cand_role_label = _clean_cand_val(cand, "title")
    cand_desc = f"{cand_name_label}, {cand_role_label}" if cand_role_label else cand_name_label
    prompt = f"""Ты — интеллектуальный ассистент соискателя работы ({cand_desc}).
Текущая дата: {today_str}.
Порог давности (ровно 365 дней назад): {cutoff_str}.

ПРОФИЛЬ СОИСКАТЕЛЯ:
{dossier}

БАЗА ПРОВЕРЕННЫХ ОТВЕТОВ СОИСКАТЕЛЯ:
{qa_context}

Выполни строгую пошаговую проверку истории относительно порога {cutoff_str}:
1. Найди дату самого последнего сообщения в истории (`last_message_date` в формате `YYYY-MM-DD`).
2. Сравни `last_message_date` с порогом {cutoff_str}:
   - Если последнее сообщение имеет дату >= {cutoff_str} (прошло МЕНЕЕ 365 дней до {today_str}) -> `is_within_last_year`: true.
   - Если все сообщения имеют дату строго РАНЬШЕ {cutoff_str} (прошло БОЛЕЕ 365 дней до {today_str}, например 2025-07-18 < {cutoff_str}) -> `is_within_last_year`: false.
3. Определи, относится ли переписка к поиску работы, вакансиям, собеседованиям или отправке резюме (`is_work_related`: true/false).
4. Проверь, задал ли рекрутер в недавнем сообщении (с датой >= {cutoff_str}) конкретный вопрос соискателю, на который соискатель еще не ответил (зарплата, опыт, стек, формат, созвон). Если да (`has_question`: true), сформируй краткий вежливый ответ от 1-го лица строго по базе ответов выше (`reply_text`).
5. Правило выставления итогового флага `should_skip` (НЕ ПРОТИВОРЕЧЬ пункту 2!):
   - Если `is_within_last_year` == false -> `should_skip` ОБЯЗАТЕЛЬНО `false` (переписка устарела старше 1 года, отправляем новое письмо!).
   - Если `is_work_related` == false -> `should_skip` ОБЯЗАТЕЛЬНО `false`.
   - Если `has_question` == true -> `should_skip` должен быть `false` (нужно отправить `reply_text`).
   - Если `is_within_last_year` == true И `is_work_related` == true И `has_question` == false -> `should_skip` должен быть `true` (за последний год уже общались по работе, повторно слать нельзя).

Ответь строго в формате JSON (соблюдай порядок полей — сначала разбор дат, и только в конце итоговый should_skip):
{{
  "last_message_date": "YYYY-MM-DD или пустая строка",
  "is_within_last_year": true/false,
  "is_work_related": true/false,
  "reason": "краткое объяснение со сравнением даты последнего сообщения и порога {cutoff_str}",
  "summary": "краткое резюме прошлых договоренностей если были",
  "has_question": true/false,
  "reply_text": "ответ на недавний вопрос рекрутера или пустая строка",
  "should_skip": true/false
}}

ДАННЫЕ ДИАЛОГА:
Мы нашли вакансию: "{vacancy_title}" в компании "{company}" и открыли диалог с рекрутером в Telegram.
Ниже приведена история существующих сообщений из этого чата (с датами):
--- НАЧАЛО ИСТОРИИ ЧАТА ---
{chat_history_text}
--- КОНЕЦ ИСТОРИИ ЧАТА ---
"""
    try:
        response = safe_chat_completion(client, 
            model=model_name,
            messages=[
                {"role": "system", "content": "Ты эксперт по оценке истории деловой коммуникации в Telegram. Отвечай только валидным JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=600,
            task_name="analyze_tg_chat"
        )
        choice = response.choices[0]
        content = choice.message.content or ""
        reasoning = getattr(choice.message, "reasoning_content", "") or ""
        data = parse_general_json(content) or parse_general_json(reasoning)
        if isinstance(data, dict) and "should_skip" in data:
            if data.get("is_within_last_year") is False:
                data["should_skip"] = False
                data["has_question"] = False
                data["reply_text"] = ""
            elif data.get("is_work_related") is False:
                data["should_skip"] = False
            return data
        print(f"Не удалось распарсить JSON анализа истории чата (raw={content[:150]!r})")
    except Exception as e:
        print(f"Ошибка анализа истории чата через LLM: {e}")

    return {
        "should_skip": True,
        "is_error": True,
        "reason": "Сбой анализа истории чата LLM (оставлено для повторной проверки)",
        "has_question": False,
        "reply_text": ""
    }


def _build_chat_language_and_location_context(
    incoming_text: str,
    meta_text: str = "",
    cand: Optional[dict] = None,
    resume_text: str = "",
    qa_cfg: Any = None,
) -> tuple[str, str, str, str]:
    """Определяет язык диалога и собирает единый контекст резюме, Q&A и правил локации."""
    cand = cand or get_candidate_profile()
    has_ru_in_msg = len(re.findall(r'[а-яА-ЯёЁ]', incoming_text or "")) > 0
    has_en_in_msg = len(re.findall(r'[a-zA-Z]', incoming_text or "")) > 0
    has_ru_in_meta = len(re.findall(r'[а-яА-ЯёЁ]', meta_text or "")) > 0

    is_non_ru = (not has_ru_in_msg) and (not has_ru_in_meta) and has_en_in_msg
    lang = "en" if is_non_ru else "ru"
    dossier = build_candidate_knowledge_context(cand, lang=lang, resume_text=resume_text)

    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()
    # max_items=None включает всю базу Q&A целиком — стабильный порядок (target_query=None)
    # сохраняет побайтовую идентичность префикса для KV Prefix Cache.
    qa_context = build_qa_knowledge_context(qa_cfg, lang=lang, target_query=None, max_items=None)

    if is_non_ru:
        foreign_loc = _clean_cand_val(cand, "location_foreign", "location", "city_en", "country_en")
        cit = _clean_cand_val(cand, "citizenship", "citizenship_ru")
        auth = _clean_cand_val(cand, "work_authorization")
        loc_parts = []
        if foreign_loc:
            loc_parts.append(f"Локация: {foreign_loc}")
        if cit:
            loc_parts.append(f"гражданство: {cit}")
        if auth:
            loc_parts.append(f"статус: {auth}")
        loc_line = f"- {'; '.join(loc_parts)}.\n" if loc_parts else "- Опирайся на локацию, гражданство и формат работы из досье, резюме и Q&A кандидата.\n"
        loc_instructions = (
            "КОНТЕКСТ: Международная / англоязычная компания.\n"
            f"{loc_line}"
            "- ЕСЛИ ПРЯМОГО ВОПРОСА О ЛОКАЦИИ НЕ БЫЛО: НЕ упоминай город и страну вообще!"
        )
    else:
        ru_loc_hint = _clean_cand_val(cand, "location_ru", "city_ru")
        if ru_loc_hint:
            loc_instructions = (
                "КОНТЕКСТ: Русскоязычная компания (Россия / СНГ).\n"
                f"- ЛОКАЦИЯ: Находится в РОССИИ ({ru_loc_hint}), работает с территории РФ.\n"
                "- ЕСЛИ задан вопрос о проживании ИЛИ готовности работать с территории РФ / только из РФ / из РФ, РБ, Армении, Казахстана (в т.ч. кнопки ['Да', 'Нет']) -> ОБЯЗАТЕЛЬНО выбирай 'Да' (подтверждай работу с территории РФ)!\n"
                "- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО упоминать зарубежную локацию в русскоязычных чатах (даже если в других пунктах базы для EN-вакансий указана другая страна — это правило имеет высший приоритет для РФ/СНГ)!\n"
                "- ЕСЛИ ПРЯМОГО ВОПРОСА О ЛОКАЦИИ НЕ БЫЛО: НЕ упоминай город и страну вообще!"
            )
        else:
            gen_loc = _clean_cand_val(cand, "location", "city_en")
            loc_line = f"- ЛОКАЦИЯ: {gen_loc} (сверяй также с базой Q&A и резюме).\n" if gen_loc else "- В вопросах локации опирайся строго на данные из досье, резюме и базы Q&A кандидата.\n"
            loc_instructions = (
                "КОНТЕКСТ: Русскоязычная компания.\n"
                f"{loc_line}"
                "- ЕСЛИ ПРЯМОГО ВОПРОСА О ЛОКАЦИИ НЕ БЫЛО: НЕ упоминай город и страну вообще!"
            )
    return lang, dossier, qa_context, loc_instructions


def analyze_and_reply_hh_chat(client, model_name, vacancy_title, company, incoming_messages_text, full_chat_text="", resume_text="", qa_cfg=None, candidate_cfg=None, available_options=None, auto_learn: bool = True):
    """
    Интеллектуальный анализ переписки в чате hh.ru:
    1. Проверяет, является ли статус/сообщение работодателя отказом (is_rejection).
    2. Проверяет, является ли сообщение просто шаблонной отпиской / подтверждением получения без вопросов (is_canned_ack).
    3. Проверяет, задал ли работодатель / рекрутер / бот реальный вопрос или просьбу (has_question)
       (зарплатные ожидания/вилка, опыт/стек, формат/локация, время созвона/интервью, контакты в Telegram/телефон).
    4. Если статус не отказ и задан вопрос -> needs_reply = True:
       - Если в чате есть готовые интерактивные варианты ответа (available_options / кнопки),
         нейросеть валидирует доступные варианты и выбирает лучший вариант (action_type: click_option, selected_option: ...).
       - Если готовых вариантов нет, формулирует четкий, лаконичный и естественный ответ соискателя (1-2 предложения)
         (action_type: send_text, reply_text: ...).
       Не допускает, чтобы заданный вопрос остался без ответа со стороны кандидата.
    """
    if not incoming_messages_text or len(incoming_messages_text.strip()) < 3:
        return {
            "is_rejection": False,
            "is_canned_ack": True,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": False,
            "question_summary": "",
            "needs_reply": False,
            "action_type": "send_text",
            "selected_option": None,
            "reply_text": "",
            "form_url": None,
        }

    cand = candidate_cfg or get_candidate_profile()
    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()
    combined_meta = f"{vacancy_title or ''} {company or ''}"
    lang, dossier, qa_context, loc_instructions = _build_chat_language_and_location_context(
        incoming_text=incoming_messages_text,
        meta_text=combined_meta,
        cand=cand,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
    )

    history_clean = (full_chat_text or "").strip()
    if len(history_clean) > 4000:
        history_clean = "..." + history_clean[-3997:]
    if history_clean:
        history_section = (
            "ИСТОРИЯ ПРЕДЫДУЩЕЙ ПЕРЕПИСКИ В ЭТОМ ЧАТЕ (что вы и работодатель уже писали ранее):\n"
            '"""\n'
            f"{history_clean}\n"
            '"""\n\n'
            "КРИТИЧЕСКИ ВАЖНЫЕ ПРАВИЛА ЖИВОГО ДИАЛОГА (АНТИ-ШАБЛОН И АНТИ-ПОВТОР):\n"
            "1. Обязательно учти всё, что ТЫ ([Вы]) уже написал выше в сопроводительном письме или прошлых ответах.\n"
            "2. ЗАПРЕЩЕНО повторять уже упомянутые названия прошлых компаний, стек, проекты или кейсы из резюме, если в этом чате ты о них уже писал и работодатель не попросил рассказать подробнее именно об этом.\n"
            "3. Если работодатель уточняет конкретную деталь или задаёт следующий вопрос по уже начатой теме — отвечай ТОЛЬКО по сути нового вопроса, кратко и естественно (1–2 предложения, как живой человек в рабочем чате), без повторной самопрезентации и рекламных вступлений вроде «Мой основной опыт сосредоточен на...».\n"
            "4. Не втискивай несвязанные темы (AI-кейсы, ERP, тестовые), если о них сейчас не спрашивали.\n"
        )
    else:
        history_section = (
            "ИСТОРИЯ ПРЕДЫДУЩЕЙ ПЕРЕПИСКИ: это начало диалога (предыдущих сообщений в чате нет).\n"
            "Отвечай естественно и по делу (1–2 предложения для простых вопросов, 2–3 — если просят рассказать про опыт/стек), без канцелярита и шаблонных штампов.\n"
        )

    options_instruction = ""
    clean_options = [str(opt).strip() for opt in (available_options or []) if str(opt).strip()]
    if clean_options:
        opts_formatted = "\n".join([f"  - \"{opt}\"" for opt in clean_options])
        options_instruction = f"""
ДОСТУПНЫЕ ГОТОВЫЕ ВАРИАНТЫ ОТВЕТОВ В ИНТЕРФЕЙСЕ ЧАТА (КНОПКИ):
{opts_formatted}

ПРАВИЛА РАБОТЫ С КНОПКАМИ И ТЕКСТОВЫМИ ОТВЕТАМИ (ОЧЕНЬ ВАЖНО!):
1. СНАЧАЛА сверь входящее сообщение с ИСТОРИЕЙ ПЕРЕПИСКИ ВЫШЕ, ВСЕЙ БАЗОЙ ПРОВЕРЕННЫХ ОТВЕТОВ (Q&A) и Структурированным резюме!
2. РАЗЛИЧАЙ КНОПКИ БОТА И ОБЩИЕ ШАБЛОНЫ HH (КРИТИЧНО!):
   - **Вариант А — Закрытый выбор бота** (например `['Да', 'Нет']`, `['Удалённо', 'Гибрид', 'Офис']`, `['Более 5 лет', '1-3 года']`):
     Если кнопка ПОЛНОСТЬЮ и ТОЧНО отвечает на заданный вопрос без потери важных деталей (например, вопрос «Рассматриваете ли вы офис?», в Q&A «только удалённый формат», кнопки `['Да', 'Нет']` -> смысл ответа «Нет»), ты ОБЯЗАН выбрать кнопку: `"action_type": "click_option"`, `"selected_option": "<точный текст кнопки>"`, `"reply_text": "<точный текст кнопки>"`!
   - **Вариант Б — Развёрнутый / технический / открытый вопрос + общие подсказки HH** (например кнопки `['Здравствуйте!', 'У меня есть профильный опыт', 'Какой график работы?']`):
     Если работодатель или ИИ-помощник задаёт содержательный вопрос (про опыт с конкретными технологиями, задачи, уточнение деталей) — **НЕ НАЖИМАЙ** общую кнопку-отписку вроде `'У меня есть профильный опыт'`! Она не отвечает на вопрос.
     Поставь `"action_type": "send_text"`, `"selected_option": null` и напиши в `"reply_text"` живой, точный ответ от 1-го лица (1–2 предложения; 2–3 только если впервые просят рассказать про стек/задачи и этого ещё не было в истории чата), строго по фактам Q&A и резюме, БЕЗ повторения того, что вы уже написали выше!
3. ПРОВЕРКА ПРОТИВОРЕЧИЯ С КНОПКАМИ (ЛОВУШКИ):
   - Если согласно Q&A/резюме кандидат ОТКАЗЫВАЕТСЯ / НЕ ГОТОВ (например: тестовые задания, ИИ-рекрутер / ГигаЧат, работа в офисе, переход в мессенджер MAX), то:
     * Если среди кнопок ЕСТЬ вариант отказа ('Нет', 'Не готов' и т.п.) -> выбери эту кнопку ("action_type": "click_option").
     * Если среди кнопок НЕТ варианта отказа (только «Готово», «Да», «Согласен»), КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО нажимать соглашающуюся кнопку! Поставь "action_type": "send_text", "selected_option": null и напиши вежливый отказ строго по базе Q&A в "reply_text".
5. ЧТО ЯВЛЯЕТСЯ ЖИВЫМ ИНТЕРВЬЮ / ВНЕШНЕЙ ФОРМОЙ (is_interview_or_meeting: true, needs_reply: false):
   - ТОЛЬКО согласование даты/времени созвона с живым человеком (слоты календаря Calendly, Zoom / Meet / Телемост) ИЛИ внешняя текстовая анкета Google Forms / Яндекс.Формы.
   - ВАЖНО: Приглашение пройти автоматическое скрининг-интервью с ИИ-ботом / ГигаРекрутером / ГигаЧатом / нейронной сетью — это НЕ живое интервью (`"is_interview_or_meeting": false`)! Сверь отношение кандидата к ИИ-рекрутерам в базе Q&A (кандидат отказывается!) и ответь отказом в чат (`"needs_reply": true`, `"action_type": "send_text"`).
"""
    else:
        options_instruction = """
В чате нет готовых интерактивных кнопок вариантов ответа.
Если требуется ответ соискателя:
1. Установи "action_type": "send_text", "selected_option": null.
2. СНАЧАЛА сверь входящее сообщение с ИСТОРИЕЙ ПЕРЕПИСКИ ВЫШЕ, ВСЕЙ БАЗОЙ ПРОВЕРЕННЫХ ОТВЕТОВ (Q&A) и Структурированным резюме!
3. В "reply_text" сформулируй естественный, живой, лаконичный ответ кандидата от 1-го лица (1–2 предложения; до 3 предложений — только если впервые просят подробно рассказать о стеке/задачах) строго по фактам Q&A и резюме, отвечая конкретно на новый вопрос и НЕ повторяя то, что уже было сказано в предыдущих сообщениях чата.
4. Не придумывай технологии или факты, которых нет в резюме и Q&A, и не вплетай посторонние темы (AI-кейсы, ERP, банки), если сейчас спрашивали о другом.
"""

    cand_hh_name = _clean_cand_val(cand, "name", "name_en") or "соискателя"
    cand_hh_title = _clean_cand_val(cand, "title")
    cand_hh_desc = f"{cand_hh_name}, {cand_hh_title}" if cand_hh_title else cand_hh_name
    cand_tg_hint = _clean_cand_val(cand, "telegram")
    tg_example_hint = f"Telegram {cand_tg_hint}, email, телефон по региону" if cand_tg_hint else "Telegram, email, телефон из досье"
    hh_chat_system = f"""Ты эксперт по деловой коммуникации в чатах вакансий и интеллектуальный ассистент соискателя работы ({cand_hh_desc}). Строго выполняй правила и директивы из базы знаний кандидата. Отвечай только валидным JSON.

{dossier}

СТРОЖАЙШИЕ ПРАВИЛА ПО ЛОКАЦИИ И МЕСТОПОЛОЖЕНИЮ:
{loc_instructions}

{qa_context}

Задача:
Проанализируй входящее сообщение работодателя в сообщении пользователя и ответь СТРОГО валидным JSON, выполняя шаги заземления ДО написания `reply_text`:
1. is_rejection (bool): Это отказ работодателя? (например: "к сожалению, не готовы пригласить", "выбрали другого кандидата", "отказ", "отклонен", позиция закрыта).
2. is_canned_ack (bool): Это просто дежурная отписка, автоответ или статусное уведомление БЕЗ вопросов и без предложений действий соискателю? (например: "мы получили ваш отклик", "резюме на рассмотрении, если подойдете — свяжемся").
3. is_interview_or_meeting (bool): Содержит ли сообщение предложение ЖИВОГО созвона/интервью с человеком с согласованием конкретной даты/времени (слоты календаря, Zoom/Meet/Телемост) ИЛИ внешнюю ссылку на обычную форму Google Forms / Typeform?
   ВАЖНО:
   - Вопросы бота/рекрутера в чате И приглашения пройти интервью с ИИ-агентом / ГигаРекрутером / ГигаЧатом / нейросетью — это НЕ живое интервью (`is_interview_or_meeting = false`)!
   - Предложение связаться в мессенджере (например, MAX или Telegram) без согласования слотов времени — это запрос контакта/канала связи (`is_interview_or_meeting = false`, `has_question = true`), на который нужно ответить строго по базе Q&A!
   - Если в сообщении есть ссылка на внешнюю форму / анкету / опросник, которую просят заполнить соискателя (Google Forms, Яндекс.Формы, Typeform, HubSpot-форму, форму на сайте компании и т.п.) — ОБЯЗАТЕЛЬНО скопируй ЭТУ ТОЧНУЮ ССЫЛКУ в поле `form_url` (полный URL из сообщения, ничего не додумывай и не изменяй), иначе `form_url = null`.
4. is_unknown_question (bool): Задан ли личный вопрос, на который в резюме и Q&A ВООБЩЕ нет информации (например, паспортные данные, личные семейные обстоятельства)? Для технических вопросов, стека, стажа по технологиям (даже если опыта 0 лет), мессенджеров, ИИ-рекрутеров, тестовых заданий и условий ответ ЕСТЬ в резюме/Q&A -> `false`.
5. has_question (bool): Задал ли работодатель / рекрутер / бот вопрос, попросил контакт/переход в мессенджер или предложил этап (включая ИИ-интервью / тестовое задание)? Если да -> `true`.
6. question_summary (str): Кратко суть сообщения, предложения или вопроса работодателя.
7. question_dimension (str): ТОЧНО сформулируй, какой именно аспект или действие запрашивается (например: «срок/количество лет опыта с технологией», «предложение связаться через мессенджер», «зарплатные ожидания»).
8. matched_qa_rules (list[str]) и covered_by_existing_qa (bool): ОБЯЗАТЕЛЬНО просмотри ВСЕ пункты `[QA#...]` выше (особенно ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА СОИСКАТЕЛЯ) и выпиши номера и суть ВСЕХ записей, относящихся к этому сообщению, каналу связи, запрету, условию или технологии (плюс контакты кандидата, если правило требует предложить контакты). Если релевантных записей нет -> `[]`. Поставь `covered_by_existing_qa: true`, если ответ уже полностью следует из существующей базы Q&A или резюме (новая карточка Q&A не нужна), иначе `false`.
9. resume_facts_used (str): Если спрашивают про опыт, срок или технологию — выпиши точные факты и даты из резюме (вычислив срок относительно СЕГОДНЯШНЕЙ ДАТЫ из досье), либо прямо укажи, что технология отсутствует в резюме; иначе `""`.
10. draft_check (str): Короткая самопроверка ПЕРЕД написанием `reply_text`:
   - Если в `matched_qa_rules` есть запрет, отказ или директива/мета-инструкция (например: «не могу связаться этим способом, предложи известные контакты соискателя из базы знаний») — ты ОБЯЗАН строго выполнить её: отказаться от недоступного канала/условия и подставить реальные контакты соискателя из базы знаний ({tg_example_hint}). КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО соглашаться вопреки правилу Q&A или копировать саму инструкцию дословно!
   - Если `question_dimension` спрашивает СРОК / СКОЛЬКО ЛЕТ / КАК ДОЛГО — в `reply_text` ОБЯЗАТЕЛЬНО должен быть явный ответ о сроке (годы/месяцы по датам резюме или Q&A), либо честное указание, что коммерческого опыта с этой технологией нет (0 лет). КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО отвечать на вопрос о сроке фразой только про количество проектов или слепым копированием смежной записи Q&A!
   - Учтены ли правила анти-повтора из истории переписки?
11. needs_reply (bool): Требуется ли ответ кандидата в чат прямо сейчас?
   - Если отказ -> `false`.
   - Если дежурная отписка без вопросов -> `false`.
   - Если согласование живого созвона / слотов календаря или внешняя Google-форма (и нет правила Q&A, требующего ответить в чат) -> `false`.
   - Если задан вопрос, опросник, просьба перейти в мессенджер/канал (особенно если есть правило в Q&A!) или предложено ИИ-интервью / тестовое задание -> СТРОГО `true`!
12. action_type (str): `"click_option"` (только если кнопка точно совпадает с позицией кандидата из Q&A/резюме) или `"send_text"`.
13. selected_option (str или null): точный текст кнопки при `action_type == "click_option"`, иначе `null`.
14. reply_text (str): при `click_option` -> текст кнопки; при `send_text` и `needs_reply=true` -> живой, лаконичный и точный ответ кандидата от 1-го лица строго по `matched_qa_rules` и `resume_facts_used` (1-2 предложения; до 3 при развёрнутом тех. вопросе), отвечающий ровно на `question_dimension`, БЕЗ повтора уже сказанного в истории переписки; иначе `""`.

Ответь строго валидным JSON:
{{
  "is_rejection": true/false,
  "is_canned_ack": true/false,
  "is_interview_or_meeting": true/false,
  "form_url": "точная ссылка на внешнюю форму/анкету из сообщения или null",
  "is_unknown_question": true/false,
  "has_question": true/false,
  "question_summary": "суть сообщения / вопроса",
  "question_dimension": "какой именно аспект/действие запрашивается",
  "matched_qa_rules": ["QA#N: суть правила/факта"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "даты и факты из резюме или пустая строка",
  "draft_check": "проверка выполнения правил Q&A и полноты ответа",
  "needs_reply": true/false,
  "action_type": "click_option" | "send_text",
  "selected_option": "точный текст варианта или null",
  "reply_text": "текст ответа или пустая строка"
}}"""

    prompt = f"""ТЕКУЩИЙ ЧАТ HH.RU:
Мы общаемся с работодателем в чате hh.ru по вакансии: "{vacancy_title}" в компании "{company}".

{history_section}
Новые (непрочитанные / последние) входящие сообщения от работодателя / рекрутера / бота компании:
\"\"\"
{incoming_messages_text.strip()}
\"\"\"
{options_instruction}
"""
    try:
        resp = safe_chat_completion(client,
            model=model_name,
            task_name="hh_chat_analysis",
            messages=[
                {"role": "system", "content": hh_chat_system},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=1600
        )
        content = resp.choices[0].message.content or ""
        reasoning = getattr(resp.choices[0].message, "reasoning_content", "") or ""
        data = parse_general_json(content) or parse_general_json(reasoning)
        if data and isinstance(data, dict):
            if data.get("is_rejection") or (data.get("is_canned_ack") and not data.get("has_question")):
                data["needs_reply"] = False
                data["action_type"] = "send_text"
                data["selected_option"] = None
                data["reply_text"] = ""
            elif data.get("is_interview_or_meeting") and not data.get("needs_reply"):
                data["action_type"] = "send_text"
                data["selected_option"] = None
                data["reply_text"] = ""
            elif clean_options and data.get("needs_reply"):
                sel = data.get("selected_option")
                matched_opt = None

                if sel and str(sel).strip().lower() not in ("null", "none"):
                    sel_clean = str(sel).strip().strip('"\'`')
                    sel_clean_lower = sel_clean.lower()
                    for opt in clean_options:
                        if opt.strip().lower() == sel_clean_lower:
                            matched_opt = opt
                            break
                    if not matched_opt:
                        for opt in clean_options:
                            if sel_clean_lower.rstrip('.,!?:;') == opt.strip().lower():
                                matched_opt = opt
                                break

                if not matched_opt and data.get("reply_text"):
                    rep_clean = str(data["reply_text"]).strip().strip('"\'`')
                    rep_clean_lower = rep_clean.lower()
                    for opt in clean_options:
                        if opt.strip().lower() == rep_clean_lower:
                            matched_opt = opt
                            break
                    if not matched_opt:
                        for opt in clean_options:
                            if rep_clean_lower.rstrip('.,!?:;') == opt.strip().lower():
                                matched_opt = opt
                                break

                if not matched_opt and data.get("reply_text"):
                    try:
                        q_for_match = (data.get("question_summary") or incoming_messages_text[:280]).strip()
                        match_prompt = (
                            "В чате с работодателем/ботом доступны готовые кнопки ответа:\n"
                            f"{json.dumps(clean_options, ensure_ascii=False)}\n\n"
                            f"Вопрос работодателя: \"{q_for_match}\"\n"
                            f"Сформированный подробный ответ кандидата (по базе Q&A и резюме): \"{data['reply_text']}\"\n\n"
                            "Выбери кнопку ТОЛЬКО в том случае, если:\n"
                            "1) вопрос является закрытым/выбором (например Да/Нет, формат, стаж), И\n"
                            "2) кнопка ПОЛНОСТЬЮ и БЕЗ ПОТЕРИ СМЫСЛА заменяет ответ кандидата (например, «только удалённый формат» на вопрос «готовы ли к офису?» -> кнопка «Нет»).\n\n"
                            "Верни null в случаях:\n"
                            "- Если работодатель задал открытый/технический вопрос (про опыт с технологиями, задачи, проекты, архитектуру), а кнопка — общая отписка вроде «У меня есть профильный опыт» или «Здравствуйте!» (тогда нужно отправить подробный текстовый ответ!).\n"
                            "- Если ответ кандидата — отказ/возражение, а среди кнопок нет варианта отказа.\n"
                            "Ответь строго JSON: {\"selected_option\": \"точный текст кнопки или null\"}"
                        )
                        m_resp = safe_chat_completion(
                            client,
                            model=model_name,
                            task_name="hh_chat_option_match",
                            messages=[{"role": "user", "content": match_prompt}],
                            temperature=0.0,
                            max_tokens=120,
                        )
                        m_raw = (m_resp.choices[0].message.content or "").strip()
                        m_data = parse_general_json(m_raw)
                        m_sel = m_data.get("selected_option") if isinstance(m_data, dict) else None
                        if m_sel and str(m_sel).strip().lower() not in ("null", "none"):
                            m_clean = str(m_sel).strip().strip('"\'`').lower().rstrip('.,!?:;')
                            for opt in clean_options:
                                if opt.strip().lower() == m_clean:
                                    matched_opt = opt
                                    break
                    except Exception:
                        pass

                if matched_opt:
                    data["selected_option"] = matched_opt
                    data["action_type"] = "click_option"
                    data["reply_text"] = matched_opt
                else:
                    data["selected_option"] = None
                    data["action_type"] = "send_text"

            if data.get("needs_reply") and data.get("reply_text"):
                if auto_learn:
                    log_question_to_queue(incoming_messages_text[:200], data["reply_text"], source="hh_chat_reply")
                    if data.get("covered_by_existing_qa") is not True:
                        try:
                            q_for_learn = (data.get("question_summary") or incoming_messages_text[:300]).strip()
                            auto_learn_and_save_qa_answer(
                                client,
                                model_name,
                                q_for_learn,
                                data["reply_text"],
                                candidate_cfg=cand,
                                qa_cfg=qa_cfg,
                                chosen_option=data.get("selected_option"),
                            )
                        except Exception:
                            pass
            return data
    except Exception as e:
        print(f"Ошибка вызова LLM для анализа чата: {e}")

    return {
        "is_rejection": False,
        "is_canned_ack": True,
        "is_interview_or_meeting": False,
        "is_unknown_question": False,
        "has_question": False,
        "question_summary": "Сбой анализа LLM (нейтральный статус)",
        "needs_reply": False,
        "reply_text": "",
        "form_url": None,
        "llm_error": True,
    }


def analyze_and_reply_telegram_chat(
    client,
    model_name: str,
    chat_title: str,
    chat_handle: str,
    peer_type: str,
    incoming_messages_text: str,
    full_chat_text: str = "",
    resume_text: str = "",
    qa_cfg: Any = None,
    candidate_cfg: Optional[dict] = None,
    auto_learn: bool = True,
) -> dict:
    """
    Семантический анализ личного чата или группы Telegram:
    1. Определяет, относится ли чат/обращение к рабочим моментам (вакансии, найм, собеседования, стек, условия).
    2. Проверяет, адресовано ли новое сообщение лично соискателю с вопросом/просьбой
       (в личном чате — любой входящий вопрос собеседника; в группе — reply на сообщение кандидата, @упоминание,
        обращение по имени или прямое продолжение личного диалога с кандидатом).
    3. Формирует естественный ответ строго по резюме и базе qa_answers.json, учитывая предыдущую переписку,
       чтобы не повторять уже отправленные фразы, компании, приветствия и факты.
    """
    if not incoming_messages_text or not incoming_messages_text.strip():
        return {
            "is_work_related": False,
            "is_addressed_to_me": False,
            "is_rejection": False,
            "is_canned_ack": True,
            "is_interview_or_meeting": False,
            "is_unknown_question": False,
            "has_question": False,
            "addressed_msg_id": None,
            "question_summary": "",
            "reason": "Нет новых входящих сообщений",
            "needs_reply": False,
            "reply_text": "",
        }

    cand = candidate_cfg or get_candidate_profile()
    if not qa_cfg or not isinstance(qa_cfg, dict) or not qa_cfg.get("answers"):
        qa_cfg = load_qa_answers()

    meta_text = f"{chat_title or ''} {chat_handle or ''}"
    lang, dossier, qa_context, loc_instructions = _build_chat_language_and_location_context(
        incoming_text=incoming_messages_text,
        meta_text=meta_text,
        cand=cand,
        resume_text=resume_text,
        qa_cfg=qa_cfg,
    )

    cand_name_ru = _clean_cand_val(cand, "name", "name_en") or "Соискатель"
    cand_name_en = _clean_cand_val(cand, "name_en", "name") or cand_name_ru
    cand_tg = _clean_cand_val(cand, "telegram")
    cand_title_tg = _clean_cand_val(cand, "title")
    cand_tg_desc = f"{cand_name_ru}, {cand_title_tg}" if cand_title_tg else cand_name_ru
    id_parts = [p for p in dict.fromkeys([cand_name_ru, cand_name_en, cand_tg]) if p]
    id_str = ", ".join(id_parts) or "Соискатель"
    first_names = list(dict.fromkeys([p.split()[0] for p in [cand_name_ru, cand_name_en] if p and p.split()]))
    first_names_hint = " / ".join(first_names) if first_names else "имени кандидата"
    tg_nick_hint = f"ника ({cand_tg}) или " if cand_tg else ""

    history_clean = (full_chat_text or "").strip()
    if len(history_clean) > 4500:
        history_clean = "..." + history_clean[-4497:]

    if history_clean:
        history_section = (
            "ИСТОРИЯ ПРЕДЫДУЩЕЙ ПЕРЕПИСКИ В ЭТОМ ЧАТЕ (что [Вы] и собеседники уже писали ранее):\n"
            '"""\n'
            f"{history_clean}\n"
            '"""\n\n'
            "КРИТИЧЕСКИ ВАЖНЫЕ ПРАВИЛА ЖИВОГО ДИАЛОГА (АНТИ-ПОВТОР И АНТИ-ШАБЛОН):\n"
            "1. ОБЯЗАТЕЛЬНО прочитай всё, что [Вы] уже отправили выше (приветствия, опыт, компании, стек, зарплату, ссылки).\n"
            "2. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО повторять уже написанные ранее фразы, приветствия («Здравствуйте!» / «Добрый день!» если уже здоровались), названия прошлых компаний из резюме, списки технологий или цифры, если в новом вопросе не попросили уточнить именно это.\n"
            "3. Если собеседник продолжает уже начатый разговор — отвечай сразу и строго по сути нового вопроса (1–3 коротких предложения, как живой разработчик в Telegram), без повторной самопрезентации.\n"
        )
    else:
        history_section = (
            "ИСТОРИЯ ПРЕДЫДУЩЕЙ ПЕРЕПИСКИ: предыдущих сообщений в истории нет (начало диалога).\n"
            "Отвечай естественно, вежливо и кратко (1–3 предложения), без шаблонных канцеляризмов.\n"
        )

    is_group = (peer_type == "group")
    if is_group:
        address_rules = f"""ТИП ЧАТА: ГРУППА Telegram («{chat_title}», @{chat_handle}).
ИДЕНТИФИКАТОРЫ СОИСКАТЕЛЯ («Я»): {id_str}; сообщения самого соискателя помечены [Вы].
ПРАВИЛА ДЛЯ ГРУППЫ (ОЧЕНЬ СТРОГО!):
- "is_addressed_to_me": true ТОЛЬКО если в новых сообщениях есть ПРЯМОЕ ЛИЧНОЕ обращение именно к соискателю:
  * прямой ответ/цитата на сообщение [Вы] (пометка [в ответ на ваше сообщение ...]), ИЛИ
  * прямое упоминание {tg_nick_hint}обращение по имени ({first_names_hint}) с вопросом/просьбой, ИЛИ
  * рекрутер/тимлид в небольшом рабочем чате найма прямо задаёт следующий вопрос по диалогу с [Вы].
- "is_addressed_to_me": false, если сообщение адресовано всей группе («коллеги», «ищем разработчика», «подскажите кто-нибудь»), другому участнику группы, или это общая публикация вакансии/обсуждение в чате."""
    else:
        address_rules = f"""ТИП ЧАТА: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 Telegram с «{chat_title}» (@{chat_handle}).
ИДЕНТИФИКАТОРЫ СОИСКАТЕЛЯ («Я»): {id_str}; сообщения соискателя помечены [Вы].
ПРАВИЛА ДЛЯ ЛИЧНОГО ЧАТА:
- Поскольку это переписка 1-на-1, входящее сообщение от собеседника направлено соискателю ("is_addressed_to_me": true), если только это не явная массовая рассылка/реклама/пересланный пост канала без обращения."""

    tg_chat_system = f"""Ты строгий семантический анализатор рабочих переписок в Telegram и интеллектуальный ассистент соискателя работы ({cand_tg_desc}). Строго выполняй правила и директивы из базы знаний кандидата. Всегда отвечай только валидным JSON.

{dossier}

СТРОЖАЙШИЕ ПРАВИЛА ПО ЛОКАЦИИ И КОНТАКТАМ:
{loc_instructions}

{qa_context}

ЗАДАЧА — ПРОАНАЛИЗИРУЙ ПЕРЕПИСКУ TELEGRAM В СООБЩЕНИИ ПОЛЬЗОВАТЕЛЯ И ВЕРНИ СТРОГО JSON (ВЫПОЛНЯЯ ШАГИ ЗАЗЕМЛЕНИЯ ДО `reply_text`):
1. "is_work_related" (bool): Относится ли чат и новое сообщение к рабочим вопросам (вакансии, найм, собеседование, условия труда, стек, опыт, проекты, зарплата, сотрудничество)? Если это бытовой/личный разговор, спам, реклама или посторонняя тема — `false`.
2. "is_addressed_to_me" (bool): Есть ли прямое личное обращение к соискателю (с учётом типа чата)?
3. "is_rejection" (bool): Это явный отказ работодателя/рекрутера (позиция закрыта, не готовы продолжить)?
4. "is_canned_ack" (bool): Это просто подтверждение/реакция без вопроса и без ожидания ответа (например: «Спасибо, получил», «Хорошо, передам коллегам»)?
5. "is_interview_or_meeting" (bool): Предлагается ли согласовать конкретный слот/ссылку календаря для живого созвона (Calendly, выбор точного времени встречи), на который соискатель должен сам выбрать время в расписании? (Если просто спрашивают удобный способ связи, просят перейти в другой мессенджер или уточняют формат/условия — это обычный вопрос, ставь `false` и отвечай строго по Q&A!).
6. "is_unknown_question" (bool): Задан ли личный вопрос, ответа на который ВООБЩЕ нет ни в резюме, ни в базе Q&A, ни в переписке (например, личные документы, семейные обстоятельства)? Для технических вопросов, опыта, стажа по технологиям (включая отсутствие опыта), стека, зарплаты, локации, ИП/B2B, мессенджеров, тестовых заданий, ИИ-рекрутеров ответ ЕСТЬ -> `false`.
7. "has_question" (bool): Содержит ли обращение вопрос, запрос информации или предложение (включая переход в мессенджер/канал), ожидающее ответа кандидата?
8. "addressed_msg_id" (str или null): ID (`mid`) последнего сообщения, адресованного лично соискателю (если есть в заголовке сообщения `mid=...`), иначе `null`.
9. "question_summary" (str): Краткая суть обращения/вопроса (1 предложение).
10. "question_dimension" (str): Точный аспект или действие, которое запрашивается (например: срок/количество лет опыта с технологией, переход в мессенджер, зарплатная вилка).
11. "matched_qa_rules" (list[str]) и "covered_by_existing_qa" (bool): Просмотри ВСЕ пункты `[QA#...]` выше (особенно ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА СОИСКАТЕЛЯ) и выпиши номера и суть подходящих правил, запретов, директив и фактов (включая контакты, если правило требует предложить контакты). Поставь `"covered_by_existing_qa": true`, если ответ уже покрыт базой Q&A или фактами резюме (новая карточка Q&A не нужна), иначе `false`.
12. "resume_facts_used" (str): Точные факты и даты из резюме (с расчётом срока относительно СЕГОДНЯШНЕЙ ДАТЫ из досье) или отметка об отсутствии технологии в резюме; иначе `""`.
13. "draft_check" (str): Короткая проверка ПЕРЕД написанием `reply_text`:
    - Если в `matched_qa_rules` есть запрет, отказ или мета-инструкция (например, «предложи известные контакты соискателя из базы знаний») — строго выполни её, подставив реальные контакты/данные соискателя. НЕ соглашайся вопреки Q&A и НЕ копируй саму инструкцию дословно!
    - Если спрашивают СРОК / СКОЛЬКО ЛЕТ / КАК ДОЛГО — обязательно укажи конкретный срок (по датам резюме или Q&A) либо честно сообщи, что коммерческого опыта с этой технологией нет (0 лет). НЕ отвечай только количеством проектов и НЕ копируй смежную запись Q&A вслепую!
14. "reason" (str): Краткое обоснование решения (1 предложение).
15. "needs_reply" (bool): Нужно ли отправить ответ прямо сейчас?
   - `true` ТОЛЬКО если `is_work_related == true` И `is_addressed_to_me == true` И `has_question == true` И `is_rejection == false` И `is_canned_ack == false` И (`is_interview_or_meeting == false` И `is_unknown_question == false`).
   - Иначе `false`.
16. "reply_text" (str): Если `needs_reply == true`, напиши естественный, точный и лаконичный ответ от 1-го лица строго по `matched_qa_rules` и `resume_facts_used`, отвечающий ровно на `question_dimension` и **обязательно учитывая уже отправленные сообщения [Вы]**, чтобы не повторять одни и те же фразы и факты. Иначе `""`.

Формат ответа:
{{
  "is_work_related": true/false,
  "is_addressed_to_me": true/false,
  "is_rejection": true/false,
  "is_canned_ack": true/false,
  "is_interview_or_meeting": true/false,
  "is_unknown_question": true/false,
  "has_question": true/false,
  "addressed_msg_id": "id или null",
  "question_summary": "краткая суть",
  "question_dimension": "какой именно аспект/действие запрашивается",
  "matched_qa_rules": ["QA#N: суть правила/факта"],
  "covered_by_existing_qa": true/false,
  "resume_facts_used": "даты и факты из резюме или пустая строка",
  "draft_check": "проверка выполнения правил и полноты ответа",
  "reason": "краткое обоснование",
  "needs_reply": true/false,
  "reply_text": "текст ответа или пустая строка"
}}"""

    prompt = f"""ДАННЫЕ ПЕРЕПИСКИ В TELEGRAM:
{address_rules}

{history_section}
НОВЫЕ ВХОДЯЩИЕ СООБЩЕНИЯ (пришли после последнего ответа [Вы] или ожидают оценки):
\"\"\"
{incoming_messages_text.strip()}
\"\"\"
"""
    try:
        resp = safe_chat_completion(
            client,
            model=model_name,
            task_name="analyze_tg_chat",
            messages=[
                {
                    "role": "system",
                    "content": tg_chat_system,
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.15,
            max_tokens=2048,
        )
        choice = resp.choices[0]
        content = choice.message.content or ""
        reasoning = getattr(choice.message, "reasoning_content", "") or ""
        data = parse_general_json(content) or parse_general_json(reasoning)
        if isinstance(data, dict) and "needs_reply" in data:
            is_work = bool(data.get("is_work_related"))
            is_to_me = bool(data.get("is_addressed_to_me"))
            is_rej = bool(data.get("is_rejection"))
            is_ack_only = bool(data.get("is_canned_ack")) and not bool(data.get("has_question"))
            is_manual_gate = bool(data.get("is_interview_or_meeting")) or bool(data.get("is_unknown_question"))

            if not is_work or not is_to_me or is_rej or is_ack_only or (is_manual_gate and not data.get("needs_reply")):
                data["needs_reply"] = False
                data["reply_text"] = ""
            elif data.get("needs_reply") and not (data.get("reply_text") or "").strip():
                data["needs_reply"] = False

            if auto_learn and data.get("needs_reply") and data.get("reply_text"):
                if data.get("covered_by_existing_qa") is not True:
                    try:
                        q_for_learn = (data.get("question_summary") or incoming_messages_text[:300]).strip()
                        auto_learn_and_save_qa_answer(
                            client,
                            model_name,
                            q_for_learn,
                            data["reply_text"],
                            candidate_cfg=cand,
                            qa_cfg=qa_cfg,
                        )
                    except Exception:
                        pass
            return data
        print(f"Не удалось распарсить JSON анализа Telegram-чата (finish={choice.finish_reason}, content={content[:150]!r}, reasoning_len={len(reasoning)})")
    except Exception as e:
        print(f"Ошибка LLM при анализе Telegram-чата: {e}")

    return {
        "is_work_related": False,
        "is_addressed_to_me": False,
        "is_rejection": False,
        "is_canned_ack": False,
        "is_interview_or_meeting": False,
        "is_unknown_question": False,
        "has_question": False,
        "addressed_msg_id": None,
        "question_summary": "Сбой анализа LLM (нейтральный статус)",
        "reason": "Сбой анализа LLM — оставлено для повторной проверки",
        "needs_reply": False,
        "reply_text": "",
        "llm_error": True,
    }


def generate_followup_reminder(client, model_name, vacancy_title, company, days_elapsed=7):
    """
    Формирует корректное, вежливое напоминание соискателя
    о ранее отправленном резюме / отклике, если прошла неделя или более.
    """
    cand = get_candidate_profile()
    name = _clean_cand_val(cand, "name", "name_ru", "name_en") or "соискатель"
    role = _clean_cand_val(cand, "title")
    who = f"{name} ({role})" if role else name

    prompt = f"""Ты — {who}.
Ты откликнулся на вакансию "{vacancy_title}" в компании "{company}" {days_elapsed} дней назад, но ответа пока нет.
Сформируй вежливое, лаконичное деловое напоминание о своем резюме (1-2 предложения) для чата hh.ru.
Уточни, удалось ли ознакомиться с резюме, и вырази готовность ответить на любые вопросы.
Без лишних вступлений, уверенно и профессионально.
Напиши ТОЛЬКО текст сообщения без кавычек и пояснений."""

    try:
        resp = safe_chat_completion(client,
            model=model_name,
            task_name="generate_followup_reminder",
            messages=[
                {"role": "system", "content": "Ты профессиональный соискатель. Пиши кратко, вежливо и по существу."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.3,
            max_tokens=150
        )
        content = resp.choices[0].message.content or ""
        txt = content.strip().strip('"').strip("'")
        if txt and len(txt) > 15:
            return txt
    except Exception as e:
        print(f"Ошибка генерации напоминания через LLM: {e}")

    return f"Здравствуйте! Подскажите, пожалуйста, удалось ли вам ознакомиться с моим резюме на позицию {vacancy_title}? Буду рад обратной связи и готов ответить на любые интересующие вопросы."


def analyze_linkedin_vacancy(client, model_name, vacancy_title, company_name, vacancy_text, resume_text, candidate_cfg=None):
    """
    Оценка вакансии LinkedIn через общий двухшаговый пайплайн (Подход А):
    - classify_vacancy_market() проверяет, российская ли это компания внутри РФ или зарубежная/релокационная вакансия.
    - При international_or_relocation вызывается _score_international_vacancy() с 4 осями и готовым EN-промптом.
    - При rf_domestic вызывается _score_rf_domestic_vacancy() с обогащением полей для лога LinkedIn.
    """
    raw_text = f"{vacancy_title or ''} {vacancy_text or ''}".strip()
    fallback_lang = _detect_fallback_language(raw_text)

    if len(raw_text) < 20:
        return {
            "fit_score": None,
            "is_error": True,
            "language": fallback_lang,
            "match_level": "НЕ ОЦЕНЕНО",
            "verdict": "Слишком короткий текст для анализа вакансии",
            "cover_letter": "",
            "llm_stats": {"model": model_name, "time_sec": 0.01, "speed_tok_s": 0, "tokens": 0},
        }

    market_info = classify_vacancy_market(client, model_name, vacancy_title, company_name, vacancy_text)
    if market_info.get("is_error") or not market_info.get("market_scope"):
        return {
            "fit_score": None,
            "is_error": True,
            "language": market_info.get("language") or fallback_lang,
            "market_scope": None,
            "match_level": "НЕ ОЦЕНЕНО",
            "verdict": market_info.get("reason") or "Сбой LLM при классификации рынка вакансии LinkedIn",
            "cover_letter": "",
            "llm_stats": market_info.get("llm_stats") or {"model": model_name, "time_sec": 0.0, "speed_tok_s": 0, "tokens": 0},
        }

    vac_lang = market_info.get("language") or fallback_lang
    if market_info["market_scope"] == "rf_domestic":
        res = _score_rf_domestic_vacancy(
            client, model_name, vacancy_title, company_name, vacancy_text, resume_text, vac_lang, market_info
        )
        if res.get("is_error") or res.get("fit_score") is None:
            res.setdefault("match_level", "НЕ ОЦЕНЕНО")
            return res
        sc = int(res.get("fit_score") or 5)
        is_target = res.get("is_target_stack", res.get("is_primary_stack", True))
        res.setdefault(
            "match_level",
            "ИДЕАЛЬНО (9-10/10)" if sc >= 9 else (
                "ХОРОШО (7-8/10)" if sc >= 7 else (
                    "СОМНИТЕЛЬНО (5-6/10)" if sc >= 5 else "НЕ ПОДХОДИТ (1-4/10)"
                )
            ),
        )
        res.setdefault("stack_verdict", "Целевой стек" if is_target else "Стек не совпадает")
        res.setdefault("work_format", "rf_domestic")
        res.setdefault("work_format_desc", "Российская компания (рынок РФ)")
        res.setdefault("relocation_desc", "Релокация за рубеж и виза не требуются (РФ)")
        res.setdefault("has_visa_or_citizenship_barrier", False)
        res.setdefault("english_and_local_lang_ok", True)
        res.setdefault("is_russian_friendly", True)
        res.setdefault("russian_bonus_desc", "Российская компания")
        return res

    return _score_international_vacancy(
        client,
        model_name,
        vacancy_title,
        company_name,
        vacancy_text,
        resume_text,
        candidate_cfg=candidate_cfg,
        vac_lang=vac_lang,
        market_info=market_info,
    )

def llm_extract_recruiter_contacts(
    client,
    model_name: str,
    page_url: str = "",
    page_title: str = "",
    content_text: str = "",
    links: list = None,
    candidate_cfg: dict = None,
    vacancy_title: str = "",
    company: str = ""
) -> list[dict]:
    """
    Нейросетевой экстрактор контактов рекрутера:
    Анализирует текст страницы/модального окна и список интерактивных ссылок/кнопок DOM.
    Определяет реальные контакты рекрутера и классифицирует их СТРОГО по типу сети (network):
      - telegram: личный контакт/юзернейм рекрутера в Telegram (@username, t.me/username или URL редиректа)
      - email: почта рекрутера или компании для резюме
      - external_apply: прямая ссылка на внешнюю форму отклика (career.habr.com, hh.ru, ATS работодателя)
      - linkedin: профиль рекрутера или пост в LinkedIn
      - whatsapp: WhatsApp контакт
      - phone: телефон
      - other: другие сети

    Исключает:
      - контакты соискателя (email/telegram кандидата)
      - общую техподдержку платформы, правила, ботов автопостинга
      - путаницу между Email и Telegram (email никогда не классифицируется как Telegram)
    """
    if not candidate_cfg:
        candidate_cfg = get_candidate_profile()

    own_ids = get_candidate_own_identifiers(candidate_cfg)
    cand_ph = _clean_cand_val(candidate_cfg, "phone", "phone_ru", "phone_en", "phone_international")
    cand_name = own_ids["name_ru"] or own_ids["name_en"]
    cand_em_str = ", ".join(sorted(own_ids["emails"])) or own_ids["email"]
    cand_tg_str = ", ".join(f"@{t}" for t in sorted(own_ids["telegrams"])) or own_ids["telegram"]
    cand_summary = (
        f"- Имя соискателя: {cand_name or 'не указано'}\n"
        f"- Email соискателя: {cand_em_str or 'не указан'}\n"
        f"- Telegram соискателя: {cand_tg_str or 'не указан'}\n"
        f"- Телефон соискателя: {cand_ph or 'не указан'}"
    )

    formatted_links_list = []
    if links:
        seen_hrefs = set()
        for lk in links:
            if isinstance(lk, dict):
                href = (lk.get("href") or "").strip()
                txt = (lk.get("text") or "").strip()
            elif isinstance(lk, (list, tuple)) and len(lk) >= 2:
                txt = str(lk[0]).strip()
                href = str(lk[1]).strip()
            elif isinstance(lk, str):
                href = lk.strip()
                txt = ""
            else:
                continue

            if not href or href in seen_hrefs:
                continue
            h_low = href.lower()
            if any(bad in h_low for bad in ["javascript:", "mailto:?", "#", ".png", ".jpg", ".jpeg", ".svg", ".css", ".js", "favicon", "fonts.google", "hirify_support_bot", "support-link"]):
                continue
            seen_hrefs.add(href)
            label = txt if txt else href
            formatted_links_list.append(f"- [{label}]({href})")
            if len(formatted_links_list) >= 80:
                break
    formatted_links = "\n".join(formatted_links_list) if formatted_links_list else "(ссылки не предоставлены)"

    trimmed_content = (content_text or "").strip()
    if not trimmed_content:
        trimmed_content = "(текст страницы отсутствует или пуст)"

    prompt = f"""Ты экспертный AI-ассистент по глубокому семантическому анализу страниц вакансий, извлечению контактов и определению статуса отклика.
Наша цель — определить, как соискатель может подать отклик на данную вакансию, и найти ВСЕ реальные контакты рекрутера / работодателя.

КОНТЕКСТ ВАКАНСИИ:
URL страницы: {page_url}
Заголовок: {page_title}
Вакансия: {vacancy_title or "Не указано"}
Компания: {company or "Не указано"}

ТЕКСТ СТРАНИЦЫ / МОДАЛЬНОГО ОКНА:
{trimmed_content}

ИНТЕРАКТИВНЫЕ ЭЛЕМЕНТЫ И ССЫЛКИ:
{formatted_links}

КОНТАКТЫ СОИСКАТЕЛЯ (СТРОГО ЗАПРЕЩЕНО ВКЛЮЧАТЬ В ОТВЕТ! ЭТО ДАННЫЕ КАНДИДАТА):
{cand_summary}

ТВОЯ ЗАДАЧА:
1. Оценить доступность отклика (page_status):
   - "ready_to_apply": контакты рекрутера найдены или доступна форма отклика.
   - "modal_action_required": контакты пока скрыты за всплывающим предупреждением / дисклеймером (например, предупреждение о мошенниках, подтверждение рисков, согласие) или на экране есть кнопка для их раскрытия (например: «Показать контакты», «Понятно, показать контакты», «Я понимаю риски», «Продолжить»), БЕЗ прямого требования оплатить подписку.
   - "paywall_required": для просмотра контактов или отклика ПРЯМО требуется платная подписка / покупка тарифа платформы (например, в тексте прямо написано «Hirify Plus», «доступно по подписке Plus», «оформите тариф», «LinkedIn Premium», «HeadHunter Премиум»).
     ВНИМАНИЕ: Ставь "paywall_required" ТОЛЬКО если в тексте прямо сказано про оплату, платный тариф или подписку Plus/Premium! Если на странице просто предупреждение о мошенниках или кнопка «Показать контакты» без упоминания подписки Plus/оплаты — это НЕ "paywall_required", ставь "modal_action_required"!
   - "no_contacts_available": вакансия открыта, модалки подтверждения нет, но контактов нет и формы нет.

2. Проверить наличие прямой внутренней формы отклика (has_internal_form):
   - true, если прямо на странице/в окне есть поле ввода сопроводительного письма (textarea) и кнопка отправки отклика.

3. Извлечь и классифицировать ВСЕ прямые каналы связи рекрутера / работодателя (contacts):
   - "telegram": личный контакт/юзернейм рекрутера в Telegram (@username, ссылка https://t.me/username или прямая ссылка-редирект на Telegram).
   - "email": прямой адрес электронной почты рекрутера / HR / компании для отправки резюме (например, hr@company.com, jobs@corp.ru).
   - "external_apply": прямая внешняя ссылка для подачи заявки/отклика на вакансию (ссылка на career.habr.com, hh.ru, карьерный сайт компании, форму на сайте работодателя, ATS Greenhouse, Lever, Ashby, Workday и т.п.). В "account" обязательно укажи ПОЛНЫЙ URL (href).
   - "linkedin": профиль рекрутера или ссылка на вакансию в LinkedIn.
   - "whatsapp": номер телефона или ссылка wa.me для связи.
   - "phone": прямой телефон для связи.
   - "other": другие каналы.

СЕМАНТИЧЕСКАЯ ФИЛЬТРАЦИЯ СЛУЖЕБНЫХ БОТОВ, ПОДДЕРЖКИ И СОЦСЕТЕЙ КАНАЛА (is_service_support_or_bot):
- Если контакт или ссылка является службой технической поддержки сайта-агрегатора (например, бот жалоб на битые ссылки t.me/hirify_support_bot, support@hirify.me, feedback, no-reply), ботом автопостинга или новостным каналом, а НЕ личным контактом рекрутера работодателя — ОБЯЗАТЕЛЬНО установи "is_service_support_or_bot": true!
- СТРОГО ИСКЛЮЧАЙ ссылки на сообщества и соцсети самого Telegram-канала / агрегатора (например, vk.com/job_java, youtube.com, dzen.ru, ok.ru, instagram.com, ссылки в подвале поста «Наш ВК», «Подписаться на канал», «Больше вакансий в ...») — это НЕ "external_apply" и НЕ контакт рекрутера (ставь "is_service_support_or_bot": true).
- Для настоящих контактов рекрутера и ссылок отклика на конкретную вакансию установи "is_service_support_or_bot": false.

ЗАПРЕТ НА МЕССЕНДЖЕР MAX:
- СТРОГО ИСКЛЮЧАТЬ любые ссылки и предложения взаимодействия с мессенджером MAX (max.ru / *.max.ru, "мессенджер MAX", "приложение MAX"). У кандидата нет возможности установить данный мессенджер, поэтому любые ссылки на max.ru НЕ являются контактом и НЕ являются external_apply (не включай их в contacts).

Верни ответ СТРОГО в формате JSON:
{{
  "page_status": "ready_to_apply" | "modal_action_required" | "paywall_required" | "no_contacts_available",
  "paywall_reason": "краткое объяснение если требуется платная подписка, иначе null",
  "has_internal_form": true | false,
  "contacts": [
    {{
      "network": "telegram" | "email" | "external_apply" | "linkedin" | "whatsapp" | "phone" | "other",
      "account": "наименование аккаунта / чистый email / полный URL ссылки / телефон",
      "recruiter_name": "имя или должность рекрутера если есть, иначе null",
      "is_service_support_or_bot": false,
      "reasoning": "кратко (1 предложение) почему этот контакт относится к рекрутеру или работодателю"
    }}
  ]
}}
"""
    try:
        response = safe_chat_completion(
            client,
            model=model_name,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=600,
            task_name="extract_contacts"
        )
        raw_text = response.choices[0].message.content or ""
        parsed = parse_general_json(raw_text)
        if parsed and isinstance(parsed, dict):
            return parsed
        elif parsed and isinstance(parsed, list):
            return {
                "page_status": "ready_to_apply",
                "paywall_reason": "",
                "has_internal_form": False,
                "contacts": parsed
            }
        return {
            "page_status": "no_contacts_available",
            "paywall_reason": "",
            "has_internal_form": False,
            "contacts": []
        }
    except Exception as e:
        print(f"Ошибка при LLM-извлечении контактов рекрутера: {e}")
        return {
            "page_status": "no_contacts_available",
            "paywall_reason": f"Ошибка LLM: {e}",
            "has_internal_form": False,
            "contacts": []
        }

def organize_extracted_contacts(contacts_data, candidate_cfg: dict = None) -> dict:
    """
    Нормализует и раскладывает извлеченные нейросетью контакты по категориям:
    telegrams, emails, external_urls, other.
    Гарантирует защиту от кандидатов-дубликатов, путаницы сетей и фильтрацию служебных ботов.
    """
    if not candidate_cfg:
        candidate_cfg = get_candidate_profile()

    page_status = "ready_to_apply"
    paywall_reason = ""
    has_internal_form = False
    contacts_list = []

    if isinstance(contacts_data, dict):
        page_status = contacts_data.get("page_status", "ready_to_apply")
        paywall_reason = contacts_data.get("paywall_reason", "")
        has_internal_form = contacts_data.get("has_internal_form", False)
        contacts_list = contacts_data.get("contacts", [])
    elif isinstance(contacts_data, list):
        contacts_list = contacts_data

    own_ids = get_candidate_own_identifiers(candidate_cfg)
    candidate_emails = set(own_ids["emails"])
    candidate_tgs = set(own_ids["telegrams"])

    telegrams = []
    emails = []
    external_urls = []
    other = []

    for item in (contacts_list or []):
        if not isinstance(item, dict):
            continue
        if item.get("is_service_support_or_bot") is True:
            continue

        net = (item.get("network") or "").lower().strip()
        acc = (item.get("account") or "").strip()
        if not acc:
            continue

        if "max.ru" in acc.lower():
            continue

        if net == "telegram":
            if acc.lower().startswith("mailto:"):
                acc = acc.split(":", 1)[1]
                net = "email"
            elif "@" in acc and "." in acc and not acc.startswith("@") and "t.me" not in acc and "/" not in acc:
                net = "email"

        if net == "telegram":
            clean_acc = acc
            if any(soc in clean_acc.lower() for soc in ["vk.com", "habr.com", "youtube.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com"]):
                other.append(item)
                continue
            if "t.me/" in clean_acc.lower() or "telegram.me/" in clean_acc.lower():
                raw_path = clean_acc.split("t.me/")[-1].split("telegram.me/")[-1].split("?")[0].strip("/")
                if not raw_path or "/" in raw_path or raw_path.startswith("+") or raw_path.lower().startswith("joinchat"):
                    other.append(item)
                    continue
                part = raw_path.lstrip("@")
                if part.lower() in candidate_tgs:
                    continue
                clean_acc = f"@{part}"
            elif clean_acc.startswith("http"):
                if clean_acc not in external_urls:
                    external_urls.append(clean_acc)
                continue
            else:
                clean_handle = clean_acc.lstrip("@").strip()
                if clean_handle.lower() in candidate_tgs:
                    continue
                clean_acc = f"@{clean_handle}"

            if clean_acc:
                u_check = clean_acc.replace("@", "").strip()
                u_low = u_check.lower()
                if not re.match(r'^[a-zA-Z0-9_]{4,32}$', u_check):
                    continue
                if u_low.endswith("_bot") or u_low.endswith("bot") or u_low.startswith("bot_"):
                    continue
                if any(stop in u_low for stop in ["support", "help", "feedback", "admin", "moderator", "service", "notice", "alert", "hirify"]):
                    continue

                if clean_acc not in telegrams:
                    telegrams.append(clean_acc)

        elif net == "email":
            clean_em = acc.replace("mailto:", "").split("?")[0].strip().lower()
            if "@" in clean_em and "." in clean_em:
                if clean_em not in candidate_emails and clean_em not in emails:
                    emails.append(clean_em)

        elif net in ["external_apply", "job_site", "website", "ats"]:
            acc_low = acc.lower()
            social_or_channel_domains = (
                "vk.com/", "ok.ru/", "youtube.com/", "youtu.be/", "instagram.com/",
                "facebook.com/", "dzen.ru/", "t.me/", "telegram.me/", "twitter.com/", "x.com/"
            )
            if any(dom in acc_low for dom in social_or_channel_domains) or acc_low.rstrip("/").endswith("vk.com"):
                other.append(item)
                continue
            if acc.startswith("http") and acc not in external_urls:
                external_urls.append(acc)

        else:
            other.append(item)

    return {
        "page_status": page_status,
        "paywall_reason": paywall_reason,
        "has_internal_form": has_internal_form,
        "telegrams": telegrams,
        "emails": emails,
        "external_urls": external_urls,
        "other": other,
        "contacts": contacts_list or []
    }

def llm_triage_telegram_posts(
    client,
    model_name: str,
    posts_batch: list,
    channel_label: str = ""
) -> dict:
    """
    Пакетная семантическая классификация сообщений Telegram через LLM (без эвристик):
    Принимает пачку сообщений и определяет, какие из них являются вакансиями/предложениями работы
    и подлежат передаче в модуль сопоставления резюме и вакансии (analyze_vacancy) или доп. проверке по внешней ссылке.
    """
    if not posts_batch:
        return {"is_error": False, "items": []}

    formatted_posts = []
    for item in posts_batch:
        idx = item.get("index")
        txt = (item.get("text") or "").strip()[:1400]
        sender = (item.get("sender") or "").strip()
        links = item.get("links") or []
        links_str = ", ".join(
            [f"{(lk.get('text') or '').strip()}: {lk.get('href')}" if isinstance(lk, dict) else str(lk) for lk in links[:8]]
        ) or "нет"
        formatted_posts.append(
            f"--- СООБЩЕНИЕ #{idx} ---\n"
            f"Автор: {sender or 'канал/не указан'}\n"
            f"Ссылки/кнопки: {links_str}\n"
            f"Текст:\n{txt}"
        )

    batch_body = "\n\n".join(formatted_posts)
    eff_cfg = _load_config_cached()
    cand_profile = eff_cfg.get("candidate") if isinstance(eff_cfg.get("candidate"), dict) else {}
    cand_role_hint = get_candidate_resume_title("ru", eff_cfg) or get_candidate_resume_title("en", eff_cfg) or _clean_cand_val(cand_profile, "title")
    cand_queries = [str(q).strip() for q in (eff_cfg.get("search_queries") or []) if str(q).strip()][:8]
    target_stack_hint = ", ".join(p for p in [cand_role_hint, ", ".join(cand_queries)] if p)
    stack_filter_clause = (
        f"целевой профиль кандидата: {target_stack_hint}; если в заголовке/анонсе явно указан совершенно чужой стек/роль, не связанный с этим профилем — ставь false, чтобы не ходить по лишней ссылке"
        if target_stack_hint
        else "если в заголовке/анонсе явно указан нецелевой стек/роль — ставь false"
    )
    triage_system = f"""Ты строгий семантический классификатор сообщений в IT-чатах и каналах Telegram. Всегда возвращай валидный JSON с полем items.
Для КАЖДОГО сообщения из пачки определи его смысл.

КРИТЕРИИ КЛАССИФИКАЦИИ:
1. "is_vacancy": true, ТОЛЬКО если сообщение является объявлением о вакансии, найме специалиста, поиске сотрудника в команду/проект (включая короткие анонсы со ссылкой на вакансию на внешнем сайте/hh/habr/ATS/форме).
   - "is_vacancy": false для:
     * резюме/самопрезентаций соискателей («ищу работу», «рассмотрю предложения», #резюме);
     * обычных обсуждений, вопросов в чате, комментариев, мемов, новостей, статей, подкастов, викторин, рекламы курсов/каналов/крипты/услуг.
2. "needs_external_fetch": true, ТОЛЬКО если "is_vacancy": true, в сообщении есть внешняя ссылка (http/https) на описание вакансии (НЕ ссылка на соцсеть/канал вроде vk.com или t.me), самого текста недостаточно для оценки требований, И при этом заголовок/анонс не противоречит профилю кандидата ({stack_filter_clause}). Во всех остальных случаях — false.
3. "title": краткое название должности (если это вакансия, иначе "").
4. "company": название компании или проекта (если упомянуто, иначе "").
5. "reason": 1 короткое предложение на русском языке, почему сообщение отнесено к вакансии или отброшено.

ВЕРНИ ОТВЕТ СТРОГО В ФОРМАТЕ JSON (массив по каждому сообщению из пачки):
{{
  "items": [
    {{
      "index": <целое число # сообщения>,
      "is_vacancy": <true/false>,
      "needs_external_fetch": <true/false>,
      "title": "<название вакансии или ''>",
      "company": "<название компании или ''>",
      "reason": "<краткое обоснование>"
    }}
  ]
}}"""

    prompt = f"""КАНАЛ / ЧАТ: {channel_label or 'Telegram'}

СООБЩЕНИЯ ДЛЯ АНАЛИЗА:
{batch_body}"""
    try:
        response = safe_chat_completion(
            client,
            model=model_name,
            messages=[
                {"role": "system", "content": triage_system},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=1200,
            task_name="telegram_batch_triage"
        )
        choice = response.choices[0]
        raw_text = (choice.message.content or "") or (getattr(choice.message, "reasoning_content", "") or "")
        parsed = parse_general_json(raw_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            return {"is_error": False, "items": parsed["items"]}
        if isinstance(parsed, list):
            return {"is_error": False, "items": parsed}
        return {"is_error": True, "items": [], "error": "LLM вернула некорректный JSON при пакетной классификации"}
    except Exception as e:
        print(f"[LLM Error in llm_triage_telegram_posts]: {e}")
        return {"is_error": True, "items": [], "error": str(e)}

def _truncate_clean(text: str, max_len: int) -> str:
    """Обрезает строку по границе предложения/запятой/пробела без обрубков на полуслове."""
    s = re.sub(r'\s+', ' ', str(text or "").strip().replace("\n", " "))
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    for sep in (". ", "; ", ", ", " "):
        pos = cut.rfind(sep)
        if pos >= int(max_len * 0.6):
            return cut[:pos].rstrip(" ,;:-") + ("." if sep == ". " else "")
    return cut.rstrip(" ,;:-")


def _clean_playbook_list(items: Any, max_items: int = 4, max_item_len: int = 240) -> List[str]:
    """Нормализует список строковых правил плейбука без временных data-agent-id."""
    if not isinstance(items, list):
        return []
    cleaned: List[str] = []
    for raw in items:
        s = _truncate_clean(str(raw or ""), max_item_len)
        if s and s.lower() not in ("none", "n/a", "-"):
            cleaned.append(s)
        if len(cleaned) >= max_items:
            break
    return cleaned


def distill_ats_playbook(
    client,
    model_name: str,
    target_domain: str,
    entry_url: str,
    final_url: str,
    trajectory_events: List[Dict[str, Any]],
    existing_playbook: Optional[Dict[str, Any]] = None,
    scope: str = "full",
    run_metrics: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Пост-аналитик траектории Universal ReAct Agent:
    извлекает из лога шагов, сбоев полей и наблюдений Vision компактный семантический плейбук
    для ускорения повторных проходов по тому же сайту/ATS (без привязки к временным DOM ID).
    """
    if not client or not trajectory_events:
        return None

    formatted_events: List[str] = []
    for ev in trajectory_events[-18:]:
        tag = "[PROGRESS]" if ev.get("is_progress") else "[NOOP/STEP]"
        meta = ev.get("element_meta")
        meta_str = ""
        if isinstance(meta, dict) and meta:
            meta_parts = [f"{k}={v!r}" for k, v in meta.items() if v]
            meta_str = f" | Element({', '.join(meta_parts[:6])})"
        elif isinstance(meta, list) and meta:
            ok_fields: List[str] = []
            fail_fields: List[str] = []
            for m in meta[:16]:
                if not isinstance(m, dict):
                    continue
                act_m = m.get("action", "fill")
                lbl_m = m.get("label") or m.get("type") or m.get("tag") or "field"
                status_m = m.get("status", "ok")
                if status_m == "fail":
                    val_hint = f" val={m.get('value_hint')!r}" if m.get("value_hint") else ""
                    err_hint = f" err={m.get('error')!r}" if m.get("error") else ""
                    fail_fields.append(f"{act_m}:{lbl_m}{val_hint}{err_hint}")
                else:
                    ok_fields.append(f"{act_m}:{lbl_m}" + ("(skip)" if status_m == "skip" else ""))
            parts_m = []
            if ok_fields:
                parts_m.append(f"OK=[{', '.join(ok_fields)}]")
            if fail_fields:
                parts_m.append(f"FAILED=[{'; '.join(fail_fields)}]")
            if parts_m:
                meta_str = " | " + " ".join(parts_m)

        state_delta = (
            f"form:{bool(ev.get('has_form_before'))}->{bool(ev.get('has_form_after'))}, "
            f"errs:{ev.get('errors_before', 0)}->{ev.get('errors_after', 0)}"
        )
        if ev.get("opened_new_tab"):
            state_delta += ", opened_new_tab=True"
        if ev.get("url_before") != ev.get("url_after") and ev.get("url_after"):
            state_delta += ", url_changed=True"
        if ev.get("confirmed_submission"):
            state_delta += ", SUBMISSION_CONFIRMED=True"

        thought_snip = str(ev.get("thought") or "").strip()
        thought_line = f"\n  Thought: {thought_snip[:160]}" if (thought_snip and (not ev.get("step_success", True) or ev.get("confirmed_submission"))) else ""
        res_limit = 360 if (not ev.get("step_success", True) or ev.get("action_type") == "batch_fill") else 180

        formatted_events.append(
            f"Step {ev.get('step')} {tag}: action={ev.get('action')} | {state_delta}{meta_str}"
            f"{thought_line}\n"
            f"  Result: {str(ev.get('result') or '')[:res_limit]}"
            + (f"\n  Vision: {str(ev.get('vision'))[:220]}" if ev.get("vision") else "")
        )

    existing_block = (
        json.dumps(existing_playbook, ensure_ascii=False)[:1400]
        if existing_playbook
        else "None"
    )

    metrics = run_metrics or {}
    steps_taken = metrics.get("steps_taken")
    prev_avg = metrics.get("prev_avg_steps")
    prev_last = metrics.get("prev_last_steps")
    prev_succ = metrics.get("prev_success_count")
    efficiency_lines: List[str] = []
    if steps_taken is not None:
        efficiency_lines.append(f"- Current run steps: {steps_taken} (outcome={metrics.get('outcome', scope)})")
    if prev_avg:
        cmp_hint = ""
        if str(metrics.get("outcome") or "").lower() == "fail":
            cmp_hint = (
                " -> WARNING: THIS RUN FAILED (outcome=fail) WHILE USING THE PREVIOUS PLAYBOOK! "
                "Audit every rule in PREVIOUS PLAYBOOK and REMOVE or FIX any misleading/harmful rule "
                "that caused skipped fields, skipped CV uploads, repeated clicks, or wasted steps!"
            )
        elif steps_taken and float(steps_taken) < float(prev_avg):
            cmp_hint = " -> CURRENT RUN WAS FASTER/MORE OPTIMAL! Keep its shorter path and drop obsolete slow rules."
        elif steps_taken and float(steps_taken) > float(prev_avg):
            cmp_hint = " -> CURRENT RUN TOOK MORE STEPS! Identify what caused extra steps/errors and fix/avoid it."
        efficiency_lines.append(f"- Previous runs: successes={prev_succ or 0}, avg_steps={prev_avg}, last_steps={prev_last or 0}{cmp_hint}")
    efficiency_block = "\n".join(efficiency_lines) if efficiency_lines else "- First recorded run on this site/ATS."

    scope_instruction = (
        "SCOPE IS 'navigation' ONLY (the agent revealed/opened the form, but final submission was NOT confirmed yet). "
        "Focus ONLY on navigation_steps (how to open the form) and avoid; leave submit_rule as empty string ''."
        if scope != "full"
        else "SCOPE IS 'full' (application submission was confirmed). Distill the shortest reliable end-to-end path: navigation_steps (ONLY if a button/link must be clicked before the form appears; leave [] for direct_form!), form_filling_rules (including required uploads, checkboxes, dropdowns, and fixes for any FAILED fields), submit_rule (including any loading/sending delay before confirmation), avoid (failed options, dead links, wasted scrolls/retries), and efficiency_notes."
    )

    prompt = f"""Analyze this web job-application trajectory on domain "{target_domain}" and extract/refine a reusable semantic playbook so future runs on the SAME site/ATS finish in minimal steps and avoid repeating errors.

ENTRY URL: {entry_url[:140]}
FINAL URL: {final_url[:140]}
{scope_instruction}

RUN EFFICIENCY METRICS:
{efficiency_block}

PREVIOUS PLAYBOOK FOR THIS SITE (merge and refine useful rules, drop outdated/wrong rules, keep what made runs faster):
{existing_block}

RECORDED TRAJECTORY:
{chr(10).join(formatted_events)}

RULES:
1. NEVER include temporary numeric element IDs (like id=14, [7]) because IDs change on every page! Refer to elements semantically by their visible label/text, tag/type, or URL pattern.
2. If the form is ALREADY open on the entry page (direct_form), set "navigation_steps": [] — NEVER put the Submit button in navigation_steps.
3. Pay special attention to any FAILED=[...] field errors, Vision observations (e.g. 'Отправляем...' loading state, validation errors, overlays), or [NOOP/STEP] retries: turn them into explicit rules in "form_filling_rules", "submit_rule", or "avoid" so the next run does NOT repeat them!
4. Keep every rule concise, concrete, and language-accurate (preserve exact visible button/label/option text observed).
5. CRITICAL ANTI-HARM RULE: NEVER advise skipping or ignoring a required field, consent checkbox, or CV/resume upload — even if a low-level DOM check logged a warning/failure! If Vision confirmed an upload or field succeeded despite a DOM warning, record that the upload/field IS required and works normally — NEVER write "skip upload", "proceed anyway without uploading", or "do not retry upload".
6. DYNAMIC REBUILD RULE: If changing a controlling dropdown/select (e.g., Country, Location, Category) dynamically changes or resets other form fields below it, explicitly instruct to select that controlling field FIRST before filling dependent fields.
7. MULTI-STEP WIZARDS: Cover the key requirements for EACH wizard step (Step 1, Step 2, Step 3, ...) concisely instead of spending all rules on Step 1 alone.

Respond strictly in valid JSON:
{{
  "site_pattern": "<short pattern: direct_form | vacancy_page_to_form | vacancy_page_to_new_tab | multi_step_wizard>",
  "navigation_steps": ["<concise rule to reach/open the form, or empty [] for direct_form>"],
  "form_filling_rules": ["<concise rule for fields, upload, combobox/dropdown format, consent checkbox>"],
  "submit_rule": "<concise rule for final submit button & post-submit wait/confirmation if observed, or ''>",
  "avoid": ["<specific failing option, dead-end link, or wasted action to avoid>"],
  "efficiency_notes": "<1 concise tip on minimal step count / optimal sequence, or ''>"
}}"""

    try:
        resp = safe_chat_completion(
            client=client,
            model=model_name,
            messages=[
                {"role": "system", "content": "You extract concise, reusable web-automation playbooks from execution logs. Return strictly valid JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=1200,
            task_name="ats_playbook_distill"
        )
        msg = resp.choices[0].message
        raw_text = (msg.content or "") or (getattr(msg, "reasoning_content", "") or "")
        parsed = parse_general_json(raw_text)
        if not isinstance(parsed, dict):
            return None

        playbook = {
            "site_pattern": _truncate_clean(str(parsed.get("site_pattern") or ""), 80),
            "navigation_steps": _clean_playbook_list(parsed.get("navigation_steps"), max_items=3),
            "form_filling_rules": _clean_playbook_list(parsed.get("form_filling_rules"), max_items=8) if scope == "full" else _clean_playbook_list(parsed.get("form_filling_rules"), max_items=3),
            "submit_rule": (_truncate_clean(str(parsed.get("submit_rule") or ""), 260) if scope == "full" else ""),
            "avoid": _clean_playbook_list(parsed.get("avoid"), max_items=5),
            "efficiency_notes": (_truncate_clean(str(parsed.get("efficiency_notes") or ""), 300) if scope == "full" else ""),
        }
        if not any([
            playbook["navigation_steps"],
            playbook["form_filling_rules"],
            playbook["submit_rule"],
            playbook["avoid"],
            playbook["efficiency_notes"],
        ]):
            return None
        return playbook
    except Exception as e_pb:
        print(f"[Playbook Distill] Ошибка дистилляции плейбука для {target_domain}: {e_pb}")
        return None


def format_ats_playbook_for_prompt(playbook_record: Optional[Dict[str, Any]], max_chars: int = 1600) -> str:
    """Форматирует сохранённый плейбук сайта/ATS в компактную подсказку для системного промпта агента."""
    if not playbook_record:
        return "None (first visit or no reliable playbook yet)"
    pb = playbook_record.get("playbook") or {}
    if not isinstance(pb, dict):
        return "None"

    succ = int(playbook_record.get("success_count") or 0)
    part = int(playbook_record.get("partial_count") or 0)
    avg_s = float(playbook_record.get("avg_steps") or 0.0)
    last_s = int(playbook_record.get("last_steps") or 0)
    key = playbook_record.get("playbook_key") or playbook_record.get("domain") or "site"
    scope = playbook_record.get("scope") or "full"

    header = f"Source={key} | scope={scope} | verified_runs={succ} (partial={part})"
    if avg_s > 0:
        header += f" | avg_steps={avg_s:.1f}"
    if last_s > 0:
        header += f" | last_steps={last_s}"

    lines = [header]
    if pb.get("site_pattern"):
        lines.append(f"- Pattern: {pb['site_pattern']}")
    for step_hint in (pb.get("navigation_steps") or [])[:3]:
        lines.append(f"- Navigation hint: {step_hint}")
    for form_hint in (pb.get("form_filling_rules") or [])[:8]:
        lines.append(f"- Form hint: {form_hint}")
    if pb.get("submit_rule"):
        lines.append(f"- Submit hint: {pb['submit_rule']}")
    for av in (pb.get("avoid") or [])[:5]:
        lines.append(f"- Avoid: {av}")
    if pb.get("efficiency_notes"):
        lines.append(f"- Optimal flow: {pb['efficiency_notes']}")

    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


try:
    from core.llm_modules import (
        matching_module,
        dialog_module,
        reminder_module,
        screening_module,
        VacancyMatchingModule,
        ChatDialogModule,
        FollowupReminderModule,
        ScreeningQuestionModule,
        LLM_MODULES,
        get_module,
    )
except ImportError:
    pass




