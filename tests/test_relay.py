"""Тесты автоматического provider interface и отсутствия ручного транспорта."""
import contextlib
import io
import sys
import unittest
from unittest.mock import patch

import main
import relay


class RelayTest(unittest.TestCase):
    def test_prompt_input_is_only_for_setup_or_confirmation(self):
        output = io.StringIO()
        with patch("builtins.input", return_value="y") as mocked, \
                contextlib.redirect_stdout(output):
            self.assertEqual(relay.prompt_input("Continue? "), "y")
        mocked.assert_called_once_with()
        self.assertEqual(output.getvalue(), "Continue? ")

    def test_provider_is_an_abstract_automatic_interface(self):
        with self.assertRaises(TypeError):
            relay.Provider()

    def test_manual_flag_is_rejected_instead_of_waiting_for_an_answer(self):
        with patch.object(sys, "argv", ["main.py", "--manual"]), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main.main()


if __name__ == "__main__":
    unittest.main()
