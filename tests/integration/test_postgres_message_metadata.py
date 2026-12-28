"""PostgreSQL: метаданные сообщения (citations) атомарно пишутся с финалом и читаются владельцем."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.application.conversations.dto import ConversationRecord, FinalReply, MessageRecord
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, *, conversation_prefix: str, owner_user_id: str) -> None:
    """Удалить только объекты текущего прогона: разговоры и запуски."""

    async def _cleanup() -> None:
        from psycopg import AsyncConnection  # noqa: PLC0415 - подключение только на teardown

        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute(
                    'DELETE FROM app.conversations WHERE conversation_id LIKE %s',
                    (f'{conversation_prefix}%',),
                )
                await cur.execute(
                    'DELETE FROM app.runs WHERE run_id LIKE %s OR user_id = %s',
                    (f'{conversation_prefix}%', owner_user_id),
                )
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_final_reply_metadata_is_atomic_and_restored_by_read_model(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`app.messages.metadata.citations` читается историей и снимком владельца."""
    ns = run_namespace
    prefix = ns.name('meta')
    conversation_id = f'{prefix}-conv'
    run_id = f'{prefix}-run'
    user_id = ns.user('meta')
    foreign_user = ns.user('meta-other')
    metadata = {'citations': [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev2', 'status': 'confirmed'}]}

    async def _scenario() -> tuple[dict[str, Any], dict[str, Any], str]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            coordinator = RunCoordinator(
                runs=runs,
                events=events,
                clock=lambda: _NOW,
                finalizer=PostgresRunFinalizer(pool=pool),
            )
            await coordinator.accept(
                conversation_id=conversation_id,
                thread_id=conversation_id,
                user_id=user_id,
                agent_id='assistant',
                run_id=run_id,
            )
            assert await coordinator.claim(run_id, worker_id='worker-meta') is not None
            factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
            await coordinator.finalize(
                run_id,
                status=RunStatus.COMPLETED,
                event=RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                ),
                worker_id='worker-meta',
                final_reply=FinalReply(
                    conversation=ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        thread_id=conversation_id,
                        agent_id='assistant',
                        created_at=_NOW,
                        updated_at=_NOW,
                    ),
                    message=MessageRecord(
                        conversation_id=conversation_id,
                        message_id=f'{run_id}:assistant',
                        run_id=run_id,
                        role='assistant',
                        content='Ответ готов',
                        created_at=_NOW,
                        metadata=metadata,
                    ),
                ),
            )
            _register_cleanup(cleanup_registry, conversation_prefix=prefix, owner_user_id=user_id)
            conversations = PostgresConversationRepository(pool=pool)
            stored = await conversations.list_messages(conversation_id, limit=10)
            snapshot = await PostgresConversationReadModel(pool=pool).read_snapshot(
                conversation_id=conversation_id,
                actor_user_id=user_id,
                message_limit=10,
                event_limit=10,
                after_seq=-1,
            )
            foreign = await PostgresConversationReadModel(pool=pool).read_snapshot(
                conversation_id=conversation_id,
                actor_user_id=foreign_user,
                message_limit=10,
                event_limit=10,
                after_seq=-1,
            )
            assert snapshot is not None
            return stored[-1].metadata, snapshot.messages[-1].metadata, 'none' if foreign is None else 'leaked'
        finally:
            await pool.close()

    stored_metadata, snapshot_metadata, foreign_state = selector_run(_scenario())

    assert stored_metadata == metadata
    assert snapshot_metadata == metadata
    assert foreign_state == 'none'
