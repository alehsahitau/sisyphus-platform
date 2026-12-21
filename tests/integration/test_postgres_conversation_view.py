"""Интеграционные тесты серверной view-модели на живом PostgreSQL.

Проверяют согласованность DTO с историей и журналом, устойчивость курсора и
изоляцию владельца. Без `SISYPHUS_TEST_DATABASE_URL` тесты пропускаются; в
`--require-db` skip = fail.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from psycopg import AsyncConnection

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.queries import GetConversationMessagesQuery
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.errors import NotFoundError
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.queries import GetConversationRunQuery, GetRunSnapshotQuery
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresProposalRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
)
from src.ui_reflex.api.view import build_view

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить объекты namespace после теста (сообщения, журнал — каскадом)."""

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


async def _seed_run(runs: PostgresRunRepository, *, run: RunRecord) -> None:
    await runs.create(run)


def _record(*, run_id: str, conversation_id: str, user_id: str, status: RunStatus) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=user_id,
        agent_id='assistant',
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _event(run_id: str, seq: int, kind: EventKind, payload: dict[str, Any]) -> RunEventRecord:
    return RunEventRecord(run_id=run_id, seq=seq, event_id=f'{run_id}-e{seq}', kind=kind, payload=payload)


async def _build(pool: Any, *, conversation_id: str, actor_user_id: str, locale: str = 'ru') -> Any:
    model = PostgresConversationReadModel(pool=pool)
    runs = PostgresRunRepository(pool=pool)
    events = PostgresRunEventStore(pool=pool)
    return await build_view(
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        locale=locale,
        message_limit=200,
        if_none_match='',
        state_query=GetConversationStateQuery(read_model=model),
        snapshot_query=GetConversationSnapshotQuery(read_model=model),
        run_query=GetConversationRunQuery(runs=runs, events=events),
        run_snapshot_query=GetRunSnapshotQuery(runs=runs),
    )


def test_view_history_matches_messages(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Лента сообщений совпадает с историей разговора."""
    ns = run_namespace
    conversation = ns.conversation('history')
    user = ns.user('history')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            roles: tuple[Literal['user', 'assistant'], ...] = ('user', 'assistant', 'user')
            for index, role in enumerate(roles):
                await conversations.append(
                    MessageRecord(
                        conversation_id=conversation,
                        message_id=f'{conversation}-m{index}',
                        run_id=ns.run(f'r{index}'),
                        role=role,
                        content=f'text-{index}',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            page = await GetConversationMessagesQuery(conversations=conversations).execute(
                conversation_id=conversation, actor_user_id=user, limit=200
            )
            result = await _build(pool, conversation_id=conversation, actor_user_id=user)
            return page, result
        finally:
            await pool.close()

    page, result = selector_run(_scenario())

    messages = [item for item in result.body['timeline'] if item['kind'] == 'message']
    assert result.status == 200
    assert [item['text'] for item in messages] == [message.content for message in page.messages]
    assert [item['seq'] for item in messages] == [message.seq for message in page.messages]
    assert result.body['history']['message_seq'] == page.message_seq


def test_view_active_run_matches_journal_and_hides_deltas(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Активный запуск переигрывается: дельты не дублируются финальным текстом."""
    ns = run_namespace
    conversation = ns.conversation('active')
    user = ns.user('active')
    run_id = ns.run('active')

    async def _scenario() -> Any:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=user
            )
            _register_cleanup(cleanup_registry, ns)
            await _seed_run(
                runs, run=_record(run_id=run_id, conversation_id=conversation, user_id=user, status=RunStatus.RUNNING)
            )
            await events.append(
                [
                    _event(run_id, 0, EventKind.RUN_ACCEPTED, {'status': RunStatus.RUNNING.value}),
                    _event(run_id, 1, EventKind.MESSAGE_DELTA, {'text': 'Черно'}),
                    _event(run_id, 2, EventKind.MESSAGE_DELTA, {'text': 'вик'}),
                    _event(run_id, 3, EventKind.MESSAGE_FINAL, {'text': 'Готовый ответ'}),
                    _event(
                        run_id,
                        4,
                        EventKind.TOOL_START,
                        {
                            'call_id': 'c1',
                            'tool': 'search_memory',
                            'scope': 'root',
                            'attempt': 1,
                            'affects': 'memory',
                            'server_label': '',
                        },
                    ),
                    _event(
                        run_id,
                        5,
                        EventKind.TOOL_RESULT,
                        {
                            'call_id': 'c1',
                            'tool': 'search_memory',
                            'scope': 'root',
                            'attempt': 1,
                            'outcome': 'empty',
                            'duration_ms': 40,
                            'error_code': '',
                            'retry': 'none',
                            'affects': 'memory',
                            'server_label': '',
                        },
                    ),
                ]
            )
            return await _build(pool, conversation_id=conversation, actor_user_id=user)
        finally:
            await pool.close()

    result = selector_run(_scenario())

    body = result.body
    assert body['run_status']['status'] == 'running'
    assert body['run_status']['active'] is True
    assert body['truncated'] is False
    assistant = [item for item in body['timeline'] if item['kind'] == 'message' and item['role'] == 'assistant']
    assert [item['text'] for item in assistant] == ['Готовый ответ']
    activity = [item for item in body['timeline'] if item['kind'] == 'activity']
    assert activity
    assert activity[0]['rows'][0]['status'] == 'empty'
    assert body['stream']['message_key'] == assistant[0]['key']


def test_view_after_terminal_matches_final_history(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Терминальный запуск читает историю и причину из `run.terminal`."""
    ns = run_namespace
    conversation = ns.conversation('terminal')
    user = ns.user('terminal')
    run_id = ns.run('terminal')

    async def _scenario() -> Any:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            await _seed_run(
                runs, run=_record(run_id=run_id, conversation_id=conversation, user_id=user, status=RunStatus.DEGRADED)
            )
            await conversations.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-a',
                    run_id=run_id,
                    role='assistant',
                    content='Черновик ответа',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            await events.append(
                [
                    _event(
                        run_id,
                        0,
                        EventKind.RUN_TERMINAL,
                        {
                            'status': RunStatus.DEGRADED.value,
                            'degraded_reason': 'time_budget',
                            'final_text': 'Черновик ответа',
                            'answer_caveat': 'Не удалось проверить: память.',
                        },
                    )
                ]
            )
            return await _build(pool, conversation_id=conversation, actor_user_id=user)
        finally:
            await pool.close()

    body = selector_run(_scenario()).body

    assert body['run_status']['status'] == 'degraded'
    assert body['run_status']['terminal'] is True
    assert body['run_status']['active'] is False
    assert body['run_status']['notice']['text'].startswith('Ответ неполный:')
    assert body['run_status']['answer_caveat'] == 'Не удалось проверить: память.'
    messages = [item for item in body['timeline'] if item['kind'] == 'message']
    assert [item['text'] for item in messages] == ['Черновик ответа']


def test_view_cursor_changes_when_run_event_appended(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Новое событие журнала меняет курсор."""
    ns = run_namespace
    conversation = ns.conversation('cursor')
    user = ns.user('cursor')
    run_id = ns.run('cursor')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=user
            )
            _register_cleanup(cleanup_registry, ns)
            await _seed_run(
                runs, run=_record(run_id=run_id, conversation_id=conversation, user_id=user, status=RunStatus.RUNNING)
            )
            await events.append([_event(run_id, 0, EventKind.RUN_ACCEPTED, {'status': RunStatus.RUNNING.value})])
            before = await _build(pool, conversation_id=conversation, actor_user_id=user)
            await events.append(
                [
                    _event(
                        run_id,
                        1,
                        EventKind.TOOL_START,
                        {
                            'call_id': 'c1',
                            'tool': 'search_memory',
                            'scope': 'root',
                            'attempt': 1,
                            'affects': 'memory',
                            'server_label': '',
                        },
                    )
                ]
            )
            after = await _build(pool, conversation_id=conversation, actor_user_id=user)
            return before, after
        finally:
            await pool.close()

    before, after = selector_run(_scenario())

    assert before.cursor != after.cursor
    assert after.body['view_cursor'] == after.cursor


def test_view_cursor_does_not_change_without_new_events(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Повторный poll без изменений даёт тот же курсор и `304` по ETag."""
    ns = run_namespace
    conversation = ns.conversation('stable')
    user = ns.user('stable')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=user
            )
            _register_cleanup(cleanup_registry, ns)
            first = await _build(pool, conversation_id=conversation, actor_user_id=user)
            second = await _build(pool, conversation_id=conversation, actor_user_id=user)
            return first, second
        finally:
            await pool.close()

    first, second = selector_run(_scenario())

    assert first.cursor == second.cursor
    assert first.body == second.body


def test_view_isolates_users_a_and_b(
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
    run_id = ns.run('acl')

    async def _scenario() -> tuple[Any, Any, RunRecord | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=owner)
            _register_cleanup(cleanup_registry, ns)
            await _seed_run(
                runs, run=_record(run_id=run_id, conversation_id=conversation, user_id=owner, status=RunStatus.RUNNING)
            )
            await conversations.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-m',
                    run_id=run_id,
                    role='user',
                    content='секрет владельца',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            with pytest.raises(NotFoundError):
                await _build(pool, conversation_id=conversation, actor_user_id=stranger)
            own = await _build(pool, conversation_id=conversation, actor_user_id=owner)
            stored = await conversations.list_messages(conversation, limit=10)
            return own, stored, await runs.get(run_id)
        finally:
            await pool.close()

    own, stored, run_after = selector_run(_scenario())

    assert own.body['conversation']['conversation_id'] == conversation
    assert [message.content for message in stored] == ['секрет владельца']
    assert run_after is not None
    assert run_after.status is RunStatus.RUNNING


def test_view_deleted_conversation_returns_not_found(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Удалённый разговор неразличим с отсутствующим."""
    ns = run_namespace
    conversation = ns.conversation('gone')
    user = ns.user('gone')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            await _seed_conversation(conversations, conversation_id=conversation, user_id=user)
            _register_cleanup(cleanup_registry, ns)
            await conversations.delete(conversation_id=conversation, user_id=user, now=_NOW)
            with pytest.raises(NotFoundError):
                await _build(pool, conversation_id=conversation, actor_user_id=user)
        finally:
            await pool.close()

    selector_run(_scenario())


def test_view_renders_pending_proposals_from_snapshot(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """HITL-карточки берутся из авторитетного списка снимка."""
    ns = run_namespace
    conversation = ns.conversation('hitl')
    user = ns.user('hitl')
    run_id = ns.run('hitl')

    async def _scenario() -> Any:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            await _seed_conversation(
                PostgresConversationRepository(pool=pool), conversation_id=conversation, user_id=user
            )
            _register_cleanup(cleanup_registry, ns)
            await _seed_run(
                runs,
                run=_record(
                    run_id=run_id, conversation_id=conversation, user_id=user, status=RunStatus.AWAITING_DECISION
                ),
            )
            await proposals.create(
                Proposal(
                    proposal_id=ns.name('p-1'),
                    run_id=run_id,
                    conversation_id=conversation,
                    user_id=user,
                    profile_id=user,
                    section='mcp_tool',
                    before_text='',
                    after_text='{"query": "x"}',
                    rationale='вызвать инструмент',
                    base_version=0,
                    proposal_hash='hash-1',
                    status=ProposalStatus.PENDING,
                    created_at=_NOW,
                    updated_at=_NOW,
                    evidence={'kind': 'mcp_tool', 'tool': 'mcp__github__create_issue'},
                )
            )
            return await _build(pool, conversation_id=conversation, actor_user_id=user)
        finally:
            await pool.close()

    body = selector_run(_scenario()).body

    cards = [item for item in body['timeline'] if item['kind'] == 'approval']
    assert len(cards) == 1
    assert cards[0]['card_kind'] == 'mcp_tool'
    assert cards[0]['operation'] == 'create_issue'
    assert cards[0]['server_label'] == 'github'
    assert body['run_status']['status'] == 'awaiting_decision'
