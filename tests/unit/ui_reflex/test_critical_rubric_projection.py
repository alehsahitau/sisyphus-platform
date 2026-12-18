"""Проекция причин деградации критической рубрики в уведомление чата."""

from __future__ import annotations

import pytest

from src.application.events import EventKind, RunStatus
from src.ui_reflex.projection import ChatView


@pytest.mark.parametrize(
    ('reason', 'locale', 'needle'),
    [
        ('rubric_grader_error', 'ru', 'критический результат'),
        ('rubric_grader_error', 'en', 'critical result'),
        ('rubric_max_iterations', 'ru', 'критический результат'),
        ('rubric_max_iterations', 'en', 'critical result'),
    ],
)
def test_critical_rubric_degraded_reason_translated(reason: str, locale: str, needle: str) -> None:
    """Код причины критической рубрики показывается локализованным текстом."""
    view = ChatView(locale=locale)

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.DEGRADED.value, 'degraded_reason': reason},
    )

    assert reason not in view.notice
    assert needle in view.notice
