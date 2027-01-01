"""Git, безопасное применение правок LLM, откат и запуск тестов."""
import fnmatch
import os
import re
import signal
import stat
import subprocess
from pathlib import Path

BOM = b"\xef\xbb\xbf"
PLACEHOLDER = re.compile(r"^\s*(?:#|//|/\*|<!--)\s*(?:\.\.\.|…)", re.M)
GIT_TIMEOUT = 60


class GitError(RuntimeError):
    pass


def _env(**extra):
    """Переменные, которые гарантируют, что git никогда не ждёт пользователя."""
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",     # не спрашивать логин/пароль
        "GIT_EDITOR": "echo",           # не открывать редактор сообщения коммита
        "GIT_SEQUENCE_EDITOR": "echo",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_ASKPASS": "echo",
        "SSH_ASKPASS": "echo",
        "GIT_SSH_COMMAND": "ssh -oBatchMode=yes -oStrictHostKeyChecking=yes",
        **extra,
    }


def _kill_tree(proc):
    """Завершает процесс и его детей, а не только shell-посредника."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, stdin=subprocess.DEVNULL,
                           check=False, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        # start_new_session=True makes the child pid its process-group id.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def _reap_after_kill(proc):
    """Ограниченно очищает process/pipes после неудачного timeout."""
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def git(root, *args, check=True, timeout=GIT_TIMEOUT):
    """Все вызовы git: без stdin, без диалогов и с таймаутом для всего дерева процессов."""
    root = Path(root).resolve()
    args = tuple(str(arg) for arg in args)
    try:
        proc = subprocess.Popen(
            ["git", "--no-pager", "-c", "core.quotepath=false", "-c", "core.editor=echo",
             "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
             "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, env=_env(), start_new_session=(os.name == "posix"),
        )
    except FileNotFoundError as e:
        if not root.is_dir():
            raise GitError(f"Папка не существует: {root}") from e
        raise GitError("git не найден в PATH") from e
    except OSError as e:
        raise GitError(f"Не удалось запустить git: {e}") from e
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        _kill_tree(proc)
        _reap_after_kill(proc)
        raise GitError(f"git {' '.join(args[:2])}: таймаут {timeout}с") from e
    if check and proc.returncode:
        detail = stderr.decode("utf-8", "replace").strip()
        if not detail:
            detail = stdout.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args[:2])}: {detail or 'код ' + str(proc.returncode)}")
    return proc.returncode, stdout.decode("utf-8", "replace")


def lit(root, *args, **kwargs):
    """git, где пути не трактуются как шаблоны."""
    return git(root, "--literal-pathspecs", *args, **kwargs)


def _check_rel(rel):
    """Возвращает безопасный POSIX-путь либо вызывает GitError.

    Правила одинаковые на POSIX и Windows: модель не должна получить
    возможность обойти проверку сменой разделителя или диска.
    """
    if (not isinstance(rel, str) or not rel or "\\" in rel
            or any(ord(char) < 32 for char in rel)):
        raise GitError(f"недопустимый путь: {rel!r}")
    parts = rel.split("/")
    if (rel.startswith("/") or any(p in ("", ".", "..") for p in parts)
            or ":" in rel or any(p[-1] in ". " for p in parts if p)
            or any(p.lower() in (".git", ".refactor_loop") or p.lower().startswith("git~")
                   for p in parts)):
        raise GitError(f"недопустимый путь: {rel}")
    return rel


def _check_paths(paths):
    if isinstance(paths, (str, bytes)):
        raise GitError("пути должны быть списком, а не одной строкой")
    try:
        return list(dict.fromkeys(_check_rel(p) for p in paths))
    except TypeError as e:
        raise GitError("недопустимый список путей") from e


def _project_path(root, rel):
    """Проверяет также символьные ссылки в родительских каталогах."""
    path = root.joinpath(*_check_rel(rel).split("/"))
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise GitError(f"путь вне проекта: {rel}")
        parent = path.parent
        while parent != root:
            if parent.is_symlink():
                raise GitError(f"путь вне проекта: {rel}")
            parent = parent.parent
    except OSError as e:
        raise GitError(f"не удалось проверить путь {rel}: {e}") from e
    return path


def _patch_path(root, patch_file):
    raw = Path(patch_file)
    if not raw.is_absolute():
        raw = root / raw
    try:
        relative = raw.relative_to(root)
    except ValueError as e:
        raise GitError("файл patch должен находиться внутри проекта") from e
    if not relative.parts or any(part in ("", ".", "..") for part in relative.parts):
        raise GitError("недопустимый путь файла patch")
    if raw.is_symlink():
        raise GitError("файл patch не может быть символической ссылкой")
    parent = raw.parent
    while parent != root:
        if parent.is_symlink():
            raise GitError("файл patch не может иметь символическую ссылку в пути")
        parent = parent.parent
    resolved = raw.resolve()
    if not resolved.is_relative_to(root):
        raise GitError("файл patch должен находиться внутри проекта")
    return resolved


def ls(root):
    return [f for f in git(root, "ls-files", "-z")[1].split("\0") if f]


def read_text(path):
    """None для бинарных и не-UTF-8 файлов: их нельзя безопасно переписывать."""
    try:
        data = Path(path).read_bytes()
        return None if b"\0" in data else data.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def read_project_text(root, rel):
    """Читает текст только из безопасного пути внутри project_path."""
    root = Path(root).resolve()
    return read_text(_project_path(root, rel))


def repo_state(root):
    """'ready' | 'no_head' | 'no_repo' | 'missing_path'."""
    root = Path(root).resolve()
    if not root.is_dir():
        return "missing_path"
    code, out = git(root, "rev-parse", "--show-toplevel", check=False)
    if code or not out.strip():
        return "no_repo"
    try:
        same_root = os.path.samefile(out.strip(), root)
    except OSError:
        same_root = Path(out.strip()).resolve() == root
    if not same_root:
        return "no_repo"  # root внутри чужого репозитория — нужен свой
    code, _ = git(root, "rev-parse", "HEAD", check=False)
    return "ready" if code == 0 else "no_head"


def ensure_exclude(root):
    """Не даём служебным файлам цикла попасть в коммиты."""
    root = Path(root).resolve()
    _, out = git(root, "rev-parse", "--git-path", "info/exclude")
    exclude = Path(out.strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    if exclude.is_symlink() or exclude.parent.is_symlink():
        raise GitError("info/exclude не может быть символической ссылкой")
    exclude.parent.mkdir(parents=True, exist_ok=True)
    old = exclude.read_text("utf-8", errors="replace") if exclude.exists() else ""
    if ".refactor_loop/" not in old:
        exclude.write_text(old.rstrip("\n") + "\n.refactor_loop/\n", "utf-8")


def ensure_identity(root):
    """Локальный автор для первого коммита, если git ещё не настроен."""
    for key, value in (("user.name", "Refactor Loop"), ("user.email", "refactor-loop@localhost")):
        code, out = git(root, "config", "--get", key, check=False)
        if code or not out.strip():
            git(root, "config", "--local", key, value)


def init_repo(root, on_step=None):
    """Однократная настройка: локальный git + снимок для отката. Ничего не спрашивает."""
    root = Path(root).resolve()

    def say(msg):
        if on_step:
            on_step(msg)

    say("  git init ...")
    git(root, "init", "-q")
    ensure_exclude(root)
    ensure_identity(root)
    say("  первый коммит (снимок для отката) ...")
    git(root, "add", "-A")
    # --no-verify: хуки не должны блокировать или зависать на начальном снимке;
    # --allow-empty: работает и для пустого проекта, чтобы HEAD точно существовал.
    git(root, "commit", "-q", "--no-verify", "--allow-empty",
        "-m", "Initial snapshot (refactor-loop)")
    say("  готово.")


def ensure_repo(root):
    root = Path(root).resolve()
    state = repo_state(root)
    if state == "missing_path":
        raise GitError(f"project_path не существует: {root}")
    if state == "no_repo":
        code, out = git(root, "rev-parse", "--show-toplevel", check=False)
        if code == 0 and out.strip():
            try:
                same_root = os.path.samefile(out.strip(), root)
            except OSError:
                same_root = Path(out.strip()).resolve() == root
            if not same_root:
                raise GitError("project_path должен быть корнем git-репозитория")
        raise GitError("Нет git-репозитория с коммитом. Ответь y на первой настройке "
                       "или создай репозиторий и коммит вручную.")
    if state == "no_head":
        raise GitError("В репозитории нет ни одного коммита. Ответь y на первой настройке "
                       "или создай коммит вручную.")
    ensure_exclude(root)
    ensure_identity(root)


def check_clean(root, allowed):
    out = git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")[1]
    allowed = set(_check_paths(allowed))
    dirty = []
    for entry in out.split("\0"):
        if not entry:
            continue
        if len(entry) < 4:
            raise GitError(f"не удалось разобрать git status: {entry!r}")
        rel = entry[3:]
        _check_rel(rel)
        if rel not in allowed:
            dirty.append(rel)
    if dirty:
        raise GitError("есть незакоммиченные изменения (закоммить или добавь в .gitignore): "
                       + ", ".join(dirty[:10]))


def validate(root, change, sent, protected, patch_file):
    """Проверяет всю правку ДО записи. Возвращает (изменяемые пути, опции git apply)."""
    root = Path(root).resolve()
    if not isinstance(change, dict):
        raise GitError("правка должна быть объектом")
    files = change.get("files")
    diff = change.get("diff", "")
    delete = change.get("delete", [])
    if not isinstance(files, dict) or not isinstance(diff, str) or not isinstance(delete, list):
        raise GitError("недопустимый формат правки")
    if not all(isinstance(text, str) for text in files.values()):
        raise GitError("содержимое файла должно быть строкой")
    if not all(isinstance(rel, str) for rel in delete):
        raise GitError("недопустимый путь в правке")
    try:
        sent = set(sent or ())
    except TypeError as e:
        raise GitError("недопустимый список уже видимых файлов") from e

    opts, patched = [], []
    if diff:
        if re.search(r"^GIT binary patch", diff, re.M):
            raise GitError("бинарные diff не поддерживаются; передай текстовый файл")
        if re.search(r"^[ \t]*(?:(?:rename|copy) (?:from|to) |.*mode 120000)", diff, re.M):
            raise GitError("rename/copy/symlink в diff запрещены")
        patch_file = _patch_path(root, patch_file)
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        # Git expects LF in a patch even when the target file uses CRLF.
        normalized_diff = diff.replace("\r\n", "\n").replace("\r", "\n")
        added_lines = "\n".join(
            line[1:] for line in normalized_diff.splitlines()
            if line.startswith("+") and not line.startswith("+++ ")
        )
        if PLACEHOLDER.search(added_lines):
            raise GitError("код заменён многоточием в diff")
        patch_file.write_bytes(normalized_diff.encode("utf-8"))
        strip = "-p1" if re.search(r"^(?:--- a/|\+\+\+ b/)", normalized_diff, re.M) else "-p0"
        opts = [strip, "--recount", "--ignore-whitespace", "--whitespace=nowarn"]
        out = git(root, "apply", "--numstat", "-z", *opts, str(patch_file))[1]
        for rec in out.split("\0"):
            if not rec:
                continue
            fields = rec.split("\t", 2)
            if len(fields) != 3 or not fields[2]:
                raise GitError(f"не удалось определить путь в diff: {rec!r}")
            patched.append(fields[2])

    whole = [*files, *delete]
    if set(whole) & set(patched):
        raise GitError("один файл изменён двумя способами")
    targets = whole + patched
    if not targets:
        raise GitError("нет изменяемых файлов")
    targets = _check_paths(targets)
    if len(targets) != len(whole) + len(patched):
        raise GitError("один файл указан несколько раз")

    tracked = set(ls(root))
    for rel in targets:
        _check_rel(rel)
        path = _project_path(root, rel)
        # Защита относится и к новым файлам, а не только к уже существующим.
        if any(fnmatch.fnmatch(rel, pattern) for pattern in protected):
            raise GitError(f"защищённый файл: {rel}")
        if path.exists():
            if not path.is_file():
                raise GitError(f"ожидался файл, а не каталог: {rel}")
            if rel not in tracked:
                raise GitError(f"файл не отслеживается git: {rel}")
            if rel not in sent:
                raise GitError(f"кодер не видел этот файл, правка запрещена: {rel}")
        elif git(root, "check-ignore", "-q", "--no-index", "--", rel, check=False)[0] == 0:
            raise GitError(f"путь попадает в .gitignore: {rel}")
        if rel in files:
            old = (read_text(path) or "") if path.exists() else ""
            if len(PLACEHOLDER.findall(files[rel])) > len(PLACEHOLDER.findall(old)):
                raise GitError(f"код заменён многоточием: {rel}")
    if diff:
        git(root, "apply", "--check", *opts, str(patch_file))
    return targets, opts


def write_changes(root, change, targets, opts, patch_file):
    """Пишет правку, сохраняя BOM и CRLF исходных файлов."""
    root = Path(root).resolve()
    targets = _check_paths(targets)
    if change.get("diff"):
        patch_file = _patch_path(root, patch_file)
    styles = {}
    for rel in targets:
        path = _project_path(root, rel)
        if path.is_file():
            data = path.read_bytes()
            styles[rel] = (data.startswith(BOM), b"\r\n" in data)
    if change.get("diff"):
        git(root, "apply", *opts, str(patch_file))
    for rel in change.get("delete", []):
        _project_path(root, rel).unlink(missing_ok=True)
    for rel in targets:
        path = _project_path(root, rel)
        if rel in change.get("files", {}):
            text = change["files"][rel]
        elif rel in styles and path.is_file():
            text = read_text(path)
        else:
            continue
        if text is None:
            continue
        if not isinstance(text, str):
            raise GitError(f"содержимое файла должно быть строкой: {rel}")
        # Не допускаем двойной BOM или \r\r\n при повторной записи.
        text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        bom, crlf = styles.get(rel, (False, False))
        if crlf:
            text = text.replace("\n", "\r\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((BOM if bom else b"") + text.encode("utf-8"))


def stage_diff(root, paths):
    root = Path(root).resolve()
    paths = _check_paths(paths)
    if not paths:
        return ""
    tracked = set(ls(root))
    present = [p for p in paths if p in tracked or _project_path(root, p).exists()]
    if present:
        lit(root, "add", "-A", "--", *present)
    return lit(root, "diff", "--cached", "--no-ext-diff", "--no-renames", "HEAD", "--", *paths)[1]


def commit(root, paths, message):
    root = Path(root).resolve()
    paths = _check_paths(paths)
    if not paths:
        raise GitError("нечего коммитить")
    names = lit(root, "diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD", "--", *paths)[1]
    paths = _check_paths(n for n in names.split("\0") if n)
    if not paths:
        raise GitError("нечего коммитить")
    # Коммитим именно индекс, а не working tree: git commit -- <path>
    # может взять более свежее, но ещё не проверенное критиком содержимое.
    staged = _check_paths(n for n in lit(
        root, "diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD")[1].split("\0") if n)
    if set(staged) - set(paths):
        raise GitError("в индексе есть посторонние изменения: " + ", ".join(sorted(set(staged) - set(paths))))
    unstaged = _check_paths(n for n in lit(
        root, "diff", "--name-only", "-z", "--no-ext-diff", "--no-renames")[1].split("\0") if n)
    untracked = _check_paths(n for n in git(
        root, "ls-files", "--others", "--exclude-standard", "-z")[1].split("\0") if n)
    if unstaged or untracked:
        raise GitError("рабочее дерево изменилось после staging; повтори подготовку diff: "
                       + ", ".join((unstaged + untracked)[:10]))
    # --no-verify: хуки не должны зависать или требовать ввода во время цикла.
    lit(root, "commit", "-q", "--no-verify", "-m", message)


def rollback(root, paths):
    root = Path(root).resolve()
    paths = _check_paths(paths)
    if not paths:
        return
    lit(root, "reset", "-q", "HEAD", "--", *paths)
    for rel in paths:
        path = _project_path(root, rel)
        if git(root, "cat-file", "-e", f"HEAD:{rel}", check=False)[0] == 0:
            lit(root, "checkout", "-q", "HEAD", "--", rel)
        else:
            path.unlink(missing_ok=True)


def capture_files(root, paths):
    """Снимок содержимого и прав файлов для транзакционного отката правки."""
    root = Path(root).resolve()
    snapshot = {}
    for rel in _check_paths(paths):
        path = _project_path(root, rel)
        if path.is_symlink():
            raise GitError(f"символическая ссылка не поддерживается: {rel}")
        if path.exists():
            if not path.is_file():
                raise GitError(f"ожидался файл, а не каталог: {rel}")
            snapshot[rel] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        else:
            snapshot[rel] = None
    return snapshot


def restore_files(root, snapshot, stage_paths=()):
    """Восстанавливает файлы и индекс после неудачной попытки применения."""
    root = Path(root).resolve()
    if not isinstance(snapshot, dict):
        raise GitError("некорректный снимок файлов")
    paths = _check_paths(snapshot)
    stage_paths = _check_paths(stage_paths)
    for rel in paths:
        saved = snapshot[rel]
        path = _project_path(root, rel)
        if saved is None:
            path.unlink(missing_ok=True)
        else:
            if not isinstance(saved, tuple) or len(saved) != 2:
                raise GitError(f"некорректный снимок файла: {rel}")
            data, mode = saved
            if not isinstance(data, bytes) or not isinstance(mode, int):
                raise GitError(f"некорректный снимок файла: {rel}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
    if paths:
        lit(root, "reset", "-q", "HEAD", "--", *paths)
    if stage_paths:
        stage_diff(root, stage_paths)


def run_tests(root, command, timeout, log_file):
    root = Path(root).resolve()
    if command is not None and not isinstance(command, str):
        raise GitError("test_command должен быть строкой")
    env = _env(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    empty = not command or not command.strip()
    prefix = f"$ {command}" if not empty else "$ (тесты не заданы)"
    log_file = Path(log_file)
    if not log_file.is_absolute():
        log_file = root / log_file
    try:
        relative_log = log_file.relative_to(root)
    except ValueError as e:
        raise GitError("файл лога тестов должен находиться внутри проекта") from e
    if not relative_log.parts or any(part in ("", ".", "..") for part in relative_log.parts):
        raise GitError("недопустимый путь файла лога тестов")
    if not log_file.resolve().is_relative_to(root):
        raise GitError("файл лога тестов должен находиться внутри проекта")
    parent = log_file.parent
    while parent != root:
        if parent.is_symlink():
            raise GitError("файл лога тестов не может иметь символическую ссылку в пути")
        parent = parent.parent
    if log_file.is_symlink():
        raise GitError("файл лога тестов не может быть символической ссылкой")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    if empty:
        Path(log_file).write_text(prefix + "\nexit=0\n", "utf-8")
        return True, prefix + "\nexit=0\n"
    try:
        with open(log_file, "wb") as out:
            proc = subprocess.Popen(
                command, shell=True, cwd=root, env=env, stdout=out,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=(os.name == "posix"),
            )
            try:
                code = proc.wait(timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                _reap_after_kill(proc)
                code = "timeout"
    except OSError as e:
        raise GitError(f"Не удалось запустить тесты: {e}") from e
    text = log_file.read_bytes().decode("utf-8", "replace")
    return code == 0, f"{prefix}\nexit={code}\n{text[-8000:]}"
