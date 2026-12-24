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
import math
import threading
from typing import TYPE_CHECKING, Any

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.config.speech import AUDIO_MIME_SUFFIXES
from src.infrastructure.logging.logger import get_logger

if TYPE_CHECKING:
    from src.infrastructure.config.speech import SpeechConfig

__all__ = ['WhisperTranscriber']

_log = get_logger(__name__)


def _duration_of(info: Any) -> float:
    """Извлечь общую длительность записи из ответа модели; `0` — неизвестна."""
    try:
        return float(getattr(info, 'duration', 0.0) or 0.0)
    except TypeError, ValueError:
        return 0.0


def _metadata_duration(container: Any, av_time_base: int) -> float | None:
    """Вернуть максимальную положительную длительность из метаданных контейнера."""
    candidates: list[float] = []
    raw_duration = getattr(container, 'duration', None)
    if raw_duration and raw_duration > 0:
        candidates.append(float(raw_duration) / float(av_time_base))
    for stream in container.streams:
        if getattr(stream, 'type', '') != 'audio':
            continue
        stream_duration = getattr(stream, 'duration', None)
        time_base = getattr(stream, 'time_base', None)
        if stream_duration and stream_duration > 0 and time_base is not None:
            try:
                candidates.append(float(stream_duration * time_base))
            except (TypeError, ValueError) as exc:
                _log.debug(
                    'голосовой ввод: длительность потока не прочитана',
                    extra={'error_type': type(exc).__name__},
                )
                continue
    known = [value for value in candidates if math.isfinite(value) and value > 0]
    return max(known) if known else None


def _demuxed_duration(container: Any, limit_seconds: float) -> float | None:
    """Оценить конец последнего аудиопакета без декодирования, остановившись на лимите."""
    audio_streams = [stream for stream in container.streams if getattr(stream, 'type', '') == 'audio']
    if not audio_streams:
        return None
    last_end = 0.0
    for packet in container.demux(audio_streams):
        pts = getattr(packet, 'pts', None)
        time_base = getattr(packet, 'time_base', None)
        if pts is None or time_base is None:
            continue
        end = float((pts + (getattr(packet, 'duration', 0) or 0)) * time_base)
        if math.isfinite(end) and end > last_end:
            last_end = end
            if last_end > limit_seconds:
                return last_end
    return last_end if last_end > 0 else None


def _probe_duration(audio: bytes, *, limit_seconds: float) -> float | None:
    """Оценить длительность контейнера через PyAV без декодирования аудио.

    Метаданные контейнера/потока бывают отсутствуют или неточны (например, у
    MediaRecorder webm); найденное значение — только ранний фильтр, а точная
    проверка остаётся после `model.transcribe` по `info.duration` и `segment.end`.
    """
    try:
        import av  # noqa: PLC0415 - тяжёлая нативная зависимость только на пути распознавания
    except ImportError as exc:
        _log.debug('голосовой ввод: PyAV недоступен для ранней проверки', extra={'error_type': type(exc).__name__})
        return None
    try:
        with av.open(io.BytesIO(audio)) as container:
            known = _metadata_duration(container, av.time_base)
            if known is not None:
                return known
            return _demuxed_duration(container, limit_seconds)
    except Exception as exc:  # noqa: BLE001 - повреждённый контейнер проверит декодер
        _log.debug(
            'голосовой ввод: длительность до декодирования не определена',
            extra={'error_type': type(exc).__name__},
        )
        return None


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
        suffix = AUDIO_MIME_SUFFIXES.get(media_type)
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
        early_duration = _probe_duration(audio, limit_seconds=self._config.max_audio_seconds)
        if early_duration is not None and early_duration > self._config.max_audio_seconds:
            raise SpeechRejectedError('too_long', 'Запись слишком длинная.')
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
