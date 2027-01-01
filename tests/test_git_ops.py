"""Тесты git_ops: валидация, применение, откат, тесты."""
import os
import sys
import unittest
from pathlib import Path

import git_ops
from tests.helpers import make_project, python_command


def change(files=None, diff="", delete=None, need=None):
    return {"files": files or {}, "diff": diff, "delete": delete or [], "need": need or []}


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.root = make_project({"app.py": "x = 1\n", "tests/test_app.py": "assert True\n"})
        self.patch_file = self.root / ".refactor_loop" / "t.patch"

    def test_accepts_whole_file_and_diff(self):
        sent = {"app.py", "tests/test_app.py"}
        c = change(
            files={"app.py": "x = 2\n"},
            diff="--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1 +1 @@\n-assert True\n+assert False\n",
        )
        targets, opts = git_ops.validate(self.root, c, sent, ["SPEC.md"], self.patch_file)
        self.assertEqual(set(targets), {"app.py", "tests/test_app.py"})
        self.assertEqual(opts[0], "-p1")

    def test_rejects_protected_file(self):
        with self.assertRaisesRegex(git_ops.GitError, "защищённый файл"):
            git_ops.validate(self.root, change(files={"tests/test_app.py": "x\n"}),
                             {"tests/test_app.py"}, ["tests/*", "SPEC.md"], self.patch_file)

    def test_rejects_spec(self):
        with self.assertRaisesRegex(git_ops.GitError, "защищённый файл"):
            git_ops.validate(self.root, change(files={"SPEC.md": "x\n"}),
                             {"SPEC.md"}, ["tests/*", "SPEC.md"], self.patch_file)

    def test_rejects_unseen_file(self):
        with self.assertRaisesRegex(git_ops.GitError, "не видел"):
            git_ops.validate(self.root, change(files={"app.py": "x = 2\n"}), set(),
                             ["tests/*", "SPEC.md"], self.patch_file)

    def test_rejects_unseen_file_in_diff(self):
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        with self.assertRaisesRegex(git_ops.GitError, "не видел"):
            git_ops.validate(self.root, change(diff=diff), set(),
                             ["tests/*", "SPEC.md"], self.patch_file)

    def test_rejects_path_traversal_and_absolute_paths(self):
        for bad in ("../evil.py", "a/../../evil.py", "/etc/passwd", "C:/evil.py", ".git/config",
                    ".refactor_loop/state.json", "file.", "dir /x.py"):
            with self.subTest(bad=bad), self.assertRaisesRegex(git_ops.GitError, "недопустимый путь|вне проекта"):
                git_ops.validate(self.root, change(files={bad: "x\n"}), {bad},
                                 ["SPEC.md"], self.patch_file)

    def test_rejects_placeholder(self):
        with self.assertRaisesRegex(git_ops.GitError, "многоточием"):
            git_ops.validate(self.root, change(files={"app.py": "def f():\n    # ...\n"}),
                             {"app.py"}, ["SPEC.md"], self.patch_file)

    def test_rejects_rename_symlink_and_double_edit(self):
        with self.assertRaisesRegex(git_ops.GitError, "rename"):
            git_ops.validate(self.root, change(diff="rename from a.py\nrename to b.py\n"),
                             {"a.py"}, ["SPEC.md"], self.patch_file)
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        with self.assertRaisesRegex(git_ops.GitError, "двумя способами"):
            git_ops.validate(self.root, change(files={"app.py": "x = 3\n"}, diff=diff),
                             {"app.py"}, ["SPEC.md"], self.patch_file)

    def test_rejects_ignored_and_untracked_existing(self):
        (self.root / ".gitignore").write_text(".env\n", encoding="utf-8")
        git_ops.git(self.root, "add", ".gitignore")
        git_ops.git(self.root, "commit", "-q", "-m", "ignore env")
        (self.root / "secret.py").write_text("s\n", encoding="utf-8")
        with self.assertRaisesRegex(git_ops.GitError, "не отслеживается"):
            git_ops.validate(self.root, change(files={"secret.py": "t\n"}),
                             {"secret.py"}, ["SPEC.md"], self.patch_file)
        with self.assertRaisesRegex(git_ops.GitError, "gitignore"):
            git_ops.validate(self.root, change(delete=[".env"]),
                             set(), ["SPEC.md"], self.patch_file)


class ApplyTest(unittest.TestCase):
    def test_whole_file_write_does_not_require_patch_file(self):
        root = make_project({"app.py": "x = 1\n"})
        c = change(files={"app.py": "x = 2\n"})
        targets, opts = git_ops.validate(root, c, {"app.py"}, ["SPEC.md"], None)
        git_ops.write_changes(root, c, targets, opts, None)
        self.assertEqual((root / "app.py").read_text(encoding="utf-8"), "x = 2\n")

    def test_write_changes_preserves_bom_and_crlf(self):
        root = make_project()
        (root / "crlf.py").write_bytes(b"x = 1\r\n")
        (root / "bom.py").write_bytes(b"\xef\xbb\xbfy = 1\n")
        git_ops.git(root, "add", "crlf.py", "bom.py")
        git_ops.git(root, "commit", "-q", "-m", "newline fixtures")
        c = change(files={"crlf.py": "x = 2\n", "bom.py": "y = 2\n"})
        targets, opts = git_ops.validate(root, c, {"crlf.py", "bom.py"}, ["SPEC.md"],
                                         root / ".refactor_loop" / "t.patch")
        git_ops.write_changes(root, c, targets, opts, root / ".refactor_loop" / "t.patch")
        self.assertEqual((root / "crlf.py").read_bytes(), b"x = 2\r\n")
        self.assertEqual((root / "bom.py").read_bytes(), b"\xef\xbb\xbfy = 2\n")

    def test_diff_and_delete_and_stage_commit(self):
        root = make_project({"app.py": "x = 1\n", "old.py": "bye\n"})
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 42\n"
        c = change(diff=diff, delete=["old.py"])
        patch_file = root / ".refactor_loop" / "t.patch"
        targets, opts = git_ops.validate(root, c, {"app.py", "old.py"}, ["SPEC.md"], patch_file)
        git_ops.write_changes(root, c, targets, opts, patch_file)
        staged = git_ops.stage_diff(root, targets)
        self.assertIn("+x = 42", staged)
        self.assertIn("deleted file mode", staged)
        git_ops.commit(root, targets, "test commit")
        self.assertIn("x = 42", (root / "app.py").read_text("utf-8"))
        self.assertFalse((root / "old.py").exists())
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")

    def test_rollback_restores_and_removes(self):
        root = make_project({"app.py": "x = 1\n"})
        (root / "app.py").write_text("x = 2\n", encoding="utf-8")
        (root / "new.py").write_text("new\n", encoding="utf-8")
        git_ops.stage_diff(root, ["app.py", "new.py"])
        git_ops.rollback(root, ["app.py", "new.py"])
        self.assertEqual((root / "app.py").read_text("utf-8"), "x = 1\n")
        self.assertFalse((root / "new.py").exists())
        self.assertEqual(git_ops.git(root, "status", "--porcelain")[1].strip(), "")


class RunTestsTest(unittest.TestCase):
    def test_ok_and_fail(self):
        root = make_project()
        log = root / ".refactor_loop" / "t.log"
        ok, out = git_ops.run_tests(root, python_command("print(123)"), 10, log)
        self.assertTrue(ok, out)
        self.assertIn("123", out)
        ok, out = git_ops.run_tests(root, python_command("import sys; sys.exit(2)"), 10, log)
        self.assertFalse(ok)
        self.assertIn("exit=2", out)

    def test_empty_command(self):
        root = make_project()
        for command in ("", "   "):
            with self.subTest(command=command):
                log = root / ".refactor_loop" / "t.log"
                ok, out = git_ops.run_tests(root, command, 10, log)
                self.assertTrue(ok)
                self.assertIn("тесты не заданы", out)
        ok, _ = git_ops.run_tests(root, "", 10, Path("logs/relative.log"))
        self.assertTrue(ok)
        self.assertTrue((root / "logs" / "relative.log").is_file())

    @unittest.skipUnless(os.name == "posix", " POSIX process groups")
    def test_timeout_kills_whole_process_group(self):
        root = make_project()
        log = root / ".refactor_loop" / "t.log"
        pid_file = root / "child.pid"
        cmd = (f"{sys.executable} -c "
               "\"import pathlib, subprocess, time; "
               "p = subprocess.Popen(['sleep', '60']); "
               "pathlib.Path('child.pid').write_text(str(p.pid)); time.sleep(60)\"")
        ok, out = git_ops.run_tests(root, cmd, 2, log)
        self.assertFalse(ok)
        self.assertIn("exit=timeout", out)
        self.assertTrue(pid_file.is_file(), out)
        pid = int(pid_file.read_text("utf-8"))
        try:
            # Зомби уже мёртв для практической цели; живой sleep недопустим.
            status = subprocess_check(f"ps -o stat= -p {pid} || true").strip()
            self.assertTrue(not status or status.startswith("Z"),
                            f"остался дочерний процесс {pid}: {status}")
        finally:
            subprocess_check(f"kill -9 {pid} 2>/dev/null || true")


def subprocess_check(cmd):
    import subprocess
    return subprocess.run(cmd, shell=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


if __name__ == "__main__":
    unittest.main()
