from __future__ import annotations

import sys
from pathlib import Path

from .app import BotApp, run_in_background
from .audit import TranscriptWriter
from .config import AppConfig
from .headless_runtime import HeadlessAgentRuntime
from .instance_lock import InstanceLock
from .orchestrator import Orchestrator
from .persistence import EventStore
from .preflight import PreflightChecker
from .processes import ProcessRegistry, ProcessRunner
from .reporting import GitReporter
from .skill_catalog import SkillCatalog
from .telegram_adapter import TelegramAdapter, TelegramPoller
from .worktree import WorktreeManager


def main() -> int:
    try:
        config = AppConfig.from_env()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    instance_lock = InstanceLock(Path(config.event_db_path).parent / "agent.lock")
    if not instance_lock.acquire():
        print("Another instance is already polling; exiting.", file=sys.stderr)
        return 0

    try:
        preflight = PreflightChecker().check()
        if not preflight.ok:
            for message in preflight.messages:
                print(message, file=sys.stderr)
            return 2

        adapter = TelegramAdapter(
            claude_token=config.claude_token,
            codex_token=config.codex_token,
            owner_user_id=config.owner_user_id,
            chat_id=config.chat_id,
        )
        store = EventStore(config.event_db_path)
        registry = ProcessRegistry(store=store)
        reaped = registry.reap_orphaned_process_groups()
        for pgid in reaped:
            print(f"Reaped orphaned process group {pgid}", file=sys.stderr)
        interrupted = store.fail_interrupted_tasks()
        if interrupted:
            adapter.post_system_message(f"重啟:{len(interrupted)} 個中斷任務標為 FAILED")
        runtime = HeadlessAgentRuntime(
            repo_path=config.repo_path,
            runner=ProcessRunner(registry=registry, timeout=config.agent_turn_timeout),
            claude_bin=config.claude_bin,
            codex_bin=config.codex_bin,
            claude_model=config.claude_model,
            claude_effort=config.claude_effort,
            codex_model=config.codex_model,
            codex_reasoning_effort=config.codex_reasoning_effort,
        )
        skill_catalog = None
        if config.skills_enabled:
            skill_catalog = SkillCatalog(
                config.skills_index_path,
                config.claude_skills_dir,
                config.codex_skills_dir,
                max_skills=config.max_skills,
                max_skill_bytes=config.max_skill_bytes,
            )
        orchestrator = Orchestrator(
            store,
            runtime,
            adapter,
            max_rounds=config.max_rounds,
            worktree_manager=WorktreeManager(),
            process_registry=registry,
            transcript_writer=TranscriptWriter(Path(config.event_db_path).parent / "transcripts"),
            reporter=GitReporter(),
            skill_catalog=skill_catalog,
        )
        app = BotApp(
            repo_path=config.repo_path,
            store=store,
            orchestrator=orchestrator,
            messenger=adapter,
            task_runner=run_in_background,
        )
        poller = TelegramPoller(
            adapter=adapter,
            app=app,
            store=store,
            tokens={"claude": config.claude_token, "codex": config.codex_token},
        )
        poller.run_forever()
        return 0
    finally:
        instance_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
