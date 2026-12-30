"""Каталог application-событий, конверт и фабрика последовательности (`seq`).

Конверт — стабильный контракт между рантаймом агента и любым UI (Reflex,
HTTP-клиент). Правила контракта доставки:

    1. `seq` монотонен внутри одного `run_id` и начинается с 0.
    2. `event_id` уникален; клиент дедуплицирует по нему и по `seq`.
    3. Порядок доставки не гарантируется транспортом: разрыв (`gap`) требует
       повторного чтения диапазона или снимка, а не «дорисовывания».
    4. Exactly-once не заявляется: для side effects нужна серверная идемпотентность.
    5. В `payload` не попадают объекты рантайма и секреты. `tool.detail` может
       нести маскированные пользовательские превью в лимитах; остальные
       события с PII не расширяются без отдельного класса данных.

Модуль не зависит от UI-фреймворков, LangChain и LangGraph. Форма payload
описана `TypedDict`-типами и реестром `PAYLOAD_TYPES`; семейство `tool.*` и
legacy `delegation.*` (только чтение старых журналов) берёт типы из
`tool_events`. На границе сериализации payload остаётся JSON-совместимым
словарём: тип выбирается по `kind`, а не по данным.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, NotRequired, Required, TypedDict
from uuid import uuid4

from src.application.tool_events import (
    DelegationDeltaPayload,
    DelegationInterruptPayload,
    DelegationReasoningPayload,
    DelegationResultPayload,
    DelegationStartPayload,
    DelegationStatusPayload,
    ToolDetailPayload,
    ToolResultPayload,
    ToolStartPayload,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_log = logging.getLogger(__name__)

#: Версия схемы конверта; несовпадение — явная ошибка, а не «попробуем распарсить».
EVENT_SCHEMA_VERSION = 1

#: Код причины, когда исполнитель не дал терминального статуса: нарушен контракт
#: `run.terminal`, а не случился сбой рантайма (тот остаётся `internal`).
RUNTIME_CONTRACT_CODE: Final[str] = 'runtime_contract'


class EventKind(StrEnum):
    """Закрытый каталог событий v1 (`schema_version = 1`).

    Расширение каталога — осознанное изменение контракта: добавлять `kind` можно,
    переименовывать и удалять — нельзя. `delegation.*` сохранены для чтения
    старых журналов после удаления синхронного делегирования.
    """

    RUN_ACCEPTED = 'run.accepted'
    RUN_STATUS = 'run.status'
    MESSAGE_DELTA = 'message.delta'
    REASONING_DELTA = 'reasoning.delta'
    MESSAGE_FINAL = 'message.final'
    TOOL_START = 'tool.start'
    TOOL_RESULT = 'tool.result'
    TOOL_ERROR = 'tool.error'
    TOOL_DETAIL = 'tool.detail'
    DELEGATION_START = 'delegation.start'
    DELEGATION_RESULT = 'delegation.result'
    DELEGATION_DELTA = 'delegation.delta'
    DELEGATION_REASONING = 'delegation.reasoning'
    DELEGATION_STATUS = 'delegation.status'
    DELEGATION_INTERRUPT = 'delegation.interrupt'
    TODOS_UPDATED = 'todos.updated'
    APPROVAL_REQUESTED = 'approval.requested'
    APPROVAL_RESOLVED = 'approval.resolved'
    ARTIFACT_REFERENCE = 'artifact.reference'
    RUN_TERMINAL = 'run.terminal'


class RunAcceptedPayload(TypedDict):
    """Поля `run.accepted`: статус и разрешённый сервером агент."""

    status: str
    agent_id: str


class RunStatusPayload(TypedDict):
    """Поля `run.status`; `resumed` и `steering` появляются только в своём сценарии."""

    status: str
    resumed: NotRequired[bool]
    steering: NotRequired[bool]


class MessageDeltaPayload(TypedDict):
    """Поля `message.delta`: фрагмент модельного текста ассистента."""

    text: str


class ReasoningDeltaPayload(TypedDict):
    """Поля `reasoning.delta`: фрагмент рассуждений корневого агента."""

    text: str


class CitationPayload(TypedDict):
    """Поля одной citation сообщения: вид, канонический ref и операционный статус.

    Это закрытый машинный контракт без пользовательского текста: `kind` и
    `status` — из закрытых каталогов, `ref` — канонический локатор источника с
    версией там, где она определена. Текст и цитата выдаются только
    owner-scoped запросом деталей, а не событием и не metadata.
    """

    kind: str
    ref: str
    status: str


class MessageFinalPayload(TypedDict):
    """Поля `message.final`: финальный модельный текст и проверенные citations."""

    text: str
    citations: NotRequired[list[CitationPayload]]


class TodosUpdatedPayload(TypedDict):
    """Поля `todos.updated`: снимок плана задачи.

    Элементы приходят из состояния LangGraph и содержат `content`, `status` и
    необязательный `forId`; проекция читает их через `Mapping`, потому что форма
    элемента принадлежит фреймворку, а не каталогу событий.
    """

    todos: list[dict[str, Any]]


class ApprovalRequestedPayload(TypedDict):
    """Поля `approval.requested`: идентификаторы durable-предложений."""

    proposal_ids: list[str]


class ApprovalResolvedPayload(TypedDict):
    """Поля `approval.resolved`: решения по batch'у без комментариев и текста.

    `decisions` сопоставляет `proposal_id` с `approve`/`reject`; свободный
    комментарий пользователя в событие не попадает.
    """

    proposal_ids: list[str]
    decisions: dict[str, str]
    agent_id: str


class ArtifactReferencePayload(TypedDict):
    """Зарезервированный payload `artifact.reference`: полей пока нет."""


class RunTerminalErrorPayload(TypedDict):
    """Машинная ошибка `run.terminal`; текст безопасен, `details` — без PII."""

    code: str
    message: str
    details: NotRequired[dict[str, Any]]


#: Коды, которые продюсеры кладут в `run.terminal.error.code`: закрытый
#: контракт UI-перевода (новый код добавляется сюда и в каталог i18n).
RUN_TERMINAL_ERROR_CODES: frozenset[str] = frozenset(
    {
        'account_deleted',
        'approval_expired',
        'cancelled',
        'forbidden',
        'graph_drained',
        'input_missing',
        'internal',
        'invalid_command',
        'lease_expired',
        'not_found',
        'profile_deleted',
        'proposal_partial',
        'proposal_unavailable',
        'provider_unavailable',
        'recursion_limit_exceeded',
        'runtime_contract',
        'steer_limit',
    }
)


class RunUsagePayload(TypedDict, total=False):
    """Токены и стоимость запуска; набор полей зависит от ответа провайдера."""

    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float


class CompactionResultPayload(TypedDict, total=False):
    """Исход ручного сжатия контекста; пользовательский текст фокуса не передаётся."""

    status: Required[str]
    focus_applied: bool
    messages_compacted: int
    error_code: str


class RunContextPayload(TypedDict, total=False):
    """Последняя достоверная оценка контекста фактической корневой модели.

    Поля со значением `None` означают неизвестное измерение и не равны нулю;
    накопленный расход всего запуска хранится отдельно в `usage`.
    """

    input_tokens: int | None
    context_window: int | None
    cache_read_tokens: int | None
    provider: str
    model: str
    compaction: CompactionResultPayload


class RunTerminalDiagnosticsPayload(TypedDict, total=False):
    """Диагностика срабатывания предохранителя шагов.

    Аргументы инструмента сюда не попадают: только digest первых 16 hex.
    """

    recursion_limit: int
    model_call_count: int
    tool_call_count: int
    last_tool: str
    last_tool_args_digest: str
    agent_id: str
    subagent: str
    duration_ms: float


class RunTerminalPayload(TypedDict, total=False):
    """Поля `run.terminal`: обязателен только `status`, остальное — по пути запуска."""

    status: Required[str]
    error: RunTerminalErrorPayload
    degraded_reason: str
    diagnostics: RunTerminalDiagnosticsPayload
    usage: RunUsagePayload | None
    context: RunContextPayload
    cost_usd: float
    provider: str
    model: str
    answer_caveat: str
    final_text: str
    proposal_ids: list[str]
    interrupt_count: int
    elapsed_sec: float


#: Объединение payload всех событий каталога: контракт производителя и потребителя.
type EventPayload = (
    RunAcceptedPayload
    | RunStatusPayload
    | MessageDeltaPayload
    | ReasoningDeltaPayload
    | MessageFinalPayload
    | ToolStartPayload
    | ToolResultPayload
    | ToolDetailPayload
    | DelegationStartPayload
    | DelegationResultPayload
    | DelegationDeltaPayload
    | DelegationReasoningPayload
    | DelegationStatusPayload
    | DelegationInterruptPayload
    | TodosUpdatedPayload
    | ApprovalRequestedPayload
    | ApprovalResolvedPayload
    | ArtifactReferencePayload
    | RunTerminalPayload
)

#: Реестр `kind → TypedDict`: расширяется вместе с каталогом, удалять записи нельзя.
#: Зарезервированные события держат пустой тип до реализации (сейчас — `artifact.reference`).
PAYLOAD_TYPES: Final[Mapping[EventKind, type]] = MappingProxyType(
    {
        EventKind.RUN_ACCEPTED: RunAcceptedPayload,
        EventKind.RUN_STATUS: RunStatusPayload,
        EventKind.MESSAGE_DELTA: MessageDeltaPayload,
        EventKind.REASONING_DELTA: ReasoningDeltaPayload,
        EventKind.MESSAGE_FINAL: MessageFinalPayload,
        EventKind.TOOL_START: ToolStartPayload,
        EventKind.TOOL_RESULT: ToolResultPayload,
        EventKind.TOOL_ERROR: ToolResultPayload,
        EventKind.TOOL_DETAIL: ToolDetailPayload,
        EventKind.DELEGATION_START: DelegationStartPayload,
        EventKind.DELEGATION_RESULT: DelegationResultPayload,
        EventKind.DELEGATION_DELTA: DelegationDeltaPayload,
        EventKind.DELEGATION_REASONING: DelegationReasoningPayload,
        EventKind.DELEGATION_STATUS: DelegationStatusPayload,
        EventKind.DELEGATION_INTERRUPT: DelegationInterruptPayload,
        EventKind.TODOS_UPDATED: TodosUpdatedPayload,
        EventKind.APPROVAL_REQUESTED: ApprovalRequestedPayload,
        EventKind.APPROVAL_RESOLVED: ApprovalResolvedPayload,
        EventKind.ARTIFACT_REFERENCE: ArtifactReferencePayload,
        EventKind.RUN_TERMINAL: RunTerminalPayload,
    }
)


def payload_type_for(kind: EventKind | str) -> type:
    """Вернуть `TypedDict` payload для `kind`.

    Args:
        kind: Член каталога или его строковое значение.

    Returns:
        Класс `TypedDict`, объявляющий поля payload этого события.

    Raises:
        ValueError: Если `kind` не из каталога.
    """
    return PAYLOAD_TYPES[EventKind(kind)]


#: Транзитные события: восстанавливаются из финала и не должны жить после терминала.
TRANSIENT_EVENT_KINDS: frozenset[EventKind] = frozenset({EventKind.MESSAGE_DELTA})


class RunStatus(StrEnum):
    """Терминальный/промежуточный статус запуска."""

    ACCEPTED = 'accepted'
    RUNNING = 'running'
    AWAITING_DECISION = 'awaiting_decision'
    COMPLETED = 'completed'
    DEGRADED = 'degraded'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    INTERRUPTED = 'interrupted'


#: Статусы, после которых запуск больше не исполняется.
TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.DEGRADED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.INTERRUPTED,
    }
)


def is_terminal_run_status(raw: RunStatus | str) -> bool:
    """Вернуть `True`, если статус терминальный (неизвестный — не терминальный)."""
    try:
        return RunStatus(str(raw)) in TERMINAL_RUN_STATUSES
    except ValueError:
        _log.debug('неизвестный статус запуска при проверке терминальности', extra={'raw_status': str(raw)[:64]})
        return False


def normalize_run_status(raw: object, *, run_id: str = '', conversation_id: str = '') -> RunStatus:
    """Привести статус исполнителя к каталогу `RunStatus`.

    Отсутствующий или неизвестный статус — нарушение контракта `run.terminal`,
    а не успех: запуск помечается `failed`, чтобы потеря поля в payload не
    выдавала ложный `completed`.

    Args:
        raw: Статус из `run.terminal`.
        run_id: Запуск, к которому относится событие (для корреляции лога).
        conversation_id: Разговор запуска (для корреляции лога).

    Returns:
        Статус из каталога; `FAILED` при отсутствующем или неизвестном значении.
    """
    context = {'run_id': run_id, 'conversation_id': conversation_id, 'code': RUNTIME_CONTRACT_CODE}
    if raw is None or raw == '':
        _log.warning('статус запуска отсутствует в терминальном событии', extra=context)
        return RunStatus.FAILED
    try:
        return RunStatus(str(raw))
    except ValueError:
        _log.warning('неизвестный статус запуска', extra={**context, 'raw_status': str(raw)[:64]})
        return RunStatus.FAILED


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """Нейтральное событие рантайма до присвоения `seq`/`event_id`.

    Attributes:
        kind: Тип события из каталога.
        payload: Машинный payload; сериализуем в JSON без объектов рантайма.
    """

    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EventEnvelope:
    """Готовое к доставке событие прикладного слоя.

    Attributes:
        event_id: Уникальный идентификатор события (дедупликация на клиенте).
        run_id: Идентификатор запуска, которому принадлежит событие.
        conversation_id: Пользовательский разговор (не `thread_id` графа).
        seq: Монотонный номер внутри `run_id`, начиная с 0.
        kind: Тип события из каталога.
        payload: Машинный payload события.
        schema_version: Версия схемы конверта.
    """

    event_id: str
    run_id: str
    conversation_id: str
    seq: int
    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = EVENT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        """Проверить инварианты конверта (ошибки программиста, а не пользователя)."""
        if self.schema_version != EVENT_SCHEMA_VERSION:
            raise ValueError(f'Неподдерживаемая версия схемы события: {self.schema_version}')
        if not self.event_id:
            raise ValueError('event_id не может быть пустым')
        if not self.run_id:
            raise ValueError('run_id не может быть пустым')
        if not self.conversation_id:
            raise ValueError('conversation_id не может быть пустым')
        if self.seq < 0:
            raise ValueError(f'seq не может быть отрицательным: {self.seq}')
        if not isinstance(self.kind, EventKind):
            raise ValueError(f'Неизвестный kind события: {self.kind!r}')

    def to_dict(self) -> dict[str, Any]:
        """Вернуть JSON-совместимое представление конверта (payload копируется)."""
        return {
            'schema_version': self.schema_version,
            'event_id': self.event_id,
            'run_id': self.run_id,
            'conversation_id': self.conversation_id,
            'seq': self.seq,
            'kind': str(self.kind),
            'payload': dict(self.payload),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EventEnvelope:
        """Восстановить конверт из JSON-совместимого словаря.

        Args:
            raw: Словарь с полями конверта.

        Returns:
            Валидированный `EventEnvelope`.

        Raises:
            ValueError: Если поля отсутствуют, версия схемы неизвестна или `kind` не из каталога.
        """
        try:
            raw_kind = str(raw['kind'])
        except KeyError as exc:
            raise ValueError(f'В событии отсутствует поле {exc.args[0]!r}') from exc
        try:
            kind = EventKind(raw_kind)
        except ValueError as exc:
            raise ValueError(f'Неизвестный kind события: {raw_kind!r}') from exc
        try:
            return cls(
                event_id=str(raw['event_id']),
                run_id=str(raw['run_id']),
                conversation_id=str(raw['conversation_id']),
                seq=int(raw['seq']),
                kind=kind,
                payload=dict(raw.get('payload') or {}),
                schema_version=int(raw.get('schema_version', EVENT_SCHEMA_VERSION)),
            )
        except KeyError as exc:
            raise ValueError(f'В событии отсутствует поле {exc.args[0]!r}') from exc


class EventFactory:
    """Фабрика последовательности событий одного запуска.

    Attributes:
        run_id: Идентификатор запуска.
        conversation_id: Идентификатор разговора.
    """

    def __init__(
        self,
        *,
        run_id: str,
        conversation_id: str,
        id_factory: Callable[[], str] | None = None,
        start_seq: int = 0,
    ) -> None:
        """Создать фабрику для конкретного `run_id`.

        Args:
            run_id: Идентификатор запуска (владелец последовательности).
            conversation_id: Идентификатор пользовательского разговора.
            id_factory: Генератор `event_id` (подменяется в детерминированных тестах).
            start_seq: Первый `seq` (продолжение последовательности после рестарта/подписки).
        """
        self.run_id = run_id
        self.conversation_id = conversation_id
        self._next_seq = max(0, start_seq)
        self._id_factory = id_factory or (lambda: uuid4().hex)

    def emit(self, kind: EventKind, payload: dict[str, Any] | None = None) -> EventEnvelope:
        """Собрать следующее событие последовательности.

        Args:
            kind: Тип события из каталога.
            payload: Машинный payload (по умолчанию пустой).

        Returns:
            Конверт с уникальным `event_id` и монотонным `seq`.
        """
        envelope = EventEnvelope(
            event_id=self._id_factory(),
            run_id=self.run_id,
            conversation_id=self.conversation_id,
            seq=self._next_seq,
            kind=kind,
            payload=dict(payload or {}),
        )
        self._next_seq += 1
        return envelope


__all__ = [
    'EVENT_SCHEMA_VERSION',
    'PAYLOAD_TYPES',
    'RUNTIME_CONTRACT_CODE',
    'RUN_TERMINAL_ERROR_CODES',
    'TERMINAL_RUN_STATUSES',
    'TRANSIENT_EVENT_KINDS',
    'ApprovalRequestedPayload',
    'ApprovalResolvedPayload',
    'ArtifactReferencePayload',
    'CitationPayload',
    'CompactionResultPayload',
    'EventEnvelope',
    'EventFactory',
    'EventKind',
    'EventPayload',
    'MessageDeltaPayload',
    'MessageFinalPayload',
    'ReasoningDeltaPayload',
    'RunAcceptedPayload',
    'RunContextPayload',
    'RunStatus',
    'RunStatusPayload',
    'RunTerminalDiagnosticsPayload',
    'RunTerminalErrorPayload',
    'RunTerminalPayload',
    'RunUsagePayload',
    'RuntimeEvent',
    'TodosUpdatedPayload',
    'is_terminal_run_status',
    'normalize_run_status',
    'payload_type_for',
]
