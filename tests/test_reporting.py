import unittest
import subprocess
import tempfile
from pathlib import Path

from telegram_dual_agent.reporting import GitReporter, build_redacted_report, git_changed_paths, redact_secrets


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

    def test_git_reporter_decodes_porcelain_z_paths_and_expands_untracked_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "base.txt").write_text("base\n")
            self._git(repo, "add", "base.txt")
            self._git(repo, "commit", "-m", "initial")
            (repo / "說明.md").write_text("hello\n")
            (repo / "my file.txt").write_text("hello\n")
            (repo / "newdir").mkdir()
            (repo / "newdir" / "a.js").write_text("console.log(1)\n")

            report = GitReporter().build(repo_path=repo, tests="tests OK", risks=[])

            self.assertIn("說明.md", report)
            self.assertIn("my file.txt", report)
            self.assertIn("newdir/a.js", report)
            self.assertNotIn('"\\350', report)
            self.assertNotIn("- newdir/\n", report)
            self.assertNotIn("?? newdir/\n", report)

    def test_git_changed_paths_returns_new_path_for_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "old.txt").write_text("base\n")
            self._git(repo, "add", "old.txt")
            self._git(repo, "commit", "-m", "initial")
            self._git(repo, "mv", "old.txt", "new.txt")

            self.assertEqual(git_changed_paths(repo), ["new.txt"])

    def _git(self, cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


if __name__ == "__main__":
    unittest.main()


class RedactBranchNameTests(unittest.TestCase):
    def test_task_branch_names_survive_redaction_but_real_keys_do_not(self):
        self.assertEqual(
            redact_secrets("branch: codex/task-5aebbb558e80c64e"),
            "branch: codex/task-5aebbb558e80c64e",
        )
        self.assertIn("[REDACTED]", redact_secrets("sk-abc12345678 leak"))
