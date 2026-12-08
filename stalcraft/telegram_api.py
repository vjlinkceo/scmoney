"""Лёгкий клиент Telegram Bot API на requests (без внешних зависимостей)."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter


class TelegramAPIError(RuntimeError):
    """Ошибка при обращении к Telegram Bot API."""


def split_html_chunks(text: str, limit: int = 4000) -> list[str]:
    """Разбивает длинный HTML-текст на куски <= limit символов с сохранением тегов <pre>."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    in_pre = False

    for line in text.splitlines(keepends=True):
        # Учитываем открывающие/закрывающие <pre> в текущей строке
        opens = line.count("<pre>")
        closes = line.count("</pre>")

        reserve_close = 6 if in_pre else 0
        if current_lines and current_len + len(line) + reserve_close > limit:
            chunk = "".join(current_lines)
            if in_pre:
                chunk += "</pre>"
            chunks.append(chunk)
            current_lines = ["<pre>\n"] if in_pre else []
            current_len = len(current_lines[0]) if current_lines else 0

        if len(line) > limit - 20:
            line = line[: limit - 24] + "...\n"

        current_lines.append(line)
        current_len += len(line)
        if opens > closes:
            in_pre = True
        elif closes > opens:
            in_pre = False

    if current_lines:
        chunk = "".join(current_lines)
        if in_pre and not chunk.endswith("</pre>"):
            chunk += "</pre>"
        chunks.append(chunk)

    return chunks


class TelegramClient:
    """Потокобезопасная обёртка над Telegram Bot API."""

    def __init__(
        self,
        token: str,
        session: requests.Session | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.timeout = timeout
        self._owns_session = session is None
        if session is not None:
            self._poll_session = session
            self._send_session = session
        else:
            self._poll_session = requests.Session()
            self._send_session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            self._send_session.mount("https://", adapter)
        self._send_lock = threading.Lock()

    def close(self) -> None:
        if self._owns_session:
            self._poll_session.close()
            self._send_session.close()

    def _call(
        self,
        method: str,
        *,
        use_poll_session: bool = False,
        timeout: float | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}/{method}"
        req_timeout = self.timeout if timeout is None else timeout

        if use_poll_session:
            resp = self._poll_session.post(url, json=json_body, timeout=req_timeout)
        else:
            with self._send_lock:
                if files is not None:
                    resp = self._send_session.post(url, data=data, files=files, timeout=req_timeout)
                else:
                    resp = self._send_session.post(url, json=json_body, timeout=req_timeout)

        resp.raise_for_status()
        payload = resp.json()
        if not payload.get("ok"):
            desc = payload.get("description") or "Неизвестная ошибка Telegram API"
            raise TelegramAPIError(desc)
        return payload.get("result")

    def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            body["offset"] = offset
        result = self._call(
            "getUpdates",
            use_poll_session=True,
            timeout=float(timeout) + 10.0,
            json_body=body,
        )
        return list(result or [])

    def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        chunks = split_html_chunks(text, limit=4000)
        sent: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            body: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            }
            if reply_markup is not None and idx == len(chunks) - 1:
                body["reply_markup"] = reply_markup
            sent.append(self._call("sendMessage", json_body=body))
        return sent

    def send_document(
        self,
        chat_id: int,
        path: Path,
        caption: str | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:1024]
        with path.open("rb") as fh:
            return self._call(
                "sendDocument",
                timeout=max(self.timeout, 30.0),
                data=data,
                files={"document": (path.name, fh)},
            )

    def answer_callback_query(self, callback_id: str, text: str | None = None) -> bool:
        body: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            body["text"] = text[:200]
        return bool(self._call("answerCallbackQuery", json_body=body))

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        return bool(self._call("setMyCommands", json_body={"commands": commands}))
