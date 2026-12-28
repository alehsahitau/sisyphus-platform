"""Строгая проверка `resume_payload` запуска перед возобновлением графа.

Payload приходит из JSONB `app.runs.resume_payload`: его пишут только серверные
producer'ы, но повреждённая или подменённая запись не должна молча превращаться
в произвольный `Command(resume=...)`. Неизвестные поля и неверные типы дают
`ResumePayloadError`, которую worker фиксирует как `failed(runtime_contract)`
до вызова исполнителя и без side effect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.application.runs.policy import CHECKPOINT_RESUME_MARKER

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'ResumePayloadError',
    'checkpoint_resume_payload_valid',
    'resume_decisions',
]

_HITL_PAYLOAD_KEYS = frozenset({'decisions', 'budget'})
_CHECKPOINT_PAYLOAD_KEYS = frozenset({CHECKPOINT_RESUME_MARKER, 'decisions', 'budget'})
_BUDGET_KEYS = frozenset({'usage', 'elapsed_sec'})
_DECISION_TYPES = frozenset({'approve', 'reject'})


class ResumePayloadError(ValueError):
    """Нарушение контракта `resume_payload`: возобновлять запуск нельзя."""

    def __init__(self, message: str, *, reason: str) -> None:
        """Зафиксировать безопасное сообщение и машинную причину отказа."""
        super().__init__(message)
        self.message = message
        self.reason = reason


def _fail(reason: str, message: str) -> ResumePayloadError:
    """Собрать ошибку контракта без значения из payload."""
    return ResumePayloadError(message, reason=reason)


def _validate_budget(raw: object) -> None:
    """Проверить форму бюджета паузы; значения разбирает `resume_budget`."""
    if not isinstance(raw, dict):
        raise _fail('invalid_budget', 'Контракт resume_payload нарушен: бюджет должен быть объектом.')
    if set(raw) - _BUDGET_KEYS:
        raise _fail('unknown_budget_field', 'Контракт resume_payload нарушен: неизвестное поле бюджета.')


def _parse_decision(item: object) -> dict[str, str]:
    """Проверить одно решение HITL и вернуть нормализованный словарь."""
    if not isinstance(item, dict):
        raise _fail('invalid_decision', 'Контракт resume_payload нарушен: решение должно быть объектом.')
    if set(item) - {'type', 'message'}:
        raise _fail('unknown_decision_field', 'Контракт resume_payload нарушен: неизвестное поле решения.')
    decision_type = item.get('type')
    if not isinstance(decision_type, str) or decision_type not in _DECISION_TYPES:
        raise _fail('invalid_decision_type', 'Контракт resume_payload нарушен: неизвестный тип решения.')
    if decision_type == 'approve':
        if 'message' in item:
            raise _fail(
                'decision_message_not_allowed',
                'Контракт resume_payload нарушен: message недопустим для approve.',
            )
        return {'type': 'approve'}
    decision: dict[str, str] = {'type': 'reject'}
    if 'message' in item:
        message = item['message']
        if not isinstance(message, str):
            raise _fail('invalid_decision_message', 'Контракт resume_payload нарушен: message должен быть строкой.')
        if len(message) > MAX_DECISION_COMMENT_CHARS:
            raise _fail(
                'decision_message_too_long',
                f'Контракт resume_payload нарушен: message длиннее {MAX_DECISION_COMMENT_CHARS} символов.',
            )
        decision['message'] = message
    return decision


def _parse_decisions(raw: object, *, allow_empty: bool) -> tuple[dict[str, str], ...]:
    """Проверить позиционный список решений HITL и нормализовать его."""
    if not isinstance(raw, list):
        raise _fail('invalid_decisions', 'Контракт resume_payload нарушен: decisions должен быть списком.')
    if not raw and not allow_empty:
        raise _fail('decisions_empty', 'Контракт resume_payload нарушен: список decisions пуст.')
    return tuple(_parse_decision(item) for item in raw)


def _validate_top_level(payload: object, *, allowed: frozenset[str]) -> dict[str, Any]:
    """Проверить, что payload — объект только с разрешёнными ключами."""
    if not isinstance(payload, dict):
        raise _fail('payload_not_object', 'Контракт resume_payload нарушен: payload должен быть объектом.')
    if set(payload) - allowed:
        raise _fail('unknown_payload_field', 'Контракт resume_payload нарушен: неизвестное поле payload.')
    if 'budget' in payload:
        _validate_budget(payload['budget'])
    return payload


def resume_decisions(payload: Mapping[str, Any] | None) -> tuple[dict[str, str], ...]:
    """Вернуть проверенные решения HITL из `resume_payload`.

    Raises:
        ResumePayloadError: Payload не соответствует контракту HITL-resume.
    """
    checked = _validate_top_level(payload, allowed=_HITL_PAYLOAD_KEYS)
    return _parse_decisions(checked.get('decisions'), allow_empty=False)


def checkpoint_resume_payload_valid(payload: Mapping[str, Any] | None) -> None:
    """Проверить payload продолжения из checkpoint после обрыва worker'а.

    Raises:
        ResumePayloadError: Неизвестные поля, неверный маркер или повреждённые решения.
    """
    checked = _validate_top_level(payload, allowed=_CHECKPOINT_PAYLOAD_KEYS)
    if checked.get(CHECKPOINT_RESUME_MARKER) is not True:
        raise _fail('invalid_checkpoint_marker', 'Контракт resume_payload нарушен: маркер checkpoint_resume неверен.')
    if 'decisions' in checked:
        _parse_decisions(checked['decisions'], allow_empty=True)
