"""Локальное распознавание речи для голосового ввода в композер.

Модуль закрывает один сценарий: короткая запись из браузера превращается в
текст, который пользователь видит в поле ввода до отправки. Поэтому здесь нет
диаризации, таймкодов и сохранения аудио: байты живут в памяти одного запроса.

Модель загружается лениво и один раз на процесс: старт UI не должен ждать
`small` в int8, а первый голосовой ввод ждёт. Загрузка и инференс блокируют
поток, поэтому вызывающий код уводит их в рабочий поток, а не в event loop.
"""

from __future__ import annotations

import io
import threading
from typing import TYPE_CHECKING, Any

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.logging.logger import get_logger

if TYPE_CHECKING:
    from src.infrastructure.config.speech import SpeechConfig

__all__ = ['WhisperTranscriber']

_log = get_logger(__name__)

#: Форматы, которые присылает `MediaRecorder` в поддерживаемых браузерах.
_AUDIO_SUFFIXES: dict[str, str] = {
    'audio/webm': 'webm',
    'audio/ogg': 'ogg',
    'audio/mp4': 'mp4',
    'audio/mpeg': 'mp3',
    'audio/wav': 'wav',
    'audio/x-wav': 'wav',
}


def _duration_of(info: Any) -> float:
    """Извлечь общую длительность записи из ответа модели; `0` — неизвестна."""
    try:
        return float(getattr(info, 'duration', 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _close_segments(segments: Any) -> None:
    """Закрыть ленивый генератор сегментов, чтобы декодер отпустил ресурсы."""
    close = getattr(segments, 'close', None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - закрытие best-effort не должно маскировать исходную ошибку
        _log.debug(
            'голосовой ввод: генератор сегментов закрыт с ошибкой',
            extra={'error_type': type(exc).__name__},
        )


class WhisperTranscriber:
    """Распознавание коротких записей через `faster-whisper`.

    Объект переиспользуется между запросами: веса модели держатся в памяти
    процесса, а загрузка защищена блокировкой, иначе два одновременных ввода
    скачивали бы и грузили модель дважды.
    """

    def __init__(self, config: SpeechConfig) -> None:
        """Запомнить настройки, не загружая модель.

        Args:
            config: Параметры распознавания и пределы входной записи.
        """
        self._config = config
        self._model: Any | None = None
        self._lock = threading.Lock()
        # Инференс сериализован: две одновременные записи конкурировали бы за
        # одни и те же потоки CTranslate2 и обе стали бы непредсказуемо долгими.
        self._infer_lock = threading.Lock()
        self._failure: str = ''

    @property
    def config(self) -> SpeechConfig:
        """Настройки, с которыми создан транскрайбер."""
        return self._config

    def suffix_for(self, content_type: str) -> str:
        """Определить расширение файла по `Content-Type` записи.

        Args:
            content_type: Заголовок запроса без параметров (`;codecs=opus`).

        Returns:
            Расширение для декодера PyAV.

        Raises:
            SpeechRejectedError: Формат не поддерживается.
        """
        media_type = content_type.split(';', 1)[0].strip().lower()
        suffix = _AUDIO_SUFFIXES.get(media_type)
        if suffix is None:
            raise SpeechRejectedError('unsupported_audio', 'Формат записи не поддерживается.')
        return suffix

    def transcribe(self, audio: bytes, *, content_type: str) -> str:
        """Распознать запись целиком и вернуть текст одной строкой.

        Args:
            audio: Байты записи в формате браузера (обычно webm/opus).
            content_type: `Content-Type` записи; определяет расширение контейнера.

        Returns:
            Распознанный текст без ведущих и замыкающих пробелов.

        Raises:
            SpeechUnavailableError: Распознавание выключено или модель не загрузилась.
            SpeechRejectedError: Формат, размер, длительность или пустой результат.
        """
        if not self._config.enabled:
            raise SpeechUnavailableError('Голосовой ввод выключен конфигурацией.')
        if not audio:
            raise SpeechRejectedError('empty_audio', 'Запись пуста.')
        if len(audio) > self._config.max_audio_bytes:
            raise SpeechRejectedError('too_large', 'Запись слишком большая.')
        suffix = self.suffix_for(content_type)
        model = self._load()
        # Блокировка держится до конца обхода ленивого генератора: декодирование
        # следующего сегмента тоже занимает потоки CTranslate2.
        with self._infer_lock:
            segments, info = model.transcribe(
                io.BytesIO(audio),
                language=self._config.language or None,
                beam_size=self._config.beam_size,
                vad_filter=self._config.vad_filter,
                condition_on_previous_text=False,
            )
            try:
                duration = _duration_of(info)
                if duration > self._config.max_audio_seconds:
                    raise SpeechRejectedError('too_long', 'Запись слишком длинная.')
                parts: list[str] = []
                for segment in segments:
                    end = float(getattr(segment, 'end', 0.0) or 0.0)
                    if end > self._config.max_audio_seconds:
                        raise SpeechRejectedError('too_long', 'Запись слишком длинная.')
                    text = str(getattr(segment, 'text', '') or '').strip()
                    if text:
                        parts.append(text)
            finally:
                _close_segments(segments)
        transcript = ' '.join(parts).strip()
        if not transcript:
            raise SpeechRejectedError('empty_transcript', 'В записи не распознано речи.')
        _log.info(
            'голосовой ввод: речь распознана',
            extra={'model': self._config.model, 'audio_bytes': len(audio), 'suffix': suffix, 'chars': len(transcript)},
        )
        return transcript

    def _load(self) -> Any:
        """Загрузить модель один раз; повторная ошибка не повторяет загрузку.

        Raises:
            SpeechUnavailableError: Пакет не установлен или веса недоступны.
        """
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            if self._failure:
                raise SpeechUnavailableError(self._failure)
            try:
                from faster_whisper import WhisperModel  # noqa: PLC0415 - тяжёлый импорт только по требованию

                self._model = WhisperModel(
                    self._config.model,
                    device=self._config.device,
                    compute_type=self._config.compute_type,
                    cpu_threads=self._config.cpu_threads,
                    num_workers=self._config.num_workers,
                    download_root=self._config.download_root or None,
                    local_files_only=self._config.local_files_only,
                )
            except Exception as exc:
                self._failure = 'Модель распознавания речи недоступна.'
                _log.error(
                    'голосовой ввод: модель не загружена',
                    extra={
                        'model': self._config.model,
                        'compute_type': self._config.compute_type,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise SpeechUnavailableError(self._failure) from exc
            _log.info(
                'голосовой ввод: модель загружена',
                extra={
                    'model': self._config.model,
                    'device': self._config.device,
                    'compute_type': self._config.compute_type,
                    'cpu_threads': self._config.cpu_threads,
                },
            )
            return self._model
