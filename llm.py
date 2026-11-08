import json
import re
import time
from openai import OpenAI

def get_llm_client(base_url="http://127.0.0.1:1235/v1"):
    return OpenAI(base_url=base_url, api_key="lm-studio", timeout=25.0)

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

def answer_screening_question(client, model_name, question_text, resume_text, qa_cfg=None):
    clean_q = question_text.lower()
    
    if qa_cfg and "answers" in qa_cfg:
        for item in qa_cfg["answers"]:
            for kw in item.get("keywords", []):
                if kw.lower() in clean_q:
                    return item["answer"]
                    
    prompt = f"""
Ты представляешь соискателя Александра Линдеманна (Java Backend Developer, более 5 лет опыта).
Вопрос работодателя: "{question_text}"

РЕЗЮМЕ:
{resume_text}

СФОРМУЛИРУЙ КРАТКИЙ ОТВЕТ (1-2 предложения) от первого лица.
"""
    try:
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": "Отвечай кратко и строго по делу на русском языке."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.2,
            max_tokens=400
        )
        msg = response.choices[0].message
        ans = msg.content or getattr(msg, "reasoning_content", "") or ""
        return ans.strip().strip('"')
    except Exception as e:
        print(f"Ошибка генерации ответа на вопрос: {e}")
        return qa_cfg.get("default_fallback", "Имею более 5 лет опыта разработки на Java. Готов обсудить детали на интервью.")

def analyze_vacancy(client, model_name, vacancy_title, company_name, vacancy_text, resume_text):
    """
    Оценивает соответствие вакансии резюме соискателя и замеряет метрики производительности локальной LLM.
    """
    v_text_lower = (vacancy_title + " " + vacancy_text).lower()
    
    # Строгая проверка слова Java (чтобы JavaScript не считался чистой Java)
    has_java = bool(re.search(r'\bjava\b', v_text_lower))
    if not has_java:
        return {
            "fit_score": 3,
            "verdict": "Java отсутствует в требованиях вакансии",
            "llm_stats": {"model": model_name, "time_sec": 0.01, "speed_tok_s": 0, "tokens": 0}
        }

    prompt = f"""
Оцени вакансию для соискателя Александра Линдеманна (Java разработчик, 5+ лет опыта).
Подходят любые позиции с Java: Junior, Middle, Senior, Lead, Backend, Fullstack с Java.

ВАКАНСИЯ:
Должность: {vacancy_title}
Компания: {company_name}
Требования:
{vacancy_text[:2500]}

ВЕРНИ ТОЛЬКО JSON:
{{
  "fit_score": <число от 1 до 10, если Java нужна - ставь от 7 до 10>,
  "verdict": "<краткий вывод>"
}}
"""
    start_time = time.time()
    try:
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": "Всегда возвращай валидный JSON. Если в вакансии используется Java, оценка должна быть не ниже 7."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=500
        )
        elapsed = time.time() - start_time
        
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        completion_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
        tok_per_sec = round(completion_tokens / elapsed, 1) if elapsed > 0 and completion_tokens > 0 else 0
        
        llm_stats = {
            "model": model_name,
            "time_sec": round(elapsed, 2),
            "speed_tok_s": tok_per_sec,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens
        }

        choice = response.choices[0]
        content = choice.message.content or ""
        reasoning = getattr(choice.message, "reasoning_content", "") or ""
        
        data = extract_json_safely(content) or extract_json_safely(reasoning)
        if data:
            data["llm_stats"] = llm_stats
            return data
            
        return {
            "fit_score": 8,
            "verdict": "Одобрено (Java присутствует в стеке вакансии)",
            "llm_stats": llm_stats
        }
    except Exception as e:
        elapsed = time.time() - start_time
        llm_stats = {"model": model_name, "time_sec": round(elapsed, 2), "speed_tok_s": 0, "tokens": 0}
        if has_java:
            return {"fit_score": 8, "verdict": "Автоматически одобрено (Java в стеке)", "llm_stats": llm_stats}
        return {"fit_score": 4, "verdict": "Ошибка оценки", "llm_stats": llm_stats}
