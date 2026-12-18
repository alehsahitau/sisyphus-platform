"""In-memory реализация памяти (тесты и локальный режим без PostgreSQL)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import MemoryEpochChangedError, NotFoundError, VersionConflictError
from src.application.memory.dto import MEMORY_JOB_MAX_ATTEMPTS, MemoryJob, MemoryUserState
from src.domain.memory import ConfirmationState, MemoryKind, MemoryStatus, ScopeType

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from src.application.memory.dto import TimeIntent
    from src.domain.memory import MemoryRecord


class InMemoryMemoryRepository:
    """Память в процессе: тот же контракт, что у PostgreSQL-адаптера."""

    def __init__(self) -> None:
        """Инициализировать пустые хранилища."""
        self._records: dict[UUID, MemoryRecord] = {}
        self._state: dict[str, MemoryUserState] = {}
        self._events: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def propose(self, record: MemoryRecord, *, expected_epoch: int | None = None) -> MemoryRecord:
        """Сохранить запись; повтор события с тем же segment возвращает существующую."""
        async with self._lock:
            if expected_epoch is not None:
                state = self._state.get(record.user_id) or MemoryUserState()
                if state.memory_epoch != expected_epoch:
                    raise MemoryEpochChangedError('Поколение памяти изменилось; запись отброшена.')
            existing = self._find_segment(record)
            if existing is not None:
                return existing
            # Тот же `memory_id` без совпадения сегмента — конфликт первичного
            # ключа в PostgreSQL, а не «тихое» замещение чужой записи.
            if record.memory_id in self._records:
                raise VersionConflictError('Запись памяти уже существует.')
            self._records[record.memory_id] = record
            self._bump(record.user_id)
            return record

    async def get(self, *, user_id: str, memory_id: UUID) -> MemoryRecord | None:
        """Вернуть запись только её владельцу."""
        record = self._records.get(memory_id)
        if record is None or record.user_id != user_id or record.deleted_at is not None:
            return None
        return record

    async def current_for_slot(
        self,
        *,
        user_id: str,
        slot_key: str,
        scope_type: ScopeType,
        scope_id: str | None,
        now: datetime,
    ) -> MemoryRecord | None:
        """Текущее active-значение слота."""
        for record in self._records.values():
            if (
                record.user_id == user_id
                and record.slot_key == slot_key
                and record.scope_type is scope_type
                and record.scope_id == scope_id
                and record.status is MemoryStatus.ACTIVE
                and record.deleted_at is None
                and (record.valid_to is None or record.valid_to > now)
            ):
                return record
        return None

    async def list_records(
        self,
        *,
        user_id: str,
        include_history: bool,
        scope_type: ScopeType | None = None,
        scope_id: str | None = None,
        limit: int | None = None,
    ) -> list[MemoryRecord]:
        """Список записей пользователя (свежие сверху)."""
        items = [
            record
            for record in self._records.values()
            if record.user_id == user_id
            and record.deleted_at is None
            and (scope_type is None or record.scope_type is scope_type)
            and (scope_id is None or record.scope_id == scope_id)
            and (include_history or record.status in {MemoryStatus.ACTIVE, MemoryStatus.CANDIDATE})
        ]
        ordered = sorted(items, key=lambda item: item.created_at or item.observed_at, reverse=True)
        return ordered[:limit] if limit is not None else ordered

    async def list_context_records(
        self,
        *,
        user_id: str,
        scope_type: ScopeType | None,
        scope_id: str | None,
        now: datetime,
        limit: int,
    ) -> list[MemoryRecord]:
        """Ограниченная выборка confirmed active semantic(pinned)/procedural."""
        include_scoped = scope_type is not None and scope_type is not ScopeType.GLOBAL
        items: list[MemoryRecord] = []
        for record in self._records.values():
            if (
                record.user_id != user_id
                or record.deleted_at is not None
                or record.status is not MemoryStatus.ACTIVE
                or record.confirmation_state is not ConfirmationState.CONFIRMED
            ):
                continue
            if record.kind is MemoryKind.SEMANTIC:
                if not record.is_pinned:
                    continue
                if record.valid_from is not None and record.valid_from > now:
                    continue
                if record.valid_to is not None and record.valid_to <= now:
                    continue
            elif record.kind is MemoryKind.PROCEDURAL:
                if record.valid_to is not None and record.valid_to <= now:
                    continue
            else:
                continue
            if record.scope_type is not ScopeType.GLOBAL and not (
                include_scoped and record.scope_type is scope_type and record.scope_id == scope_id
            ):
                continue
            items.append(record)
        items.sort(key=lambda item: item.created_at or item.observed_at, reverse=True)
        items.sort(key=lambda item: 0 if item.kind is MemoryKind.SEMANTIC else 1)
        return items[: max(1, limit)]

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        time_intent: TimeIntent,
        limit: int,
        now: datetime,
    ) -> list[MemoryRecord]:
        """Подстрочный поиск по content/slot (SQL-адаптер использует FTS)."""
        needle = query.strip().casefold()
        allowed_statuses = (
            {MemoryStatus.ACTIVE}
            if time_intent == 'current'
            else {MemoryStatus.ACTIVE, MemoryStatus.SUPERSEDED, MemoryStatus.EXPIRED, MemoryStatus.REVOKED}
        )
        matches: list[MemoryRecord] = []
        for record in self._records.values():
            if record.user_id != user_id or record.deleted_at is not None:
                continue
            if record.status not in allowed_statuses:
                continue
            if time_intent == 'current':
                if record.kind in {MemoryKind.SEMANTIC, MemoryKind.PROCEDURAL} and (
                    record.confirmation_state is not ConfirmationState.CONFIRMED
                ):
                    continue
                if record.expires_at is not None and record.expires_at <= now:
                    continue
            haystack = f'{record.content} {record.slot_key or ""}'.casefold()
            if needle and needle not in haystack:
                continue
            matches.append(record)
        return sorted(matches, key=lambda item: item.observed_at, reverse=True)[:limit]

    async def activate(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int | None,
        now: datetime,
    ) -> MemoryRecord:
        """Атомарно подтвердить кандидата и вытеснить active того же слота."""
        async with self._lock:
            candidate = self._require(user_id, memory_id)
            if candidate.status is not MemoryStatus.CANDIDATE:
                raise VersionConflictError('Кандидат уже обработан.', details={'memory_id': str(memory_id)})
            if expected_revision is not None and candidate.revision != expected_revision:
                raise VersionConflictError('Ревизия кандидата изменилась.')
            current = await self.current_for_slot(
                user_id=user_id,
                slot_key=candidate.slot_key or '',
                scope_type=candidate.scope_type,
                scope_id=candidate.scope_id,
                now=now,
            )
            if current is not None:
                self._records[current.memory_id] = replace(current, status=MemoryStatus.SUPERSEDED, is_pinned=False)
            active = replace(
                candidate,
                status=MemoryStatus.ACTIVE,
                confirmation_state=ConfirmationState.CONFIRMED,
                supersedes_id=current.memory_id if current else candidate.supersedes_id,
                valid_from=now,
                expires_at=None,
            )
            self._records[memory_id] = active
            self._bump(user_id)
            return active

    async def revise(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int,
        value: Any,
        content: str,
        now: datetime,
    ) -> MemoryRecord:
        """Создать новую подтверждённую ревизию и вытеснить старую."""
        async with self._lock:
            existing = self._require(user_id, memory_id)
            if existing.revision != expected_revision:
                raise VersionConflictError('Ревизия записи изменилась.')
            revised = replace(
                existing,
                memory_id=uuid4(),
                revision=existing.revision + 1,
                value=value,
                content=content,
                status=MemoryStatus.ACTIVE,
                confirmation_state=ConfirmationState.CONFIRMED,
                supersedes_id=existing.memory_id,
                valid_from=now,
                expires_at=existing.expires_at,
                source_segment_id=None,
            )
            self._records[existing.memory_id] = replace(existing, status=MemoryStatus.SUPERSEDED, is_pinned=False)
            self._records[revised.memory_id] = revised
            self._bump(user_id)
            return revised

    async def set_pinned(self, *, user_id: str, memory_id: UUID, pinned: bool, now: datetime) -> MemoryRecord:
        """Закрепить/открепить подтверждённую semantic-запись."""
        del now
        async with self._lock:
            record = self._require(user_id, memory_id)
            if record.kind is not MemoryKind.SEMANTIC or record.status is not MemoryStatus.ACTIVE:
                raise VersionConflictError('Закрепить можно только active semantic.')
            if record.confirmation_state is not ConfirmationState.CONFIRMED:
                raise VersionConflictError('Закрепить можно только confirmed-запись.')
            updated = replace(record, is_pinned=pinned)
            self._records[memory_id] = updated
            self._bump(user_id)
            return updated

    async def reject(self, *, user_id: str, memory_id: UUID, now: datetime) -> MemoryRecord:
        """Отклонить кандидата."""
        del now
        async with self._lock:
            record = self._require(user_id, memory_id)
            if record.status is not MemoryStatus.CANDIDATE:
                raise VersionConflictError('Отклонить можно только кандидата.')
            rejected = replace(record, status=MemoryStatus.REJECTED)
            self._records[memory_id] = rejected
            self._bump(user_id)
            return rejected

    async def delete(self, *, user_id: str, memory_id: UUID, now: datetime) -> None:
        """Мягко удалить запись и затереть content/value."""
        async with self._lock:
            record = self._require(user_id, memory_id)
            self._records[memory_id] = replace(
                record,
                status=MemoryStatus.REVOKED,
                content='[deleted]',
                value=None,
                is_pinned=False,
                deleted_at=now,
            )
            self._bump(user_id)

    async def forget_all(self, *, user_id: str, now: datetime) -> None:
        """Удалить все записи пользователя и увеличить эпоху."""
        async with self._lock:
            for memory_id, record in tuple(self._records.items()):
                if record.user_id == user_id and record.deleted_at is None:
                    self._records[memory_id] = replace(
                        record,
                        status=MemoryStatus.REVOKED,
                        content='[deleted]',
                        value=None,
                        is_pinned=False,
                        deleted_at=now,
                    )
            current = self._state.get(user_id, MemoryUserState())
            self._state[user_id] = replace(
                current,
                memory_revision=current.memory_revision + 1,
                memory_epoch=current.memory_epoch + 1,
                epoch_updated_at=now,
            )

    async def state(self, *, user_id: str) -> MemoryUserState:
        """Вернуть ревизию/эпоху и пользовательские переключатели."""
        return self._state.get(user_id, MemoryUserState())

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool,
        write_paused: bool,
        now: datetime,
    ) -> MemoryUserState:
        """Сохранить переключатели «не использовать/не записывать»."""
        async with self._lock:
            current = self._state.get(user_id, MemoryUserState())
            updated = replace(
                current,
                read_paused=read_paused,
                write_paused=write_paused,
                memory_revision=current.memory_revision + 1,
            )
            self._state[user_id] = updated
            return updated

    async def expire(self, *, now: datetime) -> int:
        """Пометить истёкшие кандидаты/эпизоды как expired."""
        expired = 0
        touched: set[str] = set()
        async with self._lock:
            for memory_id, record in tuple(self._records.items()):
                if record.deleted_at is not None or record.expires_at is None:
                    continue
                if record.expires_at > now:
                    continue
                if record.status not in {MemoryStatus.CANDIDATE, MemoryStatus.ACTIVE}:
                    continue
                self._records[memory_id] = replace(record, status=MemoryStatus.EXPIRED, is_pinned=False)
                touched.add(record.user_id)
                expired += 1
            for user_id in touched:
                self._bump(user_id)
        return expired

    async def record_event(
        self,
        *,
        user_id: str,
        memory_id: UUID | None,
        event_type: str,
        revision: int | None,
        memory_epoch: int,
        actor: str,
        metadata: dict[str, Any] | None = None,
        now: datetime,
    ) -> None:
        """Записать аудит-событие без content."""
        self._events.append(
            {
                'user_id': user_id,
                'memory_id': memory_id,
                'event_type': event_type,
                'revision': revision,
                'memory_epoch': memory_epoch,
                'actor': actor,
                'metadata': dict(metadata or {}),
                'created_at': now,
            }
        )

    async def record_projection_event(
        self,
        *,
        user_id: str,
        revision: int,
        memory_epoch: int,
        metadata: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Записать `memory.projection.built`, если для ревизии события ещё нет."""
        if any(
            event['user_id'] == user_id
            and event['event_type'] == 'memory.projection.built'
            and event['revision'] == revision
            and event['memory_epoch'] == memory_epoch
            for event in self._events
        ):
            return False
        await self.record_event(
            user_id=user_id,
            memory_id=None,
            event_type='memory.projection.built',
            revision=revision,
            memory_epoch=memory_epoch,
            actor='system',
            metadata=metadata,
            now=now,
        )
        return True

    def write_paused(self, user_id: str) -> bool:
        """Признак паузы записи для in-memory task-очереди."""
        return bool(self._state.get(user_id, MemoryUserState()).write_paused)

    def _require(self, user_id: str, memory_id: UUID) -> MemoryRecord:
        """Вернуть запись владельца или `NotFoundError`."""
        record = self._records.get(memory_id)
        if record is None or record.user_id != user_id or record.deleted_at is not None:
            raise NotFoundError('Запись памяти не найдена.')
        return record

    def _find_segment(self, record: MemoryRecord) -> MemoryRecord | None:
        """Найти запись с тем же ключом идемпотентности."""
        if not record.source_segment_id:
            return None
        for existing in self._records.values():
            if (
                existing.user_id == record.user_id
                and existing.source_segment_id == record.source_segment_id
                and existing.extractor_version == record.extractor_version
                and (existing.slot_key or '') == (record.slot_key or '')
                and existing.deleted_at is None
            ):
                return existing
        return None

    def _bump(self, user_id: str) -> None:
        """Увеличить memory_revision пользователя."""
        current = self._state.get(user_id, MemoryUserState())
        self._state[user_id] = replace(current, memory_revision=current.memory_revision + 1)


class InMemoryMemoryJobRepository:
    """Очередь jobs и suppression-маркеры в памяти."""

    def __init__(self, *, memory: InMemoryMemoryRepository | None = None) -> None:
        """Инициализировать пустые структуры и необязательный источник пауз записи."""
        self._jobs: dict[UUID, MemoryJob] = {}
        self._by_segment: dict[tuple[str, str], UUID] = {}
        self._suppressions: dict[tuple[str, str, str], datetime] = {}
        self._memory = memory
        self._lock = asyncio.Lock()

    def bind_memory(self, memory: InMemoryMemoryRepository) -> None:
        """Связать с памятью: `list_claimable` отсекает `write_paused` как SQL-адаптер."""
        self._memory = memory

    async def enqueue(self, job: MemoryJob) -> MemoryJob | None:
        """Поставить job; `failed` для того же сегмента переоткрывается."""
        normalized = replace(
            job,
            status='pending',
            attempts=0,
            last_error=None,
            lease_until=None,
        )
        async with self._lock:
            key = (normalized.user_id, normalized.source_segment_id)
            existing_id = self._by_segment.get(key)
            if existing_id is not None:
                existing = self._jobs.get(existing_id)
                if existing is None or existing.status != 'failed':
                    return None
                self._jobs.pop(existing_id, None)
            self._jobs[normalized.job_id] = normalized
            self._by_segment[key] = normalized.job_id
            return normalized

    async def list_completed_without_job(
        self,
        *,
        created_after: datetime,
        limit: int,
    ) -> list[tuple[str, str, datetime]]:
        """In-memory хранилище не видит `app.runs`: reconciliation остаётся no-op."""
        del created_after, limit
        return []

    async def list_pending(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Вернуть claimable jobs: без отсрочки и с истёкшим lease."""
        runnable = [
            job
            for job in self._jobs.values()
            if job.status in {'pending', 'running'} and (job.lease_until is None or job.lease_until <= now)
        ]
        runnable.sort(key=lambda job: (job.created_at is None, job.created_at, job.updated_at is None, job.updated_at))
        return runnable[:limit]

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryJob]:
        """Как `list_pending`, но без пользователей с `write_paused`."""
        pending = await self.list_pending(now=now, limit=len(self._jobs) or limit)
        if self._memory is None:
            return pending[:limit]
        return [job for job in pending if not self._memory.write_paused(job.user_id)][:limit]

    async def get(self, *, job_id: UUID) -> MemoryJob | None:
        """Вернуть job по id."""
        return self._jobs.get(job_id)

    async def try_mark_running(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        lease_until: datetime,
    ) -> bool:
        """Захватить job (в одном процессе гонки нет)."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.updated_at != expected_updated_at:
                return False
            if job.status not in {'pending', 'running'}:
                return False
            if job.lease_until is not None and job.lease_until > now:
                return False
            self._jobs[job_id] = replace(
                job,
                status='running',
                attempts=job.attempts + 1,
                updated_at=now,
                lease_until=lease_until,
            )
            return True

    def _claim_matches(
        self,
        job: MemoryJob,
        *,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
        allowed_statuses: frozenset[str],
    ) -> bool:
        """Проверить, что терминальная запись относится к нашему claim."""
        return (
            job.status in allowed_statuses
            and job.updated_at == expected_updated_at
            and job.lease_until == expected_lease_until
        )

    async def mark_completed(
        self,
        *,
        job_id: UUID,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Завершить job, только если claim всё ещё наш."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not self._claim_matches(
                job,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
                allowed_statuses=frozenset({'running'}),
            ):
                return False
            self._jobs[job_id] = replace(job, status='completed', updated_at=now, lease_until=None)
            return True

    async def mark_failed(
        self,
        *,
        job_id: UUID,
        error: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Зафиксировать ошибку (после лимита попыток — failed)."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not self._claim_matches(
                job,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
                allowed_statuses=frozenset({'pending', 'running'}),
            ):
                return False
            status = 'failed' if job.attempts >= MEMORY_JOB_MAX_ATTEMPTS else 'pending'
            self._jobs[job_id] = replace(
                job,
                status=status,
                last_error=error[:300],
                updated_at=now,
                lease_until=None,
            )
            return True

    async def mark_discarded(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отбросить job, только если claim всё ещё наш."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not self._claim_matches(
                job,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
                allowed_statuses=frozenset({'pending', 'running'}),
            ):
                return False
            self._jobs[job_id] = replace(
                job,
                status='discarded',
                last_error=reason[:300],
                updated_at=now,
                lease_until=None,
            )
            return True

    async def mark_deferred(
        self,
        *,
        job_id: UUID,
        reason: str,
        now: datetime,
        retry_at: datetime,
        expected_updated_at: datetime | None,
        expected_lease_until: datetime | None,
    ) -> bool:
        """Отложить job до `retry_at`, только если claim/запись всё ещё наши."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not self._claim_matches(
                job,
                expected_updated_at=expected_updated_at,
                expected_lease_until=expected_lease_until,
                allowed_statuses=frozenset({'pending', 'running'}),
            ):
                return False
            self._jobs[job_id] = replace(
                job,
                status='pending',
                last_error=reason[:300],
                updated_at=now,
                lease_until=retry_at,
            )
            return True

    async def suppress(
        self,
        *,
        user_id: str,
        source_segment_id: str,
        slot_key: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Запомнить suppression-маркер."""
        del now
        self._suppressions[(user_id, source_segment_id, slot_key)] = expires_at

    async def suppress_many(
        self,
        *,
        user_id: str,
        markers: Sequence[tuple[str, str]],
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """Запомнить пачку suppression-маркеров."""
        del now
        for source_segment_id, slot_key in markers:
            self._suppressions[(user_id, source_segment_id, slot_key)] = expires_at

    async def is_suppressed(self, *, user_id: str, source_segment_id: str, slot_key: str, now: datetime) -> bool:
        """Проверить маркер (истёкшие не учитываются)."""
        expires = self._suppressions.get((user_id, source_segment_id, slot_key))
        return expires is not None and expires > now

    async def purge_suppressions(self, *, now: datetime) -> int:
        """Удалить истёкшие маркеры."""
        expired = [key for key, expires in self._suppressions.items() if expires <= now]
        for key in expired:
            self._suppressions.pop(key, None)
        return len(expired)


__all__ = [
    'InMemoryMemoryJobRepository',
    'InMemoryMemoryRepository',
]
