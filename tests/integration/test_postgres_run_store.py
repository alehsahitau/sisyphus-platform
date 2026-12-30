"""Интеграционные тесты PostgreSQL-адаптера durable run core.

Работают через общие fixtures `tests/integration/conftest.py`: явный DSN
тестовой БД, namespace прогона и cleanup-registry. Без `SISYPHUS_TEST_DATABASE_URL`
тесты пропускаются, а в контуре `--require-db` тот же skip становится ошибкой.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from psycopg import AsyncConnection

from src.application.conversations.dto import ConversationRecord, FinalReply, MessageRecord
from src.application.errors import FinalReplyWriteError, InvalidCommandError, NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunLease, RunRecord
from src.application.runs.worker import RunWorker
from src.application.secrets.dto import RunSecretRef
from src.application.tasks import NullOutcomeSink, RunTaskHandler, RunTaskQueue, TaskLoop
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить объекты namespace после теста (сообщения уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.conversations WHERE conversation_id LIKE %s', (ns.like,))
                await cur.execute(
                    'DELETE FROM app.runs WHERE run_id LIKE %s OR user_id LIKE %s',
                    (ns.like, ns.like),
                )
        finally:
            await connection.close()

    registry.register(_cleanup)


class _PostgresFixture:
    """Пул, адаптеры и координатор для одного теста."""

    def __init__(self, pool: AsyncConnectionPool[Any], coordinator: RunCoordinator) -> None:
        self.pool = pool
        self.coordinator = coordinator
        self.events = PostgresRunEventStore(pool=pool)


async def _open(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    *,
    clock: Callable[[], datetime] | None = None,
) -> _PostgresFixture:
    """Поднять пул и собрать адаптеры поверх схемы `app`."""
    pool = await pg_pool_factory(max_size=2)
    runs = PostgresRunRepository(pool=pool)
    events = PostgresRunEventStore(pool=pool)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=clock or (lambda: _NOW),
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return _PostgresFixture(pool, coordinator)


def test_accept_get_and_idempotency_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Запуск сохраняется, читается и не дублируется при повторе команды."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, str, int]:
        fixture = await _open(pg_pool_factory)
        try:
            first = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                idempotency_key=f'{prefix}key',
                run_id=f'{prefix}1',
            )
            second = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                idempotency_key=f'{prefix}key',
                run_id=f'{prefix}2',
            )
            stored = await fixture.coordinator.get(first.run_id)
            assert stored is not None
            return first.run_id, second.run_id, stored.attempt
        finally:
            await fixture.pool.close()

    first_id, second_id, attempt = selector_run(_scenario())

    assert first_id == second_id
    assert attempt == 0


def test_claim_lease_and_heartbeat_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """`UPDATE ... RETURNING` даёт эксклюзивный claim, а heartbeat продлевает lease."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, bool, bool, str | None]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}3',
            )
            claimed = await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            second = await fixture.coordinator.claim(run.run_id, worker_id='worker-b')
            heartbeat_owner = await fixture.coordinator.heartbeat(run.run_id, worker_id='worker-a')
            heartbeat_other = await fixture.coordinator.heartbeat(run.run_id, worker_id='worker-b')
            return (
                claimed is not None,
                second is None,
                heartbeat_owner,
                heartbeat_other,
                claimed.leased_by if claimed else None,
            )
        finally:
            await fixture.pool.close()

    claimed, second_none, heartbeat_owner, heartbeat_other, leased_by = selector_run(_scenario())

    assert claimed is True
    assert second_none is True
    assert heartbeat_owner is True
    assert heartbeat_other is False
    assert leased_by == 'worker-a'


def test_events_append_list_and_dedup_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Журнал идемпотентен по `event_id`, отдаёт страницу и обновляет `last_seq`."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[list[str], int, int | None]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}4',
            )
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            final = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_FINAL, {'text': 'Готово'}))
            terminal = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            await fixture.coordinator.record([final, terminal])
            # Повторная вставка тех же событий не создаёт дубликатов.
            await fixture.coordinator.record([final, terminal])
            stored = await fixture.coordinator.events_after(run.run_id)
            stored_run = await fixture.coordinator.get(run.run_id)
            assert stored_run is not None
            return [item.kind.value for item in stored], len(stored), stored_run.last_seq
        finally:
            await fixture.pool.close()

    kinds, total, last_seq = selector_run(_scenario())

    assert kinds == [EventKind.MESSAGE_FINAL.value, EventKind.RUN_TERMINAL.value]
    assert total == 2
    assert last_seq == 1


def test_reconcile_stale_and_terminal_transition_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """`reconcile_stale` прерывает просроченный run, а терминальный переход фиксирует ошибку."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, str | None, str | None]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}5',
            )
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            await fixture.coordinator.finish(
                run.run_id,
                status=RunStatus.FAILED,
                worker_id='worker-a',
                error={'code': 'provider_unavailable', 'message': 'Провайдер недоступен'},
            )
            restored = await fixture.coordinator.reconcile_stale()
            stored = await fixture.coordinator.get(run.run_id)
            assert stored is not None
            return restored, stored.status.value, stored.error_code
        finally:
            await fixture.pool.close()

    restored, status, error_code = selector_run(_scenario())

    assert restored == 0
    assert status == RunStatus.FAILED.value
    assert error_code == 'provider_unavailable'


def test_terminal_transition_idempotency_checks_attempt_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор терминального перехода идемпотентен только для той же попытки."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, bool]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}transition',
            )
            claimed = await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            assert claimed is not None
            repository = PostgresRunRepository(pool=fixture.pool)
            first = await repository.transition(
                run_id=run.run_id,
                status=RunStatus.CANCELLED,
                now=_NOW,
                worker_id='worker-a',
                attempt=claimed.attempt,
            )
            same_attempt = await repository.transition(
                run_id=run.run_id,
                status=RunStatus.CANCELLED,
                now=_NOW,
                worker_id='worker-a',
                attempt=claimed.attempt,
            )
            stale_attempt = await repository.transition(
                run_id=run.run_id,
                status=RunStatus.CANCELLED,
                now=_NOW,
                worker_id='worker-a',
                attempt=claimed.attempt + 1,
            )
            return first is not None, same_attempt is not None, stale_attempt is None
        finally:
            await fixture.pool.close()

    first_ok, repeat_ok, stale_rejected = selector_run(_scenario())

    assert first_ok is True
    assert repeat_ok is True
    assert stale_rejected is True


def test_reconcile_stale_requeues_checkpoint_resume_once_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """PostgreSQL: первый обрыв → accepted с маркером, после лимита → interrupted."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    now = [_NOW]

    async def _scenario() -> tuple[str, bool, str]:
        fixture = await _open(pg_pool_factory, clock=lambda: now[0])
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}retry',
            )
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            now[0] = _NOW + timedelta(seconds=31)
            assert await fixture.coordinator.reconcile_stale() == 1
            requeued = await fixture.coordinator.get(run.run_id)
            assert requeued is not None
            payload = dict(requeued.resume_payload or {})
            await fixture.coordinator.claim(run.run_id, worker_id='worker-b')
            now[0] = _NOW + timedelta(seconds=62)
            assert await fixture.coordinator.reconcile_stale() == 1
            interrupted = await fixture.coordinator.get(run.run_id)
            assert interrupted is not None
            return requeued.status.value, bool(payload.get('checkpoint_resume')), interrupted.status.value
        finally:
            await fixture.pool.close()

    status, marker, final_status = selector_run(_scenario())

    assert status == RunStatus.ACCEPTED.value
    assert marker is True
    assert final_status == RunStatus.INTERRUPTED.value


def test_reconcile_stale_requeue_preserves_secret_refs_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """PostgreSQL: requeue в checkpoint-resume сохраняет `secret_refs` и вход; `interrupted` их удаляет."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    now = [_NOW]
    secret_ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.LLM_PROVIDER, binding_key='provider.openai')  # noqa: S106

    async def _scenario() -> tuple[
        str | None,
        tuple[RunSecretRef, ...],
        str | None,
        tuple[RunSecretRef, ...],
    ]:
        fixture = await _open(pg_pool_factory, clock=lambda: now[0])
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv-refs',
                thread_id=f'{prefix}conv-refs',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}retry-refs',
            )
            await fixture.coordinator.save_input(
                run_id=run.run_id,
                prompt='Разбери задачу',
                secret_refs=(secret_ref,),
            )
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            now[0] = _NOW + timedelta(seconds=31)
            assert await fixture.coordinator.reconcile_stale() == 1
            requeued_prompt = await fixture.coordinator.input_for(run.run_id)
            requeued_secrets = await fixture.coordinator.secret_refs_for(run.run_id)

            await fixture.coordinator.claim(run.run_id, worker_id='worker-b')
            now[0] = _NOW + timedelta(seconds=62)
            assert await fixture.coordinator.reconcile_stale() == 1
            interrupted_prompt = await fixture.coordinator.input_for(run.run_id)
            interrupted_secrets = await fixture.coordinator.secret_refs_for(run.run_id)
            return (
                requeued_prompt,
                requeued_secrets,
                interrupted_prompt,
                interrupted_secrets,
            )
        finally:
            await fixture.pool.close()

    (
        requeued_prompt,
        requeued_secrets,
        interrupted_prompt,
        interrupted_secrets,
    ) = selector_run(_scenario())

    assert requeued_prompt == 'Разбери задачу'
    assert requeued_secrets == (secret_ref,)
    assert interrupted_prompt is None
    assert interrupted_secrets == ()


def test_container_binds_postgres_run_store_when_database_available(
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
    pg_container_factory: Any,
) -> None:
    """Новый PG-путь собирает durable run core на PostgreSQL-адаптерах."""
    ns = run_namespace
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, bool]:
        container = await pg_container_factory()
        handle = await container.ensure_runtime_ready(check_llm_provider=False)
        try:
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                handle.is_postgres,
                isinstance(container.run_repository, PostgresRunRepository),
                isinstance(container.run_events, PostgresRunEventStore),
            )
        finally:
            await container.aclose()

    is_postgres, repo_is_postgres, events_is_postgres = selector_run(_scenario())

    assert is_postgres is True
    assert repo_is_postgres is True
    assert events_is_postgres is True


def test_ensure_runtime_ready_reconciles_stale_postgres_runs(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
    pg_container_factory: Any,
) -> None:
    """Старт рантайма возвращает «зависший» запуск в очередь на checkpoint-resume."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    run_id = f'{prefix}stale'

    async def _seed_stale_run() -> None:
        pool = await pg_pool_factory(max_size=1)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO app.runs (
                        run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, lease_expires_at
                    )
                    VALUES (%s, %s, %s, %s, 'agent', 'running', 'dead-worker', NOW() - INTERVAL '1 hour')
                    """,
                    (run_id, f'{prefix}conv', f'{prefix}conv', f'{prefix}user'),
                )
        finally:
            await pool.close()

    async def _scenario() -> tuple[str, bool]:
        container = await pg_container_factory()
        try:
            await container.ensure_runtime_ready(check_llm_provider=False)
            restored = await container.run_coordinator.get(run_id)
            assert restored is not None
            return restored.status.value, bool((restored.resume_payload or {}).get('checkpoint_resume'))  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await container.aclose()

    selector_run(_seed_stale_run())
    status, checkpoint_resume = selector_run(_scenario())

    assert status == RunStatus.ACCEPTED.value
    assert checkpoint_resume is True


def test_run_input_requeue_and_resume_payload_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Вход, claimable-фильтр и resume-payload работают на живой схеме `app`."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, str | None, str | None, bool]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}6',
            )
            # Без входа запуск не claimable: UI ещё не сохранил ход.
            before_input = run.run_id in await fixture.coordinator.claimable()
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='Разбери задачу')
            after_input = run.run_id in await fixture.coordinator.claimable()

            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            await fixture.coordinator.finish(
                run.run_id,
                status=RunStatus.AWAITING_DECISION,
                worker_id='worker-a',
            )
            requeued = await fixture.coordinator.requeue(run.run_id, decisions=[{'type': 'approve'}])
            assert requeued.resume_payload == {'decisions': [{'type': 'approve'}]}
            claimed = await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            assert claimed is not None
            payload_after_claim = claimed.resume_payload
            stored_input = await fixture.coordinator.input_for(run.run_id)

            await fixture.coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
            await fixture.coordinator.drop_input(run.run_id)
            finished = await fixture.coordinator.get(run.run_id)
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                before_input,
                after_input,
                payload_after_claim['decisions'][0]['type'] if payload_after_claim else None,
                stored_input,
                finished is not None and finished.resume_payload is None,
            )
        finally:
            await fixture.pool.close()

    before_input, after_input, decision, stored_input, payload_after_finish = selector_run(_scenario())

    assert before_input is False
    assert after_input is True
    assert decision == 'approve'
    assert stored_input == 'Разбери задачу'
    assert payload_after_finish is True


def test_one_active_run_per_conversation_and_cancel_flag_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Q1 держится уникальным индексом; cancel-флаг переживает запись/чтение."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    from src.application.errors import BusyError  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    conversation = f'{prefix}conv'

    async def _scenario() -> tuple[bool, bool, str | None]:
        fixture = await _open(pg_pool_factory)
        try:
            first = await fixture.coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=f'{prefix}user',
                agent_id='agent',
                idempotency_key='q1-first',
                run_id=f'{prefix}q1-1',
            )
            busy = False
            try:
                await fixture.coordinator.accept(
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=f'{prefix}user',
                    agent_id='agent',
                    idempotency_key='q1-second',
                    run_id=f'{prefix}q1-2',
                )
            except BusyError:
                busy = True

            await fixture.coordinator.finish(first.run_id, status=RunStatus.COMPLETED)
            second = await fixture.coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=f'{prefix}user',
                agent_id='agent',
                idempotency_key='q1-second',
                run_id=f'{prefix}q1-3',
            )
            await fixture.coordinator.request_cancel(second.run_id)
            requested = await fixture.coordinator.is_cancel_requested(second.run_id)
            stored = await fixture.coordinator.get(second.run_id)
            return (
                busy,
                requested,
                stored.cancel_requested_at.isoformat() if stored and stored.cancel_requested_at else None,
            )
        finally:
            await fixture.pool.close()

    busy, requested, requested_at = selector_run(_scenario())

    assert busy is True
    assert requested is True
    assert requested_at is not None


def test_finalize_commits_event_status_and_input_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Атомарный финал пишет событие, статус и удаляет вход одной транзакцией."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, int, str | None, list[str]]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}fin-1',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='секрет')
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            updated = await fixture.coordinator.finalize(
                run.run_id,
                status=RunStatus.COMPLETED,
                event=event,
                worker_id='worker-a',
            )
            stored = await fixture.coordinator.get(run.run_id)
            journal = await fixture.coordinator.events_after(run.run_id)
            return (
                updated.status.value,
                stored.last_seq if stored is not None else -1,
                await fixture.coordinator.input_for(run.run_id),
                [item.kind.value for item in journal],
            )
        finally:
            await fixture.pool.close()

    status, last_seq, stored_input, kinds = selector_run(_scenario())

    assert status == RunStatus.COMPLETED.value
    assert last_seq == 0
    assert stored_input is None
    assert kinds == [EventKind.RUN_TERMINAL.value]


def test_finalize_awaiting_decision_keeps_input_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """HITL-пауза фиксирует статус/событие, но не удаляет вход для resume."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, str | None, str]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}await',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='Разбери задачу')
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value})
            )
            updated = await fixture.coordinator.finalize(
                run.run_id,
                status=RunStatus.AWAITING_DECISION,
                event=event,
                worker_id='worker-a',
            )
            journal = await fixture.coordinator.events_after(run.run_id)
            return updated.status.value, await fixture.coordinator.input_for(run.run_id), journal[-1].kind.value
        finally:
            await fixture.pool.close()

    status, stored_input, last_kind = selector_run(_scenario())

    assert status == RunStatus.AWAITING_DECISION.value
    assert stored_input == 'Разбери задачу'
    assert last_kind == EventKind.RUN_TERMINAL.value


def test_finalize_rejects_foreign_event_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Событие другого run’а не пишется в этот журнал и не меняет статус."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, str | None, list[str]]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}foreign',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='ход')
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            factory = EventFactory(run_id='other-run', conversation_id=f'{prefix}conv')
            foreign = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            with pytest.raises(InvalidCommandError):
                await fixture.coordinator.finalize(
                    run.run_id,
                    status=RunStatus.COMPLETED,
                    event=foreign,
                    worker_id='worker-a',
                )
            stored = await fixture.coordinator.get(run.run_id)
            journal = await fixture.coordinator.events_after(run.run_id)
            return (
                stored.status.value if stored is not None else 'missing',
                await fixture.coordinator.input_for(run.run_id),
                [item.kind.value for item in journal],
            )
        finally:
            await fixture.pool.close()

    status, stored_input, kinds = selector_run(_scenario())

    assert status == RunStatus.RUNNING.value
    assert stored_input == 'ход'
    assert kinds == []


def test_finalize_deletes_transient_deltas_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Терминальная транзакция удаляет message.delta и оставляет run.terminal."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> list[str]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}fin-delta',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='секрет')
            claimed = await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            assert claimed is not None
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            delta = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'токен'}))
            await fixture.events.append(
                [delta],
                lease=RunLease(run_id=run.run_id, worker_id='worker-a', attempt=claimed.attempt),
            )
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            await fixture.coordinator.finalize(
                run.run_id,
                status=RunStatus.COMPLETED,
                event=event,
                worker_id='worker-a',
            )
            journal = await fixture.coordinator.events_after(run.run_id)
            return [item.kind.value for item in journal]
        finally:
            await fixture.pool.close()

    assert selector_run(_scenario()) == [EventKind.RUN_TERMINAL.value]


def test_finalize_writes_terminal_and_final_reply_atomically(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Terminal run и assistant message фиксируются одной транзакцией."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> None:
        fixture = await _open(pg_pool_factory)
        run_id = f'{prefix}atomic'
        conversation_id = f'{prefix}atomic-conv'
        try:
            record = await fixture.coordinator.accept(
                conversation_id=conversation_id,
                thread_id=conversation_id,
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=run_id,
            )
            assert await fixture.coordinator.claim(run_id, worker_id='worker-atomic') is not None
            factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
            now = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
            updated = await fixture.coordinator.finalize(
                run_id,
                status=RunStatus.COMPLETED,
                event=RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                ),
                worker_id='worker-atomic',
                final_reply=FinalReply(
                    conversation=ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=f'{prefix}user',
                        thread_id=conversation_id,
                        agent_id='agent',
                        created_at=now,
                        updated_at=now,
                    ),
                    message=MessageRecord(
                        conversation_id=conversation_id,
                        message_id=f'{run_id}:assistant',
                        run_id=run_id,
                        role='assistant',
                        content='атомарный ответ',
                        created_at=now,
                    ),
                ),
            )

            assert updated.status is RunStatus.COMPLETED
            history = PostgresConversationRepository(pool=fixture.pool)
            messages = await history.list_messages(conversation_id, limit=10)
            assert [(item.role, item.content) for item in messages] == [('assistant', 'атомарный ответ')]
            assert record.run_id == run_id
        finally:
            await fixture.pool.close()

    selector_run(_scenario())


def test_finalize_rolls_back_when_history_write_fails(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой истории откатывает terminal run: completed без ответа не появляется."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, list[str], list[str]]:
        fixture = await _open(pg_pool_factory)
        run_id = f'{prefix}history-fail'
        conversation_id = f'{run_id}-conv'
        try:
            await fixture.coordinator.accept(
                conversation_id=conversation_id,
                thread_id=conversation_id,
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=run_id,
            )
            assert await fixture.coordinator.claim(run_id, worker_id='worker-history') is not None

            async def _fail_append(*_: Any, **__: Any) -> None:
                raise RuntimeError('history unavailable')

            monkeypatch.setattr(PostgresConversationRepository, 'append', _fail_append)
            factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
            delta = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_DELTA, {'text': 'токен'}))
            await fixture.events.append(
                [delta],
                lease=RunLease(run_id=run_id, worker_id='worker-history', attempt=1),
            )
            now = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
            with pytest.raises(FinalReplyWriteError):
                await fixture.coordinator.finalize(
                    run_id,
                    status=RunStatus.COMPLETED,
                    event=RunEventRecord.from_envelope(
                        factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                    ),
                    worker_id='worker-history',
                    final_reply=FinalReply(
                        conversation=ConversationRecord(
                            conversation_id=conversation_id,
                            user_id=f'{prefix}user',
                            thread_id=conversation_id,
                            agent_id='agent',
                            created_at=now,
                            updated_at=now,
                        ),
                        message=MessageRecord(
                            conversation_id=conversation_id,
                            message_id=f'{run_id}:assistant',
                            run_id=run_id,
                            role='assistant',
                            content='ответ',
                            created_at=now,
                        ),
                    ),
                )

            stored = await fixture.coordinator.get(run_id)
            journal = await fixture.coordinator.events_after(run_id)
            history = PostgresConversationRepository(pool=fixture.pool)
            messages = await history.list_messages(conversation_id, limit=10)
            return (
                stored.status.value if stored is not None else 'missing',
                [item.kind.value for item in journal],
                [item.content for item in messages],
            )
        finally:
            await fixture.pool.close()

    status, kinds, messages = selector_run(_scenario())

    assert status == RunStatus.RUNNING.value
    assert EventKind.RUN_TERMINAL.value not in kinds
    assert EventKind.MESSAGE_DELTA.value in kinds
    assert messages == []


def test_finalize_shifts_terminal_seq_on_conflict(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Terminal event не падает на занятом seq: он получает следующий номер."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[list[int], int]:
        fixture = await _open(pg_pool_factory)
        run_id = f'{prefix}seq-conflict'
        try:
            record = await fixture.coordinator.accept(
                conversation_id=f'{run_id}-conv',
                thread_id=f'{run_id}-conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=run_id,
            )
            assert await fixture.coordinator.claim(run_id, worker_id='worker-seq') is not None
            base = RunEventRecord(
                run_id=run_id,
                seq=0,
                event_id=f'{prefix}seq-base',
                kind=EventKind.RUN_ACCEPTED,
                payload={'status': RunStatus.ACCEPTED.value},
            )
            assert await fixture.events.append([base]) == 0
            terminal = RunEventRecord(
                run_id=run_id,
                seq=0,
                event_id=f'{prefix}seq-terminal',
                kind=EventKind.RUN_TERMINAL,
                payload={'status': RunStatus.COMPLETED.value},
            )
            await fixture.coordinator.finalize(
                run_id,
                status=RunStatus.COMPLETED,
                event=terminal,
                worker_id='worker-seq',
            )
            stored = await fixture.coordinator.get(record.run_id)
            events = await fixture.events.list_after(run_id=run_id)
            return [item.seq for item in events], stored.last_seq if stored is not None else -1
        finally:
            await fixture.pool.close()

    seqs, last_seq = selector_run(_scenario())

    assert seqs == [0, 1]
    assert last_seq == 1


def test_finalize_with_foreign_lease_writes_nothing_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Чужой lease откатывает финал целиком: ни события, ни статуса, ни удаления входа."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, str | None, list[str]]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}fin-2',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='секрет')
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            with pytest.raises(NotFoundError):
                await fixture.coordinator.finalize(
                    run.run_id,
                    status=RunStatus.COMPLETED,
                    event=event,
                    worker_id='worker-b',
                )
            stored = await fixture.coordinator.get(run.run_id)
            journal = await fixture.coordinator.events_after(run.run_id)
            return (
                stored.status.value if stored is not None else 'missing',
                await fixture.coordinator.input_for(run.run_id),
                [item.kind.value for item in journal],
            )
        finally:
            await fixture.pool.close()

    status, stored_input, kinds = selector_run(_scenario())

    assert status == RunStatus.RUNNING.value
    assert stored_input == 'секрет'
    assert kinds == []


def test_finalize_is_one_shot_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повторный финал не проходит: статус уже целевой, событие не дублируется."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}fin-3',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='секрет')
            await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            first = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            await fixture.coordinator.finalize(
                run.run_id,
                status=RunStatus.COMPLETED,
                event=first,
                worker_id='worker-a',
            )
            second_factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv', start_seq=1)
            second = RunEventRecord.from_envelope(
                second_factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            with pytest.raises(NotFoundError):
                await fixture.coordinator.finalize(
                    run.run_id,
                    status=RunStatus.COMPLETED,
                    event=second,
                    worker_id='worker-a',
                )
            journal = await fixture.coordinator.events_after(run.run_id)
            return len(journal), journal[-1].seq
        finally:
            await fixture.pool.close()

    count, last_seq = selector_run(_scenario())

    assert count == 1
    assert last_seq == 0


def test_list_for_user_orders_and_scopes_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """История workspace читает только запуски владельца от новых к старым."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> list[str]:
        fixture = await _open(pg_pool_factory)
        try:
            repository = PostgresRunRepository(pool=fixture.pool)
            base = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
            records = (
                RunRecord(
                    run_id=f'{prefix}list-old',
                    conversation_id=f'{prefix}conv-list-old',
                    thread_id=f'{prefix}conv-list-old',
                    user_id=f'{prefix}user',
                    agent_id='agent',
                    created_at=base,
                    updated_at=base,
                ),
                RunRecord(
                    run_id=f'{prefix}list-new',
                    conversation_id=f'{prefix}conv-list-new',
                    thread_id=f'{prefix}conv-list-new',
                    user_id=f'{prefix}user',
                    agent_id='agent',
                    created_at=base + timedelta(minutes=1),
                    updated_at=base + timedelta(minutes=1),
                ),
                RunRecord(
                    run_id=f'{prefix}list-foreign',
                    conversation_id=f'{prefix}conv-list-foreign',
                    thread_id=f'{prefix}conv-list-foreign',
                    user_id=f'{prefix}user-other',
                    agent_id='agent',
                    created_at=base + timedelta(minutes=2),
                    updated_at=base + timedelta(minutes=2),
                ),
            )
            for record in records:
                await repository.create(record)
            rows = await repository.list_for_user(user_id=f'{prefix}user', limit=10)
            return [row.run_id for row in rows]
        finally:
            await fixture.pool.close()

    run_ids = selector_run(_scenario())

    assert run_ids == [f'{prefix}list-new', f'{prefix}list-old']


def test_delete_stale_inputs_honours_limit(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Batch-очистка удаляет входы терминальных запусков с `limit` и не трогает незавершённые."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int, int, int]:
        fixture = await _open(pg_pool_factory)
        now = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
        try:
            runs = PostgresRunRepository(pool=fixture.pool)
            for index in range(3):
                run_id = f'{prefix}stale-term-{index}'
                await runs.create(
                    RunRecord(
                        run_id=run_id,
                        conversation_id=f'{prefix}stale-term-conv-{index}',
                        thread_id=f'{prefix}stale-term-thread-{index}',
                        user_id=f'{prefix}user',
                        agent_id='agent',
                        status=RunStatus.COMPLETED,
                        created_at=now - timedelta(hours=3),
                        updated_at=now - timedelta(hours=3),
                    )
                )
                await runs.save_input(
                    run_id=run_id,
                    prompt='старый терминальный ход',
                    now=now - timedelta(hours=3) + timedelta(minutes=index),
                )
            for status in (RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.AWAITING_DECISION):
                run_id = f'{prefix}stale-live-{status.value}'
                await runs.create(
                    RunRecord(
                        run_id=run_id,
                        conversation_id=f'{prefix}stale-live-conv-{status.value}',
                        thread_id=f'{prefix}stale-live-thread-{status.value}',
                        user_id=f'{prefix}user',
                        agent_id='agent',
                        status=status,
                        created_at=now - timedelta(hours=3),
                        updated_at=now - timedelta(hours=3),
                    )
                )
                await runs.save_input(
                    run_id=run_id,
                    prompt='активный ход',
                    now=now - timedelta(hours=3),
                )
            removed_first = await runs.delete_stale_inputs(cutoff=now - timedelta(hours=1), limit=2)
            async with fixture.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT count(*) AS n FROM app.run_inputs WHERE run_id LIKE %s',
                    (f'{prefix}stale-term-%',),
                )
                left_term = int((await cur.fetchone())['n'])
                await cur.execute(
                    'SELECT count(*) AS n FROM app.run_inputs WHERE run_id LIKE %s',
                    (f'{prefix}stale-live-%',),
                )
                left_live = int((await cur.fetchone())['n'])
            removed_second = await runs.delete_stale_inputs(cutoff=now - timedelta(hours=1), limit=10)
            return removed_first, left_term, removed_second, left_live
        finally:
            await fixture.pool.close()

    removed_first, left_term, removed_second, left_live = selector_run(_scenario())

    assert (removed_first, left_term, removed_second, left_live) == (2, 1, 1, 3)


def test_reconcile_deletes_inputs_only_inside_seven_day_window(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """reconcile убирает входы терминальных runs за 7 дней; более старые ждут purge."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    fresh_id = f'{prefix}reconcile-fresh'
    old_id = f'{prefix}reconcile-old'

    async def _scenario() -> tuple[bool, bool]:
        fixture = await _open(pg_pool_factory)
        now = datetime.now(tz=UTC)
        try:
            runs = PostgresRunRepository(pool=fixture.pool)
            for run_id, age in ((fresh_id, timedelta()), (old_id, timedelta(days=8))):
                finished_at = now - age
                await runs.create(
                    RunRecord(
                        run_id=run_id,
                        conversation_id=f'{run_id}-conv',
                        thread_id=f'{run_id}-thread',
                        user_id=f'{prefix}user',
                        agent_id='agent',
                        status=RunStatus.COMPLETED,
                        created_at=finished_at,
                        updated_at=finished_at,
                    )
                )
                await runs.save_input(run_id=run_id, prompt='старый ход', now=finished_at)
                async with fixture.pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute('UPDATE app.runs SET finished_at = %s WHERE run_id = %s', (finished_at, run_id))
                    await cur.execute(
                        'UPDATE app.run_inputs SET created_at = %s WHERE run_id = %s', (finished_at, run_id)
                    )
            await runs.reconcile_stale(now=now)
            async with fixture.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT run_id FROM app.run_inputs WHERE run_id = ANY(%s)',
                    ([fresh_id, old_id],),
                )
                remaining = {str(row['run_id']) for row in await cur.fetchall()}
            return fresh_id in remaining, old_id in remaining
        finally:
            await fixture.pool.close()

    fresh_kept, old_kept = selector_run(_scenario())

    assert fresh_kept is False
    assert old_kept is True


def test_stale_attempt_cannot_write_after_reclaim_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """После перехвата attempt старая попытка не пишет события и не финализирует run."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, bool, list[str], int | None, int | None]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}conv-stale',
                thread_id=f'{prefix}conv-stale',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}stale-1',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='ход')
            first = await fixture.coordinator.claim(run.run_id, worker_id='worker-a')
            assert first is not None

            repo = PostgresRunRepository(pool=fixture.pool)
            second = await repo.claim(
                run_id=run.run_id,
                worker_id='worker-b',
                lease_seconds=30.0,
                now=datetime.now(UTC) + timedelta(minutes=5),
            )
            assert second is not None
            assert second.attempt == first.attempt + 1

            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv-stale')
            stale = RunLease(run_id=run.run_id, worker_id='worker-a', attempt=first.attempt)
            accepted = await fixture.coordinator.record(
                RunEventRecord.from_envelope(factory.emit(EventKind.RUN_ACCEPTED, {'status': 'accepted'})),
                lease=stale,
            )
            alive = await fixture.coordinator.heartbeat(
                run.run_id,
                worker_id='worker-a',
                attempt=first.attempt,
            )
            now = datetime.now(UTC) + timedelta(minutes=5)
            await repo.touch_last_seq(run_id=run.run_id, seq=99, now=now, lease=stale)
            after_stale = await repo.get(run.run_id)
            valid = RunLease(run_id=run.run_id, worker_id='worker-b', attempt=second.attempt)
            await repo.touch_last_seq(run_id=run.run_id, seq=99, now=now, lease=valid)
            after_valid = await repo.get(run.run_id)
            with pytest.raises(NotFoundError):
                await fixture.coordinator.finalize(
                    run.run_id,
                    status=RunStatus.COMPLETED,
                    event=RunEventRecord.from_envelope(
                        factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                    ),
                    worker_id='worker-a',
                    attempt=first.attempt,
                )
            journal = await fixture.coordinator.events_after(run.run_id)
            return (
                accepted >= 0,
                alive,
                True,
                [item.kind.value for item in journal],
                after_stale.last_seq if after_stale is not None else None,
                after_valid.last_seq if after_valid is not None else None,
            )
        finally:
            await fixture.pool.close()

    written, alive, rejected, kinds, stale_seq, valid_seq = selector_run(_scenario())

    assert written is False
    assert alive is False
    assert rejected is True
    assert kinds == []
    assert stale_seq is not None
    assert stale_seq < 99
    assert valid_seq == 99


def test_claim_respects_per_user_active_limit_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Шестой запуск пользователя не захватывается, пока пять уже running."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, bool, bool, bool]:
        fixture = await _open(pg_pool_factory)
        try:
            run_ids: list[str] = []
            for index in range(6):
                conversation_id = f'{prefix}conv-limit-{index}'
                run = await fixture.coordinator.accept(
                    conversation_id=conversation_id,
                    thread_id=conversation_id,
                    user_id=f'{prefix}user-limit',
                    agent_id='agent',
                    run_id=f'{prefix}limit-{index}',
                )
                await fixture.coordinator.save_input(run_id=run.run_id, prompt='ход')
                run_ids.append(run.run_id)

            claimed = []
            for run_id in run_ids[:5]:
                record = await fixture.coordinator.claim(
                    run_id,
                    worker_id='worker-a',
                    max_active_per_user=5,
                )
                assert record is not None
                claimed.append(record)

            sixth = await fixture.coordinator.claim(
                run_ids[5],
                worker_id='worker-a',
                max_active_per_user=5,
            )
            candidates = await fixture.coordinator.claimable(limit=10, max_active_per_user=5)

            factory = EventFactory(run_id=run_ids[0], conversation_id=f'{prefix}conv-limit-0')
            await fixture.coordinator.finalize(
                run_ids[0],
                status=RunStatus.COMPLETED,
                event=RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                ),
                worker_id='worker-a',
                attempt=claimed[0].attempt,
            )
            after_release = await fixture.coordinator.claim(
                run_ids[5],
                worker_id='worker-a',
                max_active_per_user=5,
            )
            return len(claimed), sixth is None, run_ids[5] not in candidates, after_release is not None
        finally:
            await fixture.pool.close()

    claimed_count, sixth_blocked, absent_from_candidates, released = selector_run(_scenario())

    assert claimed_count == 5
    assert sixth_blocked is True
    assert absent_from_candidates is True
    assert released is True


def test_concurrent_claims_obey_per_user_limit_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два конкурентных claim одного пользователя не превышают лимит."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int, int]:
        fixture = await _open(pg_pool_factory)
        try:
            run_ids: list[str] = []
            for index in range(6):
                conversation_id = f'{prefix}conv-race-{index}'
                run = await fixture.coordinator.accept(
                    conversation_id=conversation_id,
                    thread_id=conversation_id,
                    user_id=f'{prefix}user-race',
                    agent_id='agent',
                    run_id=f'{prefix}race-{index}',
                )
                await fixture.coordinator.save_input(run_id=run.run_id, prompt='ход')
                run_ids.append(run.run_id)
            for run_id in run_ids[:4]:
                assert await fixture.coordinator.claim(run_id, worker_id='worker-a', max_active_per_user=5) is not None

            results = await asyncio.gather(
                fixture.coordinator.claim(run_ids[4], worker_id='worker-a', max_active_per_user=5),
                fixture.coordinator.claim(run_ids[5], worker_id='worker-a', max_active_per_user=5),
            )
            running = 0
            for run_id in run_ids:
                record = await fixture.coordinator.get(run_id)
                if record is not None and record.status is RunStatus.RUNNING:
                    running += 1
            return sum(1 for item in results if item is not None), running, 5
        finally:
            await fixture.pool.close()

    claimed, running, limit = selector_run(_scenario())

    assert claimed == 1
    assert running == limit


def test_two_run_workers_execute_each_run_once_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два run-worker'а делят очередь без двойного исполнения и потери запусков."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    class _Executor:
        def __init__(self) -> None:
            self.seen: list[str] = []

        async def stream(self, request: Any) -> Any:
            self.seen.append(str(request.run_id))
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    class _Resumer:
        async def resume(self, request: Any) -> Any:
            del request
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _scenario() -> tuple[list[str], list[str], list[int]]:
        fixture = await _open(pg_pool_factory)
        try:
            run_ids: list[str] = []
            for index in range(10):
                conversation_id = f'{prefix}multi-{index}'
                run = await fixture.coordinator.accept(
                    conversation_id=conversation_id,
                    thread_id=conversation_id,
                    user_id=f'{prefix}user-multi-{index}',
                    agent_id='agent',
                    run_id=f'{prefix}multi-{index}',
                )
                await fixture.coordinator.save_input(run_id=run.run_id, prompt='ход')
                run_ids.append(run.run_id)

            executor = _Executor()
            workers = [
                RunWorker(
                    runs=fixture.coordinator,
                    executor=executor,
                    resumer=_Resumer(),
                    worker_id=f'worker-{index}',
                    claim_batch=5,
                    max_concurrent_runs=5,
                )
                for index in range(2)
            ]
            for _ in range(20):
                await asyncio.gather(*(worker.tick() for worker in workers))
                records = [await fixture.coordinator.get(run_id) for run_id in run_ids]
                if all(record is not None and record.is_terminal for record in records):
                    break
            terminals = []
            for run_id in run_ids:
                events = await fixture.coordinator.events_after(run_id)
                terminals.append(sum(1 for event in events if event.kind is EventKind.RUN_TERMINAL))
            return executor.seen, run_ids, terminals
        finally:
            await fixture.pool.close()

    seen, run_ids, terminals = selector_run(_scenario())

    assert sorted(seen) == sorted(run_ids)
    assert len(seen) == len(set(seen))
    assert terminals == [1] * len(run_ids)


def test_append_shifts_conflicting_seq_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два автора с одним seq получают последовательные номера, а не ошибку PK."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> list[int]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id='it-seq-append',
                thread_id='it-seq-append',
                user_id=f'{prefix}user-seq',
                agent_id='agent',
                run_id=f'{prefix}seq-append',
            )
            factory = EventFactory(run_id=run.run_id, conversation_id='it-seq-append')
            first = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running'}))
            second = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running'}))
            second = RunEventRecord(
                run_id=second.run_id,
                seq=first.seq,
                event_id=second.event_id,
                kind=second.kind,
                payload=second.payload,
            )
            await fixture.events.append([first])
            await fixture.events.append([second])
            events = await fixture.events.list_after(run_id=run.run_id)
            return [item.seq for item in events]
        finally:
            await fixture.pool.close()

    seqs = selector_run(_scenario())

    assert seqs == [0, 1]


def test_task_loop_completes_run_on_postgres(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Generic task-loop проходит claim → RunWorker.process → атомарный финал на PG."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)

    class _Executor:
        async def stream(self, request: Any) -> Any:
            del request
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    class _Resumer:
        async def resume(self, request: Any) -> Any:
            del request
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def _scenario() -> tuple[str, int]:
        fixture = await _open(pg_pool_factory)
        try:
            run = await fixture.coordinator.accept(
                conversation_id=f'{prefix}task-conv',
                thread_id=f'{prefix}task-conv',
                user_id=f'{prefix}task-user',
                agent_id='agent',
                run_id=f'{prefix}task-run',
            )
            await fixture.coordinator.save_input(run_id=run.run_id, prompt='Разбери задачу')
            worker = RunWorker(
                runs=fixture.coordinator,
                executor=_Executor(),
                resumer=_Resumer(),
                worker_id='task-worker',
                max_concurrent_runs=1,
            )
            loop = TaskLoop(
                queue=RunTaskQueue(runs=fixture.coordinator, worker_id='task-worker'),
                handler=RunTaskHandler(runs=fixture.coordinator, worker=worker),
                outcome=NullOutcomeSink(),
                max_concurrent=1,
                poll_seconds=0.01,
            )
            claimed = await loop.tick()
            for _ in range(100):
                if loop.active_count == 0:
                    break
                await asyncio.sleep(0.02)
            stored = await fixture.coordinator.get(run.run_id)
            return stored.status.value if stored is not None else 'missing', claimed
        finally:
            await fixture.pool.close()

    status, claimed = selector_run(_scenario())

    assert claimed == 1
    assert status == RunStatus.COMPLETED.value


def test_concurrent_appends_share_seq_without_holes(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Двадцать параллельных `append` с одного `seq` дают 0..19 без дыр и дублей.

    Независимые соединения и барьер на старте: проверяется сериализация
    `FOR UPDATE` по строке запуска, а не обработка конфликта в одном потоке.
    """
    del test_dsn
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, ns)
    workers = 20

    async def _scenario() -> tuple[list[int], int, int]:
        pool = await pg_pool_factory(max_size=workers)
        events = PostgresRunEventStore(pool=pool)
        coordinator = RunCoordinator(
            runs=PostgresRunRepository(pool=pool),
            events=events,
            clock=lambda: _NOW,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            run = await coordinator.accept(
                conversation_id=f'{prefix}seq-concurrent',
                thread_id=f'{prefix}seq-concurrent',
                user_id=f'{prefix}user-seq-concurrent',
                agent_id='agent',
                run_id=f'{prefix}seq-concurrent',
            )
            barrier = asyncio.Barrier(workers)
            factory = EventFactory(run_id=run.run_id, conversation_id=run.conversation_id)

            async def _append() -> None:
                record = RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_STATUS, {'status': RunStatus.RUNNING.value})
                )
                # Все авторы заявляют один и тот же `seq`: номер им выдаёт хранилище.
                colliding = RunEventRecord(
                    run_id=record.run_id,
                    seq=0,
                    event_id=record.event_id,
                    kind=record.kind,
                    payload=record.payload,
                )
                await barrier.wait()
                await events.append([colliding])

            await asyncio.gather(*(_append() for _ in range(workers)))
            stored = await events.list_after(run_id=run.run_id, limit=workers + 10)
            return [item.seq for item in stored], await events.last_seq(run.run_id), len(stored)
        finally:
            await pool.close()

    seqs, last, stored_count = selector_run(_scenario())

    assert sorted(seqs) == list(range(workers))
    assert len(set(seqs)) == workers
    assert stored_count == workers
    assert last == workers - 1
