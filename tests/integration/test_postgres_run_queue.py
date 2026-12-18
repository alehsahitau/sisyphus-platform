"""PostgreSQL: очередь сообщений запуска и несколько ходов в одном run."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from psycopg import AsyncConnection

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import QueuedRunMessage, RunEventRecord, RunLease
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresRunFinalizer,
    PostgresRunMessageQueue,
    PostgresRunRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_T0 = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски и разговор namespace после теста."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.runs WHERE run_id LIKE %s OR user_id = %s', (ns.like, ns.user('a')))
                await cur.execute(
                    'DELETE FROM app.conversations WHERE conversation_id = %s',
                    (ns.conversation('queue'),),
                )
        finally:
            await connection.close()

    registry.register(_cleanup)


def _conversation(ns: Any) -> ConversationRecord:
    conversation_id = ns.conversation('queue')
    return ConversationRecord(
        conversation_id=conversation_id,
        user_id=ns.user('a'),
        thread_id=conversation_id,
        agent_id='agent',
        title='queue',
        created_at=_T0,
        updated_at=_T0,
    )


def test_run_queue_roundtrip_and_steer_flag(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Очередь хранится, дедуплицируется по ключу, доставляется и снимает флаг."""
    ns = run_namespace

    async def _scenario() -> tuple[int, list[str], int, bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('queue')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (run_id, conversation.conversation_id, conversation.thread_id, conversation.user_id, 'running'),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            first = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='первое',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            duplicated = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-1-dup',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='первое',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-2',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='второе',
                    created_at=_T0,
                ),
                idempotency_key='k2',
                limit=3,
            )
            pending = await queue.list_pending(run_id, limit=3)
            delivered = await queue.mark_delivered([item.message_id for item in pending], now=_T0)
            runs = PostgresRunRepository(pool=pool)
            requested = await runs.request_steer(run_id=run_id, now=_T0)
            flag_after_request = await runs.is_steer_requested(run_id)
            await runs.clear_steer(run_id=run_id, now=_T0)
            flag_after_clear = await runs.is_steer_requested(run_id)
            return (
                await queue.count_pending(run_id),
                [item.content for item in pending],
                delivered,
                duplicated.message_id == first.message_id,
                requested is not None,
                flag_after_request and not flag_after_clear,
            )
        finally:
            await pool.close()

    pending_left, contents, delivered, idempotent, steer_set, steer_cleared = selector_run(_scenario())

    assert contents == ['первое', 'второе']
    assert delivered == 2
    assert pending_left == 0
    assert idempotent is True
    assert steer_set is True
    assert steer_cleared is True


def test_finalize_clears_steer_flag(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Терминальный переход снимает флаг «сейчас»: обслуживать его некому."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('finalize-steer')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            runs = PostgresRunRepository(pool=pool)
            await runs.request_steer(run_id=run_id, now=_T0)
            before = await runs.is_steer_requested(run_id)
            factory = EventFactory(
                run_id=run_id,
                conversation_id=conversation.conversation_id,
                id_factory=lambda: 'evt-final',
                start_seq=0,
            )
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            finalized = await PostgresRunFinalizer(pool=pool).finalize(
                run_id=run_id,
                worker_id='worker-a',
                status=RunStatus.COMPLETED,
                event=event,
                now=_T0,
                attempt=1,
            )
            after = await runs.is_steer_requested(run_id)
            return before, finalized is not None and not after
        finally:
            await pool.close()

    before, cleared = selector_run(_scenario())

    assert before is True
    assert cleared is True


def test_two_user_messages_in_one_run(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """В одном запуске может быть несколько ходов пользователя (очередь)."""
    ns = run_namespace

    async def _scenario() -> list[str]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            repo = PostgresConversationRepository(pool=pool)
            await repo.upsert(conversation, now=_T0)
            run_id = ns.run('multi-user')
            _register_cleanup(cleanup_registry, ns)
            for index in ('1', '2'):
                await repo.append(
                    MessageRecord(
                        conversation_id=conversation.conversation_id,
                        message_id=f'{run_id}:user:{index}',
                        run_id=run_id,
                        role='user',
                        content=f'ход {index}',
                        created_at=_T0,
                    ),
                    now=_T0,
                )
            rows = await repo.list_messages(conversation.conversation_id, limit=10)
            return [item.content for item in rows if item.run_id == run_id]
        finally:
            await pool.close()

    contents = selector_run(_scenario())

    assert contents == ['ход 1', 'ход 2']


def test_steer_rejected_for_non_running(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """На паузе HITL флаг «сейчас» не выставляется."""
    ns = run_namespace

    async def _scenario() -> bool:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('queue-paused')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.AWAITING_DECISION.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            requested = await PostgresRunRepository(pool=pool).request_steer(run_id=run_id, now=_T0)
            return requested is not None
        finally:
            await pool.close()

    assert selector_run(_scenario()) is False


def test_finalize_cancels_pending_queue_messages(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Терминальная транзакция закрывает остаток очереди как `cancelled`."""
    ns = run_namespace

    async def _scenario() -> tuple[int, list[str], list[tuple[str, str]]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('finalize-queue')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            for index, key in (('1', 'k1'), ('2', 'k2')):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id=f'{run_id}:msg-{index}',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content=f'уточнение {index}',
                        created_at=_T0,
                    ),
                    idempotency_key=key,
                    limit=3,
                )
            factory = EventFactory(
                run_id=run_id,
                conversation_id=conversation.conversation_id,
                id_factory=lambda: 'evt-cancel-queue',
                start_seq=0,
            )
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            finalized = await PostgresRunFinalizer(pool=pool).finalize(
                run_id=run_id,
                worker_id='worker-a',
                status=RunStatus.COMPLETED,
                event=event,
                now=_T0,
                attempt=1,
            )
            assert finalized is not None
            pending = await queue.list_pending(run_id, limit=3)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT message_id, state FROM app.run_messages WHERE run_id = %s ORDER BY seq',
                    (run_id,),
                )
                rows = [(str(row['message_id']), str(row['state'])) for row in await cur.fetchall()]
            return await queue.count_pending(run_id), [item.message_id for item in pending], rows
        finally:
            await pool.close()

    pending_left, pending_ids, rows = selector_run(_scenario())

    assert pending_left == 0
    assert pending_ids == []
    # Строки остаются в истории: «не доставлено», а не «удалено».
    assert [state for _message_id, state in rows] == ['cancelled', 'cancelled']


def test_clear_steer_rejects_foreign_attempt(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Флаг «сейчас» снимает только владелец текущей попытки."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('steer-lease')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            runs = PostgresRunRepository(pool=pool)
            await runs.request_steer(run_id=run_id, now=_T0)
            await runs.clear_steer(
                run_id=run_id,
                now=_T0,
                lease=RunLease(run_id=run_id, worker_id='worker-b', attempt=1),
            )
            after_foreign_worker = await runs.is_steer_requested(run_id)
            await runs.clear_steer(
                run_id=run_id,
                now=_T0,
                lease=RunLease(run_id=run_id, worker_id='worker-a', attempt=2),
            )
            after_stale_attempt = await runs.is_steer_requested(run_id)
            await runs.clear_steer(
                run_id=run_id,
                now=_T0,
                lease=RunLease(run_id=run_id, worker_id='worker-a', attempt=1),
            )
            after_owner = await runs.is_steer_requested(run_id)
            return after_foreign_worker, after_stale_attempt, after_owner
        finally:
            await pool.close()

    after_foreign_worker, after_stale_attempt, after_owner = selector_run(_scenario())

    assert (after_foreign_worker, after_stale_attempt) == (True, True)
    assert after_owner is False


def test_transition_rejects_stale_attempt(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """`transition` проверяет попытку и снимает `steer_requested_at` на терминале."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, str | None, bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('transition-attempt')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            runs = PostgresRunRepository(pool=pool)
            await runs.request_steer(run_id=run_id, now=_T0)
            rejected = await runs.transition(
                run_id=run_id,
                status=RunStatus.FAILED,
                now=_T0,
                worker_id='worker-a',
                attempt=2,
                error_code='internal',
                error_message='сбой',
            )
            after_reject = await runs.get(run_id)
            accepted = await runs.transition(
                run_id=run_id,
                status=RunStatus.FAILED,
                now=_T0,
                worker_id='worker-a',
                attempt=1,
                error_code='internal',
                error_message='сбой',
            )
            after_accept = await runs.get(run_id)
            steer_after_accept = await runs.is_steer_requested(run_id)
            return (
                rejected is None,
                after_reject.status.value if after_reject is not None else None,
                accepted is not None,
                after_accept is not None and after_accept.status is RunStatus.FAILED,
                steer_after_accept,
            )
        finally:
            await pool.close()

    rejected_is_none, status_after_reject, accepted, failed_after_accept, steer_after_accept = selector_run(_scenario())

    assert rejected_is_none is True
    assert status_after_reject == RunStatus.RUNNING.value
    assert accepted is True
    assert failed_after_accept is True
    assert steer_after_accept is False


def test_finalize_redacts_delivered_and_cancelled_messages(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Терминал обнуляет текст доставленных и отменённых сообщений."""
    ns = run_namespace

    async def _scenario() -> list[tuple[str, str, str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('finalize-redact')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            delivered = await queue.enqueue(
                QueuedRunMessage(
                    message_id=f'{run_id}:msg-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='доставлено',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            await queue.enqueue(
                QueuedRunMessage(
                    message_id=f'{run_id}:msg-2',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='не доставлено',
                    created_at=_T0,
                ),
                idempotency_key='k2',
                limit=3,
            )
            await queue.mark_delivered([delivered.message_id], now=_T0)
            factory = EventFactory(
                run_id=run_id,
                conversation_id=conversation.conversation_id,
                id_factory=lambda: 'evt-redact',
                start_seq=0,
            )
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            await PostgresRunFinalizer(pool=pool).finalize(
                run_id=run_id,
                worker_id='worker-a',
                status=RunStatus.COMPLETED,
                event=event,
                now=_T0,
                attempt=1,
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT state, content, redacted_at FROM app.run_messages WHERE run_id = %s ORDER BY seq',
                    (run_id,),
                )
                rows = await cur.fetchall()
            return [(str(row['state']), str(row['content']), str(row['redacted_at'])) for row in rows]
        finally:
            await pool.close()

    rows = selector_run(_scenario())

    assert [state for state, _content, _redacted in rows] == ['delivered', 'cancelled']
    assert [content for _state, content, _redacted in rows] == ['[redacted]', '[redacted]']
    assert all(redacted != 'None' for _state, _content, redacted in rows)


def test_enqueue_rejects_terminal_run_and_repeat_after_redaction(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор ключа до терминала возвращает текст, после redaction — отказ."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, bool, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-terminal')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            accepted = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='принято до финала',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            repeated_before = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-1-dup',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='принято до финала',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            factory = EventFactory(
                run_id=run_id,
                conversation_id=conversation.conversation_id,
                id_factory=lambda: 'evt-enqueue-terminal',
                start_seq=0,
            )
            event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            await PostgresRunFinalizer(pool=pool).finalize(
                run_id=run_id,
                worker_id='worker-a',
                status=RunStatus.COMPLETED,
                event=event,
                now=_T0,
                attempt=1,
            )
            with pytest.raises(InvalidCommandError):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id='msg-2',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content='поздно',
                        created_at=_T0,
                    ),
                    idempotency_key='k2',
                    limit=3,
                )
            with pytest.raises(InvalidCommandError, match='уже обработано'):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id='msg-1-dup2',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content='принято до финала',
                        created_at=_T0,
                    ),
                    idempotency_key='k1',
                    limit=3,
                )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT message_id, content, redacted_at FROM app.run_messages WHERE run_id = %s ORDER BY seq',
                    (run_id,),
                )
                rows = await cur.fetchall()
            return (
                repeated_before.message_id == accepted.message_id and repeated_before.content == 'принято до финала',
                'msg-2' not in {str(row['message_id']) for row in rows},
                sum(1 for row in rows if str(row['content']) == '[redacted]' and row['redacted_at'] is not None),
            )
        finally:
            await pool.close()

    idempotent_before, rejected_row_absent, redacted_count = selector_run(_scenario())

    assert idempotent_before is True
    assert rejected_row_absent is True
    assert redacted_count == 1


def test_transition_terminal_redacts_queue(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Терминальный `transition` мимо финализатора тоже обнуляет текст очереди."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, str, str, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('transition-redact')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, leased_by, attempt) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, 'worker-a', 1)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            await PostgresRunMessageQueue(pool=pool).enqueue(
                QueuedRunMessage(
                    message_id=f'{run_id}:msg-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='не доставлено',
                    created_at=_T0,
                ),
                idempotency_key='k1',
                limit=3,
            )
            updated = await PostgresRunRepository(pool=pool).transition(
                run_id=run_id,
                status=RunStatus.FAILED,
                now=_T0,
                worker_id='worker-a',
                attempt=1,
                error_code='profile_deleted',
                error_message='Данные пользователя удалены, продолжение невозможно.',
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT state, content, redacted_at FROM app.run_messages WHERE run_id = %s',
                    (run_id,),
                )
                row = await cur.fetchone()
            assert row is not None
            return (
                updated is not None,
                str(row['state']),
                str(row['content']),
                row['redacted_at'] is not None,
            )
        finally:
            await pool.close()

    finalized, state, content, redacted = selector_run(_scenario())

    assert finalized is True
    assert state == 'cancelled'
    assert content == '[redacted]'
    assert redacted is True


def test_purge_run_messages_removes_old_terminal_rows(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Purge удаляет старые терминальные строки и не трогает активную очередь."""
    ns = run_namespace

    async def _scenario() -> tuple[int, list[str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            old_run = ns.run('purge-old')
            active_run = ns.run('purge-active')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT to_regprocedure(%s) AS fn',
                    ('maintenance.purge_run_messages(interval,integer)',),
                )
                function_row = await cur.fetchone()
                if function_row is None or function_row['fn'] is None:
                    pytest.skip('maintenance.purge_run_messages не применена (make db-cron)')
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, finished_at) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s, CURRENT_TIMESTAMP - INTERVAL '2 days')",
                    (old_run, conversation.conversation_id, conversation.thread_id, conversation.user_id, 'completed'),
                )
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (active_run, conversation.conversation_id, conversation.thread_id, conversation.user_id, 'running'),
                )
                await cur.execute(
                    'INSERT INTO app.run_messages '
                    '(message_id, run_id, conversation_id, user_id, content, state, redacted_at) '
                    "VALUES (%s, %s, %s, %s, 'старое redacted', 'delivered', CURRENT_TIMESTAMP - INTERVAL '2 days')",
                    (f'{old_run}:redacted', old_run, conversation.conversation_id, conversation.user_id),
                )
                await cur.execute(
                    'INSERT INTO app.run_messages '
                    '(message_id, run_id, conversation_id, user_id, content, state, redacted_at) '
                    "VALUES (%s, %s, %s, %s, 'старое legacy', 'delivered', NULL)",
                    (f'{old_run}:legacy', old_run, conversation.conversation_id, conversation.user_id),
                )
                await cur.execute(
                    'INSERT INTO app.run_messages '
                    '(message_id, run_id, conversation_id, user_id, content, state) '
                    "VALUES (%s, %s, %s, %s, 'активное', 'queued')",
                    (f'{active_run}:queued', active_run, conversation.conversation_id, conversation.user_id),
                )
            _register_cleanup(cleanup_registry, ns)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT maintenance.purge_run_messages(INTERVAL '1 day', 5000) AS n")
                purged = await cur.fetchone()
                await cur.execute(
                    'SELECT message_id FROM app.run_messages WHERE run_id = ANY(%s)', ([old_run, active_run],)
                )
                remaining = [str(row['message_id']) for row in await cur.fetchall()]
            return int(purged['n']) if purged is not None else 0, remaining
        finally:
            await pool.close()

    purged, remaining = selector_run(_scenario())

    # `purged` глобальный: в общей тестовой БД могут быть свои старые строки.
    assert purged >= 2
    assert remaining == [f'{ns.run("purge-active")}:queued']


def test_enqueue_repeat_key_returns_same_message(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор ключа возвращает существующее сообщение и не дублирует очередь."""
    ns = run_namespace

    async def _scenario() -> tuple[str, str, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-repeat')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            first = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-repeat-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='первый текст',
                    created_at=_T0,
                ),
                idempotency_key='same-key',
                limit=3,
            )
            repeat = await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-repeat-2',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='первый текст',
                    created_at=_T0,
                ),
                idempotency_key='same-key',
                limit=3,
            )
            return first.message_id, repeat.message_id, await queue.count_pending(run_id)
        finally:
            await pool.close()

    first_id, repeat_id, pending = selector_run(_scenario())

    assert first_id == repeat_id == 'msg-repeat-1'
    assert pending == 1


def test_enqueue_same_key_other_content_conflicts(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Тот же ключ с другим текстом отклоняется конфликтом и не пишет вторую строку."""
    ns = run_namespace

    async def _scenario() -> tuple[bool, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-conflict')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            await queue.enqueue(
                QueuedRunMessage(
                    message_id='msg-conflict-1',
                    run_id=run_id,
                    conversation_id=conversation.conversation_id,
                    user_id=conversation.user_id,
                    content='первый текст',
                    created_at=_T0,
                ),
                idempotency_key='same-key',
                limit=3,
            )
            with pytest.raises(IdempotencyConflictError):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id='msg-conflict-2',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content='другой текст',
                        created_at=_T0,
                    ),
                    idempotency_key='same-key',
                    limit=3,
                )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS n FROM app.run_messages WHERE run_id = %s', (run_id,))
                row = await cur.fetchone()
            return True, int(row['n']) if row is not None else 0
        finally:
            await pool.close()

    conflicted, pending = selector_run(_scenario())

    assert conflicted is True
    assert pending == 1


def test_enqueue_with_history_rolls_back_on_history_failure(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сбой записи истории откатывает вставку сообщения в одну транзакцию."""
    ns = run_namespace

    async def _scenario() -> int:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-history-fail')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)

            async def _failing_history(bound: Any) -> None:
                del bound
                raise RuntimeError('history down')

            with pytest.raises(RuntimeError, match='history down'):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id='msg-history-fail',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content='уточнение',
                        created_at=_T0,
                    ),
                    idempotency_key='k-history-fail',
                    limit=3,
                    record_history=_failing_history,
                )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS n FROM app.run_messages WHERE run_id = %s', (run_id,))
                row = await cur.fetchone()
            return int(row['n']) if row is not None else 0
        finally:
            await pool.close()

    remaining = selector_run(_scenario())

    assert remaining == 0


def test_enqueue_queue_full_reports_limit(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Переполнение очереди отдаёт машинную причину и предел, четвёртая строка не пишется."""
    ns = run_namespace

    async def _scenario() -> tuple[dict[str, Any], int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-full')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            for index in range(3):
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id=f'msg-full-{index}',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content=f'msg {index}',
                        created_at=_T0,
                    ),
                    idempotency_key=f'key-{index}',
                    limit=3,
                )
            with pytest.raises(InvalidCommandError) as caught:
                await queue.enqueue(
                    QueuedRunMessage(
                        message_id='msg-full-last',
                        run_id=run_id,
                        conversation_id=conversation.conversation_id,
                        user_id=conversation.user_id,
                        content='четвёртое',
                        created_at=_T0,
                    ),
                    idempotency_key='key-last',
                    limit=3,
                )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS n FROM app.run_messages WHERE run_id = %s', (run_id,))
                row = await cur.fetchone()
            return caught.value.details, int(row['n'])
        finally:
            await pool.close()

    details, rows = selector_run(_scenario())

    assert details == {'reason': 'queue_full', 'limit': 3}
    assert rows == 3


def test_enqueue_after_redaction_reports_reason(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор ключа после обнуления текста отдаёт `message_redacted`, не `[redacted]`."""
    ns = run_namespace

    async def _scenario() -> dict[str, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversation = _conversation(ns)
            await PostgresConversationRepository(pool=pool).upsert(conversation, now=_T0)
            run_id = ns.run('enqueue-redacted')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
                    "VALUES (%s, %s, %s, %s, 'agent', %s)",
                    (
                        run_id,
                        conversation.conversation_id,
                        conversation.thread_id,
                        conversation.user_id,
                        RunStatus.RUNNING.value,
                    ),
                )
            _register_cleanup(cleanup_registry, ns)
            queue = PostgresRunMessageQueue(pool=pool)
            message = QueuedRunMessage(
                message_id='msg-redacted',
                run_id=run_id,
                conversation_id=conversation.conversation_id,
                user_id=conversation.user_id,
                content='секретный текст',
                created_at=_T0,
            )
            await queue.enqueue(message, idempotency_key='redacted-key', limit=3)
            await queue.cancel_pending(run_id, now=_T0)
            with pytest.raises(InvalidCommandError) as caught:
                await queue.enqueue(message, idempotency_key='redacted-key', limit=3)
            return caught.value.details
        finally:
            await pool.close()

    details = selector_run(_scenario())

    assert details == {'reason': 'message_redacted'}
