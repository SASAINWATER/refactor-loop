"""Автоматизация официальных веб-страниц через Playwright и Firefox."""
import configparser
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

from relay import Provider, ProviderError

WEB_URLS = {
    # Arena Agent Mode и Gemini App — официальные веб-интерфейсы,
    # а не их API-endpoints.
    "coder": "https://arena.ai/agent",
    "critic": "https://gemini.google.com/app",
}
DEFAULT_PROMPT_SELECTOR = "textarea, [contenteditable='true']"
DEFAULT_SEND_SELECTOR = (
    "button[type='submit'], button[aria-label*='Send' i], "
    "button[aria-label*='Отправить' i]"
)
DEFAULT_ASSISTANT_RESPONSE_SELECTOR = (
    "[data-message-author-role='assistant'], "
    "[data-testid='message'][data-author='assistant']"
)
DEFAULT_RESPONSE_SELECTOR = (
    ".markdown, .prose, article, [data-testid*='message'], [data-testid*='response']"
)
DEFAULT_STREAMING_STOP_SELECTOR = (
    "button[aria-label*='Stop' i], button[aria-label*='Остановить' i], "
    "[data-testid*='stop-generating' i]"
)

FIREFOX_EXECUTABLE_ENV = "REFACTOR_LOOP_FIREFOX_EXECUTABLE"
FIREFOX_PROFILE_ENV = "REFACTOR_LOOP_FIREFOX_PROFILE"
FIREFOX_CHANNEL_ENV = "REFACTOR_LOOP_FIREFOX_CHANNEL"
INSTALL_FIREFOX_COMMAND = "python -m playwright install firefox"
MIN_BIDI_FIREFOX_VERSION = 129
STABLE_RESPONSE_SNAPSHOTS = 4  # 4 x 500 мс без изменений = потоковая выдача завершена


@dataclass(frozen=True)
class FirefoxSelection:
    """Диагностика выбранного браузера (без cookies, токенов и содержимого профиля)."""

    executable: str | None
    channel: str | None
    source: str
    kind: str
    version: str | None
    expected_version: str | None
    expected_revision: str | None
    playwright_version: str | None
    revision: str | None = None

    def describe(self):
        kind = "сборка Firefox от Playwright" if self.kind == "playwright" else "системный Firefox"
        parts = [f"{kind} (источник: {self.source}, версия: {self.version or 'не определена'})"]
        if self.playwright_version:
            parts.append(f"Playwright {self.playwright_version}")
        if self.expected_version:
            parts.append(f"ожидается Firefox {self.expected_version}")
        if self.revision and self.expected_revision and self.revision != self.expected_revision:
            parts.append(f"revision {self.revision} != {self.expected_revision}")
        target = self.executable or f"канал {self.channel}"
        return f"{target}; " + "; ".join(parts)


def default_app_profile(home=None):
    """Отдельный стабильный профиль приложения, не используемый обычным Firefox."""
    return (Path(home) if home else Path.home()) / ".refactor_loop" / "firefox-profile"


def system_firefox_ini(home=None, appdata=None, os_name=None):
    """Возвращает (profiles.ini, корень для относительных путей профилей)."""
    os_name = os_name or os.name
    if os_name == "nt":
        roaming = Path(appdata) if appdata else (
            Path(os.environ.get("APPDATA") or ((Path(home) if home else Path.home()) / "AppData/Roaming"))
        )
        ini = roaming / "Mozilla" / "Firefox" / "profiles.ini"
    else:
        ini = (Path(home) if home else Path.home()) / ".mozilla" / "firefox" / "profiles.ini"
    # IsRelative=1 в profiles.ini отсчитывается от каталога самого файла:
    # на Windows Path=Profiles/... и на Linux Path=xxxx.default-release.
    return ini, ini.parent


def parse_profiles_ini(text_or_path):
    """Разбирает profiles.ini и возвращает список профилей без чтения их содержимого."""
    config = configparser.ConfigParser(interpolation=None)
    if isinstance(text_or_path, (str, Path)) and Path(text_or_path).is_file():
        config.read(Path(text_or_path), encoding="utf-8")
    else:
        config.read_string(str(text_or_path))
    return [
        {"section": section, **dict(config[section])}
        for section in config.sections()
        if section.lower().startswith("profile") and config[section].get("path")
    ]


def _resolve_ini_profile(profile, root):
    raw = profile["path"]
    # Абсолютный путь Windows (C:\... или \\server\...) не должен
    # интерпретироваться как относительный при разборе ini на другой ОС.
    if re.match(r"^[A-Za-z]:[\\/]", raw) or raw.startswith("\\\\"):
        return Path(raw)
    path = Path(raw.replace("\\", "/"))
    if path.is_absolute() or profile.get("isrelative", "1").strip() != "1":
        return path
    return root / path


def resolve_profile_ref(profile_ref, profiles_ini=None, home=None, appdata=None, os_name=None):
    """Разрешает явно выбранный профиль: путь, имя из profiles.ini или default-профиль.

    Используется только когда пользователь сам задал профиль; по умолчанию
    приложение не читает profiles.ini и не трогает обычный Firefox.
    """
    reference = str(profile_ref).strip()
    if not reference:
        raise ProviderError("Путь к профилю Firefox пуст.")
    ini, root = system_firefox_ini(home=home, appdata=appdata, os_name=os_name)
    ini = Path(profiles_ini) if profiles_ini is not None else ini
    if profiles_ini is not None and profiles_ini != ini:
        root = ini.parent

    direct = Path(reference).expanduser()
    if direct.is_dir():
        return direct

    profiles = parse_profiles_ini(ini) if ini.is_file() else []
    for profile in profiles:
        if (
            profile["path"].replace("\\", "/") == reference
            or profile["section"] == reference
            or profile.get("name") == reference
        ):
            return _resolve_ini_profile(profile, root)
    if reference in ("default", "default-release", "Profiles/default-release"):
        for profile in profiles:
            if profile.get("default") == "1" or "default-release" in profile["path"]:
                return _resolve_ini_profile(profile, root)

    # Явно заданный путь может ещё не существовать — приложение создаст его,
    # не перезаписывая существующие профили.
    if os.path.isabs(reference) or reference.startswith("~") or "/" in reference or "\\" in reference:
        return direct
    names = ", ".join(p["section"] for p in profiles) or "нет"
    raise ProviderError(
        f"Не удалось найти профиль Firefox «{reference}» в {ini} (доступные секции: {names}). "
        f"Укажите существующий путь к профилю через {FIREFOX_PROFILE_ENV}."
    )


def profile_lock_message(profile_dir, marker="parent.lock"):
    return (
        f"Профиль Firefox занят другим процессом: {profile_dir} (найден файл блокировки {marker}). "
        "Закройте Firefox, который использует этот профиль, и повторите запуск, "
        f"или выберите отдельный профиль через {FIREFOX_PROFILE_ENV}=<путь к другому профилю>. "
        "Существующие профили не удаляются и не перезаписываются."
    )


def check_profile_lock(profile_dir, os_name=None):
    """Проверяет блокировку профиля Firefox, не изменяя и не удаляя файлы."""
    profile_dir = Path(profile_dir)
    os_name = os_name or os.name
    parent_lock = profile_dir / "parent.lock"
    if parent_lock.exists():
        try:
            with open(parent_lock, "r+b") as handle:
                if os_name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Файл остался после аварийного выхода, реальный Firefox его не держит.
        except (OSError, ImportError):
            raise ProviderError(profile_lock_message(profile_dir, parent_lock.name))
    legacy_lock = profile_dir / ".parentlock"
    if legacy_lock.is_symlink():
        raise ProviderError(profile_lock_message(profile_dir, legacy_lock.name))


def playwright_firefox_requirements():
    """Версия и revision Firefox, на который рассчитан установленный Playwright."""
    expected_version = expected_revision = playwright_version = None
    try:
        playwright_version = importlib.metadata.version("playwright")
        browsers_json = importlib.metadata.distribution("playwright").locate_file(
            "playwright/driver/package/browsers.json"
        )
        data = json.loads(Path(browsers_json).read_text(encoding="utf-8"))
        for browser in data.get("browsers", []):
            if browser.get("name") == "firefox":
                expected_version = browser.get("browserVersion")
                expected_revision = browser.get("revision")
                if expected_revision is not None:
                    expected_revision = str(expected_revision)
                break
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError, KeyError):
        pass
    return expected_version, expected_revision, playwright_version


def _build_revision(path):
    match = re.search(r"firefox-(\d+)(?:[/\\]|$)", str(path), re.IGNORECASE)
    return match.group(1) if match else None


def _is_playwright_build(path, playwright=None):
    target = Path(path).resolve()
    try:
        bundled = getattr(getattr(playwright, "firefox", None), "executable_path", None)
        if bundled and Path(bundled).resolve() == target:
            return True
    except (OSError, TypeError, ValueError):
        pass
    return any("ms-playwright" in part.lower() for part in target.parts)


def _system_firefox_executable():
    candidates = []
    if os.name == "nt":
        for folder in (
            os.environ.get("LOCALAPPDATA"),
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
        ):
            if folder:
                candidates.append(Path(folder) / "Mozilla Firefox" / "firefox.exe")
    else:
        found = shutil.which("firefox")
        if found:
            candidates.append(Path(found))
        candidates.extend([Path("/snap/bin/firefox"), Path("/usr/bin/firefox")])
    return next((str(path) for path in candidates if path.is_file()), None)


def firefox_version(executable, runner=None):
    """Читает реальную версию Firefox через `--version`, не запуская браузер."""
    kwargs = {"capture_output": True, "text": True, "timeout": 10, "check": False}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = (runner or subprocess.run)([str(executable), "--version"], **kwargs)
        output = f"{getattr(result, 'stdout', '') or ''}\n{getattr(result, 'stderr', '') or ''}"
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(?:Mozilla\s+)?Firefox\s+(\d+(?:\.\d+)*)", output, re.IGNORECASE)
    if not match:
        match = re.search(r"\b(\d+\.\d+(?:\.\d+)*)\b", output)
    return match.group(1) if match else None


def _major(version):
    if not version:
        return None
    try:
        return int(str(version).split(".")[0])
    except ValueError:
        return None


def _version_mismatch_error(selection):
    expected = selection.expected_version or "версия из browsers.json не определена"
    if selection.expected_revision:
        expected += f" (revision {selection.expected_revision})"
    return ProviderError(
        f"Несовместимые версии Firefox и Playwright: выбрано «{selection.describe()}», "
        f"а установленный Playwright рассчитан на {expected}. "
        f"Выполните {INSTALL_FIREFOX_COMMAND}, затем запустите программу без "
        f"{FIREFOX_EXECUTABLE_ENV} или укажите в нём путь к папке "
        "ms-playwright/firefox-<revision> новой сборки (см. README)."
    )


def check_browser_compatibility(selection):
    """Проверяет, что выбранный Firefox действительно совместим с Playwright."""
    if selection.channel is not None:
        if selection.channel != "moz-firefox":
            raise ProviderError(
                f"Неизвестный канал Firefox: {selection.channel}. Поддерживается 'moz-firefox' "
                "(системный Firefox через WebDriver BiDi) или явный executable_path."
            )
        major = _major(selection.version)
        if major is None or major < MIN_BIDI_FIREFOX_VERSION:
            raise ProviderError(
                f"Для канала moz-firefox требуется системный Firefox >= {MIN_BIDI_FIREFOX_VERSION}, "
                f"обнаружено: {selection.version or 'версия не определена'}. "
                f"Либо выполните {INSTALL_FIREFOX_COMMAND} и используйте сборку Playwright."
            )
        return

    if selection.kind == "playwright":
        if selection.expected_revision and selection.revision and selection.revision != selection.expected_revision:
            raise _version_mismatch_error(selection)
        actual_major = _major(selection.version)
        expected_major = _major(selection.expected_version)
        if actual_major is not None and expected_major is not None and actual_major != expected_major:
            raise _version_mismatch_error(selection)
        return

    # Stock system Firefox не говорит на протоколе Juggler, который использует
    # Playwright при запуске через executable_path.
    raise ProviderError(
        f"Выбран системный Firefox («{selection.describe()}»), но он не является сборкой "
        "Playwright и несовместим с запуском через executable_path (отсутствует Juggler). "
        f"Установите совместимый браузер: {INSTALL_FIREFOX_COMMAND}, затем не задавайте "
        f"{FIREFOX_EXECUTABLE_ENV} (или укажите путь к папке ms-playwright/firefox-*). "
        "Для системного Firefox >= 129 в свежих версиях Playwright можно явно включить "
        f"{FIREFOX_CHANNEL_ENV}=moz-firefox (WebDriver BiDi; поведение сайтов может отличаться)."
    )


def resolve_browser(
    executable=None,
    channel=None,
    env=None,
    playwright=None,
    version_reader=None,
    requirements=None,
    system_executable=None,
):
    """Выбирает и проверяет исполняемый файл Firefox; возвращает FirefoxSelection."""
    env = os.environ if env is None else env
    explicit_channel = channel or env.get(FIREFOX_CHANNEL_ENV)
    explicit_executable = executable or env.get(FIREFOX_EXECUTABLE_ENV)
    if explicit_channel and explicit_executable:
        raise ProviderError(
            f"Одновременно заданы {FIREFOX_EXECUTABLE_ENV} и {FIREFOX_CHANNEL_ENV}. "
            "Укажите только один способ выбора Firefox."
        )
    expected_version, expected_revision, playwright_version = (
        requirements if requirements is not None else playwright_firefox_requirements()
    )
    read_version = version_reader or firefox_version

    if explicit_channel:
        if explicit_channel != "moz-firefox":
            raise ProviderError(
                f"Неизвестный канал Firefox: {explicit_channel}. Поддерживается 'moz-firefox' "
                "(системный Firefox через WebDriver BiDi) или явный executable_path."
            )
        system = system_executable if system_executable is not None else _system_firefox_executable()
        if not system or not Path(system).is_file():
            raise ProviderError(
                f"Для канала moz-firefox не найден системный Firefox. "
                f"Либо установите Firefox, либо выполните {INSTALL_FIREFOX_COMMAND} "
                f"и уберите {FIREFOX_CHANNEL_ENV}."
            )
        selection = FirefoxSelection(
            executable=None,
            channel=str(explicit_channel),
            source="channel",
            kind="system",
            version=read_version(system),
            expected_version=expected_version,
            expected_revision=expected_revision,
            playwright_version=playwright_version,
        )
        check_browser_compatibility(selection)
        return selection

    if explicit_executable:
        path = Path(explicit_executable).expanduser()
        if not path.is_file():
            source = "настройка" if executable else FIREFOX_EXECUTABLE_ENV
            raise ProviderError(
                f"Указанный Firefox не найден ({source}): {path}. "
                f"Проверьте путь или выполните {INSTALL_FIREFOX_COMMAND} и укажите путь "
                "к сборке из ms-playwright/firefox-*."
            )
        selection = FirefoxSelection(
            executable=str(path),
            channel=None,
            source="настройка" if executable else FIREFOX_EXECUTABLE_ENV,
            kind="playwright" if _is_playwright_build(path, playwright) else "system",
            version=read_version(path),
            expected_version=expected_version,
            expected_revision=expected_revision,
            playwright_version=playwright_version,
            revision=_build_revision(path),
        )
        check_browser_compatibility(selection)
        return selection

    # По умолчанию — совместимая сборка, которую скачал сам Playwright.
    bundled = None
    try:
        bundled = getattr(getattr(playwright, "firefox", None), "executable_path", None)
    except Exception:
        pass
    if bundled and Path(bundled).is_file():
        selection = FirefoxSelection(
            executable=str(bundled),
            channel=None,
            source="сборка Playwright по умолчанию",
            kind="playwright",
            version=read_version(bundled),
            expected_version=expected_version,
            expected_revision=expected_revision,
            playwright_version=playwright_version,
            revision=_build_revision(bundled),
        )
        check_browser_compatibility(selection)
        return selection

    system = _system_firefox_executable()
    detail = ""
    if system:
        detail = (
            f" Найден системный Firefox: {system} (версия {read_version(system) or 'не определена'}), "
            "но он не передаётся в executable_path, потому что не содержит Juggler-протокола Playwright."
        )
    raise ProviderError(
        f"Совместимая сборка Firefox для Playwright не найдена.{detail} "
        f"Выполните: {INSTALL_FIREFOX_COMMAND}"
        + (f" (Playwright {playwright_version})" if playwright_version else "")
        + f". Для системного Firefox >= {MIN_BIDI_FIREFOX_VERSION} можно явно задать "
        f"{FIREFOX_CHANNEL_ENV}=moz-firefox."
    )


def explain_launch_error(error, selection, profile_dir):
    """Преобразует ошибку запуска Playwright в диагностируемую ProviderError."""
    text = str(error)
    lower = text.lower()
    if any(marker in lower for marker in (
        "already running", "in use", "parent.lock", "profile is locked", "locked",
        "being used", "user data directory is already",
    )):
        return ProviderError(profile_lock_message(profile_dir))
    if any(marker in lower for marker in (
        "executable doesn't exist", "failed to launch", "no such file", "enoent", "not found",
    )):
        return ProviderError(
            f"Не удалось запустить выбранный Firefox: {selection.describe() if selection else 'путь не задан'}. "
            f"Проверьте путь, а также выполните {INSTALL_FIREFOX_COMMAND}."
        )
    first_line = text.splitlines()[0][:250] if text else "нет деталей"
    if selection and selection.kind == "system" and not selection.channel:
        return ProviderError(
            f"Ошибка запуска системного Firefox через Playwright: {selection.describe()}. "
            f"Установите сборку Playwright: {INSTALL_FIREFOX_COMMAND}, "
            f"или задайте {FIREFOX_CHANNEL_ENV}=moz-firefox для Firefox >= {MIN_BIDI_FIREFOX_VERSION}. "
            f"Деталь: {first_line}"
        )
    return ProviderError(
        f"Не удалось запустить Firefox ({selection.describe() if selection else 'сборка Playwright'}, "
        f"профиль {profile_dir}): {first_line}. "
        f"Если браузер не установлен, выполните {INSTALL_FIREFOX_COMMAND}."
    )


class WebProvider(Provider):
    """Отправляет промпты в Firefox и читает ответы из официальных чатов."""

    def __init__(
        self,
        profile_dir=None,
        firefox_executable=None,
        playwright_factory=None,
        prompt_selector=DEFAULT_PROMPT_SELECTOR,
        send_selector=DEFAULT_SEND_SELECTOR,
        response_selector=DEFAULT_RESPONSE_SELECTOR,
        assistant_response_selector=DEFAULT_ASSISTANT_RESPONSE_SELECTOR,
        request_timeout_ms=30000,
        login_timeout_ms=300000,
        response_timeout_ms=120000,
        headless=False,
        timeout_error=None,
        persistent=True,
        firefox_channel=None,
        verify_browser=None,
    ):
        if profile_dir is not None:
            self.profile_dir = Path(profile_dir).expanduser()
            self._profile_source = "настройка"
        elif os.environ.get(FIREFOX_PROFILE_ENV):
            self.profile_dir = resolve_profile_ref(os.environ[FIREFOX_PROFILE_ENV])
            self._profile_source = FIREFOX_PROFILE_ENV
        else:
            self.profile_dir = default_app_profile()
            self._profile_source = "отдельный профиль приложения"
        # Никакого автоматического захвата системного Firefox: по умолчанию
        # используется совместимая сборка, загруженная Playwright.
        self.firefox_executable = firefox_executable or os.environ.get(FIREFOX_EXECUTABLE_ENV)
        self.firefox_channel = firefox_channel or os.environ.get(FIREFOX_CHANNEL_ENV)
        self.prompt_selector = prompt_selector
        self.send_selector = send_selector
        self.response_selector = response_selector
        self.assistant_response_selector = assistant_response_selector
        self.streaming_stop_selector = DEFAULT_STREAMING_STOP_SELECTOR
        self.request_timeout_ms = request_timeout_ms
        self.login_timeout_ms = login_timeout_ms
        self.response_timeout_ms = response_timeout_ms
        self.stable_snapshots = STABLE_RESPONSE_SNAPSHOTS
        self.headless = headless
        self.persistent = persistent
        self._timeout_error = timeout_error or TimeoutError
        # Import/launch are lazy: project and SPEC validation must happen first.
        self._playwright_factory = playwright_factory
        # В unit-тестах с подставным браузером проверять реальный бинарник не нужно.
        self._verify_browser = (playwright_factory is None) if verify_browser is None else verify_browser
        self._stack = None
        self._context = None
        self._pages = {}

    def _load_playwright(self):
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise ProviderError(
                "Для веб-режима установите Playwright: python -m pip install playwright "
                f"и {INSTALL_FIREFOX_COMMAND}"
            ) from e
        self._timeout_error = PlaywrightTimeoutError
        return sync_playwright

    def _describe_profile(self):
        return f">>> Профиль Firefox ({self._profile_source}): {self.profile_dir}"

    def _launch_options(self, selection):
        options = {
            "headless": self.headless,
            "viewport": {"width": 1280, "height": 900},
        }
        if selection is not None:
            if selection.channel:
                options["channel"] = selection.channel
            elif selection.executable:
                options["executable_path"] = selection.executable
        else:
            if self.firefox_channel:
                options["channel"] = self.firefox_channel
            if self.firefox_executable:
                options["executable_path"] = self.firefox_executable
        return options

    def _ensure_context(self):
        if self._context is not None:
            return self._context
        check_profile_lock(self.profile_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        selection = None
        try:
            if self._playwright_factory is None:
                self._playwright_factory = self._load_playwright()
            playwright = stack.enter_context(self._playwright_factory())
            if self._verify_browser:
                selection = resolve_browser(
                    self.firefox_executable, self.firefox_channel, playwright=playwright
                )
                print(f">>> Выбран Firefox: {selection.describe()}", flush=True)
                print(self._describe_profile(), flush=True)
            options = self._launch_options(selection)
            try:
                context = playwright.firefox.launch_persistent_context(
                    user_data_dir=str(self.profile_dir), **options
                )
            except Exception as e:
                raise explain_launch_error(e, selection, self.profile_dir) from e
            stack.callback(context.close)
        except Exception:
            try:
                stack.close()
            except Exception:
                pass
            raise
        self._stack = stack
        self._context = context
        self._pages = {}
        return context

    def close(self):
        """Закрывает контекст и драйвер; повторный вызов безопасен."""
        stack, self._stack = self._stack, None
        self._context = None
        self._pages = {}
        if stack is not None:
            try:
                stack.close()
            except Exception as e:
                # Cleanup не должен заменять основную ошибку цикла.
                print(f"Ошибка закрытия Firefox: {e}", flush=True)

    def __enter__(self):
        self._ensure_context()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    @staticmethod
    def _locators(page, selector):
        """Возвращает все совпадения, а не только первый скрытый элемент."""
        locator = page.locator(selector)
        try:
            return locator.all()
        except (AttributeError, TypeError):
            # Fallback для простых fake-объектов и старых драйверов.
            return [locator.first] if locator.count() else []

    @staticmethod
    def _closed_tab_error(detail=""):
        return ProviderError(
            "Вкладка браузера закрыта до завершения запроса. "
            "Промпт не отправляется повторно автоматически: проверьте чат и состояние "
            "перед повторным запуском."
            + (f" Деталь: {detail}" if detail else "")
        )

    def _is_closed_error(self, error):
        text = str(error).lower()
        return any(marker in text for marker in (
            "target closed", "page closed", "browser has been closed",
            "context closed", "target page, context or browser has been closed",
        ))

    def _check_page_open(self, page):
        if self._page_closed(page):
            raise self._closed_tab_error()

    def _wait_for_prompt(self, page, url=None):
        """Ждём форму, не блокируя возможность ручного входа в браузере."""
        self._check_page_open(page)
        deadline = time.monotonic() + self.login_timeout_ms / 1000
        announced = False
        while True:
            self._check_page_open(page)
            try:
                for locator in self._locators(page, self.prompt_selector):
                    if locator.is_visible():
                        return locator
            except Exception as e:
                if self._is_closed_error(e):
                    raise self._closed_tab_error() from e
                # Навигация после входа может временно сделать DOM недоступным.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderError(
                    "Не удалось найти форму промпта на официальной странице. "
                    "Войдите в аккаунт вручную в открытом Firefox, откройте чат и запустите "
                    "программу снова. CAPTCHA, предупреждения и ограничения входа программа "
                    "не обходит; если сайт запрещает автоматизированный вход в Firefox, "
                    "автоматический веб-транспорт для него недоступен — работайте с официальной "
                    "страницей напрямую в обычном Firefox."
                )
            if not announced:
                print(
                    f"Открыта страница {url or 'официального чата'}. Если требуется вход, "
                    "войдите в аккаунт вручную в этом окне Firefox: пароли, cookies и токены "
                    "не копируются в код и логи. Программа не обходит CAPTCHA, предупреждения "
                    "и проверки автоматизации; после появления формы промпта продолжит сама.",
                    flush=True,
                )
                announced = True
            page.wait_for_timeout(max(1, min(1000, int(remaining * 1000))))

    def _find_visible(self, page, selector, timeout_ms):
        try:
            locators = self._locators(page, selector)
            for locator in locators:
                if locator.is_visible():
                    return locator
            if not locators:
                page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
                for locator in self._locators(page, selector):
                    if locator.is_visible():
                        return locator
                return None
            # Если все элементы пока скрыты, ждём первый, затем проверяем
            # все совпадения ещё раз.
            locators[0].wait_for(state="visible", timeout=timeout_ms)
            for locator in locators:
                if locator.is_visible():
                    return locator
        except self._timeout_error:
            return None

    def _response_text(self, page):
        # Prefer an explicit assistant container; broad selectors are only a
        # fallback and may otherwise return a nested code block or user prompt.
        texts = page.locator(self.assistant_response_selector).all_inner_texts()
        if not any(text and text.strip() for text in texts):
            texts = page.locator(self.response_selector).all_inner_texts()
        for text in reversed(texts):
            if text and text.strip():
                return text.strip()
        return ""

    def _still_streaming(self, page):
        """Проверяет наличие кнопки остановки генерации, если разметка её содержит."""
        try:
            locators = self._locators(page, self.streaming_stop_selector)
            return any(locator.is_visible() for locator in locators)
        except Exception:
            return False

    def _wait_for_response(self, page, previous, prompt):
        """Ждёт новый завершённый ответ, отличая его от старого и промпта."""
        deadline = time.monotonic() + self.response_timeout_ms / 1000
        last = ""
        stable = 0
        while time.monotonic() < deadline:
            self._check_page_open(page)
            try:
                current = self._response_text(page)
                streaming = self._still_streaming(page)
            except Exception as e:
                if self._is_closed_error(e) or self._page_closed(page):
                    raise self._closed_tab_error() from e
                current, streaming = "", False
            if current and current != prompt.strip() and current != previous:
                if current == last and not streaming:
                    stable += 1
                else:
                    last = current
                    stable = 0
                # Несколько одинаковых снимков с интервалом 500 мс и отсутствие
                # кнопки остановки уменьшают риск вернуть частичный потоковый ответ.
                if stable >= self.stable_snapshots:
                    return current
            page.wait_for_timeout(500)
        raise ProviderError(
            "Не удалось прочитать завершённый новый ответ на официальной странице "
            f"за {self.response_timeout_ms // 1000} с. Возможны таймаут, смена разметки DOM "
            "или ограничение сайта. Промпт не отправляется повторно автоматически: "
            "проверьте чат перед повторным запуском."
        )

    def _ask_on_page(self, page, url, prompt, navigate=True):
        self._check_page_open(page)
        if navigate:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=self.request_timeout_ms)
            except Exception as e:
                if self._is_closed_error(e) or self._page_closed(page):
                    raise self._closed_tab_error() from e
                raise
            print(f">>> Открыта страница: {url}", flush=True)
        field = self._wait_for_prompt(page, url=url)
        previous = self._response_text(page)
        try:
            field.fill(prompt)
            send = self._find_visible(page, self.send_selector, timeout_ms=3000)
            if send is not None:
                send.click()
            else:
                # Некоторые чаты отправляют сообщение по Enter.
                field.press("Enter")
        except Exception as e:
            if self._is_closed_error(e) or self._page_closed(page):
                raise self._closed_tab_error() from e
            raise
        return self._wait_for_response(page, previous, prompt)

    @staticmethod
    def _page_closed(page):
        try:
            return page.is_closed()
        except AttributeError:
            return False

    def _ask_with_context(self, role, prompt):
        context = self._ensure_context()
        page = self._pages.get(role)
        navigate = True
        if page is None or self._page_closed(page):
            if page is None and not self._pages and context.pages:
                page = context.pages[0]
            else:
                page = context.new_page()
            self._pages[role] = page
        else:
            # Не уходим с уже открытого чата между запросами одной роли.
            navigate = False
        return self._ask_on_page(page, WEB_URLS[role], prompt, navigate=navigate)

    def ask(self, role, prompt):
        if role not in WEB_URLS:
            raise ProviderError(f"Неизвестная роль для веб-режима: {role}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ProviderError("Промпт для веб-режима пуст")
        print(f">>> Запрос через официальную страницу ({role})", flush=True)
        try:
            if not self.persistent:
                self._ensure_context()
                return self._ask_with_context(role, prompt)
            return self._ask_with_context(role, prompt)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(
                f"Ошибка Firefox: {e}. Если сборка Playwright не установлена, выполните "
                f"{INSTALL_FIREFOX_COMMAND}."
            ) from e
        finally:
            # Контекст и драйвер закрываются всегда; ошибка очистки печатается,
            # но не затирает основную ошибку (см. close).
            if not self.persistent:
                self.close()
