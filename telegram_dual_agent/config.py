from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Mapping


REQUIRED_CONFIG_KEYS = (
    "TELEGRAM_CLAUDE_BOT_TOKEN",
    "TELEGRAM_CODEX_BOT_TOKEN",
    "TELEGRAM_OWNER_USER_ID",
    "TELEGRAM_CHAT_ID",
    "TARGET_REPO_PATH",
)


@dataclass(frozen=True)
class AppConfig:
    claude_token: str
    codex_token: str
    owner_user_id: int
    chat_id: int
    repo_path: str
    event_db_path: str
    claude_bin: str = "claude"
    codex_bin: str = "codex"
    max_rounds: int = 6

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AppConfig":
        source = env or os.environ
        missing = [key for key in REQUIRED_CONFIG_KEYS if not source.get(key)]
        if missing:
            raise ValueError("Missing required environment keys: " + ", ".join(missing))
        return cls(
            claude_token=str(source["TELEGRAM_CLAUDE_BOT_TOKEN"]),
            codex_token=str(source["TELEGRAM_CODEX_BOT_TOKEN"]),
            owner_user_id=int(source["TELEGRAM_OWNER_USER_ID"]),
            chat_id=int(source["TELEGRAM_CHAT_ID"]),
            repo_path=str(source["TARGET_REPO_PATH"]),
            event_db_path=str(source.get("EVENT_DB_PATH") or Path.cwd() / ".telegram-dual-agent.sqlite3"),
            claude_bin=str(source.get("CLAUDE_BIN") or "claude"),
            codex_bin=str(source.get("CODEX_BIN") or "codex"),
            max_rounds=int(source.get("MAX_ROUNDS", "6")),
        )
