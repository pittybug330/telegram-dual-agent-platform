import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_dual_agent import __main__ as main_module
from telegram_dual_agent.instance_lock import InstanceLock, default_lock_path


class MainTests(unittest.TestCase):
    def test_existing_instance_lock_exits_before_preflight_or_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            lock = InstanceLock(default_lock_path(db_path))
            self.assertTrue(lock.acquire())
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
            }
            stderr = io.StringIO()

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", side_effect=AssertionError("preflight should not run")),
                contextlib.redirect_stderr(stderr),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertIn("Another instance is already polling; exiting.", stderr.getvalue())
            lock.release()


if __name__ == "__main__":
    unittest.main()
