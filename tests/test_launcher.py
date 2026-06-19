import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = PROJECT_ROOT / "scripts" / "telegram-agent"


class LauncherTests(unittest.TestCase):
    def test_launches_platform_with_target_repo_through_direnv(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "target-repo"
            platform = tmp_path / "platform"
            home = tmp_path / "home"
            bin_dir = tmp_path / "bin"
            capture = tmp_path / "capture.txt"
            repo.mkdir()
            platform.mkdir()
            (home / "work" / "personal").mkdir(parents=True)
            (home / "work" / "personal" / ".envrc").write_text("export GH_CONFIG_DIR=$HOME/.config/gh-personal\n")
            bin_dir.mkdir()
            self._write_executable(bin_dir / "caffeinate", "#!/bin/sh\nexit 99\n")
            self._write_executable(
                bin_dir / "direnv",
                f"#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$@\" > {capture}\n",
            )
            env = {
                "HOME": str(home),
                "PATH": str(bin_dir),
                "TELEGRAM_AGENT_HOME": str(platform),
            }

            result = subprocess.run(["/bin/bash", str(LAUNCHER), str(repo)], env=env, capture_output=True, text=True)

            self.assertEqual(result.returncode, 0)
            lines = capture.read_text().splitlines()
            self.assertEqual(lines[0], str(platform))
            self.assertEqual(
                lines[1:],
                [
                    "exec",
                    str(home / "work" / "personal"),
                    "env",
                    f"TARGET_REPO_PATH={repo}",
                    "caffeinate",
                    "-dims",
                    "python3",
                    "-m",
                    "telegram_dual_agent",
                ],
            )

    def test_rejects_missing_target_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            platform = tmp_path / "platform"
            platform.mkdir()
            env = os.environ.copy()
            env["TELEGRAM_AGENT_HOME"] = str(platform)

            result = subprocess.run(
                ["/bin/bash", str(LAUNCHER), str(tmp_path / "missing")],
                env=env,
                capture_output=True,
                text=True,
            )

            self.assertEqual(result.returncode, 2)
            self.assertIn("target repo does not exist", result.stderr)

    def test_help_exits_successfully(self):
        result = subprocess.run(["/bin/bash", str(LAUNCHER), "--help"], capture_output=True, text=True)

        self.assertEqual(result.returncode, 0)
        self.assertIn("Usage: telegram-agent", result.stderr)

    def _write_executable(self, path: Path, text: str) -> None:
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
