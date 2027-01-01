"""Автоматизация официальных веб-страниц через Playwright и Firefox."""
import os
import configparser
import shutil
import time
from contextlib import ExitStack
from pathlib import Path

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


def _default_firefox_executable():
    """Find the regular Firefox installation before Playwright's private build."""
    candidates = []
    if os.name == "nt":
        for folder in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)")):
            if folder:
                candidates.append(Path(folder) / "Mozilla Firefox" / "firefox.exe")
    else:
        found = shutil.which("firefox")
        if found:
            candidates.append(Path(found))
    return next((str(path) for path in candidates if path.is_file()), None)


def _default_firefox_profile():
    """Return the user's default Firefox profile, preserving its existing data."""
    if os.name == "nt":
        profiles_ini = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "Mozilla/Firefox/profiles.ini"
        profiles_root = profiles_ini.parent / "Profiles"
    else:
        profiles_ini = Path.home() / ".mozilla/firefox/profiles.ini"
        profiles_root = profiles_ini.parent

    if profiles_ini.is_file():
        config = configparser.ConfigParser()
        config.read(profiles_ini, encoding="utf-8")
        profiles = [
            config[section]
            for section in config.sections()
            if section.lower().startswith("profile") and config[section].get("path")
        ]
        profile = next((item for item in profiles if item.get("default") == "1"), None)
        if profile is None:
            profile = next((item for item in profiles if "default-release" in item.get("path", "")), None)
        if profile is not None:
            path = Path(profile["path"])
            return path if path.is_absolute() or profile.get("isrelative", "1") != "1" else profiles_root / path
    return Path.home() / ".refactor_loop" / "firefox-profile"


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
    ):
        self.profile_dir = Path(profile_dir) if profile_dir else _default_firefox_profile()
        # По умолчанию запускаем установленный пользователем Firefox.
        self.firefox_executable = (
            firefox_executable
            or os.environ.get("REFACTOR_LOOP_FIREFOX_EXECUTABLE")
            or _default_firefox_executable()
        )
        self.prompt_selector = prompt_selector
        self.send_selector = send_selector
        self.response_selector = response_selector
        self.assistant_response_selector = assistant_response_selector
        self.request_timeout_ms = request_timeout_ms
        self.login_timeout_ms = login_timeout_ms
        self.response_timeout_ms = response_timeout_ms
        self.headless = headless
        self.persistent = persistent
        self._timeout_error = timeout_error or TimeoutError
        # Import/launch are lazy: project and SPEC validation must happen first.
        self._playwright_factory = playwright_factory
        self._stack = None
        self._context = None
        self._pages = {}

    def _load_playwright(self):
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise ProviderError(
                "Для веб-режима установите Playwright: python -m pip install playwright"
            ) from e
        self._timeout_error = PlaywrightTimeoutError
        return sync_playwright

    def _ensure_context(self):
        if self._context is not None:
            return self._context
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        try:
            if self._playwright_factory is None:
                self._playwright_factory = self._load_playwright()
            playwright = stack.enter_context(self._playwright_factory())
            options = {
                "headless": self.headless,
                "viewport": {"width": 1280, "height": 900},
            }
            if self.firefox_executable:
                options["executable_path"] = self.firefox_executable
            context = playwright.firefox.launch_persistent_context(
                user_data_dir=str(self.profile_dir), **options
            )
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

    def _wait_for_prompt(self, page):
        """Ждём форму, не блокируя возможность ручного входа в браузере."""
        deadline = time.monotonic() + self.login_timeout_ms / 1000
        announced = False
        while True:
            try:
                for locator in self._locators(page, self.prompt_selector):
                    if locator.is_visible():
                        return locator
            except Exception:
                # Навигация после входа может временно сделать DOM недоступным.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderError(
                    "Не удалось найти форму промпта. Войдите в аккаунт в открытом Firefox, "
                    "откройте чат и запустите программу снова."
                )
            if not announced:
                print(
                    "Если открылась страница входа, войдите в аккаунт в Firefox. "
                    "После входа и открытия чата программа продолжит автоматически.",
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

    def _wait_for_response(self, page, previous, prompt):
        """Ждём новый ответ и краткой стабилизации потоковой выдачи."""
        deadline = time.monotonic() + self.response_timeout_ms / 1000
        last = ""
        stable = 0
        while time.monotonic() < deadline:
            current = self._response_text(page)
            if current and current != prompt.strip() and current != previous:
                if current == last:
                    stable += 1
                else:
                    last = current
                    stable = 0
                # Два одинаковых снимка с интервалом 500 мс уменьшают риск
                # вернуть частичный ответ во время потоковой выдачи.
                if stable >= 2:
                    return current
            page.wait_for_timeout(500)
        raise ProviderError(
            "Не удалось прочитать новый ответ на официальной странице. "
            "Проверьте, что ответ появился в чате."
        )

    def _ask_on_page(self, page, url, prompt, navigate=True):
        if navigate:
            page.goto(url, wait_until="domcontentloaded", timeout=self.request_timeout_ms)
        field = self._wait_for_prompt(page)
        previous = self._response_text(page)
        field.fill(prompt)
        send = self._find_visible(page, self.send_selector, timeout_ms=3000)
        if send is not None:
            send.click()
        else:
            # Некоторые чаты отправляют сообщение по Enter.
            field.press("Enter")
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
                try:
                    return self._ask_with_context(role, prompt)
                finally:
                    self.close()
            return self._ask_with_context(role, prompt)
        except ProviderError:
            self.close()
            raise
        except Exception as e:
            self.close()
            raise ProviderError(
                f"Ошибка Firefox: {e}. Если браузер не найден, выполните "
                "python -m playwright install firefox."
            ) from e
