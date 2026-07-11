import unittest
from pathlib import Path

from telegram_dual_agent.config import AppConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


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
        self.assertTrue(config.skills_enabled)
        self.assertEqual(config.skills_index_path, str(REPO_ROOT / "skills-index.md"))
        self.assertEqual(config.claude_skills_dir, str(Path.home() / ".claude" / "skills"))
        self.assertEqual(config.codex_skills_dir, str(Path.home() / ".codex" / "skills"))
        self.assertEqual(config.max_skills, 3)
        self.assertEqual(config.max_skill_bytes, 6144)
        self.assertEqual(config.agent_turn_timeout, 600)
        self.assertEqual(config.claude_model, "")
        self.assertEqual(config.claude_effort, "")
        self.assertEqual(config.codex_model, "")
        self.assertEqual(config.codex_reasoning_effort, "")

    def test_config_loads_model_settings_from_environment(self):
        config = AppConfig.from_env(
            {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "CLAUDE_MODEL": "sonnet",
                "CLAUDE_EFFORT": "max",
                "CODEX_MODEL": "gpt-5.4",
                "CODEX_REASONING_EFFORT": "high",
            }
        )

        self.assertEqual(config.claude_model, "sonnet")
        self.assertEqual(config.claude_effort, "max")
        self.assertEqual(config.codex_model, "gpt-5.4")
        self.assertEqual(config.codex_reasoning_effort, "high")

    def test_config_loads_skill_settings_from_environment(self):
        config = AppConfig.from_env(
            {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "SKILLS_ENABLED": "off",
                "SKILLS_INDEX_PATH": "/skills/index.md",
                "CLAUDE_SKILLS_DIR": "/claude/skills",
                "CODEX_SKILLS_DIR": "/codex/skills",
                "MAX_SKILLS": "2",
                "MAX_SKILL_BYTES": "1024",
                "AGENT_TURN_TIMEOUT": "120",
            }
        )

        self.assertFalse(config.skills_enabled)
        self.assertEqual(config.skills_index_path, "/skills/index.md")
        self.assertEqual(config.claude_skills_dir, "/claude/skills")
        self.assertEqual(config.codex_skills_dir, "/codex/skills")
        self.assertEqual(config.max_skills, 2)
        self.assertEqual(config.max_skill_bytes, 1024)
        self.assertEqual(config.agent_turn_timeout, 120)
        self.assertEqual(config.event_db_path, str(Path.home() / ".telegram-dual-agent" / "events.sqlite3"))

    def test_config_can_set_state_dir_for_default_event_database(self):
        config = AppConfig.from_env(
            {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "TARGET_REPO_PATH": "/repo",
                "TELEGRAM_AGENT_STATE_DIR": "/state",
            }
        )

        self.assertEqual(config.event_db_path, "/state/events.sqlite3")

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
