import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.persistence import EventStore
from telegram_dual_agent.telegram_adapter import (
    TelegramAdapter,
    TelegramPoller,
    TelegramPollingConflict,
    TelegramTransientError,
)


class FakeTransport:
    def __init__(self, updates):
        self.updates = updates
        self.offsets = []
        self.sent = []

    def get_updates(self, *, token, offset, timeout):
        self.offsets.append((token, offset))
        if isinstance(self.updates, dict):
            return self.updates.get(token, [])
        return self.updates

    def send_message(self, *, token, chat_id, text, reply_markup=None):
        self.sent.append(text)

    def answer_callback_query(self, *, token, callback_query_id, text=None):
        self.sent.append(f"answered:{token}:{callback_query_id}:{text}")


class TimeoutTransport(FakeTransport):
    def __init__(self):
        super().__init__([])

    def get_updates(self, *, token, offset, timeout):
        self.offsets.append((token, offset))
        raise TimeoutError("read operation timed out")


class ConflictTransport(FakeTransport):
    def __init__(self):
        super().__init__([])

    def get_updates(self, *, token, offset, timeout):
        self.offsets.append((token, offset))
        raise TelegramPollingConflict("another poller is using this bot token")


class TransientTransport(FakeTransport):
    def __init__(self):
        super().__init__([])

    def get_updates(self, *, token, offset, timeout):
        self.offsets.append((token, offset))
        raise TelegramTransientError("telegram is temporarily unavailable")


class FakeApp:
    def __init__(self):
        self.commands = []

    def handle_command(self, command):
        self.commands.append(command)


class TelegramPollingTests(unittest.TestCase):
    def test_poll_once_dispatches_owner_commands_and_persists_next_offset(self):
        updates = [
            {"update_id": 10, "message": {"from": {"id": 42}, "text": "/status"}},
            {"update_id": 11, "message": {"from": {"id": 7}, "text": "/task ignore"}},
        ]
        transport = FakeTransport(updates)
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            poller = TelegramPoller(adapter=adapter, app=app, store=store, token="claude-token")

            with contextlib.redirect_stderr(io.StringIO()):
                poller.poll_once()

            self.assertEqual([command.name for command in app.commands], ["status"])
            self.assertEqual(store.get_meta("telegram_offset"), "12")

    def test_polls_both_bot_tokens_with_separate_offsets_and_answers_callbacks(self):
        updates = {
            "claude-token": [
                {"update_id": 10, "message": {"from": {"id": 42}, "text": "/status"}},
            ],
            "codex-token": [
                {
                    "update_id": 50,
                    "callback_query": {
                        "id": "cb-1",
                        "from": {"id": 42},
                        "data": "approve:task-1:nonce-1",
                    },
                }
            ],
        }
        transport = FakeTransport(updates)
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            poller = TelegramPoller(
                adapter=adapter,
                app=app,
                store=store,
                tokens={"claude": "claude-token", "codex": "codex-token"},
            )

            with contextlib.redirect_stderr(io.StringIO()):
                poller.poll_once()

            self.assertEqual([command.name for command in app.commands], ["status", "approve"])
            self.assertEqual(store.get_meta("telegram_offset_claude"), "11")
            self.assertEqual(store.get_meta("telegram_offset_codex"), "51")
            self.assertIn("answered:codex-token:cb-1:Received", transport.sent)

    def test_dual_bot_polling_processes_text_only_from_claude_and_callbacks_only_from_codex(self):
        message_update = {"update_id": 10, "message": {"from": {"id": 42}, "text": "/task build"}}
        callback_update = {
            "update_id": 11,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 42},
                "data": "approve:task-1:nonce-1",
            },
        }
        updates = {
            "claude-token": [message_update, callback_update],
            "codex-token": [message_update, callback_update],
        }
        transport = FakeTransport(updates)
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            poller = TelegramPoller(
                adapter=adapter,
                app=app,
                store=store,
                tokens={"claude": "claude-token", "codex": "codex-token"},
            )

            with contextlib.redirect_stderr(io.StringIO()):
                poller.poll_once()

            self.assertEqual([command.name for command in app.commands], ["task", "approve"])
            self.assertIn("answered:codex-token:cb-1:Received", transport.sent)

    def test_codex_private_chat_can_process_text_approval_without_reintroducing_group_duplicates(self):
        updates = {
            "claude-token": [],
            "codex-token": [
                {
                    "update_id": 10,
                    "message": {
                        "from": {"id": 42},
                        "chat": {"id": 42, "type": "private"},
                        "text": "/approve",
                    },
                },
                {
                    "update_id": 11,
                    "message": {
                        "from": {"id": 42},
                        "chat": {"id": -100, "type": "supergroup"},
                        "text": "/task duplicate",
                    },
                },
            ],
        }
        transport = FakeTransport(updates)
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            poller = TelegramPoller(
                adapter=adapter,
                app=app,
                store=store,
                tokens={"claude": "claude-token", "codex": "codex-token"},
            )

            poller.poll_once()

            self.assertEqual([command.name for command in app.commands], ["approve"])

    def test_poll_once_ignores_transient_timeout_without_advancing_offset(self):
        transport = TimeoutTransport()
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            store.set_meta("telegram_offset", "10")
            poller = TelegramPoller(adapter=adapter, app=app, store=store, token="claude-token")

            poller.poll_once()

            self.assertEqual(store.get_meta("telegram_offset"), "10")
            self.assertEqual(app.commands, [])

    def test_poll_once_backs_off_for_transient_telegram_errors_without_advancing_offset(self):
        transport = TransientTransport()
        sleeps = []
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            store.set_meta("telegram_offset", "10")
            poller = TelegramPoller(
                adapter=adapter,
                app=app,
                store=store,
                token="claude-token",
                sleep=sleeps.append,
                backoff_seconds=2,
            )

            with contextlib.redirect_stderr(io.StringIO()):
                poller.poll_once()

            self.assertEqual(sleeps, [2])
            self.assertEqual(store.get_meta("telegram_offset"), "10")
            self.assertEqual(app.commands, [])

    def test_conflict_stops_run_forever_cleanly_before_advancing_offset(self):
        transport = ConflictTransport()
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )
        app = FakeApp()
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            store.set_meta("telegram_offset", "10")
            poller = TelegramPoller(adapter=adapter, app=app, store=store, token="claude-token")

            with contextlib.redirect_stderr(io.StringIO()):
                poller.run_forever()

            self.assertEqual(store.get_meta("telegram_offset"), "10")
            self.assertEqual(app.commands, [])


if __name__ == "__main__":
    unittest.main()
