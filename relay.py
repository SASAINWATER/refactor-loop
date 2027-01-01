"""Транспорт до LLM: автоматический API-провайдер и legacy-ручной режим."""
import json
import os
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path

SITES = {"critic": "Gemini: https://gemini.google.com", "coder": "Arena AI: https://arena.ai"}


class Quit(Exception):
    pass


class ProviderError(RuntimeError):
    """Ошибка конфигурации или транспортного обмена с ИИ."""


class Provider(ABC):
    @abstractmethod
    def ask(self, role: str, prompt: str) -> str | None:
        """role: 'coder' | 'critic'. None — ответ признан негодным."""


def _clipboard():
    """pyperclip подгружается лениво, чтобы отсутствие буфера не ломало запуск."""
    try:
        import pyperclip
    except Exception:
        return None
    return pyperclip


def prompt_input(text=""):
    """input с гарантированной flushing-печатью."""
    print(text, end="", flush=True)
    return input()


class ApiProvider(Provider):
    """OpenAI-compatible Chat Completions API без интерактивного участия пользователя."""

    def __init__(self, api_url, api_key, model, timeout=120.0, max_tokens=None, opener=None):
        self.api_url = (api_url or "").strip().rstrip("/")
        self.api_key = api_key or ""
        self.model = (model or "").strip()
        self.timeout = float(timeout)
        self.max_tokens = max_tokens
        self._opener = opener or urllib.request.urlopen
        if not self.api_url:
            raise ProviderError("API URL не задан")
        if not self.model:
            raise ProviderError("Модель ИИ не задана")
        if self.timeout <= 0:
            raise ProviderError("Таймаут API должен быть положительным")

    @classmethod
    def from_env(cls, environ=None):
        """Конфигурация через переменные окружения; ключ не записывается в проект."""
        env = os.environ if environ is None else environ
        api_url = (env.get("REFACTOR_LOOP_API_URL")
                   or env.get("OPENAI_BASE_URL")
                   or "https://api.openai.com/v1")
        api_key = env.get("REFACTOR_LOOP_API_KEY") or env.get("OPENAI_API_KEY") or ""
        model = env.get("REFACTOR_LOOP_MODEL") or env.get("OPENAI_MODEL") or ""
        missing = []
        if not api_key:
            missing.append("REFACTOR_LOOP_API_KEY (или OPENAI_API_KEY)")
        if not model:
            missing.append("REFACTOR_LOOP_MODEL (или OPENAI_MODEL)")
        if missing:
            raise ProviderError(
                "Для автоматического режима задайте " + " и ".join(missing)
                + ". Можно также указать REFACTOR_LOOP_API_URL."
            )
        try:
            timeout = float(env.get("REFACTOR_LOOP_TIMEOUT_SEC", "120"))
        except (TypeError, ValueError) as e:
            raise ProviderError("REFACTOR_LOOP_TIMEOUT_SEC должен быть числом") from e
        max_tokens = env.get("REFACTOR_LOOP_MAX_TOKENS")
        if max_tokens is not None:
            try:
                max_tokens = int(max_tokens)
                if max_tokens <= 0:
                    raise ValueError
            except (TypeError, ValueError) as e:
                raise ProviderError(
                    "REFACTOR_LOOP_MAX_TOKENS должен быть положительным целым числом"
                ) from e
        return cls(api_url, api_key, model, timeout=timeout, max_tokens=max_tokens)

    @property
    def endpoint(self):
        if self.api_url.endswith("/chat/completions"):
            return self.api_url
        return self.api_url + "/chat/completions"

    def ask(self, role, prompt):
        """Отправляет промпт напрямую в API и возвращает ответ без input()/clipboard."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise ProviderError("Промпт для API пуст")
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
        }
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        print(f">>> Автоматический запрос к ИИ ({role})", flush=True)
        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:800]
            except Exception:
                detail = ""
            raise ProviderError(f"API вернул HTTP {e.code}: {detail or e.reason}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ProviderError(f"Не удалось связаться с API: {e}") from e
        try:
            data = json.loads(raw.decode("utf-8"))
            content = data["choices"][0]["message"]["content"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
            raise ProviderError("API вернул нестандартный или повреждённый ответ") from e
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise ProviderError("API вернул пустой ответ")
        return content.strip()


class ClipboardRelay(Provider):
    """Legacy-режим: только если пользователь явно выбрал --manual."""

    def __init__(self):
        self.clipboard = _clipboard()

    def _copy(self, text):
        if self.clipboard is None:
            print("pyperclip не установлен: промпт можно взять из .refactor_loop/round_*_prompt.md, "
                  "ответ загрузить клавишей f.", flush=True)
            return False
        try:
            self.clipboard.copy(text)
            return True
        except Exception as e:
            print(f"Не удалось записать в буфер ({e}). Промпт сохранён в "
                  ".refactor_loop/round_*_prompt.md, ответ загрузи клавишей f.", flush=True)
            return False

    def _paste(self):
        if self.clipboard is None:
            print("pyperclip не установлен: используй f (файл с ответом).", flush=True)
            return ""
        try:
            return self.clipboard.paste() or ""
        except Exception as e:
            print(f"Не удалось прочитать буфер ({e}). Используй f (файл с ответом).", flush=True)
            return ""

    def ask(self, role, prompt):
        copied = self._copy(prompt)
        destination = "в буфере" if copied else "сохранён в .refactor_loop/round_*_prompt.md"
        print(f"\n>>> Промпт ({len(prompt)} симв.) {destination}. "
              f"Вставь в {SITES.get(role, role)} (новый чат).", flush=True)
        sent = prompt.replace("\r\n", "\n").strip()
        while True:
            try:
                cmd = prompt_input(
                    "Нажми на сайте Copy у ответа, затем Enter "
                    "[c=снова промпт, f=из файла, x=ответ негоден, q=выход]: "
                ).strip().lower()
            except EOFError as e:
                raise Quit from e
            if cmd == "q":
                raise Quit
            if cmd == "x":
                return None
            if cmd == "c":
                self._copy(prompt)
                continue
            if cmd == "f":
                try:
                    path = prompt_input("Путь к файлу: ").strip().strip('"')
                except EOFError as e:
                    raise Quit from e
                try:
                    text = Path(path).read_text("utf-8-sig")
                except (OSError, UnicodeError) as e:
                    print(f"Не удалось прочитать файл: {e}", flush=True)
                    continue
            else:
                text = self._paste()
            text = text.replace("\r\n", "\n").strip()
            if text and text != sent:
                return text
            print("В буфере пусто или всё ещё промпт.", flush=True)
