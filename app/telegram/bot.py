from __future__ import annotations

import json
import mimetypes
import urllib.request
import uuid
from pathlib import Path
from typing import Any


class TelegramError(RuntimeError):
    pass


class TelegramBot:
    def __init__(self, token: str, authorized_chat_id: str):
        self.token = token
        self.authorized_chat_id = str(authorized_chat_id)
        self.base_url = f"https://api.telegram.org/bot{token}"

    def is_authorized(self, chat_id: str | int | None) -> bool:
        return bool(chat_id is not None and str(chat_id) == self.authorized_chat_id)

    def call_json(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> Any:
        req = urllib.request.Request(
            f"{self.base_url}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise TelegramError(f"Telegram {method} failed: {data}")
        return data.get("result")

    def send_message(self, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": self.authorized_chat_id, "text": text[:4096]}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call_json("sendMessage", payload)

    def send_photo(self, photo_path: Path, caption: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        boundary = f"----YtAuto{uuid.uuid4().hex}"
        parts: list[bytes] = []

        def add_field(name: str, val: str) -> None:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8"))

        add_field("chat_id", self.authorized_chat_id)
        add_field("caption", caption[:1024])
        if reply_markup:
            add_field("reply_markup", json.dumps(reply_markup))

        mime = mimetypes.guess_type(photo_path.name)[0] or "image/jpeg"
        parts.append(
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{photo_path.name}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
            + photo_path.read_bytes()
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            f"{self.base_url}/sendPhoto",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=35.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise TelegramError(f"Telegram sendPhoto failed: {data}")
        return data["result"]

    def clear_buttons(self, message_id: int) -> None:
        try:
            self.call_json(
                "editMessageReplyMarkup",
                {"chat_id": self.authorized_chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
            )
        except Exception:
            pass

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        try:
            self.call_json("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text[:190]})
        except Exception:
            pass

    def get_updates(self, offset: int = 0, timeout: int = 0) -> list[dict[str, Any]]:
        return self.call_json("getUpdates", {"offset": offset, "timeout": timeout}, timeout=max(10.0, timeout + 10.0))
