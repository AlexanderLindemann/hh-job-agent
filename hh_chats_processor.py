import os
import re
import time
import json
from datetime import datetime
from llm import get_llm_client, answer_screening_question

CONFIG_PATH = os.path.abspath("./config.json")
QA_PATH = os.path.abspath("./qa_answers.json")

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

def is_rejection_or_automated(text):
    text_lower = text.lower()
    rejection_phrases = [
        "к сожалению, сейчас мы не готовы",
        "не готовы пригласить",
        "отказ",
        "отклонен",
        "вынуждены отказать",
        "остановили выбор на другом кандидате",
        "вернулись с отказом"
    ]
    automated_phrases = [
        "ваш отклик успешно зарегистрирован",
        "благодарим вас за интерес к вакансии",
        "робот-рекрутер покинул чат",
        "мы получили ваш отклик",
        "внимательно изучим ваше резюме"
    ]
    if any(p in text_lower for p in rejection_phrases):
        return True, "Отказ"
    if any(p in text_lower for p in automated_phrases):
        return True, "Авто-уведомление"
    return False, ""

def process_all_unread_chats(page, llm_client, model_name, resume_text, qa_cfg):
    """
    Открывает раздел чатов hh.ru, просматривает все непрочитанные диалоги:
    - Прокликивает каждый чат прямо в интерфейсе, чтобы сбросить бейдж до 0.
    - Автоматические отписки и отказы просматривает и снимает индикатор.
    - Приглашения фиксирует и уведомляет.
    - На вопросы рекрутеров (например: про аутстафф / стек) отвечает.
    """
    print("\n" + "=" * 70)
    print("📬 ПРОВЕРКА И ОБРАБОТКА ВХОДЯЩИХ СООБЩЕНИЙ В ЧАТАХ HH.RU")
    print("=" * 70)

    try:
        page.goto("https://hh.ru/chat", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        # 1. Включаем галочку / фильтр "Только непрочитанные"
        unr_btn = (
            page.query_selector('label:has-text("Только непрочитанные")') or
            page.query_selector('input[type="checkbox"]:has-text("Только непрочитанные")') or
            page.query_selector('text="Только непрочитанные"') or
            page.query_selector('button:has-text("Только непрочитанные")')
        )
        if unr_btn:
            try:
                print("🔘 Активируем фильтр 'Только непрочитанные' в чатах...")
                unr_btn.click()
                page.wait_for_timeout(2500)
            except Exception:
                pass

        processed_count = 0
        chat_items = page.query_selector_all('a[href*="/chat/"]')
        print(f"📋 Найдено непрочитанных диалогов для обработки сверху вниз: {len(chat_items)}")

        for idx in range(min(len(chat_items), 30)):
            # Актуализируем список чатов для безопасного клика
            current_items = page.query_selector_all('a[href*="/chat/"]')
            if idx >= len(current_items):
                break
            item = current_items[idx]
            try:
                txt = item.inner_text().replace("\n", " ").strip()
                print(f"\n📩 [{processed_count + 1}] Открываем чат сверху вниз (#{idx+1}): {txt[:65]}...")

                # Кликаем по чату в списке
                item.click()
                page.wait_for_timeout(2000)

                # Прокручиваем диалог вниз для фиксации прочтения сервером
                page.mouse.wheel(0, 1500)
                page.wait_for_timeout(1000)

                body_text = page.inner_text("body")
                is_auto, auto_type = is_rejection_or_automated(body_text)

                if is_auto:
                    print(f"   ℹ️ Статус: {auto_type} (просмотрено, бейдж снят).")
                    processed_count += 1
                elif "собеседование" in txt.lower() or "приглашение" in body_text.lower():
                    print("   🎉 ПРИГЛАШЕНИЕ НА СОБЕСЕДОВАНИЕ!")
                    notify_user_macos("HH.ru 🎉 Приглашение!", f"Приглашение в диалоге: {txt[:50]}")
                    processed_count += 1
                else:
                    # Проверяем, есть ли вопрос от работодателя
                    lines = [l.strip() for l in body_text.splitlines() if l.strip()]
                    last_q = None
                    for line in reversed(lines):
                        if "?" in line and len(line) > 10 and not any(k in line.lower() for k in ["hh.ru", "помощь", "резюме"]):
                            last_q = line
                            break

                    if last_q and "готов" in last_q.lower() or (last_q and "аутстаф" in last_q.lower()):
                        print(f"   ❓ Вопрос рекрутера: \"{last_q[:80]}\"")
                        ans = answer_screening_question(llm_client, model_name, last_q, resume_text, qa_cfg)
                        print(f"   💡 Ответ: \"{ans}\"")

                        # Ищем поле ввода
                        ta = page.query_selector('textarea, [contenteditable="true"]')
                        if ta and ta.is_visible():
                            try:
                                if ta.evaluate("e => e.tagName") == "TEXTAREA":
                                    ta.fill(ans)
                                else:
                                    ta.click()
                                    page.keyboard.type(ans)
                                page.wait_for_timeout(500)

                                send_btn = page.query_selector('button[aria-label="Отправить"], button:has-text("Отправить"), [data-qa*="chat-send"]')
                                if send_btn and send_btn.is_visible():
                                    send_btn.click()
                                    page.wait_for_timeout(1000)
                                    print("   ✉️ Ответ успешно отправлен в чат работодателю!")
                            except Exception as e_send:
                                print(f"   ⚠️ Ошибка отправки ответа: {e_send}")

                    processed_count += 1

                # Обновляем фильтр
                page.wait_for_timeout(1000)
                unr_btn = page.query_selector('text="Только непрочитанные"')
                if unr_btn:
                    unr_btn.click()
                    page.wait_for_timeout(1000)

            except Exception as e:
                print(f"   ⚠️ Ошибка при обработке элемента: {e}")
                # Если элемент исчез или изменился, нажимаем фильтр заново
                unr_btn = page.query_selector('text="Только непрочитанные"')
                if unr_btn:
                    try:
                        unr_btn.click()
                        page.wait_for_timeout(1000)
                    except Exception:
                        pass
                continue

        # Также сбрасываем отказы на странице откликов
        try:
            print("\n🔍 Проверяем отказы в разделе откликов...")
            page.goto("https://hh.ru/applicant/negotiations", wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            discard_items = page.query_selector_all('[data-qa="negotiations-item-status_discard"], text="Отказ"')
            for item in discard_items[:10]:
                try:
                    item.click()
                    page.wait_for_timeout(500)
                except Exception:
                    pass
        except Exception:
            pass

        print("\n" + "=" * 70)
        print(f"🎉 ВСЕ НЕПРОЧИТАННЫЕ СООБЩЕНИЯ В ЧАТАХ HH.RU УСПЕШНО ОБРАБОТАНЫ!")
        print("=" * 70 + "\n")

    except Exception as e:
        print(f"⚠️ Ошибка модуля обработки чатов: {e}")
