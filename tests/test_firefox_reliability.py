"""Тесты выбора Firefox, профилей и устойчивости браузерного транспорта (fake browser)."""
import contextlib
import fcntl
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import relay
import web_relay
from tests.test_web_relay import FakeContext, FakePage, make_web_provider


REQUIREMENTS = ("162.0.1", "1589", "1.66.1")


class FakeBundledFirefox:
    def __init__(self, context=None, executable=None):
        self.executable_path = executable
        self.context = context
        self.calls = []

    def launch_persistent_context(self, user_data_dir, **options):
        self.calls.append((user_data_dir, options))
        return self.context


class FakeBundledPlaywright:
    def __init__(self, context=None, executable=None):
        self.firefox = FakeBundledFirefox(context, executable)
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.exited = True
        return False


class VersionResult:
    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = ""


class FirefoxSelectionTest(unittest.TestCase):
    def setUp(self):
        self.env_patcher = patch.dict(os.environ, {}, clear=True)
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)
        self.req_patcher = patch("web_relay.playwright_firefox_requirements", return_value=REQUIREMENTS)
        self.req_patcher.start()
        self.addCleanup(self.req_patcher.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="rloop-bins-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.bundled = root / "ms-playwright" / "firefox-1589" / "firefox" / "firefox"
        self.bundled_win = root / "ms-playwright" / "firefox-1589" / "firefox" / "firefox.exe"
        self.stale = root / "ms-playwright" / "firefox-1200" / "firefox" / "firefox"
        self.system = root / "system-firefox" / "firefox"
        for path in (self.bundled, self.bundled_win, self.stale, self.system):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
        self.version_patcher = patch("web_relay.firefox_version", return_value="162.0.1")
        self.version_patcher.start()
        self.addCleanup(self.version_patcher.stop)

    def test_default_uses_playwright_bundled_firefox(self):
        pw = FakeBundledPlaywright(executable=self.bundled)
        selection = web_relay.resolve_browser(playwright=pw)
        self.assertEqual(selection.kind, "playwright")
        self.assertEqual(selection.executable, str(self.bundled))
        self.assertEqual(selection.version, "162.0.1")
        self.assertIn("Playwright 1.66.1", selection.describe())

    def test_env_var_selects_compatible_playwright_build(self):
        pw = FakeBundledPlaywright()
        env = {web_relay.FIREFOX_EXECUTABLE_ENV: str(self.bundled_win)}
        selection = web_relay.resolve_browser(env=env, playwright=pw)
        self.assertEqual(selection.source, web_relay.FIREFOX_EXECUTABLE_ENV)
        self.assertEqual(selection.executable, str(self.bundled_win))
        self.assertEqual(selection.kind, "playwright")

    def test_explicit_setting_wins_over_env_var(self):
        pw = FakeBundledPlaywright()
        env = {web_relay.FIREFOX_EXECUTABLE_ENV: "/missing/env/firefox"}
        selection = web_relay.resolve_browser(
            executable=str(self.bundled), env=env, playwright=pw
        )
        self.assertEqual(selection.source, "настройка")
        self.assertEqual(selection.executable, str(self.bundled))

    def test_missing_binary_is_diagnosable(self):
        pw = FakeBundledPlaywright()
        with self.assertRaises(relay.ProviderError) as ctx:
            web_relay.resolve_browser(
                env={web_relay.FIREFOX_EXECUTABLE_ENV: "/no/such/firefox"},
                playwright=pw,
            )
        msg = str(ctx.exception)
        self.assertIn("/no/such/firefox", msg)
        self.assertIn(web_relay.FIREFOX_EXECUTABLE_ENV, msg)
        self.assertIn(web_relay.INSTALL_FIREFOX_COMMAND, msg)

    def test_system_firefox_is_rejected_for_executable_path(self):
        pw = FakeBundledPlaywright()
        with patch("web_relay.firefox_version", return_value="128.0.1"):
            with self.assertRaises(relay.ProviderError) as ctx:
                web_relay.resolve_browser(
                    executable=str(self.system), env={}, playwright=pw
                )
        msg = str(ctx.exception)
        self.assertIn("системный Firefox", msg)
        self.assertIn("128.0.1", msg)
        self.assertIn("162.0.1", msg)
        self.assertIn(web_relay.INSTALL_FIREFOX_COMMAND, msg)
        self.assertIn(web_relay.FIREFOX_CHANNEL_ENV, msg)

    def test_version_mismatch_on_playwright_build_is_explained(self):
        pw = FakeBundledPlaywright(executable=self.stale)
        with patch("web_relay.firefox_version", return_value="150.0"):
            with self.assertRaises(relay.ProviderError) as ctx:
                web_relay.resolve_browser(playwright=pw)
        msg = str(ctx.exception)
        self.assertIn("Несовместимые версии", msg)
        self.assertIn("150.0", msg)
        self.assertIn("162.0.1", msg)
        self.assertIn("1200", msg)
        self.assertIn("1589", msg)
        self.assertIn(web_relay.INSTALL_FIREFOX_COMMAND, msg)

    def test_missing_bundled_firefox_does_not_silently_use_system_firefox(self):
        missing = self.tmp.name + "/missing/ms-playwright/firefox-1589/firefox/firefox"
        pw = FakeBundledPlaywright(executable=missing)
        with patch("web_relay._system_firefox_executable", return_value=str(self.system)), \
             patch("web_relay.firefox_version", return_value="128.0.1"):
            with self.assertRaises(relay.ProviderError) as ctx:
                web_relay.resolve_browser(playwright=pw)
        msg = str(ctx.exception)
        self.assertIn(web_relay.INSTALL_FIREFOX_COMMAND, msg)
        self.assertIn(str(self.system), msg)
        self.assertIn("не передаётся", msg)

    def test_moz_firefox_channel_accepts_modern_system_firefox(self):
        with patch("web_relay.firefox_version", return_value="135.0.1"):
            selection = web_relay.resolve_browser(
                env={web_relay.FIREFOX_CHANNEL_ENV: "moz-firefox"},
                system_executable=str(self.system),
            )
        self.assertEqual(selection.channel, "moz-firefox")
        self.assertIsNone(selection.executable)
        self.assertEqual(selection.kind, "system")

    def test_moz_firefox_channel_rejects_old_firefox(self):
        with patch("web_relay.firefox_version", return_value="115.0"):
            with self.assertRaises(relay.ProviderError) as ctx:
                web_relay.resolve_browser(
                    channel="moz-firefox", env={}, system_executable=str(self.system)
                )
        msg = str(ctx.exception)
        self.assertIn("129", msg)
        self.assertIn("115.0", msg)

    def test_executable_and_channel_together_are_rejected(self):
        env = {
            web_relay.FIREFOX_EXECUTABLE_ENV: str(self.bundled),
            web_relay.FIREFOX_CHANNEL_ENV: "moz-firefox",
        }
        with self.assertRaises(relay.ProviderError) as ctx:
            web_relay.resolve_browser(env=env)
        self.assertIn("Одновременно заданы", str(ctx.exception))

    def test_unknown_channel_is_rejected(self):
        with self.assertRaises(relay.ProviderError) as ctx:
            web_relay.resolve_browser(channel="something-else", env={})
        self.assertIn("Неизвестный канал", str(ctx.exception))

    def test_firefox_version_parses_real_version_output(self):
        result = VersionResult("Mozilla Firefox 162.0.1\n")
        self.assertEqual(
            web_relay.firefox_version(str(self.system), runner=lambda *a, **k: result),
            "162.0.1",
        )

    def test_launch_prints_selected_executable_and_profile_without_secrets(self):
        with tempfile.TemporaryDirectory(prefix="rloop-diag-") as tmp:
            page = FakePage()
            page.prompt_visible = False
            page.on_wait = lambda: setattr(page, "prompt_visible", True)
            context = FakeContext(page)
            pw = FakeBundledPlaywright(context, executable=self.bundled)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                provider = web_relay.WebProvider(
                    profile_dir=tmp,
                    playwright_factory=lambda: pw,
                    verify_browser=True,
                    persistent=False,
                    response_timeout_ms=4000,
                )
                self.assertEqual(provider.ask("coder", "Промпт"), "APPROVED")
            printed = output.getvalue()
            self.assertIn(str(self.bundled), printed)
            self.assertIn(tmp, printed)
            self.assertIn("162.0.1", printed)
            self.assertIn(web_relay.WEB_URLS["coder"], printed)
            self.assertIn("войдите", printed.lower())
            self.assertEqual(pw.firefox.calls[0][1]["executable_path"], str(self.bundled))
            self.assertTrue(pw.exited)
            self.assertTrue(context.closed)

    def test_channel_option_is_passed_to_launcher(self):
        with tempfile.TemporaryDirectory(prefix="rloop-channel-") as tmp:
            page = FakePage()
            context = FakeContext(page)
            pw = FakeBundledPlaywright(context)
            with patch("web_relay.firefox_version", return_value="135.0"), \
                 patch("web_relay._system_firefox_executable", return_value=str(self.system)):
                provider = web_relay.WebProvider(
                    profile_dir=tmp,
                    firefox_channel="moz-firefox",
                    playwright_factory=lambda: pw,
                    verify_browser=True,
                    persistent=False,
                    response_timeout_ms=4000,
                )
                self.assertEqual(provider.ask("coder", "Промпт"), "APPROVED")
            options = pw.firefox.calls[0][1]
            self.assertEqual(options["channel"], "moz-firefox")
            self.assertNotIn("executable_path", options)


class FirefoxProfileTest(unittest.TestCase):
    def test_linux_relative_and_absolute_profiles_ini(self):
        ini = "[Profile0]\nName=default-release\nIsRelative=1\nPath=abc.default-release\nDefault=1\n\n" \
              "[Profile1]\nName=work\nIsRelative=0\nPath=/opt/profiles/work\n"
        with tempfile.TemporaryDirectory(prefix="rloop-ini-linux-") as home:
            ini_path = Path(home) / ".mozilla" / "firefox" / "profiles.ini"
            ini_path.parent.mkdir(parents=True)
            ini_path.write_text(ini, encoding="utf-8")
            profiles = web_relay.parse_profiles_ini(ini_path)
            self.assertEqual(len(profiles), 2)
            self.assertEqual(
                web_relay.resolve_profile_ref("default-release", home=home, os_name="posix"),
                Path(home) / ".mozilla" / "firefox" / "abc.default-release",
            )
            self.assertEqual(
                web_relay.resolve_profile_ref("work", home=home, os_name="posix"),
                Path("/opt/profiles/work"),
            )

    def test_windows_relative_path_does_not_duplicate_profiles_folder(self):
        ini = "[Profile0]\nName=default-release\nIsRelative=1\nPath=Profiles/abc.default-release\nDefault=1\n"
        with tempfile.TemporaryDirectory(prefix="rloop-ini-win-") as appdata:
            ini_path = Path(appdata) / "Mozilla" / "Firefox" / "profiles.ini"
            ini_path.parent.mkdir(parents=True)
            ini_path.write_text(ini, encoding="utf-8")
            resolved = web_relay.resolve_profile_ref(
                "default-release", appdata=appdata, os_name="nt"
            )
            self.assertEqual(resolved, ini_path.parent / "Profiles" / "abc.default-release")
            self.assertNotIn("Profiles/Profiles", str(resolved).replace("\\", "/"))

    def test_windows_absolute_profile_path(self):
        ini = (
            "[Profile0]\nName=default\nIsRelative=0\n"
            "Path=C:\\Users\\user\\AppData\\Roaming\\Mozilla\\Firefox\\Profiles\\custom\nDefault=1\n"
        )
        profiles = web_relay.parse_profiles_ini(ini)
        self.assertEqual(
            web_relay._resolve_ini_profile(profiles[0], Path("/unused")),
            Path(r"C:\Users\user\AppData\Roaming\Mozilla\Firefox\Profiles\custom"),
        )

    def test_default_profile_is_isolated_from_regular_firefox(self):
        with tempfile.TemporaryDirectory(prefix="rloop-home-") as home:
            ini = Path(home) / ".mozilla" / "firefox" / "profiles.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text("[Profile0]\nIsRelative=1\nPath=abc.default-release\nDefault=1\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), patch("web_relay.Path.home", return_value=Path(home)):
                provider = web_relay.WebProvider(playwright_factory=lambda: FakeBundledPlaywright())
                self.assertEqual(provider.profile_dir, Path(home) / ".refactor_loop" / "firefox-profile")
                self.assertIn("отдельный профиль приложения", provider._describe_profile())

    def test_locked_profile_reports_exact_cause_and_safe_steps(self):
        with tempfile.TemporaryDirectory(prefix="rloop-lock-") as tmp:
            lock = Path(tmp) / "parent.lock"
            lock.write_bytes(b"")
            # На POSIX удерживаем flock, как это делает запущенный Firefox.
            with open(lock, "r+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(relay.ProviderError) as ctx:
                    web_relay.check_profile_lock(tmp, os_name="posix")
                self.assertTrue(lock.exists())
            msg = str(ctx.exception)
            self.assertIn(str(Path(tmp)), msg)
            self.assertIn("parent.lock", msg)
            self.assertIn("Закройте Firefox", msg)
            self.assertIn(web_relay.FIREFOX_PROFILE_ENV, msg)

    def test_windows_parent_lock_is_detected(self):
        with tempfile.TemporaryDirectory(prefix="rloop-winlock-") as tmp:
            (Path(tmp) / "parent.lock").write_bytes(b"")
            with self.assertRaises(relay.ProviderError) as ctx:
                web_relay.check_profile_lock(tmp, os_name="nt")
            self.assertIn("parent.lock", str(ctx.exception))

    def test_stale_posix_lock_is_not_treated_as_active(self):
        with tempfile.TemporaryDirectory(prefix="rloop-stale-") as tmp:
            lock = Path(tmp) / "parent.lock"
            lock.write_bytes(b"")
            web_relay.check_profile_lock(tmp, os_name="posix")
            self.assertTrue(lock.exists())

    def test_profile_lock_from_launcher_error_closes_context_and_keeps_cause(self):
        class LockedFirefox(FakeBundledFirefox):
            def launch_persistent_context(self, user_data_dir, **options):
                raise RuntimeError("Firefox is already running, but is not responding; parent.lock")

        with tempfile.TemporaryDirectory(prefix="rloop-launchlock-") as tmp:
            bundled = Path(tmp) / "ms-playwright" / "firefox-1589" / "firefox" / "firefox"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"")
            page = FakePage()
            context = FakeContext(page)
            pw = FakeBundledPlaywright(context)
            pw.firefox = LockedFirefox(context, executable=bundled)
            provider, _, _, _ = make_web_provider(
                tmp, page,
                firefox_executable=None,
                playwright_factory=lambda: pw,
                verify_browser=True,
            )
            with patch("web_relay.firefox_version", return_value="162.0.1"):
                with self.assertRaises(relay.ProviderError) as ctx:
                    provider.ask("critic", "Промпт")
            msg = str(ctx.exception)
            self.assertIn("занят другим процессом", msg)
            self.assertIn("Закройте Firefox", msg)
            self.assertIn(web_relay.FIREFOX_PROFILE_ENV, msg)
            self.assertTrue(pw.exited)
            self.assertEqual(page.fills, [])


class ResponseReliabilityTest(unittest.TestCase):
    def test_response_timeout_does_not_resend_prompt(self):
        class SilentPage(FakePage):
            def send(self):
                pass

        with tempfile.TemporaryDirectory(prefix="rloop-silent-") as tmp:
            page = SilentPage()
            provider, _, context, _ = make_web_provider(
                tmp, page, response_timeout_ms=600
            )
            with self.assertRaises(relay.ProviderError) as ctx:
                provider.ask("coder", "Уникальный промпт")
            msg = str(ctx.exception)
            self.assertIn("не отправляется повторно", msg)
            self.assertEqual(len(page.fills), 1)
            self.assertEqual(len(page.urls), 1)
            self.assertTrue(context.closed)

    def test_closed_tab_during_wait_reports_error_without_resend(self):
        class ClosingPage(FakePage):
            def __init__(self):
                super().__init__()
                self.closed = False

            def send(self):
                self.closed = True

            def is_closed(self):
                return self.closed

        with tempfile.TemporaryDirectory(prefix="rloop-closed-") as tmp:
            page = ClosingPage()
            provider, _, context, _ = make_web_provider(tmp, page)
            with self.assertRaises(relay.ProviderError) as ctx:
                provider.ask("critic", "Промпт")
            self.assertIn("Вкладка браузера закрыта", str(ctx.exception))
            self.assertEqual(len(page.fills), 1)
            self.assertTrue(context.closed)

    def test_streaming_stop_indicator_delays_completion(self):
        class StreamingPage(FakePage):
            def __init__(self):
                super().__init__()
                self.stop_visible = True
                self.updates = 0

            def is_visible(self, selector):
                if selector == web_relay.DEFAULT_STREAMING_STOP_SELECTOR:
                    return self.stop_visible
                return super().is_visible(selector)

            def wait_for_timeout(self, milliseconds):
                self.updates += 1
                if self.updates == 2:
                    self.stop_visible = False
                    self.response_texts = ["old response", "ПОЛНЫЙ ОТВЕТ"]

        with tempfile.TemporaryDirectory(prefix="rloop-stream2-") as tmp:
            page = StreamingPage()
            provider, _, _, _ = make_web_provider(tmp, page, response_timeout_ms=4000)
            self.assertEqual(provider.ask("critic", "Промпт"), "ПОЛНЫЙ ОТВЕТ")

    def test_cleanup_error_does_not_mask_primary_error(self):
        class FailingCloseContext(FakeContext):
            def close(self):
                self.closed = True
                raise RuntimeError("cleanup failed")

        with tempfile.TemporaryDirectory(prefix="rloop-cleanup-") as tmp:
            page = FakePage()
            context = FailingCloseContext(page)
            pw = FakeBundledPlaywright(context)
            provider = web_relay.WebProvider(
                profile_dir=tmp,
                firefox_executable="firefox-test",
                playwright_factory=lambda: pw,
                persistent=False,
                response_timeout_ms=4000,
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                # Первичная ошибка: закрытая вкладка до отправки.
                page.is_closed = lambda: True
                with self.assertRaises(relay.ProviderError) as ctx:
                    provider.ask("coder", "Промпт")
            self.assertIn("Вкладка браузера закрыта", str(ctx.exception))
            self.assertIn("Ошибка закрытия Firefox", output.getvalue())
            self.assertTrue(context.closed)
            self.assertTrue(pw.exited)

    def test_context_manager_closes_context_and_driver(self):
        with tempfile.TemporaryDirectory(prefix="rloop-ctx-") as tmp:
            page = FakePage()
            context = FakeContext(page)
            pw = FakeBundledPlaywright(context)
            provider = web_relay.WebProvider(
                profile_dir=tmp,
                firefox_executable="firefox-test",
                playwright_factory=lambda: pw,
            )
            with provider:
                self.assertFalse(context.closed)
            self.assertTrue(context.closed)
            self.assertTrue(pw.exited)

    def test_locator_all_fallback_still_selects_visible_prompt(self):
        class Locator:
            def __init__(self, visible):
                self.visible = visible

            @property
            def first(self):
                return self

            def count(self):
                return 1

            def is_visible(self):
                return self.visible

        class Group:
            def all(self):
                return [Locator(False), Locator(True)]

        class Page:
            def locator(self, selector):
                return Group()

        provider = object.__new__(web_relay.WebProvider)
        provider.prompt_selector = "prompt"
        provider.login_timeout_ms = 100
        self.assertTrue(provider._wait_for_prompt(Page()).is_visible())


if __name__ == "__main__":
    unittest.main()
