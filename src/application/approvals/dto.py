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

from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.application.i18n import DEFAULT_LOCALE, known_keys, resolve

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

__all__ = [
    'ApprovalResult',
    'Decision',
    'DecisionHistoryEntry',
    'DecisionValue',
    'OperationRecord',
    'OperationStatus',
    'Proposal',
    'ProposalDraft',
    'ProposalStatus',
    'ProposalStatusValue',
    'approval_status_text',
    'decision_resume_payload',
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
    """Записанное решение по предложению человеком или автономией.

    Attributes:
        decision_id: Идентификатор решения.
        proposal_id: Предложение, к которому относится решение.
        actor_id: Кто решил (проверенный principal-владелец предложения).
        decision: `approve` или `reject`.
        comment: Комментарий/причина отклонения.
        edited_after_text: Итоговый текст секции, подтверждённый пользователем
            вместо `Proposal.after_text`; пусто — approve без правки или reject.
        created_at: Время решения.
        actor_kind: `user` (решение человека) или `autonomy` (авто-резолв
            не-P0 decision model); по умолчанию `user`.
        autonomy_mode: Режим автономии (`high`/`unattended`) для `actor_kind=autonomy`,
            для пользовательского решения `None`.
        autonomy_outcome: Исход автономии (`silent_execute`) для `actor_kind=autonomy`,
            для пользовательского решения `None`.
    """

    decision_id: str
    proposal_id: str
    actor_id: str
    decision: DecisionValue
    comment: str = ''
    edited_after_text: str = ''
    created_at: datetime | None = None
    actor_kind: str = 'user'
    autonomy_mode: str | None = None
    autonomy_outcome: str | None = None

    @property
    def edited_by_user(self) -> bool:
        """Применена ли правка с пользовательским текстом."""
        return bool(self.edited_after_text)


@dataclass(frozen=True, slots=True)
class DecisionHistoryEntry:
    """Предложение владельца вместе с записанным решением (read-модель истории).

    Attributes:
        proposal: Предложение владельца.
        decision: Записанное решение либо `None` для ещё не решённого предложения.
    """

    proposal: Proposal
    decision: Decision | None = None


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    """Результат обработки решения по предложению.

    Attributes:
        proposal: Актуальное предложение.
        decision: Записанное решение.
        applied: Подтверждено ли предложение (`False` при отклонении).
        status_message: Ключ i18n квитанции решения; текст строит UI по `locale`.
        resume_decisions: Payload для `Command(resume=...)` (batched HITL).
        status_params: Плейсхолдеры шаблона квитанции.
    """

    proposal: Proposal
    decision: Decision
    applied: bool
    status_message: str
    resume_decisions: tuple[dict[str, str], ...]
    status_params: dict[str, str] = field(default_factory=dict)

    @property
    def edited_by_user(self) -> bool:
        """Применена ли правка с пользовательским текстом."""
        return self.decision.edited_by_user


def decision_resume_payload(decision: Decision) -> dict[str, str]:
    """Собрать позиционное решение для `Command(resume=...)`.

    Approve передаётся без `message`; причина отклонения из сохранённого
    комментария передаётся модели только для `reject` и ограничена пределом
    комментария, чтобы старые строки не ломали проверку resume.
    """
    if decision.decision == 'reject':
        return {'type': 'reject', 'message': decision.comment[:MAX_DECISION_COMMENT_CHARS]}
    return {'type': 'approve'}


def approval_status_text(
    status_message: str,
    status_params: Mapping[str, str] | None = None,
    *,
    pending: bool = False,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Локализовать квитанцию решения HITL для указанной локали.

    Args:
        status_message: Ключ каталога (свободный текст без ключа возвращается как есть).
        status_params: Подстановки шаблона (`section`, `version`).
        pending: Дописать ожидание решения по остальным карточкам batch'а.
        locale: Язык интерфейса.

    Returns:
        Готовая строка для показа пользователю.
    """
    key = status_message.strip()
    text = resolve(key, locale, **dict(status_params or {})) if key in known_keys() else status_message
    if not pending:
        return text
    tail = resolve('chat.approval.receipt_pending', locale)
    return f'{text} {tail}' if text else tail
