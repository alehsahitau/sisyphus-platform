"""Логгер проекции: редуктор не зависит от приложения и принимает логгер снаружи.

Редуктор не знает форматтеры, уровни и фильтры приложения. Сервер передаёт свой
логгер, а без инъекции используется stdlib-дефолт; подмена логгера не меняет
само состояние проекции.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.events import EventKind
from src.ui_reflex.projection.chat import ChatView, run_activity_view

if TYPE_CHECKING:
    import pytest


def test_default_logger_is_the_reducer_stdlib_logger() -> None:
    """Без инъекции используется stdlib-логгер редуктора, а не логгер приложения."""
    view = ChatView()

    assert isinstance(view.logger, logging.Logger)
    assert view.logger.name == 'src.ui_reflex.projection.chat'


def test_injected_logger_receives_reducer_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Серверный логгер получает предупреждение редуктора."""
    logger = logging.getLogger('test.projection.chat')
    with caplog.at_level(logging.WARNING, logger='test.projection.chat'):
        view = ChatView(logger=logger)
        view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={})

    messages = [record.getMessage() for record in caplog.records]
    assert any('run.terminal без статуса' in message for message in messages)


def test_logger_does_not_participate_in_projection_equality() -> None:
    """Разные логгеры не делают проекции разными: сравнение — про данные."""
    left = ChatView(logger=logging.getLogger('test.projection.left'))
    right = ChatView(logger=logging.getLogger('test.projection.right'))

    assert left == right


def test_run_activity_view_accepts_injected_logger() -> None:
    """Публичная граница истории принимает логгер и не создаёт свой."""
    logger = logging.getLogger('test.projection.activity')

    assert run_activity_view([], logger=logger) == []
