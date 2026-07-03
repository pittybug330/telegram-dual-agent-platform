import unittest
from unittest.mock import patch

from telegram_dual_agent.preflight import PreflightChecker, _command_output


class PreflightTests(unittest.TestCase):
    def test_reports_missing_commands_only(self):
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
        self.assertIn("Codex CLI is missing required capability: codex exec flag --output-schema", result.messages)
        self.assertIn("Codex CLI is missing required capability: codex exec flag --json", result.messages)

    def test_command_output_uses_timeout(self):
        class Completed:
            stdout = "out"
            stderr = "err"

        with patch("telegram_dual_agent.preflight.subprocess.run", return_value=Completed()) as run:
            self.assertEqual(_command_output(["codex", "exec", "--help"]), "out\nerr")

        self.assertEqual(run.call_args.kwargs["timeout"], 30)


if __name__ == "__main__":
    unittest.main()
