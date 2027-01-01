"""Тесты буферного транспорта (включая отсутствие pyperclip/X-сервера)."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import relay


class FakeClipboard:
    def __init__(self, text=""):
        self.text = text
        self.copies = []

    def copy(self, text):
        self.copies.append(text)
        self.text = text

    def paste(self):
        return self.text


class RelayTest(unittest.TestCase):
    def test_quit_and_invalid_answer(self):
        clip = FakeClipboard("ПРОМПТ")
        with patch("relay._clipboard", return_value=clip), \
             patch("relay.prompt_input", side_effect=["", "q"]), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(relay.Quit):
                relay.ClipboardRelay().ask("critic", "ПРОМПТ")

    def test_x_returns_none(self):
        clip = FakeClipboard("ПРОМПТ")
        with patch("relay._clipboard", return_value=clip), \
             patch("relay.prompt_input", return_value="x"), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(relay.ClipboardRelay().ask("coder", "ПРОМПТ"))

    def test_recopy_and_file_answer(self):
        clip = FakeClipboard("ПРОМПТ")
        with tempfile.TemporaryDirectory() as tmp:
            ans = Path(tmp) / "answer.md"
            ans.write_text("APPROVED\n", encoding="utf-8")
            with patch("relay._clipboard", return_value=clip), \
                 patch("relay.prompt_input", side_effect=["c", "f", str(ans)]), \
                 contextlib.redirect_stdout(io.StringIO()):
                text = relay.ClipboardRelay().ask("critic", "ПРОМПТ")
            self.assertEqual(text, "APPROVED")
            self.assertEqual(clip.copies, ["ПРОМПТ", "ПРОМПТ"])

    def test_paste_answer(self):
        clip = FakeClipboard()
        def paste():
            clip.text = "P1 | app.py | fix"
            return clip.text
        clip.paste = paste
        with patch("relay._clipboard", return_value=clip), \
             patch("relay.prompt_input", return_value=""), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(relay.ClipboardRelay().ask("critic", "ПРОМПТ"),
                             "P1 | app.py | fix")

    def test_missing_pyperclip_does_not_crash(self):
        with patch("relay._clipboard", return_value=None), \
             patch("relay.prompt_input", side_effect=["", "x"]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(relay.ClipboardRelay().ask("coder", "ПРОМПТ"))
        self.assertIn("pyperclip не установлен", out.getvalue())

    def test_clipboard_exception_is_caught(self):
        class Broken:
            def copy(self, text):
                raise RuntimeError("no clipboard")
            def paste(self):
                raise RuntimeError("no clipboard")
        with patch("relay._clipboard", return_value=Broken()), \
             patch("relay.prompt_input", side_effect=["", "x"]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(relay.ClipboardRelay().ask("coder", "ПРОМПТ"))
        self.assertIn("Не удалось записать в буфер", out.getvalue())
        self.assertIn("Не удалось прочитать буфер", out.getvalue())


if __name__ == "__main__":
    unittest.main()
