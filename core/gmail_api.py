#!/usr/bin/env python3
"""
core/gmail_api.py — единственная точка доступа к Gmail API (чистый REST).

Заменяет браузерную автоматизацию Gmail Web (Playwright + DOM): списки тредов,
парсинг писем, ярлыки и отправка ответов идут напрямую через REST-эндпоинты
https://www.googleapis.com/gmail/v1/users/me.

Источники авторизации:
  * client_secret.json  — OAuth-клиент типа "Desktop app" из Google Cloud Console
    (создаётся один раз скриптом auth/gmail_api_login.py);
  * gmail_api_token.json — сохранённые OAuth-токены (refresh_token хранится здесь).

Токены автоматически продлеваются через google.auth при каждом создании сервиса.
"""

import base64
import json
import os
import re
from datetime import datetime, timezone

import requests
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENT_SECRET_PATH = os.path.join(PROJECT_DIR, "client_secret.json")
TOKEN_PATH = os.path.join(PROJECT_DIR, "gmail_api_token.json")

GMAIL_API_BASE = "https://www.googleapis.com/gmail/v1/users/me"
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]

LABEL_INBOX = "INBOX"
LABEL_UNREAD = "UNREAD"


class GmailApiError(Exception):
    """Ошибка обращения к Gmail API."""


def auth_instructions() -> str:
    """Инструкция для пользователя: как получить client_secret.json и токен."""
    return (
        "Для работы Gmail-агента через Gmail API нужна одноразовая авторизация:\n"
        "  1. Откройте https://console.cloud.google.com → создайте проект (или выберите).\n"
        "  2. APIs & Services → Enable APIs → включите 'Gmail API'.\n"
        "  3. OAuth consent screen: External, добавьте scope gmail.modify,\n"
        "     добавьте себя (contact.lindemann@gmail.com) как тестового пользователя.\n"
        "  4. Credentials → Create Credentials → OAuth Client ID → Desktop app →\n"
        "     скачайте JSON и сохраните как client_secret.json в корне проекта:\n"
        f"     {PROJECT_DIR}\n"
        "  5. Запустите одноразовый вход:  .venv/bin/python auth/gmail_api_login.py\n"
        "     Откроется браузер, подтвердите доступ — появится gmail_api_token.json.\n"
    )


def load_credentials() -> Credentials | None:
    """Загружает сохранённые токены; продлевает по refresh_token если истекли."""
    if not os.path.exists(CLIENT_SECRET_PATH) or not os.path.exists(TOKEN_PATH):
        return None
    with open(CLIENT_SECRET_PATH, "r", encoding="utf-8") as f:
        client_info = json.load(f)
    inst = client_info.get("installed") or client_info.get("web") or {}
    creds = Credentials.from_authorized_user_info(client_info, SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        # Сохраняем обновлённый access_token вместе с refresh_token.
        token_data = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri or "https://oauth2.googleapis.com/token",
            "client_id": inst.get("client_id") or creds.client_id,
            "client_secret": inst.get("client_secret") or creds.client_secret,
            "scopes": SCOPES,
        }
        with open(TOKEN_PATH, "w", encoding="utf-8") as f:
            json.dump(token_data, f, ensure_ascii=False, indent=2)
    return creds


def _strip_html(html: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;?", " ", text)
    text = re.sub(r"&amp;?", "&", text)
    text = re.sub(r"&quot;?", '"', text)
    text = re.sub(r"&#39;|&apos;?", "'", text)
    lines = [ln.strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _decode_part_data(part: dict) -> str:
    data = part.get("body", {}).get("data") or ""
    if not data:
        return ""
    try:
        return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
    except Exception:
        return ""


def _collect_text_parts(payload: dict, plain: list, html: list) -> None:
    mime = payload.get("mimeType", "")
    if mime == "text/plain" and payload.get("body", {}).get("size"):
        plain.append(_decode_part_data(payload))
    elif mime == "text/html" and payload.get("body", {}).get("size"):
        html.append(_decode_part_data(payload))
    for child in payload.get("parts", []) or []:
        _collect_text_parts(child, plain, html)


def _message_body(message: dict) -> str:
    payload = message.get("payload", {}) or {}
    plain, html = [], []
    _collect_text_parts(payload, plain, html)
    if plain:
        return "\n".join(p.strip() for p in plain if p.strip())
    if html:
        return _strip_html("\n".join(html))
    return message.get("snippet", "") or ""


def _header(headers: list, name: str) -> str:
    for h in headers or []:
        if (h.get("name") or "").lower() == name.lower():
            return h.get("value") or ""
    return ""


def _parse_sender(value: str) -> tuple:
    """'"Имя Фамилия" <mail@example.com>' -> ('Имя Фамилия', 'mail@example.com')"""
    m = re.match(r'^"?([^"<]*)"?\s*<([^>]+)>', value or "")
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return (value or "").strip(), (value or "").strip()


def _build_mime_message(to_header: str, subject: str, text: str, html: str | None = None,
                        attach_path: str | None = None, in_reply_to: str = "",
                        references: str = "") -> str:
    """Собирает RFC-822 MIME-сообщение и возвращает base64url raw для messages/send.

    Варианты тела:
      * только text — text/plain;
      * text + html — multipart/alternative;
      * attach_path — multipart/mixed (PDF base64, строки по 76 символов);
      * html + attach_path — multipart/mixed с multipart/alternative внутри.
    """
    lines = [f"To: {to_header}", f"Subject: {subject}", "MIME-Version: 1.0"]
    if in_reply_to:
        lines.append(f"In-Reply-To: {in_reply_to}")
    if references:
        lines.append(f"References: {references}")

    def _attachment_lines() -> list:
        filename = os.path.basename(attach_path)
        with open(attach_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        out = [
            "--boundary_gmail_agent",
            f"Content-Type: application/pdf; name=\"{filename}\"",
            "Content-Disposition: attachment; filename*=UTF-8''%s" % _rfc2047_filename(filename),
            "Content-Transfer-Encoding: base64",
            "",
        ]
        out.extend(b64[i:i + 76] for i in range(0, len(b64), 76))
        out.append("--boundary_gmail_agent--")
        return out

    if html and attach_path:
        lines.append('Content-Type: multipart/mixed; boundary="boundary_gmail_agent"')
        lines += ["", "--boundary_gmail_agent",
                  'Content-Type: multipart/alternative; boundary="boundary_gmail_alt"', ""]
        lines += ["--boundary_gmail_alt", "Content-Type: text/plain; charset=UTF-8", "", text, ""]
        lines += ["--boundary_gmail_alt", "Content-Type: text/html; charset=UTF-8", "", html, ""]
        lines += ["--boundary_gmail_alt--", ""]
        lines += _attachment_lines()
    elif attach_path:
        lines.append('Content-Type: multipart/mixed; boundary="boundary_gmail_agent"')
        lines += ["", "--boundary_gmail_agent", "Content-Type: text/plain; charset=UTF-8", "", text, ""]
        lines += _attachment_lines()
    elif html:
        lines.append('Content-Type: multipart/alternative; boundary="boundary_gmail_alt"')
        lines += ["", "--boundary_gmail_alt", "Content-Type: text/plain; charset=UTF-8", "", text, ""]
        lines += ["--boundary_gmail_alt", "Content-Type: text/html; charset=UTF-8", "", html, ""]
        lines += ["--boundary_gmail_alt--"]
    else:
        lines.append("Content-Type: text/plain; charset=UTF-8")
        lines += ["", text]

    return base64.urlsafe_b64encode("\r\n".join(lines).encode("utf-8")).decode("ascii")


def parse_message(message: dict) -> dict:
    """Полное сообщение Gmail API -> плоский dict для агента."""
    headers = message.get("payload", {}).get("headers", []) or []
    sender_name, sender_email = _parse_sender(_header(headers, "From"))
    internal_ms = int(message.get("internalDate") or 0)
    date = datetime.fromtimestamp(internal_ms / 1000) if internal_ms else datetime.now()
    label_ids = message.get("labelIds", []) or []
    return {
        "msg_id": message.get("id", ""),
        "sender_name": sender_name,
        "sender_email": sender_email.lower(),
        "to": _header(headers, "To"),
        "subject": _header(headers, "Subject") or "",
        "date_iso": _header(headers, "Date"),
        "message_id": _header(headers, "Message-ID") or _header(headers, "Message-Id"),
        "in_reply_to": _header(headers, "In-Reply-To"),
        "references": _header(headers, "References"),
        "body": _message_body(message),
        "snippet": message.get("snippet", "") or "",
        "internal_ms": internal_ms,
        "date": date,
        "is_unread": LABEL_UNREAD in label_ids,
        "label_ids": label_ids,
    }


class GmailService:
    """Тонкая обёртка над Gmail REST API (users/me)."""

    def __init__(self, creds: Credentials):
        self._creds = creds
        self._label_cache: dict | None = None

    # ---------- низкоуровневый транспорт ----------

    def _request(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        url = f"{GMAIL_API_BASE}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._creds.token}"}
        resp = None
        for attempt in range(3):
            if body is not None:
                resp = requests.request(method, url, headers=headers, params=params, json=body, timeout=30)
            else:
                resp = requests.request(method, url, headers=headers, params=params, timeout=30)
            if resp.status_code == 429 or resp.status_code >= 500:
                import time as _time
                _time.sleep(1.5 * (attempt + 1))
                continue
            break
        if resp is None:
            raise GmailApiError("Gmail API недоступен")
        if resp.status_code == 401:
            # Токен истёк — пробуем продлить один раз.
            if self._creds and self._creds.refresh_token:
                try:
                    self._creds.refresh(Request())
                except Exception:
                    raise GmailApiError("OAuth-токен истёк, авторизуйтесь заново")
                headers = {"Authorization": f"Bearer {self._creds.token}"}
                if body is not None:
                    resp = requests.request(method, url, headers=headers, params=params, json=body, timeout=30)
                else:
                    resp = requests.request(method, url, headers=headers, params=params, timeout=30)
            else:
                raise GmailApiError("OAuth-токен истёк, авторизуйтесь заново")
        if resp.status_code >= 400:
            raise GmailApiError(f"Gmail API {method} {path}: HTTP {resp.status_code} {resp.text[:200]}")
        return resp.json() if resp.text else {}

    # ---------- треды ----------

    def list_thread_ids(self, query: str = "in:inbox", max_total: int = 1000) -> list:
        """Список id тредов по запросу Gmail (с пагинацией pageToken)."""
        ids, page_token = [], ""
        while len(ids) < max_total:
            params = {"q": query, "maxResults": min(100, max_total - len(ids))}
            if page_token:
                params["pageToken"] = page_token
            data = self._request("GET", "threads", params=params)
            ids.extend(t.get("id", "") for t in data.get("threads", []) if t.get("id"))
            page_token = data.get("nextPageToken") or ""
            if not page_token:
                break
        return ids[:max_total]

    def get_thread_parsed(self, thread_id: str) -> dict:
        """Полный тред -> плоская структура для агента."""
        raw = self._request("GET", f"threads/{thread_id}", params={"format": "full"})
        messages = [parse_message(m) for m in raw.get("messages", [])]
        if not messages:
            raise GmailApiError(f"Пустой тред {thread_id}")
        last = messages[-1]
        first = messages[0]
        # Subject берём из первого сообщения (исходная тема без Re:/Fwd: цепочки),
        # но если в первом его нет — из последнего.
        subject = first.get("subject") or last.get("subject") or ""
        return {
            "thread_id": thread_id,
            "sender_name": last.get("sender_name", ""),
            "sender_email": last.get("sender_email", ""),
            "subject": subject,
            "body": "\n---\n".join(m.get("body", "") for m in messages),
            "snippet": last.get("snippet", ""),
            "date": last.get("date"),
            "date_ms": last.get("internal_ms", 0),
            "msg_count": len(messages),
            "last_msg_id": last.get("msg_id", ""),
            "last_sender_email": last.get("sender_email", ""),
            "is_unread": any(m.get("is_unread") for m in messages),
            "labels": raw.get("labelIds", []) or [],
            "headers": {
                "to": last.get("to", ""),
                "message_id": last.get("message_id", ""),
                "in_reply_to": last.get("in_reply_to", ""),
                "references": last.get("references", ""),
                "first_subject": first.get("subject", ""),
            },
            "messages": messages,
        }

    def list_inbox_threads(self, unread_only: bool = False, max_total: int = 500) -> list:
        query = "in:inbox is:unread" if unread_only else "in:inbox"
        return [self.get_thread_parsed(tid) for tid in self.list_thread_ids(query, max_total)]

    def list_sent_threads(self, max_total: int = 300) -> list:
        return [self.get_thread_parsed(tid) for tid in self.list_thread_ids("in:sent", max_total)]

    # ---------- ярлыки ----------

    def _load_label_map(self) -> dict:
        if self._label_cache is None:
            data = self._request("GET", "labels")
            self._label_cache = {
                (l.get("name") or "").lower(): l.get("id", "")
                for l in data.get("labels", []) if l.get("id")
            }
        return self._label_cache

    def resolve_label_id(self, name: str) -> str:
        """Найти id ярлыка по имени; создать при отсутствии."""
        self._load_label_map()
        lid = self._label_cache.get(name.lower())
        if lid:
            return lid
        created = self._request("POST", "labels", body={"name": name})
        lid = created.get("id", "")
        self._label_cache[name.lower()] = lid
        return lid

    def modify_labels(self, thread_id: str, add_names=(), remove_names=()) -> None:
        """Навесить/снять ярлыки трета. Имена ярлыков резолвятся динамически."""
        add_ids = [self.resolve_label_id(n) for n in add_names]
        remove_ids = []
        label_map = self._load_label_map()
        for n in remove_names:
            lid = label_map.get(n.lower()) or (n if n in ("INBOX", "UNREAD", "STARRED") else None)
            if lid:
                remove_ids.append(lid)
        body = {}
        if add_ids:
            body["addLabelIds"] = add_ids
        if remove_ids:
            body["removeLabelIds"] = remove_ids
        if body:
            self._request("POST", f"threads/{thread_id}/modify", body=body)

    def mark_read(self, thread_id: str) -> None:
        self.modify_labels(thread_id, remove_names=["UNREAD"])

    # ---------- отправка ----------

    def send_message(self, to: str, subject: str, text: str, html: str | None = None,
                     attach_cv_path: str | None = None) -> dict:
        """Отправить новое письмо (messages/send): текст + опциональная HTML-карточка и PDF-резюме."""
        raw = _build_mime_message(to, subject, text, html=html, attach_path=attach_cv_path)
        return self._request("POST", "messages/send", body={"raw": raw})

    def reply_to_thread(self, thread_id: str, text: str, attach_cv_path: str | None = None) -> dict:
        """Ответить в тред (In-Reply-To/References сохраняют цепочку трета), опционально с CV."""
        thread = self.get_thread_parsed(thread_id)
        first_subject = thread["headers"].get("first_subject") or thread.get("subject", "")
        subject = first_subject if re.match(r"^(re|fw|fwd)\s*:", first_subject or "", re.I) else f"Re: {first_subject}"
        last_msg = thread["messages"][-1]
        # Получатели: To последнего не-свой? — нет; для ответа берём To первого сообщения
        # (исходный адрес работодателя) либо From последнего не-свой.
        recipients = []
        own_emails = set()
        try:
            cfg_path = os.path.join(PROJECT_DIR, "config.json")
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            own_emails.add(((cfg.get("candidate") or {}).get("email") or "").lower())
        except Exception:
            pass
        own_emails.add("contact.lindemann@gmail.com")
        own_emails.add("")
        for m in thread["messages"]:
            if m.get("sender_email", "").lower() not in own_emails:
                to_val = m.get("to", "")
                for addr in re.findall(r"[\w\.-]+@[\w\.-]+\.\w+", to_val):
                    if addr.lower() not in own_emails and addr.lower() not in [r.lower() for r in recipients]:
                        recipients.append(addr)
        if not recipients:
            raise GmailApiError(f"Не найден получатель для ответа в тред {thread_id}")
        to_header = ", ".join(recipients)
        in_reply_to = last_msg.get("message_id", "")
        references = (last_msg.get("references", "") or "").strip()
        if references and in_reply_to and in_reply_to not in references:
            references = f"{references} {in_reply_to}"
        elif not references and in_reply_to:
            references = in_reply_to

        raw = _build_mime_message(to_header, subject, text, attach_path=attach_cv_path,
                                  in_reply_to=in_reply_to, references=references)
        result = self._request("POST", "messages/send", body={"raw": raw})
        return result


def _rfc2047_filename(name: str) -> str:
    from urllib.parse import quote
    return quote(name, safe="")


# ---------- фабрика сервиса ----------

def build_service() -> GmailService | None:
    """Создать авторизованный сервис или None, если авторизация не настроена."""
    creds = load_credentials()
    if creds is None:
        return None
    if not creds.valid:
        try:
            creds.refresh(Request())
        except Exception:
            return None
    return GmailService(creds)


def is_configured() -> bool:
    return os.path.exists(CLIENT_SECRET_PATH) and os.path.exists(TOKEN_PATH)