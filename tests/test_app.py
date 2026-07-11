import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.app import BotApp
from telegram_dual_agent.persistence import EventStore


class FakeOrchestrator:
    def __init__(self):
        self.calls = []

    def start_task(self, repo_path, task_text, *, user_id):
        self.calls.append(("task", repo_path, task_text, user_id))
        return "task-1"

    def approve(self, task_id, *, nonce, user_id):
        self.calls.append(("approve", task_id, nonce, user_id))
        return True

    def approve_latest(self, *, user_id):
        self.calls.append(("approve_latest", user_id))
        return True

    def reject(self, task_id, *, nonce, user_id):
        self.calls.append(("reject", task_id, nonce, user_id))
        return True

    def inject(self, task_id, text, *, user_id):
        self.calls.append(("inject", task_id, text, user_id))

    def ref(self, task_id, text, *, user_id):
        self.calls.append(("ref", task_id, text, user_id))

    def revise(self, task_id, text, *, user_id):
        self.calls.append(("revise", task_id, text, user_id))

    def ref_file(self, task_id, *, file_name, mime_type, size, file_bytes, caption, user_id):
        self.calls.append(("ref_file", task_id, file_name, mime_type, size, file_bytes, caption, user_id))

    def abort_latest(self, *, user_id):
        self.calls.append(("abort_latest", user_id))

    def cleanup(self, task_id, *, confirm=False):
        self.calls.append(("cleanup", task_id, confirm))

    def summary_latest(self):
        return "summary"

    def status_latest(self):
        return "status"


class FakeMessenger:
    def __init__(self):
        self.messages = []

    def post_system_message(self, text):
        self.messages.append(text)


class FakeTaskRunner:
    def __init__(self):
        self.submitted = []

    def submit(self, fn):
        self.submitted.append(fn)


class FailingOrchestrator(FakeOrchestrator):
    def approve(self, task_id, *, nonce, user_id):
        raise RuntimeError("approval exploded")


class BotAppTests(unittest.TestCase):
    def test_dispatches_task_approval_inject_abort_cleanup_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            orchestrator = FakeOrchestrator()
            messenger = FakeMessenger()
            app = BotApp(repo_path="/repo", store=store, orchestrator=orchestrator, messenger=messenger)

            app.handle_command(type("Command", (), {"name": "task", "arg": "build", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "approve", "task_id": "task-1", "nonce": "nonce", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "approve", "arg": "task-2 nonce-2", "task_id": None, "nonce": None, "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "inject", "task_id": None, "arg": "more tests", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "ref", "task_id": None, "arg": "https://example.test/spec", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "revise", "task_id": None, "arg": "change direction", "user_id": 42})())
            app.handle_command(
                type(
                    "Command",
                    (),
                    {
                        "name": "ref_file",
                        "task_id": None,
                        "arg": "caption",
                        "user_id": 42,
                        "file_name": "notes.txt",
                        "mime_type": "text/plain",
                        "file_size": 5,
                        "file_bytes": b"hello",
                    },
                )()
            )
            app.handle_command(type("Command", (), {"name": "abort", "arg": "", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "cleanup", "arg": "task-1", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "status", "arg": "", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "summary", "arg": "", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "inject", "task_id": "task-1", "arg": "", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "ref", "task_id": None, "arg": "", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "revise", "task_id": None, "arg": "", "user_id": 42})())

            self.assertEqual(orchestrator.calls[0], ("task", "/repo", "build", 42))
            self.assertEqual(orchestrator.calls[1], ("approve", "task-1", "nonce", 42))
            self.assertEqual(orchestrator.calls[2], ("approve", "task-2", "nonce-2", 42))
            self.assertEqual(orchestrator.calls[3], ("inject", None, "more tests", 42))
            self.assertEqual(orchestrator.calls[4], ("ref", None, "https://example.test/spec", 42))
            self.assertEqual(orchestrator.calls[5], ("revise", None, "change direction", 42))
            self.assertEqual(orchestrator.calls[6], ("ref_file", None, "notes.txt", "text/plain", 5, b"hello", "caption", 42))
            self.assertEqual(orchestrator.calls[7], ("abort_latest", 42))
            self.assertEqual(orchestrator.calls[8], ("cleanup", "task-1", False))
            self.assertIn("status", messenger.messages)
            self.assertIn("summary", messenger.messages)
            self.assertIn("Reply with /inject <text> to add guidance.", messenger.messages)
            self.assertIn("Usage: /ref <網址或文字>", messenger.messages)
            self.assertIn("Usage: /revise <說明>", messenger.messages)

    def test_task_command_is_submitted_to_background_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            orchestrator = FakeOrchestrator()
            messenger = FakeMessenger()
            runner = FakeTaskRunner()
            app = BotApp(
                repo_path="/repo",
                store=store,
                orchestrator=orchestrator,
                messenger=messenger,
                task_runner=runner,
            )

            app.handle_command(type("Command", (), {"name": "task", "arg": "build", "user_id": 42})())

            self.assertEqual(orchestrator.calls, [])
            self.assertEqual(len(runner.submitted), 1)
            runner.submitted[0]()
            self.assertEqual(orchestrator.calls, [("task", "/repo", "build", 42)])
            self.assertEqual(messenger.messages, [])

    def test_task_command_rejects_empty_or_whitespace_argument(self):
        for arg in ("", "   \t"):
            with self.subTest(arg=arg), tempfile.TemporaryDirectory() as tmp:
                store = EventStore(Path(tmp) / "events.sqlite3")
                orchestrator = FakeOrchestrator()
                messenger = FakeMessenger()
                runner = FakeTaskRunner()
                app = BotApp(
                    repo_path="/repo",
                    store=store,
                    orchestrator=orchestrator,
                    messenger=messenger,
                    task_runner=runner,
                )

                app.handle_command(type("Command", (), {"name": "task", "arg": arg, "user_id": 42})())

                self.assertEqual(messenger.messages, ["Usage: /task <任務描述>"])
                self.assertEqual(runner.submitted, [])
                self.assertEqual(orchestrator.calls, [])

    def test_cleanup_parses_confirm_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            orchestrator = FakeOrchestrator()
            app = BotApp(repo_path="/repo", store=store, orchestrator=orchestrator, messenger=FakeMessenger())

            app.handle_command(type("Command", (), {"name": "cleanup", "arg": "task-1 confirm", "user_id": 42})())

            self.assertEqual(orchestrator.calls, [("cleanup", "task-1", True)])

    def test_approve_and_inject_commands_are_submitted_to_background_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            orchestrator = FakeOrchestrator()
            messenger = FakeMessenger()
            runner = FakeTaskRunner()
            app = BotApp(
                repo_path="/repo",
                store=store,
                orchestrator=orchestrator,
                messenger=messenger,
                task_runner=runner,
            )

            app.handle_command(type("Command", (), {"name": "approve", "task_id": "task-1", "nonce": "nonce", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "inject", "task_id": "task-1", "arg": "more tests", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "ref", "task_id": None, "arg": "docs", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "revise", "task_id": None, "arg": "new plan", "user_id": 42})())
            app.handle_command(type("Command", (), {"name": "abort", "arg": "", "user_id": 42})())

            self.assertEqual(orchestrator.calls, [("abort_latest", 42)])
            self.assertEqual(len(runner.submitted), 4)

            for submitted in runner.submitted:
                submitted()

            self.assertEqual(
                orchestrator.calls,
                [
                    ("abort_latest", 42),
                    ("approve", "task-1", "nonce", 42),
                    ("inject", "task-1", "more tests", 42),
                    ("ref", None, "docs", 42),
                    ("revise", None, "new plan", 42),
                ],
            )

    def test_bare_approve_submits_latest_pending_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            orchestrator = FakeOrchestrator()
            messenger = FakeMessenger()
            runner = FakeTaskRunner()
            app = BotApp(
                repo_path="/repo",
                store=store,
                orchestrator=orchestrator,
                messenger=messenger,
                task_runner=runner,
            )

            app.handle_command(type("Command", (), {"name": "approve", "arg": "", "task_id": None, "nonce": None, "user_id": 42})())

            self.assertEqual(orchestrator.calls, [])
            self.assertEqual(len(runner.submitted), 1)
            runner.submitted[0]()
            self.assertEqual(orchestrator.calls, [("approve_latest", 42)])

    def test_background_command_exceptions_are_reported_to_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            messenger = FakeMessenger()
            runner = FakeTaskRunner()
            app = BotApp(
                repo_path="/repo",
                store=store,
                orchestrator=FailingOrchestrator(),
                messenger=messenger,
                task_runner=runner,
            )

            app.handle_command(type("Command", (), {"name": "approve", "task_id": "task-1", "nonce": "nonce", "user_id": 42})())
            runner.submitted[0]()

            self.assertTrue(any("approval exploded" in message for message in messenger.messages))


if __name__ == "__main__":
    unittest.main()
