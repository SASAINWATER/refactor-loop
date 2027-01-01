"""Git, безопасное применение правок LLM, откат и запуск тестов."""
import fnmatch
import os
import re
import subprocess
from pathlib import Path

BOM = b"\xef\xbb\xbf"
PLACEHOLDER = re.compile(r"^\s*(?:#|//|/\*|<!--)\s*(?:\.\.\.|…)", re.M)


class GitError(RuntimeError):
    pass


def git(root, *args, check=True):
    r = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=root, capture_output=True)
    if check and r.returncode:
        raise GitError(f"git {' '.join(args[:2])}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.returncode, r.stdout.decode("utf-8", "replace")


def lit(root, *args):
    """git, где пути не трактуются как шаблоны."""
    return git(root, "--literal-pathspecs", *args)


def ls(root):
    return [f for f in git(root, "ls-files", "-z")[1].split("\0") if f]


def read_text(path):
    """None для бинарных и не-UTF-8 файлов: их нельзя безопасно переписывать."""
    try:
        data = Path(path).read_bytes()
        return None if b"\0" in data else data.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def ensure_repo(root):
    top = git(root, "rev-parse", "--show-toplevel")[1].strip()
    if not os.path.samefile(top, root):
        raise GitError("project_path должен быть корнем git-репозитория")
    git(root, "rev-parse", "HEAD")
    exclude = root / git(root, "rev-parse", "--git-path", "info/exclude")[1].strip()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    old = exclude.read_text("utf-8", errors="replace") if exclude.exists() else ""
    if ".refactor_loop/" not in old:
        exclude.write_text(old + "\n.refactor_loop/\n", "utf-8")


def check_clean(root, allowed):
    out = git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")[1]
    dirty = [e[3:] for e in out.split("\0") if e and e[3:] not in allowed]
    if dirty:
        raise GitError("есть незакоммиченные изменения (закоммить или добавь в .gitignore): "
                       + ", ".join(dirty[:10]))


def validate(root, change, sent, protected, patch_file):
    """Проверяет всю правку ДО записи. Возвращает (изменяемые пути, опции git apply)."""
    diff, opts, patched = change["diff"], [], []
    if diff:
        if re.search(r"^(?:(?:rename|copy) (?:from|to) |.*mode 120000)", diff, re.M):
            raise GitError("rename/copy/symlink в diff запрещены")
        patch_file.write_bytes(diff.encode("utf-8"))
        strip = "-p1" if re.search(r"^(?:--- a/|\+\+\+ b/)", diff, re.M) else "-p0"
        opts = [strip, "--recount", "--ignore-whitespace", "--whitespace=nowarn"]
        out = git(root, "apply", "--numstat", "-z", *opts, str(patch_file))[1]
        patched = [rec.split("\t", 2)[2] for rec in out.split("\0") if rec]
        git(root, "apply", "--check", *opts, str(patch_file))
    whole = [*change["files"], *change["delete"]]
    if set(whole) & set(patched):
        raise GitError("один файл изменён двумя способами")
    targets = whole + patched
    if not targets:
        raise GitError("нет изменяемых файлов")

    tracked = set(ls(root))
    for rel in targets:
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
            if rel in whole and rel not in sent:
                raise GitError(f"кодер не видел этот файл, замена запрещена: {rel}")
        elif git(root, "check-ignore", "-q", "--no-index", "--", rel, check=False)[0] == 0:
            raise GitError(f"путь попадает в .gitignore: {rel}")
        if rel in change["files"]:
            old = (read_text(path) or "") if path.exists() else ""
            if len(PLACEHOLDER.findall(change["files"][rel])) > len(PLACEHOLDER.findall(old)):
                raise GitError(f"код заменён многоточием: {rel}")
    return targets, opts


def write_changes(root, change, targets, opts, patch_file):
    """Пишет правку, сохраняя BOM и CRLF исходных файлов."""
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
    tracked = set(ls(root))
    present = [p for p in paths if p in tracked or (root / p).exists()]
    if present:
        lit(root, "add", "-A", "--", *present)
    return lit(root, "diff", "--cached", "--no-ext-diff", "HEAD", "--", *paths)[1] if paths else ""


def commit(root, paths, message):
    names = lit(root, "diff", "--cached", "--name-only", "-z", "HEAD", "--", *paths)[1]
    lit(root, "commit", "-q", "-m", message, "--", *[n for n in names.split("\0") if n])


def rollback(root, paths):
    if not paths:
        return
    lit(root, "reset", "-q", "HEAD", "--", *paths)
    for rel in paths:
        if git(root, "cat-file", "-e", f"HEAD:{rel}", check=False)[0] == 0:
            lit(root, "checkout", "-q", "HEAD", "--", rel)
        else:
            (root / rel).unlink(missing_ok=True)


def run_tests(root, command, timeout, log_file):
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    with open(log_file, "wb") as out:
        proc = subprocess.Popen(command, shell=True, cwd=root, env=env, stdout=out,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                proc.kill()
            proc.wait()
            code = "timeout"
    text = Path(log_file).read_bytes().decode("utf-8", "replace")
    return code == 0, f"$ {command}\nexit={code}\n{text[-8000:]}"
