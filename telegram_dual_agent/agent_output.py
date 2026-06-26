from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any


CLAUDE_STATUSES = {"PROPOSING", "REVISED", "AGREED"}
CODEX_VERDICTS = {"APPROVE", "CHANGES_REQUESTED", "REJECT"}


@dataclass(frozen=True)
class AgentOutput:
    fields: dict[str, Any]
    text: str
    session_id: str | None = None


def parse_claude_output(output: str) -> AgentOutput:
    parsed = _parse_agent_output(
        output,
        field_name="status",
        allowed=CLAUDE_STATUSES,
        sentinel_pattern=r"^STATUS:\s*([A-Z_]+)\s*$",
        extra_top_level_fields={"skills", "allowed_paths", "acceptance"},
    )
    fields = dict(parsed.fields)
    fields["skills"] = _normalize_skills(fields.get("skills"))
    fields["allowed_paths"] = _normalize_string_list(fields.get("allowed_paths"))
    fields["acceptance"] = fields.get("acceptance") if isinstance(fields.get("acceptance"), str) else ""
    return AgentOutput(fields=fields, text=parsed.text, session_id=parsed.session_id)


def parse_codex_output(output: str) -> AgentOutput:
    return _parse_agent_output(
        output,
        field_name="verdict",
        allowed=CODEX_VERDICTS,
        sentinel_pattern=r"^VERDICT:\s*([A-Z_]+)\s*$",
    )


def _parse_agent_output(
    output: str,
    *,
    field_name: str,
    allowed: set[str],
    sentinel_pattern: str,
    extra_top_level_fields: set[str] | None = None,
) -> AgentOutput:
    stripped = output.strip()
    try:
        raw = json.loads(stripped)
    except json.JSONDecodeError:
        raw = _last_jsonl_result(stripped, field_name)

    if isinstance(raw, dict):
        structured = raw.get("structured_output")
        fields = dict(raw.get("fields") or {})
        if isinstance(structured, dict):
            fields.update({key: value for key, value in structured.items() if key != "text"})
        if field_name in raw:
            fields[field_name] = raw[field_name]
        for key in extra_top_level_fields or set():
            if key in raw:
                fields[key] = raw[key]
        if field_name in fields:
            _validate_value(field_name, str(fields[field_name]), allowed)
        text = str(
            raw.get("text")
            or (structured.get("text") if isinstance(structured, dict) else None)
            or raw.get("result")
            or stripped
        )
        session_id = raw.get("session_id")
        return AgentOutput(fields=fields, text=text, session_id=str(session_id) if session_id else None)

    match = re.search(sentinel_pattern, output, flags=re.MULTILINE)
    if not match:
        return AgentOutput(fields={}, text=output)

    value = match.group(1)
    _validate_value(field_name, value, allowed)
    return AgentOutput(fields={field_name: value}, text=output)


def _normalize_skills(value: Any) -> list[str]:
    return _normalize_string_list(value)


def _normalize_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _validate_value(field_name: str, value: str, allowed: set[str]) -> None:
    if value not in allowed:
        allowed_values = ", ".join(sorted(allowed))
        raise ValueError(f"Invalid {field_name} {value!r}; expected one of: {allowed_values}")


def _last_jsonl_result(output: str, field_name: str) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        nested = _nested_agent_message_payload(event)
        if nested is not None:
            best = nested
            continue
        if field_name in event or field_name in event.get("fields", {}):
            best = event
        elif event.get("type") in {"result", "final", "agent_message"} and ("text" in event or "result" in event):
            best = event
    return best


def _nested_agent_message_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "agent_message":
        return None
    text = item.get("text")
    if not isinstance(text, str):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}
    return payload if isinstance(payload, dict) else {"text": text}
