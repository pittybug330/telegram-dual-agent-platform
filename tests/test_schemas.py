import json
import unittest
from pathlib import Path


SCHEMA_DIR = Path(__file__).resolve().parents[1] / "telegram_dual_agent" / "schemas"


class SchemaTests(unittest.TestCase):
    def test_agent_output_schemas_disallow_additional_properties(self):
        for name in ["claude_turn.schema.json", "codex_turn.schema.json"]:
            with self.subTest(schema=name):
                schema = json.loads((SCHEMA_DIR / name).read_text())
                self.assertIs(schema.get("additionalProperties"), False)

    def test_agent_output_schemas_require_every_declared_property(self):
        for name in ["claude_turn.schema.json", "codex_turn.schema.json"]:
            with self.subTest(schema=name):
                schema = json.loads((SCHEMA_DIR / name).read_text())
                expected_required = set(schema["properties"])
                if name == "claude_turn.schema.json":
                    expected_required.remove("skills")
                    expected_required.remove("allowed_paths")
                    expected_required.remove("acceptance")
                self.assertEqual(set(schema["required"]), expected_required)
                self.assertEqual(schema["properties"]["session_id"]["type"], ["string", "null"])

    def test_claude_schema_allows_optional_skills_array(self):
        schema = json.loads((SCHEMA_DIR / "claude_turn.schema.json").read_text())

        self.assertEqual(schema["properties"]["skills"], {"type": "array", "items": {"type": "string"}})
        self.assertNotIn("skills", schema["required"])

    def test_claude_schema_allows_optional_plan_contract_fields(self):
        schema = json.loads((SCHEMA_DIR / "claude_turn.schema.json").read_text())

        self.assertEqual(schema["properties"]["allowed_paths"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(schema["properties"]["acceptance"], {"type": "string"})
        self.assertNotIn("allowed_paths", schema["required"])
        self.assertNotIn("acceptance", schema["required"])


if __name__ == "__main__":
    unittest.main()
