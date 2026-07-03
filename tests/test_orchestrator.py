import tempfile
import subprocess
import threading
import unittest
from pathlib import Path

from telegram_dual_agent.orchestrator import Orchestrator, _matches_any
from telegram_dual_agent.persistence import EventStore
from tests.helpers import assert_language_instruction


class FakeRuntime:
    def __init__(self, claude_outputs, codex_outputs, execute_output=None):
        self.claude_outputs = list(claude_outputs)
        self.codex_outputs = list(codex_outputs)
        self.execute_output = execute_output or {
            "text": "changed files: app.py",
            "fields": {"verdict": "APPROVE", "report": "done"},
            "session_id": "codex-exec",
        }
        self.modes = []
        self.prompts = []
        self.claude_prompts = []
        self.claude_contexts = []
        self.executed = False
        self.repo_path = None

    def claude_turn(self, prompt, ctx):
        self.claude_prompts.append(prompt)
        self.claude_contexts.append(ctx)
        return self.claude_outputs.pop(0)

    def codex_turn(self, prompt, ctx, mode):
        self.modes.append(mode)
        self.prompts.append((mode, prompt))
        if mode == "execute":
            self.executed = True
            return self.execute_output
        return self.codex_outputs.pop(0)

    def for_repo(self, repo_path):
        self.repo_path = Path(repo_path)
        return self


class PlanReadingRuntime(FakeRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan_text = ""

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            self.plan_text = (self.repo_path / "PLAN.md").read_text()
        return super().codex_turn(prompt, ctx, mode)


class AbortDuringExecuteRuntime(FakeRuntime):
    def __init__(self, store, task_id_holder):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
            ],
        )
        self.store = store
        self.task_id_holder = task_id_holder

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            self.executed = True
            self.store.update_task(self.task_id_holder["task_id"], status="ABORTED")
            return self.execute_output
        return super().codex_turn(prompt, ctx, mode)


class BlockingExecuteRuntime(FakeRuntime):
    def __init__(self):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
            ],
        )
        self.execute_started = threading.Event()
        self.release_execute = threading.Event()
        self.execute_calls = 0

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            self.executed = True
            self.execute_calls += 1
            self.execute_started.set()
            self.release_execute.wait(timeout=2)
            return self.execute_output
        return super().codex_turn(prompt, ctx, mode)


class AbortAfterReviewRuntime(FakeRuntime):
    def __init__(self, store, task_id_holder):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
                {"fields": {"status": "AGREED"}, "text": "Should not be used", "session_id": "c2"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "CHANGES_REQUESTED"}, "text": "Needs revision", "session_id": "x1"},
            ],
        )
        self.store = store
        self.task_id_holder = task_id_holder

    def codex_turn(self, prompt, ctx, mode):
        result = super().codex_turn(prompt, ctx, mode)
        self.store.update_task(self.task_id_holder["task_id"], status="ABORTED")
        return result


class InvalidReviewRuntime(FakeRuntime):
    def __init__(self):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
            ],
            codex_outputs=[],
        )

    def codex_turn(self, prompt, ctx, mode):
        raise ValueError("Invalid verdict 'APPROVED'")


class OverlapDetectingRuntime:
    def __init__(self):
        self.first_claude_started = threading.Event()
        self.second_claude_started = threading.Event()
        self.release_first_claude = threading.Event()
        self.lock = threading.Lock()
        self.active_claude_calls = 0
        self.claude_calls = 0
        self.overlapped = False

    def claude_turn(self, prompt, ctx):
        with self.lock:
            self.claude_calls += 1
            call_number = self.claude_calls
            if self.active_claude_calls:
                self.overlapped = True
            self.active_claude_calls += 1
            if call_number == 1:
                self.first_claude_started.set()
            elif call_number == 2:
                self.second_claude_started.set()
        if call_number == 1:
            self.release_first_claude.wait(timeout=2)
        with self.lock:
            self.active_claude_calls -= 1
        return {"fields": {"status": "AGREED"}, "text": f"Agreed {call_number}", "session_id": f"c{call_number}"}

    def codex_turn(self, prompt, ctx, mode):
        return {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}


class FakeMessenger:
    def __init__(self):
        self.messages = []
        self.approvals = []

    def post_agent_message(self, actor, text):
        self.messages.append((actor, text))

    def post_approval_request(self, task_id, nonce, summary):
        self.approvals.append((task_id, nonce, summary))

    def post_system_message(self, text):
        self.messages.append(("system", text))


class AbortBeforeDoneMessenger(FakeMessenger):
    def __init__(self, store, task_id_holder):
        super().__init__()
        self.store = store
        self.task_id_holder = task_id_holder

    def post_agent_message(self, actor, text):
        super().post_agent_message(actor, text)
        if actor == "codex" and "task_id" in self.task_id_holder:
            self.store.update_task(self.task_id_holder["task_id"], status="ABORTED")


class FakeWorktreeManager:
    def __init__(self, worktree_path=None, changed_paths=None):
        self.prepared = []
        self.cleaned = []
        self.worktree_path = Path(worktree_path) if worktree_path is not None else None
        self.changed_paths = list(changed_paths or [])

    def prepare(self, *, repo_path, task_id):
        self.prepared.append((repo_path, task_id))
        worktree_path = self.worktree_path or Path("/isolated") / task_id
        worktree_path.mkdir(parents=True, exist_ok=True)
        if self.worktree_path is not None:
            subprocess.run(["git", "init"], cwd=worktree_path, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for changed_path in self.changed_paths:
            path = worktree_path / changed_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("changed\n")
        return type(
            "WorktreeResult",
            (),
            {
                "worktree_path": worktree_path,
                "branch": f"codex/task-{task_id}",
                "was_dirty": True,
            },
        )()

    def cleanup(self, *, repo_path, worktree_path, branch):
        self.cleaned.append((repo_path, worktree_path, branch))


class FailingWorktreeManager:
    def prepare(self, *, repo_path, task_id):
        raise RuntimeError("worktree exploded")


class FakeProcessRegistry:
    def __init__(self):
        self.aborted = []

    def abort(self, task_id):
        self.aborted.append(task_id)


class FakeTranscriptWriter:
    def __init__(self):
        self.events = []

    def append_event(self, task_id, event):
        self.events.append((task_id, event["actor"], event["type"]))


class FakeReporter:
    def __init__(self):
        self.calls = []

    def build(self, *, repo_path, tests, risks):
        self.calls.append((repo_path, tests, risks))
        return "redacted execution report"

    def has_changes(self, repo_path):
        return True


class NoChangesReporter(FakeReporter):
    def build(self, *, repo_path, tests, risks):
        self.calls.append((repo_path, tests, risks))
        return "Execution report\n\nDiff stat:\nNo diff"

    def has_changes(self, repo_path):
        return False


class FakeSkillCatalog:
    def __init__(self, prompt_list="- careful: Safety guardrails", resolved=None, dropped=None):
        self.prompt_list = prompt_list
        self.resolved = resolved if resolved is not None else [{"name": "careful", "body": "Careful body"}]
        self.dropped = dropped if dropped is not None else []
        self.requested_names = []

    def list_for_prompt(self):
        return self.prompt_list

    def resolve(self, names):
        self.requested_names.append(list(names))
        return list(self.resolved), list(self.dropped)


class DynamicSkillCatalog:
    def __init__(self):
        self.requested_names = []
        self.docs = {
            "careful": {"name": "careful", "body": "Careful body"},
            "review": {"name": "review", "body": "Review body"},
        }

    def list_for_prompt(self):
        return "- careful: Safety\n- review: Review"

    def resolve(self, names):
        self.requested_names.append(list(names))
        resolved = [self.docs[name] for name in names if name in self.docs]
        dropped = [name for name in names if name not in self.docs]
        return resolved, dropped


class OrchestratorTests(unittest.TestCase):
    def test_scope_glob_star_does_not_cross_slashes_but_double_star_does(self):
        self.assertTrue(_matches_any("src/app.py", ["src/*"]))
        self.assertFalse(_matches_any("src/a/b.py", ["src/*"]))
        self.assertTrue(_matches_any("src/a/b.py", ["src/**"]))

    def test_planning_prompt_requires_repo_relative_paths(self):
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger())

        prompt = orchestrator._build_planning_prompt("Add README")

        self.assertIn("relative paths", prompt)
        self.assertIn("Do not use absolute paths", prompt)

    def test_planning_prompt_treats_empty_repo_as_creation_starting_point(self):
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger())

        prompt = orchestrator._build_planning_prompt("Create a travel blog project")

        self.assertIn("creation, build, or scaffold tasks", prompt)
        self.assertIn("empty or sparse repository is a normal starting point", prompt)
        self.assertIn("must list the concrete files and directories to add", prompt)
        self.assertIn("never conclude that no changes are needed because the repository is empty", prompt)

    def test_planning_prompt_requires_contract_fields_for_creation_tasks(self):
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger())

        prompt = orchestrator._build_planning_prompt("Create a travel blog project")

        self.assertIn("allowed_paths", prompt)
        self.assertIn("acceptance", prompt)
        self.assertIn("scaffold", prompt)

    def test_planning_prompt_requests_traditional_chinese_but_keeps_markers_english(self):
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger())

        prompt = orchestrator._build_planning_prompt("Add README")

        assert_language_instruction(self, prompt)

    def test_planning_prompt_lists_available_skills_when_catalog_exists(self):
        catalog = FakeSkillCatalog(prompt_list="- careful: Safety guardrails")
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger(), skill_catalog=catalog)

        prompt = orchestrator._build_planning_prompt("Add README")

        self.assertIn("AVAILABLE SKILLS", prompt)
        self.assertIn("pick the 0-3 most relevant by EXACT name", prompt)
        self.assertIn("- careful: Safety guardrails", prompt)

    def test_final_confirmation_prompt_requests_traditional_chinese_but_keeps_markers_english(self):
        orchestrator = Orchestrator(EventStore(":memory:"), FakeRuntime([], []), FakeMessenger())

        prompt = orchestrator._build_final_confirmation_prompt("Looks good")

        assert_language_instruction(self, prompt)

    def test_codex_approve_triggers_claude_final_confirmation_before_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
                    {"fields": {"status": "AGREED"}, "text": "Final agreed", "session_id": "c2"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()

            task_id = Orchestrator(store, runtime, messenger, max_rounds=6).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertEqual([m[0] for m in messenger.messages[:3]], ["claude", "codex", "claude"])
            self.assertEqual(messenger.approvals[0][0], task_id)

    def test_claude_revision_context_resumes_latest_claude_session_and_prompt_keeps_original_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
                    {"fields": {"status": "AGREED"}, "text": "Final agreed", "session_id": "c2"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
                ],
            )

            Orchestrator(store, runtime, FakeMessenger()).start_task("/repo", "Build original task", user_id=42)

            self.assertEqual(runtime.claude_contexts[1]["claude_session_id"], "c1")
            self.assertIn("ORIGINAL USER TASK:", runtime.claude_prompts[1])
            self.assertIn("Build original task", runtime.claude_prompts[1])

    def test_task_reaches_approval_after_claude_agreed_and_codex_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
                    {"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c2"},
                ],
                codex_outputs=[
                    {
                        "fields": {"verdict": "CHANGES_REQUESTED"},
                        "text": "Needs tighter tests",
                        "session_id": "x1",
                    },
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x2"},
                ],
            )
            messenger = FakeMessenger()

            task_id = Orchestrator(store, runtime, messenger, max_rounds=6).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertEqual(store.get_task(task_id)["rounds"], 2)
            self.assertEqual(runtime.modes, ["review", "review"])
            self.assertEqual([m[0] for m in messenger.messages[:4]], ["claude", "codex", "claude", "codex"])
            self.assertEqual(len(messenger.approvals), 1)

    def test_max_rounds_escalates_to_human_without_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "REVISED"}, "text": "Revision", "session_id": f"c{i}"}
                    for i in range(3)
                ],
                codex_outputs=[
                    {
                        "fields": {"verdict": "CHANGES_REQUESTED"},
                        "text": "Still not enough",
                        "session_id": f"x{i}",
                    }
                    for i in range(3)
                ],
            )
            messenger = FakeMessenger()

            task_id = Orchestrator(store, runtime, messenger, max_rounds=3).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertFalse(runtime.executed)
            self.assertTrue(store.get_approval(task_id)["nonce"])
            self.assertIn("MAX_ROUNDS", messenger.messages[-1][1])

    def test_reject_escalates_to_human_with_approval_nonce(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "PROPOSING"}, "text": "Plan", "session_id": "c1"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "REJECT"}, "text": "No safe plan", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()

            task_id = Orchestrator(store, runtime, messenger, max_rounds=6).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertEqual(messenger.approvals[0][0], task_id)

    def test_invalid_agent_output_value_escalates_to_human_instead_of_failing_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            messenger = FakeMessenger()

            task_id = Orchestrator(store, InvalidReviewRuntime(), messenger).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertTrue(any("parse error" in message[1] for message in messenger.messages))
            self.assertEqual(messenger.approvals[0][0], task_id)

    def test_discussion_abort_between_rounds_does_not_enter_awaiting_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            runtime = AbortAfterReviewRuntime(store, task_id_holder)
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)

            task_id = store.create_task(repo_path="/repo")
            task_id_holder["task_id"] = task_id
            orchestrator._append_event(
                task_id,
                actor="human",
                event_type="plan",
                payload={"text": "Build it", "user_id": 42},
            )
            orchestrator._run_discussion(task_id, "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertEqual(messenger.approvals, [])
            self.assertNotIn("AWAITING_APPROVAL", [message[1] for message in messenger.messages])

    def test_execute_requires_valid_approval_nonce_and_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, max_rounds=6)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            nonce = messenger.approvals[0][1]

            self.assertFalse(orchestrator.approve(task_id, nonce="stale", user_id=42))
            self.assertFalse(orchestrator.approve(task_id, nonce=nonce, user_id=7))
            self.assertFalse(runtime.executed)

            self.assertTrue(orchestrator.approve(task_id, nonce=nonce, user_id=42))
            self.assertTrue(runtime.executed)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_approve_latest_uses_latest_pending_approval_for_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, max_rounds=6)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            self.assertTrue(orchestrator.approve_latest(user_id=42))

            self.assertTrue(runtime.executed)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")
            self.assertEqual(store.get_approval(task_id)["decision"], "approve")

    def test_approval_prepares_isolated_worktree_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            worktree_path = Path(tmp) / "worktree"
            worktrees = FakeWorktreeManager(worktree_path=worktree_path)
            orchestrator = Orchestrator(store, runtime, messenger, max_rounds=6, worktree_manager=worktrees)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            task = store.get_task(task_id)
            self.assertEqual(worktrees.prepared, [("/repo", task_id)])
            self.assertEqual(task["worktree_path"], str(worktree_path))
            self.assertEqual(task["branch"], f"codex/task-{task_id}")
            self.assertTrue(any("dirty" in message[1] for message in messenger.messages if message[0] == "system"))

    def test_approval_writes_plan_contract_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = PlanReadingRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["nicoletravel/**"],
                            "acceptance": "Travel blog project exists",
                        },
                        "text": "Create the nicoletravel app",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            worktree_path = Path(tmp) / "worktree"
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                max_rounds=6,
                worktree_manager=FakeWorktreeManager(worktree_path=worktree_path),
            )
            task_id = orchestrator.start_task("/repo", "Create nicoletravel", user_id=42)

            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertIn("goal: Create nicoletravel", runtime.plan_text)
            self.assertIn("allowed_paths:", runtime.plan_text)
            self.assertIn("- nicoletravel/**", runtime.plan_text)
            self.assertIn("acceptance: Travel blog project exists", runtime.plan_text)
            contract_events = [event for event in store.list_events(task_id) if event["type"] == "plan_contract"]
            self.assertEqual(contract_events[0]["payload"]["allowed_paths"], ["nicoletravel/**"])

    def test_approval_request_shows_allowed_paths_and_acceptance_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["nicoletravel/**"],
                            "acceptance": "Travel blog exists",
                        },
                        "text": "Build nicoletravel",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()

            Orchestrator(store, runtime, messenger).start_task("/repo", "Create nicoletravel", user_id=42)

            self.assertIn("allowed_paths:", messenger.approvals[0][2])
            self.assertIn("- nicoletravel/**", messenger.approvals[0][2])
            self.assertIn("acceptance: Travel blog exists", messenger.approvals[0][2])

    def test_approval_prepare_failure_marks_task_failed_and_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                max_rounds=6,
                worktree_manager=FailingWorktreeManager(),
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "FAILED")
            self.assertTrue(any("FAILED" in message[1] and "worktree exploded" in message[1] for message in messenger.messages))

    def test_abort_kills_process_group_and_records_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            registry = FakeProcessRegistry()
            task_id = store.create_task(repo_path="/repo")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger(), process_registry=registry)

            orchestrator.abort(task_id, user_id=42)

            self.assertEqual(registry.aborted, [task_id])
            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertEqual(store.list_events(task_id)[0]["type"], "abort")

    def test_cleanup_removes_recorded_worktree_and_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            worktrees = FakeWorktreeManager(worktree_path=Path(tmp) / "cleanup-worktree")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="DONE", worktree_path="/worktree", branch="codex/task-1")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger(), worktree_manager=worktrees)

            orchestrator.cleanup(task_id)

            self.assertEqual(worktrees.cleaned, [("/repo", "/worktree", "codex/task-1")])

    def test_cleanup_rejects_active_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            worktrees = FakeWorktreeManager(worktree_path=Path(tmp) / "cleanup-worktree")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="EXECUTING", worktree_path="/worktree", branch="codex/task-1")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger, worktree_manager=worktrees)

            orchestrator.cleanup(task_id)

            self.assertEqual(worktrees.cleaned, [])
            self.assertTrue(any("active" in message[1] for message in messenger.messages))

    def test_inject_records_human_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)

            orchestrator.inject(task_id, "Add stronger tests", user_id=42)

            event = store.list_events(task_id)[0]
            self.assertEqual(event["type"], "inject")
            self.assertEqual(event["payload"]["text"], "Add stronger tests")
            self.assertIn("injected", messenger.messages[-1][1])

    def test_inject_restarts_discussion_from_human_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="AWAITING_HUMAN")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "AGREED"}, "text": "Agreed after inject", "session_id": "c1"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved after inject", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)

            orchestrator.inject(task_id, "Prefer simple implementation", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertEqual(messenger.approvals[0][0], task_id)

    def test_transcript_writer_receives_orchestrator_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            transcript = FakeTranscriptWriter()
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )

            Orchestrator(store, runtime, FakeMessenger(), transcript_writer=transcript).start_task(
                "/repo", "Build it", user_id=42
            )

            self.assertIn(("human", "plan"), [(actor, event_type) for _, actor, event_type in transcript.events])
            self.assertIn(("claude", "plan"), [(actor, event_type) for _, actor, event_type in transcript.events])
            self.assertIn(("codex", "review"), [(actor, event_type) for _, actor, event_type in transcript.events])

    def test_approval_posts_reporter_output_when_worktree_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
                execute_output={
                    "text": "pytest OK with SECRET_KEY=abc",
                    "fields": {"risks": ["manual review"]},
                    "session_id": "codex-exec",
                },
            )
            messenger = FakeMessenger()
            reporter = FakeReporter()
            worktree_path = Path(tmp) / "worktree"
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(worktree_path=worktree_path),
                reporter=reporter,
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertEqual(reporter.calls[0][0], str(worktree_path))
            self.assertIn(("codex", "redacted execution report"), messenger.messages)

    def test_execution_prompt_includes_approved_plan_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "PROPOSING"},
                        "text": "Plan: create README.md with hello world",
                        "session_id": "c1",
                    },
                    {
                        "fields": {"status": "AGREED"},
                        "text": "Agreed final plan: create README.md with hello world",
                        "session_id": "c2",
                    },
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved README plan", "session_id": "x1"},
                ],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Add hello world to README.md", user_id=42)

            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            execute_prompts = [prompt for mode, prompt in runtime.prompts if mode == "execute"]
            self.assertEqual(len(execute_prompts), 1)
            self.assertIn("Add hello world to README.md", execute_prompts[0])
            self.assertIn("Agreed final plan: create README.md with hello world", execute_prompts[0])
            self.assertIn("Approved README plan", execute_prompts[0])

    def test_execution_prompt_prevents_creation_task_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.append_event(
                task_id,
                actor="human",
                event_type="plan",
                payload={"text": "Create a travel blog project"},
            )
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            prompt = orchestrator._build_execution_prompt(task_id)

            self.assertIn("PLAN.md in this repository is the sole authoritative execution contract", prompt)
            self.assertIn("ORIGINAL USER TASK only as background context", prompt)
            self.assertIn("empty repository is a normal starting point", prompt)
            self.assertIn("must not return zero changes", prompt)
            self.assertIn("create the files needed to satisfy the original task", prompt)

    def test_execution_prompt_requests_traditional_chinese_but_keeps_markers_english(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            prompt = orchestrator._build_execution_prompt(task_id)

            assert_language_instruction(self, prompt)

    def test_selected_skill_is_injected_into_review_and_execute_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "AGREED", "skills": ["careful"]},
                        "text": "Use a safe plan",
                        "session_id": "c1",
                    },
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            catalog = FakeSkillCatalog(resolved=[{"name": "careful", "body": "Careful body"}])
            orchestrator = Orchestrator(store, runtime, messenger, skill_catalog=catalog)

            task_id = orchestrator.start_task("/repo", "Build it carefully", user_id=42)
            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            review_prompt = [prompt for mode, prompt in runtime.prompts if mode == "review"][0]
            execute_prompt = [prompt for mode, prompt in runtime.prompts if mode == "execute"][0]
            self.assertIn("RELEVANT SKILLS", review_prompt)
            self.assertIn("=== SKILL: careful ===", review_prompt)
            self.assertIn("Careful body", review_prompt)
            self.assertIn("RELEVANT SKILLS", execute_prompt)
            self.assertIn("Careful body", execute_prompt)
            self.assertEqual(catalog.requested_names, [["careful"], ["careful"], ["careful"]])
            skill_events = [event for event in store.list_events(task_id) if event["type"] == "skill_selection"]
            self.assertEqual(skill_events[0]["payload"]["selected_skills"], ["careful"])
            self.assertNotIn("skills", skill_events[0]["payload"])

    def test_revised_claude_skill_selection_replaces_previous_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "PROPOSING", "skills": ["careful"]},
                        "text": "Initial plan",
                        "session_id": "c1",
                    },
                    {
                        "fields": {"status": "AGREED", "skills": ["review"]},
                        "text": "Revised plan",
                        "session_id": "c2",
                    },
                ],
                codex_outputs=[
                    {"fields": {"verdict": "CHANGES_REQUESTED"}, "text": "Revise", "session_id": "x1"},
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x2"},
                ],
            )
            catalog = DynamicSkillCatalog()
            orchestrator = Orchestrator(store, runtime, FakeMessenger(), skill_catalog=catalog)

            orchestrator.start_task("/repo", "Build it carefully", user_id=42)

            review_prompts = [prompt for mode, prompt in runtime.prompts if mode == "review"]
            self.assertIn("Careful body", review_prompts[0])
            self.assertIn("Review body", review_prompts[1])
            self.assertNotIn("Careful body", review_prompts[1])
            self.assertEqual(catalog.requested_names, [["careful"], ["careful"], ["review"], ["review"]])

    def test_final_confirmation_without_skills_keeps_existing_skill_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "PROPOSING", "skills": ["careful"]},
                        "text": "Initial plan",
                        "session_id": "c1",
                    },
                    {
                        "fields": {"status": "AGREED"},
                        "text": "Agreed final plan",
                        "session_id": "c2",
                    },
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"},
                ],
            )
            catalog = DynamicSkillCatalog()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, skill_catalog=catalog)

            task_id = orchestrator.start_task("/repo", "Build it carefully", user_id=42)
            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            execute_prompt = [prompt for mode, prompt in runtime.prompts if mode == "execute"][0]
            self.assertIn("Careful body", execute_prompt)

    def test_missing_selected_skill_is_dropped_without_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "AGREED", "skills": ["missing"]},
                        "text": "Plan",
                        "session_id": "c1",
                    },
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            catalog = FakeSkillCatalog(resolved=[], dropped=["missing"])
            orchestrator = Orchestrator(store, runtime, messenger, skill_catalog=catalog)

            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(any("RELEVANT SKILLS" in prompt for _, prompt in runtime.prompts))
            warn_events = [event for event in store.list_events(task_id) if event["type"] == "warn"]
            self.assertEqual(warn_events[0]["payload"]["dropped_skills"], ["missing"])

    def test_empty_skill_selection_does_not_inject_skill_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {"status": "AGREED", "skills": []},
                        "text": "Plan",
                        "session_id": "c1",
                    },
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, skill_catalog=FakeSkillCatalog())

            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(any("RELEVANT SKILLS" in prompt for _, prompt in runtime.prompts))

    def test_catalog_none_keeps_prompts_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED", "skills": ["careful"]}, "text": "Plan", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, skill_catalog=None)

            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertNotIn("AVAILABLE SKILLS", runtime.claude_prompts[0])
            self.assertFalse(any("RELEVANT SKILLS" in prompt for _, prompt in runtime.prompts))

    def test_selected_skill_docs_uses_latest_non_empty_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            catalog = FakeSkillCatalog(resolved=[{"name": "careful", "body": "Careful body"}])
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger(), skill_catalog=catalog)
            orchestrator._append_event(
                task_id,
                actor="system",
                event_type="skill_selection",
                payload={"selected_skills": ["careful"], "dropped_skills": []},
            )
            orchestrator._append_event(
                task_id,
                actor="system",
                event_type="skill_selection",
                payload={"selected_skills": [], "dropped_skills": []},
            )

            self.assertEqual(orchestrator._selected_skill_docs(task_id), [{"name": "careful", "body": "Careful body"}])

    def test_approval_without_any_diff_does_not_mark_task_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(worktree_path=Path(tmp) / "worktree"),
                reporter=NoChangesReporter(),
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "FAILED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)
            self.assertTrue(any("no file changes" in message[1].lower() for message in messenger.messages))

    def test_plan_contract_alone_does_not_count_as_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(worktree_path=Path(tmp) / "worktree"),
                reporter=FakeReporter(),
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "FAILED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)
            self.assertTrue(any("no file changes" in message[1].lower() for message in messenger.messages))

    def test_scope_gate_allows_changes_inside_allowed_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["nicoletravel/**"],
                            "acceptance": "Travel blog exists",
                        },
                        "text": "Build nicoletravel",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(
                    worktree_path=Path(tmp) / "worktree",
                    changed_paths=["nicoletravel/index.html"],
                ),
            )
            task_id = orchestrator.start_task("/repo", "Create nicoletravel", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertTrue(result)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_scope_gate_handles_unicode_space_paths_and_untracked_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["*.md", "my file.txt", "newdir/**"],
                            "acceptance": "Files exist",
                        },
                        "text": "Create files",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(
                    worktree_path=Path(tmp) / "worktree",
                    changed_paths=["說明.md", "my file.txt", "newdir/a.js"],
                ),
                reporter=FakeReporter(),
            )
            task_id = orchestrator.start_task("/repo", "Create files", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertTrue(result)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_scope_gate_blocks_changes_outside_allowed_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["nicoletravel/**"],
                            "acceptance": "Travel blog exists",
                        },
                        "text": "Build nicoletravel",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(
                    worktree_path=Path(tmp) / "worktree",
                    changed_paths=["README.md"],
                ),
            )
            task_id = orchestrator.start_task("/repo", "Create nicoletravel", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "SCOPE_VIOLATION")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)
            self.assertTrue(any("README.md" in message[1] for message in messenger.messages if message[0] == "system"))

    def test_scope_gate_allows_default_exception_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["src/**"],
                            "acceptance": "App exists",
                        },
                        "text": "Build app",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(
                    worktree_path=Path(tmp) / "worktree",
                    changed_paths=["package-lock.json"],
                ),
            )
            task_id = orchestrator.start_task("/repo", "Build app", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertTrue(result)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_scope_gate_blocks_when_allowed_paths_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "AGREED"}, "text": "Build app", "session_id": "c1"}
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=FakeWorktreeManager(
                    worktree_path=Path(tmp) / "worktree",
                    changed_paths=["README.md"],
                ),
            )
            task_id = orchestrator.start_task("/repo", "Build app", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "SCOPE_VIOLATION")
            self.assertTrue(any("did not declare allowed_paths" in message[1] for message in messenger.messages))

    def test_execute_changes_requested_does_not_mark_task_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
                execute_output={
                    "text": "I could not execute because plan context is missing.",
                    "fields": {"verdict": "CHANGES_REQUESTED"},
                    "session_id": "codex-exec",
                },
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "FAILED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)
            self.assertTrue(any("execution verdict" in message[1].lower() for message in messenger.messages))

    def test_execute_missing_verdict_does_not_mark_task_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
                execute_output={
                    "text": "No structured verdict",
                    "fields": {},
                    "session_id": "codex-exec",
                },
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "FAILED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)
            self.assertTrue(any("verdict was missing" in message[1].lower() for message in messenger.messages))

    def test_start_task_rejects_when_another_task_is_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            active_task_id = store.create_task(repo_path="/repo")
            store.update_task(active_task_id, status="REVIEWING")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            with self.assertRaisesRegex(RuntimeError, "already active"):
                orchestrator.start_task("/repo", "Build it", user_id=42)

    def test_approval_does_not_overwrite_aborted_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            runtime = AbortDuringExecuteRuntime(store, task_id_holder)
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            task_id_holder["task_id"] = task_id

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertTrue(runtime.executed)
            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)

    def test_abort_while_approval_execution_is_blocked_keeps_task_aborted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = BlockingExecuteRuntime()
            messenger = FakeMessenger()
            registry = FakeProcessRegistry()
            orchestrator = Orchestrator(store, runtime, messenger, process_registry=registry)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            nonce = messenger.approvals[0][1]
            result = {}

            thread = threading.Thread(
                target=lambda: result.setdefault("approved", orchestrator.approve(task_id, nonce=nonce, user_id=42))
            )
            thread.start()
            self.assertTrue(runtime.execute_started.wait(timeout=1))

            orchestrator.abort(task_id, user_id=42)
            runtime.release_execute.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertFalse(result["approved"])
            self.assertEqual(registry.aborted, [task_id])
            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)

    def test_concurrent_approve_same_nonce_executes_once_and_does_not_fail_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = BlockingExecuteRuntime()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            nonce = messenger.approvals[0][1]
            results = []

            first = threading.Thread(target=lambda: results.append(orchestrator.approve(task_id, nonce=nonce, user_id=42)))
            second = threading.Thread(target=lambda: results.append(orchestrator.approve(task_id, nonce=nonce, user_id=42)))
            first.start()
            self.assertTrue(runtime.execute_started.wait(timeout=1))
            second.start()
            second.join(timeout=1)
            runtime.release_execute.set()
            first.join(timeout=1)

            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(runtime.execute_calls, 1)
            self.assertEqual(sorted(results), [False, True])
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_approval_checks_for_abort_after_posting_report_before_marking_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = AbortBeforeDoneMessenger(store, task_id_holder)
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            task_id_holder["task_id"] = task_id

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(result)
            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)

    def test_concurrent_injects_do_not_reenter_discussion_for_same_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="AWAITING_HUMAN")
            runtime = OverlapDetectingRuntime()
            orchestrator = Orchestrator(store, runtime, FakeMessenger())

            first = threading.Thread(target=lambda: orchestrator.inject(task_id, "First guidance", user_id=42))
            second = threading.Thread(target=lambda: orchestrator.inject(task_id, "Second guidance", user_id=42))
            first.start()
            self.assertTrue(runtime.first_claude_started.wait(timeout=1))
            second.start()
            try:
                runtime.second_claude_started.wait(timeout=0.1)
                self.assertFalse(runtime.overlapped)
            finally:
                runtime.release_first_claude.set()
                first.join(timeout=1)
                second.join(timeout=1)

            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertFalse(runtime.overlapped)


if __name__ == "__main__":
    unittest.main()
