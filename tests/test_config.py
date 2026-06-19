import unittest

from telegram_dual_agent.config import AppConfig


class ConfigTests(unittest.TestCase):
    def test_config_loads_required_environment(self):
        config = AppConfig.from_env(
            {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "EVENT_DB_PATH": "/tmp/events.sqlite3",
            }
        )

        self.assertEqual(config.owner_user_id, 42)
        self.assertEqual(config.chat_id, 100)
        self.assertEqual(config.repo_path, "/repo")

    def test_config_reports_missing_environment_keys(self):
        with self.assertRaisesRegex(ValueError, "TELEGRAM_CHAT_ID"):
            AppConfig.from_env(
                {
                    "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                    "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                    "TELEGRAM_OWNER_USER_ID": "42",
                    "TARGET_REPO_PATH": "/repo",
                }
            )


if __name__ == "__main__":
    unittest.main()
