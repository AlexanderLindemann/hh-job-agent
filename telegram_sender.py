import os
import re
import subprocess
import time
from playwright.sync_api import sync_playwright

TG_USER_DATA_DIR = os.path.abspath("./telegram_browser_data")

def extract_tg_username(contact_str: str) -> str:
    """Извлекает чистый юзернейм или ссылку из строки контакта."""
    contact = contact_str.strip()
    m = re.search(r'(?:t\.me/|@)([a-zA-Z0-9_]+)', contact)
    if m:
        return m.group(1)
    # Если строка уже юзернейм
    clean = contact.replace("@", "").strip()
    if re.match(r'^[a-zA-Z0-9_]+$', clean):
        return clean
    return contact

def copy_to_macos_clipboard(text: str):
    """Копирует текст в буфер обмена macOS."""
    try:
        p = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE, close_fds=True)
        p.communicate(input=text.encode("utf-8"))
    except Exception as e:
        print(f"⚠️ Ошибка копирования в буфер обмена: {e}")

def open_in_macos_telegram_app(username: str, cover_letter: str) -> tuple[bool, str]:
    """
    Открывает диалог с рекрутером в официальном приложении Telegram на Mac
    и копирует текст сопроводительного письма в буфер обмена.
    """
    copy_to_macos_clipboard(cover_letter)
    tg_url = f"tg://resolve?domain={username}" if not username.startswith("http") else username
    
    print(f"💬 Открываем Telegram.app для контакта: @{username}")
    print("📋 Текст сопроводительного письма скопирован в буфер обмена (Cmd+V для вставки)!")
    
    try:
        subprocess.run(["open", tg_url], check=False)
        # Нативное уведомление
        notif_cmd = (
            f'display notification "Контакт @{username} открыт. Текст скопирован в буфер обмена!" '
            f'with title "💬 Telegram: Отклик на вакансию" sound name "Glass"'
        )
        subprocess.run(["osascript", "-e", notif_cmd], check=False)
        return True, f"Диалог открыт в Telegram Desktop (@{username}), сопроводительное скопировано в буфер обмена"
    except Exception as e:
        return False, f"Ошибка вызова Telegram: {e}"

def is_telegram_web_authenticated() -> bool:
    """Проверяет, сохранена ли сессия в telegram_browser_data."""
    if not os.path.exists(TG_USER_DATA_DIR):
        return False
    # Проверяем наличие файлов сессии/хранилища
    storage_path = os.path.join(TG_USER_DATA_DIR, "Default", "Local Storage")
    idx_db = os.path.join(TG_USER_DATA_DIR, "Default", "IndexedDB")
    return os.path.exists(storage_path) or os.path.exists(idx_db)

def send_telegram_message(contact_str: str, message_text: str, cv_file: str = None) -> tuple[bool, str]:
    """
    Отправляет сопроводительное письмо рекрутеру:
    1. Если авторизован Telegram Web (через telegram_browser_data) — отправляет сообщение через него.
    2. Если Telegram Web не авторизован — открывает диалог в официальном приложении Telegram на Mac
       и копирует текст сопроводительного письма в буфер обмена для мгновенной вставки.
    """
    username = extract_tg_username(contact_str)
    if not username:
        return False, f"Не удалось распознать Telegram контакт: {contact_str}"

    # Если есть сессия Web Telegram, пробуем отправить автоматически
    if is_telegram_web_authenticated():
        try:
            print(f"🤖 Попытка автоматической отправки через Telegram Web для @{username}...")
            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=TG_USER_DATA_DIR,
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"]
                )
                page = context.new_page()
                target_url = f"https://web.telegram.org/k/#?tgaddr=tg%3A%2F%2Fresolve%3Fdomain%3D{username}"
                page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(3000)

                # Проверяем всплывающий диалог "Открыть в приложении Telegram?" и отказываемся
                try:
                    cancel_btn = (
                        page.query_selector('button:has-text("Отмена"), button:has-text("Cancel")') or
                        page.query_selector('button:has-text("Stay in Web"), button:has-text("Open in Web")') or
                        page.query_selector('a:has-text("Open in Web"), a:has-text("Открыть в браузере")') or
                        page.query_selector('.popup-button:has-text("Cancel"), .popup-button:has-text("Отмена")') or
                        page.query_selector('[class*="btn-cancel"], [class*="btn-secondary"]')
                    )
                    if cancel_btn and cancel_btn.is_visible():
                        print("👉 Отклоняем предложение открыть Telegram через приложение (остаемся в Web)...")
                        cancel_btn.click()
                        page.wait_for_timeout(1000)
                    else:
                        # Также пробуем Escape для закрытия оверлея
                        page.keyboard.press("Escape")
                except Exception:
                    pass

                # Ищем поле ввода сообщения
                input_field = page.query_selector('.input-message-input, [contenteditable="true"]')
                if input_field:
                    input_field.fill(message_text)
                    page.wait_for_timeout(1000)

                    # Если нужно прикрепить файл резюме
                    if cv_file and os.path.exists(cv_file):
                        file_input = page.query_selector('input[type="file"]')
                        if file_input:
                            file_input.set_input_files(cv_file)
                            page.wait_for_timeout(2000)

                    # Нажимаем кнопку отправки или Enter
                    send_btn = page.query_selector('.btn-send, button[title="Send Message"]')
                    if send_btn and send_btn.is_visible():
                        send_btn.click()
                    else:
                        input_field.press("Enter")

                    page.wait_for_timeout(2000)
                    context.close()
                    return True, f"Сообщение успешно отправлено через Telegram Web (@{username})"

                context.close()
        except Exception as e:
            print(f"⚠️ Ошибка автоотправки через Web Telegram: {e}")

    # Надежный фолбэк: открытие в официальном десктопном приложении Telegram + буфер обмена
    return open_in_macos_telegram_app(username, message_text)
