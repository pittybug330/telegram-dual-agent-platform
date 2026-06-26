import unittest

from telegram_dual_agent.agent_output import parse_claude_output, parse_codex_output


class AgentOutputTests(unittest.TestCase):
    def test_claude_prefers_json_status_over_text_sentinel(self):
        output = '{"status":"AGREED","text":"Older text says STATUS: REVISED","session_id":"claude-1"}'

        parsed = parse_claude_output(output)

        self.assertEqual(parsed.fields["status"], "AGREED")
        self.assertEqual(parsed.text, "Older text says STATUS: REVISED")
        self.assertEqual(parsed.session_id, "claude-1")

    def test_claude_parses_structured_output_from_cli_result_wrapper(self):
        output = (
            '{"type":"result","result":"","session_id":"claude-1",'
            '"structured_output":{"status":"PROPOSING","text":"Plan text\\nSTATUS: PROPOSING","skills":["careful"]}}'
        )

        parsed = parse_claude_output(output)

        self.assertEqual(parsed.fields["status"], "PROPOSING")
        self.assertEqual(parsed.fields["skills"], ["careful"])
        self.assertEqual(parsed.text, "Plan text\nSTATUS: PROPOSING")
        self.assertEqual(parsed.session_id, "claude-1")

    def test_claude_parses_top_level_skills_into_fields(self):
        output = '{"status":"PROPOSING","skills":["review"],"text":"Plan","session_id":"claude-1"}'

        parsed = parse_claude_output(output)

        self.assertEqual(parsed.fields["status"], "PROPOSING")
        self.assertEqual(parsed.fields["skills"], ["review"])

    def test_claude_parses_plan_contract_fields(self):
        output = (
            '{"status":"PROPOSING","allowed_paths":["nicoletravel/**"],'
            '"acceptance":"Next.js app exists","text":"Plan","session_id":"claude-1"}'
        )

        parsed = parse_claude_output(output)

        self.assertEqual(parsed.fields["allowed_paths"], ["nicoletravel/**"])
        self.assertEqual(parsed.fields["acceptance"], "Next.js app exists")

    def test_claude_defaults_missing_skills_to_empty_list(self):
        output = '{"status":"AGREED","text":"Done","session_id":"claude-1"}'

        parsed = parse_claude_output(output)

        self.assertEqual(parsed.fields["skills"], [])

    def test_codex_parses_structured_output_from_cli_result_wrapper(self):
        output = (
            '{"type":"result","result":"","session_id":"codex-1",'
            '"structured_output":{"verdict":"APPROVE","text":"Looks safe\\nVERDICT: APPROVE"}}'
        )

        parsed = parse_codex_output(output)

        self.assertEqual(parsed.fields["verdict"], "APPROVE")
        self.assertEqual(parsed.text, "Looks safe\nVERDICT: APPROVE")
        self.assertEqual(parsed.session_id, "codex-1")

    def test_codex_falls_back_to_verdict_sentinel_when_json_is_missing(self):
        output = "I found two issues.\nVERDICT: CHANGES_REQUESTED"

        parsed = parse_codex_output(output)

        self.assertEqual(parsed.fields["verdict"], "CHANGES_REQUESTED")
        self.assertIn("two issues", parsed.text)

    def test_codex_parses_jsonl_event_stream_result(self):
        output = "\n".join(
            [
                '{"type":"start"}',
                '{"type":"message","text":"working"}',
                '{"type":"result","verdict":"APPROVE","text":"Ready","session_id":"codex-1"}',
            ]
        )

        parsed = parse_codex_output(output)

        self.assertEqual(parsed.fields["verdict"], "APPROVE")
        self.assertEqual(parsed.text, "Ready")
        self.assertEqual(parsed.session_id, "codex-1")

    def test_codex_parses_jsonl_agent_message_with_schema_json_text(self):
        output = "\n".join(
            [
                '{"type":"thread.started","thread_id":"thread-1"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"{\\"verdict\\":\\"APPROVE\\",\\"text\\":\\"OK\\",\\"session_id\\":null}"}}',
                '{"type":"turn.completed"}',
            ]
        )

        parsed = parse_codex_output(output)

        self.assertEqual(parsed.fields["verdict"], "APPROVE")
        self.assertEqual(parsed.text, "OK")
        self.assertIsNone(parsed.session_id)

    def test_invalid_sentinel_values_are_rejected(self):
        with self.assertRaises(ValueError):
            parse_codex_output("Looks good.\nVERDICT: MAYBE")


if __name__ == "__main__":
    unittest.main()
