from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Callable


SENSITIVE_CHILD_ENV_KEYS = {
    "TELEGRAM_CLAUDE_BOT_TOKEN",
    "TELEGRAM_CODEX_BOT_TOKEN",
    "TELEGRAM_OWNER_USER_ID",
    "TELEGRAM_CHAT_ID",
}


class ProcessRegistry:
    def __init__(self, *, killpg: Callable[[int, int], None] | None = None, store=None):
        self._pids_by_task: dict[str, set[int]] = {}
        self._killpg = killpg or os.killpg
        self.store = store
        self._lock = threading.Lock()

    def register(self, *, task_id: str, pid: int) -> None:
        with self._lock:
            self._pids_by_task.setdefault(task_id, set()).add(pid)
        if self.store is not None:
            self.store.register_process_group(task_id=task_id, pgid=pid)

    def unregister(self, *, task_id: str, pid: int) -> None:
        with self._lock:
            pids = self._pids_by_task.get(task_id)
            if not pids:
                pids = set()
            else:
                pids.discard(pid)
                if not pids:
                    self._pids_by_task.pop(task_id, None)
        if self.store is not None:
            self.store.unregister_process_group(task_id=task_id, pgid=pid)

    def abort(self, task_id: str) -> None:
        with self._lock:
            pids = list(self._pids_by_task.get(task_id, set()))
            self._pids_by_task.pop(task_id, None)
        for pid in pids:
            try:
                self._killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if self.store is not None:
                self.store.unregister_process_group(task_id=task_id, pgid=pid)

    def reap_orphaned_process_groups(self) -> list[int]:
        if self.store is None:
            return []
        reaped: list[int] = []
        for row in self.store.list_process_groups():
            task_id = str(row["task_id"])
            pgid = int(row["pgid"])
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    self._killpg(pgid, sig)
                except ProcessLookupError:
                    break
            self.store.clear_process_group(task_id=task_id, pgid=pgid)
            reaped.append(pgid)
        return reaped

    def running_task_ids(self) -> set[str]:
        with self._lock:
            return set(self._pids_by_task)


class ProcessRunner:
    def __init__(
        self,
        *,
        registry: ProcessRegistry | None = None,
        task_id: str | None = None,
        timeout: int = 600,
        max_output_chars: int = 2_000_000,
    ):
        self.registry = registry
        self.task_id = task_id
        self.timeout = timeout
        self.max_output_chars = max_output_chars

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
            encoding="utf-8",
            errors="replace",
            env=_child_env(),
            start_new_session=True,
        )
        if self.registry and registry_task_id:
            self.registry.register(task_id=registry_task_id, pid=proc.pid)
        try:
            try:
                stdout, stderr = proc.communicate(input=input_text, timeout=self.timeout)
            except subprocess.TimeoutExpired as exc:
                self._terminate(proc, registry_task_id=registry_task_id, sig=signal.SIGTERM)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    self._terminate(proc, registry_task_id=None, sig=signal.SIGKILL)
                    proc.communicate()
                raise TimeoutError(f"Command timed out after {self.timeout}s: {_safe_command(argv)}") from exc
        finally:
            if self.registry and registry_task_id:
                self.registry.unregister(task_id=registry_task_id, pid=proc.pid)

        if len(stdout) > self.max_output_chars:
            raise RuntimeError(
                f"Command stdout exceeded {self.max_output_chars} chars: {_safe_command(argv)}"
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({proc.returncode}): {_safe_command(argv)}\n{_cap(stderr, self.max_output_chars)}"
            )
        return stdout

    def _terminate(self, proc, *, registry_task_id: str | None, sig: int) -> None:
        if self.registry and registry_task_id:
            self.registry.abort(registry_task_id)
            return
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return


def _safe_command(argv: list[str]) -> str:
    safe = list(argv)
    if len(safe) >= 3 and safe[0].endswith("codex") and safe[1] == "exec":
        safe[2] = f"[PROMPT REDACTED chars={len(str(argv[2]))}]"
    if "-p" in safe:
        index = safe.index("-p")
        if index + 1 < len(safe):
            safe[index + 1] = f"[PROMPT REDACTED chars={len(str(argv[index + 1]))}]"
    return " ".join(str(part) for part in safe)


def _cap(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 40:
        return text[:max_chars]
    head = max_chars // 2
    tail = max_chars - head
    omitted = len(text) - max_chars
    return f"{text[:head]}\n...[truncated {omitted} chars]...\n{text[-tail:]}"


def _child_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in SENSITIVE_CHILD_ENV_KEYS}
