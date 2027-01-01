"""Интерфейс автоматических провайдеров ИИ."""
from abc import ABC, abstractmethod


class ProviderError(RuntimeError):
    """Ошибка конфигурации или обмена с ИИ."""


class Provider(ABC):
    @abstractmethod
    def ask(self, role: str, prompt: str) -> str | None:
        """role: 'coder' | 'critic'. None — пауза или негодный ответ."""


def prompt_input(text=""):
    """input только для Git-настройки/подтверждения, с гарантированной печатью."""
    print(text, end="", flush=True)
    return input()
