"""Порты файловой памяти: контент в S3, control plane в PostgreSQL."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime
    from uuid import UUID

    from src.application.memory_workspace.dto import (
        CuratorDecision,
        CuratorRequest,
        MemoryCurationCommit,
        MemoryCurationCommitResult,
        MemoryCurationJob,
        MemoryCurationMessage,
        MemoryCurationRun,
        MemoryForgetResult,
        MemoryInboxItem,
        MemoryRevisionInfo,
        MemoryWorkspaceState,
    )

__all__ = [
    'MemoryContentPort',
    'MemoryCurationJobRepositoryPort',
    'MemoryCuratorAgentPort',
    'MemoryInboxRepositoryPort',
    'MemoryProductMemoryPort',
    'MemoryWorkspaceRepositoryPort',
]


@runtime_checkable
class MemoryContentPort(Protocol):
    """Текстовый content plane (UTF-8 Markdown) по готовым ключам домена."""

    async def read_content(self, key: str) -> str | None:
        """Прочитать текст; `None` — объекта нет, транспортные ошибки — исключение."""
        ...

    async def write_content(self, key: str, text: str) -> None:
        """Записать текст целиком; ошибка транспорта пробрасывается."""
        ...

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты префикса; вернуть число удалённых."""
        ...

    async def list_keys(self, prefix: str) -> list[str]:
        """Вернуть ключи префикса постранично."""
        ...


@runtime_checkable
class MemoryWorkspaceRepositoryPort(Protocol):
    """Control plane ревизий/эпохи/контролов без хранения контента файлов."""

    async def get_state(self, *, user_id: str) -> MemoryWorkspaceState | None:
        """Вернуть строку состояния или `None`, если её ещё нет."""
        ...

    async def ensure_state(self, *, user_id: str, now: datetime) -> MemoryWorkspaceState:
        """Создать строку состояния при отсутствии и вернуть её (без гонок)."""
        ...

    async def allocate_revision_id(self) -> int:
        """Выделить следующий `revision_id` без удержания транзакции на S3 I/O."""
        ...

    async def activate_revision(  # noqa: PLR0913 - параметры ревизии образуют единый CAS-контракт
        self,
        *,
        user_id: str,
        revision_id: int,
        parent_revision: int | None,
        author: str,
        source_job_id: UUID | None,
        manifest: dict[str, Any],
        expected_revision: int | None,
        expected_epoch: int,
        event_type: str,
        event_metadata: dict[str, Any],
        now: datetime,
    ) -> MemoryWorkspaceState:
        """Вставить ревизию и активировать её CAS по активной ревизии и epoch.

        Raises:
            MemoryEpochChangedError: epoch изменился (Forget All выиграл).
            VersionConflictError: активная ревизия не совпала с ожидаемой.
        """
        ...

    async def get_revision(self, *, user_id: str, revision_id: int) -> MemoryRevisionInfo | None:
        """Вернуть метаданные ревизии владельца; чужая — `None`."""
        ...

    async def list_revisions(self, *, user_id: str, limit: int) -> list[MemoryRevisionInfo]:
        """Вернуть ревизии пользователя от новых к старым."""
        ...

    async def list_user_revisions_after(
        self,
        *,
        user_id: str,
        after_revision_id: int,
        limit: int,
    ) -> list[MemoryRevisionInfo]:
        """Вернуть пользовательские (`author='user'`) ревизии после указанной."""
        ...

    async def list_cleanup_candidates(
        self,
        *,
        user_id: str,
        keep_limit: int,
        older_than: datetime,
        active_revision: int | None,
    ) -> list[MemoryRevisionInfo]:
        """Вернуть ревизии вне окна хранения и старше `older_than`, кроме активной."""
        ...

    async def delete_revision(self, *, user_id: str, revision_id: int) -> bool:
        """Удалить метаданные ревизии, не затрагивая активную."""
        ...

    async def forget_all(self, *, user_id: str, actor: str, now: datetime) -> MemoryForgetResult:
        """Атомарно увеличить epoch, очистить ревизии/inbox и записать событие."""
        ...

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool | None,
        update_paused: bool | None,
        actor: str,
        now: datetime,
    ) -> MemoryWorkspaceState:
        """Сохранить переключатели чтения/обновления и записать событие."""
        ...


@runtime_checkable
class MemoryInboxRepositoryPort(Protocol):
    """Метаданные inbox-предложений чат-агента в PostgreSQL."""

    async def create_inbox_item(
        self,
        *,
        inbox_id: UUID,
        user_id: str,
        object_key: str,
        source_run_id: str | None,
        max_items: int,
        now: datetime,
    ) -> MemoryInboxItem | None:
        """Создать pending-заметку, если лимит пользователя не достигнут."""
        ...

    async def list_inbox_items(
        self,
        *,
        user_id: str,
        status: str | None,
        limit: int,
    ) -> list[MemoryInboxItem]:
        """Вернуть метаданные заметок владельца (без текста)."""
        ...

    async def count_pending_for_user(self, *, user_id: str) -> int:
        """Вернуть число pending-заметок владельца без чтения их текста."""
        ...

    async def get_inbox_item(self, *, user_id: str, inbox_id: UUID) -> MemoryInboxItem | None:
        """Вернуть заметку владельца; чужая — `None`."""
        ...

    async def discard_inbox_item(
        self,
        *,
        user_id: str,
        inbox_id: UUID,
        actor: str,
        now: datetime,
    ) -> MemoryInboxItem | None:
        """Перевести pending-заметку в `discarded` и записать событие."""
        ...

    async def mark_inbox_processed(
        self,
        *,
        user_id: str,
        inbox_ids: Sequence[UUID],
        job_id: UUID | None,
        actor: str,
        now: datetime,
    ) -> int:
        """Перевести выбранные pending-заметки владельца в `processed`."""
        ...

    async def delete_all_inbox(self, *, user_id: str) -> int:
        """Удалить все метаданные inbox пользователя (для clear_all)."""
        ...

    async def has_pending_since(self, *, user_id: str, since: datetime | None) -> bool:
        """Есть ли pending-заметка новее `since` (`None` — любая pending)."""
        ...


@runtime_checkable
class MemoryCuratorAgentPort(Protocol):
    """Узкий порт вызова скрытого куратора памяти."""

    async def curate(self, request: CuratorRequest) -> CuratorDecision:
        """Получить валидированное по схеме решение куратора; ошибка — исключение."""
        ...


@runtime_checkable
class MemoryProductMemoryPort(Protocol):
    """Read-only источник продуктовой памяти для входа куратора."""

    def load_files(self) -> Mapping[str, str]:
        """Вернуть файлы продуктовой памяти; ошибка контракта — исключение."""
        ...


@runtime_checkable
class MemoryCurationJobRepositoryPort(Protocol):
    """Durable-очередь, окно чтения и атомарная фиксация куратора памяти."""

    async def enqueue_or_get_active(
        self,
        *,
        user_id: str,
        trigger: str,
        expected_epoch: int,
        base_revision: int | None,
        window_upper_bound: datetime,
        now: datetime,
    ) -> tuple[MemoryCurationJob, bool]:
        """Создать pending-job либо вернуть активную; `True` — создана новая."""
        ...

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryCurationJob]:
        """Вернуть pending или просроченные running-jobs, доступные к claim."""
        ...

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> MemoryCurationJob | None:
        """Атомарно захватить конкретную job; `None` — уже забрана/недоступна."""
        ...

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempts: int,
        now: datetime,
        lease_seconds: float,
    ) -> bool:
        """Продлить lease только владельцу попытки (`attempts`)."""
        ...

    async def finish_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        status: str,
        now: datetime,
        error_code: str | None = None,
    ) -> bool:
        """CAS-финиш задачи только владельцем попытки."""
        ...

    async def defer_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        error_code: str | None,
        now: datetime,
    ) -> bool:
        """Вернуть running-job в pending без watermark и уведомления."""
        ...

    async def get_job(self, *, job_id: UUID) -> MemoryCurationJob | None:
        """Вернуть job по id."""
        ...

    async def get_active_for_user(self, *, user_id: str) -> MemoryCurationJob | None:
        """Вернуть активную (`pending`/`running`) job пользователя."""
        ...

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[MemoryCurationJob]:
        """Вернуть jobs пользователя от новых к старым."""
        ...

    async def list_due_users(
        self,
        *,
        now: datetime,
        due_before: datetime,
        limit: int,
    ) -> list[str]:
        """Вернуть пользователей, которым пора планово актуализировать память."""
        ...

    async def has_pending_inbox_since(
        self,
        *,
        user_id: str,
        since: datetime | None,
    ) -> bool:
        """Есть ли pending-заметка inbox новее `since`."""
        ...

    async def list_runs_for_curation(
        self,
        *,
        user_id: str,
        after_created_at: datetime | None,
        after_run_id: str,
        upper_bound: datetime,
        limit: int,
    ) -> list[MemoryCurationRun]:
        """Вернуть завершённые run'ы окна после watermark (без research/deleted)."""
        ...

    async def list_curation_messages(
        self,
        *,
        user_id: str,
        run_ids: Sequence[str],
    ) -> list[MemoryCurationMessage]:
        """Вернуть сообщения user + финальный assistant выбранных run'ов."""
        ...

    async def finalize_curation(self, commit: MemoryCurationCommit) -> MemoryCurationCommitResult:
        """Атомарно зафиксировать ревизию/no_changes, watermark, inbox и статус job."""
        ...
