"""Прикладной фасад голосового ввода: предел записи, слот и распознавание.

HTTP-граница получает лимит и метод из этого сервиса, а не из конфигурации
инфраструктурного адаптера: адаптер и его настройки остаются внутренними
деталями речевого контура.

Инференс сериализован и блокирует поток, поэтому активных распознаваний
немного: слот `TranscriptionAdmissionGate` отказывает сразу, без очереди и
без чтения следующего тела в память.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.speech.ports import SpeechTranscriptionPort

__all__ = [
    'DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS',
    'MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS',
    'TRANSCRIPTION_BUSY_RETRY_AFTER_SECONDS',
    'SpeechTranscriptionService',
    'TranscriptionAdmissionGate',
]

#: По умолчанию одно активное распознавание: второй запрос не занимает буфер.
DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS = 1

#: Верхняя граница настройки: больше двух параллельных буферов записи не нужно.
MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS = 2

#: Пауза для `Retry-After`, пока слот занят другим распознаванием.
TRANSCRIPTION_BUSY_RETRY_AFTER_SECONDS = 5


class TranscriptionAdmissionGate:
    """Неблокирующий счётчик одновременных распознаваний без очереди."""

    def __init__(self, *, max_concurrent: int = DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS) -> None:
        """Задать число одновременных слотов в допустимых пределах.

        Args:
            max_concurrent: Сколько распознаваний может исполняться одновременно.

        Raises:
            ValueError: Число слотов вне границ 1..2.
        """
        if not 1 <= max_concurrent <= MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS:
            raise ValueError(
                'TranscriptionAdmissionGate: max_concurrent должен быть от 1 до '
                f'{MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS}'
            )
        self._max_concurrent = max_concurrent
        self._active = 0
        self._lock = threading.Lock()

    @property
    def max_concurrent(self) -> int:
        """Вернуть максимальное число одновременных распознаваний."""
        return self._max_concurrent

    @property
    def active(self) -> int:
        """Сколько слотов занято сейчас."""
        with self._lock:
            return self._active

    @property
    def busy_retry_after_seconds(self) -> int:
        """Через сколько секунд повторять запрос при занятом слоте."""
        return TRANSCRIPTION_BUSY_RETRY_AFTER_SECONDS

    def try_acquire(self) -> bool:
        """Занять слот без ожидания; `False`, если все слоты уже заняты."""
        with self._lock:
            if self._active >= self._max_concurrent:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        """Освободить ранее занятый слот.

        Raises:
            RuntimeError: Слот не был занят — нарушен парный контракт вызова.
        """
        with self._lock:
            if self._active <= 0:
                raise RuntimeError('TranscriptionAdmissionGate: освобождение незанятого слота')
            self._active -= 1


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
