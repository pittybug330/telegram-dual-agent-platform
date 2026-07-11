from __future__ import annotations

import re
import shlex
from pathlib import Path
import subprocess


SECRET_PATTERNS = [
    re.compile(r"(\bsk-[A-Za-z0-9_-]{8,})"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"bot\d+:[A-Za-z0-9_-]+", re.IGNORECASE),
    re.compile(r"((?:api|access|secret|token|key)[_-]?[A-Za-z0-9]*\s*=\s*)[^\s]+", re.IGNORECASE),
]


def build_redacted_report(
    *,
    changed_files: list[str],
    diff_stat: str,
    tests: str,
    risks: list[str],
) -> str:
    body = "\n".join(
        [
            "Execution report",
            "",
            "Changed files:",
            *[f"- {path}" for path in changed_files],
            "",
            "Diff stat:",
            diff_stat,
            "",
            "Tests:",
            tests,
            "",
            "Remaining risks:",
            *[f"- {risk}" for risk in risks],
        ]
    )
    return redact_secrets(body)


def redact_secrets(text: str) -> str:
    redacted = text
    for pattern in SECRET_PATTERNS:
        if pattern.groups >= 2:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def build_delivery_report(
    *,
    repo_path: str | Path,
    branch: str,
    commit_hash: str,
    worktree_path: str | Path,
    verification: str,
) -> str:
    return "\n".join(
        [
            "交付",
            f"branch: {branch}",
            f"commit: {commit_hash}",
            f"worktree: {worktree_path}",
            f"merge: cd {shlex.quote(str(repo_path))} && git merge {shlex.quote(branch)}",
            f"驗收摘要: {redact_secrets(verification[:500])}",
        ]
    )


class GitReporter:
    def build(self, *, repo_path: str | Path, tests: str, risks: list[str]) -> str:
        repo = Path(repo_path)
        changed_files = git_changed_paths(repo)
        diff_stat = self._git(repo, "diff", "HEAD", "--stat")
        status = "\n".join(_git_status_lines(repo))
        if status:
            diff_stat = (diff_stat.rstrip() + "\n\nStatus:\n" + status).strip()
        diff_stat = diff_stat or "No diff"
        return build_redacted_report(
            changed_files=changed_files,
            diff_stat=diff_stat,
            tests=tests,
            risks=risks,
        )

    def has_changes(self, *, repo_path: str | Path) -> bool:
        repo = Path(repo_path)
        return bool(git_changed_paths(repo))

    def _git(self, cwd: Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return completed.stdout


def git_changed_paths(repo: str | Path) -> list[str]:
    return [path for _, path in git_status_entries(repo)]


def git_status_entries(repo: str | Path) -> list[tuple[str, str]]:
    completed = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "-uall"],
        cwd=Path(repo),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    chunks = completed.stdout.decode("utf-8", errors="replace").split("\0")
    entries: list[tuple[str, str]] = []
    index = 0
    while index < len(chunks):
        chunk = chunks[index]
        index += 1
        if not chunk:
            continue
        status = chunk[:2]
        path = chunk[3:]
        if status[0] in {"R", "C"} or status[1] in {"R", "C"}:
            if index < len(chunks):
                index += 1
        entries.append((status, path))
    return entries


def _git_status_lines(repo: str | Path) -> list[str]:
    return [f"{status} {path}" for status, path in git_status_entries(repo)]
