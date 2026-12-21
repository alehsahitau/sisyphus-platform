"""Прикладной фасад голосового ввода: предел записи и распознавание.

HTTP-граница получает лимит и метод из этого сервиса, а не из конфигурации
инфраструктурного адаптера: адаптер и его настройки остаются внутренними
деталями речевого контура.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.speech.ports import SpeechTranscriptionPort

__all__ = ['SpeechTranscriptionService']


class SpeechTranscriptionService:
    """Распознавание короткой записи с пределом размера до чтения тела."""

    def __init__(self, *, transcriber: SpeechTranscriptionPort, max_audio_bytes: int) -> None:
        """Запомнить порт и предел записи.

        Args:
            transcriber: Реализация локального STT.
            max_audio_bytes: Максимальный размер записи в байтах; проверяется
                до декодирования и загрузки модели.

        Raises:
            ValueError: Предел не положителен.
        """
        if max_audio_bytes <= 0:
            raise ValueError('SpeechTranscriptionService: max_audio_bytes должен быть положительным')
        self._transcriber = transcriber
        self._max_audio_bytes = max_audio_bytes

    @property
    def max_audio_bytes(self) -> int:
        """Вернуть предел размера записи в байтах."""
        return self._max_audio_bytes

    def transcribe(self, audio: bytes, *, content_type: str) -> str:
        """Распознать запись через порт; ошибки прикладных типов пробрасываются."""
        return self._transcriber.transcribe(audio, content_type=content_type)
