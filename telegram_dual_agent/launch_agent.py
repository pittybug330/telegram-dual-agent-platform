from __future__ import annotations

import argparse
import plistlib


DEFAULT_LABEL = "com.joshua.telegram-dual-agent"
DEFAULT_PATH = "/usr/local/bin:/opt/homebrew/bin:/Users/joshua/work/.bin:/usr/bin:/bin:/usr/sbin:/sbin"


def build_launch_agent_plist(
    *,
    label: str,
    launcher_path: str,
    target_repo_path: str,
    platform_path: str,
    env_dir: str,
    stdout_path: str,
    stderr_path: str,
    path: str = DEFAULT_PATH,
) -> bytes:
    payload = {
        "Label": label,
        "ProgramArguments": [
            launcher_path,
            target_repo_path,
        ],
        "WorkingDirectory": platform_path,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": stdout_path,
        "StandardErrorPath": stderr_path,
        "EnvironmentVariables": {
            "PATH": path,
            "TELEGRAM_AGENT_HOME": platform_path,
            "TELEGRAM_AGENT_ENV_DIR": env_dir,
            "PYTHONUNBUFFERED": "1",
        },
    }
    return plistlib.dumps(payload, sort_keys=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Render a macOS LaunchAgent plist for telegram-agent.")
    parser.add_argument("--label", default=DEFAULT_LABEL)
    parser.add_argument("--launcher", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--env-dir", required=True)
    parser.add_argument("--stdout", required=True)
    parser.add_argument("--stderr", required=True)
    args = parser.parse_args()

    print(build_launch_agent_plist(
        label=args.label,
        launcher_path=args.launcher,
        target_repo_path=args.repo,
        platform_path=args.platform,
        env_dir=args.env_dir,
        stdout_path=args.stdout,
        stderr_path=args.stderr,
    ).decode(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
