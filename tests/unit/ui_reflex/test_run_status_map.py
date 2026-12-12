"""Единая карта статусов запуска: тон бейджа и цвет точки не расходятся."""

from __future__ import annotations

from src.application.events import RunStatus
from src.ui_reflex.chat.components import _STATUS_DOT_COLORS, _TONE_DOT_COLORS
from src.ui_reflex.projection import RUN_STATUS_TONES


def test_every_run_status_has_a_tone() -> None:
    """Карта тонов покрывает `RunStatus` целиком, без пропусков."""
    assert set(RUN_STATUS_TONES) == {status.value for status in RunStatus}


def test_chat_dot_colors_derive_from_the_canonical_tone_map() -> None:
    """Цвет точки в чате выводится из той же карты, что и бейдж workspace."""
    assert set(_STATUS_DOT_COLORS) == set(RUN_STATUS_TONES)
    for status, tone in RUN_STATUS_TONES.items():
        assert _STATUS_DOT_COLORS[status] == _TONE_DOT_COLORS[tone]
