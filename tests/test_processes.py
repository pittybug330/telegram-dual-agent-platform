import subprocess
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_dual_agent.persistence import EventStore
from telegram_dual_agent.processes import ProcessRegistry, ProcessRunner


class FakeTimeoutProcess:
    pid = 1234
    returncode = None

    def __init__(self):
        self.kill_called = False

    def communicate(self, input=None, timeout=None):
        if not self.kill_called:
            raise subprocess.TimeoutExpired(["codex", "exec"], timeout)
        self.returncode = -15
        return "", "terminated"


class FakeCompletedProcess:
    pid = 2345

    def __init__(self, *, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def communicate(self, input=None, timeout=None):
        return self.stdout, self.stderr


class ProcessRunnerTests(unittest.TestCase):
    def test_timeout_kills_process_group_before_unregistering(self):
        proc = FakeTimeoutProcess()
        killed = []

        def killpg(pid, sig):
            proc.kill_called = True
            killed.append((pid, sig))

        registry = ProcessRegistry(killpg=killpg)
        runner = ProcessRunner(registry=registry, task_id="task-1", timeout=0.01)

        with patch("telegram_dual_agent.processes.subprocess.Popen", return_value=proc):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                runner.run(["codex", "exec", "very secret prompt"])

        self.assertEqual(killed[0][0], proc.pid)
        self.assertEqual(registry.running_task_ids(), set())

    def test_nonzero_exit_error_redacts_prompt_argument_and_caps_stderr(self):
        long_prompt = "PROMPT-" + ("x" * 500)
        proc = FakeCompletedProcess(returncode=1, stderr="ERR-" + ("y" * 500))
        runner = ProcessRunner(max_output_chars=80)

        with patch("telegram_dual_agent.processes.subprocess.Popen", return_value=proc):
            with self.assertRaises(RuntimeError) as captured:
                runner.run(["codex", "exec", long_prompt, "--json"])

        message = str(captured.exception)
        self.assertIn("[PROMPT REDACTED", message)
        self.assertNotIn(long_prompt, message)
        self.assertLess(len(message), 300)

    def test_success_stdout_over_limit_raises_sanitized_error(self):
        proc = FakeCompletedProcess(returncode=0, stdout="x" * 20)
        runner = ProcessRunner(max_output_chars=10)

        with patch("telegram_dual_agent.processes.subprocess.Popen", return_value=proc):
            with self.assertRaisesRegex(RuntimeError, "stdout exceeded"):
                runner.run(["claude", "-p", "secret prompt"])

    def test_child_environment_removes_telegram_secrets(self):
        proc = FakeCompletedProcess(returncode=0, stdout="ok")
        captured = {}

        def fake_popen(*args, **kwargs):
            captured.update(kwargs)
            return proc

        with patch.dict(
            "telegram_dual_agent.processes.os.environ",
            {
                "TELEGRAM_CLAUDE_BOT_TOKEN": "secret-claude",
                "TELEGRAM_CODEX_BOT_TOKEN": "secret-codex",
                "TELEGRAM_OWNER_USER_ID": "42",
                "TELEGRAM_CHAT_ID": "100",
                "CODEX_AUTH": "keep-me",
            },
            clear=True,
        ):
            with patch("telegram_dual_agent.processes.subprocess.Popen", side_effect=fake_popen):
                ProcessRunner().run(["claude", "-p", "prompt"])

        self.assertNotIn("TELEGRAM_CLAUDE_BOT_TOKEN", captured["env"])
        self.assertNotIn("TELEGRAM_CODEX_BOT_TOKEN", captured["env"])
        self.assertNotIn("TELEGRAM_OWNER_USER_ID", captured["env"])
        self.assertNotIn("TELEGRAM_CHAT_ID", captured["env"])
        self.assertEqual(captured["env"]["CODEX_AUTH"], "keep-me")

    def test_registry_reaps_persisted_orphan_process_groups(self):
        killed = []
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            store.register_process_group(task_id="task-1", pgid=4321)
            registry = ProcessRegistry(store=store, killpg=lambda pgid, sig: killed.append((pgid, sig)))

            reaped = registry.reap_orphaned_process_groups()

            self.assertEqual(reaped, [4321])
            self.assertEqual(killed, [(4321, signal.SIGTERM), (4321, signal.SIGKILL)])
            self.assertEqual(store.list_process_groups(), [])


if __name__ == "__main__":
    unittest.main()
