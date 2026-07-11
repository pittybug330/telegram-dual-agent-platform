from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import sqlite3
from typing import Any


ACTIVE_TASK_STATUSES = {"IDLE", "REVIEWING", "AWAITING_APPROVAL", "AWAITING_HUMAN", "EXECUTING"}
INTERRUPTED_TASK_STATUSES = {"IDLE", "REVIEWING", "EXECUTING"}


class EventStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def create_task(self, *, repo_path: str) -> str:
        task_id = secrets.token_hex(8)
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks(task_id, status, repo_path, worktree_path, branch, rounds, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, "IDLE", repo_path, None, None, 0, now, now),
            )
        return task_id

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown task {task_id}")
        return dict(row)

    def latest_task(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def active_task(self) -> dict[str, Any] | None:
        return self.latest_task_with_status(ACTIVE_TASK_STATUSES)

    def latest_task_with_status(self, statuses: set[str]) -> dict[str, Any] | None:
        if not statuses:
            return None
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM tasks
                WHERE status IN ({placeholders})
                ORDER BY created_at DESC
                LIMIT 1
                """,
                tuple(statuses),
            ).fetchone()
        return dict(row) if row else None

    def fail_interrupted_tasks(self) -> list[str]:
        placeholders = ", ".join("?" for _ in INTERRUPTED_TASK_STATUSES)
        now = _now()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT task_id FROM tasks
                WHERE status IN ({placeholders})
                ORDER BY created_at
                """,
                tuple(INTERRUPTED_TASK_STATUSES),
            ).fetchall()
            task_ids = [str(row["task_id"]) for row in rows]
            if task_ids:
                conn.execute(
                    f"""
                    UPDATE tasks
                    SET status = ?, updated_at = ?
                    WHERE status IN ({placeholders})
                    """,
                    ("FAILED", now, *tuple(INTERRUPTED_TASK_STATUSES)),
                )
        return task_ids

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{field} = ?" for field in fields)
        values = list(fields.values()) + [task_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {assignments} WHERE task_id = ?", values)

    def compare_and_set_task_status(self, task_id: str, *, from_statuses: set[str], to_status: str) -> bool:
        if not from_statuses:
            return False
        placeholders = ", ".join("?" for _ in from_statuses)
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE tasks
                SET status = ?, updated_at = ?
                WHERE task_id = ? AND status IN ({placeholders})
                """,
                (to_status, _now(), task_id, *tuple(from_statuses)),
            )
            return cursor.rowcount == 1

    def append_event(
        self,
        task_id: str,
        *,
        actor: str,
        event_type: str,
        payload: dict[str, Any],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        ts = _now()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO events(task_id, ts, actor, type, payload_json, session_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, ts, actor, event_type, json.dumps(payload, sort_keys=True), session_id),
            )
            event_id = int(cursor.lastrowid)
        return {
            "id": event_id,
            "task_id": task_id,
            "ts": ts,
            "actor": actor,
            "type": event_type,
            "payload": payload,
            "session_id": session_id,
        }

    def list_events(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["payload"] = json.loads(event.pop("payload_json"))
            events.append(event)
        return events

    def create_approval(self, *, task_id: str, user_id: int, contract_hash: str) -> str:
        nonce = secrets.token_urlsafe(18)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO approvals(task_id, nonce, user_id, contract_hash, decision, ts)
                VALUES (?, ?, ?, ?, NULL, ?)
                """,
                (task_id, nonce, user_id, contract_hash, _now()),
            )
        return nonce

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (key, value),
            )

    def get_meta(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def get_approval(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"No approval for task {task_id}")
        return dict(row)

    def latest_pending_approval(self, *, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE user_id = ? AND decision IS NULL
                ORDER BY ts DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def verify_approval(self, task_id: str, nonce: str, user_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM approvals
                WHERE task_id = ? AND nonce = ? AND user_id = ? AND decision IS NULL
                """,
                (task_id, nonce, user_id),
            ).fetchone()
        return row is not None

    def record_approval(self, *, task_id: str, nonce: str, user_id: int, decision: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE approvals
                SET decision = ?, ts = ?
                WHERE task_id = ? AND nonce = ? AND user_id = ? AND decision IS NULL
                """,
                (decision, _now(), task_id, nonce, user_id),
            )
            return cursor.rowcount == 1

    def register_process_group(self, *, task_id: str, pgid: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO process_groups(task_id, pgid, ts) VALUES (?, ?, ?)",
                (task_id, pgid, _now()),
            )

    def unregister_process_group(self, *, task_id: str, pgid: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM process_groups WHERE task_id = ? AND pgid = ?", (task_id, pgid))

    def list_process_groups(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM process_groups ORDER BY ts").fetchall()
        return [dict(row) for row in rows]

    def clear_process_group(self, *, task_id: str, pgid: int) -> None:
        self.unregister_process_group(task_id=task_id, pgid=pgid)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        if str(self.db_path) != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks(
                    task_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    worktree_path TEXT,
                    branch TEXT,
                    rounds INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    session_id TEXT,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
                );

                CREATE TABLE IF NOT EXISTS approvals(
                    task_id TEXT PRIMARY KEY,
                    nonce TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    contract_hash TEXT,
                    decision TEXT,
                    ts TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
                );

                CREATE TABLE IF NOT EXISTS metadata(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS process_groups(
                    task_id TEXT NOT NULL,
                    pgid INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    PRIMARY KEY(task_id, pgid)
                );

                CREATE INDEX IF NOT EXISTS idx_events_task_id ON events(task_id);
                """
            )
            approval_columns = {row[1] for row in conn.execute("PRAGMA table_info(approvals)")}
            if "contract_hash" not in approval_columns:
                conn.execute("ALTER TABLE approvals ADD COLUMN contract_hash TEXT")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
