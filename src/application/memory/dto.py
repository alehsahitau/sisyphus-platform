"""DTO памяти (Memory v1): представления, команды и проекция контекста."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from src.domain.memory import (
    AssertionMode,
    ConfirmationState,
    MemoryKind,
    MemoryOrigin,
    MemoryStatus,
    ScopeType,
)

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

__all__ = [
    'MEMORY_JOB_MAX_ATTEMPTS',
    'MEMORY_JOB_PAUSED_RETRY',
    'MEMORY_LIST_DEFAULT_LIMIT',
    'MEMORY_LIST_MAX_LIMIT',
    'ConfirmMemoryCommand',
    'DeleteMemoryCommand',
    'ForgetAllMemoryCommand',
    'ListMemoriesQuery',
    'MemoryContext',
    'MemoryJob',
    'MemoryUserState',
    'MemoryView',
    'ProposeMemoryCommand',
    'ProposeProcedureCommand',
    'RejectMemoryCommand',
    'ReviseMemoryCommand',
    'SearchMemoryQuery',
    'SetMemoryControlsCommand',
    'SetPinnedCommand',
    'TimeIntent',
]

type TimeIntent = Literal['current', 'historical']


@dataclass(frozen=True, slots=True)
class MemoryView:
    """Безопасное представление записи для UI и `search_memory`.

    `source_ref` — идентификатор источника без копии текста; `content` уже
    прошёл policy (без дословных фрагментов внешних документов).
    """

    memory_id: UUID
    logical_id: UUID
    revision: int
    kind: MemoryKind
    content: str
    status: MemoryStatus
    confirmation_state: ConfirmationState
    scope_type: ScopeType
    scope_id: str | None
    origin_type: MemoryOrigin
    assertion_mode: AssertionMode
    is_pinned: bool
    is_historical: bool
    observed_at: datetime
    slot_key: str | None = None
    value_text: str = ''
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    review_after: datetime | None = None
    source_ref: str | None = None
    source_refs: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """Сериализовать в JSON-примитивы для tool/envelope/UI."""
        return {
            'id': str(self.memory_id),
            'logical_id': str(self.logical_id),
            'revision': self.revision,
            'kind': self.kind.value,
            'content': self.content,
            'status': self.status.value,
            'confirmation_state': self.confirmation_state.value,
            'scope': {'type': self.scope_type.value, 'id': self.scope_id},
            'origin_type': self.origin_type.value,
            'assertion_mode': self.assertion_mode.value,
            'is_pinned': self.is_pinned,
            'is_historical': self.is_historical,
            'observed_at': self.observed_at.isoformat(),
            'slot_key': self.slot_key,
            'value_text': self.value_text,
            'valid_from': self.valid_from.isoformat() if self.valid_from else None,
            'valid_to': self.valid_to.isoformat() if self.valid_to else None,
            'review_after': self.review_after.isoformat() if self.review_after else None,
            'source_ref': self.source_ref,
        }


@dataclass(frozen=True, slots=True)
class MemoryJob:
    """Durable extraction job (ссылка на run-сегмент, без текста)."""

    job_id: UUID
    user_id: str
    source_segment_id: str
    memory_epoch: int
    run_created_at: datetime | None = None
    status: str = 'pending'
    attempts: int = 0
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    lease_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class MemoryContext:
    """Pinned-проекция, которая добавляется после статического system prompt.

    Attributes:
        memory_revision: Ревизия пользователя на момент сборки.
        confirmed: `slot_key -> value` только confirmed active pinnable.
        unresolved_conflicts: Слоты с неоднозначностью (UI/агент уточняет).
        excluded: Слоты, вытесненные лимитом (причина в manifest).
        degradation_status: `ok` либо причина, почему память недоступна.
        manifest: Безопасный manifest model call (revision, ids, excluded, policy).
        procedures: Подтверждённые active правила процесса (текст + id/scope).
    """

    memory_revision: int = 0
    confirmed: dict[str, Any] = field(default_factory=dict)
    unresolved_conflicts: tuple[str, ...] = ()
    excluded: dict[str, str] = field(default_factory=dict)
    degradation_status: str = 'ok'
    manifest: dict[str, Any] = field(default_factory=dict)
    procedures: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """Сериализовать pinned-контекст (детерминированный порядок ключей)."""
        return {
            'schema_version': 1,
            'memory_revision': self.memory_revision,
            'confirmed': {key: self.confirmed[key] for key in sorted(self.confirmed)},
            'unresolved_conflicts': list(self.unresolved_conflicts),
            'degradation_status': self.degradation_status,
            'procedures': list(self.procedures),
            'manifest': self.manifest,
        }

    def to_json(self) -> str:
        """Вернуть JSON для вставки в prompt."""
        return json.dumps(self.to_payload(), ensure_ascii=False, sort_keys=True)

    @property
    def is_empty(self) -> bool:
        """Есть ли что доставлять в контекст."""
        return not self.confirmed and not self.unresolved_conflicts and not self.procedures


@dataclass(frozen=True, slots=True)
class MemoryUserState:
    """Ревизия и эпоха памяти пользователя.

    Attributes:
        memory_revision: Растёт при любом изменении проекции; используется в manifest.
        memory_epoch: Растёт при Forget All; старые jobs отбрасываются.
        epoch_updated_at: Когда эпоха менялась (для сравнения с run.created_at).
        read_paused: Пользователь запретил использовать память в контексте/поиске.
        write_paused: Пользователь запретил записывать новую память.
    """

    memory_revision: int = 0
    memory_epoch: int = 0
    epoch_updated_at: datetime | None = None
    read_paused: bool = False
    write_paused: bool = False


@dataclass(frozen=True, slots=True)
class ProposeMemoryCommand:
    """Предложить semantic-запись (кандидат) или эпизод.

    Для semantic `slot_key`/`value` обязательны; `content` — человекочитаемое
    представление, которое рендерится сервером, если не передано.
    """

    user_id: str
    slot_key: str
    value: Any
    origin_type: MemoryOrigin
    assertion_mode: AssertionMode = AssertionMode.EXPLICIT
    scope_type: ScopeType = ScopeType.GLOBAL
    scope_id: str | None = None
    source_refs: tuple[dict[str, Any], ...] = ()
    run_id: str | None = None
    source_segment_id: str | None = None
    content: str | None = None
    #: Ожидаемое поколение памяти: запись отбрасывается, если Forget All уже прошёл.
    expected_memory_epoch: int | None = None


@dataclass(frozen=True, slots=True)
class ProposeProcedureCommand:
    """Предложить procedural-правило (кандидат до подтверждения).

    `source_segment_id` — ключ идемпотентности того же сегмента run; повтор
    инструмента возвращает существующего кандидата, а не создаёт дубль.
    """

    user_id: str
    content: str
    origin_type: MemoryOrigin = MemoryOrigin.USER_UI
    assertion_mode: AssertionMode = AssertionMode.EXPLICIT
    scope_type: ScopeType = ScopeType.GLOBAL
    scope_id: str | None = None
    source_refs: tuple[dict[str, Any], ...] = ()
    run_id: str | None = None
    source_segment_id: str | None = None


@dataclass(frozen=True, slots=True)
class SetMemoryControlsCommand:
    """Пользовательские переключатели «не использовать» и «не записывать»."""

    user_id: str
    read_paused: bool
    write_paused: bool


@dataclass(frozen=True, slots=True)
class ConfirmMemoryCommand:
    """Подтвердить кандидата с optimistic locking."""

    user_id: str
    memory_id: UUID
    expected_revision: int | None = None


@dataclass(frozen=True, slots=True)
class ReviseMemoryCommand:
    """Исправить кандидата/активную запись и подтвердить новую ревизию."""

    user_id: str
    memory_id: UUID
    expected_revision: int
    value: Any = None
    content: str | None = None
    #: Сырой текст из формы: тип значения определяет схема слота, а не UI.
    raw_value: str | None = None


@dataclass(frozen=True, slots=True)
class RejectMemoryCommand:
    """Отклонить кандидата."""

    user_id: str
    memory_id: UUID


@dataclass(frozen=True, slots=True)
class SetPinnedCommand:
    """Закрепить/открепить подтверждённую semantic-запись."""

    user_id: str
    memory_id: UUID
    pinned: bool


@dataclass(frozen=True, slots=True)
class DeleteMemoryCommand:
    """Мягко удалить запись с зачисткой содержимого."""

    user_id: str
    memory_id: UUID


@dataclass(frozen=True, slots=True)
class ForgetAllMemoryCommand:
    """Полностью забыть память пользователя (эпоха++)."""

    user_id: str


#: Верхняя граница списка памяти для UI: старые записи не тянутся целиком.
MEMORY_LIST_DEFAULT_LIMIT = 200
MEMORY_LIST_MAX_LIMIT = 500

#: Сколько раз memory job можно повторить до терминального `failed`.
MEMORY_JOB_MAX_ATTEMPTS = 3

#: Отсрочка job на время паузы записи: пауза — не ошибка, но повторная
#: выборка той же job на каждом тике worker'а не нужна.
MEMORY_JOB_PAUSED_RETRY = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class ListMemoriesQuery:
    """Список записей для UI."""

    user_id: str
    include_history: bool = False
    scope_type: ScopeType | None = None
    scope_id: str | None = None
    limit: int = MEMORY_LIST_DEFAULT_LIMIT


@dataclass(frozen=True, slots=True)
class SearchMemoryQuery:
    """Поиск памяти агентом/UI.

    Модель передаёт только `query`, `time_intent`, `limit`; identity и scope
    приходят из серверного principal.
    """

    user_id: str
    query: str = ''
    time_intent: TimeIntent = 'current'
    limit: int = 10
