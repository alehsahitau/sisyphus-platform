"""Сборка локального распознавания речи для голосового ввода.

Фабрика отдельная, потому что транскрайбер — не use case: он не ходит в БД и
не знает про сессии, а держит веса модели в памяти процесса. Composition root
решает, когда его создать, и передаёт в контейнер прикладной фасад с лимитом.
"""

from __future__ import annotations

from src.application.speech.service import SpeechTranscriptionService
from src.infrastructure.config.speech import SpeechConfig
from src.infrastructure.speech.transcriber import WhisperTranscriber

__all__ = ['create_transcription_service']


def create_transcription_service(config: SpeechConfig | None = None) -> SpeechTranscriptionService:
    """Создать прикладной фасад поверх транскрайбера с настройками стенда.

    Args:
        config: Готовый конфиг; при `None` читается из env `SPEECH_*` и дефолтов `SpeechConfig`.

    Returns:
        Сервис с ленивой загрузкой модели: старт процесса не ждёт веса, а предел
        записи доступен HTTP-границе без чтения настроек адаптера.
    """
    resolved = config or SpeechConfig.load()
    return SpeechTranscriptionService(
        transcriber=WhisperTranscriber(resolved),
        max_audio_bytes=resolved.max_audio_bytes,
    )
