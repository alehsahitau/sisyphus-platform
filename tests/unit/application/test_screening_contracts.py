"""Контракт ответа screening-модели: форма вопросов и валидация распределений.

Модель возвращает вероятностное распределение по вариантам вопроса. Всё, что
не совпадает со спецификацией вопроса, — не «частично верный» ответ, а
основание воздержаться: молчаливая обрезка или подстановка сделала бы решение
непроверяемым.
"""

from __future__ import annotations

import pytest

from src.application.screening import (
    AbstainReason,
    BinaryQuestion,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionRequest,
    DecisionResult,
    ScoreQuestion,
    ScreeningContractError,
    validate_result,
)


def _binary(question_id: str = 'q1') -> BinaryQuestion:
    return BinaryQuestion(id=question_id, instructions='Вызов инструмента уместен?', version='v1')


def _choice(question_id: str = 'q2') -> ChoiceQuestion:
    return ChoiceQuestion(
        id=question_id,
        instructions='Какой раздел нужен?',
        options=(('plan', 'План'), ('steps', 'Шаги')),
        version='v1',
    )


def _score(question_id: str = 'q3') -> ScoreQuestion:
    return ScoreQuestion(
        id=question_id, instructions='Насколько вызов срочный?', levels=('low', 'mid', 'high'), version='v1'
    )


def _answer(
    question_id: str, probabilities: dict[str, float], *, raw: dict[str, float] | None = None
) -> DecisionAnswer:
    return DecisionAnswer(
        question_id=question_id,
        raw_probabilities=probabilities if raw is None else raw,
        probabilities=probabilities,
        calibration_id=None,
    )


def _result(*answers: DecisionAnswer) -> DecisionResult:
    return DecisionResult(
        answers=answers,
        provider='fake',
        model_revision='rev-1',
        readout_revision='readout-1',
        input_tokens=10,
        latency_ms=1.0,
    )


def _request(*questions: object, state: dict[str, object] | None = None) -> DecisionRequest:
    return DecisionRequest(
        task_id='reviewer_gate',
        state=state or {'tool': 'read_document'},
        questions=questions,  # type: ignore[arg-type]
        context_digest='digest',
    )


def test_valid_binary_result_passes() -> None:
    """Согласованное распределение бинарного вопроса принимается."""
    request = _request(_binary())
    result = _result(_answer('q1', {'accept': 0.9, 'reject': 0.1}))

    validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_probability_out_of_range_rejected() -> None:
    """Вероятность вне [0, 1] — нарушение контракта, а не «почти ноль»."""
    request = _request(_binary())
    result = _result(_answer('q1', {'accept': 1.2, 'reject': -0.2}))

    with pytest.raises(ScreeningContractError) as excinfo:
        validate_result(result, request=request, max_questions=2, max_context_chars=100)

    assert excinfo.value.reason is AbstainReason.LIMITS


def test_non_finite_probability_rejected() -> None:
    """NaN/inf нельзя сравнивать с порогом: ответ отвергается."""
    request = _request(_binary())
    result = _result(_answer('q1', {'accept': float('nan'), 'reject': 0.5}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_unknown_key_rejected() -> None:
    """Лишний ключ распределения не игнорируется: модель ответила не на тот вопрос."""
    request = _request(_binary())
    result = _result(_answer('q1', {'accept': 0.8, 'reject': 0.1, 'maybe': 0.1}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_missing_key_rejected() -> None:
    """Пропущенный ключ не добивается нулём: распределение неполное."""
    request = _request(_binary())
    result = _result(_answer('q1', {'accept': 0.9}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_choice_distribution_not_normalized_rejected() -> None:
    """Распределение Choice должно суммироваться в 1 с допуском 1e-3."""
    request = _request(_choice())
    result = _result(_answer('q2', {'summary': 0.6, 'skills': 0.6}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_unknown_option_id_rejected() -> None:
    """Option_id вне спецификации вопроса запрещён."""
    request = _request(_choice())
    result = _result(_answer('q2', {'summary': 0.5, 'unknown': 0.5}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=2, max_context_chars=100)


def test_score_levels_are_validated() -> None:
    """Уровень Score вне спецификации запрещён, согласованный — принимается."""
    request = _request(_score())
    validate_result(
        _result(_answer('q3', {'low': 0.2, 'mid': 0.3, 'high': 0.5})),
        request=request,
        max_questions=2,
        max_context_chars=100,
    )

    with pytest.raises(ScreeningContractError):
        validate_result(
            _result(_answer('q3', {'low': 0.2, 'mid': 0.3, 'unknown': 0.5})),
            request=request,
            max_questions=2,
            max_context_chars=100,
        )


def test_missing_answer_for_question_rejected() -> None:
    """Ответ обязан покрыть каждый вопрос запроса."""
    request = _request(_binary('q1'), _binary('q2'))
    result = _result(_answer('q1', {'accept': 0.9, 'reject': 0.1}))

    with pytest.raises(ScreeningContractError):
        validate_result(result, request=request, max_questions=4, max_context_chars=100)


def test_too_many_questions_abstains_instead_of_truncating() -> None:
    """Превышение max_questions — типизированное воздержание, не обрезка списка."""
    request = _request(_binary('q1'), _binary('q2'), _binary('q3'))
    result = _result(
        _answer('q1', {'accept': 0.9, 'reject': 0.1}),
        _answer('q2', {'accept': 0.9, 'reject': 0.1}),
        _answer('q3', {'accept': 0.9, 'reject': 0.1}),
    )

    with pytest.raises(ScreeningContractError) as excinfo:
        validate_result(result, request=request, max_questions=2, max_context_chars=100)

    assert excinfo.value.reason is AbstainReason.LIMITS


def test_context_over_limit_abstains_instead_of_truncating() -> None:
    """Сериализованный контекст сверх предела — воздержание по LIMITS."""
    request = _request(_binary(), state={'payload': 'x' * 200})
    result = _result(_answer('q1', {'accept': 0.9, 'reject': 0.1}))

    with pytest.raises(ScreeningContractError) as excinfo:
        validate_result(result, request=request, max_questions=2, max_context_chars=10)

    assert excinfo.value.reason is AbstainReason.LIMITS
