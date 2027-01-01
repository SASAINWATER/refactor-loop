"""Тесты автоматического API-транспорта и неинтерактивной настройки."""
import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import git_ops
import main
import relay
from tests.helpers import ROOT, file_block, make_project


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")


class ApiProviderTest(unittest.TestCase):
    def test_ask_posts_prompt_and_returns_answer_without_input(self):
        calls = []

        def opener(request, timeout):
            calls.append((request, timeout))
            return FakeResponse({"choices": [{"message": {"content": "APPROVED"}}]})

        provider = relay.ApiProvider(
            "https://ai.example/v1", "secret", "test-model",
            timeout=3, max_tokens=99, opener=opener,
        )
        with patch("builtins.input", side_effect=AssertionError("input must not be called")):
            self.assertEqual(provider.ask("coder", "Промпт"), "APPROVED")
        self.assertEqual(len(calls), 1)
        request, timeout = calls[0]
        self.assertEqual(timeout, 3)
        self.assertEqual(request.full_url, "https://ai.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "Промпт"}])
        self.assertEqual(payload["max_tokens"], 99)

    def test_full_endpoint_is_not_double_appended(self):
        provider = relay.ApiProvider(
            "https://ai.example/v1/chat/completions", "key", "model",
            opener=lambda request, timeout: FakeResponse(
                {"choices": [{"message": {"content": "ok"}}]}
            ),
        )
        self.assertEqual(provider.endpoint, "https://ai.example/v1/chat/completions")
        self.assertEqual(provider.ask("critic", "prompt"), "ok")

    def test_from_env_reads_configuration_without_writing_secret(self):
        env = {
            "REFACTOR_LOOP_API_URL": "https://ai.example/v1",
            "REFACTOR_LOOP_API_KEY": "secret",
            "REFACTOR_LOOP_MODEL": "model-x",
            "REFACTOR_LOOP_TIMEOUT_SEC": "7",
            "REFACTOR_LOOP_MAX_TOKENS": "123",
        }
        with patch.dict(os.environ, env, clear=True):
            provider = relay.ApiProvider.from_env()
        self.assertEqual(provider.api_url, "https://ai.example/v1")
        self.assertEqual(provider.api_key, "secret")
        self.assertEqual(provider.model, "model-x")
        self.assertEqual(provider.timeout, 7)
        self.assertEqual(provider.max_tokens, 123)

    def test_missing_configuration_fails_before_network_or_input(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch("builtins.input", side_effect=AssertionError("input must not be called")):
            with self.assertRaisesRegex(relay.ProviderError, "REFACTOR_LOOP_API_KEY"):
                relay.ApiProvider.from_env()

    def test_http_error_is_reported_without_traceback(self):
        error = urllib.error.HTTPError(
            "https://ai.example/v1/chat/completions", 401, "Unauthorized", None,
            io.BytesIO(b'{"error":{"message":"bad key"}}'),
        )

        def opener(request, timeout):
            raise error

        provider = relay.ApiProvider("https://ai.example/v1", "secret", "model", opener=opener)
        with self.assertRaisesRegex(relay.ProviderError, "HTTP 401"):
            provider.ask("critic", "prompt")

    def test_empty_or_malformed_response_is_an_error(self):
        for payload in ({}, {"choices": [{"message": {"content": ""}}]}):
            with self.subTest(payload=payload):
                provider = relay.ApiProvider(
                    "https://ai.example/v1", "key", "model",
                    opener=lambda request, timeout: FakeResponse(payload),
                )
                with self.assertRaises(relay.ProviderError):
                    provider.ask("critic", "prompt")


class MainProviderSelectionTest(unittest.TestCase):
    def run_main(self, argv):
        api = object()
        manual = object()
        with patch("main.ApiProvider.from_env", return_value=api) as from_env, \
             patch("main.ClipboardRelay", return_value=manual) as clipboard, \
             patch("main.first_setup", return_value=True), \
             patch("main.load_config", return_value={"project_path": "/tmp"}), \
             patch("main.resolve_config"), \
             patch("main.Loop") as loop, \
             patch.object(sys, "argv", argv):
            main.main()
        return api, manual, from_env, clipboard, loop

    def test_default_mode_uses_api_not_clipboard(self):
        api, manual, from_env, clipboard, loop = self.run_main(["main.py"])
        self.assertIs(loop.call_args.args[1], api)
        from_env.assert_called_once_with()
        clipboard.assert_not_called()

    def test_manual_flag_explicitly_selects_legacy_relay(self):
        api, manual, from_env, clipboard, loop = self.run_main(["main.py", "--manual"])
        self.assertIs(loop.call_args.args[1], manual)
        from_env.assert_not_called()
        clipboard.assert_called_once_with()


class AutoSetupTest(unittest.TestCase):
    def test_auto_setup_does_not_ask_for_confirmation(self):
        root = make_project({"app.py": "x = 1\n"}, commit=False)
        with patch("builtins.input", side_effect=AssertionError("input must not be called")), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(main.first_setup(str(root), auto=True))
        self.assertEqual(git_ops.repo_state(root), "ready")


class AutomaticCliTest(unittest.TestCase):
    def test_auto_cli_completes_without_stdin_or_manual_paste(self):
        answers = iter([
            "```\nP1 | app.py | починить x -> x = 2\n```",
            file_block("app.py", "x = 2\n"),
            "APPROVED",
        ])
        requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                requests.append(json.loads(self.rfile.read(length)))
                try:
                    answer = next(answers)
                except StopIteration:
                    self.send_response(500)
                    self.end_headers()
                    return
                body = json.dumps(
                    {"choices": [{"message": {"content": answer}}]},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="rloop-auto-e2e-") as tmp:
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
                env = os.environ.copy()
                env.update({
                    "REFACTOR_LOOP_API_URL": f"http://127.0.0.1:{server.server_port}",
                    "REFACTOR_LOOP_API_KEY": "test-key",
                    "REFACTOR_LOOP_MODEL": "test-model",
                })
                result = subprocess.run(
                    [sys.executable, str(ROOT / "main.py"), "--config", str(config), "--auto"],
                    input="", capture_output=True, text=True, timeout=30,
                    cwd=ROOT, env=env,
                )
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual((project / "app.py").read_text("utf-8"), "x = 2\n")
                self.assertIn("x = 2", git_ops.git(project, "show", "HEAD:app.py")[1])
                self.assertEqual(len(requests), 3)
                self.assertNotIn("Нажми на сайте", result.stdout)
                self.assertNotIn("Путь к файлу", result.stdout)
                self.assertNotIn("Пауза.", result.stdout)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
