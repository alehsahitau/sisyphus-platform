"""Куратор файловой памяти на PostgreSQL: выборка, claim, атомарная фиксация."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import asyncpg
import pytest

from src.application.memory_workspace.curation import MemoryCurationService
from src.application.memory_workspace.dto import (
    CuratorDecision,
    CuratorOperation,
    MemoryCurationCommit,
    MemoryCurationJob,
    MemoryCurationMessage,
)
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.domain.memory_workspace import build_manifest
from src.domain.notification import NotificationKind
from src.domain.user_storage import memory_object_key
from src.infrastructure.persistence import (
    PostgresMemoryCurationJobRepository,
    PostgresMemoryWorkspaceRepository,
    PostgresNotificationRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _Content:
    """In-memory content plane для интеграции control plane."""

    def __init__(self) -> None:
        self.objects: dict[str, str] = {}

    async def read_content(self, key: str) -> str | None:
        return self.objects.get(key)

    async def write_content(self, key: str, text: str) -> None:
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


class _Agent:
    """Детерминированный fake-агент куратора."""

    def __init__(self, decision: CuratorDecision) -> None:
        self.decision = decision
        self.calls: list[Any] = []

    async def curate(self, request: Any) -> CuratorDecision:
        self.calls.append(request)
        return self.decision


class _Tombstones:
    """Пустой tombstone-порт для интеграционного сценария."""

    async def is_user_deleted(self, *, user_id: str) -> bool:
        del user_id
        return False


def _policy() -> FileMemoryPolicy:
    return FileMemoryPolicy(
        enabled=True,
        curator_enabled=True,
        curator_schedule_days=30,
        curator_scan_seconds=3600.0,
        curator_lease_seconds=1800.0,
        curator_batch_runs=20,
        curator_max_input_chars=60000,
        revision_history_limit=20,
        revision_retention_days=90,
        max_memory_file_bytes=32768,
        core_max_chars=4000,
        inbox_max_items=10,
    )


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что 320_memory_curator применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'SELECT '
            "EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('app.memory_workspace_state') "
            "AND attname = 'last_curated_revision' AND NOT attisdropped) AS state_col, "
            "EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('app.memory_curation_jobs') "
            "AND attname = 'window_upper_bound' AND NOT attisdropped) AS job_col"
        )
        row = await cur.fetchone()
        return bool(row and row['state_col'] and row['job_col'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


async def _seed_conversation(
    pool: AsyncConnectionPool[Any],
    *,
    user_id: str,
    conversation_id: str,
    kind: str = 'chat',
    deleted: bool = False,
) -> None:
    deleted_at = _NOW if deleted else None
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations '
            '(conversation_id, user_id, thread_id, agent_id, title, conversation_kind, deleted_at) '
            "VALUES (%s, %s, %s, 'agent', 't', %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
            (conversation_id, user_id, conversation_id, kind, deleted_at),
        )


async def _seed_run(
    pool: AsyncConnectionPool[Any],
    *,
    user_id: str,
    run_id: str,
    conversation_id: str,
    created_at: datetime,
    execution_class: str = 'interactive',
    status: str = 'completed',
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.runs '
            '(run_id, conversation_id, thread_id, user_id, agent_id, status, execution_class, created_at) '
            "VALUES (%s, %s, %s, %s, 'agent', %s, %s, %s)",
            (run_id, conversation_id, run_id, user_id, status, execution_class, created_at),
        )


async def _seed_message(
    pool: AsyncConnectionPool[Any],
    *,
    conversation_id: str,
    run_id: str,
    role: str,
    content: str,
    message_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        if metadata is None:
            await cur.execute(
                'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) '
                'VALUES (%s, %s, %s, %s, %s)',
                (conversation_id, message_id or f'{run_id}-{role}-{uuid4().hex[:6]}', run_id, role, content),
            )
            return
        await cur.execute(
            'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content, metadata) '
            'VALUES (%s, %s, %s, %s, %s, %s::jsonb)',
            (
                conversation_id,
                message_id or f'{run_id}-{role}-{uuid4().hex[:6]}',
                run_id,
                role,
                content,
                json.dumps(metadata),
            ),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.notifications WHERE user_id = $1', user_id)
                await connection.execute(
                    'DELETE FROM app.messages WHERE conversation_id IN '
                    '(SELECT conversation_id FROM app.conversations WHERE user_id = $1)',
                    user_id,
                )
                await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.deleted_users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_due_users_and_run_window_exclude_research_deleted_and_paused(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Скан и окно run'ов исключают research, удалённые разговоры и паузу."""
    due_user = run_namespace.user('due')
    research_user = run_namespace.user('research')
    deleted_user = run_namespace.user('deleted')
    paused_user = run_namespace.user('paused')
    inbox_user = run_namespace.user('inbox')
    users = (due_user, research_user, deleted_user, paused_user, inbox_user)

    async def _scenario() -> tuple[list[str], list[Any], list[MemoryCurationMessage], list[Any]] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return None
            for user_id in users:
                await _seed_user(pool, user_id)
            _register_cleanup(cleanup_registry, users)
            await _seed_conversation(pool, user_id=due_user, conversation_id=f'{due_user}-conv')
            await _seed_run(
                pool,
                user_id=due_user,
                run_id=f'{due_user}-run',
                conversation_id=f'{due_user}-conv',
                created_at=_NOW - timedelta(hours=1),
            )
            await _seed_message(
                pool, conversation_id=f'{due_user}-conv', run_id=f'{due_user}-run', role='user', content='Хочу remote'
            )
            await _seed_message(
                pool, conversation_id=f'{due_user}-conv', run_id=f'{due_user}-run', role='assistant', content='Принял'
            )
            await _seed_message(
                pool,
                conversation_id=f'{due_user}-conv',
                run_id=f'{due_user}-run',
                role='user',
                content='Служебный вход продолжения',
                metadata={'origin': 'subagent_followup'},
            )

            await _seed_conversation(pool, user_id=research_user, conversation_id=f'{research_user}-conv')
            await _seed_run(
                pool,
                user_id=research_user,
                run_id=f'{research_user}-run',
                conversation_id=f'{research_user}-conv',
                created_at=_NOW - timedelta(hours=1),
                execution_class='research',
            )
            await _seed_conversation(pool, user_id=deleted_user, conversation_id=f'{deleted_user}-conv', deleted=True)
            await _seed_run(
                pool,
                user_id=deleted_user,
                run_id=f'{deleted_user}-run',
                conversation_id=f'{deleted_user}-conv',
                created_at=_NOW - timedelta(hours=1),
            )
            await _seed_conversation(pool, user_id=paused_user, conversation_id=f'{paused_user}-conv')
            await _seed_run(
                pool,
                user_id=paused_user,
                run_id=f'{paused_user}-run',
                conversation_id=f'{paused_user}-conv',
                created_at=_NOW - timedelta(hours=1),
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.memory_workspace_state (user_id, update_paused, updated_at) VALUES (%s, TRUE, %s)',
                    (paused_user, _NOW),
                )
                await cur.execute(
                    'INSERT INTO app.memory_workspace_state (user_id, last_curated_at, updated_at) VALUES (%s, %s, %s)',
                    (inbox_user, _NOW - timedelta(days=40), _NOW - timedelta(days=40)),
                )
                await cur.execute(
                    'INSERT INTO app.memory_inbox (inbox_id, user_id, object_key, status, created_at) '
                    "VALUES (%s, %s, %s, 'pending', %s)",
                    (uuid4(), inbox_user, f'users/{inbox_user}/inbox/a.md', _NOW - timedelta(days=1)),
                )
            repo = PostgresMemoryCurationJobRepository(pool=pool)
            due = await repo.list_due_users(now=_NOW, due_before=_NOW - timedelta(days=30), limit=50)
            runs = await repo.list_runs_for_curation(
                user_id=due_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            messages = await repo.list_curation_messages(user_id=due_user, run_ids=[f'{due_user}-run'])
            research_runs = await repo.list_runs_for_curation(
                user_id=research_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            deleted_runs = await repo.list_runs_for_curation(
                user_id=deleted_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            return due, runs, messages, research_runs + deleted_runs
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 320_memory_curator не применена')
    due, runs, messages, excluded_runs = outcome

    assert due_user in due
    assert inbox_user in due
    assert research_user not in due
    assert deleted_user not in due
    assert paused_user not in due
    assert [run.run_id for run in runs] == [f'{due_user}-run']
    assert excluded_runs == []
    assert [(message.role, message.content) for message in messages] == [
        ('user', 'Хочу remote'),
        ('assistant', 'Принял'),
    ]


def test_finalize_curation_is_atomic_rolls_back_and_handles_conflict_pause_epoch(  # noqa: PLR0915
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Фиксация ревизии атомарна; сбой откатывает всё; конфликт/пауза/epoch не пишут state."""
    user = run_namespace.user('finalize')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            workspace_repo = PostgresMemoryWorkspaceRepository(pool=pool)
            repo = PostgresMemoryCurationJobRepository(pool=pool)
            await workspace_repo.ensure_state(user_id=user, now=_NOW)
            job, _created = await repo.enqueue_or_get_active(
                user_id=user,
                trigger='manual',
                expected_epoch=0,
                base_revision=None,
                window_upper_bound=_NOW,
                now=_NOW,
            )
            claimed = await repo.claim_job(job_id=job.job_id, now=_NOW, lease_seconds=1800)
            assert claimed is not None
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.memory_inbox (inbox_id, user_id, object_key, status, created_at) '
                    "VALUES (%s, %s, %s, 'pending', %s)",
                    (uuid4(), user, f'users/{user}/inbox/n.md', _NOW),
                )
                await cur.execute('SELECT inbox_id FROM app.memory_inbox WHERE user_id = %s', (user,))
                inbox_row = await cur.fetchone()
            inbox_id = inbox_row['inbox_id']
            revision_id = await workspace_repo.allocate_revision_id()
            manifest = build_manifest({'MEMORY.md': 'ядро'})
            commit = MemoryCurationCommit(
                user_id=user,
                job_id=claimed.job_id,
                attempts=claimed.attempts,
                expected_epoch=0,
                expected_revision=None,
                revision_id=revision_id,
                manifest=manifest,
                watermark_created_at=_NOW,
                watermark_run_id='run-1',
                inbox_ids=(inbox_id,),
                event_metadata={'operation': 'curation'},
                now=_NOW,
            )
            rollback_error: str | None = None
            try:
                await repo.finalize_curation(replace(commit, event_metadata={'bad': object()}))
            except Exception as exc:  # noqa: BLE001 - проверяется откат транзакции
                rollback_error = type(exc).__name__
            state_after_rollback = await workspace_repo.get_state(user_id=user)
            revisions_after_rollback = await workspace_repo.list_revisions(user_id=user, limit=10)
            job_after_rollback = await repo.get_job(job_id=claimed.job_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT status FROM app.memory_inbox WHERE inbox_id = %s', (inbox_id,))
                inbox_row_after = await cur.fetchone()
            inbox_after_rollback = inbox_row_after['status'] if inbox_row_after is not None else None

            paused_state = await workspace_repo.set_controls(
                user_id=user, read_paused=None, update_paused=True, actor='user', now=_NOW
            )
            paused = await repo.finalize_curation(commit)
            paused_job = await repo.get_job(job_id=claimed.job_id)
            await workspace_repo.set_controls(
                user_id=user, read_paused=None, update_paused=False, actor='user', now=_NOW
            )
            claimed_again = await repo.claim_job(job_id=claimed.job_id, now=_NOW, lease_seconds=1800)
            assert claimed_again is not None
            conflict = await repo.finalize_curation(
                replace(commit, attempts=claimed_again.attempts, expected_revision=999, max_conflict_retries=1)
            )
            conflict_job = await repo.get_job(job_id=claimed.job_id)

            job2, _ = await repo.enqueue_or_get_active(
                user_id=user,
                trigger='manual',
                expected_epoch=0,
                base_revision=None,
                window_upper_bound=_NOW,
                now=_NOW,
            )
            claimed2 = await repo.claim_job(job_id=job2.job_id, now=_NOW, lease_seconds=1800)
            assert claimed2 is not None
            await workspace_repo.forget_all(user_id=user, actor='user', now=_NOW)
            epoch_claim = await repo.get_job(job_id=job2.job_id)
            stale = await repo.finalize_curation(
                replace(
                    commit,
                    job_id=job2.job_id,
                    attempts=claimed2.attempts,
                    expected_epoch=0,
                    revision_id=None,
                    manifest=None,
                    inbox_ids=(),
                )
            )
            stale_job = await repo.get_job(job_id=job2.job_id)
            return {
                'rollback_error': rollback_error,
                'state_after_rollback': state_after_rollback,
                'revisions_after_rollback': revisions_after_rollback,
                'job_after_rollback': job_after_rollback,
                'inbox_after_rollback': inbox_after_rollback,
                'paused_state': paused_state,
                'paused': paused,
                'paused_job': paused_job,
                'conflict': conflict,
                'conflict_job': conflict_job,
                'epoch_claim': epoch_claim,
                'stale': stale,
                'stale_job': stale_job,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 320_memory_curator не применена')
    assert outcome['rollback_error'] is not None
    assert outcome['state_after_rollback'].active_revision is None
    assert outcome['state_after_rollback'].last_curated_at is None
    assert outcome['revisions_after_rollback'] == []
    assert outcome['job_after_rollback'].status == 'running'
    assert outcome['inbox_after_rollback'] == 'pending'
    assert outcome['paused'].kind.value == 'paused'
    assert outcome['paused_job'].status == 'pending'
    assert outcome['paused_job'].error_code == 'paused'
    assert outcome['conflict'].kind.value == 'failed'
    assert outcome['conflict'].error_code == 'revision_conflict'
    assert outcome['conflict_job'].status == 'failed'
    assert outcome['epoch_claim'].status == 'discarded'
    assert outcome['stale'].kind.value == 'job_lost'
    assert outcome['stale_job'].status == 'discarded'


def test_concurrent_claim_has_single_winner(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Две независимые claim'ы одной job: побеждает ровно одна."""
    user = run_namespace.user('claim-race')

    async def _scenario() -> tuple[Any, Any, MemoryCurationJob | None] | None:
        first_pool = await pg_pool_factory(max_size=1)
        second_pool = await pg_pool_factory(max_size=1)
        try:
            if not await _migration_ready(first_pool):
                return None
            await _seed_user(first_pool, user)
            _register_cleanup(cleanup_registry, [user])
            first = PostgresMemoryCurationJobRepository(pool=first_pool)
            second = PostgresMemoryCurationJobRepository(pool=second_pool)
            job, _ = await first.enqueue_or_get_active(
                user_id=user,
                trigger='manual',
                expected_epoch=0,
                base_revision=None,
                window_upper_bound=_NOW,
                now=_NOW,
            )
            barrier = asyncio.Barrier(2)

            async def _claim(repo: Any) -> Any:
                await barrier.wait()
                return await repo.claim_job(job_id=job.job_id, now=_NOW, lease_seconds=1800)

            results = await asyncio.gather(_claim(first), _claim(second))
            stored = await first.get_job(job_id=job.job_id)
            return results[0], results[1], stored
        finally:
            await first_pool.close()
            await second_pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 320_memory_curator не применена')
    first_claim, second_claim, stored = outcome
    winners = [item for item in (first_claim, second_claim) if item is not None]
    assert len(winners) == 1
    assert stored is not None
    assert stored.status == 'running'
    assert stored.attempts == 1


def test_curation_service_end_to_end_on_postgres(  # noqa: PLR0915
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сервис куратора на живом PostgreSQL: S3-ревизия, state, inbox, job и уведомление."""
    user = run_namespace.user('service')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            await _seed_conversation(pool, user_id=user, conversation_id=f'{user}-conv')
            await _seed_run(
                pool,
                user_id=user,
                run_id=f'{user}-run',
                conversation_id=f'{user}-conv',
                created_at=_NOW - timedelta(hours=1),
            )
            await _seed_message(
                pool, conversation_id=f'{user}-conv', run_id=f'{user}-run', role='user', content='Хочу remote'
            )
            await _seed_message(
                pool, conversation_id=f'{user}-conv', run_id=f'{user}-run', role='assistant', content='Запомнил'
            )
            content = _Content()
            policy = _policy()
            workspace_repo = PostgresMemoryWorkspaceRepository(pool=pool)
            curation_repo = PostgresMemoryCurationJobRepository(pool=pool)
            workspace = MemoryWorkspaceService(
                repository=workspace_repo, content=content, policy=policy, clock=lambda: _NOW
            )
            inbox_service = MemoryInboxService(
                repository=workspace_repo, content=content, policy=policy, clock=lambda: _NOW
            )
            await inbox_service.add_note(user, 'Заметка для курации')
            notifications = NotificationService(
                store=PostgresNotificationRepository(pool=pool),
                policy=NotificationPolicy(enabled=True),
                clock=lambda: _NOW,
            )
            agent = _Agent(
                CuratorDecision(
                    action='update',
                    operations=(CuratorOperation(action='write', path='MEMORY.md', content='ядро'),),
                )
            )
            service = MemoryCurationService(
                repository=curation_repo,
                workspace=workspace,
                inbox=inbox_service,
                agent=agent,
                policy=policy,
                notifications=notifications,
                tombstones=_Tombstones(),
                clock=lambda: _NOW,
            )
            requested = await service.request_manual(user)
            job_id = requested.job_id
            assert job_id is not None
            stored_job = await curation_repo.get_job(job_id=UUID(job_id))
            assert stored_job is not None
            claimed = await curation_repo.claim_job(job_id=stored_job.job_id, now=_NOW, lease_seconds=1800)
            assert claimed is not None
            await service.process_claimed(claimed, now=_NOW)
            state = await workspace_repo.get_state(user_id=user)
            revisions = await workspace_repo.list_revisions(user_id=user, limit=10)
            inbox_items = await workspace_repo.list_inbox_items(user_id=user, status=None, limit=10)
            final_job = await curation_repo.get_job(job_id=stored_job.job_id)
            notif_repo = PostgresNotificationRepository(pool=pool)
            notifications_page = await notif_repo.list_for_user(user_id=user, limit=10)
            current = await workspace.get_snapshot(user)
            return {
                'requested': requested,
                'state': state,
                'revisions': revisions,
                'inbox_items': inbox_items,
                'final_job': final_job,
                'notifications': notifications_page,
                'current': current,
                'content': dict(content.objects),
                'agent_calls': len(agent.calls),
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 320_memory_curator не применена')

    assert outcome['requested'].outcome == 'queued'
    assert outcome['agent_calls'] == 1
    state = outcome['state']
    revisions = outcome['revisions']
    assert state is not None
    assert state.active_revision is not None
    assert state.active_revision == revisions[0].revision_id
    assert state.last_curated_run_id == f'{user}-run'
    assert state.last_curated_revision == state.active_revision
    assert revisions[0].author == 'curator'
    assert outcome['inbox_items'][0].status == 'processed'
    assert outcome['final_job'].status == 'completed'
    assert len(outcome['notifications']) == 1
    assert outcome['notifications'][0].kind is NotificationKind.MEMORY_UPDATED
    assert outcome['notifications'][0].artifact_id == str(state.active_revision)
    assert outcome['current'].files == {'MEMORY.md': 'ядро'}
    revision_key = memory_object_key(user, state.active_revision, 'MEMORY.md')
    assert outcome['content'][revision_key] == 'ядро'
    assert not any(key.startswith(f'users/{user}/staging/') for key in outcome['content'])
