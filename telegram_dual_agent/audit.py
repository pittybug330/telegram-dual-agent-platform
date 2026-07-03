from __future__ import annotations

from pathlib import Path

from .reporting import redact_secrets


class TranscriptWriter:
    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def append_event(self, task_id: str, event: dict) -> Path:
        path = self.directory / f"discussion-{task_id}.md"
        payload = event.get("payload", {})
        fields = payload.get("fields", {})
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"## {event.get('ts', '')} {event.get('actor')} {event.get('type')}\n\n")
            if event.get("session_id"):
                handle.write(f"session: `{event['session_id']}`\n\n")
            if fields:
                handle.write("fields:\n")
                for key, value in sorted(fields.items()):
                    handle.write(f"- {key}: {redact_secrets(str(value))}\n")
                handle.write("\n")
            text = payload.get("text")
            if text:
                handle.write(redact_secrets(str(text).rstrip()) + "\n\n")
        return path
