"""Транспорт до LLM. Новый провайдер (например, OpenAI-совместимый API) = подкласс Provider."""
from abc import ABC, abstractmethod
from pathlib import Path

SITES = {"critic": "Gemini: https://gemini.google.com", "coder": "Arena AI: https://arena.ai"}


class Quit(Exception):
    pass


class Provider(ABC):
    @abstractmethod
    def ask(self, role: str, prompt: str) -> str | None:
        """role: 'coder' | 'critic'. None — ответ признан негодным."""


def _clipboard():
    """pyperclip подгружается лениво: без него скрипт должен запускаться, а не падать на импорте."""
    try:
        import pyperclip
    except Exception:
        # Отсутствие механизма буфера не должно мешать первой настройке или режиму f.
        return None
    return pyperclip


def prompt_input(text=""):
    """input с гарантированной flushing-печатью: в обёртках/трубах не «зависает без вывода»."""
    print(text, end="", flush=True)
    return input()


class ClipboardRelay(Provider):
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
                cmd = prompt_input("Нажми на сайте Copy у ответа, затем Enter "
                                   "[c=снова промпт, f=из файла, x=ответ негоден, q=выход]: ").strip().lower()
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
