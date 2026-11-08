import os
import json
import smtplib
import subprocess
import urllib.parse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders

CONFIG_PATH = os.path.abspath("./config.json")
DEFAULT_CV = "/Users/aleksandrlindemann/Desktop/CV/Aleksandr_Lindemann_CV_ru.pdf"

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def send_email_application(to_email: str, vacancy_title: str, company: str, cover_letter: str, cv_pdf_path: str = None) -> tuple[bool, str]:
    """
    Отправляет отклик на email:
    1. Если в config.json указаны параметры SMTP (smtp_host, smtp_user, smtp_password) —
       отправляет письмо напрямую с прикрепленным файлом резюме.
    2. Если SMTP не настроен — открывает почтовую программу macOS (Mail) через mailto:
       с темой, текстом и адресом получателя.
    """
    cfg = load_config()
    smtp_cfg = cfg.get("smtp", {})

    subject = f"Отклик на вакансию: {vacancy_title} в {company} (с сайта Hirify.me) — Александр Линдеманн"
    pdf_to_attach = cv_pdf_path if cv_pdf_path and os.path.exists(cv_pdf_path) else DEFAULT_CV

    # Если SMTP настроен
    if smtp_cfg.get("host") and smtp_cfg.get("user") and smtp_cfg.get("password"):
        try:
            host = smtp_cfg.get("host")
            port = int(smtp_cfg.get("port", 465))
            user = smtp_cfg.get("user")
            password = smtp_cfg.get("password")

            msg = MIMEMultipart()
            msg["From"] = user
            msg["To"] = to_email
            msg["Subject"] = subject

            # Тело письма
            msg.attach(MIMEText(cover_letter, "plain", "utf-8"))

            # Вложение резюме
            if os.path.exists(pdf_to_attach):
                with open(pdf_to_attach, "rb") as f:
                    part = MIMEBase("application", "pdf")
                    part.set_payload(f.read())
                    encoders.encode_base64(part)
                    filename = os.path.basename(pdf_to_attach)
                    part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
                    msg.attach(part)

            # Отправка
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=15)
            else:
                server = smtplib.SMTP(host, port, timeout=15)
                server.starttls()

            server.login(user, password)
            server.send_message(msg)
            server.quit()
            print(f"📧 Письмо успешно отправлено на {to_email} через SMTP ({host})!")
            return True, f"Email успешно отправлен на {to_email} с резюме {os.path.basename(pdf_to_attach)}"

        except Exception as e:
            print(f"⚠️ Ошибка отправки по SMTP: {e}. Переходим к открытию в Почте macOS...")

    # Фолбэк: вызов системного почтового клиента через mailto:
    try:
        mailto_url = f"mailto:{to_email}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(cover_letter)}"
        subprocess.run(["open", mailto_url], check=False)
        notif = (
            f'display notification "Письмо для {to_email} подготовлено в Почте" '
            f'with title "📧 Hirify Email" sound name "Glass"'
        )
        subprocess.run(["osascript", "-e", notif], check=False)
        return True, f"Черновик отклика открыт в почтовом клиенте macOS для {to_email}"
    except Exception as e:
        return False, f"Ошибка подготовки email: {e}"
