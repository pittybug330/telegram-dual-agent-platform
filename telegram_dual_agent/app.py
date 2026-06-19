from __future__ import annotations

import threading


class InlineTaskRunner:
    def submit(self, fn) -> None:
        fn()


class BackgroundTaskRunner:
    def submit(self, fn) -> None:
        thread = threading.Thread(target=fn, daemon=True)
        thread.start()


class BotApp:
    def __init__(self, *, repo_path: str, store, orchestrator, messenger, task_runner=None):
        self.repo_path = repo_path
        self.store = store
        self.orchestrator = orchestrator
        self.messenger = messenger
        self.task_runner = task_runner or InlineTaskRunner()

    def handle_command(self, command) -> None:
        name = command.name
        user_id = getattr(command, "user_id", None)

        if name == "task":
            self.task_runner.submit(lambda: self._start_task(command.arg, user_id=user_id))
        elif name == "approve":
            task_id, nonce = self._approval_parts(command)
            if task_id and nonce:
                self.task_runner.submit(lambda: self.orchestrator.approve(task_id, nonce=nonce, user_id=user_id))
            elif not getattr(command, "arg", "").strip():
                self.task_runner.submit(lambda: self.orchestrator.approve_latest(user_id=user_id))
            else:
                self.messenger.post_system_message("Usage: /approve <task_id> <nonce> or use the inline button")
        elif name == "reject":
            task_id, nonce = self._approval_parts(command)
            if task_id and nonce:
                self.orchestrator.reject(task_id, nonce=nonce, user_id=user_id)
            else:
                self.messenger.post_system_message("Usage: /reject <task_id> <nonce> or use the inline button")
        elif name == "inject":
            if not command.arg.strip():
                self.messenger.post_system_message("Reply with /inject <text> to add guidance.")
            else:
                self.task_runner.submit(lambda: self.orchestrator.inject(getattr(command, "task_id", None), command.arg, user_id=user_id))
        elif name == "abort":
            self.orchestrator.abort_latest(user_id=user_id)
        elif name == "cleanup":
            self.orchestrator.cleanup(command.arg)
        elif name == "status":
            self.messenger.post_system_message(self.orchestrator.status_latest())
        elif name == "summary":
            self.messenger.post_system_message(self.orchestrator.summary_latest())
        else:
            self.messenger.post_system_message(f"Unknown command: /{name}")

    def _start_task(self, task_text: str, *, user_id: int) -> None:
        try:
            task_id = self.orchestrator.start_task(self.repo_path, task_text, user_id=user_id)
        except RuntimeError as exc:
            self.messenger.post_system_message(str(exc))
            return
        self.messenger.post_system_message(f"Task {task_id} created")

    def _approval_parts(self, command) -> tuple[str | None, str | None]:
        task_id = getattr(command, "task_id", None)
        nonce = getattr(command, "nonce", None)
        if task_id and nonce:
            return task_id, nonce
        parts = getattr(command, "arg", "").split()
        if len(parts) >= 2:
            return parts[0], parts[1]
        return None, None
