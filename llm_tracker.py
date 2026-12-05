#!/usr/bin/env python3
"""
llm_tracker.py
Централизованный трекер активности и метрик локальных нейросетей (LLM & Vision).
Фиксирует:
- Активность в реальном времени раздельно для каждой конкретной нейросети (Text / Vision)
- Метрики инференса из LM Studio: токены (prompt + completion + reasoning), скорость (т/с), задержка (с)
- Историю последних ответов и системный статус раздельно по текстовой и зрительной моделям
"""

import os
import json
import time
import tempfile
from pathlib import Path
from typing import Dict, Any, Optional

PROJECT_DIR = Path(__file__).resolve().parent
STATE_FILE = PROJECT_DIR / "llm_runtime_state.json"
def _get_initial_questions_count() -> int:
    try:
        import db
        return db.get_employer_questions_count()
    except Exception:
        pass
    return 0

def detect_model_type(model_name: str) -> str:
    """Определяет тип модели (vision или text) на основе расширенных сигнатур и конфигурации."""
    try:
        from llm import is_vision_model
        return "vision" if is_vision_model(model_name) else "text"
    except Exception:
        lower = (model_name or "").lower()
        vision_sigs = ("vl", "vision", "clip", "image", "ocr", "llava", "minicpm", "pixtral", "internvl", "paligemma", "smolvlm", "glm-4v")
        if any(sig in lower for sig in vision_sigs):
            return "vision"
        return "text"

def default_model_slot():
    return {
        "is_active": False,
        "active_task": "",
        "started_at": 0.0,
        "last_response": {
            "model": "",
            "tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "speed_tok_s": 0.0,
            "elapsed_sec": 0.0,
            "timestamp": "",
            "task": ""
        }
    }

def load_state() -> Dict[str, Any]:
    default_state = {
        "is_active": False,
        "active_model": "",
        "active_model_type": "",
        "active_task": "",
        "active_started_at": 0.0,
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_requests": 0,
        "total_questions": _get_initial_questions_count(),
        "last_request": {
            "model": "",
            "tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "speed_tok_s": 0.0,
            "elapsed_sec": 0.0,
            "timestamp": "",
            "task": ""
        },
        "models": {
            "text": default_model_slot(),
            "vision": default_model_slot()
        },
        "models_stats": {
            "text": {"requests": 0, "tokens": 0, "last_speed": 0.0},
            "vision": {"requests": 0, "tokens": 0, "last_speed": 0.0}
        }
    }

    if not STATE_FILE.exists():
        return default_state

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        now = time.time()
        # Проверяем структуру models
        if "models" not in data or not isinstance(data["models"], dict):
            data["models"] = {
                "text": default_model_slot(),
                "vision": default_model_slot()
            }
        else:
            for k in ("text", "vision"):
                if k not in data["models"]:
                    data["models"][k] = default_model_slot()
                elif data["models"][k].get("is_active"):
                    # Сброс зависшей активности > 90с
                    if now - data["models"][k].get("started_at", 0.0) > 90.0:
                        data["models"][k]["is_active"] = False

        if data.get("is_active"):
            started = data.get("active_started_at", 0.0)
            if now - started > 90.0:
                data["is_active"] = False
                data["active_model_type"] = ""

        q_cnt = _get_initial_questions_count()
        if q_cnt > data.get("total_questions", 0):
            data["total_questions"] = q_cnt

        return data
    except Exception:
        return default_state

def save_state(state: Dict[str, Any]) -> None:
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=PROJECT_DIR, prefix="llm_state_", suffix=".tmp")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception:
        pass

def start_inference(model: str, task: str = "", model_type: Optional[str] = None) -> None:
    """Вызывается перед отправкой запроса в нейросеть"""
    state = load_state()
    model_type = model_type if model_type in ("text", "vision") else detect_model_type(model)
    now = time.time()

    state["is_active"] = True
    state["active_model"] = model
    state["active_model_type"] = model_type
    state["active_task"] = task or ("Аудит экрана" if model_type == "vision" else "Генерация ответа")
    state["active_started_at"] = now

    if "models" not in state:
        state["models"] = {"text": default_model_slot(), "vision": default_model_slot()}

    # Активируем конкретную модель
    state["models"][model_type]["is_active"] = True
    state["models"][model_type]["active_task"] = state["active_task"]
    state["models"][model_type]["started_at"] = now

    # Вторая модель в этот момент не активна
    other_type = "vision" if model_type == "text" else "text"
    if other_type in state["models"]:
        state["models"][other_type]["is_active"] = False

    save_state(state)
    print(f"[LLM_LIVE_START] model={model} type={model_type} task={task}")

def end_inference(
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    reasoning_tokens: int = 0,
    elapsed_sec: float = 0.0,
    error: bool = False,
    task: str = "",
    model_type: Optional[str] = None
) -> None:
    """Вызывается сразу после получения ответа от нейросети"""
    state = load_state()
    model_type = model_type if model_type in ("text", "vision") else detect_model_type(model)

    state["is_active"] = False
    state["active_model_type"] = ""

    if "models" not in state:
        state["models"] = {"text": default_model_slot(), "vision": default_model_slot()}

    state["models"][model_type]["is_active"] = False

    total_new_tokens = prompt_tokens + completion_tokens
    if total_new_tokens > 0 or not error:
        state["total_requests"] = state.get("total_requests", 0) + 1
        state["total_tokens"] = state.get("total_tokens", 0) + total_new_tokens
        state["prompt_tokens"] = state.get("prompt_tokens", 0) + prompt_tokens
        state["completion_tokens"] = state.get("completion_tokens", 0) + completion_tokens

        speed = round(completion_tokens / elapsed_sec, 1) if (elapsed_sec > 0 and completion_tokens > 0) else 0.0

        resp_meta = {
            "model": model,
            "tokens": total_new_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "speed_tok_s": speed,
            "elapsed_sec": round(elapsed_sec, 2),
            "timestamp": time.strftime("%H:%M:%S"),
            "task": task or state["models"][model_type].get("active_task", "")
        }

        state["last_request"] = resp_meta
        state["models"][model_type]["last_response"] = resp_meta

        m_stat = state.get("models_stats", {}).get(model_type, {"requests": 0, "tokens": 0, "last_speed": 0.0})
        m_stat["requests"] = m_stat.get("requests", 0) + 1
        m_stat["tokens"] = m_stat.get("tokens", 0) + total_new_tokens
        if speed > 0:
            m_stat["last_speed"] = speed
        state["models_stats"][model_type] = m_stat

        print(f"[LLM_LIVE_END] model={model} type={model_type} tokens={total_new_tokens} speed={speed} elapsed={round(elapsed_sec, 2)}")
    else:
        print(f"[LLM_LIVE_END] model={model} type={model_type} error=True")

    save_state(state)

def record_question_processed() -> None:
    """Фиксирует обработку нового вопроса анкеты/теста"""
    state = load_state()
    state["total_questions"] = state.get("total_questions", 0) + 1
    save_state(state)

def get_runtime_state() -> Dict[str, Any]:
    return load_state()
