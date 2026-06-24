def assert_language_instruction(testcase, prompt: str) -> None:
    testcase.assertIn("Traditional Chinese", prompt)
    testcase.assertIn("正體中文", prompt)
    testcase.assertIn("STATUS:/VERDICT:", prompt)
    testcase.assertIn("JSON field keys", prompt)
    testcase.assertIn("skill names", prompt)
