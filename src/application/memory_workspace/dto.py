"""DTO файловой памяти: состояние, ревизии, снимки, inbox и задачи куратора."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from src.application.conversations.visibility import is_system_origin_message

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime
    from uuid import UUID

    from src.domain.memory_workspace import MemoryManifestEntry

__all__ = [
    'ActiveMemoryReading',
    'CoreMemory',
    'CoreMemoryStatus',
    'CurationCommitKind',
    'CuratorDecision',
    'CuratorOperation',
    'CuratorRequest',
    'MemoryCurationCommit',
    'MemoryCurationCommitResult',
    'MemoryCurationConversation',
    'MemoryCurationJob',
    'MemoryCurationMessage',
    'MemoryCurationRequestOutcome',
    'MemoryCurationRequestResult',
    'MemoryCurationRun',
    'MemoryCurationStatusView',
    'MemoryForgetResult',
    'MemoryInboxItem',
    'MemoryRevisionInfo',
    'MemorySnapshot',
    'MemoryUserEdit',
    'MemoryWorkspaceState',
]


class CoreMemoryStatus(StrEnum):
    """Честный статус доставки ядра памяти в runtime."""

    OK = 'ok'
    DISABLED = 'disabled'
    READ_PAUSED = 'read_paused'
    UNAVAILABLE = 'unavailable'


@dataclass(frozen=True, slots=True)
class MemoryWorkspaceState:
    """Состояние workspace-памяти пользователя (без контента)."""

    user_id: str
    active_revision: int | None = None
    memory_epoch: int = 0
    read_paused: bool = False
    update_paused: bool = False
    last_curated_at: datetime | None = None
    last_curated_run_created_at: datetime | None = None
    last_curated_run_id: str | None = None
    updated_at: datetime | None = None
    last_curated_revision: int | None = None


@dataclass(frozen=True, slots=True)
class MemoryRevisionInfo:
    """Метаданные ревизии памяти; содержимое читается из S3 отдельно."""

    revision_id: int
    parent_revision: int | None
    author: str
    source_job_id: UUID | None
    files: tuple[MemoryManifestEntry, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class MemorySnapshot:
    """Снимок ревизии: файлы `{путь: текст}` и источник изменения."""

    user_id: str
    revision: int | None
    files: dict[str, str]
    author: str | None
    created_at: datetime | None
    memory_epoch: int


@dataclass(frozen=True, slots=True)
class CoreMemory:
    """Ядро памяти (`MEMORY.md`) для runtime с деградацией вместо исключения."""

    user_id: str
    active_revision: int | None
    text: str
    degradation_status: CoreMemoryStatus
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class ActiveMemoryReading:
    """Итог однократного gated-чтения активной ревизии для runtime."""

    status: CoreMemoryStatus
    core: CoreMemory
    snapshot: MemorySnapshot | None = None


@dataclass(frozen=True, slots=True)
class MemoryForgetResult:
    """Итог Forget All: новая эпоха, удалённые метаданные и очистка S3."""

    memory_epoch: int
    revisions_removed: int
    inbox_removed: int
    content_cleaned: bool = True


@dataclass(frozen=True, slots=True)
class MemoryInboxItem:
    """Метаданные inbox-предложения; `text` заполняется при чтении из S3."""

    inbox_id: UUID
    user_id: str
    object_key: str
    source_run_id: str | None
    status: str
    created_at: datetime
    processed_at: datetime | None = None
    processed_job_id: UUID | None = None
    text: str | None = None
    content_missing: bool = False


@dataclass(frozen=True, slots=True)
class MemoryCurationJob:
    """Задача куратора памяти (durable-очередь блока C)."""

    job_id: UUID
    user_id: str
    trigger: str
    status: str
    expected_epoch: int
    base_revision: int | None
    lease_until: datetime | None
    attempts: int
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    window_upper_bound: datetime | None = None
    requeue_count: int = 0


class MemoryCurationRequestOutcome(StrEnum):
    """Типизированный исход ручного запроса актуализации памяти."""

    QUEUED = 'queued'
    ALREADY_RUNNING = 'already_running'
    NO_INPUT = 'no_input'
    PAUSED = 'paused'
    DISABLED = 'disabled'
    FAILED = 'failed'


@dataclass(frozen=True, slots=True)
class MemoryCurationRequestResult:
    """Ответ на ручной запуск куратора для UI/API-границы."""

    outcome: str
    job_id: str | None = None
    status: str = ''
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryCurationStatusView:
    """Текущий/последний статус куратора владельца и отметка последней актуализации."""

    job_id: str = ''
    status: str = ''
    trigger: str = ''
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    finished_at: datetime | None = None
    last_curated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MemoryCurationRun:
    """Завершённый run в окне куратора (без content).

    `execution_class` и `conversation_kind` заполняет in-memory двойник:
    SQL-выборка отсекает скрытые классы и виды до создания DTO.
    """

    run_id: str
    conversation_id: str
    created_at: datetime
    execution_class: str = 'interactive'
    conversation_kind: str = 'chat'


@dataclass(frozen=True, slots=True)
class MemoryCurationMessage:
    """Сообщение разговора для входа куратора: user или финальный assistant."""

    run_id: str
    role: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_system_origin(self) -> bool:
        """Служебный вход системного запуска не считается словами пользователя."""
        return is_system_origin_message(self.role, self.metadata)


@dataclass(frozen=True, slots=True)
class MemoryCurationConversation:
    """Один run с отобранными сообщениями для входа куратора."""

    run_id: str
    created_at: datetime
    messages: tuple[MemoryCurationMessage, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class MemoryUserEdit:
    """Затронутые пути пользовательских ревизий после прошлой актуализации."""

    revision_id: int
    parent_revision: int | None
    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CuratorOperation:
    """Прикладная операция куратора: запись/удаление одного файла памяти."""

    action: str
    path: str
    content: str = ''


@dataclass(frozen=True, slots=True)
class CuratorDecision:
    """Провалидированный прикладной ответ куратора."""

    action: str
    operations: tuple[CuratorOperation, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class CuratorRequest:
    """Окно данных для одного вызова скрытого куратора памяти."""

    job_id: UUID
    active_revision: int | None
    memory_files: Mapping[str, str]
    user_edits: tuple[MemoryUserEdit, ...]
    conversations: tuple[MemoryCurationConversation, ...]
    inbox_notes: tuple[str, ...]
    product_memory: Mapping[str, str]
    max_input_chars: int


class CurationCommitKind(StrEnum):
    """Исход атомарной фиксации задачи куратора в PostgreSQL."""

    COMPLETED = 'completed'
    NO_CHANGES = 'no_changes'
    PAUSED = 'paused'
    RETRY = 'retry'
    FAILED = 'failed'
    DISCARDED = 'discarded'
    JOB_LOST = 'job_lost'


@dataclass(frozen=True, slots=True)
class MemoryCurationCommit:
    """Всё, что должно быть зафиксировано одной транзакцией PostgreSQL.

    `revision_id is None` означает успешный `no_changes`: ревизия не создаётся,
    но watermark, inbox и терминальный статус job фиксируются вместе.
    """

    user_id: str
    job_id: UUID
    attempts: int
    expected_epoch: int
    expected_revision: int | None
    revision_id: int | None
    manifest: dict[str, Any] | None
    watermark_created_at: datetime | None
    watermark_run_id: str | None
    inbox_ids: tuple[UUID, ...]
    event_metadata: dict[str, Any]
    now: datetime
    max_conflict_retries: int = 3


@dataclass(frozen=True, slots=True)
class MemoryCurationCommitResult:
    """Результат транзакции фиксации задачи куратора."""

    kind: CurationCommitKind
    revision_id: int | None = None
    error_code: str | None = None
