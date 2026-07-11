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

DEFAULT_SKILLS_INDEX_PATH = Path(__file__).resolve().parents[1] / "skills-index.md"
DEFAULT_STATE_DIR = Path.home() / ".telegram-dual-agent"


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
    claude_model: str = ""
    claude_effort: str = ""
    codex_model: str = ""
    codex_reasoning_effort: str = ""
    max_rounds: int = 6
    skills_enabled: bool = True
    skills_index_path: str = str(DEFAULT_SKILLS_INDEX_PATH)
    claude_skills_dir: str = str(Path.home() / ".claude" / "skills")
    codex_skills_dir: str = str(Path.home() / ".codex" / "skills")
    max_skills: int = 3
    max_skill_bytes: int = 6144
    agent_turn_timeout: int = 600

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AppConfig":
        source = env or os.environ
        missing = [key for key in REQUIRED_CONFIG_KEYS if not source.get(key)]
        if missing:
            raise ValueError("Missing required environment keys: " + ", ".join(missing))
        state_dir = Path(source.get("TELEGRAM_AGENT_STATE_DIR") or DEFAULT_STATE_DIR)
        return cls(
            claude_token=str(source["TELEGRAM_CLAUDE_BOT_TOKEN"]),
            codex_token=str(source["TELEGRAM_CODEX_BOT_TOKEN"]),
            owner_user_id=int(source["TELEGRAM_OWNER_USER_ID"]),
            chat_id=int(source["TELEGRAM_CHAT_ID"]),
            repo_path=str(source["TARGET_REPO_PATH"]),
            event_db_path=str(source.get("EVENT_DB_PATH") or state_dir / "events.sqlite3"),
            claude_bin=str(source.get("CLAUDE_BIN") or "claude"),
            codex_bin=str(source.get("CODEX_BIN") or "codex"),
            claude_model=str(source.get("CLAUDE_MODEL") or ""),
            claude_effort=str(source.get("CLAUDE_EFFORT") or ""),
            codex_model=str(source.get("CODEX_MODEL") or ""),
            codex_reasoning_effort=str(source.get("CODEX_REASONING_EFFORT") or ""),
            max_rounds=int(source.get("MAX_ROUNDS", "6")),
            skills_enabled=_truthy(source.get("SKILLS_ENABLED", "true")),
            skills_index_path=str(source.get("SKILLS_INDEX_PATH") or DEFAULT_SKILLS_INDEX_PATH),
            claude_skills_dir=str(source.get("CLAUDE_SKILLS_DIR") or Path.home() / ".claude" / "skills"),
            codex_skills_dir=str(source.get("CODEX_SKILLS_DIR") or Path.home() / ".codex" / "skills"),
            max_skills=int(source.get("MAX_SKILLS", "3")),
            max_skill_bytes=int(source.get("MAX_SKILL_BYTES", "6144")),
            agent_turn_timeout=int(source.get("AGENT_TURN_TIMEOUT", "600")),
        )


def _truthy(value: str) -> bool:
    return value.strip().lower() not in {"0", "false", "no", "off"}
