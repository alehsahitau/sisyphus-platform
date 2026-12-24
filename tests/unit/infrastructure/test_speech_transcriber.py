"""Транскрайбер: пределы записи, склейка сегментов и честная недоступность."""

from __future__ import annotations

import io
import threading
import wave
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.config.speech import (
    AUDIO_MIME_SUFFIXES,
    DEFAULT_RECORDING_MIME,
    PREFERRED_RECORDING_MIME,
    SpeechConfig,
)
from src.infrastructure.speech.transcriber import WhisperTranscriber, _probe_duration

if TYPE_CHECKING:
    from collections.abc import Iterator


def _wav_bytes(seconds: float, *, rate: int = 8000) -> bytes:
    """Собрать WAV с известной длительностью без реального аудиоконтента."""
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b'\x00\x00' * int(rate * seconds))
    return buffer.getvalue()


class _FakeModel:
    """Модель-двойник: отдаёт заданные сегменты и запоминает параметры вызова."""

    def __init__(self, segments: list[Any]) -> None:
        self.segments = segments
        self.calls: list[dict[str, Any]] = []

    def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Iterator[Any], Any]:
        self.calls.append({'audio': audio, **kwargs})
        return iter(self.segments), SimpleNamespace(language='ru')


def _segment(text: str, end: float) -> Any:
    return SimpleNamespace(text=text, end=end)


@pytest.fixture(autouse=True)
def _no_real_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тесты не грузят веса: `_load` подменяется в каждом сценарии."""
    del monkeypatch


def test_supported_formats_map_to_container_suffixes() -> None:
    """Браузер присылает `audio/webm;codecs=opus` — расширение берётся без параметров."""
    transcriber = WhisperTranscriber(SpeechConfig())

    assert transcriber.suffix_for('audio/webm;codecs=opus') == 'webm'
    assert transcriber.suffix_for('audio/ogg') == 'ogg'


@pytest.mark.parametrize(('content_type', 'suffix'), sorted(AUDIO_MIME_SUFFIXES.items()))
def test_every_declared_audio_mime_maps_to_its_container_suffix(content_type: str, suffix: str) -> None:
    """Весь реестр `AUDIO_MIME_SUFFIXES` обслуживается без отдельной карты в транскрайбере."""
    transcriber = WhisperTranscriber(SpeechConfig())

    assert transcriber.suffix_for(content_type) == suffix
    assert transcriber.suffix_for(f'{content_type};codecs=opus') == suffix


def test_default_and_preferred_recording_mime_are_supported() -> None:
    """MIME из разметки композера входят в единый реестр SpeechConfig."""
    assert DEFAULT_RECORDING_MIME in AUDIO_MIME_SUFFIXES
    assert PREFERRED_RECORDING_MIME.split(';', 1)[0] in AUDIO_MIME_SUFFIXES
    assert WhisperTranscriber(SpeechConfig()).suffix_for(PREFERRED_RECORDING_MIME) == 'webm'


def test_unknown_format_is_rejected() -> None:
    """Неизвестный контейнер не доходит до декодера."""
    transcriber = WhisperTranscriber(SpeechConfig())

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.suffix_for('application/pdf')

    assert error.value.code == 'unsupported_audio'


def test_disabled_transcriber_is_unavailable() -> None:
    """Выключенная фича отвечает недоступностью, а не пустым текстом."""
    transcriber = WhisperTranscriber(SpeechConfig(enabled=False))

    with pytest.raises(SpeechUnavailableError):
        transcriber.transcribe(b'audio', content_type='audio/webm')


def test_empty_and_oversized_audio_are_rejected() -> None:
    """Пустая и слишком большая запись не грузят модель."""
    transcriber = WhisperTranscriber(SpeechConfig(max_audio_bytes=1024))

    with pytest.raises(SpeechRejectedError) as empty:
        transcriber.transcribe(b'', content_type='audio/webm')
    with pytest.raises(SpeechRejectedError) as large:
        transcriber.transcribe(b'x' * 1025, content_type='audio/webm')

    assert empty.value.code == 'empty_audio'
    assert large.value.code == 'too_large'


def test_segments_are_joined_into_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сегменты склеиваются в одну строку: композер получает готовый текст."""
    transcriber = WhisperTranscriber(SpeechConfig())
    model = _FakeModel([_segment(' привет ', 1.0), _segment('мир', 2.5)])
    monkeypatch.setattr(transcriber, '_load', lambda: model)

    text = transcriber.transcribe(b'audio', content_type='audio/webm')

    assert text == 'привет мир'
    call = model.calls[0]
    assert call['language'] == 'ru'
    assert call['beam_size'] == 1
    assert call['vad_filter'] is True
    assert call['condition_on_previous_text'] is False


def test_silence_is_reported_as_empty_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тишина — не пустой ответ: клиент должен сказать «не распознано»."""
    transcriber = WhisperTranscriber(SpeechConfig())
    monkeypatch.setattr(transcriber, '_load', lambda: _FakeModel([_segment('   ', 1.0)]))

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.transcribe(b'audio', content_type='audio/webm')

    assert error.value.code == 'empty_transcript'


def test_probe_duration_reads_container_metadata_without_decoding() -> None:
    """PyAV отдаёт известную длительность WAV до вызова модели."""
    assert _probe_duration(_wav_bytes(1.5), limit_seconds=10.0) == pytest.approx(1.5, abs=0.1)


def test_known_duration_over_limit_is_rejected_before_model_and_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Известная длительность выше лимита отсекает запись до загрузки модели и декодера."""
    transcriber = WhisperTranscriber(SpeechConfig(max_audio_seconds=1.0))

    def _deny_load() -> Any:
        raise AssertionError('модель и decode_audio не должны вызываться')

    monkeypatch.setattr(transcriber, '_load', _deny_load)

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.transcribe(_wav_bytes(2.0), content_type='audio/wav')

    assert error.value.code == 'too_long'


def test_too_long_recording_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запись дольше предела отклоняется, а не режется молча."""
    transcriber = WhisperTranscriber(SpeechConfig(max_audio_seconds=2.0))
    monkeypatch.setattr(transcriber, '_load', lambda: _FakeModel([_segment('долго', 3.0)]))

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.transcribe(b'audio', content_type='audio/webm')

    assert error.value.code == 'too_long'


def test_model_failure_is_reported_once_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка загрузки весов не повторяется на каждый запрос."""
    import src.infrastructure.speech.transcriber as module  # noqa: PLC0415 - подмена импорта внутри загрузки

    attempts: list[str] = []

    class _Broken:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            attempts.append('load')
            raise OSError('нет весов')

    monkeypatch.setattr(module, 'WhisperModel', _Broken, raising=False)
    monkeypatch.setitem(__import__('sys').modules, 'faster_whisper', SimpleNamespace(WhisperModel=_Broken))
    transcriber = WhisperTranscriber(SpeechConfig())

    with pytest.raises(SpeechUnavailableError):
        transcriber.transcribe(b'audio', content_type='audio/webm')
    with pytest.raises(SpeechUnavailableError):
        transcriber.transcribe(b'audio', content_type='audio/webm')

    assert attempts == ['load']


def test_too_long_by_duration_is_rejected_before_iteration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Известная длительность записи отсекает её до декодирования сегментов."""
    transcriber = WhisperTranscriber(SpeechConfig(max_audio_seconds=2.0))

    class _UniteratedSegments:
        iterated = False
        closed = False

        def __iter__(self) -> _UniteratedSegments:
            return self

        def __next__(self) -> Any:
            self.iterated = True
            raise AssertionError('сегменты не должны запрашиваться при превышении длительности')

        def close(self) -> None:
            self.closed = True

    segments = _UniteratedSegments()

    class _DurationModel:
        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Any, Any]:
            del audio, kwargs
            return segments, SimpleNamespace(language='ru', duration=5.0)

    monkeypatch.setattr(transcriber, '_load', _DurationModel)

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.transcribe(b'audio', content_type='audio/webm')

    assert error.value.code == 'too_long'
    assert segments.iterated is False
    assert segments.closed is True


def test_too_long_segment_closes_lazy_generator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Если длительность неизвестна, превышение сегмента тоже закрывает генератор."""
    transcriber = WhisperTranscriber(SpeechConfig(max_audio_seconds=2.0))

    class _LongSegments:
        def __init__(self) -> None:
            self.pulled = 0
            self.closed = False

        def __iter__(self) -> _LongSegments:
            return self

        def __next__(self) -> Any:
            self.pulled += 1
            if self.pulled == 1:
                return _segment('долго', 3.0)
            raise AssertionError('после превышения длительности генератор не должен читаться')

        def close(self) -> None:
            self.closed = True

    segments = _LongSegments()

    class _UnknownDurationModel:
        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Any, Any]:
            del audio, kwargs
            return segments, SimpleNamespace(language='ru', duration=0.0)

    monkeypatch.setattr(transcriber, '_load', _UnknownDurationModel)

    with pytest.raises(SpeechRejectedError) as error:
        transcriber.transcribe(b'audio', content_type='audio/webm')

    assert error.value.code == 'too_long'
    assert segments.pulled == 1
    assert segments.closed is True


def test_lazy_segment_iteration_is_serialized(monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: C901 - два потока
    """Второй transcribe ждёт, пока первый не закончит обход ленивого генератора."""
    transcriber = WhisperTranscriber(SpeechConfig())
    started = threading.Event()
    release = threading.Event()
    overlap = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    class _BlockingSegments:
        def __init__(self) -> None:
            self._done = False

        def __iter__(self) -> _BlockingSegments:
            return self

        def __next__(self) -> Any:
            if self._done:
                raise StopIteration
            self._done = True
            started.set()
            release.wait(timeout=2.0)
            return _segment('готово', 1.0)

        def close(self) -> None:
            self._done = True

    class _LazyModel:
        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Any, Any]:
            nonlocal calls
            del audio, kwargs
            with calls_lock:
                calls += 1
                if calls > 1:
                    overlap.set()
            return _BlockingSegments(), SimpleNamespace(language='ru', duration=1.0)

    monkeypatch.setattr(transcriber, '_load', _LazyModel)
    results: list[str] = []
    errors: list[BaseException] = []
    second_started = threading.Event()

    def _first() -> None:
        try:
            results.append(transcriber.transcribe(b'first', content_type='audio/webm'))
        except BaseException as exc:  # noqa: BLE001 - тест должен увидеть любую ошибку потока
            errors.append(exc)

    def _second() -> None:
        second_started.set()
        try:
            results.append(transcriber.transcribe(b'second', content_type='audio/webm'))
        except BaseException as exc:  # noqa: BLE001 - тест должен увидеть любую ошибку потока
            errors.append(exc)

    first = threading.Thread(target=_first)
    second = threading.Thread(target=_second)
    first.start()
    try:
        assert started.wait(timeout=2.0)
        second.start()
        assert second_started.wait(timeout=2.0)
        # Даём второму потоку шанс дойти до блокировки, если она не держится.
        overlapped = overlap.wait(timeout=0.2)
    finally:
        release.set()
        first.join(timeout=2.0)
        second.join(timeout=2.0)

    assert overlapped is False
    assert errors == []
    assert results == ['готово', 'готово']
    assert calls == 2


def test_parallel_calls_load_model_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Одновременные первые вызовы не загружают веса модели дважды."""
    import sys  # noqa: PLC0415 - подмена тяжёлого импорта внутри `_load`

    loads: list[str] = []
    loads_lock = threading.Lock()

    class _CountedModel:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            with loads_lock:
                loads.append('load')

        def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Any, Any]:
            del audio, kwargs
            return iter([_segment('ответ', 0.5)]), SimpleNamespace(language='ru', duration=0.5)

    monkeypatch.setitem(sys.modules, 'faster_whisper', SimpleNamespace(WhisperModel=_CountedModel))
    transcriber = WhisperTranscriber(SpeechConfig())
    barrier = threading.Barrier(4)
    results: list[str] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            barrier.wait(timeout=2.0)
            results.append(transcriber.transcribe(b'audio', content_type='audio/webm'))
        except BaseException as exc:  # noqa: BLE001 - тест должен увидеть любую ошибку потока
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2.0)

    assert errors == []
    assert results == ['ответ'] * 4
    assert loads == ['load']
