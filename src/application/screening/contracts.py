"""Контракт screening-слоя: вопросы, ответ модели и проверка распределений.

Тексты вопросов, имена вариантов и уровней приходят извне: слой не хранит
продуктовых формулировок. Валидация сравнивает ответ со спецификацией запроса и
поднимает типизированное воздержание, а не подставляет пропущенные значения:
вероятностное решение должно оставаться проверяемым.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any, Literal

__all__ = [
    'AbstainReason',
    'BinaryQuestion',
    'ChoiceQuestion',
    'DecisionAnswer',
    'DecisionRequest',
    'DecisionResult',
    'Question',
    'ScoreQuestion',
    'ScreeningAction',
    'ScreeningContractError',
    'ScreeningDecision',
    'ScreeningEvent',
    'ScreeningPolicy',
    'ScreeningTaskPolicy',
    'validate_result',
]

#: Допуск суммы вероятностей Choice: модель отвечает с округлением.
_CHOICE_SUM_TOLERANCE: Final[float] = 1e-3

#: Ключи бинарного вопроса; `accept` — вероятность оставить вызов без изменений.
_BINARY_KEYS: Final[frozenset[str]] = frozenset({'accept', 'reject'})


class ScreeningAction(StrEnum):
    """Действие слоя по отношению к вызову инструмента."""

    PASS = 'pass'  # noqa: S105 - вариант решения, не секрет
    BLOCK = 'block'
    ABSTAIN = 'abstain'


class AbstainReason(StrEnum):
    """Почему слой не взял на себя решение."""

    TIMEOUT = 'timeout'
    UNAVAILABLE = 'unavailable'
    LIMITS = 'limits'
    KILLED = 'killed'


@dataclass(frozen=True, slots=True)
class BinaryQuestion:
    """Бинарный вопрос с распределением `accept`/`reject`."""

    id: str
    instructions: str
    version: str


@dataclass(frozen=True, slots=True)
class ChoiceQuestion:
    """Вопрос с выбором одного варианта из `options` (`option_id`, подпись)."""

    id: str
    instructions: str
    options: tuple[tuple[str, str], ...]
    version: str


@dataclass(frozen=True, slots=True)
class ScoreQuestion:
    """Вопрос с распределением по упорядоченным уровням."""

    id: str
    instructions: str
    levels: tuple[str, ...]
    version: str


type Question = BinaryQuestion | ChoiceQuestion | ScoreQuestion


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """Запрос на оценку одного вызова: контекст и вопросы калибровки."""

    task_id: str
    state: Mapping[str, Any]
    questions: tuple[Question, ...]
    context_digest: str


@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    """Ответ модели на один вопрос: сырые и нормализованные вероятности."""

    question_id: str
    raw_probabilities: Mapping[str, float]
    probabilities: Mapping[str, float]
    calibration_id: str | None


@dataclass(frozen=True, slots=True)
class DecisionResult:
    """Полный ответ адаптера модели с метаданными вызова."""

    answers: tuple[DecisionAnswer, ...]
    provider: str
    model_revision: str
    readout_revision: str
    input_tokens: int | None
    latency_ms: float


@dataclass(frozen=True, slots=True)
class ScreeningPolicy:
    """Политика слоя: режим и версия правил.

    `enforce` допустим значением, хотя `ScreeningConfig` в v1 его не отдаёт:
    это граница между конфигурацией стенда и политикой сценария.
    """

    mode: Literal['shadow', 'enforce']
    policy_version: str


@dataclass(frozen=True, slots=True)
class ScreeningTaskPolicy:
    """Порог конкретной задачи и калибровка, на которой он посчитан."""

    task_id: str
    accept_threshold: float
    calibration_id: str


@dataclass(frozen=True, slots=True)
class ScreeningDecision:
    """Итог слоя для одного вызова инструмента."""

    action: ScreeningAction
    would_block: bool
    task_id: str
    policy_version: str
    abstain_reason: AbstainReason | None = None
    accept_probability: float | None = None


@dataclass(frozen=True, slots=True)
class ScreeningEvent:
    """Событие наблюдаемости: только структурные поля, без аргументов вызова."""

    code: str
    task_id: str
    action: ScreeningAction | None = None
    would_block: bool | None = None
    reason: AbstainReason | None = None
    error_type: str | None = None


class ScreeningContractError(Exception):
    """Ответ модели нарушает контракт запроса.

    Attributes:
        reason: Причина воздержания, которую сервис переносит в решение.
    """

    def __init__(self, message: str, *, reason: AbstainReason = AbstainReason.LIMITS) -> None:
        """Создать ошибку с причиной воздержания по умолчанию `limits`."""
        super().__init__(message)
        self.reason = reason


def validate_result(
    result: DecisionResult,
    *,
    request: DecisionRequest,
    max_questions: int,
    max_context_chars: int,
) -> None:
    """Проверить ответ модели против спецификации запроса.

    Raises:
        ValueError: Пределы запроса не положительны.
        ScreeningContractError: Превышены пределы запроса, ответ не покрывает
            вопросы, ключи распределения не совпадают со спецификацией или
            значения не являются вероятностями.
    """
    if max_questions <= 0 or max_context_chars <= 0:
        raise ValueError('пределы screening-запроса должны быть положительными')
    if not request.questions:
        raise ScreeningContractError('запрос не содержит вопросов')
    if len(request.questions) > max_questions:
        raise ScreeningContractError(f'вопросов больше предела: {len(request.questions)} > {max_questions}')
    if _serialized_context_chars(request.state) > max_context_chars:
        raise ScreeningContractError('контекст превышает предел длины')

    specs = _question_specs(request.questions)
    answers = _answer_map(result.answers, specs)

    for question_id, question in specs.items():
        expected = _expected_keys(question)
        answer = answers[question_id]
        _validate_distribution(
            answer.probabilities,
            expected,
            require_sum=isinstance(question, ChoiceQuestion),
            label=question_id,
        )
        _validate_raw(answer.raw_probabilities, expected, label=question_id)


def _question_specs(questions: tuple[Question, ...]) -> dict[str, Question]:
    """Проиндексировать вопросы по id, отвергнув дубликаты.

    Raises:
        ScreeningContractError: Два вопроса имеют одинаковый id.
    """
    specs: dict[str, Question] = {}
    for question in questions:
        if question.id in specs:
            raise ScreeningContractError(f'повторяющийся id вопроса: {question.id}')
        specs[question.id] = question
    return specs


def _answer_map(answers: tuple[DecisionAnswer, ...], specs: dict[str, Question]) -> dict[str, DecisionAnswer]:
    """Проиндексировать ответы и проверить, что они покрывают все вопросы.

    Raises:
        ScreeningContractError: Ответ повторяется или не соответствует набору
            вопросов запроса.
    """
    by_id: dict[str, DecisionAnswer] = {}
    for answer in answers:
        if answer.question_id in by_id:
            raise ScreeningContractError(f'повторяющийся ответ на вопрос: {answer.question_id}')
        by_id[answer.question_id] = answer
    if set(by_id) != set(specs):
        raise ScreeningContractError('ответы не покрывают вопросы запроса')
    return by_id


def _expected_keys(question: Question) -> frozenset[str]:
    """Вернуть допустимые ключи распределения для вопроса."""
    if isinstance(question, BinaryQuestion):
        return _BINARY_KEYS
    if isinstance(question, ChoiceQuestion):
        return frozenset(option_id for option_id, _label in question.options)
    return frozenset(question.levels)


def _serialized_context_chars(state: Mapping[str, Any]) -> int:
    """Посчитать длину детерминированной сериализации контекста.

    Raises:
        ScreeningContractError: Контекст не сериализуется в JSON.
    """
    try:
        encoded = json.dumps(dict(state), sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':'))
    except (TypeError, ValueError) as exc:
        raise ScreeningContractError('контекст не сериализуется') from exc
    return len(encoded)


def _validate_distribution(
    values: Mapping[str, float],
    expected: frozenset[str],
    *,
    require_sum: bool,
    label: str,
) -> None:
    """Проверить набор ключей, значения и (для Choice) сумму распределения."""
    if set(values) != expected:
        missing = sorted(expected - set(values))
        extra = sorted(set(values) - expected)
        raise ScreeningContractError(f'распределение вопроса {label!r} не совпадает: нет {missing}, лишние {extra}')
    total = sum(_probability(value, label=label, key=key) for key, value in values.items())
    if require_sum and abs(total - 1.0) > _CHOICE_SUM_TOLERANCE:
        raise ScreeningContractError(f'распределение вопроса {label!r} не суммируется в 1: {total:.6f}')


def _validate_raw(values: Mapping[str, float], expected: frozenset[str], *, label: str) -> None:
    """Проверить сырые вероятности: известные ключи и конечные значения в [0, 1]."""
    unknown = sorted(set(values) - expected)
    if unknown:
        raise ScreeningContractError(f'сырое распределение вопроса {label!r} содержит неизвестные ключи: {unknown}')
    for key, value in values.items():
        _probability(value, label=label, key=key)


def _probability(value: float, *, label: str, key: str) -> float:
    """Вернуть значение как вероятность или поднять контрактную ошибку."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScreeningContractError(f'вероятность {label!r}/{key!r} не является числом')
    number = float(value)
    if not math.isfinite(number):
        raise ScreeningContractError(f'вероятность {label!r}/{key!r} не конечна')
    if number < 0.0 or number > 1.0:
        raise ScreeningContractError(f'вероятность {label!r}/{key!r} вне [0, 1]: {number}')
    return number
