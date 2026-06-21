import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ALIGN_SKILLS = PROJECT_ROOT / "scripts" / "align-skills"


class AlignSkillsScriptTests(unittest.TestCase):
    def test_dry_run_prints_plan_without_copying_or_writing_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, claude, codex, output = self._fixture(tmp)
            self._write_skill(claude / "careful", "Careful skill.", extra_file=True)

            result = subprocess.run(["/bin/bash", str(ALIGN_SKILLS), "--dry-run"], env=env, capture_output=True, text=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("copied claude->codex careful", result.stdout)
            self.assertIn("missing-source claude->codex guard", result.stdout)
            self.assertFalse((codex / "careful").exists())
            self.assertFalse((output / "skills-index.md").exists())
            self.assertFalse((output / "SKILLS-ALIGNMENT-REPORT.md").exists())

    def test_aligns_skills_idempotently_and_preserves_existing_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, claude, codex, output = self._fixture(tmp)
            self._write_skill(claude / "careful", "Careful skill.", body="Use TodoWrite for tracking.\n", extra_file=True)
            self._write_skill(codex / "careful", "Local careful override.")
            self._write_skill(codex / "agent-development", "Agent development skill.")

            first = subprocess.run(["/bin/bash", str(ALIGN_SKILLS)], env=env, capture_output=True, text=True)
            second = subprocess.run(["/bin/bash", str(ALIGN_SKILLS)], env=env, capture_output=True, text=True)

            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("skipped(exists) claude->codex careful", first.stdout)
            self.assertIn("copied codex->claude agent-development", first.stdout)
            self.assertIn("skipped(exists) codex->claude agent-development", second.stdout)
            self.assertEqual((codex / "careful" / "SKILL.md").read_text(), self._skill_text("Local careful override."))
            self.assertTrue((claude / "agent-development" / "SKILL.md").exists())
            self.assertIn("| agent-development | Agent development skill. | both |", (output / "skills-index.md").read_text())
            report = (output / "SKILLS-ALIGNMENT-REPORT.md").read_text()
            self.assertIn("skipped(exists) | claude->codex | careful", report)
            self.assertIn("skipped(exists) | codex->claude | agent-development", report)

    def test_force_overwrites_existing_target_and_reports_platform_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, claude, codex, output = self._fixture(tmp)
            self._write_skill(claude / "careful", "Careful skill.", body="Use TodoWrite and /careful.\n")
            self._write_skill(codex / "careful", "Old target.")

            result = subprocess.run(["/bin/bash", str(ALIGN_SKILLS), "--force"], env=env, capture_output=True, text=True)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("copied claude->codex careful", result.stdout)
            self.assertEqual((codex / "careful" / "SKILL.md").read_text(), self._skill_text("Careful skill.", "Use TodoWrite and /careful.\n"))
            report = (output / "SKILLS-ALIGNMENT-REPORT.md").read_text()
            self.assertIn("careful", report)
            self.assertIn("platform-specific references", report)

    def _fixture(self, tmp):
        root = Path(tmp)
        claude = root / "claude-skills"
        codex = root / "codex-skills"
        output = root / "output"
        claude.mkdir()
        codex.mkdir()
        output.mkdir()
        env = os.environ.copy()
        env.update(
            {
                "CLAUDE_SKILLS_DIR": str(claude),
                "CODEX_SKILLS_DIR": str(codex),
                "ALIGN_OUTPUT_DIR": str(output),
            }
        )
        return env, claude, codex, output

    def _write_skill(self, path, description, body="", extra_file=False):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(self._skill_text(description, body))
        if extra_file:
            references = path / "references"
            references.mkdir()
            (references / "note.md").write_text("asset\n")

    def _skill_text(self, description, body=""):
        return f"---\ndescription: {description}\n---\n{body}"


if __name__ == "__main__":
    unittest.main()
