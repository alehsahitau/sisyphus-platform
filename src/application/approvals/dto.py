"""DTO журнала операций и durable HITL (предложения, решения).

Отделены от `RunRecord`: операция — это конкретный side effect write-инструмента,
proposal — предложенное действие, требующее подтверждения человека, decision —
решение человека. Все три имеют собственные идентификаторы и живут независимо
от UI-подключения.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'ApprovalResult',
    'Decision',
    'DecisionValue',
    'OperationRecord',
    'OperationStatus',
    'Proposal',
    'ProposalDraft',
    'ProposalStatus',
    'ProposalStatusValue',
]

#: Решение человека по предложению.
type DecisionValue = Literal['approve', 'reject']


class OperationStatus(StrEnum):
    """Состояние write-операции в журнале."""

    PENDING = 'pending'
    COMMITTED = 'committed'
    FAILED = 'failed'
    UNKNOWN = 'unknown'


class ProposalStatus(StrEnum):
    """Состояние предложенного действия."""

    PENDING = 'pending'
    APPROVED = 'approved'
    REJECTED = 'rejected'
    EXPIRED = 'expired'
    SUPERSEDED = 'superseded'


#: Строковый тип для status (pydantic/JSONB-границы не знают StrEnum).
type ProposalStatusValue = str


@dataclass(frozen=True, slots=True)
class OperationRecord:
    """Запись журнала write-операции.

    Attributes:
        operation_id: Стабильный ключ операции (он же идемпотентный ключ).
        run_id: Запуск, в рамках которого выполнена операция.
        tool_name: Имя инструмента.
        payload_hash: Хэш канонического payload (защита от повторного side effect).
        status: `pending`/`committed`/`failed`/`unknown`.
        request: Канонический payload запроса (для reconciliation).
        result: Сохранённый результат успешной операции.
        error_code: Типизированный код ошибки.
        error_message: Безопасное сообщение.
        created_at: Время создания.
        updated_at: Время последнего изменения.
        committed_at: Время фиксации результата.
    """

    operation_id: str
    run_id: str
    tool_name: str
    payload_hash: str
    status: OperationStatus = OperationStatus.PENDING
    request: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    committed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProposalDraft:
    """Черновик предложения, вычисленный сервером до решения человека.

    Attributes:
        section: Секция предложения (вид действия).
        before_text: Текущее значение (серверное, не от модели).
        after_text: Предлагаемое значение.
        rationale: Обоснование.
        base_version: Версия источника на момент предложения (snapshot).
        proposal_hash: Стабильный хэш (дедупликация предложений в run).
        evidence: JSON-совместимые результаты проверок.
    """

    section: str
    before_text: str
    after_text: str
    rationale: str
    base_version: int
    proposal_hash: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Proposal:
    """Durable-предложение действия, требующего подтверждения человека.

    Attributes:
        proposal_id: Идентификатор предложения.
        run_id: Запуск, породивший предложение.
        conversation_id: Пользовательский разговор.
        user_id: Владелец предложения (он же решающий).
        profile_id: Идентификатор владельца-источника предложения.
        section: Вид/секция предложения (например `support_issue`, `mcp_tool`).
        before_text: Значение до действия (может быть пустым для side-effect-видов).
        after_text: Предлагаемое значение или карточка аргументов.
        rationale: Обоснование.
        base_version: Версия источника на момент предложения (snapshot).
        proposal_hash: Хэш (дедупликация).
        status: `pending`/`approved`/`rejected`/`expired`/`superseded`.
        tool_call_id: Идентификатор tool call, породившего предложение.
        origin_subagent: Имя субагента, инициировавшего interrupt; пусто — от родителя.
        created_at: Время создания.
        updated_at: Время изменения.
        decided_at: Время решения.
        evidence: Результаты проверок и метаданные вида предложения.
    """

    proposal_id: str
    run_id: str
    conversation_id: str
    user_id: str
    profile_id: str
    section: str
    before_text: str
    after_text: str
    rationale: str
    base_version: int
    proposal_hash: str
    batch_id: str = ''
    action_index: int = 0
    status: ProposalStatus = ProposalStatus.PENDING
    tool_call_id: str | None = None
    origin_subagent: str = ''
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_at: datetime | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Decision:
    """Записанное решение человека по предложению.

    Attributes:
        decision_id: Идентификатор решения.
        proposal_id: Предложение, к которому относится решение.
        actor_id: Кто решил (проверенный principal).
        decision: `approve` или `reject`.
        comment: Комментарий/причина отклонения.
        created_at: Время решения.
    """

    decision_id: str
    proposal_id: str
    actor_id: str
    decision: DecisionValue
    comment: str = ''
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    """Результат обработки решения по предложению.

    Attributes:
        proposal: Актуальное предложение.
        decision: Записанное решение.
        applied: Подтверждено ли предложение (`False` при отклонении).
        status_message: Текст для UI.
        resume_decisions: Payload для `Command(resume=...)` (batched HITL).
    """

    proposal: Proposal
    decision: Decision
    applied: bool
    status_message: str
    resume_decisions: tuple[dict[str, str], ...]
