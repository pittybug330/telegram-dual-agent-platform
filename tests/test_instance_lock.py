import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.instance_lock import InstanceLock, default_lock_path


class InstanceLockTests(unittest.TestCase):
    def test_second_instance_cannot_acquire_existing_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "agent.lock"
            first = InstanceLock(lock_path)
            second = InstanceLock(lock_path)

            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())

            first.release()
            self.assertTrue(second.acquire())
            second.release()

    def test_default_lock_path_lives_next_to_event_database(self):
        self.assertEqual(default_lock_path("/tmp/agent/events.sqlite3"), Path("/tmp/agent/agent.lock"))


if __name__ == "__main__":
    unittest.main()
