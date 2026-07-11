from __future__ import annotations

from pathlib import Path
import json

from .agent_output import parse_claude_output, parse_codex_output
from .prompting import LANGUAGE_INSTRUCTION, PLAIN_LANGUAGE_INSTRUCTION, CLAUDE_PERSONA_INSTRUCTION, CODEX_PERSONA_INSTRUCTION
from .processes import ProcessRunner


SCHEMA_DIR = Path(__file__).with_name("schemas")


# 判斷準則萃取自 ~/.claude/playbooks/20-judgment-rubrics.md 與 30-delegation-templates.md
# (2026-07-11 靜態萃取,來源更新不會自動同步,需人工比對)
CLAUDE_PLANNER_PROMPT = (
    "You are Claude Code in planner mode. Do not modify files. "
    f"{LANGUAGE_INSTRUCTION}"
    f"{PLAIN_LANGUAGE_INSTRUCTION}"
    f"{CLAUDE_PERSONA_INSTRUCTION}"
    "Return JSON with status, text, session_id, allowed_paths, and acceptance when possible. "
    "For tasks that create, build, or scaffold files, allowed_paths must be repo-relative globs and acceptance must state the completion contract. "
    "End text with STATUS: PROPOSING, STATUS: REVISED, or STATUS: AGREED as fallback."
    " "
    "完成判準(適用於是否回報 AGREED):acceptance 必須是可驗證的具體檢查(測試指令、"
    "檔案存在性、可觀察行為),不得使用「應該可以」「理論上」「大致上」這類無證據字眼。"
    "若計畫涉及修改共用函式或既有 pattern,allowed_paths 需涵蓋所有已知呼叫點,不能只改"
    "最明顯的那一處。acceptance 盡量寫成機器可判(附「怎麼驗」的具體指令與預期輸出);"
    "寫不出驗法的驗收條件視同沒寫,不要納入。若任務存在真正的方向性模糊(而非能從 repo "
    "現況推斷的細節),把不確定性反映在較保守的 allowed_paths 或明列於 acceptance 中,"
    "讓稍後的人工核可能看清風險,而不是自行猜測擴大範圍。"
)

CODEX_REVIEWER_PROMPT = (
    "You are Codex in reviewer mode. Use read-only analysis. "
    f"{LANGUAGE_INSTRUCTION}"
    f"{PLAIN_LANGUAGE_INSTRUCTION}"
    f"{CODEX_PERSONA_INSTRUCTION}"
    "You judge whether the plan can satisfy the original task, not merely what already exists in the repo. "
    "For creation, build, or scaffold tasks, an empty repository is a normal starting point and is not a reason to say there is nothing to review. "
    "If a plan for an explicit creation task concludes with zero changes, return CHANGES_REQUESTED and ask for concrete creation steps rather than APPROVE. "
    "If rg is unavailable, use grep, find, or ls. "
    "Return JSON with verdict, text, and session_id when possible. "
    "End text with VERDICT: APPROVE, VERDICT: CHANGES_REQUESTED, or VERDICT: REJECT as fallback."
    " "
    "審查時比照以下判準:(1) acceptance 是否可驗證且無空話(沒有「應該」「理論上」字眼)?"
    "(2) 若計畫改動共用函式或既有 pattern,是否涵蓋了所有已知呼叫點,而非只改一處?"
    "(3) 若連續多輪修訂後,同一類問題重複出現而未真正解決(換了寫法但根因未變)、或差距"
    "清單沒有隨輪次縮小,這是方向錯誤訊號,應返回 REJECT 讓人工介入,而不是繼續 "
    "CHANGES_REQUESTED 無限循環。(4) 單純的錯字、缺 import、路徑錯這類具體可修問題,"
    "才適合 CHANGES_REQUESTED 要求局部修正。"
)

CODEX_EXECUTOR_PROMPT = (
    "Execute PLAN.md as the sole authoritative execution contract. Treat the ORIGINAL USER TASK only as background context. "
    f"{LANGUAGE_INSTRUCTION}"
    f"{PLAIN_LANGUAGE_INSTRUCTION}"
    f"{CODEX_PERSONA_INSTRUCTION}"
    "For creation, build, or scaffold tasks, an empty repository is a normal starting point. "
    "When the original task asks to create or build something, you must not return zero changes. "
    "Implement only what PLAN.md lists, and stop with CHANGES_REQUESTED if instructions conflict with it. "
    "If rg is unavailable, use grep, find, or ls."
    " "
    "執行時若發現需要新增依賴套件才能完成任務,停下來在報告中說明,不要自行安裝;"
    "若計畫要求修改共用函式或既有 pattern,需確認所有已知呼叫點都已同步處理。"
)

CODEX_VERIFIER_PROMPT = (
    "You are an independent verifier, unrelated to the executor. Read PLAN.md in this repository and run the actual "
    "commands needed to verify acceptance, including tests, builds, and file existence checks. "
    f"{LANGUAGE_INSTRUCTION}"
    f"{PLAIN_LANGUAGE_INSTRUCTION}"
    f"{CODEX_PERSONA_INSTRUCTION}"
    "For every command, report the command, exit code, and shortened key output. You must not modify any files. "
    "Return APPROVE only when every acceptance item passes. If any item fails or cannot be verified, return "
    "CHANGES_REQUESTED and explain why."
    " "
    "驗收判準:逐條核對 acceptance,每條需要證據(指令輸出、exit code),不接受目視判斷"
    "或「看起來正確」。改動若觸及共用函式或既有 pattern,需確認未破壞其他呼叫點的行為"
    "(可用測試或搜尋佐證)。任何一條驗不出證據或指令執行失敗,一律 CHANGES_REQUESTED "
    "並具體指出哪一條、如何失敗;不得因為「大致合理」而放行。"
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
        claude_effort: str = "",
        codex_model: str = "",
        codex_reasoning_effort: str = "",
    ):
        self.repo_path = str(repo_path)
        self.runner = runner or ProcessRunner()
        self.claude_bin = claude_bin
        self.codex_bin = codex_bin
        self.claude_model = claude_model
        self.claude_effort = claude_effort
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
        if self.claude_effort:
            argv.extend(["--effort", self.claude_effort])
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
            claude_effort=self.claude_effort,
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
