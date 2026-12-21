"""Тесты политики run-core: константы и форма terminal payload."""

from __future__ import annotations

from datetime import timedelta

from src.application.events import RunStatus
from src.application.runs.policy import (
    ACTIVE_RUN_STATUSES,
    CANCELLED_MESSAGE,
    STALE_INPUT_AFTER,
    STALE_INPUT_MINUTES,
    terminal_payload,
)


def test_stale_input_window_is_five_minutes() -> None:
    """Окно залипшего accepted-запуска — 5 минут."""
    assert STALE_INPUT_MINUTES == 5
    assert timedelta(minutes=5) == STALE_INPUT_AFTER


def test_active_statuses_are_exactly_three() -> None:
    """Q1-слот занимают только accepted/running/awaiting_decision."""
    assert frozenset({RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.AWAITING_DECISION}) == ACTIVE_RUN_STATUSES
    assert CANCELLED_MESSAGE != ''


def test_terminal_payload_without_error() -> None:
    """Без code/message payload содержит только статус."""
    assert terminal_payload(RunStatus.COMPLETED) == {'status': 'completed'}


def test_terminal_payload_with_error_and_extra() -> None:
    """code добавляет error; extra сливается поверх базовых полей."""
    payload = terminal_payload(
        RunStatus.FAILED,
        code='provider_unavailable',
        message='Провайдер недоступен',
        extra={'degraded_reason': 'limit'},
    )

    assert payload == {
        'status': 'failed',
        'error': {'code': 'provider_unavailable', 'message': 'Провайдер недоступен'},
        'degraded_reason': 'limit',
    }


def test_terminal_payload_message_without_code_is_ignored() -> None:
    """message без code не создаёт error-объект."""
    assert terminal_payload(RunStatus.COMPLETED, message='x') == {'status': 'completed'}


def test_terminal_payload_empty_message_becomes_empty_string() -> None:
    """code без message даёт пустую строку, а не None."""
    payload = terminal_payload(RunStatus.FAILED, code='x')

    assert payload['error'] == {'code': 'x', 'message': ''}


def test_terminal_payload_carries_error_details() -> None:
    """Машинные детали ошибки доходят до `run.terminal.error.details`."""
    payload = terminal_payload(
        RunStatus.FAILED,
        code='provider_unavailable',
        message='Провайдер недоступен',
        details={'reason': 'server_error'},
    )

    assert payload['error'] == {
        'code': 'provider_unavailable',
        'message': 'Провайдер недоступен',
        'details': {'reason': 'server_error'},
    }


def test_terminal_payload_omits_empty_details() -> None:
    """Пустые детали не создают лишний ключ в ошибке."""
    payload = terminal_payload(RunStatus.FAILED, code='x', details={})

    assert payload['error'] == {'code': 'x', 'message': ''}
