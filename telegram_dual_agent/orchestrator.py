from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import threading
from typing import Any

from .agent_output import _normalize_string_list
from .persistence import ACTIVE_TASK_STATUSES
from .prompting import LANGUAGE_INSTRUCTION, PLAIN_LANGUAGE_INSTRUCTION, CLAUDE_PERSONA_INSTRUCTION, CODEX_PERSONA_INSTRUCTION
from .reporting import build_delivery_report, git_changed_paths


SCOPE_EXCEPTION_GLOBS = (
    "PLAN.md",
    ".agent-refs/**",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
    "Gemfile.lock",
    "Cargo.lock",
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test/**",
    "migrations/**",
    "**/migrations/**",
    "snapshots/**",
    "**/snapshots/**",
    "**/__snapshots__/**",
    "generated/**",
    "**/generated/**",
)
APPROVAL_WAITING_STATUSES = {"AWAITING_APPROVAL", "AWAITING_HUMAN"}
DISCUSSION_STATUSES = {"IDLE", "REVIEWING", "AWAITING_APPROVAL", "AWAITING_HUMAN"}
TERMINAL_STATUSES = {"DONE", "FAILED", "REJECTED", "ABORTED", "SCOPE_VIOLATION"}
INTERVENTION_HELP = "介入指令:/inject 補充指導|/ref 加參考資料|/revise 改向|/abort 中止"
GUIDANCE_ITEM_LIMIT = 2048
GUIDANCE_BLOCK_LIMIT = 8192
REFERENCE_ITEM_LIMIT = 4096
REFERENCE_BLOCK_LIMIT = 16384
REFERENCE_FILE_LIMIT = 10 * 1024 * 1024
REFERENCE_FILE_COUNT_LIMIT = 20


class Orchestrator:
    def __init__(
        self,
        store,
        runtime,
        messenger,
        *,
        max_rounds: int = 6,
        worktree_manager=None,
        process_registry=None,
        transcript_writer=None,
        reporter=None,
        skill_catalog=None,
    ):
        self.store = store
        self.runtime = runtime
        self.messenger = messenger
        self.max_rounds = max_rounds
        self.worktree_manager = worktree_manager
        self.process_registry = process_registry
        self.transcript_writer = transcript_writer
        self.reporter = reporter
        self.skill_catalog = skill_catalog
        self._task_gate_lock = threading.Lock()
        self._discussion_locks: dict[str, threading.Lock] = {}

    def start_task(self, repo_path: str, task_text: str, *, user_id: int) -> str:
        with self._task_gate_lock:
            active_task = self.store.active_task()
            if active_task is not None:
                raise RuntimeError(f"Task {active_task['task_id']} is already active")
            task_id = self.store.create_task(repo_path=repo_path)
        self._append_event(
            task_id,
            actor="human",
            event_type="plan",
            payload={"text": task_text, "user_id": user_id},
        )
        self.messenger.post_system_message(
            f"任務 {task_id} 已收到,開始規劃討論…\n{INTERVENTION_HELP}"
        )
        try:
            self._run_discussion(task_id, task_text, user_id=user_id)
        except ValueError as exc:
            if self._is_aborted(task_id):
                return task_id
            self._escalate_to_human(
                task_id,
                user_id=user_id,
                message=f"Agent output parse error; human guidance is required: {str(exc)[:500]}",
            )
        except Exception:
            if self._is_aborted(task_id):
                return task_id
            self._set_terminal_status(task_id, "FAILED")
            raise
        return task_id

    def approve(self, task_id: str, *, nonce: str, user_id: int) -> bool:
        with self._discussion_lock(task_id):
            if not self.store.verify_approval(task_id, nonce, user_id):
                self._append_event(
                    task_id,
                    actor="system",
                    event_type="reject",
                    payload={"reason": "approval_already_processed", "user_id": user_id},
                )
                self.messenger.post_system_message(f"Task {task_id} approval already processed.")
                return False
            approval = self.store.get_approval(task_id)
            contract = self._bound_contract(task_id, approval.get("contract_hash"))
            if contract is None:
                self._escalate_to_human(
                    task_id,
                    user_id=user_id,
                    message="核可契約遺失/不符,需重新收斂",
                )
                return False
            if not self.store.record_approval(task_id=task_id, nonce=nonce, user_id=user_id, decision="approve"):
                self._append_event(
                    task_id,
                    actor="system",
                    event_type="reject",
                    payload={"reason": "approval_already_processed", "user_id": user_id},
                )
                self.messenger.post_system_message(f"Task {task_id} approval already processed.")
                return False
            if not self.store.compare_and_set_task_status(
                task_id,
                from_statuses=APPROVAL_WAITING_STATUSES,
                to_status="EXECUTING",
            ):
                self.messenger.post_system_message(f"Task {task_id} approval already processed or no longer awaiting approval.")
                return False
            self._append_event(task_id, actor="human", event_type="approve", payload={"user_id": user_id})

        try:

            execution_runtime = self.runtime
            report_repo_path = None
            if self.worktree_manager is not None:
                task = self.store.get_task(task_id)
                worktree = self.worktree_manager.prepare(repo_path=task["repo_path"], task_id=task_id)
                report_repo_path = str(worktree.worktree_path)
                self.store.update_task(
                    task_id,
                    worktree_path=str(worktree.worktree_path),
                    branch=worktree.branch,
                )
                if getattr(worktree, "was_dirty", False):
                    self.messenger.post_system_message(
                        "Target repo is dirty; executing from an isolated worktree based on HEAD."
                    )
                self._write_plan_contract(task_id, worktree.worktree_path, contract)
                if hasattr(self.runtime, "for_repo"):
                    execution_runtime = self.runtime.for_repo(worktree.worktree_path)
            if self._is_aborted(task_id):
                return False

            result = execution_runtime.codex_turn(
                self._build_execution_prompt(task_id, contract),
                self._context(task_id),
                mode="execute",
            )
            if self._is_aborted(task_id):
                return False
            self._append_event(
                task_id,
                actor="codex",
                event_type="execute",
                payload={"fields": result["fields"], "text": result["text"]},
                session_id=result.get("session_id"),
            )
            execution_verdict = result["fields"].get("verdict") if isinstance(result["fields"], dict) else None
            execution_failed = execution_verdict != "APPROVE"
            report_text = result["text"]
            has_changes = True
            changed_paths: list[str] = []
            if self.reporter is not None:
                task = self.store.get_task(task_id)
                report_repo_path = report_repo_path or task.get("worktree_path") or task["repo_path"]
                risks = result["fields"].get("risks") if isinstance(result["fields"], dict) else []
                report_text = self.reporter.build(repo_path=report_repo_path, tests=result["text"], risks=risks or [])
                self._append_event(task_id, actor="system", event_type="report", payload={"text": report_text})
            if report_repo_path is not None:
                changed_paths = git_changed_paths(Path(report_repo_path))
                if self.reporter is not None:
                    has_changes = any(not _is_contract_path(path) for path in changed_paths)
            self.messenger.post_agent_message("codex", report_text)
            if execution_failed:
                if not self.store.compare_and_set_task_status(
                    task_id,
                    from_statuses={"EXECUTING"},
                    to_status="FAILED",
                ):
                    return False
                self._clear_discussion_lock(task_id)
                self.messenger.post_system_message(
                    f"Task {task_id} FAILED: execution verdict was {execution_verdict or 'missing'}."
                )
                return False
            violations, scope_reason = self._scope_violations(contract, changed_paths)
            if violations:
                if not self.store.compare_and_set_task_status(
                    task_id,
                    from_statuses={"EXECUTING"},
                    to_status="SCOPE_VIOLATION",
                ):
                    return False
                self._clear_discussion_lock(task_id)
                self._append_event(
                    task_id,
                    actor="system",
                    event_type="scope_violation",
                    payload={
                        "violations": violations,
                        "allowed_paths": contract["allowed_paths"],
                        "reason": scope_reason,
                    },
                )
                self.messenger.post_system_message(
                    f"Task {task_id} SCOPE_VIOLATION: {scope_reason}: "
                    + ", ".join(violations)
                )
                return False
            if not has_changes:
                if not self.store.compare_and_set_task_status(
                    task_id,
                    from_statuses={"EXECUTING"},
                    to_status="FAILED",
                ):
                    return False
                self._clear_discussion_lock(task_id)
                self.messenger.post_system_message(f"Task {task_id} FAILED: no file changes were produced.")
                return False
            if self._is_aborted(task_id):
                return False
            if self.worktree_manager is not None and report_repo_path is not None:
                task = self.store.get_task(task_id)
                original_task = str(contract.get("original_task") or "")
                commit_hash = self.worktree_manager.commit_all(
                    report_repo_path,
                    f"task {task_id}: {original_task[:50]}",
                )
                if not commit_hash:
                    raise RuntimeError("no changes were available to commit")
                branch = str(task.get("branch") or "")
                self._append_event(
                    task_id,
                    actor="system",
                    event_type="commit",
                    payload={"hash": commit_hash, "branch": branch},
                )
                if self._is_aborted(task_id):
                    return False
                verify_result = execution_runtime.codex_turn(
                    self._build_verification_prompt(contract),
                    self._context(task_id),
                    mode="verify",
                )
                if self._is_aborted(task_id):
                    return False
                verifier_changes = git_changed_paths(Path(report_repo_path))
                if verifier_changes:
                    self.worktree_manager.reset(report_repo_path)
                    summary = "驗收者修改了檔案: " + ", ".join(verifier_changes[:20])
                    if not self.store.compare_and_set_task_status(
                        task_id,
                        from_statuses={"EXECUTING"},
                        to_status="FAILED",
                    ):
                        return False
                    self._clear_discussion_lock(task_id)
                    self.messenger.post_system_message(f"Task {task_id} 驗收未通過:{summary}")
                    return False
                verify_fields = verify_result.get("fields")
                verify_verdict = verify_fields.get("verdict") if isinstance(verify_fields, dict) else None
                verify_text = str(verify_result.get("text") or "")
                if verify_verdict != "APPROVE":
                    if not self.store.compare_and_set_task_status(
                        task_id,
                        from_statuses={"EXECUTING"},
                        to_status="FAILED",
                    ):
                        return False
                    self._clear_discussion_lock(task_id)
                    self.messenger.post_system_message(
                        f"Task {task_id} 驗收未通過:{verify_text[:500]}"
                    )
                    return False
                self._append_event(
                    task_id,
                    actor="codex",
                    event_type="verify",
                    payload={"verdict": verify_verdict, "text": verify_text[:4000]},
                    session_id=verify_result.get("session_id"),
                )
                delivery = build_delivery_report(
                    repo_path=task["repo_path"],
                    branch=branch,
                    commit_hash=commit_hash,
                    worktree_path=report_repo_path,
                    verification=verify_text,
                )
                self.messenger.post_agent_message("codex", delivery)
                if self._is_aborted(task_id):
                    return False
            if not self.store.compare_and_set_task_status(task_id, from_statuses={"EXECUTING"}, to_status="DONE"):
                return False
            self._clear_discussion_lock(task_id)
            self.messenger.post_system_message(f"Task {task_id} DONE")
            return True
        except Exception as exc:
            if self._is_aborted(task_id):
                return False
            if self.store.get_task(task_id)["status"] != "EXECUTING":
                return False
            self._set_terminal_status(task_id, "FAILED")
            self._append_event(task_id, actor="system", event_type="error", payload={"message": str(exc)})
            self.messenger.post_system_message(f"Task {task_id} FAILED: {exc}")
            return False

    def approve_latest(self, *, user_id: int) -> bool:
        approval = self.store.latest_pending_approval(user_id=user_id)
        if approval is None:
            self.messenger.post_system_message("No pending approval for your user.")
            return False
        return self.approve(str(approval["task_id"]), nonce=str(approval["nonce"]), user_id=user_id)

    def reject(self, task_id: str, *, nonce: str, user_id: int) -> bool:
        if not self.store.record_approval(task_id=task_id, nonce=nonce, user_id=user_id, decision="reject"):
            self._append_event(
                task_id,
                actor="system",
                event_type="reject",
                payload={"reason": "rejection_already_processed", "user_id": user_id},
            )
            self.messenger.post_system_message(f"Task {task_id} approval already processed.")
            return False
        self._append_event(task_id, actor="human", event_type="reject", payload={"user_id": user_id})
        if not self.store.compare_and_set_task_status(task_id, from_statuses=APPROVAL_WAITING_STATUSES, to_status="REJECTED"):
            self.messenger.post_system_message(f"Task {task_id} is no longer awaiting approval.")
            return False
        self._clear_discussion_lock(task_id)
        self.messenger.post_system_message(f"Task {task_id} rejected")
        return True

    def inject(self, task_id: str | None, text: str, *, user_id: int) -> None:
        resolved_task_id = self._resolve_intervention_task_id(task_id)
        if resolved_task_id is None:
            self.messenger.post_system_message("先用 /task 建立任務")
            return
        status = self.store.get_task(resolved_task_id)["status"]
        if status in TERMINAL_STATUSES:
            self.messenger.post_system_message("任務已結束")
            return
        self._append_event(
            resolved_task_id,
            actor="human",
            event_type="guidance",
            payload={"text": text, "user_id": user_id},
        )
        if status == "REVIEWING":
            self.messenger.post_system_message("已記錄,將於下一輪納入討論")
            return
        if status == "EXECUTING":
            self.messenger.post_system_message("執行中無法即時納入;要改向請用 /revise <說明>")
            return
        self.messenger.post_system_message(f"Human guidance injected into task {resolved_task_id}")
        with self._discussion_lock(resolved_task_id):
            status = self.store.get_task(resolved_task_id)["status"]
            if status in APPROVAL_WAITING_STATUSES:
                try:
                    self._run_discussion(resolved_task_id, self._original_task_text(resolved_task_id), user_id=user_id)
                except ValueError as exc:
                    self._escalate_to_human(
                        resolved_task_id,
                        user_id=user_id,
                        message=f"Agent output parse error; human guidance is required: {str(exc)[:500]}",
                    )

    def ref(self, task_id: str | None, text: str, *, user_id: int) -> None:
        resolved_task_id = self._resolve_intervention_task_id(task_id)
        if resolved_task_id is None:
            self.messenger.post_system_message("先用 /task 建立任務")
            return
        status = self.store.get_task(resolved_task_id)["status"]
        if status in TERMINAL_STATUSES:
            self.messenger.post_system_message("任務已結束")
            return
        self._append_event(
            resolved_task_id,
            actor="human",
            event_type="reference",
            payload={"kind": "text", "text": text, "user_id": user_id},
        )
        reference_number = self._reference_count(resolved_task_id)
        if status == "EXECUTING":
            self.messenger.post_system_message(
                f"參考資料 #{reference_number} 已記錄;本次執行不會帶上(契約已固定)。要立即影響請 /revise <說明>"
            )
            return
        self.messenger.post_system_message(f"參考資料 #{reference_number} 已加入,後續回合與執行都會帶上")

    def ref_file(
        self,
        task_id: str | None,
        *,
        file_name: str,
        mime_type: str,
        size: int,
        file_bytes: bytes,
        caption: str,
        user_id: int,
    ) -> None:
        resolved_task_id = self._resolve_intervention_task_id(task_id)
        if resolved_task_id is None:
            self.messenger.post_system_message("先 /task 建立任務再傳檔")
            return
        status = self.store.get_task(resolved_task_id)["status"]
        if status in TERMINAL_STATUSES:
            self.messenger.post_system_message("任務已結束")
            return
        actual_size = max(size, len(file_bytes))
        if actual_size > REFERENCE_FILE_LIMIT:
            self.messenger.post_system_message("檔案超過 10MB,已拒收")
            return
        if self._reference_file_count(resolved_task_id) >= REFERENCE_FILE_COUNT_LIMIT:
            self.messenger.post_system_message("每個任務最多 20 個參考檔案,已拒收")
            return
        safe_name = self._unique_reference_file_name(resolved_task_id, file_name)
        root = self._reference_storage_dir(resolved_task_id)
        root.mkdir(parents=True, exist_ok=True)
        path = root / safe_name
        path.write_bytes(file_bytes)
        payload: dict[str, Any] = {
            "kind": "file",
            "path": str(path),
            "file_name": safe_name,
            "mime_type": mime_type or "application/octet-stream",
            "size": actual_size,
            "caption": caption,
            "user_id": user_id,
        }
        excerpt = _text_excerpt_for_reference(safe_name, mime_type, file_bytes)
        if excerpt is not None:
            payload["text_excerpt"] = excerpt
        self._append_event(resolved_task_id, actor="human", event_type="reference", payload=payload)
        reference_number = self._reference_count(resolved_task_id)
        if status == "EXECUTING":
            self.messenger.post_system_message(
                f"參考資料 #{reference_number} 已記錄;本次執行不會帶上(契約已固定)。要立即影響請 /revise <說明>"
            )
            return
        self.messenger.post_system_message(f"參考資料 #{reference_number} 已加入,後續回合與執行都會帶上")

    def revise(self, task_id: str | None, text: str, *, user_id: int) -> None:
        resolved_task_id = self._resolve_intervention_task_id(task_id)
        if resolved_task_id is None:
            self.messenger.post_system_message("先用 /task 建立任務")
            return
        with self._discussion_lock(resolved_task_id):
            status = self.store.get_task(resolved_task_id)["status"]
            if status in TERMINAL_STATUSES:
                self.messenger.post_system_message("任務已結束")
                return
            if self._redirect_count(resolved_task_id) >= 3:
                if status == "EXECUTING":
                    if not self.store.compare_and_set_task_status(
                        resolved_task_id,
                        from_statuses={"EXECUTING"},
                        to_status="REVIEWING",
                    ):
                        self.messenger.post_system_message("任務已結束")
                        return
                    if self.process_registry is not None:
                        self.process_registry.abort(resolved_task_id)
                    task = self.store.get_task(resolved_task_id)
                    if self.worktree_manager is not None and task.get("worktree_path"):
                        self.worktree_manager.reset(task["worktree_path"])
                self._escalate_to_human(
                    resolved_task_id,
                    user_id=user_id,
                    message="改向超過 3 次,需要人工確認。",
                )
                return
            self._append_event(
                resolved_task_id,
                actor="human",
                event_type="redirect",
                payload={"text": text, "user_id": user_id},
            )
            if status == "REVIEWING":
                self.messenger.post_system_message("本輪結束後將依新方向重新規劃")
                return
            if status == "EXECUTING":
                if not self.store.compare_and_set_task_status(
                    resolved_task_id,
                    from_statuses={"EXECUTING"},
                    to_status="REVIEWING",
                ):
                    self.messenger.post_system_message("任務已結束")
                    return
                if self.process_registry is not None:
                    self.process_registry.abort(resolved_task_id)
                task = self.store.get_task(resolved_task_id)
                if self.worktree_manager is not None and task.get("worktree_path"):
                    self.worktree_manager.reset(task["worktree_path"])
            try:
                self._run_discussion(resolved_task_id, self._redirected_task_text(resolved_task_id), user_id=user_id)
            except ValueError as exc:
                self._escalate_to_human(
                    resolved_task_id,
                    user_id=user_id,
                    message=f"Agent output parse error; human guidance is required: {str(exc)[:500]}",
                )

    def abort(self, task_id: str, *, user_id: int) -> None:
        if self.process_registry is not None:
            self.process_registry.abort(task_id)
        self._append_event(task_id, actor="human", event_type="abort", payload={"user_id": user_id})
        self._set_terminal_status(task_id, "ABORTED")
        self.messenger.post_system_message(f"Task {task_id} aborted")

    def abort_latest(self, *, user_id: int) -> None:
        task = self.store.active_task()
        if task is None:
            self.messenger.post_system_message("No active task to abort.")
            return
        self.abort(str(task["task_id"]), user_id=user_id)

    def cleanup(self, task_id: str, *, confirm: bool = False) -> None:
        task = self.store.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATUSES:
            self.messenger.post_system_message(f"Task {task_id} is active; abort or finish it before cleanup.")
            return
        if self.worktree_manager and task.get("worktree_path") and task.get("branch"):
            worktree_path = Path(task["worktree_path"])
            if not confirm and worktree_path.exists():
                changed_paths = git_changed_paths(worktree_path)
                if changed_paths:
                    self.messenger.post_system_message(
                        f"worktree 有 {len(changed_paths)} 個未提交檔案,將被永久刪除;"
                        f"確定請用 /cleanup {task_id} confirm"
                    )
                    return
            self.worktree_manager.cleanup(
                repo_path=task["repo_path"],
                worktree_path=task["worktree_path"],
                branch=task["branch"],
                delete_branch=confirm,
            )
        self._append_event(task_id, actor="system", event_type="report", payload={"cleanup": True})
        self.messenger.post_system_message(f"Task {task_id} cleanup complete")

    def status_latest(self) -> str:
        task = self.store.active_task()
        if task is not None:
            return f"Task {task['task_id']}: {task['status']} ({task['rounds']} rounds)"
        task = self.store.latest_task()
        if task is None:
            return "No active task"
        lines = [f"無活躍任務。最近任務 {task['task_id']}:{task['status']}({task['rounds']} rounds)"]
        status = str(task["status"])
        if status in {"FAILED", "SCOPE_VIOLATION"}:
            reason = self._terminal_reason(str(task["task_id"]), status)
            if reason:
                lines.append(f"原因: {reason[:300]}")
        if task.get("worktree_path"):
            lines.append(f"worktree: {task['worktree_path']} (branch: {task.get('branch') or '(unknown)'})")
        if status == "DONE":
            result_location = task.get("worktree_path") or "任務摘要"
            lines.append(f"下一步: 成果位置為 {result_location}。")
        elif status == "FAILED":
            lines.append("下一步: 可重新使用 /task 建立任務。")
        return "\n".join(lines)

    def summary_latest(self) -> str:
        task = self.store.active_task()
        if task is None:
            task = self.store.latest_task()
        if task is None:
            return "No active task"
        return self.summary(str(task["task_id"]))

    def _run_discussion(self, task_id: str, task_text: str, *, user_id: int) -> None:
        redirect_watermark = self._max_event_id(task_id, "redirect")
        current_task_text = task_text
        while True:
            if self._is_aborted(task_id):
                return
            claude_result = self.runtime.claude_turn(
                self._build_planning_prompt(current_task_text, task_id=task_id),
                self._context(task_id),
            )
            if self._is_aborted(task_id):
                return
            self._record_agent_turn(task_id, "claude", "plan", claude_result)
            self._record_skill_selection(task_id, claude_result)
            if not self.store.compare_and_set_task_status(
                task_id,
                from_statuses=DISCUSSION_STATUSES,
                to_status="REVIEWING",
            ):
                return

            last_prompt = claude_result["text"]
            restart = False
            for round_number in range(1, self.max_rounds + 1):
                if self._is_aborted(task_id):
                    return
                new_redirect_id = self._max_event_id(task_id, "redirect")
                if new_redirect_id > redirect_watermark:
                    redirect_count = self._redirect_count(task_id)
                    if redirect_count > 3:
                        self._escalate_to_human(task_id, user_id=user_id, message="改向超過 3 次,需要人工確認。")
                        return
                    redirect_watermark = new_redirect_id
                    current_task_text = self._redirected_task_text(task_id)
                    self.store.update_task(task_id, rounds=0)
                    self.messenger.post_system_message(f"已依新方向重新規劃(第 {redirect_count} 次改向)")
                    restart = True
                    break
                review_prompt = (
                    "ORIGINAL USER TASK (immutable, verify the plan satisfies THIS):\n"
                    f"{self._original_task_text(task_id) or '(missing)'}\n\n"
                    f"{last_prompt}"
                )
                codex_result = self.runtime.codex_turn(
                    self._with_skill_block(task_id, review_prompt),
                    self._context(task_id),
                    mode="review",
                )
                if self._is_aborted(task_id):
                    return
                self._record_agent_turn(task_id, "codex", "review", codex_result)
                self.store.update_task(task_id, rounds=round_number)
                new_redirect_id = self._max_event_id(task_id, "redirect")
                if new_redirect_id > redirect_watermark:
                    redirect_count = self._redirect_count(task_id)
                    if redirect_count > 3:
                        self._escalate_to_human(task_id, user_id=user_id, message="改向超過 3 次,需要人工確認。")
                        return
                    redirect_watermark = new_redirect_id
                    current_task_text = self._redirected_task_text(task_id)
                    self.store.update_task(task_id, rounds=0)
                    self.messenger.post_system_message(f"已依新方向重新規劃(第 {redirect_count} 次改向)")
                    restart = True
                    break

                if codex_result["fields"].get("verdict") == "APPROVE":
                    if claude_result["fields"].get("status") == "AGREED":
                        self._await_approval(task_id, user_id=user_id)
                        return
                    claude_result = self.runtime.claude_turn(
                        self._build_final_confirmation_prompt(codex_result["text"], task_id=task_id),
                        self._context(task_id),
                    )
                    if self._is_aborted(task_id):
                        return
                    self._record_agent_turn(task_id, "claude", "revise", claude_result)
                    if claude_result["fields"].get("status") == "AGREED":
                        self._await_approval(task_id, user_id=user_id)
                        return
                    last_prompt = claude_result["text"]
                    continue

                if codex_result["fields"].get("verdict") == "REJECT":
                    self._escalate_to_human(
                        task_id,
                        user_id=user_id,
                        message="Codex returned REJECT. Human guidance is required.",
                    )
                    return

                if round_number >= self.max_rounds:
                    break

                claude_result = self.runtime.claude_turn(self._build_revision_prompt(codex_result["text"], task_id=task_id), self._context(task_id))
                if self._is_aborted(task_id):
                    return
                self._record_agent_turn(task_id, "claude", "revise", claude_result)
                self._record_skill_selection(task_id, claude_result)
                last_prompt = claude_result["text"]
            if restart:
                continue
            break

        self._escalate_to_human(
            task_id,
            user_id=user_id,
            message=f"MAX_ROUNDS={self.max_rounds} reached. Use /inject, /approve, or /abort.",
        )

    def _await_approval(self, task_id: str, *, user_id: int) -> None:
        if self._is_aborted(task_id):
            return
        contract = self._build_contract(task_id)
        self._append_event(task_id, actor="system", event_type="contract", payload=contract)
        nonce = self.store.create_approval(task_id=task_id, user_id=user_id, contract_hash=contract["hash"])
        if not self.store.compare_and_set_task_status(
            task_id,
            from_statuses=DISCUSSION_STATUSES,
            to_status="AWAITING_APPROVAL",
        ):
            return
        self.messenger.post_approval_request(task_id, nonce, self._approval_summary(task_id, contract))

    def _escalate_to_human(self, task_id: str, *, user_id: int, message: str) -> None:
        if self._is_aborted(task_id):
            return
        contract = self._build_contract(task_id)
        self._append_event(task_id, actor="system", event_type="contract", payload=contract)
        nonce = self.store.create_approval(task_id=task_id, user_id=user_id, contract_hash=contract["hash"])
        if not self.store.compare_and_set_task_status(
            task_id,
            from_statuses=DISCUSSION_STATUSES,
            to_status="AWAITING_HUMAN",
        ):
            return
        self.messenger.post_system_message(message)
        self.messenger.post_approval_request(task_id, nonce, f"{message}\n\n{self._approval_summary(task_id, contract)}")

    def summary(self, task_id: str) -> str:
        events = self.store.list_events(task_id)
        agent_events = [event for event in events if event["actor"] in {"claude", "codex"}]
        lines = [f"Task {task_id} summary:"]
        for event in agent_events[-4:]:
            text = event["payload"].get("text", "")
            lines.append(f"- {event['actor']}: {text[:240]}")
        return "\n".join(lines)

    def _approval_summary(self, task_id: str, contract: dict[str, Any]) -> str:
        allowed_paths = contract["allowed_paths"]
        allowed_text = "\n".join(f"- {path}" for path in allowed_paths) if allowed_paths else "- (not specified)"
        acceptance = contract["acceptance"] or "(not specified)"
        return (
            f"契約 v{contract['version']} #{contract['hash']}\n"
            f"原始任務: {contract['original_task'][:200]}\n\n"
            f"{self.summary(task_id)}\n\n"
            "Execution contract:\n"
            "allowed_paths:\n"
            f"{allowed_text}\n"
            f"acceptance: {acceptance}\n\n"
            f"{INTERVENTION_HELP}"
        )

    def _latest_task_id(self) -> str:
        task = self.store.latest_task()
        if task is None:
            raise KeyError("No task exists")
        return str(task["task_id"])

    def _latest_active_task_id(self) -> str:
        task = self.store.active_task()
        if task is None:
            raise KeyError("No active task exists")
        return str(task["task_id"])

    def _resolve_intervention_task_id(self, task_id: str | None) -> str | None:
        if task_id:
            return task_id
        task = self.store.active_task()
        return str(task["task_id"]) if task is not None else None

    def _record_agent_turn(self, task_id: str, actor: str, event_type: str, result: dict[str, Any]) -> None:
        self._append_event(
            task_id,
            actor=actor,
            event_type=event_type,
            payload={"fields": result["fields"], "text": result["text"]},
            session_id=result.get("session_id"),
        )
        self.messenger.post_agent_message(actor, result["text"])

    def _append_event(self, task_id: str, *, actor: str, event_type: str, payload: dict[str, Any], session_id: str | None = None) -> None:
        event = self.store.append_event(task_id, actor=actor, event_type=event_type, payload=payload, session_id=session_id)
        if self.transcript_writer is not None:
            self.transcript_writer.append_event(task_id, event)

    def _context(self, task_id: str) -> dict[str, Any]:
        return {
            "task": self.store.get_task(task_id),
            "claude_session_id": _latest_session_id(self.store.list_events(task_id), actor="claude"),
        }

    def _is_aborted(self, task_id: str) -> bool:
        return self.store.get_task(task_id)["status"] == "ABORTED"

    def _discussion_lock(self, task_id: str) -> threading.Lock:
        with self._task_gate_lock:
            lock = self._discussion_locks.get(task_id)
            if lock is None:
                lock = threading.Lock()
                self._discussion_locks[task_id] = lock
            return lock

    def _clear_discussion_lock(self, task_id: str) -> None:
        with self._task_gate_lock:
            self._discussion_locks.pop(task_id, None)

    def _set_terminal_status(self, task_id: str, status: str) -> None:
        self.store.update_task(task_id, status=status)
        if status in TERMINAL_STATUSES:
            self._clear_discussion_lock(task_id)

    def _build_planning_prompt(self, task_text: str, *, task_id: str | None = None) -> str:
        prompt = (
            "You are Claude Code acting as planner only. Do not edit files. "
            f"{LANGUAGE_INSTRUCTION}"
            f"{PLAIN_LANGUAGE_INSTRUCTION}"
            f"{CLAUDE_PERSONA_INSTRUCTION}"
            "Use repo-relative paths for all file references. Do not use absolute paths. "
            "Return structured fields with status PROPOSING, REVISED, or AGREED. "
            "Also return allowed_paths as repo-relative glob patterns and acceptance as a concise verification contract. "
            "For creation, build, or scaffold tasks, an empty or sparse repository is a normal starting point. "
            "The plan must list the concrete files and directories to add; "
            "never conclude that no changes are needed because the repository is empty. "
            "For creation, build, or scaffold tasks, allowed_paths and acceptance are required.\n\n"
            f"TASK:\n{task_text}"
        )
        prompt = self._with_intervention_blocks(task_id, prompt)
        if self.skill_catalog is None:
            return prompt
        skills = self.skill_catalog.list_for_prompt()
        if not skills:
            return prompt
        return (
            f"{prompt}\n\n"
            'AVAILABLE SKILLS (pick the 0-3 most relevant by EXACT name; if none apply, return an empty list in the "skills" field):\n'
            f"{skills}"
        )

    def _build_final_confirmation_prompt(self, codex_text: str, *, task_id: str | None = None) -> str:
        original_task = self._original_task_block(task_id)
        return self._with_intervention_blocks(task_id, (
            "Codex approved the current plan. Confirm whether you agree with the exact approved plan. "
            f"{LANGUAGE_INSTRUCTION}"
            f"{PLAIN_LANGUAGE_INSTRUCTION}"
            f"{CLAUDE_PERSONA_INSTRUCTION}"
            "Return status AGREED only if no further changes are needed; otherwise return REVISED. "
            "Keep or refine allowed_paths and acceptance when they are part of the approved plan.\n\n"
            f"{original_task}"
            f"CODEX REVIEW:\n{codex_text}"
        ))

    def _build_revision_prompt(self, codex_text: str, *, task_id: str | None = None) -> str:
        original_task = self._original_task_block(task_id)
        prompt = (
            "Revise the plan according to the Codex review. "
            f"{LANGUAGE_INSTRUCTION}"
            f"{PLAIN_LANGUAGE_INSTRUCTION}"
            f"{CLAUDE_PERSONA_INSTRUCTION}"
            "Return structured fields with status REVISED or AGREED, plus allowed_paths and acceptance when the task needs file changes.\n\n"
            f"{original_task}"
            f"CODEX REVIEW:\n{codex_text}"
        )
        prompt = self._with_intervention_blocks(task_id, prompt)
        if self.skill_catalog is None:
            return prompt
        skills = self.skill_catalog.list_for_prompt()
        if not skills:
            return prompt
        return (
            f"{prompt}\n\n"
            'AVAILABLE SKILLS (pick the 0-3 most relevant by EXACT name; if none apply, return an empty list in the "skills" field):\n'
            f"{skills}"
        )

    def _build_execution_prompt(
        self,
        task_id: str,
        contract: dict[str, Any] | None = None,
    ) -> str:
        contract = contract or self._build_contract(task_id)
        events = self.store.list_events(task_id)
        codex_review = _last_event_text(events, actor="codex", event_type="review")
        prompt = (
            "Execute the approved plan in workspace-write mode. "
            f"{LANGUAGE_INSTRUCTION}"
            f"{PLAIN_LANGUAGE_INSTRUCTION}"
            f"{CODEX_PERSONA_INSTRUCTION}"
            "PLAN.md in this repository is the sole authoritative execution contract. "
            "Treat the ORIGINAL USER TASK only as background context. "
            "For creation, build, or scaffold tasks, an empty repository is a normal starting point. "
            "When the original task asks to create or build something, you must not return zero changes; "
            "Implement only what PLAN.md lists. "
            "If any instruction conflicts with PLAN.md, stop and return CHANGES_REQUESTED explaining the conflict. "
            "Make the requested file changes directly in this repository. "
            "If you cannot make the changes, return CHANGES_REQUESTED and explain why. "
            "Report changed files, tests, and remaining risks.\n\n"
            f"Task id: {task_id}\n\n"
            f"ORIGINAL USER TASK:\n{contract.get('original_task') or '(missing)'}\n\n"
            f"APPROVED CLAUDE PLAN:\n{contract.get('plan_text') or '(missing)'}\n\n"
            f"CODEX REVIEW / APPROVAL:\n{codex_review or '(missing)'}"
        )
        return self._with_skill_block(task_id, prompt)

    def _build_verification_prompt(self, contract: dict[str, Any]) -> str:
        return (
            "Verify the committed result against the frozen contract.\n\n"
            f"GOAL:\n{contract.get('original_task') or '(missing)'}\n\n"
            f"ACCEPTANCE:\n{contract.get('acceptance') or '(missing)'}"
        )

    def _original_task_block(self, task_id: str | None) -> str:
        if task_id is None:
            return ""
        original_task = _last_event_text(self.store.list_events(task_id), actor="human", event_type="plan")
        return f"ORIGINAL USER TASK:\n{original_task or '(missing)'}\n\n"

    def _original_task_text(self, task_id: str) -> str:
        return _first_event_text(self.store.list_events(task_id), actor="human", event_type="plan")

    def _redirected_task_text(self, task_id: str) -> str:
        redirects = [
            event["payload"].get("text", "")
            for event in self.store.list_events(task_id)
            if event["type"] == "redirect" and isinstance(event["payload"].get("text"), str)
        ]
        redirect_text = "\n\n".join(text for text in redirects if text)
        return (
            f"{self._original_task_text(task_id)}\n\n"
            "HUMAN REDIRECT (supersedes previous direction):\n"
            f"{redirect_text}"
        )

    def _write_plan_contract(
        self,
        task_id: str,
        worktree_path: str | Path,
        contract: dict[str, Any],
    ) -> None:
        plan_path = Path(worktree_path) / "PLAN.md"
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(_render_plan_contract(contract), encoding="utf-8")
        self._copy_reference_files(task_id, Path(worktree_path))
        self._append_event(
            task_id,
            actor="system",
            event_type="plan_contract",
            payload={
                "path": "PLAN.md",
                "allowed_paths": contract["allowed_paths"],
                "acceptance": contract["acceptance"],
            },
        )

    def _build_contract(self, task_id: str) -> dict[str, Any]:
        events = self.store.list_events(task_id)
        allowed_paths: list[str] = []
        acceptance = ""
        # Latest non-empty contract fields win; missing fields do not erase earlier usable contract data.
        for event in reversed(events):
            if event["actor"] != "claude":
                continue
            fields = event["payload"].get("fields", {})
            if not isinstance(fields, dict):
                continue
            if not allowed_paths:
                allowed_paths = _normalize_string_list(fields.get("allowed_paths"))
            if not acceptance and isinstance(fields.get("acceptance"), str):
                acceptance = fields["acceptance"]
            if allowed_paths and acceptance:
                break
        skills: list[str] = []
        for event in reversed(events):
            if event["actor"] != "system" or event["type"] != "skill_selection":
                continue
            selected = _normalize_string_list(event["payload"].get("selected_skills"))
            if selected:
                skills = selected
                break
        contract = {
            "version": sum(1 for event in events if event["type"] == "contract") + 1,
            "original_task": _first_event_text(events, actor="human", event_type="plan"),
            "plan_text": _last_event_text(events, actor="claude"),
            "allowed_paths": allowed_paths,
            "acceptance": acceptance,
            "references": self._plan_reference_lines(task_id),
            "skills": skills,
        }
        contract["hash"] = _contract_hash(contract)
        return contract

    def _bound_contract(self, task_id: str, contract_hash: Any) -> dict[str, Any] | None:
        if not isinstance(contract_hash, str) or not contract_hash:
            return None
        for event in reversed(self.store.list_events(task_id)):
            if event["type"] != "contract":
                continue
            contract = event["payload"]
            if contract.get("hash") == contract_hash and _contract_hash(contract) == contract_hash:
                return contract
        return None

    def _render_plan_contract_for_task(self, task_id: str) -> str:
        return _render_plan_contract(self._build_contract(task_id))

    def _scope_violations(self, contract: dict[str, Any], changed_paths: list[str]) -> tuple[list[str], str]:
        allowed_paths = contract["allowed_paths"]
        if not allowed_paths:
            violations = [path for path in changed_paths if not _is_contract_path(path)]
            return violations, "plan did not declare allowed_paths"
        violations = [
            path
            for path in changed_paths
            if not _matches_any(path, allowed_paths) and not _matches_any(path, SCOPE_EXCEPTION_GLOBS)
        ]
        return violations, "changed paths outside allowed_paths"

    def _record_skill_selection(self, task_id: str, claude_result: dict[str, Any]) -> None:
        if self.skill_catalog is None:
            return
        fields = claude_result.get("fields") if isinstance(claude_result, dict) else {}
        names = fields.get("skills") if isinstance(fields, dict) else []
        skill_names = [name for name in names if isinstance(name, str)] if isinstance(names, list) else []
        skills, dropped = self.skill_catalog.resolve(skill_names) if skill_names else ([], [])
        self._append_event(
            task_id,
            actor="system",
            event_type="skill_selection",
            payload={
                "selected_skills": [skill["name"] for skill in skills],
                "dropped_skills": dropped,
            },
        )
        if dropped:
            self._append_event(
                task_id,
                actor="system",
                event_type="warn",
                payload={"dropped_skills": dropped, "reason": "unresolved_or_over_limit_skills"},
            )

    def _with_skill_block(self, task_id: str, prompt: str) -> str:
        prompt = self._with_intervention_blocks(task_id, prompt)
        skills = self._selected_skill_docs(task_id)
        if not skills:
            return prompt
        skill_text = "\n\n".join(
            f"=== SKILL: {skill['name']} ===\n{skill['body']}" for skill in skills
        )
        return f"RELEVANT SKILLS - follow this guidance:\n\n{skill_text}\n\n{prompt}"

    def _selected_skill_docs(self, task_id: str) -> list[dict[str, str]]:
        if self.skill_catalog is None:
            return []
        for event in reversed(self.store.list_events(task_id)):
            if event["actor"] == "system" and event["type"] == "skill_selection":
                names = event["payload"].get("selected_skills", [])
                if not isinstance(names, list):
                    continue
                skill_names = [name for name in names if isinstance(name, str)]
                if not skill_names:
                    # Latest non-empty selection wins; empty selections do not erase earlier usable skills.
                    continue
                skills, _ = self.skill_catalog.resolve(skill_names)
                return skills
        return []

    def _with_intervention_blocks(self, task_id: str | None, prompt: str) -> str:
        if task_id is None:
            return prompt
        blocks = [block for block in (self._guidance_block(task_id), self._references_block(task_id)) if block]
        if not blocks:
            return prompt
        return f"{prompt}\n\n" + "\n\n".join(blocks)

    def _guidance_block(self, task_id: str) -> str:
        events = [
            event for event in self.store.list_events(task_id)
            if event["type"] in {"guidance", "inject"} and isinstance(event["payload"].get("text"), str)
        ][-5:]
        if not events:
            return ""
        lines = []
        for event in events:
            lines.append(f"- {_truncate(str(event['payload']['text']), GUIDANCE_ITEM_LIMIT)}")
        return _truncate_block("HUMAN GUIDANCE (follow these):\n" + "\n".join(lines), GUIDANCE_BLOCK_LIMIT)

    def _references_block(self, task_id: str) -> str:
        lines = self._reference_lines(task_id, agent_refs=False)
        if not lines:
            return ""
        return _truncate_block(
            "REFERENCES (provided by the human; fetch URLs if you are able):\n" + "\n".join(lines),
            REFERENCE_BLOCK_LIMIT,
        )

    def _reference_lines(self, task_id: str, *, agent_refs: bool) -> list[str]:
        lines = []
        for event in self.store.list_events(task_id):
            if event["type"] != "reference":
                continue
            payload = event["payload"]
            if payload.get("kind") == "text":
                lines.append(f"- {_truncate(str(payload.get('text', '')), REFERENCE_ITEM_LIMIT)}")
            elif payload.get("kind") == "file":
                file_name = str(payload.get("file_name", "reference"))
                display_name = f".agent-refs/{file_name}" if agent_refs else file_name
                if isinstance(payload.get("text_excerpt"), str):
                    caption = str(payload.get("caption") or "")
                    caption_text = f" caption: {caption}" if caption else ""
                    lines.append(
                        f"- file: {display_name} ({payload.get('mime_type')}, {payload.get('size')} bytes){caption_text}\n"
                        f"  excerpt: {_truncate(str(payload['text_excerpt']), REFERENCE_ITEM_LIMIT)}"
                    )
                else:
                    lines.append(
                        f"- file: {display_name} ({payload.get('mime_type')}, {payload.get('size')} bytes) "
                        "- 內容未內嵌,執行階段可於 .agent-refs/ 讀取"
                    )
        return lines

    def _plan_reference_lines(self, task_id: str) -> list[str]:
        return self._reference_lines(task_id, agent_refs=True)

    def _copy_reference_files(self, task_id: str, worktree_path: Path) -> None:
        refs_dir = worktree_path / ".agent-refs"
        for event in self.store.list_events(task_id):
            if event["type"] != "reference" or event["payload"].get("kind") != "file":
                continue
            source = Path(str(event["payload"].get("path", "")))
            if not source.exists():
                continue
            refs_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, refs_dir / str(event["payload"].get("file_name", source.name)))

    def _reference_count(self, task_id: str) -> int:
        return len([event for event in self.store.list_events(task_id) if event["type"] == "reference"])

    def _redirect_count(self, task_id: str) -> int:
        return len([event for event in self.store.list_events(task_id) if event["type"] == "redirect"])

    def _terminal_reason(self, task_id: str, status: str) -> str:
        event_type = "error" if status == "FAILED" else "scope_violation"
        for event in reversed(self.store.list_events(task_id)):
            if event["type"] != event_type:
                continue
            payload = event["payload"]
            reason = payload.get("message") if event_type == "error" else payload.get("reason")
            if isinstance(reason, str):
                return reason
        return ""

    def _reference_file_count(self, task_id: str) -> int:
        return len([
            event for event in self.store.list_events(task_id)
            if event["type"] == "reference" and event["payload"].get("kind") == "file"
        ])

    def _reference_storage_dir(self, task_id: str) -> Path:
        return Path(self.store.db_path).parent / "references" / task_id

    def _unique_reference_file_name(self, task_id: str, file_name: str) -> str:
        safe = _sanitize_reference_file_name(file_name)
        root = self._reference_storage_dir(task_id)
        candidate = safe
        stem = Path(safe).stem
        suffix = Path(safe).suffix
        index = 2
        while (root / candidate).exists():
            candidate = f"{stem}-{index}{suffix}"
            index += 1
        return candidate

    def _max_event_id(self, task_id: str, event_type: str) -> int:
        ids = [int(event["id"]) for event in self.store.list_events(task_id) if event["type"] == event_type]
        return max(ids) if ids else 0


def _last_event_text(events: list[dict[str, Any]], *, actor: str, event_type: str | None = None) -> str:
    for event in reversed(events):
        if event["actor"] != actor:
            continue
        if event_type is not None and event["type"] != event_type:
            continue
        text = event["payload"].get("text")
        if isinstance(text, str):
            return text
    return ""


def _first_event_text(events: list[dict[str, Any]], *, actor: str, event_type: str | None = None) -> str:
    for event in events:
        if event["actor"] != actor:
            continue
        if event_type is not None and event["type"] != event_type:
            continue
        text = event["payload"].get("text")
        if isinstance(text, str):
            return text
    return ""


def _contract_hash(contract: dict[str, Any]) -> str:
    content = {key: value for key, value in contract.items() if key not in {"version", "hash"}}
    canonical = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[truncated]"


def _truncate_block(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[truncated]"


def _sanitize_reference_file_name(file_name: str) -> str:
    name = Path(file_name or "reference").name
    kept = []
    for char in name:
        if char.isascii() and (char.isalnum() or char in "._-"):
            kept.append(char)
        elif "\u4e00" <= char <= "\u9fff":
            kept.append(char)
    safe = "".join(kept).replace("..", ".").strip(".")
    return safe or "reference"


def _text_excerpt_for_reference(file_name: str, mime_type: str, file_bytes: bytes) -> str | None:
    suffix = Path(file_name).suffix.lower()
    text_like = mime_type.startswith("text/") or suffix in {".md", ".txt", ".csv", ".json", ".yaml", ".toml"}
    try:
        text = file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        if not text_like:
            return None
        text = file_bytes.decode("utf-8", errors="replace")
    return _truncate(text, REFERENCE_ITEM_LIMIT)


def _latest_session_id(events: list[dict[str, Any]], *, actor: str) -> str | None:
    for event in reversed(events):
        if event["actor"] == actor and event.get("session_id"):
            return str(event["session_id"])
    return None


def _render_plan_contract(contract: dict[str, Any]) -> str:
    allowed_paths = contract["allowed_paths"] or []
    allowed_lines = "\n".join(f"- {path}" for path in allowed_paths) if allowed_paths else "- (not specified)"
    acceptance = contract["acceptance"] or "(not specified)"
    references = contract.get("references") or []
    reference_lines = "\n".join(references) if references else "- (none)"
    return "\n".join(
        [
            "# Execution Contract",
            f"contract: v{contract['version']} #{contract['hash']}",
            "",
            f"goal: {contract['original_task'] or '(missing)'}",
            "",
            "approved_plan:",
            contract["plan_text"] or "(missing)",
            "",
            "allowed_paths:",
            allowed_lines,
            "",
            "references:",
            reference_lines,
            "",
            f"acceptance: {acceptance}",
            "",
        ]
    )


def _is_contract_path(path: str) -> bool:
    return path == "PLAN.md" or path.startswith(".agent-refs/")


def _matches_any(path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    posix_path = PurePosixPath(path)
    return any(posix_path.full_match(pattern) for pattern in patterns)
