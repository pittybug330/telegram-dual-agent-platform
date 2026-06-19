from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Callable


class ProcessRegistry:
    def __init__(self, *, killpg: Callable[[int, int], None] | None = None):
        self._pids_by_task: dict[str, set[int]] = {}
        self._killpg = killpg or os.killpg
        self._lock = threading.Lock()

    def register(self, *, task_id: str, pid: int) -> None:
        with self._lock:
            self._pids_by_task.setdefault(task_id, set()).add(pid)

    def unregister(self, *, task_id: str, pid: int) -> None:
        with self._lock:
            pids = self._pids_by_task.get(task_id)
            if not pids:
                return
            pids.discard(pid)
            if not pids:
                self._pids_by_task.pop(task_id, None)

    def abort(self, task_id: str) -> None:
        with self._lock:
            pids = list(self._pids_by_task.get(task_id, set()))
            self._pids_by_task.pop(task_id, None)
        for pid in pids:
            self._killpg(pid, signal.SIGTERM)

    def running_task_ids(self) -> set[str]:
        with self._lock:
            return set(self._pids_by_task)


class ProcessRunner:
    def __init__(self, *, registry: ProcessRegistry | None = None, task_id: str | None = None, timeout: int = 600):
        self.registry = registry
        self.task_id = task_id
        self.timeout = timeout

    def run(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        input_text: str | None = None,
        task_id: str | None = None,
    ) -> str:
        registry_task_id = task_id or self.task_id
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if self.registry and registry_task_id:
            self.registry.register(task_id=registry_task_id, pid=proc.pid)
        try:
            stdout, stderr = proc.communicate(input=input_text, timeout=self.timeout)
        finally:
            if self.registry and registry_task_id:
                self.registry.unregister(task_id=registry_task_id, pid=proc.pid)

        if proc.returncode != 0:
            raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(argv)}\n{stderr}")
        return stdout
