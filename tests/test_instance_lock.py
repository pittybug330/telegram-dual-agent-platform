import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.instance_lock import InstanceLock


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


if __name__ == "__main__":
    unittest.main()
