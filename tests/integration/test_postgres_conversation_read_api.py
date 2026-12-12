"""Интеграционные тесты read-API разговора на живом PostgreSQL.

Покрывают курсорную пагинацию, согласованный снимок и состояние разговора;
SQL-режим транзакции проверяется отдельно на фейковом соединении в unit-контуре.
Без `SISYPHUS_TEST_DATABASE_URL` тесты пропускаются; в `--require-db` skip = fail.
"""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

from psycopg import AsyncConnection

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.queries import GetConversationMessagesQuery, ListConversationSummariesQuery
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.events import RunStatus
from src.application.runs.dto import QueuedRunMessage, RunRecord
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresProposalRepository,
    PostgresRunMessageQueue,
    PostgresRunRepository,
)

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить объекты namespace после теста (сообщения и журнал — каскадом)."""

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


async def _seed_conversation(repo: PostgresConversationRepository, *, conversation_id: str, user_id: str) -> None:
    await repo.upsert(
        ConversationRecord(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=conversation_id,
            title='Разговор',
            agent_id='assistant',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )


def test_messages_before_reads_more_than_page_limit_without_duplicates(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """450 сообщений читаются страницами без дублей и потерь."""
    ns = run_namespace
    conversation = ns.conversation('page')
    user = ns.user('page')

    async def _scenario() -> list[list[int]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await _seed_conversation(repo, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            for index in range(450):
                await repo.append(
                    MessageRecord(
                        conversation_id=conversation,
                        message_id=f'{conversation}-m{index}',
                        run_id=f'{conversation}-r{index}',
                        role='user' if index % 2 == 0 else 'assistant',
                        content=f'text-{index}',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            query = GetConversationMessagesQuery(conversations=repo)
            pages: list[list[int]] = []
            cursor: int | None = None
            while True:
                page = await query.execute(
                    conversation_id=conversation,
                    actor_user_id=user,
                    before_seq=cursor,
                    limit=200,
                )
                pages.append([message.seq for message in page.messages])
                if not page.has_more:
                    break
                cursor = page.next_before_seq
            return pages
        finally:
            await pool.close()

    pages = selector_run(_scenario())

    assert sum(len(page) for page in pages) == 450
    assert all(page == sorted(page) for page in pages)
    assert all(max(older) < min(newer) for newer, older in pairwise(pages))
    assert len({seq for page in pages for seq in page}) == 450


def test_snapshot_parts_share_run_and_message_position(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Сообщения, запуск, предложение и очередь принадлежат одному снимку."""
    ns = run_namespace
    conversation = ns.conversation('snap')
    user = ns.user('snap')
    run_id = ns.run('snap')

    async def _scenario() -> Any:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            queue = PostgresRunMessageQueue(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            for index in range(3):
                await conversations.append(
                    MessageRecord(
                        conversation_id=conversation,
                        message_id=f'{conversation}-m{index}',
                        run_id=run_id,
                        role='user',
                        content=f'text-{index}',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            await runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=user,
                    agent_id='assistant',
                    status=RunStatus.AWAITING_DECISION,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await proposals.create(
                Proposal(
                    proposal_id=ns.name('p-1'),
                    run_id=run_id,
                    conversation_id=conversation,
                    user_id=user,
                    profile_id=ns.name('profile'),
                    section='summary',
                    before_text='a',
                    after_text='b',
                    rationale='r',
                    base_version=1,
                    proposal_hash='hash-1',
                    status=ProposalStatus.PENDING,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await queue.enqueue(
                QueuedRunMessage(
                    message_id=ns.name('q-1'),
                    run_id=run_id,
                    conversation_id=conversation,
                    user_id=user,
                    content='Ещё ход',
                ),
                idempotency_key='key-1',
                limit=3,
            )
            model = PostgresConversationReadModel(pool=pool)
            return await GetConversationSnapshotQuery(read_model=model).execute(
                conversation_id=conversation,
                actor_user_id=user,
                message_limit=10,
                event_limit=20,
            )
        finally:
            await pool.close()

    snapshot = selector_run(_scenario())

    assert len(snapshot.messages) == 3
    assert [message.seq for message in snapshot.messages] == sorted(message.seq for message in snapshot.messages)
    assert snapshot.message_seq == snapshot.messages[-1].seq
    assert snapshot.active_run is not None
    assert snapshot.active_run.run_id == run_id
    assert [proposal.proposal_id for proposal in snapshot.pending_proposals] == [ns.name('p-1')]
    assert snapshot.queue_count == 1


def test_snapshot_tombstone_returns_none(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Мягко удалённый разговор не виден read-модели."""
    ns = run_namespace
    conversation = ns.conversation('tomb')
    user = ns.user('tomb')

    async def _scenario() -> Any:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            await conversations.delete(conversation_id=conversation, user_id=user, now=_NOW)
            model = PostgresConversationReadModel(pool=pool)
            return await model.read_snapshot(
                conversation_id=conversation,
                actor_user_id=user,
                message_limit=10,
                event_limit=20,
                after_seq=-1,
            )
        finally:
            await pool.close()

    assert selector_run(_scenario()) is None


def test_state_active_and_latest_after_terminal(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Переход `awaiting_decision → completed` виден в state."""
    ns = run_namespace
    conversation = ns.conversation('state')
    user = ns.user('state')
    run_id = ns.run('state')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=user
            )
            _register_cleanup(cleanup_registry, ns)
            await runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=user,
                    agent_id='assistant',
                    status=RunStatus.AWAITING_DECISION,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            model = PostgresConversationReadModel(pool=pool)
            query = GetConversationStateQuery(read_model=model)
            before = await query.execute(conversation_id=conversation, actor_user_id=user)
            await runs.transition(run_id=run_id, status=RunStatus.COMPLETED, now=_NOW)
            after = await query.execute(conversation_id=conversation, actor_user_id=user)
            return before, after
        finally:
            await pool.close()

    before, after = selector_run(_scenario())

    assert before.active_run is not None
    assert before.active_run.status is RunStatus.AWAITING_DECISION
    assert after.active_run is None
    assert after.latest_run is not None
    assert after.latest_run.status is RunStatus.COMPLETED


def test_state_does_not_leak_foreign_conversation(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Чужой разговор не читается, данные владельца не меняются."""
    ns = run_namespace
    conversation = ns.conversation('acl')
    owner = ns.user('owner')
    stranger = ns.user('stranger')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=owner
            )
            _register_cleanup(cleanup_registry, ns)
            model = PostgresConversationReadModel(pool=pool)
            foreign = await model.read_state(conversation_id=conversation, actor_user_id=stranger)
            own = await model.read_state(conversation_id=conversation, actor_user_id=owner)
            return foreign, own
        finally:
            await pool.close()

    foreign, own = selector_run(_scenario())

    assert foreign is None
    assert own is not None
    assert own.conversation_id == conversation


def test_list_conversation_summaries_last_message_seq(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`last_message_seq` в списке совпадает с `MAX(seq)`."""
    ns = run_namespace
    conversation = ns.conversation('list')
    user = ns.user('list')

    async def _scenario() -> int:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await _seed_conversation(repo, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            for index in range(4):
                await repo.append(
                    MessageRecord(
                        conversation_id=conversation,
                        message_id=f'{conversation}-m{index}',
                        run_id=f'{conversation}-r{index}',
                        role='user' if index % 2 == 0 else 'assistant',
                        content=f'text-{index}',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            model = PostgresConversationReadModel(pool=pool)
            summaries = await ListConversationSummariesQuery(read_model=model).execute(actor_user_id=user, limit=10)
            expected = await repo.last_message_seq(conversation)
            assert summaries[0].last_message_seq == expected
            return expected
        finally:
            await pool.close()

    expected = selector_run(_scenario())

    assert expected > 0
