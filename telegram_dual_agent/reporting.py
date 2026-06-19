from __future__ import annotations

import re
from pathlib import Path
import subprocess


SECRET_PATTERNS = [
    re.compile(r"(sk-[A-Za-z0-9_-]{8,})"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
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


class GitReporter:
    def build(self, *, repo_path: str | Path, tests: str, risks: list[str]) -> str:
        repo = Path(repo_path)
        changed_files = self._changed_files(repo)
        diff_stat = self._git(repo, "diff", "HEAD", "--stat")
        status = self._git(repo, "status", "--porcelain")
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
        return bool(self._git(repo, "status", "--porcelain").strip())

    def _changed_files(self, repo: Path) -> list[str]:
        files: list[str] = []
        for line in self._git(repo, "status", "--porcelain").splitlines():
            if not line:
                continue
            path = line[3:] if len(line) > 3 else line
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.append(path)
        return files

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
