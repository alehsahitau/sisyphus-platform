"""Голосовой ввод различает коды отказа и приносит подписи из каталога."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from src.infrastructure.config.features import FeatureState
from src.ui_reflex.chat import composer_actions as module

if TYPE_CHECKING:
    import pytest

_ROOT = Path(__file__).resolve().parents[3]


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


def test_mic_script_maps_rejection_codes_to_labels() -> None:
    """`assets/mic.js` выбирает подпись по машинному коду ответа `/api/transcribe`."""
    source = (_ROOT / 'assets' / 'mic.js').read_text(encoding='utf-8')
    mapping = {
        'speech_unavailable': 'data-mic-unavailable',
        'unsupported_audio': 'data-mic-unsupported',
        'too_large': 'data-mic-too-large',
        'too_long': 'data-mic-too-long',
        'empty_audio': 'data-mic-empty-audio',
        'empty_transcript': 'data-mic-empty-transcript',
        'unauthenticated': 'data-mic-auth-required',
        'csrf_rejected': 'data-mic-csrf',
    }

    for code, attribute in mapping.items():
        assert f"'{code}': '{attribute}'" in source, (code, attribute)
