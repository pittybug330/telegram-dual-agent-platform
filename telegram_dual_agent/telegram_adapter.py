from __future__ import annotations

from dataclasses import dataclass
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


@dataclass(frozen=True)
class TelegramCommand:
    name: str
    arg: str = ""
    task_id: str | None = None
    nonce: str | None = None
    user_id: int | None = None
    callback_query_id: str | None = None


class TelegramPollingConflict(RuntimeError):
    pass


class TelegramTransientError(RuntimeError):
    pass


class TelegramHttpTransport:
    def get_updates(self, *, token: str, offset: int, timeout: int) -> list[dict]:
        params = urllib.parse.urlencode({"offset": offset, "timeout": timeout})
        url = f"https://api.telegram.org/bot{token}/getUpdates?{params}"
        try:
            raw = urllib.request.urlopen(url, timeout=timeout + 5).read()
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise TelegramPollingConflict("Telegram 409 Conflict: another poller is using this bot token") from exc
            raise TelegramTransientError(f"Telegram getUpdates HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise TelegramTransientError(f"Telegram getUpdates network error: {exc.reason}") from exc
        payload = json.loads(raw.decode())
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram getUpdates failed: {payload}")
        return list(payload.get("result", []))

    def send_message(self, *, token: str, chat_id: int, text: str, reply_markup: dict | None = None) -> None:
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        data = urllib.parse.urlencode(payload).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        _read_ok_response(url, data=data)

    def answer_callback_query(self, *, token: str, callback_query_id: str, text: str | None = None) -> None:
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        data = urllib.parse.urlencode(payload).encode()
        url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
        _read_ok_response(url, data=data)


class TelegramAdapter:
    def __init__(
        self,
        *,
        claude_token: str,
        codex_token: str,
        owner_user_id: int,
        chat_id: int,
        transport=None,
    ):
        self.claude_token = claude_token
        self.codex_token = codex_token
        self.owner_user_id = owner_user_id
        self.chat_id = chat_id
        self.transport = transport or TelegramHttpTransport()

    def post_agent_message(self, actor: str, text: str) -> None:
        token = self.claude_token if actor == "claude" else self.codex_token
        self._send_chunked(token=token, text=text)

    def post_system_message(self, text: str) -> None:
        self._send_chunked(token=self.codex_token, text=text)

    def post_approval_request(self, task_id: str, nonce: str, summary: str) -> None:
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "Approve", "callback_data": f"approve:{task_id}:{nonce}"},
                    {"text": "Reject", "callback_data": f"reject:{task_id}:{nonce}"},
                    {"text": "Inject", "callback_data": f"inject:{task_id}:{nonce}"},
                ]
            ]
        }
        self.transport.send_message(
            token=self.codex_token,
            chat_id=self.chat_id,
            text=summary,
            reply_markup=reply_markup,
        )

    def parse_update(self, update: dict) -> TelegramCommand | None:
        message = update.get("message")
        if message:
            user_id = int(message.get("from", {}).get("id", 0))
            if user_id != self.owner_user_id:
                return None
            return self._parse_text_command(message.get("text", ""), user_id=user_id)

        callback = update.get("callback_query")
        if callback:
            user_id = int(callback.get("from", {}).get("id", 0))
            if user_id != self.owner_user_id:
                return None
            parts = str(callback.get("data", "")).split(":", 2)
            if len(parts) != 3:
                return None
            name, task_id, nonce = parts
            return TelegramCommand(
                name=name,
                task_id=task_id,
                nonce=nonce,
                user_id=user_id,
                callback_query_id=callback.get("id"),
            )

        return None

    def _parse_text_command(self, text: str, *, user_id: int) -> TelegramCommand | None:
        if not text.startswith("/"):
            return None
        command, _, arg = text[1:].partition(" ")
        command = command.split("@", 1)[0]
        return TelegramCommand(name=command, arg=arg.strip(), user_id=user_id)

    def _send_chunked(self, *, token: str, text: str) -> None:
        for chunk in _chunks(text, 4096):
            self.transport.send_message(token=token, chat_id=self.chat_id, text=chunk)


def _chunks(text: str, size: int):
    if not text:
        yield ""
        return
    for index in range(0, len(text), size):
        yield text[index : index + size]


class TelegramPoller:
    def __init__(
        self,
        *,
        adapter: TelegramAdapter,
        app,
        store,
        token: str | None = None,
        tokens: dict[str, str] | None = None,
        timeout: int = 30,
        sleep=None,
        backoff_seconds: int = 5,
    ):
        self.adapter = adapter
        self.app = app
        self.store = store
        if tokens is None:
            if token is None:
                raise ValueError("TelegramPoller requires token or tokens")
            tokens = {"default": token}
        self.tokens = tokens
        self.timeout = timeout
        self.sleep = sleep or time.sleep
        self.backoff_seconds = backoff_seconds

    def poll_once(self) -> None:
        for label, token in self.tokens.items():
            self._poll_token(label=label, token=token)

    def _poll_token(self, *, label: str, token: str) -> None:
        offset_key = "telegram_offset" if label == "default" else f"telegram_offset_{label}"
        offset = int(self.store.get_meta(offset_key) or "0")
        try:
            updates = self.adapter.transport.get_updates(token=token, offset=offset, timeout=self.timeout)
        except TimeoutError:
            return
        except TelegramTransientError as exc:
            print(str(exc), file=sys.stderr)
            self.sleep(self.backoff_seconds)
            return
        max_seen = offset - 1
        for update in updates:
            max_seen = max(max_seen, int(update.get("update_id", max_seen)))
            if not self._accepts_update(label, update):
                continue
            command = self.adapter.parse_update(update)
            if command is not None:
                if command.callback_query_id:
                    self.adapter.transport.answer_callback_query(
                        token=token,
                        callback_query_id=command.callback_query_id,
                        text="Received",
                    )
                self.app.handle_command(command)
        if updates:
            self.store.set_meta(offset_key, str(max_seen + 1))

    def run_forever(self) -> None:
        while True:
            try:
                self.poll_once()
            except TelegramPollingConflict as exc:
                print(str(exc), file=sys.stderr)
                return

    def _accepts_update(self, label: str, update: dict) -> bool:
        if label == "claude":
            return "message" in update
        if label == "codex":
            if "callback_query" in update:
                return True
            message = update.get("message")
            if not message:
                return False
            return message.get("chat", {}).get("type") == "private"
        return True


def _read_ok_response(url: str, *, data: bytes) -> dict:
    raw = urllib.request.urlopen(url, data=data, timeout=30).read()
    payload = json.loads(raw.decode())
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API call failed: {payload}")
    return payload
