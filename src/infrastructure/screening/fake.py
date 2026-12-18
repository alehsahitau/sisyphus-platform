"""Детерминированная screening-модель без сети: PASS-распределение по умолчанию.

Тесты и стенд не должны ходить во внешний endpoint. По умолчанию модель даёт
PASS-распределение, а тест может задать ответ на конкретный вопрос. Адаптер
никогда не обращается к сети: он только строит распределения по спецификации
вопроса запроса.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.application.screening.contracts import (
    BinaryQuestion,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionResult,
    ScoreQuestion,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from src.application.screening.contracts import DecisionRequest, Question

__all__ = ['FakeScreeningModel']

#: Вероятность `accept` по умолчанию: вызов остаётся без изменений.
_DEFAULT_ACCEPT: Final[float] = 0.92

#: Ревизия fake-адаптера в наблюдаемости.
_FAKE_REVISION: Final[str] = 'fake.v1'


class FakeScreeningModel:
    """Детерминированный `ScreeningModelPort` для тестов и теневого стенда."""

    def __init__(
        self,
        *,
        accept_probability: float = _DEFAULT_ACCEPT,
        answers: Mapping[str, Mapping[str, float]] | None = None,
        latency_ms: float = 0.0,
    ) -> None:
        """Настроить распределение по умолчанию и точечные ответы по id вопроса.

        Args:
            accept_probability: Вероятность `accept` для бинарных вопросов без
                явного ответа; вторая часть распределения уходит в `reject`.
            answers: Готовые распределения по `question_id`; сумма и допустимость
                значений проверяются тем же `validate_result`, что и для модели.
            latency_ms: Длительность, которую адаптер сообщает в результате.
        """
        if not 0.0 <= accept_probability <= 1.0:
            raise ValueError('accept_probability должен лежать в [0, 1]')
        if latency_ms < 0.0:
            raise ValueError('latency_ms не может быть отрицательным')
        self._accept_probability = accept_probability
        self._answers = {question_id: dict(values) for question_id, values in (answers or {}).items()}
        self._latency_ms = latency_ms
        self.calls = 0

    async def evaluate(self, request: DecisionRequest, *, deadline_s: float) -> DecisionResult:
        """Вернуть ответ по вопросам запроса без сети и ожидания."""
        del deadline_s
        self.calls += 1
        return DecisionResult(
            answers=tuple(self._answer(question) for question in request.questions),
            provider='fake',
            model_revision=_FAKE_REVISION,
            readout_revision=_FAKE_REVISION,
            input_tokens=None,
            latency_ms=self._latency_ms,
        )

    def _answer(self, question: Question) -> DecisionAnswer:
        """Собрать ответ на один вопрос из его распределения."""
        distribution = self._distribution(question)
        return DecisionAnswer(
            question_id=question.id,
            raw_probabilities=distribution,
            probabilities=distribution,
            calibration_id=None,
        )

    def _distribution(self, question: Question) -> dict[str, float]:
        """Взять заданный ответ либо построить PASS-распределение по типу вопроса."""
        override = self._answers.get(question.id)
        if override is not None:
            return dict(override)
        if isinstance(question, BinaryQuestion):
            accept = self._accept_probability
            return {'accept': accept, 'reject': round(1.0 - accept, 12)}
        if isinstance(question, ChoiceQuestion):
            return _uniform(option_id for option_id, _label in question.options)
        if isinstance(question, ScoreQuestion):
            return _uniform(question.levels)
        raise ValueError(f'неизвестный тип вопроса: {type(question).__name__}')


def _uniform(keys: Iterable[str]) -> dict[str, float]:
    """Равномерное распределение по ключам, суммирующееся в 1."""
    items = list(keys)
    if not items:
        raise ValueError('вопрос без вариантов ответа')
    share = 1.0 / len(items)
    return dict.fromkeys(items, share)
