"""Первая настройка и защита от «зависания без вывода»."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import git_ops
import main
from tests.helpers import ROOT, make_project


class FirstSetupTest(unittest.TestCase):
    def test_creates_local_git_with_snapshot_and_prints_progress(self):
        root = make_project({"app.py": "print(1)\n"}, commit=False)
        out = io.StringIO()
        with patch("builtins.input", return_value="y"), contextlib.redirect_stdout(out):
            self.assertTrue(main.first_setup(str(root)))
        text = out.getvalue()
        self.assertIn("Первая настройка (один раз)", text)
        self.assertIn("Нет git с коммитом. Создать локально (нужно для отката)? [y/N]:", text)
        self.assertIn("git init", text)
        self.assertIn("Локальный git с начальным коммитом создан.", text)
        self.assertEqual(git_ops.repo_state(root), "ready")
        self.assertIn("app.py", git_ops.ls(root))
        self.assertIn("SPEC.md", git_ops.ls(root))
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")
        # .refactor_loop исключён из коммита
        self.assertEqual(git_ops.git(root, "check-ignore", "-q", "--no-index",
                                     "--", ".refactor_loop/state.json", check=False)[0], 0)

    def test_existing_repo_without_commit(self):
        root = make_project({"app.py": "x = 1\n"}, commit=False)
        git_ops.git(root, "init", "-q")
        out = io.StringIO()
        with patch("builtins.input", return_value="yes"), contextlib.redirect_stdout(out):
            self.assertTrue(main.first_setup(str(root)))
        self.assertIn("нет коммитов", out.getvalue())
        self.assertIn("Нет git с коммитом. Создать локально (нужно для отката)? [y/N]:", out.getvalue())
        self.assertEqual(git_ops.repo_state(root), "ready")

    def test_empty_directory_gets_empty_initial_commit(self):
        root = Path(tempfile.mkdtemp(prefix="rloop-empty-"))
        with patch("builtins.input", return_value="y"), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(main.first_setup(str(root)))
        self.assertEqual(git_ops.repo_state(root), "ready")

    def test_works_without_global_git_identity(self):
        root = make_project({"app.py": "x = 1\n"}, commit=False)
        fake_home = Path(tempfile.mkdtemp(prefix="rloop-home-"))
        with patch.dict(os.environ, {"HOME": str(fake_home), "XDG_CONFIG_HOME": str(fake_home)}), \
             patch("builtins.input", return_value="д"), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(main.first_setup(str(root)))
        self.assertEqual(git_ops.repo_state(root), "ready")
        self.assertTrue(git_ops.git(root, "config", "--get", "user.name")[1].strip())

    def test_decline_and_eof_do_not_hang_or_create_git(self):
        root = make_project({"app.py": "x = 1\n"}, commit=False)
        for answer in ("n", "", "maybe"):
            with patch("builtins.input", return_value=answer), contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(main.first_setup(str(root)))
            self.assertFalse((root / ".git").exists())
        with patch("builtins.input", side_effect=EOFError), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(main.first_setup(str(root)))
        self.assertFalse((root / ".git").exists())

    def test_ready_repo_skips_setup(self):
        root = make_project()
        with patch("builtins.input", side_effect=AssertionError("не должен спрашивать")):
            self.assertTrue(main.first_setup(str(root)))


class NoHangTest(unittest.TestCase):
    def test_git_calls_never_wait_for_editor_or_stdin(self):
        root = make_project({"app.py": "x = 1\n"})
        # git commit без -m в обычном случае открыл бы редактор и повис
        result = {}
        def run():
            try:
                result["code"], _ = git_ops.git(root, "commit", check=False)
            except Exception as e:
                result["error"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(timeout=8)
        self.assertFalse(t.is_alive(), "git завис, ожидая редактор/stdin")
        self.assertNotEqual(result.get("code"), 0)

    def test_cli_piped_first_setup_decline(self):
        """Прямое воспроизведение жалобы: вывод не должен пропадать, процесс не должен виснуть."""
        with tempfile.TemporaryDirectory(prefix="rloop-cli-") as tmp:
            tmp = Path(tmp)
            proj = tmp / "project"
            proj.mkdir()
            (proj / "SPEC.md").write_text("Спецификация", encoding="utf-8")
            (proj / "notes.txt").write_text("hello", encoding="utf-8")
            cfg = tmp / "config.json"
            cfg.write_text(json.dumps({"project_path": str(proj), "test_command": ""}), encoding="utf-8")
            p = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--config", str(cfg), "--setup-only"],
                input="n\n", capture_output=True, text=True, encoding="utf-8", timeout=20,
                cwd=ROOT,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("Первая настройка (один раз)", p.stdout)
            self.assertIn("Нет git с коммитом. Создать локально (нужно для отката)? [y/N]:", p.stdout)
            self.assertFalse((proj / ".git").exists())

    def test_cli_piped_first_setup_yes_creates_commit_without_browser(self):
        with tempfile.TemporaryDirectory(prefix="rloop-cli-yes-") as tmp:
            tmp = Path(tmp)
            proj = tmp / "project"
            proj.mkdir()
            (proj / "SPEC.md").write_text("Спецификация", encoding="utf-8")
            (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
            cfg = tmp / "config.json"
            cfg.write_text(json.dumps({"project_path": str(proj), "test_command": ""}), encoding="utf-8")
            p = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--config", str(cfg), "--setup-only"],
                input="y\n", capture_output=True, text=True, encoding="utf-8", timeout=30,
                cwd=ROOT,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("Локальный git с начальным коммитом создан.", p.stdout)
            self.assertNotIn("Промпт", p.stdout)
            self.assertNotIn("Пауза.", p.stdout)
            self.assertEqual(git_ops.repo_state(proj), "ready")
            self.assertEqual(git_ops.git(proj, "status", "--porcelain")[1].strip(), "")


if __name__ == "__main__":
    unittest.main()
