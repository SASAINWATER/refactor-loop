"""Сквозные тесты цикла AUDIT -> PATCH -> REVIEW."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import git_ops
import main
from tests.helpers import FakeProvider, cfg_for, file_block, make_project


AUDIT = "```\nP1 | app.py | починить x -> x = 2\n```"


class LoopTest(unittest.TestCase):
    def test_full_cycle_with_need_and_commit(self):
        root = make_project({"app.py": "x = 1\n", "helper.py": "H = 1\n"})
        provider = FakeProvider(
            AUDIT,
            "NEED: helper.py",
            file_block("app.py", "x = 2\n"),
            "APPROVED",
        )
        loop = main.Loop(cfg_for(root), provider)
        loop.run()
        self.assertEqual(loop.st["phase"], "done")
        self.assertEqual(loop.st["tasks"][0]["status"], "done")
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertIn("x = 2", git_ops.git(root, "show", "HEAD:app.py")[1])
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")
        self.assertEqual(provider.calls[0][0], "critic")
        self.assertEqual(provider.calls[1][0], "coder")

    def test_pause_on_x_in_audit_and_review(self):
        root = make_project({"app.py": "x = 1\n"})
        loop = main.Loop(cfg_for(root), FakeProvider(None))
        loop.run()
        self.assertEqual(loop.st["phase"], "audit")  # не зациклился
        self.assertTrue(loop.state_file.exists())

        loop = main.Loop(cfg_for(root), FakeProvider(AUDIT, file_block("app.py", "x = 2\n"), None))
        loop.run()
        self.assertEqual(loop.st["phase"], "review")  # не зациклился

    def test_failing_tests_then_recovery(self):
        root = make_project({"app.py": "x = 1\n"})
        cmd = (f'{__import__("sys").executable} -c '
               '"import pathlib, sys; sys.exit(1 if \'x = 3\' in pathlib.Path(\'app.py\').read_text() else 0)"')
        provider = FakeProvider(
            AUDIT,
            file_block("app.py", "x = 3\n"),   # тесты красные
            file_block("app.py", "x = 2\n"),   # починили
            "APPROVED",
        )
        loop = main.Loop(cfg_for(root, test_command=cmd, allow_red_baseline=True), provider)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop.run()
        self.assertEqual(loop.st["phase"], "done")
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertIn("Неудача: Тесты/линтер упали", out.getvalue())

    def test_noop_retry_after_failed_attempt_preserves_working_state(self):
        root = make_project({"app.py": "x = 1\n"})
        cmd = (f'{__import__("sys").executable} -c '
               '"import pathlib, sys; sys.exit(1 if \'x = 3\' in pathlib.Path(\'app.py\').read_text() else 0)"')
        provider = FakeProvider(
            AUDIT,
            file_block("app.py", "x = 3\n"),  # красные тесты, изменений пока не откатываем
            file_block("app.py", "x = 3\n"),  # повтор того же состояния — не коммитить
            file_block("app.py", "x = 2\n"),
            "APPROVED",
        )
        loop = main.Loop(cfg_for(root, test_command=cmd, max_fails_per_task=5), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run()
        self.assertEqual(loop.st["phase"], "done")
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")

    def test_reverting_to_head_is_not_committed_as_empty_change(self):
        root = make_project({"app.py": "x = 1\n"})
        provider = FakeProvider(
            AUDIT,
            file_block("app.py", "x = 2\n"),
            "P1 | app.py | доработать",
            file_block("app.py", "x = 1\n"),
        )
        loop = main.Loop(cfg_for(root, max_fails_per_task=5), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(loop.audit())
            self.assertTrue(loop.patch())
            self.assertTrue(loop.review())
            self.assertTrue(loop.patch())
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertEqual(loop.st["touched"], ["app.py"])
        self.assertEqual(loop.st["phase"], "patch")
        self.assertIn("x = 2", git_ops.git(root, "diff", "--cached")[1])

    def test_invalid_retry_keeps_previous_attempt_consistent(self):
        root = make_project({"app.py": "x = 1\n"})
        cmd = (f'{__import__("sys").executable} -c '
               '"import pathlib, sys; sys.exit(1 if \'x = 3\' in pathlib.Path(\'app.py\').read_text() else 0)"')
        bad_diff = ("=== DIFF ===\n--- a/app.py\n+++ b/app.py\n"
                    "@@ -1 +1 @@\n-not present\n+x = 4\n=== END DIFF ===")
        provider = FakeProvider(
            AUDIT,
            file_block("app.py", "x = 3\n"),
            bad_diff,
            file_block("app.py", "x = 2\n"),
            "APPROVED",
        )
        loop = main.Loop(cfg_for(root, test_command=cmd, max_fails_per_task=5), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run()
        self.assertEqual(loop.st["phase"], "done")
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")

    def test_red_baseline_is_not_a_license_to_ignore_red_tests(self):
        root = make_project({"app.py": "x = 1\n"})
        cmd = f'{__import__("sys").executable} -c "import sys; sys.exit(1)"'
        provider = FakeProvider(AUDIT, file_block("app.py", "x = 2\n"))
        loop = main.Loop(cfg_for(root, test_command=cmd, allow_red_baseline=True,
                                 max_fails_per_task=1), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run()
        self.assertEqual(loop.st["tasks"][0]["status"], "failed")
        self.assertEqual(loop.st["phase"], "patch")
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")
        self.assertEqual(git_ops.git(root, "show", "HEAD:app.py")[1], "x = 1\n")

    def test_rejected_apply_rollback_and_skip_task(self):
        root = make_project({"app.py": "x = 1\n"})
        provider = FakeProvider(
            "```\nP1 | app.py | задача 1 -> 1\nP1 | app.py | задача 2 -> 2\n```",
            file_block("app.py", "x = 9\n"),
            file_block("app.py", "x = 2\n"),
            "APPROVED",
        )
        with patch("builtins.input", side_effect=["не нравится", "y"]):
            loop = main.Loop(cfg_for(root, max_fails_per_task=1, confirm_apply=True), provider)
            loop.run()
            self.assertEqual(loop.st["phase"], "patch")  # стоп по лимиту неудач
            self.assertEqual(loop.st["tasks"][0]["status"], "failed")
            self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")
            # следующий запуск берёт вторую задачу
            second = main.Loop(cfg_for(root, max_fails_per_task=1, confirm_apply=True),
                               FakeProvider(file_block("app.py", "x = 2\n"), "APPROVED"))
            second.run()
        self.assertEqual([t["status"] for t in second.st["tasks"]], ["failed", "done"])
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")

    def test_no_diff_rolls_back(self):
        root = make_project({"app.py": "x = 1\n"})
        provider = FakeProvider(AUDIT, file_block("app.py", "x = 1\n"))
        loop = main.Loop(cfg_for(root), provider)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(loop.audit())
            self.assertTrue(loop.patch())
        self.assertEqual(loop.st["touched"], [])
        self.assertEqual(loop.st["fails"], 1)
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")

    def test_reset_rollbacks_and_restarts_audit(self):
        root = make_project({"app.py": "x = 1\n"})
        loop = main.Loop(cfg_for(root), FakeProvider(AUDIT, file_block("app.py", "x = 2\n"), None))
        loop.run()
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 2\n")
        main.Loop(cfg_for(root), FakeProvider(None), reset=True)
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")
        self.assertTrue(any(p.name.startswith("state.") and p.name.endswith(".json")
                            for p in (root / ".refactor_loop").iterdir()))

    def test_corrupted_state_recovers(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / ".refactor_loop").mkdir(exist_ok=True)
        (root / ".refactor_loop" / "state.json").write_text("{bad json", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            loop = main.Loop(cfg_for(root), FakeProvider(None))
        self.assertEqual(loop.st["phase"], "audit")
        self.assertIn("Повреждён state.json", out.getvalue())
        self.assertTrue(any(p.name.startswith("state.broken.") for p in (root / ".refactor_loop").iterdir()))

    def test_default_test_command_and_config_validation(self):
        root = make_project({"app.py": "x = 1\n"})
        cfg = {"project_path": str(root)}  # без test_command
        loop = main.Loop(cfg, FakeProvider(None))
        ok, log = loop.test()
        self.assertTrue(ok)
        self.assertIn("тесты не заданы", log)
        with self.assertRaises(SystemExit):
            main.Loop({**cfg, "max_iterations": 0}, FakeProvider(None))

    def test_config_resolution_and_loading(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix="rloop-cfg-") as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(json.dumps({"test_command": ""}), encoding="utf-8")
            cfg = main.load_config(cfg_path)
            main.resolve_config(cfg, cfg_path)
            self.assertEqual(cfg["project_path"], str(Path(tmp).resolve()))


if __name__ == "__main__":
    unittest.main()
