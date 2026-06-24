import unittest

from telegram_dual_agent.preflight import PreflightChecker


class PreflightTests(unittest.TestCase):
    def test_reports_missing_commands_and_configuration(self):
        checker = PreflightChecker(
            which=lambda name: "/bin/" + name if name in {"claude", "git"} else None,
            env={
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_OWNER_USER_ID": "42",
            },
        )

        result = checker.check()

        self.assertFalse(result.ok)
        self.assertIn("Install or expose command on PATH: codex", result.messages)
        self.assertIn("Install or expose command on PATH: python3", result.messages)
        self.assertIn("Set required environment variable: TELEGRAM_CODEX_BOT_TOKEN", result.messages)

    def test_passes_when_all_commands_and_env_exist(self):
        checker = PreflightChecker(
            which=lambda name: "/bin/" + name,
            env={
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
            },
            command_output=lambda argv: "Usage: codex exec --output-schema schema.json --json --sandbox read-only",
        )

        self.assertTrue(checker.check().ok)

    def test_command_path_environment_overrides_path_lookup(self):
        checker = PreflightChecker(
            which=lambda name: "/bin/" + name if name in {"python3", "git"} else None,
            env={
                "CLAUDE_BIN": "/custom/claude",
                "CODEX_BIN": "/custom/codex",
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
            },
            command_output=lambda argv: "Usage: codex exec --output-schema schema.json --json --sandbox read-only",
        )

        result = checker.check()

        self.assertTrue(result.ok)

    def test_reports_missing_codex_exec_capabilities(self):
        checker = PreflightChecker(
            which=lambda name: "/bin/" + name,
            env={
                "TELEGRAM_CLAUDE_BOT_TOKEN": "claude-token",
                "TELEGRAM_CODEX_BOT_TOKEN": "codex-token",
                "TELEGRAM_OWNER_USER_ID": "42",
            },
            command_output=lambda argv: "Usage: codex exec --sandbox read-only",
        )

        result = checker.check()

        self.assertFalse(result.ok)
        self.assertIn("Codex CLI is missing required exec flag: --output-schema", result.messages)
        self.assertIn("Codex CLI is missing required exec flag: --json", result.messages)


if __name__ == "__main__":
    unittest.main()
