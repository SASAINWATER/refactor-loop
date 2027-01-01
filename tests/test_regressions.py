"""Регрессии, найденные во время полного аудита проекта."""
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
import prompts
import web_relay
from tests.helpers import FakeProvider, cfg_for, file_block, make_project
from tests.test_web_relay import FakePage, make_web_provider


def change(files=None, diff="", delete=None):
    return {"files": files or {}, "diff": diff, "delete": delete or [], "need": []}


class ParserRegressionTest(unittest.TestCase):
    def test_crlf_bom_and_non_text_answers(self):
        answer = "\ufeff=== FILE: app.py ===\r\nx = 2\r\n=== END FILE ===\r\n"
        self.assertEqual(prompts.parse_coder(answer)["files"], {"app.py": "x = 2\n"})
        self.assertEqual(prompts.parse_tasks("```\r\nAPPROVED\r\n```"), [])
        self.assertEqual(prompts.parse_verdict("P1 | app.py | fix\r\n"), "P1 app.py: fix")
        for value in (None, 1, [], {}, b"text", "\ud800"):
            with self.subTest(value=repr(value)):
                self.assertIsNone(prompts.parse_coder(value))
                self.assertIsNone(prompts.parse_tasks(value))
                self.assertIsNone(prompts.parse_verdict(value))

    def test_prose_and_malformed_lines_are_not_silently_ignored(self):
        self.assertIsNone(prompts.parse_coder(
            "prose\n=== FILE: app.py ===\nx = 2\n=== END FILE ==="))
        self.assertIsNone(prompts.parse_coder("prose\nNEED: app.py"))
        self.assertIsNone(prompts.parse_tasks("P1 | app.py |\nP1 | other.py | valid"))
        self.assertIsNone(prompts.parse_coder(
            file_block("app.py", "x = 2\n") + "\nNEED: other.py"))
        self.assertIsNone(prompts.parse_coder(file_block("../app.py", "x = 2\n")))

    def test_empty_diff_is_not_a_change(self):
        self.assertIsNone(prompts.parse_coder("=== DIFF ===\n=== END DIFF ==="))


class BoundedRetryTest(unittest.TestCase):
    def test_malformed_answers_have_a_hard_bound(self):
        root = make_project({"app.py": "x = 1\n"})
        provider = FakeProvider(*(["not a protocol answer"] * (main.MAX_ANSWER_ATTEMPTS + 2)))
        loop = main.Loop(cfg_for(root), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            result = loop.ask("critic", "prompt", prompts.parse_tasks)
        self.assertIsNone(result)
        self.assertEqual(len(provider.calls), main.MAX_ANSWER_ATTEMPTS)

    def test_non_text_answer_does_not_crash_and_can_be_retried(self):
        root = make_project({"app.py": "x = 1\n"})
        provider = FakeProvider(42, "APPROVED")
        loop = main.Loop(cfg_for(root), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(loop.ask("critic", "prompt", prompts.parse_tasks), [])
        self.assertEqual(len(provider.calls), 2)


class GitRegressionTest(unittest.TestCase):
    def test_new_protected_files_are_rejected_in_whole_file_and_diff(self):
        root = make_project({"app.py": "x = 1\n"})
        for rel in ("tests/new_test.py", "SPEC.md"):
            with self.subTest(rel=rel, kind="whole"):
                with self.assertRaisesRegex(git_ops.GitError, "защищённый файл"):
                    git_ops.validate(root, change(files={rel: "bad\n"}), set(),
                                     ["tests/*", "SPEC.md"], root / ".refactor_loop/t.patch")
                self.assertFalse((root / rel).exists() and rel != "SPEC.md")
            with self.subTest(rel=rel, kind="diff"):
                diff = (f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1 @@\n+bad\n")
                with self.assertRaisesRegex(git_ops.GitError, "защищённый файл"):
                    git_ops.validate(root, change(diff=diff), set(),
                                     ["tests/*", "SPEC.md"], root / ".refactor_loop/t.patch")
                self.assertFalse((root / rel).exists() and rel != "SPEC.md")

    def test_windows_traversal_is_rejected(self):
        root = make_project({"app.py": "x = 1\n"})
        for rel in ("..\\evil.py", "dir\\..\\evil.py", "C:\\evil.py"):
            with self.subTest(rel=rel):
                with self.assertRaises(git_ops.GitError):
                    git_ops.validate(root, change(files={rel: "bad\n"}), {rel},
                                     ["SPEC.md"], root / ".refactor_loop/t.patch")

    @unittest.skipUnless(os.name == "posix", "symlink semantics")
    def test_parent_symlink_cannot_escape_project(self):
        root = make_project({"app.py": "x = 1\n"})
        outside = Path(tempfile.mkdtemp(prefix="rloop-outside-"))
        (root / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(git_ops.GitError, "вне проекта"):
            git_ops.validate(root, change(files={"link/evil.py": "bad\n"}), set(),
                             ["SPEC.md"], root / ".refactor_loop/t.patch")
        self.assertFalse((outside / "evil.py").exists())

    def test_commit_never_uses_unreviewed_unstaged_content(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / "app.py").write_text("x = 2\n", encoding="utf-8")
        git_ops.stage_diff(root, ["app.py"])
        (root / "app.py").write_text("x = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(git_ops.GitError, "после staging"):
            git_ops.commit(root, ["app.py"], "must not commit x = 3")
        self.assertEqual(git_ops.git(root, "show", "HEAD:app.py")[1], "x = 1\n")

    def test_commit_rejects_unrelated_staged_file(self):
        root = make_project({"a.py": "a = 1\n", "b.py": "b = 1\n"})
        (root / "a.py").write_text("a = 2\n", encoding="utf-8")
        (root / "b.py").write_text("b = 2\n", encoding="utf-8")
        git_ops.stage_diff(root, ["a.py", "b.py"])
        with self.assertRaisesRegex(git_ops.GitError, "посторонние"):
            git_ops.commit(root, ["a.py"], "only a")

    def test_crlf_and_bom_are_not_doubled_on_rewrite(self):
        root = make_project()
        (root / "crlf.py").write_bytes(b"x = 1\r\n")
        (root / "bom.py").write_bytes(b"\xef\xbb\xbfy = 1\n")
        git_ops.git(root, "add", "crlf.py", "bom.py")
        git_ops.git(root, "commit", "-q", "-m", "newline fixtures")
        c = change(files={"crlf.py": "x = 2\r\n", "bom.py": "\ufeffy = 2\n"})
        targets, opts = git_ops.validate(root, c, {"crlf.py", "bom.py"}, ["SPEC.md"],
                                         root / ".refactor_loop/t.patch")
        git_ops.write_changes(root, c, targets, opts, root / ".refactor_loop/t.patch")
        self.assertEqual((root / "crlf.py").read_bytes(), b"x = 2\r\n")
        self.assertEqual((root / "bom.py").read_bytes(), b"\xef\xbb\xbfy = 2\n")

    def test_placeholder_in_diff_is_rejected(self):
        root = make_project({"app.py": "x = 1\n"})
        diff = ("--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+# ...\n")
        with self.assertRaisesRegex(git_ops.GitError, "многоточием"):
            git_ops.validate(root, change(diff=diff), {"app.py"}, ["SPEC.md"],
                             root / ".refactor_loop/t.patch")

    @unittest.skipUnless(os.name == "posix", "POSIX hook script")
    def test_repository_hooks_cannot_run_during_commit(self):
        root = make_project({"app.py": "x = 1\n"})
        hook = root / ".git" / "hooks" / "post-commit"
        hook.write_text("#!/bin/sh\ntouch hook-ran\n", encoding="utf-8")
        hook.chmod(0o755)
        (root / "app.py").write_text("x = 2\n", encoding="utf-8")
        git_ops.stage_diff(root, ["app.py"])
        git_ops.commit(root, ["app.py"], "hooks must be disabled")
        self.assertFalse((root / "hook-ran").exists())


class ConfigAndStateRegressionTest(unittest.TestCase):
    def test_spec_paths_are_normalized_and_validated_on_all_platforms(self):
        cfg = {"spec_file": "docs\\SPEC.md"}
        main.validate_config(cfg)
        self.assertEqual(cfg["spec_file"], "docs/SPEC.md")
        for value in ("..\\SPEC.md", "C:\\work\\SPEC.md", "\\\\server\\share\\SPEC.md",
                      ".git\\SPEC.md", "docs//SPEC.md"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                main.validate_config({"spec_file": value})
        for value in ("yes", 1, None):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                main.validate_config({"allow_missing_spec": value})

    def test_duplicate_and_unknown_config_keys_are_rejected(self):
        with tempfile.TemporaryDirectory(prefix="rloop-config-keys-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"project_path": ".", "project_path": "other"}', encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "дубликат"):
                main.load_config(path)
        with self.assertRaisesRegex(SystemExit, "Неизвестные ключи"):
            main.validate_config({"project_path": ".", "protectd": []})

    def test_reset_cannot_rollback_protected_spec(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / ".refactor_loop").mkdir(exist_ok=True)
        state = main.fresh_state()
        state["touched"] = ["SPEC.md"]
        (root / ".refactor_loop" / "state.json").write_text(json.dumps(state), encoding="utf-8")
        before = (root / "SPEC.md").read_bytes()
        with self.assertRaisesRegex(SystemExit, "Защищённый файл"):
            main.Loop(cfg_for(root), FakeProvider(None), reset=True)
        self.assertEqual((root / "SPEC.md").read_bytes(), before)

    def test_done_state_cannot_contain_pending_task(self):
        state = main.fresh_state()
        state["phase"] = "done"
        state["tasks"] = [{"id": 1, "status": "pending", "prio": "P1",
                           "files": ["app.py"], "text": "task"}]
        with self.assertRaisesRegex(SystemExit, "pending"):
            main.validate_state(state)

    def test_state_phase_must_match_touched_files(self):
        state = main.fresh_state()
        state["touched"] = ["app.py"]
        with self.assertRaisesRegex(SystemExit, "audit/done"):
            main.validate_state(state)
        state = main.fresh_state()
        state["phase"] = "review"
        with self.assertRaisesRegex(SystemExit, "review"):
            main.validate_state(state)

    def test_auto_does_not_replace_explicit_missing_project_with_cwd(self):
        with tempfile.TemporaryDirectory(prefix="rloop-missing-auto-") as tmp:
            tmp = Path(tmp)
            config = tmp / "config.json"
            missing = tmp / "does-not-exist"
            config.write_text(json.dumps({"project_path": str(missing)}), encoding="utf-8")
            output = io.StringIO()
            with patch("main.WebProvider") as web, patch.object(
                    sys, "argv", ["main.py", "--config", str(config), "--auto"]), \
                    contextlib.redirect_stdout(output):
                main.main()
            web.assert_not_called()
            self.assertIn("Папка проекта не найдена", output.getvalue())
            self.assertFalse((tmp / "does-not-exist").exists())

    @unittest.skipUnless(os.name == "posix", "symlink semantics")
    def test_service_symlink_cannot_overwrite_outside_file(self):
        root = make_project({"app.py": "x = 1\n"})
        loop = main.Loop(cfg_for(root), FakeProvider(None))
        outside = Path(tempfile.mkdtemp(prefix="rloop-service-outside-")) / "keep.txt"
        outside.write_text("keep", encoding="utf-8")
        (root / ".refactor_loop" / "state.tmp").symlink_to(outside)
        with self.assertRaises(OSError):
            loop.save()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_files_block_does_not_read_outside_project(self):
        root = make_project({"app.py": "x = 1\n"})
        outside = root.parent / (root.name + "-outside.txt")
        outside.write_text("secret", encoding="utf-8")
        try:
            loop = main.Loop(cfg_for(root), FakeProvider(None))
            with contextlib.redirect_stdout(io.StringIO()):
                body, sent = loop.files_block(["../" + outside.name])
            self.assertEqual(body, "")
            self.assertEqual(sent, set())
        finally:
            outside.unlink(missing_ok=True)


class WebRegressionTest(unittest.TestCase):
    def test_visible_prompt_is_selected_even_if_first_match_is_hidden(self):
        class Locator:
            def __init__(self, visible):
                self.visible = visible

            def is_visible(self):
                return self.visible

        class Group:
            def __init__(self, locators):
                self.locators = locators

            def all(self):
                return self.locators

        class Page:
            def locator(self, selector):
                return Group([Locator(False), Locator(True)])

        provider = object.__new__(web_relay.WebProvider)
        provider.prompt_selector = "prompt"
        provider.login_timeout_ms = 100
        selected = provider._wait_for_prompt(Page())
        self.assertTrue(selected.is_visible())

    def test_streaming_response_waits_for_stable_snapshots(self):
        class StreamingPage(FakePage):
            def __init__(self):
                super().__init__()
                self.response_texts = ["old response", "partial"]
                self.waits = 0

            def wait_for_timeout(self, milliseconds):
                self.waits += 1
                if self.waits == 1:
                    self.response_texts = ["old response", "APPROVED"]

        with tempfile.TemporaryDirectory(prefix="rloop-stream-") as tmp:
            page = StreamingPage()
            provider, _, _, _ = make_web_provider(tmp, page)
            self.assertEqual(provider._wait_for_response(page, "old response", "prompt"),
                             "APPROVED")
            self.assertGreaterEqual(page.waits, 3)


if __name__ == "__main__":
    unittest.main()
