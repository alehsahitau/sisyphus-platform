"""Сборка локального распознавания речи для голосового ввода.

Фабрика отдельная, потому что транскрайбер — не use case: он не ходит в БД и
не знает про сессии, а держит веса модели в памяти процесса. Composition root
решает, когда его создать, и передаёт в контейнер.
"""

from __future__ import annotations

from src.infrastructure.config.speech import SpeechConfig
from src.infrastructure.speech.transcriber import WhisperTranscriber

__all__ = ['create_transcription_service']


def create_transcription_service(config: SpeechConfig | None = None) -> WhisperTranscriber:
    """Создать транскрайбер с настройками стенда.

    Args:
        config: Готовый конфиг; при `None` читается из env и `config/speech.toml`.

    Returns:
        Транскрайбер с ленивой загрузкой модели: старт процесса не ждёт веса.
    """
    return WhisperTranscriber(config or SpeechConfig.load())
