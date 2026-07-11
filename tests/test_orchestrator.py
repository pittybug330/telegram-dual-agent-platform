import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from telegram_dual_agent.orchestrator import Orchestrator, _is_contract_path, _matches_any
from telegram_dual_agent.persistence import EventStore
from telegram_dual_agent.worktree import WorktreeManager
from tests.helpers import assert_language_instruction


class FakeRuntime:
    def __init__(self, claude_outputs, codex_outputs, execute_output=None, verify_output=None):
        self.claude_outputs = list(claude_outputs)
        self.codex_outputs = list(codex_outputs)
        self.execute_output = execute_output or {
            "text": "changed files: app.py",
            "fields": {"verdict": "APPROVE", "report": "done"},
            "session_id": "codex-exec",
        }
        self.verify_output = verify_output or {
            "text": "acceptance passed",
            "fields": {"verdict": "APPROVE"},
            "session_id": "codex-verify",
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
        if mode == "verify":
            return self.verify_output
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


class FailingBlockedExecutionRuntime(FakeRuntime):
    def __init__(self):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "AGREED"}, "text": "Initial agreed", "session_id": "c1"},
                {"fields": {"status": "AGREED"}, "text": "Redirect agreed", "session_id": "c2"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "APPROVE"}, "text": "Initial approved", "session_id": "x1"},
                {"fields": {"verdict": "APPROVE"}, "text": "Redirect approved", "session_id": "x2"},
            ],
        )
        self.execute_started = threading.Event()
        self.release_execute = threading.Event()

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            self.executed = True
            self.execute_started.set()
            self.release_execute.wait(timeout=2)
            raise RuntimeError("execution was killed")
        return super().codex_turn(prompt, ctx, mode)


class AbortTriggeredExecutionRuntime(FakeRuntime):
    def __init__(self):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "AGREED"}, "text": "Initial agreed", "session_id": "c1"},
                {"fields": {"status": "AGREED"}, "text": "Redirect agreed", "session_id": "c2"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "APPROVE"}, "text": "Initial approved", "session_id": "x1"},
                {"fields": {"verdict": "APPROVE"}, "text": "Redirect approved", "session_id": "x2"},
            ],
        )
        self.execute_started = threading.Event()
        self.abort_received = threading.Event()
        self.execute_calls = 0

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            self.executed = True
            self.execute_calls += 1
            self.execute_started.set()
            if self.abort_received.wait(timeout=2):
                raise RuntimeError("execution was killed")
            return self.execute_output
        return super().codex_turn(prompt, ctx, mode)


class GitWritingRuntime(FakeRuntime):
    def __init__(self, *, verify_output=None, dirty_during_verify=False):
        super().__init__(
            claude_outputs=[
                {
                    "fields": {
                        "status": "AGREED",
                        "allowed_paths": ["src/**"],
                        "acceptance": "result file exists and tests pass",
                    },
                    "text": "Create src/result.txt and run tests",
                    "session_id": "claude-plan",
                }
            ],
            codex_outputs=[
                {"fields": {"verdict": "APPROVE"}, "text": "Plan approved", "session_id": "codex-review"}
            ],
            verify_output=verify_output,
        )
        self.dirty_during_verify = dirty_during_verify

    def codex_turn(self, prompt, ctx, mode):
        if mode == "execute":
            result_path = self.repo_path / "src" / "result.txt"
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text("done\n")
        elif mode == "verify" and self.dirty_during_verify:
            (self.repo_path / "verifier.tmp").write_text("verifier changed this\n")
        return super().codex_turn(prompt, ctx, mode)


class BlockingVerifyRuntime(GitWritingRuntime):
    def __init__(self):
        super().__init__()
        self.verify_started = threading.Event()
        self.release_verify = threading.Event()

    def codex_turn(self, prompt, ctx, mode):
        if mode == "verify":
            self.verify_started.set()
            self.release_verify.wait(timeout=2)
        return super().codex_turn(prompt, ctx, mode)


class RedirectingReviewRuntime(FakeRuntime):
    def __init__(self, store, task_id_holder):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "PROPOSING"}, "text": "Initial plan", "session_id": "c1"},
                {"fields": {"status": "AGREED"}, "text": "Redirected plan", "session_id": "c2"},
            ],
            codex_outputs=[
                {"fields": {"verdict": "CHANGES_REQUESTED"}, "text": "Needs redirect", "session_id": "x1"},
                {"fields": {"verdict": "APPROVE"}, "text": "Approved redirect", "session_id": "x2"},
            ],
        )
        self.store = store
        self.task_id_holder = task_id_holder
        self.redirected = False

    def codex_turn(self, prompt, ctx, mode):
        result = super().codex_turn(prompt, ctx, mode)
        if mode == "review" and not self.redirected:
            self.redirected = True
            self.store.append_event(
                self.task_id_holder["task_id"],
                actor="human",
                event_type="redirect",
                payload={"text": "Use the new architecture", "user_id": 42},
            )
        return result


class EndlessRedirectRuntime(FakeRuntime):
    def __init__(self, store, task_id_holder):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "PROPOSING"}, "text": f"Plan {index}", "session_id": f"c{index}"}
                for index in range(8)
            ],
            codex_outputs=[
                {"fields": {"verdict": "CHANGES_REQUESTED"}, "text": f"Review {index}", "session_id": f"x{index}"}
                for index in range(8)
            ],
        )
        self.store = store
        self.task_id_holder = task_id_holder
        self.redirects = 0

    def codex_turn(self, prompt, ctx, mode):
        result = super().codex_turn(prompt, ctx, mode)
        if mode == "review":
            self.redirects += 1
            self.store.append_event(
                self.task_id_holder["task_id"],
                actor="human",
                event_type="redirect",
                payload={"text": f"Redirect {self.redirects}", "user_id": 42},
            )
        return result


class ThreeRedirectRuntime(FakeRuntime):
    def __init__(self, store, task_id_holder):
        super().__init__(
            claude_outputs=[
                {"fields": {"status": "PROPOSING"}, "text": f"Plan {index}", "session_id": f"c{index}"}
                for index in range(1, 4)
            ]
            + [{"fields": {"status": "AGREED"}, "text": "Final plan", "session_id": "c4"}],
            codex_outputs=[
                {"fields": {"verdict": "CHANGES_REQUESTED"}, "text": f"Review {index}", "session_id": f"x{index}"}
                for index in range(1, 4)
            ]
            + [{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x4"}],
        )
        self.store = store
        self.task_id_holder = task_id_holder
        self.redirects = 0

    def codex_turn(self, prompt, ctx, mode):
        result = super().codex_turn(prompt, ctx, mode)
        if mode == "review" and self.redirects < 3:
            self.redirects += 1
            self.store.append_event(
                self.task_id_holder["task_id"],
                actor="human",
                event_type="redirect",
                payload={"text": f"Redirect {self.redirects}", "user_id": 42},
            )
        return result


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
        self.reset_calls = []
        self.commit_calls = []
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

    def commit_all(self, worktree_path, message):
        self.commit_calls.append((str(worktree_path), message))
        path = Path(worktree_path)
        subprocess.run(["git", "add", "-A"], cwd=path, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(
            [
                "git", "-c", "user.name=telegram-dual-agent",
                "-c", "user.email=telegram-dual-agent@example.invalid",
                "commit", "-m", message,
            ],
            cwd=path,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ).stdout.strip()

    def cleanup(self, *, repo_path, worktree_path, branch, delete_branch=False):
        self.cleaned.append((repo_path, worktree_path, branch, delete_branch))

    def reset(self, worktree_path):
        self.reset_calls.append(str(worktree_path))


class RecordingWorktreeManager(WorktreeManager):
    def __init__(self):
        super().__init__()
        self.reset_calls = []

    def reset(self, worktree_path):
        self.reset_calls.append(str(worktree_path))
        super().reset(worktree_path)


class FailingWorktreeManager:
    def prepare(self, *, repo_path, task_id):
        raise RuntimeError("worktree exploded")


class FakeProcessRegistry:
    def __init__(self):
        self.aborted = []

    def abort(self, task_id):
        self.aborted.append(task_id)


class AbortTriggeredProcessRegistry(FakeProcessRegistry):
    def __init__(self, runtime):
        super().__init__()
        self.runtime = runtime

    def abort(self, task_id):
        super().abort(task_id)
        self.runtime.abort_received.set()


class StatusWaitingResetWorktreeManager(FakeWorktreeManager):
    def __init__(self, store, task_id_holder, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.store = store
        self.task_id_holder = task_id_holder

    def reset(self, worktree_path):
        super().reset(worktree_path)
        task_id = self.task_id_holder["task_id"]
        deadline = threading.Event()
        for _ in range(100):
            if self.store.get_task(task_id)["status"] != "EXECUTING":
                return
            deadline.wait(timeout=0.01)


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
    def test_orchestrator_role_prompts_use_matching_personas_after_plain_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            claude_prompts = [
                orchestrator._build_planning_prompt("Add README"),
                orchestrator._build_revision_prompt("Needs revision"),
                orchestrator._build_final_confirmation_prompt("Looks good"),
            ]
            for prompt in claude_prompts:
                with self.subTest(role="claude", prompt=prompt[:40]):
                    self.assertIn("uncle figure", prompt)
                    self.assertNotIn("ice-queen persona", prompt)
                    self.assertLess(prompt.index("general adult reader"), prompt.index("uncle figure"))

            execution_prompt = orchestrator._build_execution_prompt(
                task_id,
                {"original_task": "Add README"},
            )
            self.assertIn("ice-queen persona", execution_prompt)
            self.assertNotIn("uncle figure", execution_prompt)
            self.assertLess(
                execution_prompt.index("general adult reader"),
                execution_prompt.index("ice-queen persona"),
            )

    def test_orchestrator_role_prompts_use_plain_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            prompts = [
                orchestrator._build_planning_prompt("Add README"),
                orchestrator._build_revision_prompt("Needs revision"),
                orchestrator._build_final_confirmation_prompt("Looks good"),
                orchestrator._build_execution_prompt(task_id, {"original_task": "Add README"}),
            ]

            for prompt in prompts:
                with self.subTest(prompt=prompt[:40]):
                    self.assertIn("general adult reader", prompt)

    def test_start_task_acknowledges_before_any_agent_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            messenger = FakeMessenger()
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )

            task_id = Orchestrator(store, runtime, messenger).start_task("/repo", "Build it", user_id=42)

            self.assertEqual(messenger.messages[0][0], "system")
            self.assertIn(f"任務 {task_id} 已收到", messenger.messages[0][1])
            first_agent_index = next(index for index, message in enumerate(messenger.messages) if message[0] != "system")
            self.assertEqual(first_agent_index, 1)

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

    def test_guidance_events_are_injected_into_next_codex_review_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Build it"})
            store.append_event(
                task_id,
                actor="human",
                event_type="guidance",
                payload={"text": "Keep the public API stable"},
            )
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Plan", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            orchestrator = Orchestrator(store, runtime, FakeMessenger())

            orchestrator._run_discussion(task_id, "Build it", user_id=42)

            review_prompt = [prompt for mode, prompt in runtime.prompts if mode == "review"][0]
            self.assertIn("ORIGINAL USER TASK (immutable, verify the plan satisfies THIS):", review_prompt)
            self.assertIn("Build it", review_prompt)
            self.assertIn("HUMAN GUIDANCE (follow these):", review_prompt)
            self.assertIn("Keep the public API stable", review_prompt)

    def test_convergence_appends_versioned_hashed_contract_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["src/**"],
                            "acceptance": "Tests pass",
                            "skills": ["careful"],
                        },
                        "text": "Implement the agreed plan",
                        "session_id": "c1",
                    }
                ],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            orchestrator = Orchestrator(store, runtime, FakeMessenger(), skill_catalog=FakeSkillCatalog())

            task_id = orchestrator.start_task("/repo", "Preserve this original task", user_id=42)

            contracts = [event["payload"] for event in store.list_events(task_id) if event["type"] == "contract"]
            self.assertEqual(len(contracts), 1)
            self.assertEqual(contracts[0]["version"], 1)
            self.assertRegex(contracts[0]["hash"], r"^[0-9a-f]{12}$")
            self.assertEqual(contracts[0]["original_task"], "Preserve this original task")
            self.assertEqual(contracts[0]["plan_text"], "Implement the agreed plan")
            self.assertEqual(contracts[0]["allowed_paths"], ["src/**"])
            self.assertEqual(contracts[0]["acceptance"], "Tests pass")
            self.assertEqual(contracts[0]["skills"], ["careful"])
            hash_content = {key: value for key, value in contracts[0].items() if key not in {"version", "hash"}}
            expected_hash = hashlib.sha256(
                json.dumps(hash_content, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:12]
            rebuilt = orchestrator._build_contract(task_id)
            self.assertEqual(contracts[0]["hash"], expected_hash)
            self.assertEqual(rebuilt["version"], 2)
            self.assertEqual(rebuilt["hash"], contracts[0]["hash"])
            self.assertEqual(store.get_approval(task_id)["contract_hash"], contracts[0]["hash"])

    def test_ref_text_reaches_planning_execution_and_plan_contract_with_truncation_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Build it"})
            long_ref = "reference-" + ("x" * 20000)
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            orchestrator.ref(task_id, long_ref, user_id=42)
            planning_prompt = orchestrator._build_planning_prompt("Build it", task_id=task_id)
            execution_prompt = orchestrator._build_execution_prompt(task_id)
            plan_text = orchestrator._render_plan_contract_for_task(task_id)

            for text in (planning_prompt, execution_prompt):
                self.assertIn("REFERENCES (provided by the human; fetch URLs if you are able):", text)
                self.assertIn("reference-", text)
                self.assertIn("[truncated]", text)
            self.assertIn("references:", plan_text)
            self.assertIn("reference-", plan_text)
            self.assertIn("[truncated]", plan_text)

    def test_ref_and_ref_file_during_execution_are_recorded_with_honest_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="EXECUTING")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)

            orchestrator.ref(task_id, "late text", user_id=42)
            orchestrator.ref_file(
                task_id,
                file_name="late.txt",
                mime_type="text/plain",
                size=4,
                file_bytes=b"late",
                caption="",
                user_id=42,
            )

            self.assertEqual([event["type"] for event in store.list_events(task_id)], ["reference", "reference"])
            self.assertEqual(len(messenger.messages), 2)
            for _, message in messenger.messages:
                self.assertIn("本次執行不會帶上", message)
                self.assertIn("/revise <說明>", message)

    def test_file_reference_embeds_text_excerpt_and_copies_to_agent_refs_without_scope_violation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            worktree_path = Path(tmp) / "worktree"
            task_id = store.create_task(repo_path="/repo")
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Build it"})
            store.append_event(
                task_id,
                actor="claude",
                event_type="plan",
                payload={
                    "fields": {"status": "AGREED", "allowed_paths": ["src/**"], "acceptance": "Done"},
                    "text": "Approved plan",
                },
            )
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            orchestrator.ref_file(
                task_id,
                file_name="../需求 說明.txt",
                mime_type="text/plain",
                size=13,
                file_bytes="檔案內容".encode(),
                caption="read this",
                user_id=42,
            )
            references_prompt = orchestrator._references_block(task_id)
            contract = orchestrator._build_contract(task_id)
            orchestrator._write_plan_contract(task_id, worktree_path, contract)

            self.assertIn("檔案內容", references_prompt)
            self.assertTrue((worktree_path / ".agent-refs" / "需求說明.txt").exists())
            self.assertTrue(_is_contract_path(".agent-refs/需求說明.txt"))
            self.assertEqual(orchestrator._scope_violations(contract, [".agent-refs/需求說明.txt"])[0], [])
            self.assertIn(".agent-refs/需求說明.txt", (worktree_path / "PLAN.md").read_text())

    def test_binary_file_reference_is_described_without_embedded_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            orchestrator.ref_file(
                task_id,
                file_name="image.bin",
                mime_type="application/octet-stream",
                size=3,
                file_bytes=b"\xff\x00\x01",
                caption="",
                user_id=42,
            )

            block = orchestrator._references_block(task_id)
            self.assertIn("file: image.bin (application/octet-stream, 3 bytes)", block)
            self.assertIn("內容未內嵌", block)
            self.assertNotIn("\xff", block)

    def test_file_reference_rejects_oversize_and_too_many_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)

            orchestrator.ref_file(
                task_id,
                file_name="huge.txt",
                mime_type="text/plain",
                size=10 * 1024 * 1024 + 1,
                file_bytes=b"",
                caption="",
                user_id=42,
            )
            for index in range(20):
                orchestrator.ref_file(
                    task_id,
                    file_name=f"file{index}.txt",
                    mime_type="text/plain",
                    size=1,
                    file_bytes=b"x",
                    caption="",
                    user_id=42,
                )
            orchestrator.ref_file(
                task_id,
                file_name="extra.txt",
                mime_type="text/plain",
                size=1,
                file_bytes=b"x",
                caption="",
                user_id=42,
            )

            file_events = [event for event in store.list_events(task_id) if event["type"] == "reference"]
            self.assertEqual(len(file_events), 20)
            self.assertTrue(any("10MB" in message[1] for message in messenger.messages))
            self.assertTrue(any("20" in message[1] for message in messenger.messages))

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
            self.assertEqual([m[0] for m in messenger.messages if m[0] != "system"][:3], ["claude", "codex", "claude"])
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
            self.assertEqual(
                [m[0] for m in messenger.messages if m[0] != "system"][:4],
                ["claude", "codex", "claude", "codex"],
            )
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

            contract = [event["payload"] for event in store.list_events(task_id) if event["type"] == "contract"][0]
            self.assertIn(f"contract: v1 #{contract['hash']}", runtime.plan_text)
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

            self.assertIn("契約 v1 #", messenger.approvals[0][2])
            self.assertIn("原始任務: Create nicoletravel", messenger.approvals[0][2])
            self.assertIn("allowed_paths:", messenger.approvals[0][2])
            self.assertIn("- nicoletravel/**", messenger.approvals[0][2])
            self.assertIn("acceptance: Travel blog exists", messenger.approvals[0][2])
            self.assertIn("介入指令:/inject 補充指導|/ref 加參考資料|/revise 改向|/abort 中止", messenger.approvals[0][2])

    def test_approval_uses_frozen_contract_after_late_claude_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = PlanReadingRuntime(
                claude_outputs=[
                    {
                        "fields": {
                            "status": "AGREED",
                            "allowed_paths": ["frozen/**"],
                            "acceptance": "Frozen file exists",
                        },
                        "text": "Approved frozen plan",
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
                    changed_paths=["frozen/result.txt"],
                ),
            )
            task_id = orchestrator.start_task("/repo", "Build frozen result", user_id=42)
            contracts = [event["payload"] for event in store.list_events(task_id) if event["type"] == "contract"]
            self.assertEqual(len(contracts), 1)
            contract = contracts[0]
            store.append_event(
                task_id,
                actor="claude",
                event_type="revise",
                payload={
                    "fields": {"allowed_paths": ["late/**"], "acceptance": "Late result exists"},
                    "text": "Late unapproved plan",
                },
            )

            result = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertTrue(result)
            self.assertIn(f"contract: v{contract['version']} #{contract['hash']}", runtime.plan_text)
            self.assertIn("- frozen/**", runtime.plan_text)
            self.assertNotIn("- late/**", runtime.plan_text)
            execute_prompt = next(prompt for mode, prompt in runtime.prompts if mode == "execute")
            self.assertIn("ORIGINAL USER TASK:\nBuild frozen result", execute_prompt)
            self.assertIn("APPROVED CLAUDE PLAN:\nApproved frozen plan", execute_prompt)
            self.assertNotIn("Late unapproved plan", execute_prompt)
            self.assertEqual(store.get_task(task_id)["status"], "DONE")

    def test_contract_hash_mismatch_escalates_without_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[{"fields": {"status": "AGREED"}, "text": "Agreed", "session_id": "c1"}],
                codex_outputs=[{"fields": {"verdict": "APPROVE"}, "text": "Approved", "session_id": "x1"}],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            nonce = messenger.approvals[0][1]
            with store._connect() as conn:
                conn.execute(
                    "UPDATE approvals SET contract_hash = ? WHERE task_id = ?",
                    ("deadbeef1234", task_id),
                )

            result = orchestrator.approve(task_id, nonce=nonce, user_id=42)

            self.assertFalse(result)
            self.assertFalse(runtime.executed)
            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertTrue(any("核可契約遺失/不符,需重新收斂" in message for _, message in messenger.messages))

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

            self.assertEqual(worktrees.cleaned, [("/repo", "/worktree", "codex/task-1", False)])

    def test_cleanup_preserves_dirty_worktree_until_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree_path = Path(tmp) / "cleanup-worktree"
            worktree_path.mkdir()
            subprocess.run(["git", "init"], cwd=worktree_path, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (worktree_path / "result.txt").write_text("uncommitted\n")
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="DONE", worktree_path=str(worktree_path), branch="codex/task-1")
            worktrees = FakeWorktreeManager()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger, worktree_manager=worktrees)

            orchestrator.cleanup(task_id)

            self.assertEqual(worktrees.cleaned, [])
            self.assertTrue(worktree_path.exists())
            self.assertIn("worktree 有 1 個未提交檔案", messenger.messages[-1][1])
            self.assertIn(f"/cleanup {task_id} confirm", messenger.messages[-1][1])

            orchestrator.cleanup(task_id, confirm=True)

            self.assertEqual(worktrees.cleaned, [("/repo", str(worktree_path), "codex/task-1", True)])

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

    def test_status_and_summary_fall_back_to_latest_done_task_with_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(
                task_id,
                status="DONE",
                rounds=2,
                worktree_path="/tmp/task-worktree",
                branch="codex/task-1",
            )
            store.append_event(task_id, actor="codex", event_type="execute", payload={"text": "Completed result"})
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            status = orchestrator.status_latest()
            summary = orchestrator.summary_latest()

            self.assertIn(f"無活躍任務。最近任務 {task_id}:DONE(2 rounds)", status)
            self.assertIn("/tmp/task-worktree", status)
            self.assertIn("codex/task-1", status)
            self.assertIn("成果位置", status)
            self.assertIn(f"Task {task_id} summary:", summary)
            self.assertIn("Completed result", summary)

    def test_status_falls_back_to_latest_failed_task_with_last_error_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="FAILED", rounds=1)
            store.append_event(task_id, actor="system", event_type="error", payload={"message": "older failure"})
            store.append_event(task_id, actor="system", event_type="error", payload={"message": "latest failure reason"})
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger())

            status = orchestrator.status_latest()

            self.assertIn(f"無活躍任務。最近任務 {task_id}:FAILED(1 rounds)", status)
            self.assertIn("latest failure reason", status)
            self.assertNotIn("older failure", status)
            self.assertIn("/task", status)

    def test_inject_records_human_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)

            orchestrator.inject(task_id, "Add stronger tests", user_id=42)

            event = store.list_events(task_id)[0]
            self.assertEqual(event["type"], "guidance")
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

    def test_inject_during_reviewing_records_guidance_without_restarting(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="REVIEWING")
            runtime = FakeRuntime([], [])
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)

            orchestrator.inject(task_id, "Use smaller functions", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "REVIEWING")
            self.assertEqual(runtime.claude_prompts, [])
            self.assertEqual(store.list_events(task_id)[0]["type"], "guidance")
            self.assertIn("下一輪納入討論", messenger.messages[-1][1])

    def test_inject_during_execution_suggests_revise_without_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="EXECUTING")
            registry = FakeProcessRegistry()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger, process_registry=registry)

            orchestrator.inject(task_id, "Switch approach", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "EXECUTING")
            self.assertEqual(registry.aborted, [])
            self.assertEqual(store.list_events(task_id)[0]["type"], "guidance")
            self.assertIn("/revise", messenger.messages[-1][1])

    def test_terminal_tasks_reject_inject_ref_and_revise_without_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="DONE")
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)

            orchestrator.inject(task_id, "late guidance", user_id=42)
            orchestrator.ref(task_id, "late reference", user_id=42)
            orchestrator.revise(task_id, "late redirect", user_id=42)

            self.assertEqual(store.list_events(task_id), [])
            self.assertEqual(len([message for message in messenger.messages if "已結束" in message[1]]), 3)

    def test_revise_during_reviewing_is_taken_over_at_round_boundary_and_resets_round_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            runtime = RedirectingReviewRuntime(store, task_id_holder)
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = store.create_task(repo_path="/repo")
            task_id_holder["task_id"] = task_id
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Original task"})

            orchestrator._run_discussion(task_id, "Original task", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertIn("HUMAN REDIRECT (supersedes previous direction):", runtime.claude_prompts[1])
            self.assertIn("Use the new architecture", runtime.claude_prompts[1])
            self.assertEqual(store.get_task(task_id)["rounds"], 1)
            self.assertTrue(any("第 1 次改向" in message[1] for message in messenger.messages))

    def test_revise_during_awaiting_approval_replans_and_stale_nonce_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FakeRuntime(
                claude_outputs=[
                    {"fields": {"status": "AGREED"}, "text": "Initial agreed", "session_id": "c1"},
                    {"fields": {"status": "AGREED"}, "text": "Redirect agreed", "session_id": "c2"},
                ],
                codex_outputs=[
                    {"fields": {"verdict": "APPROVE"}, "text": "Initial approved", "session_id": "x1"},
                    {"fields": {"verdict": "APPROVE"}, "text": "Redirect approved", "session_id": "x2"},
                ],
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger)
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            stale_nonce = messenger.approvals[0][1]

            orchestrator.revise(task_id, "Use a different structure", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertIn("HUMAN REDIRECT (supersedes previous direction):", runtime.claude_prompts[1])
            self.assertFalse(orchestrator.approve(task_id, nonce=stale_nonce, user_id=42))
            self.assertFalse(runtime.executed)

    def test_revise_during_execution_aborts_resets_replans_and_old_execution_does_not_fail_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = FailingBlockedExecutionRuntime()
            messenger = FakeMessenger()
            registry = FakeProcessRegistry()
            worktrees = FakeWorktreeManager(worktree_path=Path(tmp) / "worktree")
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=worktrees,
                process_registry=registry,
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            nonce = messenger.approvals[0][1]
            result = {}
            thread = threading.Thread(
                target=lambda: result.setdefault("approved", orchestrator.approve(task_id, nonce=nonce, user_id=42))
            )
            thread.start()
            self.assertTrue(runtime.execute_started.wait(timeout=1))

            orchestrator.revise(task_id, "Start over with a safer plan", user_id=42)
            runtime.release_execute.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertFalse(result["approved"])
            self.assertEqual(registry.aborted, [task_id])
            self.assertEqual(worktrees.reset_calls, [str(Path(tmp) / "worktree")])
            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertFalse(any("FAILED" in message[1] for message in messenger.messages))

    def test_revise_claims_executing_before_abort_so_approve_thread_cannot_fail_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = AbortTriggeredExecutionRuntime()
            messenger = FakeMessenger()
            registry = AbortTriggeredProcessRegistry(runtime)
            task_id_holder = {}
            worktrees = StatusWaitingResetWorktreeManager(
                store,
                task_id_holder,
                worktree_path=Path(tmp) / "worktree",
            )
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=worktrees,
                process_registry=registry,
            )
            task_id = orchestrator.start_task("/repo", "Build it", user_id=42)
            task_id_holder["task_id"] = task_id
            nonce = messenger.approvals[0][1]
            result = {}

            thread = threading.Thread(
                target=lambda: result.setdefault("approved", orchestrator.approve(task_id, nonce=nonce, user_id=42))
            )
            thread.start()
            self.assertTrue(runtime.execute_started.wait(timeout=1))

            orchestrator.revise(task_id, "Start over with a safer plan", user_id=42)
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertFalse(result["approved"])
            self.assertEqual(registry.aborted, [task_id])
            self.assertEqual(runtime.execute_calls, 1)
            self.assertEqual(len(runtime.claude_prompts), 2)
            self.assertEqual(runtime.modes.count("review"), 2)
            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_APPROVAL")
            self.assertFalse(any("FAILED" in message[1] for message in messenger.messages))
            self.assertEqual([event["type"] for event in store.list_events(task_id)].count("error"), 0)

    def test_redirect_more_than_three_times_escalates_to_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            runtime = EndlessRedirectRuntime(store, task_id_holder)
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, max_rounds=6)
            task_id = store.create_task(repo_path="/repo")
            task_id_holder["task_id"] = task_id
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Build it"})

            orchestrator._run_discussion(task_id, "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertTrue(any("改向" in message[1] for message in messenger.messages))

    def test_redirect_limit_accumulates_across_discussion_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id_holder = {}
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                ThreeRedirectRuntime(store, task_id_holder),
                messenger,
                max_rounds=3,
            )
            task_id = store.create_task(repo_path="/repo")
            task_id_holder["task_id"] = task_id
            store.append_event(task_id, actor="human", event_type="plan", payload={"text": "Build it"})

            orchestrator._run_discussion(task_id, "Build it", user_id=42)
            self.assertEqual(len([event for event in store.list_events(task_id) if event["type"] == "redirect"]), 3)
            store.update_task(task_id, status="REVIEWING")
            messenger.messages.clear()
            orchestrator.runtime = RedirectingReviewRuntime(store, task_id_holder)

            orchestrator._run_discussion(task_id, "Build it", user_id=42)

            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertTrue(any("改向超過 3 次" in message[1] for message in messenger.messages))

    def test_concurrent_fourth_redirect_escalates_without_recording_extra_redirect(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path="/repo")
            store.update_task(task_id, status="REVIEWING")
            for index in range(2):
                store.append_event(
                    task_id,
                    actor="human",
                    event_type="redirect",
                    payload={"text": f"Redirect {index + 1}", "user_id": 42},
                )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, FakeRuntime([], []), messenger)
            original_redirect_count = orchestrator._redirect_count
            count_barrier = threading.Barrier(2)

            def synchronized_redirect_count(resolved_task_id):
                count = original_redirect_count(resolved_task_id)
                try:
                    count_barrier.wait(timeout=0.2)
                except threading.BrokenBarrierError:
                    pass
                return count

            orchestrator._redirect_count = synchronized_redirect_count
            errors = []

            def revise(text):
                try:
                    orchestrator.revise(task_id, text, user_id=42)
                except Exception as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=revise, args=("Redirect 3",)),
                threading.Thread(target=revise, args=("Redirect 4",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=1)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            redirects = [event for event in store.list_events(task_id) if event["type"] == "redirect"]
            self.assertEqual(len(redirects), 3)
            self.assertEqual(store.get_task(task_id)["status"], "AWAITING_HUMAN")
            self.assertTrue(any("改向超過 3 次" in message[1] for message in messenger.messages))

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
            self.assertNotIn("even if the approved plan is vague", prompt)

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


class BatchCOrchestratorTests(unittest.TestCase):
    def test_success_commits_branch_then_records_verify_before_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = GitWritingRuntime()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=WorktreeManager(),
            )
            original_task = "Create a committed result that is independently verified"
            task_id = orchestrator.start_task(str(repo), original_task, user_id=42)

            approved = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertTrue(approved)
            task = store.get_task(task_id)
            self.assertEqual(task["status"], "DONE")
            events = store.list_events(task_id)
            commit_events = [event for event in events if event["type"] == "commit"]
            verify_events = [event for event in events if event["type"] == "verify"]
            self.assertEqual(len(commit_events), 1, "successful execution must record one commit event")
            self.assertEqual(len(verify_events), 1, "successful execution must record one verify event")
            commit_event = commit_events[0]
            verify_event = verify_events[0]
            commit_hash = commit_event["payload"]["hash"]
            self.assertEqual(commit_event["payload"]["branch"], task["branch"])
            self.assertEqual(self._git(repo, "rev-parse", task["branch"]).strip(), commit_hash)
            self.assertEqual(
                self._git(repo, "show", "-s", "--format=%s", commit_hash).strip(),
                f"task {task_id}: {original_task[:50]}",
            )
            self.assertLess(events.index(commit_event), events.index(verify_event))
            self.assertEqual(verify_event["payload"]["verdict"], "APPROVE")
            verify_prompt = next(prompt for mode, prompt in runtime.prompts if mode == "verify")
            self.assertIn("result file exists and tests pass", verify_prompt)
            self.assertIn(original_task, verify_prompt)

    def test_verifier_changes_requested_fails_but_preserves_commit_and_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = GitWritingRuntime(
                verify_output={
                    "text": "pytest failed with exit code 1",
                    "fields": {"verdict": "CHANGES_REQUESTED"},
                    "session_id": "codex-verify",
                }
            )
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, worktree_manager=WorktreeManager())
            task_id = orchestrator.start_task(str(repo), "Create result", user_id=42)

            approved = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(approved)
            task = store.get_task(task_id)
            self.assertEqual(task["status"], "FAILED")
            self.assertTrue(Path(task["worktree_path"]).exists())
            commit_events = [event for event in store.list_events(task_id) if event["type"] == "commit"]
            self.assertEqual(len(commit_events), 1, "failed verification must preserve the commit event")
            commit_event = commit_events[0]
            self.assertEqual(self._git(repo, "rev-parse", task["branch"]).strip(), commit_event["payload"]["hash"])
            self.assertTrue(any("驗收未通過" in text for _, text in messenger.messages))

    def test_dirty_verifier_resets_to_commit_and_fails_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = GitWritingRuntime(dirty_during_verify=True)
            messenger = FakeMessenger()
            worktrees = RecordingWorktreeManager()
            orchestrator = Orchestrator(store, runtime, messenger, worktree_manager=worktrees)
            task_id = orchestrator.start_task(str(repo), "Create result", user_id=42)

            approved = orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42)

            self.assertFalse(approved)
            task = store.get_task(task_id)
            self.assertEqual(task["status"], "FAILED")
            self.assertEqual(worktrees.reset_calls, [task["worktree_path"]])
            self.assertEqual(self._git(Path(task["worktree_path"]), "status", "--porcelain"), "")
            self.assertFalse((Path(task["worktree_path"]) / "verifier.tmp").exists())
            self.assertTrue(any("驗收未通過" in text for _, text in messenger.messages))

    def test_abort_during_verification_keeps_task_aborted(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = BlockingVerifyRuntime()
            messenger = FakeMessenger()
            registry = FakeProcessRegistry()
            orchestrator = Orchestrator(
                store,
                runtime,
                messenger,
                worktree_manager=WorktreeManager(),
                process_registry=registry,
            )
            task_id = orchestrator.start_task(str(repo), "Create result", user_id=42)
            result = {}
            thread = threading.Thread(
                target=lambda: result.setdefault(
                    "approved",
                    orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42),
                )
            )
            thread.start()
            self.assertTrue(runtime.verify_started.wait(timeout=1))

            orchestrator.abort(task_id, user_id=42)
            runtime.release_verify.set()
            thread.join(timeout=1)

            self.assertFalse(thread.is_alive())
            self.assertFalse(result["approved"])
            self.assertEqual(store.get_task(task_id)["status"], "ABORTED")
            self.assertEqual(registry.aborted, [task_id])
            self.assertFalse(any(event["type"] == "verify" for event in store.list_events(task_id)))
            self.assertNotIn(("system", f"Task {task_id} DONE"), messenger.messages)

    def test_done_report_contains_delivery_commit_branch_and_merge_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            store = EventStore(Path(tmp) / "events.sqlite3")
            runtime = GitWritingRuntime()
            messenger = FakeMessenger()
            orchestrator = Orchestrator(store, runtime, messenger, worktree_manager=WorktreeManager())
            task_id = orchestrator.start_task(str(repo), "Create result", user_id=42)

            self.assertTrue(orchestrator.approve(task_id, nonce=messenger.approvals[0][1], user_id=42))

            task = store.get_task(task_id)
            commit_events = [event for event in store.list_events(task_id) if event["type"] == "commit"]
            self.assertEqual(len(commit_events), 1, "DONE delivery requires a commit event")
            commit_hash = commit_events[0]["payload"]["hash"]
            delivered_text = "\n".join(text for _, text in messenger.messages)
            self.assertIn("交付", delivered_text)
            self.assertIn(task["branch"], delivered_text)
            self.assertIn(commit_hash, delivered_text)
            self.assertIn(task["worktree_path"], delivered_text)
            self.assertIn(f"cd {repo} && git merge {task['branch']}", delivered_text)
            self.assertIn("acceptance passed", delivered_text)

    def test_cleanup_preserves_branch_by_default_and_confirm_deletes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._init_repo(Path(tmp) / "repo")
            worktrees = WorktreeManager()
            prepared = worktrees.prepare(repo_path=repo, task_id="cleanup")
            (prepared.worktree_path / "result.txt").write_text("done\n")
            self.assertTrue(hasattr(worktrees, "commit_all"), "WorktreeManager.commit_all is required")
            worktrees.commit_all(prepared.worktree_path, "result")
            store = EventStore(Path(tmp) / "events.sqlite3")
            task_id = store.create_task(repo_path=str(repo))
            store.update_task(
                task_id,
                status="DONE",
                worktree_path=str(prepared.worktree_path),
                branch=prepared.branch,
            )
            orchestrator = Orchestrator(store, FakeRuntime([], []), FakeMessenger(), worktree_manager=worktrees)

            orchestrator.cleanup(task_id)

            self.assertFalse(prepared.worktree_path.exists())
            self.assertNotEqual(self._git(repo, "branch", "--list", prepared.branch).strip(), "")

            orchestrator.cleanup(task_id, confirm=True)

            self.assertEqual(self._git(repo, "branch", "--list", prepared.branch).strip(), "")

    def _init_repo(self, repo):
        repo.mkdir()
        self._git(repo, "init")
        (repo / "base.txt").write_text("base\n")
        self._git(repo, "add", "base.txt")
        self._git(
            repo,
            "-c", "user.name=Test User",
            "-c", "user.email=test@example.com",
            "commit", "-m", "initial",
        )
        return repo

    def _git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ).stdout


if __name__ == "__main__":
    unittest.main()
