"""Статический контракт `assets/mic.js`: React-поле и безопасный старт записи."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_SOURCE = (_ROOT / 'assets' / 'mic.js').read_text(encoding='utf-8')


def test_mic_inserts_text_through_prototype_value_setter() -> None:
    """Текст вставляется сеттером прототипа до `input`, иначе React теряет значение."""
    insertion = _SOURCE[_SOURCE.index('function insertText(') : _SOURCE.index('async function upload(')]

    assert 'Object.getOwnPropertyDescriptor' in _SOURCE
    assert 'descriptor.set.call(field, value)' in _SOURCE
    assert insertion.index('setFieldValue(field,') < insertion.index("dispatchEvent(new Event('input'")


def test_mic_scopes_field_and_status_to_clicked_composer() -> None:
    """Микрофон ищет поле и статус в карточке композера нажатой кнопки."""
    assert "closest('[data-composer-card]')" in _SOURCE
    assert 'function composerOf(node)' in _SOURCE
    assert 'function fieldOf(node)' in _SOURCE
    assert 'function statusOf(node)' in _SOURCE
    assert 'const field = fieldOf(node);' in _SOURCE
    assert 'const status = statusOf(node);' in _SOURCE
    assert 'composer.querySelector(FIELD)' in _SOURCE
    assert 'composer.querySelector(STATUS)' in _SOURCE
    assert "insertText(String(payload.text || '').trim(), node);" in _SOURCE
    assert 'const status = document.querySelector(STATUS);' not in _SOURCE


def test_mic_guards_double_start_and_releases_stream_on_failure() -> None:
    """Повторный клик до `getUserMedia` и ошибка конструктора не запускают вторую запись."""
    recording = _SOURCE[
        _SOURCE.index('function startRecording(') : _SOURCE.index("document.addEventListener(\n    'click'")
    ]

    assert 'let starting = false;' in _SOURCE
    assert 'if (starting) return;' in _SOURCE
    assert recording.index('if (starting) return;') < recording.index('navigator.mediaDevices')
    assert 'starting = true;' in recording
    assert 'starting = false;' in recording
    assert 'catch (error)' in recording
    assert 'release();' in recording
    assert 'recorder = null;' in recording
