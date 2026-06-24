import subprocess
import unittest
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
