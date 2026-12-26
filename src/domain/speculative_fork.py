"""Спекулятивные ветки: чистые правила ForkAdvisor и reverse-арбитража.

Модель без фреймворков и БД: советы советника, стратегии двух веток и
симметричная проверка выбора победителя. Арбитраж сравнивает прямой и обратный
порядок ответов; победитель возможен только при согласии обоих вызовов на
одной ветке и уверенности не ниже порога. Любое сомнение — ничья.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'FORK_ADJUDICATION_ANSWER_MAX_CHARS',
    'FORK_ADVISOR_ANSWER_MAX_CHARS',
    'FORK_ADVISOR_MIN_ANSWER_CHARS',
    'FORK_ADVISOR_REQUEST_MAX_CHARS',
    'FORK_SOURCE_EXCERPT_MAX_CHARS',
    'FORK_TRUNCATION_MARKER',
    'MAX_SPECULATIVE_BRANCH_PROMPT_CHARS',
    'SPECULATIVE_BRANCH_STRATEGIES',
    'SPECULATIVE_FORK_AGENT_ID',
    'AdjudicationChoice',
    'AdjudicationOutcome',
    'AdjudicationResult',
    'BranchAdjudication',
    'BranchStrategy',
    'ForkAdvice',
    'ForkAdviceDecision',
    'ForkGroupKind',
    'ForkGroupStatus',
    'arbitrate_reverse',
    'branch_strategy_prompt',
    'downgrade_fork_advice',
    'fork_truncate',
    'parse_branch_strategy',
]

#: Идентификатор скрытой read-only спеки спекулятивных веток.
SPECULATIVE_FORK_AGENT_ID = 'speculative_fork_assistant'

#: Пределы текстов, которые видит ForkAdvisor.
FORK_ADVISOR_REQUEST_MAX_CHARS = 2000
FORK_ADVISOR_ANSWER_MAX_CHARS = 2000

#: Минимальная длина ответа, ниже которой ветвление не предлагается.
FORK_ADVISOR_MIN_ANSWER_CHARS = 80

#: Предел каждого ответа, который видит BranchAdjudicator.
FORK_ADJUDICATION_ANSWER_MAX_CHARS = 4000

#: Явный маркер обрезки для классификаторов.
FORK_TRUNCATION_MARKER = '… [truncated]'

#: Верхняя граница текста запроса ветки вместе с инструкцией стратегии.
MAX_SPECULATIVE_BRANCH_PROMPT_CHARS = 32_000

#: Краткая выдержка исходного ответа для карточки группы.
FORK_SOURCE_EXCERPT_MAX_CHARS = 280

#: Инструкция альтернативной стратегии переотвечает на запрос иначе.
ALTERNATIVE_STRATEGY_INSTRUCTION = (
    '\n\nPlease consider an alternative interpretation or approach and answer the request from it.'
)

SPECULATIVE_BRANCH_STRATEGIES: tuple[str, ...] = ('direct', 'alternative')

#: Допустимый диапазон порогов уверенности.
_MIN_THRESHOLD = 0.5


class ForkAdvice(StrEnum):
    """Решение ForkAdvisor по завершённому обычному ходу."""

    NO_FORK = 'no_fork'
    PROPOSE_FORK = 'propose_fork'
    SPECULATIVE_AUTO_FORK = 'speculative_auto_fork'


class ForkGroupKind(StrEnum):
    """Вид durable-группы ветвления."""

    PROPOSAL = 'proposal'
    SPECULATIVE = 'speculative'


class ForkGroupStatus(StrEnum):
    """Жизненный цикл группы ветвления."""

    PROPOSED = 'proposed'
    DISMISSED = 'dismissed'
    ACCEPTED = 'accepted'
    RUNNING = 'running'
    ADJUDICATING = 'adjudicating'
    DECIDED = 'decided'
    TIED = 'tied'
    FAILED = 'failed'


class BranchStrategy(StrEnum):
    """Стратегия спекулятивной ветки."""

    DIRECT = 'direct'
    ALTERNATIVE = 'alternative'


class AdjudicationOutcome(StrEnum):
    """Итог reverse-арбитража двух ответов."""

    WINNER = 'winner'
    TIE = 'tie'
    ERROR = 'error'


@dataclass(frozen=True, slots=True)
class ForkAdviceDecision:
    """Структурный результат ForkAdvisor без текстов пользователя.

    Attributes:
        advice: Итоговый совет; по умолчанию `NO_FORK`.
        confidence: Уверенность классификатора в `[0, 1]` либо `None`.
        fallback: `True`, если сработала безопасная деградация.
        reason: Машинная причина решения без пользовательского текста.
        backend: Имя backend'а decision models.
        duration_ms: Длительность вызова, миллисекунды.
        error_type: Тип сбоя/невалидного ответа без сообщения.
    """

    advice: ForkAdvice = ForkAdvice.NO_FORK
    confidence: float | None = None
    fallback: bool = True
    reason: str = ''
    backend: str = ''
    duration_ms: float = 0.0
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class AdjudicationChoice:
    """Нормализованный ответ одного вызова судьи.

    `choice` — `'a'`, `'b'` или `'tie'`; уверенность конечна и лежит в `[0, 1]`.
    """

    choice: str
    confidence: float


@dataclass(frozen=True, slots=True)
class AdjudicationResult:
    """Чистый результат согласования прямого и обратного вызовов судьи."""

    outcome: AdjudicationOutcome
    winner_index: int | None = None
    confidence: float | None = None
    reason: str = ''
    reverse_consistent: bool = False


@dataclass(frozen=True, slots=True)
class BranchAdjudication:
    """Итог BranchAdjudicator для сохранения в `adjudication` без текстов.

    Attributes:
        outcome: Победитель, ничья или техническая ошибка.
        winner_index: `0`/`1` при победе, иначе `None`.
        confidence: Согласованная уверенность при победе/ничьей.
        reason: Машинная причина без содержимого ответов.
        reverse_consistent: Оба порядка указали на одну ветку.
        backend: Backend классификатора.
        error_type: Тип технического сбоя.
        duration_ms: Суммарная длительность вызовов.
    """

    outcome: AdjudicationOutcome = AdjudicationOutcome.ERROR
    winner_index: int | None = None
    confidence: float | None = None
    reason: str = ''
    reverse_consistent: bool = False
    backend: str = ''
    error_type: str | None = None
    duration_ms: float = 0.0

    def to_payload(self) -> dict[str, object]:
        """Собрать JSON-совместимый объект без текстов ответов."""
        if self.outcome is AdjudicationOutcome.WINNER:
            return {
                'outcome': self.outcome.value,
                'winner_index': self.winner_index,
                'confidence': self.confidence,
                'reason': self.reason,
                'reverse_consistent': self.reverse_consistent,
            }
        if self.outcome is AdjudicationOutcome.TIE:
            return {
                'outcome': self.outcome.value,
                'confidence': self.confidence,
                'reason': self.reason,
                'reverse_consistent': self.reverse_consistent,
            }
        payload: dict[str, object] = {'outcome': self.outcome.value, 'reason': self.reason}
        if self.error_type:
            payload['error_type'] = self.error_type
        return payload


def parse_branch_strategy(value: BranchStrategy | str) -> BranchStrategy:
    """Привести стратегию к перечислению либо отклонить неизвестную."""
    if isinstance(value, BranchStrategy):
        return value
    return BranchStrategy(str(value))


def fork_truncate(text: str, limit: int) -> str:
    """Ограничить текст для классификатора с явным маркером обрезки."""
    cleaned = (text or '').strip()
    if limit < 1:
        return ''
    if len(cleaned) <= limit:
        return cleaned
    return f'{cleaned[:limit].rstrip()}{FORK_TRUNCATION_MARKER}'


def downgrade_fork_advice(
    advice: ForkAdvice,
    *,
    fork_advisor_enabled: bool = True,
    speculative_fork_enabled: bool = True,
) -> ForkAdvice:
    """Понизить спекулятивный совет, когда слой или авто-запуск выключен."""
    if not fork_advisor_enabled:
        return ForkAdvice.NO_FORK
    if advice is ForkAdvice.SPECULATIVE_AUTO_FORK and not speculative_fork_enabled:
        return ForkAdvice.PROPOSE_FORK
    return advice


def branch_strategy_prompt(prompt: str, strategy: BranchStrategy | str) -> str:
    """Собрать текст запроса ветки для выбранной стратегии.

    `direct` сохраняет исходный запрос; `alternative` добавляет нейтральную
    инструкцию рассмотреть другое толкование или подход. Текст обрезается до
    `MAX_SPECULATIVE_BRANCH_PROMPT_CHARS` до добавления инструкции, чтобы она
    не терялась.
    """
    resolved = parse_branch_strategy(strategy)
    cleaned = (prompt or '').strip()
    if not cleaned:
        return ''
    if resolved is BranchStrategy.DIRECT:
        return cleaned[:MAX_SPECULATIVE_BRANCH_PROMPT_CHARS].rstrip()
    suffix = ALTERNATIVE_STRATEGY_INSTRUCTION
    if len(suffix) >= MAX_SPECULATIVE_BRANCH_PROMPT_CHARS:
        return suffix.strip()[:MAX_SPECULATIVE_BRANCH_PROMPT_CHARS]
    budget = MAX_SPECULATIVE_BRANCH_PROMPT_CHARS - len(suffix)
    base = cleaned[:budget].rstrip()
    return f'{base}{suffix}' if base else ''


def _valid_confidence(value: object) -> float | None:
    """Вернуть конечную уверенность в `[0, 1]` либо `None` для невалидной."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        return None
    return numeric


def _valid_threshold(value: object) -> float | None:
    """Вернуть конечный порог в `[0.5, 1.0]` либо `None`."""
    numeric = _valid_confidence(value)
    if numeric is None or numeric < _MIN_THRESHOLD:
        return None
    return numeric


def _mapped_index(choice: str, *, reverse: bool) -> int | None:
    """Перевести метку выбора в индекс ветки с учётом порядка вызова."""
    if choice == 'tie':
        return None
    if choice == 'a':
        return 1 if reverse else 0
    if choice == 'b':
        return 0 if reverse else 1
    return None


def _choice_is_valid(choice: AdjudicationChoice) -> tuple[float, float] | None:
    """Проверить подпись и уверенность одного вызова судьи."""
    if not isinstance(choice, AdjudicationChoice):
        return None
    if choice.choice not in {'a', 'b', 'tie'}:
        return None
    confidence = _valid_confidence(choice.confidence)
    if confidence is None:
        return None
    return confidence, confidence


def arbitrate_reverse(  # noqa: PLR0911 - явные исходы проверки
    normal: AdjudicationChoice,
    reverse: AdjudicationChoice,
    *,
    min_confidence: float,
) -> AdjudicationResult:
    """Согласовать прямой и обратный выборы судьи в победителя или ничью.

    В прямом вызове `a` — ветка 0, `b` — ветка 1; в обратном порядок
    перевёрнут. Победитель требует явного выбора одной и той же ветки обоими
    вызовами и уверенности не ниже порога в каждом. Явный `tie`, расхождение
    порядка, низкая уверенность, невалидный ответ или порог дают ничью.
    """
    threshold = _valid_threshold(min_confidence)
    normal_valid = _choice_is_valid(normal)
    reverse_valid = _choice_is_valid(reverse)
    if normal_valid is None or reverse_valid is None:
        return AdjudicationResult(outcome=AdjudicationOutcome.TIE, reason='invalid_answer')
    if threshold is None:
        return AdjudicationResult(outcome=AdjudicationOutcome.TIE, reason='invalid_threshold')
    normal_confidence = normal_valid[0]
    reverse_confidence = reverse_valid[0]
    confidence = min(normal_confidence, reverse_confidence)
    if normal.choice == 'tie' or reverse.choice == 'tie':
        return AdjudicationResult(
            outcome=AdjudicationOutcome.TIE,
            confidence=confidence,
            reason='explicit_tie',
        )
    if normal_confidence < threshold or reverse_confidence < threshold:
        return AdjudicationResult(
            outcome=AdjudicationOutcome.TIE,
            confidence=confidence,
            reason='low_confidence',
        )
    normal_index = _mapped_index(normal.choice, reverse=False)
    reverse_index = _mapped_index(reverse.choice, reverse=True)
    if normal_index is None or reverse_index is None:
        return AdjudicationResult(
            outcome=AdjudicationOutcome.TIE,
            confidence=confidence,
            reason='invalid_answer',
        )
    if normal_index != reverse_index:
        return AdjudicationResult(
            outcome=AdjudicationOutcome.TIE,
            confidence=confidence,
            reason='reverse_disagreement',
        )
    return AdjudicationResult(
        outcome=AdjudicationOutcome.WINNER,
        winner_index=normal_index,
        confidence=confidence,
        reason='reverse_consistent',
        reverse_consistent=True,
    )


def adjudication_payload(value: AdjudicationResult) -> Mapping[str, object]:
    """Собрать payload чистого результата для сохранения (без текстов)."""
    result = BranchAdjudication(
        outcome=value.outcome,
        winner_index=value.winner_index,
        confidence=value.confidence,
        reason=value.reason,
        reverse_consistent=value.reverse_consistent,
    )
    return result.to_payload()
