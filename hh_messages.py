import os
import sys
import json
import time
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth
from llm import get_llm_client, answer_screening_question

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")
QUESTIONS_QUEUE_PATH = os.path.abspath("./questions_from_employers.json")
USER_DATA_DIR = os.path.abspath("./browser_data")

def notify_user_macos(title, message):
    try:
        os.system(f'osascript -e \'display notification "{message}" with title "{title}"\'')
        os.system('osascript -e "beep 1"')
    except Exception:
        pass

def load_json(path, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def add_new_qa_answer(keywords, answer):
    """Сохраняет новый ответ в общую базу знаний qa_answers.json"""
    qa = load_json(QA_PATH, default={"answers": []})
    qa.setdefault("answers", []).append({
        "keywords": keywords,
        "answer": answer
    })
    save_json(QA_PATH, qa)
    print(f"💾 Новый ответ сохранен в qa_answers.json: '{answer[:60]}...'")

def process_hh_negotiations():
    cfg = load_json(CONFIG_PATH)
    qa_cfg = load_json(QA_PATH)
    llm_client = get_llm_client(cfg.get("lm_studio_url"))

    print("=" * 70)
    print("📬 Проверка сообщений и откликов на hh.ru")
    print("=" * 70)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=False,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled"]
        )
        
        page = context.new_page()
        Stealth().apply_stealth_sync(page)

        print("🌐 Открываем раздел 'Отклики и сообщения' на hh.ru...")
        page.goto("https://hh.ru/applicant/negotiations", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        # 1. Проверяем отказы с непрочитанными метками и кликаем их для сброса бейджа
        discard_items = page.query_selector_all('[data-qa="negotiations-item-status_discard"], text="Отказ"')
        if discard_items:
            print(f"🗑️ Найдено отказов: {len(discard_items)}. Просматриваем, чтобы сбросить индикатор...")
            for disc in discard_items[:5]:
                try:
                    disc.click()
                    page.wait_for_timeout(1000)
                except Exception:
                    pass

        # 2. Ищем диалоги и чаты с новыми сообщениями от работодателей
        chat_links = page.query_selector_all('a[data-qa="negotiations-item-chat"], a[href*="/applicant/negotiations/"]')
        print(f"💬 Активных диалогов найдено: {len(chat_links)}")

        for link in chat_links[:5]:
            try:
                href = link.get_attribute("href")
                if not href:
                    continue

                full_url = f"https://hh.ru{href}" if href.startswith("/") else href
                page.goto(full_url, wait_until="domcontentloaded")
                page.wait_for_timeout(2000)

                # Читаем последнее входящее сообщение
                messages = page.query_selector_all('[data-qa="chat-message-in"], .chat-message_in')
                if not messages:
                    continue

                last_msg = messages[-1].inner_text().strip()
                print(f"\n📩 Новое входящее сообщение: '{last_msg[:100]}...'")

                # Проверяем, есть ли готовый ответ в базе
                answer = answer_screening_question(
                    client=llm_client,
                    model_name=cfg.get("model_name"),
                    question_text=last_msg,
                    resume_text=cfg.get("resume", ""),
                    qa_cfg=qa_cfg
                )

                # Если это не дефолтная отписка, предлагаем отправить
                if "Не удалось распарсить" not in answer:
                    print(f"💡 Предлагаемый ответ из базы/модели: '{answer}'")
                    # Проверяем поле ввода в чате
                    chat_input = page.query_selector('textarea[data-qa="chat-input"]') or page.query_selector('textarea')
                    if chat_input:
                        chat_input.fill(answer)
                        print("✍️ Ответ подставлен в поле чата.")
                else:
                    print("❓ В вопросе есть детали, которых нет в резюме.")
                    notify_user_macos("Новый вопрос в чате HH!", f"{last_msg[:80]}")
                    
                    # Сохраняем в очередь нерешенных вопросов
                    queue = load_json(QUESTIONS_QUEUE_PATH, default=[])
                    queue.append({
                        "url": full_url,
                        "question": last_msg,
                        "received_at": time.strftime("%Y-%m-%d %H:%M:%S")
                    })
                    save_json(QUESTIONS_QUEUE_PATH, queue)

            except Exception as e:
                print(f"⚠️ Ошибка обработки диалога: {e}")

        print("\n✅ Проверка переписок завершена.")
        context.close()

if __name__ == "__main__":
    process_hh_negotiations()
