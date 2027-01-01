"""Тесты разбора ответов LLM."""
import unittest

import prompts
from tests.helpers import file_block


class ParseTasksTest(unittest.TestCase):
    def test_approved(self):
        self.assertEqual(prompts.parse_tasks("APPROVED"), [])
        self.assertEqual(prompts.parse_tasks("```\nAPPROVED\n```"), [])

    def test_tasks(self):
        ans = ("```\n"
               "P0 | core/a.py, core/b.py | утечка памяти -> закрывать соединение\n"
               "- P1 | app.py | опечатка -> исправить\n"
               "```")
        tasks = prompts.parse_tasks(ans)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["prio"], "P0")
        self.assertEqual(tasks[0]["files"], ["core/a.py", "core/b.py"])
        self.assertIn("утечка памяти", tasks[0]["text"])
        self.assertEqual(tasks[1]["prio"], "P1")
        self.assertEqual(tasks[1]["files"], ["app.py"])

    def test_garbage(self):
        self.assertIsNone(prompts.parse_tasks("не понял задачу"))


class ParseVerdictTest(unittest.TestCase):
    def test_approved(self):
        self.assertEqual(prompts.parse_verdict("**APPROVED**"), "APPROVED")

    def test_rejection(self):
        v = prompts.parse_verdict("P1 | app.py | не закрыт файл")
        self.assertIn("P1 app.py", v)
        self.assertIn("не закрыт файл", v)
        self.assertIsNone(prompts.parse_verdict("не то"))


class ParseCoderTest(unittest.TestCase):
    def test_file_block(self):
        block = file_block('app.py', 'x = 2\n')
        ans = f"~~~~\n{block}\n~~~~"
        r = prompts.parse_coder(ans)
        self.assertEqual(r["files"], {"app.py": "x = 2\n"})
        self.assertEqual(r["diff"], "")
        self.assertEqual(r["delete"], [])
        self.assertEqual(r["need"], [])

    def test_diff_and_delete(self):
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        block = file_block("app.py", "x = 2\n")
        ans = (block + "\n"
               "=== DIFF ===\n" + diff + "\n=== END DIFF ===\n"
               "=== DELETE: old.py ===")
        r = prompts.parse_coder(ans)
        self.assertEqual(r["files"], {"app.py": "x = 2\n"})
        self.assertIn("+x = 2", r["diff"])
        self.assertEqual(r["delete"], ["old.py"])

    def test_empty_file_block(self):
        answer = "=== FILE: empty.txt ===\n=== END FILE ==="
        self.assertEqual(prompts.parse_coder(answer)["files"], {"empty.txt": ""})

    def test_need(self):
        self.assertEqual(prompts.parse_coder("NEED: app.py, ./lib/helper.py")["need"],
                         ["app.py", "lib/helper.py"])

    def test_truncated_and_garbage(self):
        self.assertIsNone(prompts.parse_coder("=== FILE: app.py ===\nx = 1\n"))  # нет END FILE
        self.assertIsNone(prompts.parse_coder("просто текст"))

    def test_unfence_markdown(self):
        # markdown-файл с внутренними ``` не должен обрезаться
        body = "```python\nx = 1\n```\n"
        self.assertEqual(prompts._unfence(body, is_markdown=True), body)
        self.assertEqual(prompts._unfence("~~~python\nx = 1\n~~~\n", is_markdown=True), "x = 1\n")

    def test_path_normalization(self):
        self.assertEqual(prompts._path(" `./src\\a.py` "), "src/a.py")


if __name__ == "__main__":
    unittest.main()
