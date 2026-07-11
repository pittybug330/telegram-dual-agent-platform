import sqlite3
import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.persistence import EventStore


class EventStoreTests(unittest.TestCase):
    def test_opening_legacy_database_adds_contract_hash_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE approvals(
                        task_id TEXT PRIMARY KEY,
                        nonce TEXT NOT NULL,
                        user_id INTEGER NOT NULL,
                        decision TEXT,
                        ts TEXT NOT NULL
                    )
                    """
                )

            store = EventStore(db_path)
            EventStore(db_path)

            with store._connect() as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(approvals)")}
            self.assertIn("contract_hash", columns)

    def test_task_events_and_approval_survive_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "events.sqlite3"
            store = EventStore(db_path)
            task_id = store.create_task(repo_path="/repo")
            store.append_event(
                task_id,
                actor="claude",
                event_type="plan",
                payload={"status": "PROPOSING", "text": "Plan"},
                session_id="claude-1",
            )
            nonce = store.create_approval(task_id=task_id, user_id=42, contract_hash="abc123def456")
            store.record_approval(task_id=task_id, nonce=nonce, user_id=42, decision="approve")

            reopened = EventStore(db_path)
            task = reopened.get_task(task_id)
            events = reopened.list_events(task_id)
            approval = reopened.get_approval(task_id)

            self.assertEqual(task["status"], "IDLE")
            self.assertEqual(events[0]["payload"]["status"], "PROPOSING")
            self.assertEqual(events[0]["session_id"], "claude-1")
            self.assertEqual(approval["nonce"], nonce)
            self.assertEqual(approval["contract_hash"], "abc123def456")
            self.assertEqual(approval["decision"], "approve")

    def test_approval_rejects_wrong_user_or_nonce(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            nonce = store.create_approval(task_id=task_id, user_id=42, contract_hash="abc123def456")

            self.assertFalse(store.verify_approval(task_id, "wrong", 42))
            self.assertFalse(store.verify_approval(task_id, nonce, 99))
            self.assertTrue(store.verify_approval(task_id, nonce, 42))

    def test_latest_pending_approval_for_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            first_task = store.create_task(repo_path="/repo")
            first_nonce = store.create_approval(task_id=first_task, user_id=42, contract_hash="111111111111")
            store.record_approval(task_id=first_task, nonce=first_nonce, user_id=42, decision="reject")
            latest_task = store.create_task(repo_path="/repo")
            latest_nonce = store.create_approval(task_id=latest_task, user_id=42, contract_hash="222222222222")

            approval = store.latest_pending_approval(user_id=42)

            self.assertEqual(approval["task_id"], latest_task)
            self.assertEqual(approval["nonce"], latest_nonce)
            self.assertEqual(approval["contract_hash"], "222222222222")
            self.assertIsNone(store.latest_pending_approval(user_id=99))

    def test_fail_interrupted_tasks_only_marks_in_flight_work_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            idle = store.create_task(repo_path="/repo")
            reviewing = store.create_task(repo_path="/repo")
            executing = store.create_task(repo_path="/repo")
            awaiting = store.create_task(repo_path="/repo")
            done = store.create_task(repo_path="/repo")
            store.update_task(reviewing, status="REVIEWING")
            store.update_task(executing, status="EXECUTING")
            store.update_task(awaiting, status="AWAITING_APPROVAL")
            store.update_task(done, status="DONE")

            failed = store.fail_interrupted_tasks()

            self.assertEqual(set(failed), {idle, reviewing, executing})
            self.assertEqual(store.get_task(idle)["status"], "FAILED")
            self.assertEqual(store.get_task(reviewing)["status"], "FAILED")
            self.assertEqual(store.get_task(executing)["status"], "FAILED")
            self.assertEqual(store.get_task(awaiting)["status"], "AWAITING_APPROVAL")
            self.assertEqual(store.get_task(done)["status"], "DONE")

    def test_file_database_uses_wal_journal_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")

            with store._connect() as conn:
                journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]

            self.assertEqual(journal_mode.lower(), "wal")
            self.assertGreaterEqual(busy_timeout, 5000)

    def test_events_table_has_task_id_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")

            with store._connect() as conn:
                indexes = {row[1] for row in conn.execute("PRAGMA index_list(events)").fetchall()}

            self.assertIn("idx_events_task_id", indexes)

    def test_record_approval_is_single_use_atomic_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            nonce = store.create_approval(task_id=task_id, user_id=42, contract_hash="abc123def456")

            self.assertTrue(store.record_approval(task_id=task_id, nonce=nonce, user_id=42, decision="approve"))
            self.assertFalse(store.record_approval(task_id=task_id, nonce=nonce, user_id=42, decision="approve"))


if __name__ == "__main__":
    unittest.main()
