"""Порт локального распознавания речи для голосового ввода.

Аудио живёт только в памяти одного запроса: порт не сохраняет байты, не знает
про HTTP и сессии. Реализация — инфраструктурный адаптер локального STT.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ['SpeechTranscriptionPort']


@runtime_checkable
class SpeechTranscriptionPort(Protocol):
    """Распознать короткую запись в текст без хранения аудио."""

    def transcribe(self, audio: bytes, *, content_type: str) -> str:
        """Распознать запись целиком и вернуть текст одной строкой.

        Args:
            audio: Байты записи в формате браузера.
            content_type: `Content-Type` записи без параметров не обязан
                совпадать по регистру; реализация нормализует значение.

        Returns:
            Распознанный текст без ведущих и замыкающих пробелов.

        Raises:
            SpeechUnavailableError: Распознавание выключено или модель не загрузилась.
            SpeechRejectedError: Формат, размер, длительность или пустой результат.
        """
        ...
