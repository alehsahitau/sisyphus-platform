"""Fake-модель screening: детерминированные ответы без сети."""

from __future__ import annotations

import socket
from typing import Any

import pytest

from src.application.screening.contracts import BinaryQuestion, ChoiceQuestion, DecisionRequest
from src.infrastructure.screening.fake import FakeScreeningModel

_QUESTION = BinaryQuestion(id='reviewer_gate', instructions='Нужен ли вызов?', version='reviewer-gate.v1')


def _request(*questions: Any) -> DecisionRequest:
    return DecisionRequest(
        task_id='reviewer_gate',
        state={'tool_name': 'task_reviewer'},
        questions=questions or (_QUESTION,),
        context_digest='0' * 16,
    )


async def test_evaluate_does_not_touch_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Оценка fake-модели не открывает сокетов."""

    # Arrange
    def _no_network(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError('fake-модель не должна ходить в сеть')

    monkeypatch.setattr(socket, 'socket', _no_network)
    monkeypatch.setattr(socket, 'create_connection', _no_network)
    model = FakeScreeningModel()

    # Act
    result = await model.evaluate(_request(), deadline_s=1.0)

    # Assert
    assert model.calls == 1
    assert result.answers[0].probabilities['accept'] >= 0.8


async def test_evaluate_uses_configured_answer() -> None:
    """Заданный ответ используется вместо PASS-распределения."""
    # Arrange
    model = FakeScreeningModel(answers={'reviewer_gate': {'accept': 0.05, 'reject': 0.95}})

    # Act
    result = await model.evaluate(_request(), deadline_s=1.0)

    # Assert
    assert result.answers[0].probabilities == {'accept': 0.05, 'reject': 0.95}


async def test_choice_distribution_sums_to_one() -> None:
    """Распределение выбора по умолчанию нормировано."""
    # Arrange
    question = ChoiceQuestion(
        id='choice',
        instructions='Выбери вариант.',
        options=(('a', 'A'), ('b', 'B'), ('c', 'C')),
        version='choice.v1',
    )
    model = FakeScreeningModel()

    # Act
    result = await model.evaluate(_request(question), deadline_s=1.0)

    # Assert
    assert sum(result.answers[0].probabilities.values()) == pytest.approx(1.0)
