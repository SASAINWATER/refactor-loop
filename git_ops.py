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
        "GIT_PAGER": "echo",
        "GIT_ASKPASS": "echo",
        "SSH_ASKPASS": "echo",
        **extra,
    }


def _kill_tree(proc):
    """Завершает процесс и его детей, а не только shell-посредника."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, stdin=subprocess.DEVNULL)
        except OSError:
            pass
    else:
        # start_new_session=True makes the child pid its process-group id.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def git(root, *args, check=True, timeout=GIT_TIMEOUT):
    """Все вызовы git: без stdin, без диалогов и с таймаутом для всего дерева процессов."""
    root = Path(root).resolve()
    args = tuple(str(arg) for arg in args)
    try:
        proc = subprocess.Popen(
            ["git", "-c", "core.quotepath=false", "-c", "core.editor=echo",
             "-c", "commit.gpgSign=false", *args],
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
        proc.communicate()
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


def ls(root):
    return [f for f in git(root, "ls-files", "-z")[1].split("\0") if f]


def read_text(path):
    """None для бинарных и не-UTF-8 файлов: их нельзя безопасно переписывать."""
    try:
        data = Path(path).read_bytes()
        return None if b"\0" in data else data.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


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


def check_clean(root, allowed):
    out = git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")[1]
    allowed = {str(p) for p in allowed}
    dirty = [e[3:] for e in out.split("\0") if e and e[3:] not in allowed]
    if dirty:
        raise GitError("есть незакоммиченные изменения (закоммить или добавь в .gitignore): "
                       + ", ".join(dirty[:10]))


def validate(root, change, sent, protected, patch_file):
    """Проверяет всю правку ДО записи. Возвращает (изменяемые пути, опции git apply)."""
    root = Path(root).resolve()
    diff, opts, patched = change["diff"], [], []
    if diff:
        if re.search(r"^(?:(?:rename|copy) (?:from|to) |.*mode 120000)", diff, re.M):
            raise GitError("rename/copy/symlink в diff запрещены")
        patch_file = Path(patch_file)
        if not patch_file.is_absolute():
            patch_file = root / patch_file
        patch_file.parent.mkdir(parents=True, exist_ok=True)
        patch_file.write_bytes(diff.encode("utf-8"))
        strip = "-p1" if re.search(r"^(?:--- a/|\+\+\+ b/)", diff, re.M) else "-p0"
        opts = [strip, "--recount", "--ignore-whitespace", "--whitespace=nowarn"]
        out = git(root, "apply", "--numstat", "-z", *opts, str(patch_file))[1]
        for rec in out.split("\0"):
            fields = rec.split("\t", 2)
            if len(fields) == 3 and fields[2]:
                patched.append(fields[2])
        git(root, "apply", "--check", *opts, str(patch_file))
    whole = [*change["files"], *change["delete"]]
    if any(not isinstance(rel, str) or not rel for rel in [*whole, *patched]):
        raise GitError("недопустимый путь в правке")
    if set(whole) & set(patched):
        raise GitError("один файл изменён двумя способами")
    targets = whole + patched
    if not targets:
        raise GitError("нет изменяемых файлов")
    if len(set(targets)) != len(targets):
        raise GitError("один файл указан несколько раз")

    tracked = set(ls(root))
    for rel in targets:
        if not isinstance(rel, str) or not rel:
            raise GitError(f"недопустимый путь: {rel!r}")
        parts = rel.split("/")
        if any(p in ("", ".", "..") or ":" in p or p[-1] in ". "
               or p.lower() in (".git", ".refactor_loop") or p.lower().startswith("git~") for p in parts):
            raise GitError(f"недопустимый путь: {rel}")
        path = root / rel
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise GitError(f"путь вне проекта: {rel}")
        if path.exists():
            if rel not in tracked:
                raise GitError(f"файл не отслеживается git: {rel}")
            if any(fnmatch.fnmatch(rel, pattern) for pattern in protected):
                raise GitError(f"защищённый файл: {rel}")
            if rel not in sent:
                raise GitError(f"кодер не видел этот файл, правка запрещена: {rel}")
        elif git(root, "check-ignore", "-q", "--no-index", "--", rel, check=False)[0] == 0:
            raise GitError(f"путь попадает в .gitignore: {rel}")
        if rel in change["files"]:
            old = (read_text(path) or "") if path.exists() else ""
            if len(PLACEHOLDER.findall(change["files"][rel])) > len(PLACEHOLDER.findall(old)):
                raise GitError(f"код заменён многоточием: {rel}")
    return targets, opts


def write_changes(root, change, targets, opts, patch_file):
    """Пишет правку, сохраняя BOM и CRLF исходных файлов."""
    root = Path(root).resolve()
    patch_file = Path(patch_file)
    if not patch_file.is_absolute():
        patch_file = root / patch_file
    styles = {}
    for rel in targets:
        if (root / rel).is_file():
            data = (root / rel).read_bytes()
            styles[rel] = (data.startswith(BOM), b"\r\n" in data)
    if change["diff"]:
        git(root, "apply", *opts, str(patch_file))
    for rel in change["delete"]:
        (root / rel).unlink(missing_ok=True)
    for rel in targets:
        path = root / rel
        if rel in change["files"]:
            text = change["files"][rel]
        elif rel in styles and path.is_file():
            text = read_text(path)
        else:
            continue
        if text is None:
            continue
        bom, crlf = styles.get(rel, (False, False))
        if crlf:
            text = text.replace("\n", "\r\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((BOM if bom else b"") + text.encode("utf-8"))


def stage_diff(root, paths):
    root = Path(root).resolve()
    paths = list(dict.fromkeys(paths))
    if not paths:
        return ""
    tracked = set(ls(root))
    present = [p for p in paths if p in tracked or (root / p).exists()]
    if present:
        lit(root, "add", "-A", "--", *present)
    return lit(root, "diff", "--cached", "--no-ext-diff", "HEAD", "--", *paths)[1]


def commit(root, paths, message):
    root = Path(root).resolve()
    paths = list(dict.fromkeys(paths))
    if not paths:
        raise GitError("нечего коммитить")
    names = lit(root, "diff", "--cached", "--name-only", "-z", "HEAD", "--", *paths)[1]
    paths = [n for n in names.split("\0") if n]
    if not paths:
        raise GitError("нечего коммитить")
    # --no-verify: хуки не должны зависать или требовать ввода во время цикла
    lit(root, "commit", "-q", "--no-verify", "-m", message, "--", *paths)


def rollback(root, paths):
    root = Path(root).resolve()
    paths = list(dict.fromkeys(paths))
    if not paths:
        return
    lit(root, "reset", "-q", "HEAD", "--", *paths)
    for rel in paths:
        if git(root, "cat-file", "-e", f"HEAD:{rel}", check=False)[0] == 0:
            lit(root, "checkout", "-q", "HEAD", "--", rel)
        else:
            (root / rel).unlink(missing_ok=True)


def capture_files(root, paths):
    """Снимок содержимого и прав файлов для транзакционного отката правки."""
    root = Path(root).resolve()
    snapshot = {}
    for rel in dict.fromkeys(paths):
        path = root / rel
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
    paths = list(snapshot)
    for rel, saved in snapshot.items():
        path = root / rel
        if saved is None:
            path.unlink(missing_ok=True)
        else:
            data, mode = saved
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
                proc.wait()
                code = "timeout"
    except OSError as e:
        raise GitError(f"Не удалось запустить тесты: {e}") from e
    text = log_file.read_bytes().decode("utf-8", "replace")
    return code == 0, f"{prefix}\nexit={code}\n{text[-8000:]}"
