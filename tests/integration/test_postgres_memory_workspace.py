"""Файловая память на PostgreSQL: CAS-гонка, epoch/forget, inbox ACL, аккаунт A/B."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest

from src.application.errors import VersionConflictError
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.domain.memory_workspace import build_manifest
from src.domain.user_storage import memory_object_key, user_input_prefix
from src.infrastructure.persistence import (
    PostgresAccountData,
    PostgresMemoryCurationJobRepository,
    PostgresMemoryWorkspaceRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _Content:
    """In-memory content plane с управляемым барьером перед записью."""

    def __init__(self, *, barrier_size: int | None = None) -> None:
        self.objects: dict[str, str] = {}
        self.barrier = asyncio.Barrier(barrier_size) if barrier_size else None

    async def read_content(self, key: str) -> str | None:
        return self.objects.get(key)

    async def write_content(self, key: str, text: str) -> None:
        if self.barrier is not None:
            await self.barrier.wait()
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


class _Ledger:
    """Внешний реестр удалений для DeleteAccountUseCase."""

    def __init__(self) -> None:
        self.appended: list[str] = []

    async def append(self, *, user_id: str, deleted_at: datetime) -> None:
        del deleted_at
        self.appended.append(user_id)


class _Objects:
    """Объектное хранилище-двойник для проверки префикса аккаунта."""

    def __init__(self) -> None:
        self.prefixes: list[str] = []

    async def put(self, key: str, data: bytes, *, content_type: str = '', sha256: str = '') -> None:
        raise AssertionError('put не ожидается')

    async def get(self, key: str) -> bytes | None:
        raise AssertionError('get не ожидается')

    async def delete(self, key: str) -> bool:
        raise AssertionError('delete не ожидается')

    async def delete_prefix(self, prefix: str) -> int:
        self.prefixes.append(prefix)
        return 1

    async def exists(self, key: str) -> bool:
        raise AssertionError('exists не ожидается')


def _policy() -> FileMemoryPolicy:
    """Политика с включённой памятью и лимитами по умолчанию."""
    return FileMemoryPolicy(
        enabled=True,
        revision_history_limit=20,
        revision_retention_days=90,
        max_memory_file_bytes=32768,
        core_max_chars=4000,
        inbox_max_items=5,
    )


def _services(
    pool: AsyncConnectionPool[Any],
    content: _Content,
    *,
    policy: FileMemoryPolicy | None = None,
) -> tuple[MemoryWorkspaceService, MemoryInboxService, PostgresMemoryWorkspaceRepository]:
    """Собрать application-сервисы на PostgreSQL-адаптере."""
    repository = PostgresMemoryWorkspaceRepository(pool=pool)
    active_policy = policy or _policy()
    workspace = MemoryWorkspaceService(
        repository=repository,
        content=content,
        policy=active_policy,
        clock=lambda: _NOW,
    )
    inbox = MemoryInboxService(
        repository=repository,
        content=content,
        policy=active_policy,
        clock=lambda: _NOW,
    )
    return workspace, inbox, repository


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграции 310 и 320 файловой памяти применены."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT to_regclass('app.memory_workspace_state') IS NOT NULL AS state, "
            "to_regclass('app.memory_workspace_revisions') IS NOT NULL AS revisions, "
            "to_regclass('app.memory_inbox') IS NOT NULL AS inbox, "
            "to_regclass('app.memory_curation_jobs') IS NOT NULL AS jobs, "
            "EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'app.memory_workspace_state'::regclass "
            "AND attname = 'last_curated_revision' AND NOT attisdropped) AS curator"
        )
        row = await cur.fetchone()
        return bool(row and row['state'] and row['revisions'] and row['inbox'] and row['jobs'] and row['curator'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    """Создать владельца данных (FK `user_id`)."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


async def _insert_run(
    pool: AsyncConnectionPool[Any],
    *,
    user_id: str,
    run_id: str,
    created_at: datetime,
) -> None:
    """Засеять completed-run с явным created_at (детерминированное окно куратора)."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, created_at) '
            "VALUES (%s, %s, %s, %s, 'agent', 'completed', %s)",
            (run_id, f'{run_id}-conv', f'{run_id}-thread', user_id, created_at),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    """Удалить пользователей и их tombstone/запуски только из namespace прогона."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.deleted_users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_concurrent_activation_has_one_winner_and_cleans_orphan_s3(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два независимых соединения активируют ревизии: побеждает один, orphan S3 удалён."""
    user = run_namespace.user('race')

    async def _scenario() -> tuple[list[Any], Any, list[Any], list[str], str] | None:
        first_pool = await pg_pool_factory(max_size=1)
        second_pool = await pg_pool_factory(max_size=1)
        try:
            if not await _migration_ready(first_pool):
                return None
            await _seed_user(first_pool, user)
            _register_cleanup(cleanup_registry, [user])
            content = _Content(barrier_size=2)
            first_repo = PostgresMemoryWorkspaceRepository(pool=first_pool)
            second_repo = PostgresMemoryWorkspaceRepository(pool=second_pool)
            policy = _policy()
            first = MemoryWorkspaceService(
                repository=first_repo,
                content=content,
                policy=policy,
                clock=lambda: _NOW,
            )
            second = MemoryWorkspaceService(
                repository=second_repo,
                content=content,
                policy=policy,
                clock=lambda: _NOW,
            )
            results = list(
                await asyncio.gather(
                    first.save_file(user_id=user, path='MEMORY.md', content='first', expected_revision=None),
                    second.save_file(user_id=user, path='MEMORY.md', content='second', expected_revision=None),
                    return_exceptions=True,
                )
            )
            state = await first_repo.get_state(user_id=user)
            revisions = await first_repo.list_revisions(user_id=user, limit=10)
            keys = sorted(content.objects)
            return results, state, revisions, keys, 'ok'
        finally:
            await first_pool.close()
            await second_pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 310_memory_workspace не применена')
    results, state, revisions, keys, _ = outcome

    errors = [item for item in results if isinstance(item, Exception)]
    successes = [item for item in results if not isinstance(item, Exception)]
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], VersionConflictError)
    assert state is not None
    assert len(revisions) == 1
    assert revisions[0].revision_id == state.active_revision
    assert keys == [memory_object_key(user, state.active_revision, 'MEMORY.md')]


def test_forget_all_epoch_blocks_stale_activation_and_preserves_skills_input(  # noqa: PLR0915 - единый сценарий Forget All
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Forget All очищает память/inbox, поднимает epoch и не даёт старой ревизии ожить."""
    user = run_namespace.user('epoch')

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            content = _Content()
            workspace, inbox, repository = _services(pool, content)
            saved = await workspace.save_file(user_id=user, path='MEMORY.md', content='core', expected_revision=None)
            await inbox.add_note(user_id=user, text='note')
            content.objects[f'users/{user}/skills/a/SKILL.md'] = 'skill'
            content.objects[f'{user_input_prefix(user)}doc-1'] = 'bytes'
            content.objects[f'users/{user}/staging/rev_99/MEMORY.md'] = 'staged'
            stale_revision_id = await repository.allocate_revision_id()
            await _insert_run(pool, user_id=user, run_id=f'{user}-run-old', created_at=_NOW - timedelta(hours=1))
            await _insert_run(pool, user_id=user, run_id=f'{user}-run-now', created_at=_NOW)
            await _insert_run(pool, user_id=user, run_id=f'{user}-run-new', created_at=_NOW + timedelta(seconds=1))

            forgotten = await workspace.forget_all(user_id=user)
            jobs = PostgresMemoryCurationJobRepository(pool=pool)
            eligible_runs = await jobs.list_completed_runs_after_watermark(user_id=user)
            stale_error: str | None = None
            try:
                await repository.activate_revision(
                    user_id=user,
                    revision_id=stale_revision_id,
                    parent_revision=None,
                    author='curator',
                    source_job_id=None,
                    manifest=build_manifest({'MEMORY.md': 'stale'}),
                    expected_revision=None,
                    expected_epoch=0,
                    event_type='revision.created',
                    event_metadata={},
                    now=_NOW,
                )
            except Exception as exc:  # noqa: BLE001 - проверяется тип отказа CAS
                stale_error = type(exc).__name__
            restore_error: str | None = None
            try:
                await workspace.restore_revision(user_id=user, revision=saved.revision or 1, expected_revision=None)
            except Exception as exc:  # noqa: BLE001 - проверяется NotFound после forget
                restore_error = type(exc).__name__
            state = await repository.get_state(user_id=user)
            revisions = await repository.list_revisions(user_id=user, limit=10)
            inbox_items = await repository.list_inbox_items(user_id=user, status=None, limit=10)
            keys = sorted(content.objects)
            return forgotten, stale_error, restore_error, state, revisions, inbox_items, keys, eligible_runs
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    forgotten, stale_error, restore_error, state, revisions, inbox_items, keys, eligible_runs = outcome

    assert forgotten.memory_epoch == 1
    assert forgotten.revisions_removed == 1
    assert forgotten.inbox_removed == 1
    assert forgotten.content_cleaned is True
    assert stale_error == 'MemoryEpochChangedError'
    assert restore_error == 'NotFoundError'
    assert state.memory_epoch == 1
    assert state.active_revision is None
    assert state.last_curated_at == _NOW
    assert state.last_curated_run_created_at == _NOW
    assert state.last_curated_run_id == ''
    assert eligible_runs == [f'{user}-run-new']
    assert revisions == []
    assert inbox_items == []
    assert keys == sorted([f'users/{user}/skills/a/SKILL.md', f'{user_input_prefix(user)}doc-1'])


def test_inbox_operations_are_owner_scoped(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """A/B: чужой discard/mark_processed не меняет заметку владельца."""
    user_a = run_namespace.user('acl-a')
    user_b = run_namespace.user('acl-b')

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            content = _Content()
            _workspace, inbox, repository = _services(pool, content)
            note_a = await inbox.add_note(user_id=user_a, text='note-a')
            note_b = await inbox.add_note(user_id=user_b, text='note-b')
            b_list = await inbox.list_items(user_id=user_b)
            foreign_discard_error: str | None = None
            try:
                await inbox.discard(user_id=user_b, inbox_id=note_a.inbox_id)
            except Exception as exc:  # noqa: BLE001 - проверяется тип ACL-отказа
                foreign_discard_error = type(exc).__name__
            foreign_processed = await inbox.mark_processed(user_id=user_b, ids=[note_a.inbox_id], job_id=None)
            stored_after_foreign = await repository.get_inbox_item(user_id=user_a, inbox_id=note_a.inbox_id)
            processed_a = await inbox.mark_processed(user_id=user_a, ids=[note_a.inbox_id], job_id=None)
            processed_item = await repository.get_inbox_item(user_id=user_a, inbox_id=note_a.inbox_id)
            discarded_b = await inbox.discard(user_id=user_b, inbox_id=note_b.inbox_id)
            keys = sorted(content.objects)
            return (
                b_list,
                foreign_discard_error,
                foreign_processed,
                stored_after_foreign,
                processed_a,
                processed_item,
                discarded_b,
                keys,
                note_a.inbox_id,
                note_b.inbox_id,
                note_a.object_key,
                note_b.object_key,
            )
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    (
        b_list,
        foreign_discard_error,
        foreign_processed,
        stored_after_foreign,
        processed_a,
        processed_item,
        discarded_b,
        keys,
        note_a_id,
        note_b_id,
        note_a_key,
        note_b_key,
    ) = outcome

    assert [item.inbox_id for item in b_list] == [note_b_id]
    assert foreign_discard_error == 'NotFoundError'
    assert foreign_processed == 0
    assert stored_after_foreign is not None
    assert stored_after_foreign.status == 'pending'
    assert processed_a == 1
    assert processed_item is not None
    assert processed_item.status == 'processed'
    assert discarded_b.status == 'discarded'
    assert sorted(keys) == [note_a_key]
    assert note_b_key not in keys
    assert note_a_id != note_b_id


def test_inbox_pending_count_is_owner_scoped(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Счётчик pending считает только владельца и не зависит от статусов processed/discarded."""
    user_a = run_namespace.user('count-a')
    user_b = run_namespace.user('count-b')

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            content = _Content()
            _workspace, inbox, repository = _services(pool, content)
            first_a = await inbox.add_note(user_id=user_a, text='a-one')
            second_a = await inbox.add_note(user_id=user_a, text='a-two')
            await inbox.add_note(user_id=user_b, text='b-one')
            await inbox.mark_processed(user_id=user_a, ids=[first_a.inbox_id], job_id=None)
            await inbox.discard(user_id=user_a, inbox_id=second_a.inbox_id)
            count_a = await repository.count_pending_for_user(user_id=user_a)
            count_b = await repository.count_pending_for_user(user_id=user_b)
            count_other = await repository.count_pending_for_user(user_id=f'{user_a}-missing')
            service_count_b = await inbox.count_pending(user_id=user_b)
            return count_a, count_b, count_other, service_count_b
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    count_a, count_b, count_other, service_count_b = outcome

    assert count_a == 0
    assert count_b == 1
    assert count_other == 0
    assert service_count_b == 1


def test_run_selection_includes_user_without_state_and_respects_pause(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Выборка run'ов работает без строки state; update_paused её останавливает."""
    user = run_namespace.user('selection')
    run_id = f'{user}-run'

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            await _insert_run(pool, user_id=user, run_id=run_id, created_at=_NOW - timedelta(minutes=1))
            jobs = PostgresMemoryCurationJobRepository(pool=pool)
            without_state = await jobs.list_completed_runs_after_watermark(user_id=user)
            workspace, _inbox, _repository = _services(pool, _Content())
            await workspace.set_controls(user_id=user, update_paused=True)
            paused = await jobs.list_completed_runs_after_watermark(user_id=user)
            await workspace.set_controls(user_id=user, update_paused=False)
            resumed = await jobs.list_completed_runs_after_watermark(user_id=user)
            return without_state, paused, resumed
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    without_state, paused, resumed = outcome

    assert without_state == [run_id]
    assert paused == []
    assert resumed == [run_id]


def test_curation_job_claim_lease_cas_and_update_pause(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Очередь куратора: одна активная задача, claim/lease/CAS и пауза обновления."""
    user = run_namespace.user('curator')

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            workspace, _inbox, _repository = _services(pool, _Content())
            jobs = PostgresMemoryCurationJobRepository(pool=pool)
            await workspace.set_controls(user_id=user, update_paused=True)
            first = await jobs.enqueue(
                user_id=user,
                trigger='schedule',
                expected_epoch=0,
                base_revision=None,
                now=_NOW,
            )
            duplicate = await jobs.enqueue(
                user_id=user,
                trigger='manual',
                expected_epoch=0,
                base_revision=None,
                now=_NOW,
            )
            paused_claim = await jobs.claim_next(now=_NOW, lease_seconds=1800)
            await workspace.set_controls(user_id=user, update_paused=False)
            claimed = await jobs.claim_next(now=_NOW, lease_seconds=1800)
            wrong_renew = await jobs.renew_lease(
                job_id=first.job_id,
                attempts=0,
                now=_NOW + timedelta(seconds=10),
                lease_seconds=60,
            )
            renewed = await jobs.renew_lease(
                job_id=first.job_id,
                attempts=1,
                now=_NOW + timedelta(seconds=10),
                lease_seconds=60,
            )
            wrong_finish = await jobs.finish_job(
                job_id=first.job_id,
                attempts=0,
                status='completed',
                now=_NOW + timedelta(seconds=20),
            )
            finished = await jobs.finish_job(
                job_id=first.job_id,
                attempts=1,
                status='completed',
                now=_NOW + timedelta(seconds=20),
            )
            final = await jobs.get_job(job_id=first.job_id)
            return first, duplicate, paused_claim, claimed, wrong_renew, renewed, wrong_finish, finished, final
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    first, duplicate, paused_claim, claimed, wrong_renew, renewed, wrong_finish, finished, final = outcome

    assert duplicate.job_id == first.job_id
    assert first.status == 'pending'
    assert paused_claim is None
    assert claimed is not None
    assert claimed.status == 'running'
    assert claimed.attempts == 1
    assert claimed.lease_until is not None
    assert wrong_renew is False
    assert renewed is True
    assert wrong_finish is False
    assert finished is True
    assert final is not None
    assert final.status == 'completed'
    assert final.finished_at is not None
    assert final.lease_until is None


def test_account_deletion_removes_workspace_a_and_keeps_b(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Удаление аккаунта A очищает новые таблицы и S3-префикс A, данные B целы."""
    user_a = run_namespace.user('account-a')
    user_b = run_namespace.user('account-b')

    async def _scenario() -> tuple[Any, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return ()
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            content = _Content()
            workspace, inbox, repository = _services(pool, content)
            await workspace.save_file(user_id=user_a, path='MEMORY.md', content='a', expected_revision=None)
            await workspace.save_file(user_id=user_b, path='MEMORY.md', content='b', expected_revision=None)
            await inbox.add_note(user_id=user_a, text='note-a')
            await inbox.add_note(user_id=user_b, text='note-b')
            objects = _Objects()
            ledger = _Ledger()
            use_case = DeleteAccountUseCase(
                account_data=PostgresAccountData(pool=pool),
                ledger=ledger,
                objects=objects,
            )
            await use_case.execute(user_id=user_a, actor_user_id=user_a)
            state_a = await repository.get_state(user_id=user_a)
            revisions_a = await repository.list_revisions(user_id=user_a, limit=10)
            inbox_a = await repository.list_inbox_items(user_id=user_a, status=None, limit=10)
            state_b = await repository.get_state(user_id=user_b)
            revisions_b = await repository.list_revisions(user_id=user_b, limit=10)
            inbox_b = await repository.list_inbox_items(user_id=user_b, status=None, limit=10)
            # Очередь куратора должна существовать и очищаться каскадом/явно.
            jobs = PostgresMemoryCurationJobRepository(pool=pool)
            await jobs.enqueue(user_id=user_b, trigger='manual', expected_epoch=0, base_revision=1, now=_NOW)
            active_b = await jobs.get_active_for_user(user_id=user_b)
            return (
                state_a,
                revisions_a,
                inbox_a,
                state_b,
                revisions_b,
                inbox_b,
                active_b,
                objects.prefixes,
                ledger.appended,
            )
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if not outcome:
        pytest.skip('миграция 310_memory_workspace не применена')
    state_a, revisions_a, inbox_a, state_b, revisions_b, inbox_b, active_b, prefixes, appended = outcome

    assert state_a is None
    assert revisions_a == []
    assert inbox_a == []
    assert state_b is not None
    assert state_b.active_revision is not None
    assert len(revisions_b) == 1
    assert len(inbox_b) == 1
    assert active_b is not None
    assert prefixes == [f'users/{user_a}/', f'documents/{user_a}/']
    assert appended == [user_a]
