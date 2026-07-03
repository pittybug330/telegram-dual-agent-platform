import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.audit import TranscriptWriter


class TranscriptTests(unittest.TestCase):
    def test_transcript_appends_human_readable_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = TranscriptWriter(Path(tmp))

            writer.append_event(
                "task-1",
                {
                    "ts": "2026-01-01T00:00:00Z",
                    "actor": "claude",
                    "type": "plan",
                    "payload": {"text": "Plan body", "fields": {"status": "PROPOSING"}},
                    "session_id": "claude-1",
                },
            )
            writer.append_event(
                "task-1",
                {
                    "ts": "2026-01-01T00:00:01Z",
                    "actor": "codex",
                    "type": "review",
                    "payload": {"text": "Review body", "fields": {"verdict": "APPROVE"}},
                    "session_id": "codex-1",
                },
            )

            text = (Path(tmp) / "discussion-task-1.md").read_text()
            self.assertIn("claude plan", text)
            self.assertIn("Plan body", text)
            self.assertIn("codex review", text)
            self.assertIn("codex-1", text)

    def test_transcript_redacts_secrets_in_fields_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = TranscriptWriter(Path(tmp))

            writer.append_event(
                "task-1",
                {
                    "ts": "2026-01-01T00:00:00Z",
                    "actor": "system",
                    "type": "error",
                    "payload": {
                        "text": "token=123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcd",
                        "fields": {"error": "Authorization: Bearer secret-token"},
                    },
                    "session_id": None,
                },
            )

            text = (Path(tmp) / "discussion-task-1.md").read_text()
            self.assertIn("[REDACTED]", text)
            self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", text)
            self.assertNotIn("secret-token", text)
