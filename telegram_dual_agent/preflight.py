from __future__ import annotations

from dataclasses import dataclass
import os
import shutil
import subprocess
from typing import Callable, Mapping


REQUIRED_COMMANDS = ("claude", "codex", "python3", "git")
COMMAND_ENV_OVERRIDES = {"claude": "CLAUDE_BIN", "codex": "CODEX_BIN"}
REQUIRED_CODEX_EXEC_FLAGS = ("--output-schema", "--json", "--sandbox")


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    messages: list[str]


class PreflightChecker:
    def __init__(
        self,
        *,
        which: Callable[[str], str | None] | None = None,
        env: Mapping[str, str] | None = None,
        command_output: Callable[[list[str]], str] | None = None,
    ):
        self.which = which or shutil.which
        self.env = env or os.environ
        self.command_output = command_output or _command_output

    def check(self) -> PreflightResult:
        missing_commands = [
            name
            for name in REQUIRED_COMMANDS
            if self.which(name) is None and not self.env.get(COMMAND_ENV_OVERRIDES.get(name, ""))
        ]
        missing_capabilities = []
        if "codex" not in missing_commands:
            missing_capabilities = self._missing_codex_exec_capabilities()
        messages = [f"Install or expose command on PATH: {name}" for name in missing_commands]
        for capability in missing_capabilities:
            messages.append(f"Codex CLI is missing required capability: {capability}")
        return PreflightResult(
            ok=not missing_commands and not missing_capabilities,
            messages=messages,
        )

    def _missing_codex_exec_capabilities(self) -> list[str]:
        codex_bin = self.env.get("CODEX_BIN") or "codex"
        try:
            help_text = self.command_output([codex_bin, "exec", "--help"])
        except Exception as exc:
            return [f"codex exec help unavailable: {exc}"]
        return [f"codex exec flag {flag}" for flag in REQUIRED_CODEX_EXEC_FLAGS if flag not in help_text]


def _command_output(argv: list[str]) -> str:
    completed = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=30)
    return f"{completed.stdout}\n{completed.stderr}"
