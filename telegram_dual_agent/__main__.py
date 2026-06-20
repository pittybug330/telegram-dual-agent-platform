from __future__ import annotations

import sys

from .app import BackgroundTaskRunner, BotApp
from .audit import TranscriptWriter
from .config import AppConfig
from .headless_runtime import HeadlessAgentRuntime
from .instance_lock import InstanceLock, default_lock_path
from .orchestrator import Orchestrator
from .persistence import EventStore
from .preflight import PreflightChecker
from .processes import ProcessRegistry, ProcessRunner
from .reporting import GitReporter
from .telegram_adapter import TelegramAdapter, TelegramPoller
from .worktree import WorktreeManager


def main() -> int:
    try:
        config = AppConfig.from_env()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    instance_lock = InstanceLock(default_lock_path(config.event_db_path))
    if not instance_lock.acquire():
        print("Another instance is already polling; exiting.", file=sys.stderr)
        return 0

    preflight = PreflightChecker().check()
    if not preflight.ok:
        for message in preflight.messages:
            print(message, file=sys.stderr)
        return 2

    store = EventStore(config.event_db_path)
    interrupted = store.fail_interrupted_tasks()
    for task_id in interrupted:
        print(f"Marked interrupted task {task_id} as FAILED", file=sys.stderr)
    adapter = TelegramAdapter(
        claude_token=config.claude_token,
        codex_token=config.codex_token,
        owner_user_id=config.owner_user_id,
        chat_id=config.chat_id,
    )
    registry = ProcessRegistry()
    runtime = HeadlessAgentRuntime(
        repo_path=config.repo_path,
        runner=ProcessRunner(registry=registry),
        claude_bin=config.claude_bin,
        codex_bin=config.codex_bin,
    )
    orchestrator = Orchestrator(
        store,
        runtime,
        adapter,
        max_rounds=config.max_rounds,
        worktree_manager=WorktreeManager(),
        process_registry=registry,
        transcript_writer=TranscriptWriter("transcripts"),
        reporter=GitReporter(),
    )
    app = BotApp(
        repo_path=config.repo_path,
        store=store,
        orchestrator=orchestrator,
        messenger=adapter,
        task_runner=BackgroundTaskRunner(),
    )
    poller = TelegramPoller(
        adapter=adapter,
        app=app,
        store=store,
        tokens={"claude": config.claude_token, "codex": config.codex_token},
    )
    poller.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
