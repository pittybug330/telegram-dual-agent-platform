from __future__ import annotations

from pathlib import Path


class SkillCatalog:
    def __init__(
        self,
        index_path,
        claude_skills_dir,
        codex_skills_dir,
        *,
        max_skills: int = 3,
        max_skill_bytes: int = 6144,
    ):
        self.index_path = Path(index_path).expanduser()
        self.claude_skills_dir = Path(claude_skills_dir).expanduser()
        self.codex_skills_dir = Path(codex_skills_dir).expanduser()
        self.max_skills = max_skills
        self.max_skill_bytes = max_skill_bytes

    def list_for_prompt(self) -> str:
        if not self.index_path.exists():
            return ""
        lines = []
        for row in _read_markdown_table(self.index_path):
            name = row.get("skill", "").strip()
            description = row.get("description", "").strip()
            if name:
                lines.append(f"- {name}: {description}")
        return "\n".join(lines)

    def resolve(self, names: list[str]) -> tuple[list[dict[str, str]], list[str]]:
        resolved: list[dict[str, str]] = []
        dropped: list[str] = []
        for index, name in enumerate(names):
            if index >= self.max_skills:
                dropped.append(name)
                continue
            skill_path = self._skill_path(name)
            if skill_path is None:
                dropped.append(name)
                continue
            resolved.append({"name": name, "body": _read_limited_text(skill_path, self.max_skill_bytes)})
        return resolved, dropped

    def _skill_path(self, name: str) -> Path | None:
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            return None
        for root in [self.claude_skills_dir, self.codex_skills_dir]:
            path = root / name / "SKILL.md"
            if path.exists():
                return path
        return None


def _read_markdown_table(path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    headers: list[str] | None = None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells:
            continue
        if all(set(cell) <= {"-", ":"} for cell in cells):
            continue
        if headers is None:
            headers = [cell.lower() for cell in cells]
            continue
        rows.append({headers[index]: value for index, value in enumerate(cells) if index < len(headers)})
    return rows


def _read_limited_text(path: Path, max_bytes: int) -> str:
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")
