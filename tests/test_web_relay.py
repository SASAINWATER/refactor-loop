"""Тесты браузерного транспорта Firefox и неинтерактивного цикла."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import git_ops
import main
import relay
import web_relay
from tests.helpers import file_block


class FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self):
        return int(self.page.is_visible(self.selector))

    def is_visible(self):
        return self.page.is_visible(self.selector)

    def wait_for(self, state, timeout):
        if not self.page.is_visible(self.selector):
            raise TimeoutError("not visible")

    def fill(self, text):
        self.page.fills.append((self.selector, text))

    def click(self):
        self.page.clicked = True
        self.page.send()

    def press(self, key):
        self.page.pressed = key
        self.page.send()

    def all_inner_texts(self):
        if self.selector == self.page.response_selector:
            return list(self.page.response_texts)
        return []


class FakePage:
    def __init__(self):
        self.prompt_selector = web_relay.DEFAULT_PROMPT_SELECTOR
        self.send_selector = web_relay.DEFAULT_SEND_SELECTOR
        self.response_selector = web_relay.DEFAULT_RESPONSE_SELECTOR
        self.prompt_visible = True
        self.send_visible = True
        self.response_texts = ["old response"]
        self.urls = []
        self.fills = []
        self.clicked = False
        self.pressed = None
        self.on_wait = None

    def locator(self, selector):
        return FakeLocator(self, selector)

    def is_visible(self, selector):
        if selector == self.prompt_selector:
            return self.prompt_visible
        if selector == self.send_selector:
            return self.send_visible
        return bool(self.response_texts)

    def goto(self, url, **kwargs):
        self.urls.append((url, kwargs))

    def wait_for_timeout(self, milliseconds):
        if self.on_wait is not None:
            callback = self.on_wait
            self.on_wait = None
            callback()

    def send(self):
        self.response_texts = ["old response", "APPROVED"]


class FakeContext:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def new_page(self):
        return self.pages[0]

    def close(self):
        self.closed = True


class FakeFirefox:
    def __init__(self, context):
        self.context = context
        self.calls = []

    def launch_persistent_context(self, user_data_dir, **options):
        self.calls.append((user_data_dir, options))
        return self.context


class FakePlaywright:
    def __init__(self, context):
        self.firefox = FakeFirefox(context)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_web_provider(tmp, page, **overrides):
    context = FakeContext(page)
    playwright = FakePlaywright(context)
    options = {
        "profile_dir": tmp,
        "firefox_executable": "firefox-test",
        "playwright_factory": lambda: playwright,
        "request_timeout_ms": 10,
        "login_timeout_ms": 100,
        "response_timeout_ms": 1000,
        # Existing DOM tests exercise one-shot transport; persistent session
        # has a separate regression test below.
        "persistent": False,
    }
    options.update(overrides)
    provider = web_relay.WebProvider(**options)
    return provider, page, context, playwright


class WebProviderTest(unittest.TestCase):
    def test_firefox_opens_official_page_fills_prompt_and_reads_answer(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-") as tmp:
            page = FakePage()
            provider, page, context, playwright = make_web_provider(tmp, page)
            with patch("builtins.input", side_effect=AssertionError("input must not be called")):
                self.assertEqual(provider.ask("critic", "Промпт"), "APPROVED")
            self.assertEqual(page.urls[0][0], web_relay.WEB_URLS["critic"])
            self.assertEqual(page.fills, [(web_relay.DEFAULT_PROMPT_SELECTOR, "Промпт")])
            self.assertTrue(page.clicked)
            self.assertTrue(context.closed)
            self.assertEqual(
                playwright.firefox.calls[0][1]["executable_path"], "firefox-test"
            )

    def test_login_can_be_completed_in_browser_without_input(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-login-") as tmp:
            page = FakePage()
            page.prompt_visible = False

            def logged_in():
                page.prompt_visible = True

            page.on_wait = logged_in
            provider, page, context, playwright = make_web_provider(tmp, page)
            output = io.StringIO()
            with patch("builtins.input", side_effect=AssertionError("input must not be called")), \
                 contextlib.redirect_stdout(output):
                self.assertEqual(provider.ask("critic", "Промпт"), "APPROVED")
            self.assertIn("войдите", output.getvalue().lower())
            self.assertTrue(page.clicked)

    def test_enter_is_fallback_when_no_send_button(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-enter-") as tmp:
            page = FakePage()
            page.send_visible = False
            provider, page, context, playwright = make_web_provider(tmp, page)
            self.assertEqual(provider.ask("coder", "Промпт"), "APPROVED")
            self.assertEqual(page.pressed, "Enter")
            self.assertFalse(page.clicked)

    def test_missing_prompt_after_login_timeout_is_clear_error(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-timeout-") as tmp:
            page = FakePage()
            page.prompt_visible = False
            provider, page, context, playwright = make_web_provider(
                tmp, page, login_timeout_ms=0
            )
            with self.assertRaisesRegex(relay.ProviderError, "Войдите"):
                provider.ask("critic", "Промпт")
            self.assertTrue(context.closed)

    def test_persistent_session_reuses_chat_and_closes_explicitly(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-persistent-") as tmp:
            page = FakePage()
            provider, page, context, _ = make_web_provider(tmp, page, persistent=True)
            self.assertEqual(provider.ask("critic", "first"), "APPROVED")
            self.assertFalse(context.closed)
            self.assertEqual(len(page.urls), 1)
            page.response_texts = ["old response"]
            self.assertEqual(provider.ask("critic", "second"), "APPROVED")
            self.assertEqual(len(page.urls), 1)
            provider.close()
            self.assertTrue(context.closed)


class MainProviderSelectionTest(unittest.TestCase):
    def run_main(self, argv):
        web = object()
        with patch("main.WebProvider", return_value=web) as web_class, \
             patch("main.first_setup", return_value=True), \
             patch("main.load_config", return_value={"project_path": "/tmp"}), \
             patch("main.resolve_config"), \
             patch("main.Loop") as loop, \
             patch.object(sys, "argv", argv):
            main.main()
        return web, web_class, loop

    def test_default_mode_uses_firefox_web_provider(self):
        web, web_class, loop = self.run_main(["main.py"])
        self.assertIs(loop.call_args.args[1], web)
        web_class.assert_called_once_with()

    def test_setup_only_does_not_create_a_provider(self):
        web, web_class, loop = self.run_main(["main.py", "--setup-only"])
        web_class.assert_not_called()
        loop.assert_not_called()


class ScriptedProvider(relay.Provider):
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def ask(self, role, prompt):
        self.calls.append(role)
        return self.answers.pop(0)


class AutomaticWebCliTest(unittest.TestCase):
    def test_auto_cli_completes_without_stdin_or_manual_paste(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-e2e-") as tmp:
            tmp = Path(tmp)
            project = tmp / "project"
            project.mkdir()
            (project / "SPEC.md").write_text("Исправить только указанный баг", encoding="utf-8")
            (project / "app.py").write_text("x = 1\n", encoding="utf-8")
            config = tmp / "config.json"
            config.write_text(json.dumps({
                "project_path": str(project),
                "spec_file": "SPEC.md",
                "test_command": "",
                "confirm_apply": True,
            }), encoding="utf-8")
            provider = ScriptedProvider([
                "```\nP1 | app.py | починить x -> x = 2\n```",
                file_block("app.py", "x = 2\n"),
                "APPROVED",
            ])
            argv = ["main.py", "--config", str(config), "--auto"]
            with patch("main.WebProvider", return_value=provider), \
                 patch("builtins.input", side_effect=AssertionError("input must not be called")), \
                 patch.object(sys, "argv", argv), \
                 contextlib.redirect_stdout(io.StringIO()):
                main.main()
            self.assertEqual((project / "app.py").read_text("utf-8"), "x = 2\n")
            self.assertIn("x = 2", git_ops.git(project, "show", "HEAD:app.py")[1])
            self.assertEqual(provider.calls, ["critic", "coder", "critic"])

    def test_auto_without_config_or_spec_uses_current_directory(self):
        with tempfile.TemporaryDirectory(prefix="rloop-web-simple-") as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            (project / "app.py").write_text("x = 1\n", encoding="utf-8")
            provider = ScriptedProvider([
                "```\nP1 | app.py | починить x -> x = 2\n```",
                file_block("app.py", "x = 2\n"),
                "APPROVED",
            ])
            previous_cwd = Path.cwd()
            try:
                os.chdir(project)
                with patch("main.WebProvider", return_value=provider), \
                     patch("builtins.input", side_effect=AssertionError("input must not be called")), \
                     patch.object(sys, "argv", ["main.py", "--auto"]), \
                     contextlib.redirect_stdout(io.StringIO()):
                    main.main()
            finally:
                os.chdir(previous_cwd)
            self.assertEqual((project / "app.py").read_text("utf-8"), "x = 2\n")
            self.assertFalse((project / "SPEC.md").exists())
            self.assertFalse((project / "config.json").exists())
            self.assertIn("x = 2", git_ops.git(project, "show", "HEAD:app.py")[1])
            self.assertEqual(provider.calls, ["critic", "coder", "critic"])


if __name__ == "__main__":
    unittest.main()
