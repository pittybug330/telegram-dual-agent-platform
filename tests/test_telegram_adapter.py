import unittest

from telegram_dual_agent.telegram_adapter import TelegramAdapter, TelegramHttpTransport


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

    def test_outbound_messages_and_approval_requests_redact_secrets(self):
        transport = FakeTelegramTransport()
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=transport,
        )

        adapter.post_system_message("token=123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcd")
        adapter.post_approval_request("task-1", "nonce", "Authorization: Bearer secret-token")

        sent_text = "\n".join(message[2] for message in transport.sent)
        self.assertIn("[REDACTED]", sent_text)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZabcd", sent_text)
        self.assertNotIn("secret-token", sent_text)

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

    def test_owner_message_from_unconfigured_group_is_ignored_but_private_chat_is_allowed(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=-100,
            transport=FakeTelegramTransport(),
        )

        wrong_group = adapter.parse_update(
            {"message": {"from": {"id": 42}, "chat": {"id": -200, "type": "supergroup"}, "text": "/task nope"}}
        )
        private = adapter.parse_update(
            {"message": {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "text": "/status"}}
        )

        self.assertIsNone(wrong_group)
        self.assertEqual(private.name, "status")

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

    def test_parses_ref_revise_and_document_uploads_for_owner(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        ref = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/ref https://example.test/spec"}})
        revise = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/revise go another way"}})
        document = adapter.parse_update(
            {
                "message": {
                    "from": {"id": 42},
                    "caption": "read this",
                    "document": {
                        "file_id": "file-1",
                        "file_name": "../需求.txt",
                        "file_size": 12,
                        "mime_type": "text/plain",
                    },
                }
            }
        )

        self.assertEqual((ref.name, ref.arg), ("ref", "https://example.test/spec"))
        self.assertEqual((revise.name, revise.arg), ("revise", "go another way"))
        self.assertEqual(document.name, "ref_file")
        self.assertEqual(document.arg, "read this")
        self.assertEqual(document.file_id, "file-1")
        self.assertEqual(document.file_name, "../需求.txt")
        self.assertEqual(document.file_size, 12)
        self.assertEqual(document.mime_type, "text/plain")

    def test_photo_message_is_rejected_with_instruction(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        photo = adapter.parse_update({"message": {"from": {"id": 42}, "photo": [{"file_id": "p1"}]}})

        self.assertEqual(photo.name, "unsupported_photo")
        self.assertIn("檔案(document)", photo.arg)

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

    def test_parses_addressed_task_with_newline_separated_argument(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update(
            {"message": {"from": {"id": 42}, "text": "/task@ClaudePlannerBot\n幫我建立一個網站"}}
        )

        self.assertEqual((task.name, task.arg), ("task", "幫我建立一個網站"))

    def test_parses_addressed_task_preserving_multiline_argument(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update(
            {
                "message": {
                    "from": {"id": 42},
                    "text": "/task@ClaudePlannerBot 第一行\n第二行\n第三行",
                }
            }
        )

        self.assertEqual(task.arg, "第一行\n第二行\n第三行")

    def test_parses_addressed_task_with_space_separated_argument(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update(
            {"message": {"from": {"id": 42}, "text": "/task@ClaudePlannerBot 幫我建立一個網站"}}
        )

        self.assertEqual((task.name, task.arg), ("task", "幫我建立一個網站"))

    def test_parses_command_without_argument(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        status = adapter.parse_update({"message": {"from": {"id": 42}, "text": "/status"}})

        self.assertEqual((status.name, status.arg), ("status", ""))

    def test_parses_addressed_task_with_tab_separated_argument(self):
        adapter = TelegramAdapter(
            claude_token="claude-token",
            codex_token="codex-token",
            owner_user_id=42,
            chat_id=100,
            transport=FakeTelegramTransport(),
        )

        task = adapter.parse_update(
            {"message": {"from": {"id": 42}, "text": "/task@ClaudePlannerBot\t幫我做事"}}
        )

        self.assertEqual((task.name, task.arg), ("task", "幫我做事"))

    def test_http_transport_get_file_uses_get_file_then_download_without_leaking_token_in_errors(self):
        transport = TelegramHttpTransport()
        opened = []

        def fake_urlopen(url, timeout=30):
            opened.append(url)
            if "getFile" in url:
                return type("Response", (), {"read": lambda self: b'{"ok": true, "result": {"file_path": "docs/a.txt"}}'})()
            return type("Response", (), {"read": lambda self: b"hello"})()

        original = __import__("urllib.request").request.urlopen
        try:
            __import__("urllib.request").request.urlopen = fake_urlopen
            content = transport.get_file(token="123456:SECRET_TOKEN_VALUE", file_id="file-1")
        finally:
            __import__("urllib.request").request.urlopen = original

        self.assertEqual(content, b"hello")
        self.assertIn("getFile", opened[0])
        self.assertIn("/file/bot123456:SECRET_TOKEN_VALUE/docs/a.txt", opened[1])


if __name__ == "__main__":
    unittest.main()
