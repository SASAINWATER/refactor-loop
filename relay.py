"""Транспорт до LLM. Новый провайдер (например, OpenAI-совместимый API) = подкласс Provider."""
from abc import ABC, abstractmethod
from pathlib import Path

import pyperclip

SITES = {"critic": "Gemini: https://gemini.google.com", "coder": "Arena AI: https://arena.ai"}


class Quit(Exception):
    pass


class Provider(ABC):
    @abstractmethod
    def ask(self, role: str, prompt: str) -> str | None:
        """role: 'coder' | 'critic'. None — ответ признан негодным."""


class ClipboardRelay(Provider):
    def ask(self, role, prompt):
        pyperclip.copy(prompt)
        print(f"\n>>> Промпт ({len(prompt)} симв.) в буфере. Вставь в {SITES[role]} (новый чат).")
        sent = prompt.replace("\r\n", "\n").strip()
        while True:
            cmd = input("Нажми на сайте Copy у ответа, затем Enter "
                        "[c=снова промпт, f=из файла, x=ответ негоден, q=выход]: ").strip().lower()
            if cmd == "q":
                raise Quit
            if cmd == "x":
                return None
            if cmd == "c":
                pyperclip.copy(prompt)
                continue
            if cmd == "f":
                try:
                    text = Path(input("Путь к файлу: ").strip().strip('"')).read_text("utf-8-sig")
                except (OSError, UnicodeError) as e:
                    print(e)
                    continue
            else:
                text = pyperclip.paste()
            text = text.replace("\r\n", "\n").strip()
            if text and text != sent:
                return text
            print("В буфере пусто или всё ещё промпт.")
