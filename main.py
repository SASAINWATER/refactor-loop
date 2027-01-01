#!/usr/bin/env python3
"""Цикл «Кодер + Критик»: AUDIT -> PATCH -> REVIEW."""
import argparse
import fnmatch
import json
import math
import os
import sys
import time
from pathlib import Path

import git_ops
import prompts
from relay import Provider, ProviderError, prompt_input
from web_relay import WebProvider

DEFAULTS = {
    "spec_file": "SPEC.md",
    "test_command": "",
    "test_timeout_sec": 600,
    "max_iterations": 30,
    "max_fails_per_task": 2,
    "max_context_chars": 80000,
    "confirm_apply": True,
    "allow_red_baseline": False,
    "allow_missing_spec": False,
    "key_files": [],
    "include": ["*.py", "*.js", "*.ts", "*.tsx", "*.jsx", "*.cs", "*.go", "*.java", "*.rs"],
    "exclude": [".env*", "*/.env*", "*.env", "*.pem", "*.key", "*secret*", "*credential*",
                "*-lock.json", "*.min.js"],
    "protected": ["tests/*", "*/tests/*", "test_*", "*/test_*", "*.test.*", "*.spec.*"],
}

STEPS = ("audit", "patch", "review", "done")
# Не даём бесконечному циклу на битом ответе модели. None по-прежнему означает
# явную паузу провайдера, а не ошибку формата.
MAX_ANSWER_ATTEMPTS = 3
DEFAULT_SPEC = """Исправляй только ошибки и точечные багфиксы. Не добавляй новые фичи,
не меняй публичные API и UX, не ослабляй тесты. Сохраняй существующие инварианты проекта."""


def match(path, patterns):
    return any(fnmatch.fnmatch(path, p) for p in patterns)


def load_config(path, missing_ok=False):
    try:
        raw = Path(path).read_text("utf-8-sig")
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise SystemExit(f"Файл конфига не найден: {path}")
    except (OSError, UnicodeError, ValueError) as e:
        raise SystemExit(f"Не удалось прочитать конфиг {path}: {e}")
    def no_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"дубликат ключа {key!r}")
            result[key] = value
        return result

    try:
        cfg = json.loads(raw, object_pairs_hook=no_duplicate_keys)
    except ValueError as e:
        raise SystemExit(f"Ошибка JSON в конфиге {path}: {e}")
    if not isinstance(cfg, dict):
        raise SystemExit("Конфиг должен быть JSON-объектом.")
    return cfg


def validate_config(cfg):
    """Проверяет типы до того, как они попадут в pathlib/subprocess/state."""
    if not isinstance(cfg, dict):
        raise SystemExit("Конфиг должен быть JSON-объектом.")
    unknown = set(cfg) - set(DEFAULTS) - {"project_path"}
    if unknown:
        raise SystemExit("Неизвестные ключи конфига: " + ", ".join(sorted(map(str, unknown))))
    if "project_path" in cfg and not isinstance(cfg["project_path"], (str, os.PathLike)):
        raise SystemExit("project_path должен быть строкой с путём.")
    try:
        project_path = os.fspath(cfg.get("project_path", "."))
    except (OSError, TypeError, ValueError) as e:
        raise SystemExit(f"project_path должен быть строкой с путём: {e}")
    if not isinstance(project_path, str):
        raise SystemExit("project_path должен быть строкой с путём.")
    if not project_path.strip():
        raise SystemExit("project_path не может быть пустым.")
    if any(ord(char) < 32 for char in project_path):
        raise SystemExit("project_path не может содержать управляющие символы.")
    spec = cfg.get("spec_file", "SPEC.md")
    if not isinstance(spec, str) or not spec.strip():
        raise SystemExit("spec_file должен быть непустой строкой.")
    if any(ord(char) < 32 for char in spec):
        raise SystemExit("spec_file не может содержать управляющие символы.")
    if spec != spec.strip():
        raise SystemExit("spec_file не должен начинаться или заканчиваться пробелом.")
    # Нормализуем оба разделителя ещё до работы с pathlib: на POSIX
    # обратный слеш иначе незаметно становится обычным символом имени.
    spec = spec.replace("\\", "/")
    while spec.startswith("./"):
        spec = spec[2:]
    spec_path = Path(spec)
    parts = spec.split("/")
    if (not spec or spec.startswith("/") or spec_path.is_absolute() or ":" in spec
            or any(part in ("", ".", "..") for part in parts)
            or any(part[-1] in ". " for part in parts if part)
            or any(part.lower() in (".git", ".refactor_loop") for part in parts)):
        raise SystemExit("spec_file должен быть относительным путём внутри проекта.")
    if spec_path == Path("."):
        raise SystemExit("spec_file должен указывать на файл, а не на каталог.")
    cfg["spec_file"] = spec_path.as_posix()
    if "test_command" in cfg and not isinstance(cfg["test_command"], str):
        raise SystemExit("test_command должен быть строкой (пустая строка отключает тесты).")
    if isinstance(cfg.get("test_command"), str) and "\0" in cfg["test_command"]:
        raise SystemExit("test_command не может содержать NUL.")
    for key in ("confirm_apply", "allow_red_baseline", "allow_missing_spec"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise SystemExit(f"{key} должен быть true или false.")
    for key in ("max_iterations", "max_fails_per_task", "max_context_chars"):
        if key in cfg and (not isinstance(cfg[key], int) or isinstance(cfg[key], bool) or cfg[key] <= 0):
            raise SystemExit(f"{key} должен быть положительным целым числом.")
    if "test_timeout_sec" in cfg and (
            not isinstance(cfg["test_timeout_sec"], (int, float))
            or isinstance(cfg["test_timeout_sec"], bool) or cfg["test_timeout_sec"] <= 0
            or (isinstance(cfg["test_timeout_sec"], float)
                and not math.isfinite(cfg["test_timeout_sec"]))):
        raise SystemExit("test_timeout_sec должен быть конечным положительным числом.")
    for key in ("key_files", "include", "exclude", "protected"):
        if key in cfg and (not isinstance(cfg[key], list)
                           or not all(isinstance(item, str) and item
                                      and not any(ord(char) < 32 for char in item)
                                      for item in cfg[key])):
            raise SystemExit(f"{key} должен быть списком непустых строк без управляющих символов.")
    return cfg


def resolve_config(cfg, config_path):
    """project_path по умолчанию — папка конфига; относительный путь — от неё же."""
    validate_config(cfg)
    base = Path(config_path).resolve().parent
    raw = cfg.get("project_path")
    try:
        p = Path(raw).expanduser() if raw is not None else base
        if not p.is_absolute():
            p = base / p
        cfg["project_path"] = str(p.resolve())
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        raise SystemExit(f"Некорректный project_path: {e}")
    return cfg


def first_setup(root, auto=False):
    """Первая настройка (один раз): создаёт локальный git без зависания."""
    state = git_ops.repo_state(root)
    if state == "ready":
        return True
    print("\nПервая настройка (один раз)", flush=True)
    if state == "missing_path":
        print(f"Папка проекта не найдена: {root}", flush=True)
        return False
    if state == "no_head":
        print("Git-репозиторий есть, но в нём нет коммитов.", flush=True)
    if auto:
        # --auto означает явное согласие на автоматическое создание снимка.
        answer = "y"
    else:
        question = "Нет git с коммитом. Создать локально (нужно для отката)? [y/N]: "
        try:
            answer = prompt_input(question).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nОтмена настройки.", flush=True)
            return False
    if answer not in ("y", "yes", "д", "да"):
        print("Отказ. Создай git-репозиторий с коммитом вручную и запусти снова.", flush=True)
        return False
    try:
        git_ops.init_repo(root, on_step=lambda m: print(m, flush=True))
    except (git_ops.GitError, OSError) as e:
        print(f"Не удалось создать локальный git: {e}", flush=True)
        return False
    print("Локальный git с начальным коммитом создан.", flush=True)
    return True


def fresh_state():
    return {"phase": "audit", "round": 0, "tasks": [], "strict": None, "fails": 0,
            "feedback": "", "touched": [], "extra": [], "test_log": ""}


def unsafe_path(p):
    """Проверка относительного пути одинаково на POSIX и Windows."""
    if (not isinstance(p, str) or not p or "\\" in p
            or any(ord(char) < 32 for char in p)):
        return True
    normalized = p.replace("\\", "/")
    parts = normalized.split("/")
    return (Path(normalized).is_absolute() or ":" in normalized
            or any(part in ("", ".", "..") for part in parts)
            or any(part[-1] in ". " for part in parts if part)
            or any(part.lower() in (".git", ".refactor_loop") for part in parts))


def validate_state(st):
    """Не даём повреждённому state.json вызвать TypeError в середине цикла."""
    def bad(message):
        raise SystemExit(f"Некорректный state.json: {message}. Удали его или запусти с --reset.")

    if not isinstance(st, dict):
        bad("state должен быть объектом")
    if st.get("phase") not in STEPS:
        bad("неизвестная фаза")
    for key in ("round", "fails"):
        if not isinstance(st.get(key), int) or isinstance(st.get(key), bool) or st[key] < 0:
            bad(f"{key} должен быть неотрицательным целым числом")
    if st.get("strict") is not None and not isinstance(st.get("strict"), bool):
        bad("strict должен быть true, false или null")
    for key in ("feedback", "test_log"):
        if not isinstance(st.get(key), str):
            bad(f"{key} должен быть строкой")
    for key in ("touched", "extra"):
        values = st.get(key)
        if not isinstance(values, list) or not all(isinstance(p, str) for p in values):
            bad(f"{key} должен быть списком путей")
        for p in values:
            if unsafe_path(p):
                bad(f"недопустимый путь в {key}: {p!r}")
    tasks = st.get("tasks")
    if not isinstance(tasks, list):
        bad("tasks должен быть списком")
    ids = set()
    for task in tasks:
        if not isinstance(task, dict):
            bad("каждая задача должна быть объектом")
        if task.get("status") not in ("pending", "done", "failed"):
            bad("неизвестный статус задачи")
        if (not isinstance(task.get("id"), int) or isinstance(task.get("id"), bool)
                or task["id"] <= 0 or task["id"] in ids
                or task.get("prio") not in ("P0", "P1", "P2")
                or not isinstance(task.get("text"), str) or not task["text"].strip()
                or not isinstance(task.get("files"), list) or not task["files"]
                or not all(isinstance(p, str) and p for p in task["files"])
                or len(set(task["files"])) != len(task["files"])):
            bad("поля задачи имеют неверный тип или значения")
        ids.add(task["id"])
        for p in task["files"]:
            if unsafe_path(p):
                bad(f"недопустимый путь задачи: {p!r}")
    if st["phase"] == "done" and any(t["status"] == "pending" for t in tasks):
        bad("нельзя завершить цикл с pending-задачей")
    if st["phase"] in ("audit", "done") and (st["touched"] or st["extra"]):
        bad("в фазе audit/done не должно быть touched/extra")
    if st["phase"] == "review" and not st["touched"]:
        bad("в фазе review должны быть изменения")


class Loop:
    def __init__(self, cfg: dict, provider: Provider, reset: bool = False):
        if not isinstance(cfg, dict):
            raise SystemExit("Конфиг должен быть JSON-объектом.")
        self.cfg = {**DEFAULTS, **cfg}
        self.cfg.setdefault("project_path", ".")
        validate_config(self.cfg)
        try:
            self.root = Path(self.cfg["project_path"]).expanduser().resolve()
        except (OSError, RuntimeError, TypeError, ValueError) as e:
            raise SystemExit(f"Некорректный project_path: {e}")
        self.provider = provider
        git_ops.ensure_repo(self.root)
        self.dir = self.root / ".refactor_loop"
        if self.dir.is_symlink() or (self.dir.exists() and not self.dir.is_dir()):
            raise SystemExit(".refactor_loop должен быть обычным каталогом, не ссылкой или файлом")
        self.dir.mkdir(exist_ok=True)
        self.spec_rel = self.cfg["spec_file"]
        spec_path = self.root / self.spec_rel
        if not spec_path.resolve().is_relative_to(self.root):
            raise SystemExit("spec_file должен находиться внутри project_path")
        self.spec = git_ops.read_text(spec_path)
        if self.spec is None:
            if self.cfg.get("allow_missing_spec") and not spec_path.exists():
                self.spec = DEFAULT_SPEC
            else:
                raise SystemExit(f"Не найден (или не UTF-8) файл спецификации: {self.spec_rel}")
        self.state_file = self.dir / "state.json"
        self._service_path(self.state_file)
        if reset and self.state_file.exists():
            try:
                old = json.loads(self.state_file.read_text("utf-8"))
                touched = old.get("touched", []) if isinstance(old, dict) else []
                if not isinstance(touched, list) or not all(isinstance(p, str) for p in touched):
                    touched = []
                # Не позволяем повреждённому state.json выйти за пределы проекта
                # или откатить защищённый SPEC/тесты.
                touched = [p for p in touched if not unsafe_path(p)]
                self._check_touched(touched)
            except (OSError, ValueError):
                touched = []
            git_ops.rollback(self.root, touched)
            os.replace(self.state_file, self.dir / f"state.{time.time_ns()}.json")
        if self.state_file.exists():
            try:
                loaded = json.loads(self.state_file.read_text("utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("state.json должен быть объектом")
            except (OSError, ValueError) as e:
                backup = self.dir / f"state.broken.{time.time_ns()}.json"
                os.replace(self.state_file, backup)
                print(f"Повреждён state.json ({e}), сохранён в {backup.name}. Начинаю заново.", flush=True)
                loaded = {}
            self.st = {**fresh_state(), **loaded}
            validate_state(self.st)
            self._check_touched(self.st["touched"])
        else:
            self.st = fresh_state()
        self.save()

    def _service_path(self, path):
        """Запрещает symlink/at-path escape в каталоге служебных файлов."""
        if self.dir.is_symlink() or not self.dir.is_dir():
            raise OSError(".refactor_loop должен быть обычным каталогом")
        path = Path(path)
        if path.is_symlink() or not path.resolve().is_relative_to(self.dir.resolve()):
            raise OSError(f"небезопасный служебный путь: {path}")
        return path

    def _check_touched(self, paths):
        """State не должен разрешать откат или коммит защищённых файлов."""
        for path in paths:
            if unsafe_path(path):
                raise SystemExit(f"Некорректный путь в state.json: {path!r}")
            if path == self.spec_rel or match(path, self.cfg["protected"]):
                raise SystemExit(f"Защищённый файл не может быть в touched: {path}")

    def save(self):
        tmp = self._service_path(self.dir / "state.tmp")
        state_file = self._service_path(self.state_file)
        tmp.write_text(json.dumps(self.st, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, state_file)

    def log(self, name, text):
        path, i = self.dir / name, 2
        while True:
            self._service_path(path)
            if not path.exists():
                break
            path = self.dir / f"{Path(name).stem}.{i}{Path(name).suffix}"
            i += 1
        path.write_text(text, "utf-8")

    def note(self, message):
        print(message, flush=True)
        log_path = self._service_path(self.dir / "loop.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} r{self.st['round']} {message}\n")

    def visible(self):
        return [f for f in git_ops.ls(self.root)
                if f != self.spec_rel and not match(f, self.cfg["exclude"])]

    def files_block(self, paths, limit=None):
        chunks, sent, size = [], set(), 0
        for rel in paths:
            try:
                text = git_ops.read_project_text(self.root, rel)
            except git_ops.GitError as e:
                self.note(f"Пропущен небезопасный путь: {e}")
                continue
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
        for attempt in range(1, MAX_ANSWER_ATTEMPTS + 1):
            attempt_prompt = prompt
            if attempt > 1:
                attempt_prompt += (
                    "\n\n## Техническое повторение\nПредыдущий ответ не соответствовал "
                    "формату. Верни только формат, указанный в системной инструкции, "
                    "без пояснений и ручных действий."
                )
            self.log(f"round_{n}_{role}_prompt.md", attempt_prompt)
            answer = self.provider.ask(role, attempt_prompt)
            if answer is None:
                return None
            if not isinstance(answer, str):
                print(f"Провайдер вернул не текст; попытка {attempt}/"
                      f"{MAX_ANSWER_ATTEMPTS}.", flush=True)
                continue
            self.log(f"round_{n}_{role}_response.md", answer)
            try:
                result = parse(answer)
            except (TypeError, ValueError, UnicodeError) as e:
                print(f"Ответ модели не разобран ({e}); запрос повторяется автоматически.", flush=True)
                continue
            if result is not None:
                return result
            print(f"Формат не распознан или ответ обрезан; попытка {attempt}/"
                  f"{MAX_ANSWER_ATTEMPTS}.", flush=True)
        print("Не удалось получить ответ в нужном формате. Состояние сохранено; "
              "запуск можно повторить.", flush=True)
        return None

    def test(self):
        log_file = self.dir / f"round_{self.st['round']}_tests.log"
        return git_ops.run_tests(self.root, self.cfg["test_command"],
                                 self.cfg["test_timeout_sec"], log_file)

    def drop(self):
        self._check_touched(self.st["touched"])
        git_ops.rollback(self.root, self.st["touched"])
        self.st.update(phase="patch", touched=[], extra=[], feedback="", fails=0, test_log="")
        self.save()

    def fail(self, reason):
        self.note(f"Неудача: {reason}")
        self.st.update(fails=self.st["fails"] + 1, feedback=reason[-4000:], phase="patch")
        if self.st["fails"] >= self.cfg["max_fails_per_task"]:
            task = self.task()
            self.drop()
            if task is not None:
                task["status"] = "failed"
            self.save()
            self.note("Стоп: лимит неудач подряд, изменения задачи откачены. "
                      "Повторный запуск перейдёт к следующей.")
            return False
        self.save()
        return True

    def audit(self):
        if self.st["touched"] or self.st["extra"]:
            self.drop()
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
            return False  # пауза по запросу пользователя, не переспрашивать бесконечно
        tasks.sort(key=lambda t: t["prio"])
        new_tasks = [{"id": i, "status": "pending", **t} for i, t in enumerate(tasks, 1)]
        try:
            validate_state({**fresh_state(), "phase": "patch", "tasks": new_tasks})
        except SystemExit:
            self.note("Критик вернул некорректные задачи; состояние сохранено.")
            return False
        self.st["tasks"] = new_tasks
        self.st["phase"] = "patch" if tasks else "done"
        self.save()
        for t in self.st["tasks"]:
            self.note(f"  #{t['id']} {t['prio']} {t['text']}")
        return True

    def patch(self):
        st, task = self.st, self.task()
        if not task:
            if st["touched"] or st["extra"]:
                self.drop()
            st["phase"] = "done"
            self.save()
            return True
        if st["round"] >= self.cfg["max_iterations"]:
            task = self.task()
            self.drop()
            if task is not None:
                task["status"] = "failed"
            # Не оставляем следующий запуск с тем же исчерпанным лимитом.
            st["round"] = 0
            self.save()
            self.note("Стоп: достигнут max_iterations. Текущая задача откачена; "
                      "повторный запуск продолжит со следующей.")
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
        prev_touched = list(st["touched"])
        patch_file = self.dir / f"round_{st['round']}.patch"
        try:
            targets, opts = git_ops.validate(self.root, change, sent,
                                             self.cfg["protected"] + [self.spec_rel], patch_file)
        except (git_ops.GitError, OSError) as e:
            # validate ничего не меняет в рабочем дереве; предыдущую попытку трогать не нужно
            return self.fail(f"Правка не применена: {e}")
        if self.cfg["confirm_apply"]:
            print("Будут изменены:", ", ".join(targets), flush=True)
            reply = prompt_input("y = применить и запустить тесты, иначе напиши причину отказа: ").strip()
            if reply.lower() != "y":
                return self.fail(f"Отклонено человеком: {reply or 'без причины'}")

        paths = sorted({*prev_touched, *targets})
        self._check_touched(paths)
        snapshot = None
        try:
            snapshot = git_ops.capture_files(self.root, paths)
            before_diff = git_ops.stage_diff(self.root, prev_touched)
            st["touched"] = paths
            self.save()
            git_ops.write_changes(self.root, change, targets, opts, patch_file)
            diff = git_ops.stage_diff(self.root, paths)
        except (git_ops.GitError, OSError) as e:
            if snapshot is not None:
                try:
                    git_ops.restore_files(self.root, snapshot, prev_touched)
                    st["touched"] = prev_touched
                    self.save()
                except (git_ops.GitError, OSError) as restore_error:
                    # Сохраняем все потенциально затронутые пути, чтобы следующий запуск
                    # не потерял информацию о восстановлении.
                    st["touched"] = paths
                    self.save()
                    return self.fail(f"Правка не применена: {e}; откат также не удался: {restore_error}")
            return self.fail(f"Правка не применена: {e}")
        if diff == before_diff or not diff.strip():
            # Сравниваем с diff предыдущей попытки, а не только с пустым diff:
            # иначе повторная правка могла бы быть закоммичена как успешная.
            # Пустой итоговый diff также нельзя отправлять в commit.
            try:
                git_ops.restore_files(self.root, snapshot, prev_touched)
                st["touched"] = prev_touched
                self.save()
            except (git_ops.GitError, OSError) as restore_error:
                st["touched"] = paths
                self.save()
                return self.fail(f"Правка ничего не меняет; откат не удался: {restore_error}")
            return self.fail("Правка ничего не меняет.")
        try:
            ok, log = self.test()
        except (git_ops.GitError, OSError) as e:
            return self.fail(f"Не удалось запустить тесты: {e}")
        if not ok:
            # allow_red_baseline разрешает начать с красными тестами, но не отменяет
            # проверку после правки: красный результат всё равно отправляем кодеру.
            return self.fail("Тесты/линтер упали:\n" + log[-3800:])
        st.update(phase="review", test_log=log)
        self.save()
        return True

    def review(self):
        st, task = self.st, self.task()
        if not task:
            self.drop()
            return True
        if not st["touched"]:
            return self.fail("Нет изменений для review")
        self._check_touched(st["touched"])
        try:
            diff = git_ops.stage_diff(self.root, st["touched"])
        except (git_ops.GitError, OSError) as e:
            return self.fail(f"Не удалось подготовить diff для review: {e}")
        if not diff.strip():
            return self.fail("Нет изменений для review")
        verdict = self.ask("critic", prompts.review_prompt(self.spec, task, diff, st["test_log"]),
                           prompts.parse_verdict)
        if verdict is None:
            return False  # пауза, не крутим бесконечный цикл
        if verdict != "APPROVED":
            return self.fail(verdict)
        try:
            git_ops.commit(self.root, st["touched"], f"refactor({task['prio']}): {task['text'][:60]}")
        except (git_ops.GitError, OSError) as e:
            return self.fail(f"Коммит не выполнен: {e}")
        task["status"] = "done"
        st.update(phase="patch", touched=[], extra=[], feedback="", fails=0, test_log="")
        self.save()
        self.note(f"APPROVED, задача #{task['id']} закоммичена.")
        return True

    def run(self):
        # SPEC защищён так же, как и при применении правки; не разрешаем молча
        # коммитить или тестировать посторонние незакоммиченные его изменения.
        self._check_touched(self.st["touched"])
        allowed = set(self.st["touched"])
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
            step = steps.get(self.st["phase"])
            if step is None:
                raise SystemExit(f"Неизвестная фаза: {self.st['phase']}")
            if not step():
                return
        failed = [t["id"] for t in self.st["tasks"] if t["status"] == "failed"]
        self.note(f"Готово. Провалены задачи: {failed}" if failed else "Готово: все задачи APPROVED.")


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--reset", action="store_true", help="откатить текущую задачу и начать с аудита")
    parser.add_argument(
        "--setup-only", action="store_true",
        help="выполнить только первичную Git-настройку, без запуска ИИ",
    )
    parser.add_argument(
        "--auto", action="store_true",
        help="простой автоматический цикл: текущая папка, встроенная SPEC, без подтверждений",
    )
    args = parser.parse_args()
    provider = None
    try:
        cfg = load_config(args.config, missing_ok=args.auto or args.setup_only)
        resolve_config(cfg, args.config)
        if args.auto:
            cfg["confirm_apply"] = False
            cfg["allow_missing_spec"] = True
            # При отсутствующем config.json resolve_config уже выбрал текущую
            # папку. Не подставляем её при опечатке в явно заданном project_path:
            # это могло бы изменить чужой проект вместо сообщения об ошибке.
        # Сначала завершаем явно запрошенную Git-настройку. Иначе отсутствие
        # Playwright могло бы помешать создать начальный коммит после ответа y.
        if not first_setup(cfg["project_path"], auto=args.auto):
            return
        if args.setup_only:
            return
        provider = WebProvider()
        Loop(cfg, provider, args.reset).run()
    except ProviderError as e:
        raise SystemExit(f"Ошибка ИИ: {e}")
    except git_ops.GitError as e:
        raise SystemExit(f"Ошибка git: {e}")
    except OSError as e:
        raise SystemExit(f"Ошибка файловой системы: {e}")
    except (KeyboardInterrupt, EOFError):
        print("\nПауза. Состояние сохранено, запусти снова для продолжения.", flush=True)
    finally:
        if provider is not None:
            close = getattr(provider, "close", None)
            if close is not None:
                close()


if __name__ == "__main__":
    main()
