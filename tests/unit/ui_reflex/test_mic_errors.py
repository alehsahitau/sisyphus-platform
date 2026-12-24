"""Голосовой ввод различает коды отказа и приносит подписи из каталога."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from src.application.errors import SPEECH_REJECTED_CODES, SPEECH_REJECTED_HTTP_STATUS, SpeechRejectedError
from src.infrastructure.config.features import FeatureState
from src.infrastructure.config.speech import (
    AUDIO_MIME_SUFFIXES,
    DEFAULT_RECORDING_MIME,
    PREFERRED_RECORDING_MIME,
)
from src.ui_reflex.chat import composer_actions as module
from src.ui_reflex.i18n import CATALOGS

if TYPE_CHECKING:
    import pytest

_ROOT = Path(__file__).resolve().parents[3]
_JS = _ROOT / 'assets' / 'mic.js'
_EXPECTED_FAILURE_CODES = frozenset(SPEECH_REJECTED_CODES) | {
    'speech_unavailable',
    'unauthenticated',
    'csrf_rejected',
}

_EXPECTED_HTTP_STATUS = {
    'unsupported_audio': 415,
    'too_large': 413,
    'too_long': 413,
    'empty_audio': 422,
    'empty_transcript': 422,
}


class _Features:
    composer_attach = FeatureState.SOON
    composer_mic = FeatureState.ON


def _tree(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(module, 'FEATURES', _Features())
    return json.dumps(module.composer_actions().render(), ensure_ascii=False).replace('\\"', '"')


def test_mic_markup_carries_distinct_failure_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """У каждого отказа своя подпись в разметке, а не один общий `mic_failed`."""
    tree = _tree(monkeypatch)

    for marker in (
        'data-mic-unsupported',
        'data-mic-too-large',
        'data-mic-too-long',
        'data-mic-empty-audio',
        'data-mic-empty-transcript',
        'data-mic-auth-required',
        'data-mic-csrf',
        'data-mic-failed',
    ):
        assert marker in tree, marker


def test_mic_markup_maps_every_failure_code_to_i18n_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """Коды отказа, разметка и оба каталога i18n связаны одним словарём."""
    tree = _tree(monkeypatch)
    assert set(module._MIC_FAILURE_ATTRS) == _EXPECTED_FAILURE_CODES
    attr_to_key = dict(module._MIC_STRINGS)

    for code in sorted(_EXPECTED_FAILURE_CODES):
        attribute = module._MIC_FAILURE_ATTRS[code]
        assert f'data-mic-error-{code}' in tree
        assert attribute in tree
        key = attr_to_key[attribute]
        assert key in CATALOGS['ru']
        assert key in CATALOGS['en']


def test_mic_markup_takes_limit_and_mime_from_speech_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Предел и MIME в разметке — из SpeechConfig, а не из копии в JS."""
    tree = _tree(monkeypatch)

    assert f'data-mic-max-seconds":"{int(module.SPEECH.max_audio_seconds)}' in tree
    assert f'data-mic-mime-type":"{PREFERRED_RECORDING_MIME}' in tree
    assert f'data-mic-fallback-mime":"{DEFAULT_RECORDING_MIME}' in tree
    assert DEFAULT_RECORDING_MIME in AUDIO_MIME_SUFFIXES
    assert PREFERRED_RECORDING_MIME.split(';', 1)[0] in AUDIO_MIME_SUFFIXES


def test_speech_rejected_http_status_matches_codes_and_composer_markup() -> None:
    """HTTP-статусы, коды отказа и маппинг атрибутов композера согласованы."""
    assert SPEECH_REJECTED_HTTP_STATUS == _EXPECTED_HTTP_STATUS
    assert set(SPEECH_REJECTED_HTTP_STATUS) == SPEECH_REJECTED_CODES
    assert set(module._MIC_SPEECH_FAILURES) == SPEECH_REJECTED_CODES
    assert set(module._MIC_FAILURE_ATTRS) == _EXPECTED_FAILURE_CODES

    for code, status in _EXPECTED_HTTP_STATUS.items():
        assert SpeechRejectedError(code, 'Запись отклонена.').http_status == status


def test_mic_script_uses_markup_contract_without_local_copies() -> None:
    """`assets/mic.js` читает MIME, предел и карту отказов из разметки."""
    source = _JS.read_text(encoding='utf-8')

    assert 'FAILURE_LABEL_ATTRS' not in source
    assert 'DEFAULT_MAX_SECONDS' not in source
    assert 'audio/webm' not in source
    assert 'data-mic-error-' in source
    assert 'data-mic-mime-type' in source
    assert 'data-mic-fallback-mime' in source
    assert 'data-mic-max-seconds' in source
    for code in SPEECH_REJECTED_CODES:
        assert code not in source
