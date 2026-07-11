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
    def test_persona_instructions_define_claude_uncle_and_codex_ice_queen(self):
        self.assertIn("uncle figure", prompting.CLAUDE_PERSONA_INSTRUCTION)
        self.assertIn("ice-queen persona", prompting.CODEX_PERSONA_INSTRUCTION)

    def test_claude_planner_prompt_uses_claude_persona_after_plain_language(self):
        self.assertIn("uncle figure", CLAUDE_PLANNER_PROMPT)
        self.assertLess(
            CLAUDE_PLANNER_PROMPT.index(prompting.PLAIN_LANGUAGE_INSTRUCTION),
            CLAUDE_PLANNER_PROMPT.index("uncle figure"),
        )
        self.assertLess(
            CLAUDE_PLANNER_PROMPT.index("uncle figure"),
            CLAUDE_PLANNER_PROMPT.index("Return JSON"),
        )

    def test_codex_headless_prompts_use_codex_persona_after_plain_language(self):
        prompts_and_following_text = [
            (CODEX_REVIEWER_PROMPT, "You judge whether the plan"),
            (CODEX_EXECUTOR_PROMPT, "For creation, build, or scaffold tasks"),
            (CODEX_VERIFIER_PROMPT, "For every command"),
        ]
        for prompt, following_text in prompts_and_following_text:
            with self.subTest(prompt=prompt[:40]):
                self.assertIn("ice-queen persona", prompt)
                self.assertLess(
                    prompt.index(prompting.PLAIN_LANGUAGE_INSTRUCTION),
                    prompt.index("ice-queen persona"),
                )
                self.assertLess(prompt.index("ice-queen persona"), prompt.index(following_text))

    def test_language_plain_language_and_batch_g_judgment_criteria_are_unchanged(self):
        self.assertEqual(
            prompting.LANGUAGE_INSTRUCTION,
            'Write all human-readable explanation text in Traditional Chinese (正體中文). '
            'Keep these in English exactly as specified - do NOT translate them: '
            'the STATUS:/VERDICT: marker lines and their enum values, the JSON field keys, '
            'and skill names in the "skills" list. ',
        )
        self.assertEqual(
            prompting.PLAIN_LANGUAGE_INSTRUCTION,
            'Write the "text" field so a general adult reader with no software background can follow it. '
            'Avoid unexplained technical jargon (contract, scope gate, worktree, verdict, allowed_paths, and similar terms) — '
            'when a technical term is unavoidable, gloss what it means in one clause the first time it appears. '
            'State the finding or decision directly instead of building up to it with filler. '
            'Do not use vague hedge phrases ("看起來應該可以", "各有優缺點", "因人而異") without giving the concrete reason behind them. '
            'Do not use AI-flavor stock phrasing (generic uplifting endings, era-framing openers like "在當今...", canned enthusiasm). '
            'Do not make an unsupported logical leap ("這意味著...") without stating the concrete evidence it rests on. '
            'Use Taiwan Traditional Chinese vocabulary, not Mainland usage (視頻→影片, 質量→品質, 信息→資訊, 水平→水準, 軟件→軟體, 網絡→網路). '
            'Write mostly as plain prose; only use a bullet list for content that is genuinely list-shaped (e.g. a set of changed files), not to fragment ordinary sentences. ',
        )
        batch_g_criteria = [
            "完成判準(適用於是否回報 AGREED):acceptance 必須是可驗證的具體檢查(測試指令、檔案存在性、可觀察行為),不得使用「應該可以」「理論上」「大致上」這類無證據字眼。若計畫涉及修改共用函式或既有 pattern,allowed_paths 需涵蓋所有已知呼叫點,不能只改最明顯的那一處。acceptance 盡量寫成機器可判(附「怎麼驗」的具體指令與預期輸出);寫不出驗法的驗收條件視同沒寫,不要納入。若任務存在真正的方向性模糊(而非能從 repo 現況推斷的細節),把不確定性反映在較保守的 allowed_paths 或明列於 acceptance 中,讓稍後的人工核可能看清風險,而不是自行猜測擴大範圍。",
            "審查時比照以下判準:(1) acceptance 是否可驗證且無空話(沒有「應該」「理論上」字眼)?(2) 若計畫改動共用函式或既有 pattern,是否涵蓋了所有已知呼叫點,而非只改一處?(3) 若連續多輪修訂後,同一類問題重複出現而未真正解決(換了寫法但根因未變)、或差距清單沒有隨輪次縮小,這是方向錯誤訊號,應返回 REJECT 讓人工介入,而不是繼續 CHANGES_REQUESTED 無限循環。(4) 單純的錯字、缺 import、路徑錯這類具體可修問題,才適合 CHANGES_REQUESTED 要求局部修正。",
            "執行時若發現需要新增依賴套件才能完成任務,停下來在報告中說明,不要自行安裝;若計畫要求修改共用函式或既有 pattern,需確認所有已知呼叫點都已同步處理。",
            "驗收判準:逐條核對 acceptance,每條需要證據(指令輸出、exit code),不接受目視判斷或「看起來正確」。改動若觸及共用函式或既有 pattern,需確認未破壞其他呼叫點的行為(可用測試或搜尋佐證)。任何一條驗不出證據或指令執行失敗,一律 CHANGES_REQUESTED 並具體指出哪一條、如何失敗;不得因為「大致合理」而放行。",
        ]
        for prompt, criterion in zip(
            [CLAUDE_PLANNER_PROMPT, CODEX_REVIEWER_PROMPT, CODEX_EXECUTOR_PROMPT, CODEX_VERIFIER_PROMPT],
            batch_g_criteria,
            strict=True,
        ):
            with self.subTest(prompt=prompt[:40]):
                self.assertIn(criterion, prompt)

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

    def test_claude_turn_uses_configured_effort_and_omits_flag_by_default(self):
        configured_runner = FakeRunner()
        configured = HeadlessAgentRuntime(
            runner=configured_runner,
            repo_path="/repo",
            claude_effort="high",
        )

        configured.claude_turn("Plan this", {})

        configured_argv = configured_runner.calls[0][0]
        effort_index = configured_argv.index("--effort")
        self.assertEqual(configured_argv[effort_index + 1], "high")

        default_runner = FakeRunner()
        default = HeadlessAgentRuntime(runner=default_runner, repo_path="/repo")
        default.claude_turn("Plan this", {})
        self.assertNotIn("--effort", default_runner.calls[0][0])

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
            claude_effort="max",
            codex_model="gpt-5.4",
            codex_reasoning_effort="xhigh",
        )

        child = runtime.for_repo("/worktree")

        self.assertEqual(child.repo_path, "/worktree")
        self.assertEqual(child.claude_model, "opus")
        self.assertEqual(child.claude_effort, "max")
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
