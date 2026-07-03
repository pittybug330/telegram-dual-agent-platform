import tempfile
import unittest
from pathlib import Path

from telegram_dual_agent.skill_catalog import SkillCatalog


class SkillCatalogTests(unittest.TestCase):
    def test_list_for_prompt_parses_markdown_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = root / "skills-index.md"
            index.write_text(
                "\n".join(
                    [
                        "# Skills Index",
                        "",
                        "| skill | description | available in |",
                        "|---|---|---|",
                        "| careful | Safety guardrails for destructive commands. | both |",
                        "| review | Pre-landing PR review. | codex |",
                    ]
                ),
                encoding="utf-8",
            )

            catalog = SkillCatalog(index, root / "claude", root / "codex")

            self.assertEqual(
                catalog.list_for_prompt(),
                "- careful: Safety guardrails for destructive commands.\n- review: Pre-landing PR review.",
            )

    def test_list_for_prompt_returns_empty_when_index_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = SkillCatalog(root / "missing.md", root / "claude", root / "codex")

            self.assertEqual(catalog.list_for_prompt(), "")

    def test_resolve_reads_skill_md_from_either_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_skill = root / "claude" / "careful"
            codex_skill = root / "codex" / "review"
            claude_skill.mkdir(parents=True)
            codex_skill.mkdir(parents=True)
            (claude_skill / "SKILL.md").write_text("careful body", encoding="utf-8")
            (codex_skill / "SKILL.md").write_text("review body", encoding="utf-8")

            catalog = SkillCatalog(root / "index.md", root / "claude", root / "codex")

            resolved, dropped = catalog.resolve(["careful", "review"])

            self.assertEqual(resolved, [{"name": "careful", "body": "careful body"}, {"name": "review", "body": "review body"}])
            self.assertEqual(dropped, [])

    def test_resolve_drops_missing_and_over_limit_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "claude" / "careful"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("careful body", encoding="utf-8")
            catalog = SkillCatalog(root / "index.md", root / "claude", root / "codex", max_skills=1)

            resolved, dropped = catalog.resolve(["careful", "missing", "extra"])

            self.assertEqual([item["name"] for item in resolved], ["careful"])
            self.assertEqual(dropped, ["missing", "extra"])

    def test_resolve_rejects_dot_path_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = SkillCatalog(root / "index.md", root / "claude", root / "codex")

            resolved, dropped = catalog.resolve([".", ".."])

            self.assertEqual(resolved, [])
            self.assertEqual(dropped, [".", ".."])

    def test_resolve_truncates_skill_body_to_byte_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "claude" / "careful"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("abcdef", encoding="utf-8")
            catalog = SkillCatalog(root / "index.md", root / "claude", root / "codex", max_skill_bytes=3)

            resolved, dropped = catalog.resolve(["careful"])

            self.assertEqual(resolved, [{"name": "careful", "body": "abc"}])
            self.assertEqual(dropped, [])


if __name__ == "__main__":
    unittest.main()
