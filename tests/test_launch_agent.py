import plistlib
import unittest

from telegram_dual_agent.launch_agent import LaunchAgentConfig, build_launch_agent_plist


class LaunchAgentTests(unittest.TestCase):
    def test_build_launch_agent_plist_runs_launcher_for_target_repo(self):
        config = LaunchAgentConfig(
            label="com.example.telegram-agent",
            launcher_path="/Users/test/work/.bin/telegram-agent",
            target_repo_path="/Users/test/work/personal/test-repo",
            platform_path="/Users/test/work/personal/telegram-dual-agent-platform",
            env_dir="/Users/test/work/personal",
            stdout_path="/Users/test/work/personal/telegram-dual-agent-platform/logs/out.log",
            stderr_path="/Users/test/work/personal/telegram-dual-agent-platform/logs/err.log",
        )

        plist = plistlib.loads(build_launch_agent_plist(config))

        self.assertEqual(plist["Label"], "com.example.telegram-agent")
        self.assertEqual(
            plist["ProgramArguments"],
            [
                "/Users/test/work/.bin/telegram-agent",
                "/Users/test/work/personal/test-repo",
            ],
        )
        self.assertEqual(plist["WorkingDirectory"], "/Users/test/work/personal/telegram-dual-agent-platform")
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(plist["KeepAlive"])
        self.assertEqual(plist["ThrottleInterval"], 10)
        self.assertEqual(plist["StandardOutPath"], "/Users/test/work/personal/telegram-dual-agent-platform/logs/out.log")
        self.assertEqual(plist["StandardErrorPath"], "/Users/test/work/personal/telegram-dual-agent-platform/logs/err.log")
        self.assertEqual(plist["EnvironmentVariables"]["TELEGRAM_AGENT_HOME"], "/Users/test/work/personal/telegram-dual-agent-platform")
        self.assertEqual(plist["EnvironmentVariables"]["TELEGRAM_AGENT_ENV_DIR"], "/Users/test/work/personal")
        self.assertIn("/usr/local/bin", plist["EnvironmentVariables"]["PATH"])


if __name__ == "__main__":
    unittest.main()
