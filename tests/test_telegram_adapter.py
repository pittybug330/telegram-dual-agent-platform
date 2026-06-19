import unittest

from telegram_dual_agent.telegram_adapter import TelegramAdapter


class FakeTelegramTransport:
    def __init__(self):
        self.sent = []

    def send_message(self, *, token, chat_id, text, reply_markup=None):
        self.sent.append((token, chat_id, text, reply_markup))


class TelegramAdapterTests(unittest.TestCase):
    def test_agent_messages_use_distinct_bot_tokens(self):
        transport = FakeTelegramTransport()
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )

        adapter.post_agent_message("claude", "Plan")
        adapter.post_agent_message("codex", "Review")

        self.assertEqual(transport.sent[0][0], "claude-token")
        self.assertEqual(transport.sent[1][0], "codex-token")

    def test_non_whitelisted_updates_are_ignored(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        command = adapter.parse_update({"message": {"from": {"id": 7}, "text": "/task nope"}})

        self.assertIsNone(command)

    def test_parses_task_inject_and_callback_commands_for_owner(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/task build this"}})
        inject = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/inject add tests"}})
        callback = adapter.parse_update(
            {
                "callback_query": {
                    "from": {"id": 42},
                    "data": "approve:task-1:nonce-1",
                }
            }
        )

        self.assertEqual((task.name, task.arg), ("task", "build this"))
        self.assertEqual((inject.name, inject.arg), ("inject", "add tests"))
        self.assertEqual(callback.name, "approve")
        self.assertEqual(callback.task_id, "task-1")
        self.assertEqual(callback.nonce, "nonce-1")

    def test_parses_addressed_group_commands_without_bot_suffix(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/task@YourClaudeBot build X"}})
        bare_task = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/task build X"}})

        self.assertEqual((task.name, task.arg), ("task", "build X"))
        self.assertEqual((bare_task.name, bare_task.arg), ("task", "build X"))


if __name__ == "__main__":
    unittest.main()
