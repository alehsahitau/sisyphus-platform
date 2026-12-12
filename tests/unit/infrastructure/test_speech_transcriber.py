"""Транскрайбер: пределы записи, склейка сегментов и честная недоступность."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.config.speech import SpeechConfig
from src.infrastructure.speech.transcriber import WhisperTranscriber

if TYPE_CHECKING:
    from collections.abc import Iterator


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
