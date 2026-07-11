from __future__ import annotations

from dataclasses import dataclass
import dataclasses
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .reporting import redact_secrets


@dataclass(frozen=True)
class TelegramCommand:
    name: str
    arg: str = ""
    task_id: str | None = None
    nonce: str | None = None
    user_id: int | None = None
    callback_query_id: str | None = None
    file_id: str | None = None
    file_name: str | None = None
    file_size: int | None = None
    mime_type: str | None = None
    file_bytes: bytes | None = None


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

    def get_file(self, *, token: str, file_id: str) -> bytes:
        params = urllib.parse.urlencode({"file_id": file_id})
        url = f"https://api.telegram.org/bot{token}/getFile?{params}"
        try:
            raw = urllib.request.urlopen(url, timeout=30).read()
        except urllib.error.HTTPError as exc:
            raise TelegramTransientError(f"Telegram getFile HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise TelegramTransientError(f"Telegram getFile network error: {exc.reason}") from exc
        payload = json.loads(raw.decode())
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram getFile failed: {payload}")
        file_path = str(payload.get("result", {}).get("file_path", ""))
        if not file_path:
            raise RuntimeError("Telegram getFile failed: missing file_path")
        file_url = f"https://api.telegram.org/file/bot{token}/{urllib.parse.quote(file_path)}"
        try:
            return urllib.request.urlopen(file_url, timeout=30).read()
        except urllib.error.HTTPError as exc:
            raise TelegramTransientError(f"Telegram file download HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise TelegramTransientError(f"Telegram file download network error: {exc.reason}") from exc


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
            text=redact_secrets(summary),
            reply_markup=reply_markup,
        )

    def parse_update(self, update: dict) -> TelegramCommand | None:
        message = update.get("message")
        if message:
            user_id = int(message.get("from", {}).get("id", 0))
            if user_id != self.owner_user_id:
                return None
            if not self._chat_allowed(message.get("chat", {})):
                return None
            document = message.get("document")
            if isinstance(document, dict):
                return TelegramCommand(
                    name="ref_file",
                    arg=str(message.get("caption", "") or ""),
                    user_id=user_id,
                    file_id=str(document.get("file_id", "") or ""),
                    file_name=str(document.get("file_name", "") or "reference"),
                    file_size=int(document.get("file_size", 0) or 0),
                    mime_type=str(document.get("mime_type", "") or "application/octet-stream"),
                )
            if message.get("photo"):
                return TelegramCommand(name="unsupported_photo", arg="請以檔案(document)方式傳送", user_id=user_id)
            return self._parse_text_command(message.get("text", ""), user_id=user_id)

        callback = update.get("callback_query")
        if callback:
            user_id = int(callback.get("from", {}).get("id", 0))
            if user_id != self.owner_user_id:
                return None
            message = callback.get("message")
            if isinstance(message, dict) and not self._chat_allowed(message.get("chat", {})):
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
        parts = text[1:].split(None, 1)
        command = parts[0] if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""
        command = command.split("@", 1)[0]
        return TelegramCommand(name=command, arg=arg, user_id=user_id)

    def _send_chunked(self, *, token: str, text: str) -> None:
        for chunk in _chunks(redact_secrets(text), 4096):
            self.transport.send_message(token=token, chat_id=self.chat_id, text=chunk)

    def _chat_allowed(self, chat: dict) -> bool:
        if not chat:
            return True
        chat_id = int(chat.get("id", 0))
        if chat_id == self.chat_id:
            return True
        return chat.get("type") == "private" and chat_id == self.owner_user_id


def _chunks(text: str, size: int):
    if not text:
        yield ""
        return
    for index in range(0, len(text), size):
        yield text[index : index + size]


def _with_file_bytes(command: TelegramCommand, file_bytes: bytes) -> TelegramCommand:
    return dataclasses.replace(command, file_bytes=file_bytes)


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
        for update in updates:
            update_id = int(update.get("update_id", offset - 1))
            try:
                if not self._accepts_update(label, update):
                    continue
                command = self.adapter.parse_update(update)
                if command is not None:
                    if command.callback_query_id:
                        try:
                            self.adapter.transport.answer_callback_query(
                                token=token,
                                callback_query_id=command.callback_query_id,
                                text="Received",
                            )
                        except Exception as exc:
                            print(f"Telegram answerCallbackQuery failed: {exc}", file=sys.stderr)
                    if command.name == "ref_file" and command.file_id:
                        try:
                            command = _with_file_bytes(
                                command,
                                self.adapter.transport.get_file(token=token, file_id=command.file_id),
                            )
                        except Exception as exc:
                            safe_error = redact_secrets(str(exc))
                            print(f"Telegram file download failed: {safe_error}", file=sys.stderr)
                            self.adapter.post_system_message(f"檔案下載失敗:{safe_error}")
                            continue
                    try:
                        self.app.handle_command(command)
                    except Exception as exc:
                        print(f"Command handling failed: {exc}", file=sys.stderr)
                        try:
                            self.adapter.post_system_message(f"Command failed: {exc}")
                        except Exception as send_exc:
                            print(f"Telegram error report failed: {send_exc}", file=sys.stderr)
            finally:
                self.store.set_meta(offset_key, str(update_id + 1))

    def run_forever(self) -> None:
        if len(self.tokens) > 1:
            self._run_tokens_forever()
            return
        while True:
            try:
                self.poll_once()
            except TelegramPollingConflict as exc:
                print(str(exc), file=sys.stderr)
                return
            except Exception as exc:
                print(f"Telegram polling failed: {exc}", file=sys.stderr)
                self.sleep(self.backoff_seconds)

    def _run_tokens_forever(self) -> None:
        stop = threading.Event()
        threads = [
            threading.Thread(target=self._run_token_forever, args=(label, token, stop), daemon=True)
            for label, token in self.tokens.items()
        ]
        for thread in threads:
            thread.start()
        while not stop.is_set():
            if not any(thread.is_alive() for thread in threads):
                return
            self.sleep(0.1)
        for thread in threads:
            thread.join(timeout=1)

    def _run_token_forever(self, label: str, token: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self._poll_token(label=label, token=token)
            except TelegramPollingConflict as exc:
                print(str(exc), file=sys.stderr)
                stop.set()
                return
            except Exception as exc:
                print(f"Telegram polling failed: {exc}", file=sys.stderr)
                self.sleep(self.backoff_seconds)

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


def _read_ok_response(url: str, *, data: bytes, retry: bool = True) -> dict:
    try:
        raw = urllib.request.urlopen(url, data=data, timeout=30).read()
    except urllib.error.HTTPError as exc:
        if exc.code == 429 and retry:
            retry_after = _retry_after(exc)
            time.sleep(retry_after)
            return _read_ok_response(url, data=data, retry=False)
        raise TelegramTransientError(f"Telegram API HTTP error {exc.code}: {_http_error_body(exc)}") from exc
    except urllib.error.URLError as exc:
        raise TelegramTransientError(f"Telegram API network error: {exc.reason}") from exc
    payload = json.loads(raw.decode())
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API call failed: {payload}")
    return payload


def _retry_after(exc: urllib.error.HTTPError) -> float:
    try:
        payload = json.loads(_http_error_body(exc))
    except json.JSONDecodeError:
        return 1.0
    parameters = payload.get("parameters", {}) if isinstance(payload, dict) else {}
    retry_after = parameters.get("retry_after", 1)
    try:
        return float(retry_after)
    except (TypeError, ValueError):
        return 1.0


def _http_error_body(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:
        return str(exc)
