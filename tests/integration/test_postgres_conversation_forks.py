"""Интеграционный контур ветвления разговора на PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.dto import (
    ConversationForkView,
    ConversationRecord,
    MessageRecord,
)
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import GetConversationPageQuery
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.errors import IdempotencyConflictError
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.fork_turn import StartForkedTurnUseCase
from src.application.shared.dto import StartForkedTurnCommand
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
    PostgresTurnAcceptUnitOfWork,
)

_AGENT = 'assistant'
_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


def _register_cleanup(registry: Any, ns: Any, user_id: str) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id LIKE $1', ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_postgres_fork_turn_repeat_snapshot_and_isolation(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Ветка, повтор и read-модель работают через реальный PostgreSQL без копирования сообщений."""
    ns = run_namespace
    user = ns.user('fork')
    source = ns.conversation('source')
    branch = ns.conversation('branch')
    source_run = ns.run('source')
    cutoff_content = 'Финальный ответ ветки с пробелами'
    command = StartForkedTurnCommand(
        user_id=user,
        user_role='user',
        source_conversation_id=source,
        source_run_id=source_run,
        prompt='Первый вопрос ветки',
        modes={'agent': _AGENT},
        idempotency_key='fork-key-1',
    )

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=3)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=source,
                    user_id=user,
                    thread_id=source,
                    agent_id=_AGENT,
                    title='Исходный разговор',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            _register_cleanup(cleanup_registry, ns, user)
            for message_id, run_id, role, content in (
                (ns.name('src-m1'), ns.run('a'), 'user', 'Первый вопрос'),
                (ns.name('src-m2'), ns.run('a'), 'assistant', 'Первый ответ'),
                (ns.name('src-m3'), source_run, 'user', 'Вопрос среза'),
                (ns.name('src-m4'), source_run, 'assistant', cutoff_content),
                (ns.name('src-m5'), ns.run('c'), 'user', 'Поздний вопрос'),
            ):
                await conversations.append(
                    MessageRecord(
                        conversation_id=source,
                        message_id=message_id,
                        run_id=run_id,
                        role=role,
                        content=content,
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )

            registry = AgentRegistry()
            registry.register(_spec())
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
            use_case = StartForkedTurnUseCase(
                selection=ResolveAgentSelectionUseCase(registry=registry),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs),
                history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
                conversations=conversations,
                id_factory=lambda: branch,
                clock=lambda: _NOW,
            )

            accepted = await use_case.execute(command)
            repeated = await use_case.execute(command)
            with pytest.raises(IdempotencyConflictError):
                await use_case.execute(
                    StartForkedTurnCommand(
                        user_id=user,
                        user_role='user',
                        source_conversation_id=source,
                        source_run_id=source_run,
                        prompt='Другой текст',
                        modes={'agent': _AGENT},
                        idempotency_key='fork-key-1',
                    )
                )

            fork = await conversations.get_fork(branch)
            branch_messages = await conversations.list_messages(branch, limit=10)
            source_messages = await conversations.list_messages(source, limit=10)
            page = await GetConversationPageQuery(conversations=conversations).execute(
                user_id=user,
                conversation_id=branch,
            )
            snapshot = await GetConversationSnapshotQuery(read_model=PostgresConversationReadModel(pool=pool)).execute(
                conversation_id=branch,
                actor_user_id=user,
                message_limit=10,
                event_limit=10,
                after_seq=-1,
            )
        finally:
            await pool.close()

        assert accepted.conversation_id == branch
        assert accepted.thread_id == branch
        assert repeated.run_id == accepted.run_id
        assert fork is not None
        assert fork.source_conversation_id == source
        assert fork.source_run_id == source_run
        assert fork.source_title == 'Исходный разговор'
        assert fork.source_excerpt == cutoff_content
        assert fork.context_messages == (
            ('user', 'Первый вопрос'),
            ('assistant', 'Первый ответ'),
            ('user', 'Вопрос среза'),
            ('assistant', cutoff_content),
        )
        assert fork.run_id == accepted.run_id
        assert fork.idempotency_key == 'fork-key-1'
        assert [(item.role, item.content) for item in branch_messages] == [('user', 'Первый вопрос ветки')]
        assert len(source_messages) == 5
        expected_view = ConversationForkView(
            source_title='Исходный разговор',
            source_excerpt=cutoff_content,
            message_count=4,
            created_at=fork.created_at,
        )
        assert page.fork == expected_view
        assert snapshot.fork == expected_view

    selector_run(_scenario())


def test_postgres_fork_concurrent_repeat_creates_single_branch(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Два одновременных запроса с одним ключом дают одну ветку и один запуск."""
    ns = run_namespace
    user = ns.user('race')
    source = ns.conversation('race-source')
    branch = ns.conversation('race-branch')
    source_run = ns.run('race-source')
    command = StartForkedTurnCommand(
        user_id=user,
        user_role='user',
        source_conversation_id=source,
        source_run_id=source_run,
        prompt='Гонка ветки',
        modes={'agent': _AGENT},
        idempotency_key='race-key',
    )

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=4)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=source,
                    user_id=user,
                    thread_id=source,
                    agent_id=_AGENT,
                    title='Источник гонки',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            _register_cleanup(cleanup_registry, ns, user)
            await conversations.append(
                MessageRecord(
                    conversation_id=source,
                    message_id=ns.name('race-m1'),
                    run_id=source_run,
                    role='assistant',
                    content='Финальный ответ',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            registry = AgentRegistry()
            registry.register(_spec())
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
            use_case = StartForkedTurnUseCase(
                selection=ResolveAgentSelectionUseCase(registry=registry),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs),
                history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
                conversations=conversations,
                id_factory=lambda: branch,
                clock=lambda: _NOW,
            )

            first, second = await asyncio.gather(use_case.execute(command), use_case.execute(command))
            fork = await conversations.get_fork(branch)
            messages = await conversations.list_messages(branch, limit=10)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS count FROM app.runs WHERE user_id = %s', (user,))
                row = await cur.fetchone()
                assert row is not None
                run_count = int(row['count'])
                await cur.execute(
                    'SELECT count(*) AS count FROM app.messages WHERE conversation_id = %s',
                    (source,),
                )
                source_row = await cur.fetchone()
                assert source_row is not None
                source_count = int(source_row['count'])
        finally:
            await pool.close()

        assert first.run_id == second.run_id
        assert first.conversation_id == second.conversation_id == branch
        assert run_count == 1
        assert source_count == 1
        assert fork is not None
        assert fork.run_id == first.run_id
        assert [(item.role, item.content) for item in messages] == [('user', 'Гонка ветки')]

    selector_run(_scenario())
