import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_dual_agent import __main__ as main_module
from telegram_dual_agent.instance_lock import InstanceLock
from telegram_dual_agent.persistence import EventStore


class MainTests(unittest.TestCase):
    def test_existing_instance_lock_exits_before_preflight_or_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            lock = InstanceLock(db_path.parent / "agent.lock")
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

    def test_main_wires_skill_catalog_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            index_path = Path(tmp) / "skills-index.md"
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
                "SKILLS_INDEX_PATH": str(index_path),
                "CLAUDE_SKILLS_DIR": str(Path(tmp) / "claude"),
                "CODEX_SKILLS_DIR": str(Path(tmp) / "codex"),
                "MAX_SKILLS": "2",
                "MAX_SKILL_BYTES": "512",
            }
            captured = {}

            class FakeSkillCatalog:
                def __init__(self, *args, **kwargs):
                    captured["catalog_args"] = args
                    captured["catalog_kwargs"] = kwargs

            def fake_orchestrator(*args, **kwargs):
                captured["skill_catalog"] = kwargs["skill_catalog"]
                return object()

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", return_value=type("Check", (), {"ok": True, "messages": []})()),
                patch.object(main_module, "SkillCatalog", FakeSkillCatalog, create=True),
                patch.object(main_module, "Orchestrator", side_effect=fake_orchestrator),
                patch.object(main_module.TelegramPoller, "run_forever", return_value=None),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertIsInstance(captured["skill_catalog"], FakeSkillCatalog)
            self.assertEqual(captured["catalog_args"], (str(index_path), str(Path(tmp) / "claude"), str(Path(tmp) / "codex")))
            self.assertEqual(captured["catalog_kwargs"], {"max_skills": 2, "max_skill_bytes": 512})

    def test_main_does_not_create_skill_catalog_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
                "SKILLS_ENABLED": "off",
            }
            captured = {}

            def fake_orchestrator(*args, **kwargs):
                captured["skill_catalog"] = kwargs["skill_catalog"]
                return object()

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", return_value=type("Check", (), {"ok": True, "messages": []})()),
                patch.object(main_module, "SkillCatalog", side_effect=AssertionError("SkillCatalog should not be created"), create=True),
                patch.object(main_module, "Orchestrator", side_effect=fake_orchestrator),
                patch.object(main_module.TelegramPoller, "run_forever", return_value=None),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertIsNone(captured["skill_catalog"])

    def test_main_passes_agent_turn_timeout_to_process_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
                "SKILLS_ENABLED": "off",
                "AGENT_TURN_TIMEOUT": "123",
            }
            captured = {}

            class FakeProcessRunner:
                def __init__(self, *, registry=None, timeout=600):
                    captured["timeout"] = timeout

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", return_value=type("Check", (), {"ok": True, "messages": []})()),
                patch.object(main_module, "ProcessRunner", FakeProcessRunner),
                patch.object(main_module.TelegramPoller, "run_forever", return_value=None),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertEqual(captured["timeout"], 123)

    def test_main_passes_model_settings_to_headless_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
                "SKILLS_ENABLED": "off",
                "CLAUDE_MODEL": "sonnet",
                "CLAUDE_EFFORT": "max",
                "CODEX_MODEL": "gpt-5.4",
                "CODEX_REASONING_EFFORT": "high",
            }
            captured = {}

            def fake_runtime(**kwargs):
                captured.update(kwargs)
                return object()

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", return_value=type("Check", (), {"ok": True, "messages": []})()),
                patch.object(main_module, "HeadlessAgentRuntime", side_effect=fake_runtime),
                patch.object(main_module.TelegramPoller, "run_forever", return_value=None),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertEqual(captured["claude_model"], "sonnet")
            self.assertEqual(captured["claude_effort"], "max")
            self.assertEqual(captured["codex_model"], "gpt-5.4")
            self.assertEqual(captured["codex_reasoning_effort"], "high")

    def test_main_posts_restart_notice_for_interrupted_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            store = EventStore(db_path)
            store.create_task(repo_path="/repo")
            sent = []
            env = {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": str(db_path),
                "SKILLS_ENABLED": "off",
            }

            class FakeAdapter:
                def __init__(self, **kwargs):
                    pass

                def post_system_message(self, text):
                    sent.append(text)

            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(main_module.PreflightChecker, "check", return_value=type("Check", (), {"ok": True, "messages": []})()),
                patch.object(main_module, "TelegramAdapter", FakeAdapter),
                patch.object(main_module.TelegramPoller, "run_forever", return_value=None),
            ):
                exit_code = main_module.main()

            self.assertEqual(exit_code, 0)
            self.assertEqual(sent, ["重啟:1 個中斷任務標為 FAILED"])


if __name__ == "__main__":
    unittest.main()
