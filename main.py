#!/usr/bin/env python3
"""Полуавтоматический цикл «Кодер + Критик»: AUDIT -> PATCH -> REVIEW."""
import argparse
import fnmatch
import json
import os
import time
from pathlib import Path

import git_ops
import prompts
from relay import ClipboardRelay, Provider, Quit

DEFAULTS = {
    "spec_file": "SPEC.md",
    "test_timeout_sec": 600,
    "max_iterations": 30,
    "max_fails_per_task": 2,
    "max_context_chars": 80000,
    "confirm_apply": True,
    "allow_red_baseline": False,
    "key_files": [],
    "include": ["*.py", "*.js", "*.ts", "*.tsx", "*.jsx", "*.cs", "*.go", "*.java", "*.rs"],
    "exclude": [".env*", "*/.env*", "*.env", "*.pem", "*.key", "*secret*", "*credential*",
                "*-lock.json", "*.min.js"],
    "protected": ["tests/*", "*/tests/*", "test_*", "*/test_*", "*.test.*", "*.spec.*"],
}


def match(path, patterns):
    return any(fnmatch.fnmatch(path, p) for p in patterns)


class Loop:
    def __init__(self, cfg: dict, provider: Provider, reset: bool = False):
        self.cfg = {**DEFAULTS, **cfg}
        self.root = Path(self.cfg["project_path"]).resolve()
        self.provider = provider
        git_ops.ensure_repo(self.root)
        self.dir = self.root / ".refactor_loop"
        self.dir.mkdir(exist_ok=True)
        self.spec_rel = Path(self.cfg["spec_file"]).as_posix()
        self.spec = git_ops.read_text(self.root / self.spec_rel)
        if self.spec is None:
            raise SystemExit(f"Не найден (или не UTF-8) файл спецификации: {self.spec_rel}")
        self.state_file = self.dir / "state.json"
        if reset and self.state_file.exists():
            git_ops.rollback(self.root, json.loads(self.state_file.read_text("utf-8"))["touched"])
            os.replace(self.state_file, self.dir / f"state.{int(time.time())}.json")
        if self.state_file.exists():
            self.st = json.loads(self.state_file.read_text("utf-8"))
        else:
            self.st = {"phase": "audit", "round": 0, "tasks": [], "strict": None, "fails": 0,
                       "feedback": "", "touched": [], "extra": [], "test_log": ""}

    def save(self):
        tmp = self.dir / "state.tmp"
        tmp.write_text(json.dumps(self.st, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, self.state_file)

    def log(self, name, text):
        path, i = self.dir / name, 2
        while path.exists():
            path = self.dir / f"{Path(name).stem}.{i}{Path(name).suffix}"
            i += 1
        path.write_text(text, "utf-8")

    def note(self, message):
        print(message)
        with open(self.dir / "loop.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} r{self.st['round']} {message}\n")

    def visible(self):
        return [f for f in git_ops.ls(self.root)
                if f != self.spec_rel and not match(f, self.cfg["exclude"])]

    def files_block(self, paths, limit=None):
        chunks, sent, size = [], set(), 0
        for rel in paths:
            text = git_ops.read_text(self.root / rel)
            if text is None:
                continue
            chunk = f"### {rel}\n~~~~\n{text}\n~~~~\n"
            if limit and size + len(chunk) > limit:
                continue
            chunks.append(chunk)
            sent.add(rel)
            size += len(chunk)
        return "".join(chunks), sent

    def task(self):
        return next((t for t in self.st["tasks"] if t["status"] == "pending"), None)

    def ask(self, role, prompt, parse):
        n = self.st["round"]
        self.log(f"round_{n}_{role}_prompt.md", prompt)
        while True:
            answer = self.provider.ask(role, prompt)
            if answer is None:
                return None
            self.log(f"round_{n}_{role}_response.md", answer)
            result = parse(answer)
            if result is not None:
                return result
            print("Формат не распознан или ответ обрезан. Скопируй ответ целиком (или x).")

    def test(self):
        log_file = self.dir / f"round_{self.st['round']}_tests.log"
        return git_ops.run_tests(self.root, self.cfg["test_command"],
                                 self.cfg["test_timeout_sec"], log_file)

    def drop(self):
        git_ops.rollback(self.root, self.st["touched"])
        self.st.update(phase="patch", touched=[], extra=[], feedback="", fails=0, test_log="")
        self.save()

    def fail(self, reason):
        self.note(f"Неудача: {reason}")
        self.st.update(fails=self.st["fails"] + 1, feedback=reason[-4000:], phase="patch")
        if self.st["fails"] >= self.cfg["max_fails_per_task"]:
            task = self.task()
            self.drop()
            task["status"] = "failed"
            self.save()
            self.note("Стоп: лимит неудач подряд, изменения задачи откачены. "
                      "Повторный запуск перейдёт к следующей.")
            return False
        self.save()
        return True

    def audit(self):
        files = self.visible()
        keys = [f for f in files if match(f, self.cfg["key_files"])]
        wanted = keys + [f for f in files if f not in keys and match(f, self.cfg["include"])]
        body, sent = self.files_block(wanted, self.cfg["max_context_chars"])
        omitted = [f for f in wanted if f not in sent]
        if omitted:
            self.note(f"В аудит не вошли {len(omitted)} файлов (лимит/кодировка): {', '.join(omitted[:10])}")
            body += "\nНе показаны: " + ", ".join(omitted)
        tasks = self.ask("critic", prompts.audit_prompt(self.spec, "\n".join(files[:2000]), body),
                         prompts.parse_tasks)
        if tasks is None:
            return True
        tasks.sort(key=lambda t: t["prio"])
        self.st["tasks"] = [{"id": i, "status": "pending", **t} for i, t in enumerate(tasks, 1)]
        self.st["phase"] = "patch" if tasks else "done"
        self.save()
        for t in self.st["tasks"]:
            self.note(f"  #{t['id']} {t['prio']} {t['text']}")
        return True

    def patch(self):
        st, task = self.st, self.task()
        if not task:
            st["phase"] = "done"
            self.save()
            return True
        if st["round"] >= self.cfg["max_iterations"]:
            self.drop()
            self.note("Стоп: достигнут max_iterations.")
            return False
        st["round"] += 1
        self.note(f"Задача #{task['id']} {task['prio']}: {task['text']}")
        known = set(self.visible())
        wanted = dict.fromkeys(task["files"] + st["extra"] + st["touched"])
        body, sent = self.files_block([f for f in wanted if f in known])
        prompt = prompts.coder_prompt(self.spec, task, st["feedback"], body)
        if len(prompt) > self.cfg["max_context_chars"]:
            self.note("Внимание: промпт больше max_context_chars, проверь, что сайт принял его целиком.")
        change = self.ask("coder", prompt, prompts.parse_coder)
        if change is None:
            return self.fail("Ответ не по формату.")
        if change["need"]:
            new = [f for f in change["need"] if f in known and f not in sent]
            if not new:
                return self.fail(f"Запрошены недоступные файлы: {change['need']}")
            st["extra"] += new
            self.save()
            return True
        try:
            patch_file = self.dir / f"round_{st['round']}.patch"
            targets, opts = git_ops.validate(self.root, change, sent,
                                             self.cfg["protected"] + [self.spec_rel], patch_file)
            if self.cfg["confirm_apply"]:
                print("Будут изменены:", ", ".join(targets))
                reply = input("y = применить и запустить тесты, иначе напиши причину отказа: ").strip()
                if reply.lower() != "y":
                    return self.fail(f"Отклонено человеком: {reply or 'без причины'}")
            st["touched"] = sorted({*st["touched"], *targets})
            self.save()
            git_ops.write_changes(self.root, change, targets, opts, patch_file)
            diff = git_ops.stage_diff(self.root, st["touched"])
        except (git_ops.GitError, OSError) as e:
            return self.fail(f"Правка не применена: {e}")
        if not diff.strip():
            return self.fail("Правка ничего не меняет.")
        ok, log = self.test()
        if not ok and st["strict"]:
            return self.fail("Тесты/линтер упали:\n" + log[-3800:])
        st.update(phase="review", test_log=log)
        self.save()
        return True

    def review(self):
        st, task = self.st, self.task()
        diff = git_ops.stage_diff(self.root, st["touched"])
        verdict = self.ask("critic", prompts.review_prompt(self.spec, task, diff, st["test_log"]),
                           prompts.parse_verdict)
        if verdict is None:
            return True
        if verdict != "APPROVED":
            return self.fail(verdict)
        git_ops.commit(self.root, st["touched"], f"refactor({task['prio']}): {task['text'][:60]}")
        task["status"] = "done"
        st.update(phase="patch", touched=[], extra=[], feedback="", fails=0, test_log="")
        self.save()
        self.note(f"APPROVED, задача #{task['id']} закоммичена.")
        return True

    def run(self):
        allowed = set(self.st["touched"]) | {self.spec_rel}
        git_ops.check_clean(self.root, allowed)
        if self.st["strict"] is None:
            self.note("Тесты до изменений...")
            ok, log = self.test()
            if not ok and not self.cfg["allow_red_baseline"]:
                raise SystemExit(log + "\nТесты красные ещё до правок: почини или включи allow_red_baseline.")
            git_ops.check_clean(self.root, allowed)
            self.st["strict"] = ok
            self.save()
        steps = {"audit": self.audit, "patch": self.patch, "review": self.review}
        while self.st["phase"] != "done":
            if not steps[self.st["phase"]]():
                return
        failed = [t["id"] for t in self.st["tasks"] if t["status"] == "failed"]
        self.note(f"Готово. Провалены задачи: {failed}" if failed else "Готово: все задачи APPROVED.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--reset", action="store_true", help="откатить текущую задачу и начать с аудита")
    args = parser.parse_args()
    try:
        cfg = json.loads(Path(args.config).read_text("utf-8-sig"))
        Loop(cfg, ClipboardRelay(), args.reset).run()
    except git_ops.GitError as e:
        raise SystemExit(f"Ошибка git: {e}")
    except (Quit, KeyboardInterrupt, EOFError):
        print("\nПауза. Состояние сохранено, запусти снова для продолжения.")


if __name__ == "__main__":
    main()
