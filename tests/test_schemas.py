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
                self.assertEqual(set(schema["required"]), set(schema["properties"]))
                self.assertEqual(schema["properties"]["session_id"]["type"], ["string", "null"])


if __name__ == "__main__":
    unittest.main()
