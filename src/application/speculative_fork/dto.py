"""DTO спекулятивных веток: durable-записи и безопасные view для UI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

    from src.domain.speculative_fork import BranchStrategy, ForkAdvice, ForkGroupKind, ForkGroupStatus

__all__ = [
    'AdoptSpeculativeBranchCommand',
    'ForkBranchRecord',
    'ForkGroupBranchView',
    'ForkGroupRecord',
    'ForkGroupView',
    'ResolveForkProposalCommand',
]


@dataclass(frozen=True, slots=True)
class ForkGroupRecord:
    """Durable-группа ветвления (`app.fork_groups`).

    Attributes:
        group_id: Идентификатор группы (UUID-строка).
        user_id: Владелец исходного разговора и группы.
        source_conversation_id: Исходный разговор.
        source_run_id: Исходный запуск (уникален для группы).
        kind: `proposal` или `speculative`.
        status: Статус жизненного цикла.
        suggestion: Совет ForkAdvisor (`propose_fork`/`speculative_auto_fork`).
        confidence: Уверенность советника в `[0, 1]` либо `None`.
        source_title: Заголовок исходного разговора.
        source_excerpt: Краткая выдержка ответа (<=280 символов).
        winner_branch_id: Ветка-победитель арбитража либо `None`.
        adjudication: Структурный итог без текстов ответов.
        error_code: Типизированная причина `failed`.
        created_at: Время создания.
        updated_at: Время последнего изменения.
        decided_at: Время решения по предложению.
        finished_at: Время завершения спекулятивной группы.
    """

    group_id: str
    user_id: str
    source_conversation_id: str
    source_run_id: str
    kind: ForkGroupKind
    status: ForkGroupStatus
    suggestion: ForkAdvice
    confidence: float | None = None
    source_title: str = ''
    source_excerpt: str = ''
    winner_branch_id: str | None = None
    adjudication: dict[str, Any] | None = None
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ForkBranchRecord:
    """Ветка спекулятивной группы (`app.fork_group_branches`)."""

    branch_id: str
    group_id: str
    branch_index: int
    conversation_id: str
    run_id: str
    strategy: BranchStrategy
    adopted_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ForkGroupBranchView:
    """Безопасная сводка ветки для карточки владельца.

    Attributes:
        branch_id: Идентификатор ветки для действия adopt.
        branch_index: `0` (direct) или `1` (alternative).
        strategy: Стратегия ветки.
        conversation_id: Разговор ветки для перехода владельца.
        run_status: Статус запуска ветки либо `None`.
        excerpt: Краткая выдержка завершённого ответа (пусто у running).
        adopted: Ветка принята владельцем и видна в истории/поиске.
    """

    branch_id: str
    branch_index: int
    strategy: BranchStrategy
    conversation_id: str
    run_status: str | None = None
    excerpt: str = ''
    adopted: bool = False


@dataclass(frozen=True, slots=True)
class ForkGroupView:
    """Карточка группы ветвления для UI владельца."""

    group_id: str
    kind: ForkGroupKind
    status: ForkGroupStatus
    suggestion: ForkAdvice
    source_conversation_id: str
    source_run_id: str
    source_title: str = ''
    source_excerpt: str = ''
    confidence: float | None = None
    winner_branch_id: str | None = None
    winner_conversation_id: str | None = None
    adjudication_outcome: str | None = None
    adjudication_reason: str | None = None
    adjudication_confidence: float | None = None
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_at: datetime | None = None
    finished_at: datetime | None = None
    branches: tuple[ForkGroupBranchView, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolveForkProposalCommand:
    """Явное решение владельца по durable-предложению ветвления."""

    user_id: str
    group_id: str
    action: str


@dataclass(frozen=True, slots=True)
class AdoptSpeculativeBranchCommand:
    """Выбор владельцем одной из спекулятивных веток."""

    user_id: str
    group_id: str
    branch_id: str
