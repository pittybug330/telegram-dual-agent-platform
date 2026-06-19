import unittest
import subprocess
import tempfile
from pathlib import Path

from telegram_dual_agent.reporting import GitReporter, build_redacted_report


class ReportingTests(unittest.TestCase):
    def test_redacted_report_summarizes_without_leaking_secret_values(self):
        report = build_redacted_report(
            changed_files=["app.py", ".env"],
            diff_stat=" app.py | 10 +++++-----\n .env | 1 +",
            tests="pytest passed with API_KEY=sk-live-secret",
            risks=["Needs manual UI review"],
        )

        self.assertIn("app.py", report)
        self.assertIn(".env", report)
        self.assertIn("[REDACTED]", report)
        self.assertNotIn("sk-live-secret", report)
        self.assertIn("Needs manual UI review", report)

    def test_redacts_bearer_and_telegram_bot_tokens(self):
        report = build_redacted_report(
            changed_files=["app.py"],
            diff_stat="ok",
            tests="Authorization: Bearer secret-token\nbot123456:ABCDEF-secret-token",
            risks=[],
        )

        self.assertIn("[REDACTED]", report)
        self.assertNotIn("secret-token", report)

    def test_git_reporter_reads_changed_files_and_diff_stat(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('base')\n")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")
            (repo / "app.py").write_text("print('changed')\n")

            report = GitReporter().build(repo_path=repo, tests="pytest OK", risks=["manual check"])

            self.assertIn("app.py", report)
            self.assertIn("pytest OK", report)
            self.assertIn("manual check", report)

    def test_git_reporter_includes_staged_and_untracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('base')\n")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")
            (repo / "app.py").write_text("print('staged')\n")
            self._git(repo, "add", "app.py")
            (repo / "new.py").write_text("print('new')\n")

            report = GitReporter().build(repo_path=repo, tests="pytest OK", risks=[])

            self.assertIn("app.py", report)
            self.assertIn("new.py", report)
            self.assertNotIn("No diff", report)

    def _git(self, cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


if __name__ == "__main__":
    unittest.main()
