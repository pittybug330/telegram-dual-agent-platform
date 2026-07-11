import json
import unittest

from telegram_dual_agent import prompting
from telegram_dual_agent.headless_runtime import (
    CLAUDE_PLANNER_PROMPT,
    CODEX_EXECUTOR_PROMPT,
    CODEX_REVIEWER_PROMPT,
    CODEX_VERIFIER_PROMPT,
    HeadlessAgentRuntime,
    SCHEMA_DIR,
)
from telegram_dual_agent.processes import ProcessRegistry
from tests.helpers import assert_language_instruction


class FakeRunner:
    def __init__(self):
        self.calls = []

    def run(self, argv, *, cwd=None, input_text=None, task_id=None):
        self.calls.append((argv, cwd, input_text, task_id))
        if argv[0] == "claude":
            return '{"status":"AGREED","text":"Claude plan","session_id":"claude-session"}'
        return '{"verdict":"APPROVE","text":"Codex review","session_id":"codex-session"}'


class HeadlessRuntimeTests(unittest.TestCase):
    def test_plain_language_instruction_targets_general_adult_reader(self):
        self.assertIn("general adult reader", prompting.PLAIN_LANGUAGE_INSTRUCTION)

    def test_headless_role_prompts_use_plain_language(self):
        for prompt in [
            CLAUDE_PLANNER_PROMPT,
            CODEX_REVIEWER_PROMPT,
            CODEX_EXECUTOR_PROMPT,
            CODEX_VERIFIER_PROMPT,
        ]:
            with self.subTest(prompt=prompt[:40]):
                self.assertIn("general adult reader", prompt)

    def test_claude_turn_uses_configured_model_and_omits_flag_by_default(self):
        configured_runner = FakeRunner()
        configured = HeadlessAgentRuntime(
            runner=configured_runner,
            repo_path="/repo",
            claude_model="sonnet",
        )

        configured.claude_turn("Plan this", {})

        configured_argv = configured_runner.calls[0][0]
        model_index = configured_argv.index("--model")
        self.assertEqual(configured_argv[model_index + 1], "sonnet")

        default_runner = FakeRunner()
        default = HeadlessAgentRuntime(runner=default_runner, repo_path="/repo")
        default.claude_turn("Plan this", {})
        self.assertNotIn("--model", default_runner.calls[0][0])

    def test_codex_turn_uses_configured_model(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(
            runner=runner,
            repo_path="/repo",
            codex_model="gpt-5.4",
        )

        runtime.codex_turn("Review this", {}, mode="review")

        argv = runner.calls[0][0]
        model_index = argv.index("-m")
        self.assertEqual(argv[model_index + 1], "gpt-5.4")

    def test_codex_turn_uses_configured_reasoning_effort(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(
            runner=runner,
            repo_path="/repo",
            codex_reasoning_effort="high",
        )

        runtime.codex_turn("Review this", {}, mode="review")

        argv = runner.calls[0][0]
        config_index = argv.index("-c")
        self.assertEqual(argv[config_index + 1], 'model_reasoning_effort="high"')

    def test_default_model_settings_preserve_existing_argv(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        runtime.claude_turn("Plan this", {})
        runtime.codex_turn("Review this", {}, mode="review")

        claude_schema = json.dumps(json.loads((SCHEMA_DIR / "claude_turn.schema.json").read_text()), sort_keys=True)
        self.assertEqual(
            runner.calls[0][0],
            [
                "claude",
                "-p",
                "Plan this",
                "--output-format",
                "json",
                "--json-schema",
                claude_schema,
                "--append-system-prompt",
                CLAUDE_PLANNER_PROMPT,
            ],
        )
        self.assertEqual(
            runner.calls[1][0],
            [
                "codex",
                "exec",
                f"{CODEX_REVIEWER_PROMPT}\n\nReview this",
                "--sandbox",
                "read-only",
                "--output-schema",
                str(SCHEMA_DIR / "codex_turn.schema.json"),
                "--json",
                "--ignore-user-config",
            ],
        )

    def test_for_repo_preserves_model_settings(self):
        runtime = HeadlessAgentRuntime(
            repo_path="/repo",
            claude_model="opus",
            codex_model="gpt-5.4",
            codex_reasoning_effort="xhigh",
        )

        child = runtime.for_repo("/worktree")

        self.assertEqual(child.repo_path, "/worktree")
        self.assertEqual(child.claude_model, "opus")
        self.assertEqual(child.codex_model, "gpt-5.4")
        self.assertEqual(child.codex_reasoning_effort, "xhigh")

    def test_claude_turn_uses_print_json_and_resume_when_session_exists(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        result = runtime.claude_turn("Plan this", {"claude_session_id": "prev"})

        argv, cwd, _, _ = runner.calls[0]
        self.assertEqual(argv[:4], ["claude", "-p", "Plan this", "--output-format"])
        self.assertIn("json", argv)
        self.assertIn("--json-schema", argv)
        self.assertIn("--append-system-prompt", argv)
        self.assertIn("--resume", argv)
        self.assertIn("prev", argv)
        self.assertEqual(cwd, "/repo")
        self.assertEqual(result["fields"]["status"], "AGREED")
        self.assertEqual(result["session_id"], "claude-session")

    def test_codex_turn_uses_read_only_for_review_and_workspace_write_for_execute(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        runtime.codex_turn("Review this", {}, mode="review")
        runtime.codex_turn("Execute this", {}, mode="execute")
        runtime.codex_turn("Verify this", {}, mode="verify")

        review_argv = runner.calls[0][0]
        execute_argv = runner.calls[1][0]
        verify_argv = runner.calls[2][0]
        self.assertEqual(review_argv[:2], ["codex", "exec"])
        self.assertIn("--sandbox", review_argv)
        self.assertIn("read-only", review_argv)
        self.assertIn("--output-schema", review_argv)
        self.assertIn("workspace-write", execute_argv)
        self.assertIn("workspace-write", verify_argv)
        self.assertIn("independent", verify_argv[2].lower())
        self.assertIn("exit code", verify_argv[2].lower())
        self.assertIn("must not modify", verify_argv[2].lower())
        assert_language_instruction(self, verify_argv[2])

    def test_codex_turn_ignores_user_config_to_avoid_global_mcp_failures(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        runtime.codex_turn("Review this", {}, mode="review")

        argv = runner.calls[0][0]
        self.assertIn("--ignore-user-config", argv)

    def test_codex_prompt_allows_fallback_when_rg_is_unavailable(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        runtime.codex_turn("Review this", {}, mode="review")
        runtime.codex_turn("Execute this", {}, mode="execute")

        self.assertIn("If rg is unavailable, use grep, find, or ls.", runner.calls[0][0][2])
        self.assertIn("If rg is unavailable, use grep, find, or ls.", runner.calls[1][0][2])

    def test_codex_reviewer_prompt_frames_creation_tasks_against_original_task(self):
        self.assertIn("judge whether the plan can satisfy the original task", CODEX_REVIEWER_PROMPT)
        self.assertIn("empty repository is a normal starting point", CODEX_REVIEWER_PROMPT)
        self.assertIn("return CHANGES_REQUESTED", CODEX_REVIEWER_PROMPT)
        self.assertIn("rather than APPROVE", CODEX_REVIEWER_PROMPT)

    def test_codex_executor_prompt_prevents_creation_task_noop(self):
        self.assertIn("PLAN.md as the sole authoritative execution contract", CODEX_EXECUTOR_PROMPT)
        self.assertIn("ORIGINAL USER TASK only as background context", CODEX_EXECUTOR_PROMPT)
        self.assertIn("empty repository is a normal starting point", CODEX_EXECUTOR_PROMPT)
        self.assertIn("must not return zero changes", CODEX_EXECUTOR_PROMPT)

    def test_claude_planner_prompt_includes_verifiable_acceptance_criteria(self):
        self.assertIn("完成判準", CLAUDE_PLANNER_PROMPT)
        self.assertIn("acceptance 盡量寫成機器可判", CLAUDE_PLANNER_PROMPT)

    def test_codex_reviewer_prompt_includes_judgment_criteria(self):
        self.assertIn("審查時比照以下判準", CODEX_REVIEWER_PROMPT)
        self.assertIn("REJECT", CODEX_REVIEWER_PROMPT)

    def test_codex_executor_prompt_stops_before_adding_dependencies(self):
        self.assertIn("新增依賴套件", CODEX_EXECUTOR_PROMPT)

    def test_codex_verifier_prompt_requires_evidence_for_each_acceptance_item(self):
        self.assertIn("逐條核對 acceptance", CODEX_VERIFIER_PROMPT)
        self.assertIn("不接受目視判斷", CODEX_VERIFIER_PROMPT)

    def test_headless_role_prompts_request_traditional_chinese_but_keep_markers_english(self):
        for prompt in [CLAUDE_PLANNER_PROMPT, CODEX_REVIEWER_PROMPT, CODEX_EXECUTOR_PROMPT]:
            with self.subTest(prompt=prompt[:40]):
                assert_language_instruction(self, prompt)

    def test_runtime_uses_configured_binary_paths(self):
        runner = FakeRunner()
        runtime = HeadlessAgentRuntime(
            runner=runner,
            repo_path="/repo",
            claude_bin="/custom/claude",
            codex_bin="/custom/codex",
        )

        runtime.claude_turn("Plan", {})
        runtime.codex_turn("Review", {}, mode="review")

        self.assertEqual(runner.calls[0][0][0], "/custom/claude")
        self.assertEqual(runner.calls[1][0][0], "/custom/codex")

    def test_runtime_passes_task_id_to_runner_for_abort_tracking(self):
        class TaskAwareRunner(FakeRunner):
            def run(self, argv, *, cwd=None, input_text=None, task_id=None):
                self.calls.append((argv, cwd, input_text, task_id))
                return '{"status":"AGREED","text":"Claude plan","session_id":"claude-session"}'

        runner = TaskAwareRunner()
        runtime = HeadlessAgentRuntime(runner=runner, repo_path="/repo")

        runtime.claude_turn("Plan this", {"task": {"task_id": "task-1"}})

        self.assertEqual(runner.calls[0][3], "task-1")


class ProcessRegistryTests(unittest.TestCase):
    def test_abort_kills_registered_process_groups(self):
        killed = []
        registry = ProcessRegistry(killpg=lambda pgid, sig: killed.append((pgid, sig)))
        registry.register(task_id="task-1", pid=1234)

        registry.abort("task-1")

        self.assertEqual(killed[0][0], 1234)
        self.assertNotIn("task-1", registry.running_task_ids())

    def test_registry_is_thread_safe_for_register_unregister(self):
        registry = ProcessRegistry(killpg=lambda pgid, sig: None)

        for pid in range(100):
            registry.register(task_id="task-1", pid=pid)
        for pid in range(100):
            registry.unregister(task_id="task-1", pid=pid)

        self.assertEqual(registry.running_task_ids(), set())


if __name__ == "__main__":
    unittest.main()
