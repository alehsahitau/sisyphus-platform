"""PostgreSQL: citations в metadata ответа и owner-scoped детали источников памяти."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg

from src.application.citations import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_STATUS_CONFIRMED,
    Citation,
    CitationCandidate,
    GetCitationDetailQuery,
    OwnerScopedCitationResolver,
)
from src.application.conversations.dto import ConversationRecord, FinalReply, MessageRecord
from src.application.errors import InvalidCommandError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresMemoryWorkspaceRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_CITATION = {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}


class _Content:
    """In-memory content plane для S3-совместимого контента памяти."""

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


def _register_cleanup(registry: Any, *, conversation_prefix: str, user_ids: tuple[str, ...]) -> None:
    """Удалить только объекты текущего прогона: пользователей, разговоры, запуски."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute(
                'DELETE FROM app.conversations WHERE conversation_id LIKE $1',
                f'{conversation_prefix}%',
            )
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _create_users(pool: Any, *user_ids: str) -> None:
    async with pool.connection() as conn:
        for user_id in user_ids:
            await conn.execute(
                """
                INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
                VALUES (%s, %s, 'user', 'registered', 'x')
                ON CONFLICT (user_id) DO NOTHING
                """,
                (user_id, f'{user_id}-login'),
            )


def _workspace(pool: Any, content: _Content) -> MemoryWorkspaceService:
    return MemoryWorkspaceService(
        repository=PostgresMemoryWorkspaceRepository(pool=pool),
        content=content,
        policy=FileMemoryPolicy(enabled=True),
        clock=lambda: _NOW,
    )


def test_citations_metadata_is_atomic_and_restored_by_read_model(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`app.messages.metadata.citations` читается историей и снимком владельца."""
    ns = run_namespace
    prefix = ns.name('cit-meta')
    conversation_id = f'{prefix}-conv'
    run_id = f'{prefix}-run'
    user_id = ns.user('cit-meta')
    foreign_user = ns.user('cit-meta-other')
    metadata = {'citations': [_CITATION]}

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
            assert await coordinator.claim(run_id, worker_id='worker-cit') is not None
            factory = EventFactory(run_id=run_id, conversation_id=conversation_id)
            await coordinator.finalize(
                run_id,
                status=RunStatus.COMPLETED,
                event=RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
                ),
                worker_id='worker-cit',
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
                        content='Ответ с источниками',
                        created_at=_NOW,
                        metadata=metadata,
                    ),
                ),
            )
            _register_cleanup(
                cleanup_registry,
                conversation_prefix=prefix,
                user_ids=(user_id, foreign_user),
            )
            conversations = PostgresConversationRepository(pool=pool)
            stored = await conversations.list_messages(conversation_id, limit=10)
            read_model = PostgresConversationReadModel(pool=pool)
            snapshot = await read_model.read_snapshot(
                conversation_id=conversation_id,
                actor_user_id=user_id,
                message_limit=10,
                event_limit=10,
                after_seq=-1,
            )
            foreign = await read_model.read_snapshot(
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


def test_citation_detail_query_is_owner_scoped_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Детали подтверждаются только у владельца; чужой получает единый unavailable."""
    ns = run_namespace
    owner = ns.user('cit-detail-a')
    foreign = ns.user('cit-detail-b')
    prefix = ns.name('cit-detail')

    async def _scenario() -> dict[str, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, owner, foreign)
            _register_cleanup(cleanup_registry, conversation_prefix=prefix, user_ids=(owner, foreign))
            content = _Content()
            workspace = _workspace(pool, content)
            first = await workspace.save_file(
                owner,
                path='MEMORY.md',
                content='SENTINEL-DETAIL Python и SQL',
                expected_revision=None,
            )
            assert first.revision is not None
            ref = f'memory:MEMORY.md@rev{first.revision}'
            resolver = OwnerScopedCitationResolver(file_memory=workspace)
            query = GetCitationDetailQuery(resolver=resolver)

            verified = await resolver.verify(
                user_id=owner,
                candidate=CitationCandidate(kind='memory', ref=ref),
            )
            assert verified == Citation(kind='memory', ref=ref, status=CITATION_STATUS_CONFIRMED)
            owner_detail = await query.execute(user_id=owner, kind='memory', ref=ref)
            foreign_detail = await query.execute(user_id=foreign, kind='memory', ref=ref)

            updated = await workspace.save_file(
                owner,
                path='MEMORY.md',
                content='SENTINEL-DETAIL обновлённый текст',
                expected_revision=first.revision,
            )
            assert updated.revision is not None
            stale_detail = await query.execute(user_id=owner, kind='memory', ref=ref)
            stale_verify = await resolver.verify(
                user_id=owner,
                candidate=CitationCandidate(kind='memory', ref=ref),
            )
            fresh_ref = f'memory:MEMORY.md@rev{updated.revision}'
            fresh_detail = await query.execute(user_id=owner, kind='memory', ref=fresh_ref)
            missing = await query.execute(
                user_id=owner,
                kind='memory',
                ref=f'memory:missing.md@rev{updated.revision}',
            )
            empty_principal = False
            try:
                await query.execute(user_id=' ', kind='memory', ref=ref)
            except InvalidCommandError:
                empty_principal = True
            return {
                'owner_detail': owner_detail,
                'foreign_detail': foreign_detail,
                'stale_detail': stale_detail,
                'stale_verify': stale_verify,
                'fresh_detail': fresh_detail,
                'missing': missing,
                'empty_principal': empty_principal,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())

    assert result['owner_detail'].status == CITATION_STATUS_CONFIRMED
    assert 'Python' in result['owner_detail'].excerpt
    assert result['foreign_detail'].status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert result['foreign_detail'].excerpt == ''
    assert 'SENTINEL-DETAIL' not in result['foreign_detail'].excerpt
    assert result['stale_detail'].status == CITATION_DETAIL_STATUS_CHANGED
    assert result['stale_detail'].excerpt == ''
    assert result['stale_verify'] is None
    assert result['fresh_detail'].status == CITATION_STATUS_CONFIRMED
    assert 'обновлённый' in result['fresh_detail'].excerpt
    assert result['missing'].status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert result['missing'].excerpt == ''
    assert result['empty_principal'] is True
