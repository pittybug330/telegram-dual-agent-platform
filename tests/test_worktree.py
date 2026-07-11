import subprocess
import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.worktree import WorktreeManager


class WorktreeTests(unittest.TestCase):
    def test_commit_all_stages_everything_and_returns_commit_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            (repo / "result.txt").write_text("done\n")

            manager = WorktreeManager()
            self.assertTrue(hasattr(manager, "commit_all"), "WorktreeManager.commit_all is required")
            commit_hash = manager.commit_all(repo, "task abc: build result")

            self.assertEqual(commit_hash, self._git(repo, "rev-parse", "HEAD").strip())
            self.assertEqual(self._git(repo, "show", "--format=%s", "--no-patch").strip(), "task abc: build result")
            self.assertEqual(self._git(repo, "status", "--porcelain"), "")

    def test_commit_all_returns_empty_string_when_there_are_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            (repo / "base.txt").write_text("base\n")
            manager = WorktreeManager()
            self.assertTrue(hasattr(manager, "commit_all"), "WorktreeManager.commit_all is required")
            first_hash = manager.commit_all(repo, "initial")

            result = manager.commit_all(repo, "nothing new")

            self.assertEqual(result, "")
            self.assertEqual(self._git(repo, "rev-parse", "HEAD").strip(), first_hash)

    def test_dirty_repo_gets_isolated_worktree_without_touching_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('base')\n")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")
            (repo / "app.py").write_text("print('dirty')\n")

            result = WorktreeManager().prepare(repo_path=repo, task_id="abc123")

            self.assertTrue(result.worktree_path.exists())
            self.assertNotEqual(result.worktree_path, repo)
            self.assertTrue(result.branch.startswith("codex/task-abc123"))
            self.assertEqual((repo / "app.py").read_text(), "print('dirty')\n")
            self.assertEqual((result.worktree_path / "app.py").read_text(), "print('base')\n")

    def test_cleanup_removes_worktree_but_preserves_branch_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('base')\n")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")
            manager = WorktreeManager()
            result = manager.prepare(repo_path=repo, task_id="abc123")

            manager.cleanup(repo_path=repo, worktree_path=result.worktree_path, branch=result.branch)

            branches = self._git(repo, "branch", "--list", result.branch)
            self.assertNotEqual(branches.strip(), "")
            self.assertFalse(result.worktree_path.exists())

            manager.cleanup(
                repo_path=repo,
                worktree_path=result.worktree_path,
                branch=result.branch,
                delete_branch=True,
            )

            self.assertEqual(self._git(repo, "branch", "--list", result.branch).strip(), "")

    def test_prepare_succeeds_for_fresh_git_init_without_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")

            result = WorktreeManager().prepare(repo_path=repo, task_id="fresh")

            self.assertTrue(result.worktree_path.exists())
            self.assertTrue((result.worktree_path / ".git").exists() or (result.worktree_path / ".git").is_file())

    def test_prepare_same_task_id_twice_reuses_branch_with_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text("print('base')\n")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "initial")
            manager = WorktreeManager()

            first = manager.prepare(repo_path=repo, task_id="again")
            second = manager.prepare(repo_path=repo, task_id="again")

            self.assertEqual(first.worktree_path, second.worktree_path)
            self.assertTrue(second.worktree_path.exists())

    def _git(self, cwd, *args):
        completed = subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return completed.stdout


if __name__ == "__main__":
    unittest.main()
