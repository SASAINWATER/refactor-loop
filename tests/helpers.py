"""Общие фикстуры для тестов."""
import sys
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import git_ops
import main
import prompts
import relay


def python_command(code):
    return subprocess.list2cmdline([sys.executable, "-c", code])


class FakeProvider(relay.Provider):
    """Отвечает по очереди заготовленными ответами (или функциями)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def ask(self, role, prompt):
        self.calls.append((role, prompt))
        if not self.answers:
            raise AssertionError(f"Неожиданный вызов провайдера: role={role}")
        ans = self.answers.pop(0)
        return ans(role, prompt) if callable(ans) else ans


def make_project(files=None, spec="Тестовая спецификация", commit=True):
    d = Path(tempfile.mkdtemp(prefix="rloop-"))
    (d / "SPEC.md").write_text(spec, "utf-8")
    for rel, text in (files or {}).items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, "utf-8")
    if commit:
        git_ops.init_repo(d)
    return d


def cfg_for(root, **overrides):
    cfg = {
        "project_path": str(root),
        "spec_file": "SPEC.md",
        "test_command": "",
        "confirm_apply": False,
        "test_timeout_sec": 10,
    }
    cfg.update(overrides)
    return cfg


def file_block(rel, text):
    sep = "" if text.endswith("\n") else "\n"
    return f"=== FILE: {rel} ===\n{text}{sep}=== END FILE ==="
