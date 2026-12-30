"""Тестовые двойники файловой памяти: control plane и S3 content plane."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from src.application.conversations.visibility import (
    CONVERSATION_KIND_CHAT,
    CURATION_EXCLUDED_EXECUTION_CLASSES,
)
from src.application.errors import MemoryEpochChangedError, VersionConflictError
from src.application.memory_workspace.dto import (
    CurationCommitKind,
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
from src.domain.memory_workspace import parse_manifest

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Sequence

__all__ = ['InMemoryMemoryContent', 'InMemoryMemoryWorkspaceRepository']


class InMemoryMemoryContent:
    """In-memory UTF-8 content store с барьером и хуком для гонок."""

    def __init__(self) -> None:
        self.objects: dict[str, str] = {}
        self.fail_write: Exception | None = None
        self.fail_read: Exception | None = None
        self.write_barrier: asyncio.Barrier | None = None
        self.write_hook: Callable[[str, str], Awaitable[None]] | None = None
        self.read_hook: Callable[[str], Awaitable[None]] | None = None
        self.write_calls: list[str] = []
        self.read_calls: list[str] = []

    async def read_content(self, key: str) -> str | None:
        self.read_calls.append(key)
        if self.read_hook is not None:
            await self.read_hook(key)
        if self.fail_read is not None:
            raise self.fail_read
        return self.objects.get(key)

    async def write_content(self, key: str, text: str) -> None:
        self.write_calls.append(key)
        if self.write_hook is not None:
            await self.write_hook(key, text)
        if self.write_barrier is not None:
            await self.write_barrier.wait()
        if self.fail_write is not None:
            raise self.fail_write
        self.objects[key] = text

    async def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self.objects if key.startswith(prefix)]
        for key in keys:
            del self.objects[key]
        return len(keys)

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))


@dataclass
class _Event:
    user_id: str
    revision_id: int | None
    event_type: str
    actor: str
    metadata: dict[str, Any]


class InMemoryMemoryWorkspaceRepository:
    """Общий двойник `MemoryWorkspaceRepositoryPort` и `MemoryInboxRepositoryPort`."""

    def __init__(self) -> None:
        self.states: dict[str, MemoryWorkspaceState] = {}
        self.revisions: dict[str, dict[int, MemoryRevisionInfo]] = {}
        self.inbox: dict[UUID, MemoryInboxItem] = {}
        self.events: list[_Event] = []
        self.jobs: dict[UUID, MemoryCurationJob] = {}
        self.curation_runs: dict[str, list[MemoryCurationRun]] = {}
        self.curation_messages: dict[str, list[MemoryCurationMessage]] = {}
        self.deleted_users: set[str] = set()
        self._next_revision_id = 0

    async def get_state(self, *, user_id: str) -> MemoryWorkspaceState | None:
        return self.states.get(user_id)

    async def ensure_state(self, *, user_id: str, now: datetime) -> MemoryWorkspaceState:
        state = self.states.get(user_id)
        if state is None:
            state = MemoryWorkspaceState(user_id=user_id, updated_at=now)
            self.states[user_id] = state
        return state

    async def allocate_revision_id(self) -> int:
        self._next_revision_id += 1
        return self._next_revision_id

    async def activate_revision(  # noqa: PLR0913 - зеркало CAS-контракта порта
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
        state = self.states.get(user_id)
        if state is None:
            raise RuntimeError('state отсутствует')
        if state.memory_epoch != expected_epoch:
            raise MemoryEpochChangedError('Поколение памяти изменилось; ревизия не активирована.')
        if state.active_revision != expected_revision:
            raise VersionConflictError('Активная ревизия памяти изменилась.')
        if parent_revision != state.active_revision:
            raise VersionConflictError('Родительская ревизия памяти не совпадает с активной.')
        info = MemoryRevisionInfo(
            revision_id=revision_id,
            parent_revision=parent_revision,
            author=author,
            source_job_id=source_job_id,
            files=parse_manifest(manifest),
            created_at=now,
        )
        self.revisions.setdefault(user_id, {})[revision_id] = info
        updated = replace(state, active_revision=revision_id, updated_at=now)
        self.states[user_id] = updated
        self.events.append(_Event(user_id, revision_id, event_type, author, dict(event_metadata)))
        return updated

    async def get_revision(self, *, user_id: str, revision_id: int) -> MemoryRevisionInfo | None:
        return self.revisions.get(user_id, {}).get(revision_id)

    async def list_revisions(self, *, user_id: str, limit: int) -> list[MemoryRevisionInfo]:
        items = sorted(self.revisions.get(user_id, {}).values(), key=lambda item: item.revision_id, reverse=True)
        return items[: max(1, limit)]

    async def list_user_revisions_after(
        self,
        *,
        user_id: str,
        after_revision_id: int,
        limit: int,
    ) -> list[MemoryRevisionInfo]:
        items = sorted(
            (
                item
                for item in self.revisions.get(user_id, {}).values()
                if item.author == 'user' and item.revision_id > after_revision_id
            ),
            key=lambda item: item.revision_id,
        )
        return items[: max(1, limit)]

    async def list_cleanup_candidates(
        self,
        *,
        user_id: str,
        keep_limit: int,
        older_than: datetime,
        active_revision: int | None,
    ) -> list[MemoryRevisionInfo]:
        items = sorted(self.revisions.get(user_id, {}).values(), key=lambda item: item.revision_id)
        newest = {item.revision_id for item in items[-max(1, keep_limit) :]}
        return [
            item
            for item in items
            if item.revision_id != active_revision and (item.created_at < older_than or item.revision_id not in newest)
        ]

    async def delete_revision(self, *, user_id: str, revision_id: int) -> bool:
        state = self.states.get(user_id)
        if state is not None and state.active_revision == revision_id:
            return False
        return self.revisions.get(user_id, {}).pop(revision_id, None) is not None

    async def forget_all(self, *, user_id: str, actor: str, now: datetime) -> MemoryForgetResult:
        state = self.states.get(user_id)
        if state is None:
            state = MemoryWorkspaceState(user_id=user_id, updated_at=now)
        epoch = state.memory_epoch + 1
        self.states[user_id] = replace(
            state,
            memory_epoch=epoch,
            active_revision=None,
            last_curated_at=now,
            last_curated_run_created_at=now,
            last_curated_run_id='',
            last_curated_revision=None,
            updated_at=now,
        )
        revisions_removed = len(self.revisions.get(user_id, {}))
        self.revisions[user_id] = {}
        inbox_ids = [key for key, item in self.inbox.items() if item.user_id == user_id]
        for key in inbox_ids:
            del self.inbox[key]
        for job_key, job in tuple(self.jobs.items()):
            if job.user_id == user_id and job.status in {'pending', 'running'}:
                self.jobs[job_key] = replace(
                    job,
                    status='discarded',
                    error_code='forget_all',
                    lease_until=None,
                    updated_at=now,
                    finished_at=now,
                )
        self.events.append(
            _Event(
                user_id,
                None,
                'forget.completed',
                actor,
                {'memory_epoch': epoch, 'revisions_removed': revisions_removed, 'inbox_removed': len(inbox_ids)},
            )
        )
        return MemoryForgetResult(
            memory_epoch=epoch,
            revisions_removed=revisions_removed,
            inbox_removed=len(inbox_ids),
            content_cleaned=False,
        )

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool | None,
        update_paused: bool | None,
        actor: str,
        now: datetime,
    ) -> MemoryWorkspaceState:
        state = await self.ensure_state(user_id=user_id, now=now)
        if read_paused is None and update_paused is None:
            return state
        updated = replace(
            state,
            read_paused=state.read_paused if read_paused is None else read_paused,
            update_paused=state.update_paused if update_paused is None else update_paused,
            updated_at=now,
        )
        self.states[user_id] = updated
        self.events.append(
            _Event(
                user_id,
                None,
                'controls.updated',
                actor,
                {'read_paused': updated.read_paused, 'update_paused': updated.update_paused},
            )
        )
        return updated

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
        pending = [item for item in self.inbox.values() if item.user_id == user_id and item.status == 'pending']
        if len(pending) >= max_items:
            return None
        item = MemoryInboxItem(
            inbox_id=inbox_id,
            user_id=user_id,
            object_key=object_key,
            source_run_id=source_run_id,
            status='pending',
            created_at=now,
        )
        self.inbox[inbox_id] = item
        self.events.append(
            _Event(
                user_id, None, 'inbox.created', 'system', {'inbox_id': str(inbox_id), 'source_run_id': source_run_id}
            )
        )
        return item

    async def list_inbox_items(
        self,
        *,
        user_id: str,
        status: str | None,
        limit: int,
    ) -> list[MemoryInboxItem]:
        items = [
            item
            for item in self.inbox.values()
            if item.user_id == user_id and (status is None or item.status == status)
        ]
        items.sort(key=lambda item: (item.created_at, str(item.inbox_id)))
        return items[: max(1, limit)]

    async def count_pending_for_user(self, *, user_id: str) -> int:
        return sum(1 for item in self.inbox.values() if item.user_id == user_id and item.status == 'pending')

    async def get_inbox_item(self, *, user_id: str, inbox_id: UUID) -> MemoryInboxItem | None:
        item = self.inbox.get(inbox_id)
        if item is None or item.user_id != user_id:
            return None
        return item

    async def discard_inbox_item(
        self,
        *,
        user_id: str,
        inbox_id: UUID,
        actor: str,
        now: datetime,
    ) -> MemoryInboxItem | None:
        item = await self.get_inbox_item(user_id=user_id, inbox_id=inbox_id)
        if item is None:
            return None
        if item.status != 'pending':
            return item
        updated = replace(item, status='discarded', processed_at=now)
        self.inbox[inbox_id] = updated
        self.events.append(_Event(user_id, None, 'inbox.discarded', actor, {'inbox_id': str(inbox_id)}))
        return updated

    async def mark_inbox_processed(
        self,
        *,
        user_id: str,
        inbox_ids: Sequence[UUID],
        job_id: UUID | None,
        actor: str,
        now: datetime,
    ) -> int:
        updated = 0
        for inbox_id in inbox_ids:
            item = await self.get_inbox_item(user_id=user_id, inbox_id=inbox_id)
            if item is None or item.status != 'pending':
                continue
            self.inbox[inbox_id] = replace(item, status='processed', processed_at=now, processed_job_id=job_id)
            updated += 1
        if updated:
            self.events.append(
                _Event(
                    user_id,
                    None,
                    'inbox.processed',
                    actor,
                    {'count': updated, 'job_id': str(job_id) if job_id is not None else None},
                )
            )
        return updated

    async def delete_all_inbox(self, *, user_id: str) -> int:
        ids = [key for key, item in self.inbox.items() if item.user_id == user_id]
        for key in ids:
            del self.inbox[key]
        return len(ids)

    async def has_pending_since(self, *, user_id: str, since: datetime | None) -> bool:
        return any(
            item.user_id == user_id and item.status == 'pending' and (since is None or item.created_at > since)
            for item in self.inbox.values()
        )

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
        existing = await self.get_active_for_user(user_id=user_id)
        if existing is not None:
            return existing, False
        job = MemoryCurationJob(
            job_id=uuid4(),
            user_id=user_id,
            trigger=trigger,
            status='pending',
            expected_epoch=expected_epoch,
            base_revision=base_revision,
            lease_until=None,
            attempts=0,
            error_code=None,
            created_at=now,
            updated_at=now,
            finished_at=None,
            window_upper_bound=window_upper_bound,
            requeue_count=0,
        )
        self.jobs[job.job_id] = job
        return job, True

    def _claimable(self, job: MemoryCurationJob, now: datetime) -> bool:
        if job.user_id in self.deleted_users:
            return False
        state = self.states.get(job.user_id)
        if state is not None and state.update_paused:
            return False
        if job.status == 'pending':
            return True
        return job.status == 'running' and (job.lease_until is None or job.lease_until < now)

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryCurationJob]:
        items = sorted(
            (job for job in self.jobs.values() if self._claimable(job, now)),
            key=lambda job: (job.created_at, str(job.job_id)),
        )
        return items[: max(1, limit)]

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> MemoryCurationJob | None:
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        job = self.jobs.get(job_id)
        if job is None or not self._claimable(job, now):
            return None
        claimed = replace(
            job,
            status='running',
            attempts=job.attempts + 1,
            lease_until=now + timedelta(seconds=lease_seconds),
            error_code=None,
            window_upper_bound=job.window_upper_bound or now,
            updated_at=now,
        )
        self.jobs[job_id] = claimed
        return claimed

    async def claim_next(self, *, now: datetime, lease_seconds: float) -> MemoryCurationJob | None:
        claimable = await self.list_claimable(now=now, limit=1)
        if not claimable:
            return None
        return await self.claim_job(job_id=claimable[0].job_id, now=now, lease_seconds=lease_seconds)

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempts: int,
        now: datetime,
        lease_seconds: float,
    ) -> bool:
        job = self.jobs.get(job_id)
        if (
            job is None
            or job.status != 'running'
            or job.attempts != attempts
            or job.lease_until is None
            or job.lease_until <= now
        ):
            return False
        self.jobs[job_id] = replace(
            job,
            lease_until=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
        return True

    async def finish_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        status: str,
        now: datetime,
        error_code: str | None = None,
    ) -> bool:
        if status not in {'completed', 'no_changes', 'discarded', 'failed'}:
            raise ValueError(f'недопустимый терминальный статус задачи: {status}')
        job = self.jobs.get(job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return False
        self.jobs[job_id] = replace(
            job,
            status=status,
            error_code=error_code,
            lease_until=None,
            updated_at=now,
            finished_at=now,
        )
        return True

    async def defer_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        error_code: str | None,
        now: datetime,
    ) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return False
        self.jobs[job_id] = replace(
            job,
            status='pending',
            error_code=error_code,
            lease_until=None,
            updated_at=now,
            finished_at=None,
        )
        return True

    async def get_job(self, *, job_id: UUID) -> MemoryCurationJob | None:
        return self.jobs.get(job_id)

    async def get_active_for_user(self, *, user_id: str) -> MemoryCurationJob | None:
        items = sorted(
            (job for job in self.jobs.values() if job.user_id == user_id and job.status in {'pending', 'running'}),
            key=lambda job: (job.created_at, str(job.job_id)),
        )
        return items[0] if items else None

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[MemoryCurationJob]:
        items = sorted(
            (job for job in self.jobs.values() if job.user_id == user_id),
            key=lambda job: (job.created_at, str(job.job_id)),
            reverse=True,
        )
        return items[: max(1, limit)]

    async def list_due_users(self, *, now: datetime, due_before: datetime, limit: int) -> list[str]:
        users = (
            set(self.states)
            | set(self.curation_runs)
            | {item.user_id for item in self.inbox.values()}
            | {user_id for user_id, revs in self.revisions.items() if revs}
        )
        due: list[tuple[bool, datetime, str]] = []
        for user_id in users:
            if user_id in self.deleted_users:
                continue
            state = self.states.get(user_id)
            if state is not None and state.update_paused:
                continue
            if await self.get_active_for_user(user_id=user_id) is not None:
                continue
            if state is not None and state.last_curated_at is not None and state.last_curated_at > due_before:
                continue
            has_run = bool(
                await self.list_runs_for_curation(
                    user_id=user_id,
                    after_created_at=state.last_curated_run_created_at if state else None,
                    after_run_id=(state.last_curated_run_id if state else '') or '',
                    upper_bound=now,
                    limit=1,
                )
            )
            has_inbox = await self.has_pending_since(
                user_id=user_id,
                since=state.last_curated_at if state else None,
            )
            last_revision = (state.last_curated_revision if state else None) or 0
            revisions = await self.list_user_revisions_after(
                user_id=user_id,
                after_revision_id=last_revision,
                limit=1,
            )
            if not (has_run or has_inbox or revisions):
                continue
            last_at = state.last_curated_at if state is not None else None
            due.append((last_at is not None, last_at or due_before, user_id))
        due.sort()
        return [user_id for _has, _at, user_id in due[: max(1, limit)]]

    async def has_pending_inbox_since(self, *, user_id: str, since: datetime | None) -> bool:
        return await self.has_pending_since(user_id=user_id, since=since)

    @staticmethod
    def _run_visible_for_curation(run: MemoryCurationRun) -> bool:
        """Повторить SQL-фильтр окна: только видимый chat без фоновых классов."""
        return (
            run.conversation_kind == CONVERSATION_KIND_CHAT
            and run.execution_class not in CURATION_EXCLUDED_EXECUTION_CLASSES
        )

    @staticmethod
    def _run_visible_for_curation(run: MemoryCurationRun) -> bool:
        """Повторить SQL-фильтр окна: только видимый chat без фоновых классов."""
        return (
            run.conversation_kind == CONVERSATION_KIND_CHAT
            and run.execution_class not in CURATION_EXCLUDED_EXECUTION_CLASSES
        )

    async def list_runs_for_curation(
        self,
        *,
        user_id: str,
        after_created_at: datetime | None,
        after_run_id: str,
        upper_bound: datetime,
        limit: int,
    ) -> list[MemoryCurationRun]:
        items = sorted(
            (
                run
                for run in self.curation_runs.get(user_id, ())
                if self._run_visible_for_curation(run)
                and run.created_at <= upper_bound
                and (after_created_at is None or (run.created_at, run.run_id) > (after_created_at, after_run_id))
            ),
            key=lambda run: (run.created_at, run.run_id),
        )
        return items[: max(1, limit)]

    async def list_curation_messages(
        self,
        *,
        user_id: str,
        run_ids: Sequence[str],
    ) -> list[MemoryCurationMessage]:
        del user_id
        runs = {run.run_id: run for items in self.curation_runs.values() for run in items}
        result: list[MemoryCurationMessage] = []
        for run_id in run_ids:
            run = runs.get(run_id)
            if run is not None and not self._run_visible_for_curation(run):
                continue
            messages = [
                message
                for message in self.curation_messages.get(run_id, ())
                if message.role in {'user', 'assistant'} and not message.is_system_origin
            ]
            assistants = [index for index, message in enumerate(messages) if message.role == 'assistant']
            last_assistant = assistants[-1] if assistants else None
            for index, message in enumerate(messages):
                if message.role == 'user' or index == last_assistant:
                    result.append(message)
        return result

    async def finalize_curation(  # noqa: PLR0911
        self,
        commit: MemoryCurationCommit,
    ) -> MemoryCurationCommitResult:
        state = self.states.get(commit.user_id)
        if state is None:
            state = MemoryWorkspaceState(user_id=commit.user_id, updated_at=commit.now)
            self.states[commit.user_id] = state
        job = self.jobs.get(commit.job_id)
        if job is None or job.user_id != commit.user_id or job.status != 'running' or job.attempts != commit.attempts:
            return MemoryCurationCommitResult(kind=CurationCommitKind.JOB_LOST)
        if state.update_paused:
            self.jobs[commit.job_id] = replace(
                job,
                status='pending',
                error_code='paused',
                lease_until=None,
                updated_at=commit.now,
                finished_at=None,
            )
            return MemoryCurationCommitResult(kind=CurationCommitKind.PAUSED, error_code='paused')
        if state.memory_epoch != commit.expected_epoch:
            self.jobs[commit.job_id] = replace(
                job,
                status='discarded',
                error_code='epoch_changed',
                lease_until=None,
                updated_at=commit.now,
                finished_at=commit.now,
            )
            return MemoryCurationCommitResult(kind=CurationCommitKind.DISCARDED, error_code='epoch_changed')
        if state.active_revision != commit.expected_revision:
            next_count = job.requeue_count + 1
            if next_count >= commit.max_conflict_retries:
                self.jobs[commit.job_id] = replace(
                    job,
                    status='failed',
                    error_code='revision_conflict',
                    lease_until=None,
                    requeue_count=next_count,
                    updated_at=commit.now,
                    finished_at=commit.now,
                )
                return MemoryCurationCommitResult(kind=CurationCommitKind.FAILED, error_code='revision_conflict')
            self.jobs[commit.job_id] = replace(
                job,
                status='pending',
                error_code='revision_conflict',
                lease_until=None,
                requeue_count=next_count,
                updated_at=commit.now,
                finished_at=None,
            )
            return MemoryCurationCommitResult(kind=CurationCommitKind.RETRY, error_code='revision_conflict')
        if commit.revision_id is None:
            self.states[commit.user_id] = replace(
                state,
                last_curated_at=commit.now,
                last_curated_run_created_at=commit.watermark_created_at,
                last_curated_run_id=commit.watermark_run_id,
                last_curated_revision=commit.expected_revision,
                updated_at=commit.now,
            )
            self.jobs[commit.job_id] = replace(
                job,
                status='no_changes',
                error_code=None,
                lease_until=None,
                updated_at=commit.now,
                finished_at=commit.now,
            )
            await self._mark_inbox_processed(commit)
            return MemoryCurationCommitResult(kind=CurationCommitKind.NO_CHANGES)
        if commit.manifest is None:
            raise RuntimeError('ревизия куратора без manifest')
        info = MemoryRevisionInfo(
            revision_id=commit.revision_id,
            parent_revision=commit.expected_revision,
            author='curator',
            source_job_id=commit.job_id,
            files=parse_manifest(commit.manifest),
            created_at=commit.now,
        )
        self.revisions.setdefault(commit.user_id, {})[commit.revision_id] = info
        self.states[commit.user_id] = replace(
            state,
            active_revision=commit.revision_id,
            last_curated_at=commit.now,
            last_curated_run_created_at=commit.watermark_created_at,
            last_curated_run_id=commit.watermark_run_id,
            last_curated_revision=commit.revision_id,
            updated_at=commit.now,
        )
        metadata = dict(commit.event_metadata)
        metadata.setdefault('parent_revision', commit.expected_revision)
        metadata.setdefault('file_count', len(info.files))
        metadata.setdefault('author', 'curator')
        metadata.setdefault('source_job_id', str(commit.job_id))
        self.events.append(_Event(commit.user_id, commit.revision_id, 'revision.created', 'curator', metadata))
        self.jobs[commit.job_id] = replace(
            job,
            status='completed',
            error_code=None,
            lease_until=None,
            updated_at=commit.now,
            finished_at=commit.now,
        )
        await self._mark_inbox_processed(commit)
        return MemoryCurationCommitResult(
            kind=CurationCommitKind.COMPLETED,
            revision_id=commit.revision_id,
        )

    async def _mark_inbox_processed(self, commit: MemoryCurationCommit) -> None:
        updated = 0
        for inbox_id in commit.inbox_ids:
            item = self.inbox.get(inbox_id)
            if item is None or item.user_id != commit.user_id or item.status != 'pending':
                continue
            self.inbox[inbox_id] = replace(
                item,
                status='processed',
                processed_at=commit.now,
                processed_job_id=commit.job_id,
            )
            updated += 1
        if updated:
            self.events.append(
                _Event(
                    commit.user_id,
                    None,
                    'inbox.processed',
                    'curator',
                    {'count': updated, 'job_id': str(commit.job_id)},
                )
            )
