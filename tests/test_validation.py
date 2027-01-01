"""Регрессионные тесты валидации, транзакций и ограничений запуска."""
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import git_ops
import main
import prompts
from tests.helpers import FakeProvider, cfg_for, file_block, make_project


class ConfigValidationTest(unittest.TestCase):
    def test_invalid_values_have_clear_system_exit(self):
        cases = [
            {"project_path": None},
            {"project_path": ""},
            {"project_path": "\0"},
            {"spec_file": "../SPEC.md"},
            {"spec_file": "/tmp/SPEC.md"},
            {"spec_file": "C:/SPEC.md"},
            {"test_command": 1},
            {"test_command": "\0"},
            {"test_timeout_sec": float("nan")},
            {"test_timeout_sec": float("inf")},
            {"max_iterations": 0},
            {"max_iterations": True},
            {"max_iterations": 1.5},
            {"test_timeout_sec": "10"},
            {"include": "*.py"},
            {"confirm_apply": "yes"},
        ]
        for cfg in cases:
            with self.subTest(cfg=cfg), self.assertRaises(SystemExit):
                main.validate_config(dict(cfg))

    def test_relative_paths_are_resolved_from_config_directory(self):
        with tempfile.TemporaryDirectory(prefix="rloop-config-") as tmp:
            path = Path(tmp) / "config.json"
            cfg = main.resolve_config({"project_path": "project", "spec_file": "docs/SPEC.md"}, path)
            self.assertEqual(cfg["project_path"], str((Path(tmp) / "project").resolve()))
            self.assertEqual(cfg["spec_file"], "docs/SPEC.md")

    def test_invalid_utf8_config_is_not_a_traceback(self):
        with tempfile.TemporaryDirectory(prefix="rloop-config-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_bytes(b"\xff\xfe")
            with self.assertRaises(SystemExit):
                main.load_config(path)


class StateValidationTest(unittest.TestCase):
    def test_reset_archives_non_object_state(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / ".refactor_loop").mkdir(exist_ok=True)
        (root / ".refactor_loop" / "state.json").write_text("[]", encoding="utf-8")
        loop = main.Loop(cfg_for(root), FakeProvider(None), reset=True)
        self.assertEqual(loop.st["phase"], "audit")
        self.assertTrue(any(p.name.startswith("state.") for p in (root / ".refactor_loop").iterdir()))

    def test_invalid_state_field_is_rejected(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / ".refactor_loop").mkdir(exist_ok=True)
        state = main.fresh_state()
        state["round"] = "not a number"
        (root / ".refactor_loop" / "state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "state.json"):
            main.Loop(cfg_for(root), FakeProvider(None))

    def test_reset_does_not_follow_unsafe_state_path(self):
        root = make_project({"app.py": "x = 1\n"})
        outside = root.parent / (root.name + "-outside.txt")
        outside.write_text("keep", encoding="utf-8")
        try:
            (root / ".refactor_loop").mkdir(exist_ok=True)
            (root / ".refactor_loop" / "state.json").write_text(
                json.dumps({"touched": ["../" + outside.name]}), encoding="utf-8")
            main.Loop(cfg_for(root), FakeProvider(None), reset=True)
            self.assertEqual(outside.read_text("utf-8"), "keep")
        finally:
            outside.unlink(missing_ok=True)

    def test_no_pending_task_clears_stale_touched_paths(self):
        root = make_project({"app.py": "x = 1\n"})
        loop = main.Loop(cfg_for(root), FakeProvider(None))
        (root / "app.py").write_text("x = 2\n", encoding="utf-8")
        loop.st = {**main.fresh_state(), "phase": "patch", "touched": ["app.py"]}
        loop.save()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(loop.patch())
        self.assertEqual(loop.st["phase"], "done")
        self.assertEqual(loop.st["touched"], [])
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")

    def test_max_iterations_marks_task_failed_and_rearms_next_run(self):
        root = make_project({"app.py": "x = 1\n"})
        loop = main.Loop(cfg_for(root, max_iterations=1), FakeProvider(None))
        loop.st = {
            **main.fresh_state(), "phase": "patch", "round": 1,
            "tasks": [{"id": 1, "status": "pending", "prio": "P1",
                       "files": ["app.py"], "text": "task"}],
        }
        loop.save()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(loop.patch())
        self.assertEqual(loop.st["tasks"][0]["status"], "failed")
        self.assertEqual(loop.st["round"], 0)
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")


class SnapshotTest(unittest.TestCase):
    def test_restore_recovers_files_and_index(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / "app.py").write_text("x = 2\n", encoding="utf-8")
        git_ops.stage_diff(root, ["app.py"])
        snapshot = git_ops.capture_files(root, ["app.py", "new.py"])
        (root / "app.py").write_text("x = 3\n", encoding="utf-8")
        (root / "new.py").write_text("new\n", encoding="utf-8")
        git_ops.stage_diff(root, ["app.py", "new.py"])
        git_ops.restore_files(root, snapshot, ["app.py"])
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertFalse((root / "new.py").exists())
        self.assertEqual(git_ops.git(root, "diff", "--cached", "--name-only")[1].strip(), "app.py")
        self.assertEqual(git_ops.git(root, "diff", "--name-only")[1].strip(), "")


@unittest.skipUnless(os.name == "posix", "POSIX process groups")
class GitTimeoutTest(unittest.TestCase):
    def test_git_timeout_is_bounded(self):
        root = make_project()
        with tempfile.TemporaryDirectory(prefix="rloop-bin-") as tmp:
            fake_git = Path(tmp) / "git"
            fake_git.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n", encoding="utf-8")
            fake_git.chmod(0o755)
            with patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ.get("PATH", "")}):
                started = time.monotonic()
                with self.assertRaisesRegex(git_ops.GitError, "таймаут"):
                    git_ops.git(root, "status", timeout=1)
                self.assertLess(time.monotonic() - started, 5)


class ParserRobustnessTest(unittest.TestCase):
    def test_extra_end_marker_is_rejected(self):
        answer = file_block("app.py", "x = 2\n") + "\n=== END FILE ==="
        self.assertIsNone(prompts.parse_coder(answer))

    def test_duplicate_file_blocks_are_rejected(self):
        answer = (file_block("app.py", "x = 2\n") + "\n"
                  + file_block("app.py", "x = 3\n"))
        self.assertIsNone(prompts.parse_coder(answer))

    def test_task_without_file_is_rejected(self):
        self.assertIsNone(prompts.parse_tasks("P1 | | текст без файла"))


if __name__ == "__main__":
    unittest.main()
