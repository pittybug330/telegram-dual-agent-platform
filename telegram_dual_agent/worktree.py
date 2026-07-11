from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess


@dataclass(frozen=True)
class WorktreeResult:
    repo_path: Path
    worktree_path: Path
    branch: str
    was_dirty: bool


class WorktreeManager:
    def __init__(self, *, parent_name: str = ".telegram-dual-agent-worktrees"):
        self.parent_name = parent_name

    def prepare(self, *, repo_path: str | Path, task_id: str) -> WorktreeResult:
        repo = Path(repo_path)
        dirty = self._is_dirty(repo)
        self._ensure_head(repo)
        branch = f"codex/task-{task_id}"
        worktree_parent = repo.parent / self.parent_name
        worktree_parent.mkdir(exist_ok=True)
        worktree_path = worktree_parent / f"task-{task_id}"
        if worktree_path.exists():
            shutil.rmtree(worktree_path)
        self._git(repo, "worktree", "prune")
        self._git(repo, "worktree", "add", str(worktree_path), "-B", branch, "HEAD")
        return WorktreeResult(repo_path=repo, worktree_path=worktree_path, branch=branch, was_dirty=dirty)

    def commit_all(self, worktree_path: str | Path, message: str) -> str:
        path = Path(worktree_path)
        self._git(path, "add", "-A")
        status = self._git(path, "status", "--porcelain", capture=True)
        if not status.strip():
            return ""
        self._git(
            path,
            "-c",
            "user.name=telegram-dual-agent",
            "-c",
            "user.email=telegram-dual-agent@example.invalid",
            "commit",
            "-m",
            message,
        )
        return self._git(path, "rev-parse", "HEAD", capture=True).strip()

    def cleanup(
        self,
        *,
        repo_path: str | Path,
        worktree_path: str | Path,
        branch: str,
        delete_branch: bool = False,
    ) -> None:
        path = Path(worktree_path)
        if path.exists():
            self._git(Path(repo_path), "worktree", "remove", str(path), "--force")
        if delete_branch:
            self._git(Path(repo_path), "branch", "-D", branch)

    def reset(self, worktree_path: str | Path) -> None:
        path = Path(worktree_path)
        self._git(path, "reset", "--hard")
        self._git(path, "clean", "-fd")

    def _is_dirty(self, repo: Path) -> bool:
        result = self._git(repo, "status", "--porcelain", capture=True)
        return bool(result.strip())

    def _ensure_head(self, repo: Path) -> None:
        try:
            self._git(repo, "rev-parse", "--verify", "HEAD")
        except subprocess.CalledProcessError:
            self._git(
                repo,
                "-c",
                "user.name=telegram-dual-agent",
                "-c",
                "user.email=telegram-dual-agent@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "init",
            )

    def _git(self, cwd: Path, *args: str, capture: bool = False) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return completed.stdout if capture else ""
