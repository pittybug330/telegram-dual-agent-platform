from __future__ import annotations

from pathlib import Path
import json

from .agent_output import parse_claude_output, parse_codex_output
from .prompting import LANGUAGE_INSTRUCTION
from .processes import ProcessRunner


SCHEMA_DIR = Path(__file__).with_name("schemas")


CLAUDE_PLANNER_PROMPT = (
    "You are Claude Code in planner mode. Do not modify files. "
    f"{LANGUAGE_INSTRUCTION}"
    "Return JSON with status, text, session_id, allowed_paths, and acceptance when possible. "
    "For tasks that create, build, or scaffold files, allowed_paths must be repo-relative globs and acceptance must state the completion contract. "
    "End text with STATUS: PROPOSING, STATUS: REVISED, or STATUS: AGREED as fallback."
)

CODEX_REVIEWER_PROMPT = (
    "You are Codex in reviewer mode. Use read-only analysis. "
    f"{LANGUAGE_INSTRUCTION}"
    "You judge whether the plan can satisfy the original task, not merely what already exists in the repo. "
    "For creation, build, or scaffold tasks, an empty repository is a normal starting point and is not a reason to say there is nothing to review. "
    "If a plan for an explicit creation task concludes with zero changes, return CHANGES_REQUESTED and ask for concrete creation steps rather than APPROVE. "
    "If rg is unavailable, use grep, find, or ls. "
    "Return JSON with verdict, text, and session_id when possible. "
    "End text with VERDICT: APPROVE, VERDICT: CHANGES_REQUESTED, or VERDICT: REJECT as fallback."
)

CODEX_EXECUTOR_PROMPT = (
    "Execute PLAN.md as the sole authoritative execution contract. Treat the ORIGINAL USER TASK only as background context. "
    f"{LANGUAGE_INSTRUCTION}"
    "For creation, build, or scaffold tasks, an empty repository is a normal starting point. "
    "When the original task asks to create or build something, you must not return zero changes. "
    "Implement only what PLAN.md lists, and stop with CHANGES_REQUESTED if instructions conflict with it. "
    "If rg is unavailable, use grep, find, or ls."
)

CODEX_VERIFIER_PROMPT = (
    "You are an independent verifier, unrelated to the executor. Read PLAN.md in this repository and run the actual "
    "commands needed to verify acceptance, including tests, builds, and file existence checks. "
    f"{LANGUAGE_INSTRUCTION}"
    "For every command, report the command, exit code, and shortened key output. You must not modify any files. "
    "Return APPROVE only when every acceptance item passes. If any item fails or cannot be verified, return "
    "CHANGES_REQUESTED and explain why."
)


class HeadlessAgentRuntime:
    def __init__(
        self,
        *,
        repo_path: str | Path,
        runner: ProcessRunner | None = None,
        claude_bin: str = "claude",
        codex_bin: str = "codex",
        claude_model: str = "",
        codex_model: str = "",
        codex_reasoning_effort: str = "",
    ):
        self.repo_path = str(repo_path)
        self.runner = runner or ProcessRunner()
        self.claude_bin = claude_bin
        self.codex_bin = codex_bin
        self.claude_model = claude_model
        self.codex_model = codex_model
        self.codex_reasoning_effort = codex_reasoning_effort

    def claude_turn(self, prompt: str, ctx: dict) -> dict:
        argv = [
            self.claude_bin,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(_load_schema("claude_turn.schema.json"), sort_keys=True),
            "--append-system-prompt",
            CLAUDE_PLANNER_PROMPT,
        ]
        if self.claude_model:
            argv.extend(["--model", self.claude_model])
        session_id = ctx.get("claude_session_id")
        if session_id:
            argv.extend(["--resume", str(session_id)])

        parsed = parse_claude_output(self.runner.run(argv, cwd=self.repo_path, task_id=_task_id(ctx)))
        return {"fields": parsed.fields, "text": parsed.text, "session_id": parsed.session_id}

    def codex_turn(self, prompt: str, ctx: dict, mode: str) -> dict:
        sandbox = "workspace-write" if mode in {"execute", "verify"} else "read-only"
        if mode == "execute":
            role_prompt = CODEX_EXECUTOR_PROMPT
        elif mode == "verify":
            role_prompt = CODEX_VERIFIER_PROMPT
        else:
            role_prompt = CODEX_REVIEWER_PROMPT
        full_prompt = f"{role_prompt}\n\n{prompt}"
        argv = [
            self.codex_bin,
            "exec",
            full_prompt,
            "--sandbox",
            sandbox,
            "--output-schema",
            str(SCHEMA_DIR / "codex_turn.schema.json"),
            "--json",
            "--ignore-user-config",
        ]
        if self.codex_model:
            argv.extend(["-m", self.codex_model])
        if self.codex_reasoning_effort:
            argv.extend(["-c", f'model_reasoning_effort="{self.codex_reasoning_effort}"'])

        parsed = parse_codex_output(self.runner.run(argv, cwd=self.repo_path, task_id=_task_id(ctx)))
        return {"fields": parsed.fields, "text": parsed.text, "session_id": parsed.session_id}

    def for_repo(self, repo_path: str | Path) -> "HeadlessAgentRuntime":
        return HeadlessAgentRuntime(
            repo_path=repo_path,
            runner=self.runner,
            claude_bin=self.claude_bin,
            codex_bin=self.codex_bin,
            claude_model=self.claude_model,
            codex_model=self.codex_model,
            codex_reasoning_effort=self.codex_reasoning_effort,
        )


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text())


def _task_id(ctx: dict) -> str | None:
    if "task_id" in ctx:
        return str(ctx["task_id"])
    task = ctx.get("task")
    if isinstance(task, dict) and task.get("task_id"):
        return str(task["task_id"])
    return None
