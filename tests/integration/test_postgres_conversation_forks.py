"""Интеграционный контур ветвления разговора на PostgreSQL."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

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
from src.application.errors import BusyError, ForbiddenError, IdempotencyConflictError
from src.application.events import RunStatus
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.runs.fork_turn import StartForkedTurnUseCase
from src.application.runs.ports import TurnAcceptContext
from src.application.shared.dto import StartForkedTurnCommand
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunRepository,
    PostgresTurnAcceptUnitOfWork,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.application.conversations.ports import ConversationRepositoryPort

_AGENT = 'assistant'
_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


async def _wait_for_blocked_accept(
    *,
    pool: Any,
    ordinary_task: asyncio.Task[Any],
    wait_seconds: float = 5.0,
) -> None:
    """Дождаться, пока конкурентный `accept_with_input` встанет в advisory-lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while loop.time() < deadline:
        if ordinary_task.done():
            ordinary_task.result()
            pytest.fail('обычный ход в источник прошёл до коммита rewrite: lock источника не взят')
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SELECT count(*) AS count FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            row = await cur.fetchone()
            assert row is not None
            if int(row['count']) > 0:
                return
        await asyncio.sleep(0.02)
    pytest.fail('конкурентный ход не встал в ожидание advisory-lock исходного разговора')


class _GatedConversations:
    """Делегат истории, задерживающий commit rewrite после чтения снимка."""

    def __init__(self, inner: Any, *, snapshot_read: asyncio.Event, release: asyncio.Event) -> None:
        self._inner = inner
        self._snapshot_read = snapshot_read
        self._release = release

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def list_messages_up_to(self, conversation_id: str, *, max_seq: int) -> Any:
        messages = await self._inner.list_messages_up_to(conversation_id, max_seq=max_seq)
        if not self._snapshot_read.is_set():
            self._snapshot_read.set()
            await self._release.wait()
        return messages


class _GatedUnitOfWork:
    """Единица работы, удерживающая транзакцию rewrite до явного освобождения."""

    def __init__(
        self,
        inner: Any,
        *,
        snapshot_read: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        self._inner = inner
        self._snapshot_read = snapshot_read
        self._release = release

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        async with self._inner.begin() as tx:
            conversations = cast(
                'ConversationRepositoryPort',
                _GatedConversations(tx.conversations, snapshot_read=self._snapshot_read, release=self._release),
            )
            yield TurnAcceptContext(conversations=conversations, runs=tx.runs, fork_groups=tx.fork_groups)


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


def test_postgres_rewrite_turn_creates_branch_and_guards_source_state(  # noqa: PLR0915 - линейный интеграционный сценарий
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Rewrite создаёт ветку до последней user-реплики; активный run и чужой владелец не мутируют БД."""
    ns = run_namespace
    user = ns.user('rewrite')
    other = ns.user('rewrite-other')
    source = ns.conversation('rewrite-source')
    branch = ns.conversation('rewrite-branch')
    active_source = ns.conversation('rewrite-active-source')
    active_branch = ns.conversation('rewrite-active-branch')
    source_run = ns.run('rewrite-source')
    active_run = ns.run('rewrite-active')
    command = StartForkedTurnCommand(
        user_id=user,
        user_role='user',
        source_conversation_id=source,
        source_run_id=source_run,
        prompt='Исправленный вопрос',
        modes={'agent': _AGENT},
        idempotency_key='rewrite-key-1',
        rewrite_last=True,
    )

    async def _scenario() -> None:  # noqa: PLR0915 - единый сценарий с проверкой БД до/после
        # Пул из одного соединения доказывает, что rewrite читает run на conn транзакции.
        pool = await pg_pool_factory(max_size=1)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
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
            for conversation_id, title in ((active_source, 'Активный источник'),):
                await conversations.upsert(
                    ConversationRecord(
                        conversation_id=conversation_id,
                        user_id=user,
                        thread_id=conversation_id,
                        agent_id=_AGENT,
                        title=title,
                        created_at=_NOW,
                        updated_at=_NOW,
                    ),
                    now=_NOW,
                )
            for message_id, conversation_id, run_id, role, content in (
                (ns.name('rw-m1'), source, ns.run('rw-a'), 'user', 'Первый вопрос'),
                (ns.name('rw-m2'), source, ns.run('rw-a'), 'assistant', 'Первый ответ'),
                (ns.name('rw-m3'), source, source_run, 'user', 'Второй вопрос'),
                (ns.name('rw-m4'), source, source_run, 'assistant', 'Финальный ответ'),
                (ns.name('rw-active-m1'), active_source, active_run, 'user', 'Активный вопрос'),
            ):
                await conversations.append(
                    MessageRecord(
                        conversation_id=conversation_id,
                        message_id=message_id,
                        run_id=run_id,
                        role=role,
                        content=content,
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            await runs.create(
                RunRecord(
                    run_id=source_run,
                    conversation_id=source,
                    thread_id=source,
                    user_id=user,
                    agent_id=_AGENT,
                    status=RunStatus.COMPLETED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await runs.create(
                RunRecord(
                    run_id=active_run,
                    conversation_id=active_source,
                    thread_id=active_source,
                    user_id=user,
                    agent_id=_AGENT,
                    status=RunStatus.RUNNING,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            registry = AgentRegistry()
            registry.register(_spec())

            def _use_case(branch_id: str) -> StartForkedTurnUseCase:
                return StartForkedTurnUseCase(
                    selection=ResolveAgentSelectionUseCase(registry=registry),
                    runs=RunCoordinator(runs=runs, events=PostgresRunEventStore(pool=pool), clock=lambda: _NOW),
                    execution_mode='worker',
                    unit_of_work=PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs),
                    history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
                    conversations=conversations,
                    id_factory=lambda: branch_id,
                    clock=lambda: _NOW,
                )

            use_case = _use_case(branch)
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
                        idempotency_key='rewrite-key-1',
                        rewrite_last=True,
                    )
                )
            fork = await conversations.get_fork(branch)
            branch_messages = await conversations.list_messages(branch, limit=10)
            source_messages = await conversations.list_messages(source, limit=10)
            stored_run = await runs.get(accepted.run_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS count FROM app.conversations WHERE user_id = %s', (user,))
                row = await cur.fetchone()
                assert row is not None
                conversations_before = int(row['count'])
                await cur.execute('SELECT count(*) AS count FROM app.runs WHERE user_id = %s', (user,))
                run_row = await cur.fetchone()
                assert run_row is not None
                runs_before = int(run_row['count'])

            with pytest.raises(BusyError):
                await _use_case(active_branch).execute(
                    StartForkedTurnCommand(
                        user_id=user,
                        user_role='user',
                        source_conversation_id=active_source,
                        source_run_id=active_run,
                        prompt='Исправленный активный вопрос',
                        modes={'agent': _AGENT},
                        idempotency_key='rewrite-active-key',
                        rewrite_last=True,
                    )
                )
            with pytest.raises(ForbiddenError):
                await _use_case(ns.conversation('rewrite-foreign')).execute(
                    StartForkedTurnCommand(
                        user_id=other,
                        user_role='user',
                        source_conversation_id=source,
                        source_run_id=source_run,
                        prompt='Чужой вопрос',
                        modes={'agent': _AGENT},
                        idempotency_key='rewrite-foreign-key',
                        rewrite_last=True,
                    )
                )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT count(*) AS count FROM app.conversations WHERE user_id = %s', (user,))
                row = await cur.fetchone()
                assert row is not None
                conversations_after = int(row['count'])
                await cur.execute('SELECT count(*) AS count FROM app.runs WHERE user_id = %s', (user,))
                run_row = await cur.fetchone()
                assert run_row is not None
                runs_after = int(run_row['count'])
                await cur.execute('SELECT count(*) AS count FROM app.conversations WHERE user_id = %s', (other,))
                other_row = await cur.fetchone()
                assert other_row is not None
                other_conversations = int(other_row['count'])
            active_fork = await conversations.get_fork(active_branch)
            active_messages = await conversations.list_messages(active_source, limit=10)
            source_messages_after = await conversations.list_messages(source, limit=10)
        finally:
            await pool.close()

        assert accepted.conversation_id == branch
        assert accepted.thread_id == branch
        assert repeated.run_id == accepted.run_id
        assert stored_run is not None
        assert stored_run.status is RunStatus.ACCEPTED
        assert fork is not None
        assert fork.source_conversation_id == source
        assert fork.source_run_id == source_run
        assert fork.source_title == 'Исходный разговор'
        assert fork.source_excerpt == 'Второй вопрос'
        assert fork.context_messages == (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))
        assert fork.message_count == 2
        assert fork.run_id == accepted.run_id
        assert fork.idempotency_key == 'rewrite-key-1'
        assert [(item.role, item.content) for item in branch_messages] == [('user', 'Исправленный вопрос')]
        assert [(item.role, item.content) for item in source_messages] == [
            ('user', 'Первый вопрос'),
            ('assistant', 'Первый ответ'),
            ('user', 'Второй вопрос'),
            ('assistant', 'Финальный ответ'),
        ]
        assert [(item.role, item.content) for item in source_messages_after] == [
            (item.role, item.content) for item in source_messages
        ]
        assert active_fork is None
        assert [(item.role, item.content) for item in active_messages] == [('user', 'Активный вопрос')]
        assert conversations_after == conversations_before
        assert runs_after == runs_before
        assert other_conversations == 0

    selector_run(_scenario())


def test_postgres_rewrite_serializes_against_concurrent_source_accept(  # noqa: PLR0915 - единый concurrency-сценарий
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Rewrite держит advisory-lock источника от снимка до коммита: обычный ход ждёт."""
    ns = run_namespace
    user = ns.user('rewrite-lock')
    source = ns.conversation('rewrite-lock-source')
    branch = ns.conversation('rewrite-lock-branch')
    source_run = ns.run('rewrite-lock-source')
    ordinary_run = ns.run('rewrite-lock-ordinary')
    rewrite_command = StartForkedTurnCommand(
        user_id=user,
        user_role='user',
        source_conversation_id=source,
        source_run_id=source_run,
        prompt='Исправленный последний вопрос',
        modes={'agent': _AGENT},
        idempotency_key='rewrite-lock-key',
        rewrite_last=True,
    )

    async def _scenario() -> None:
        snapshot_read = asyncio.Event()
        release = asyncio.Event()
        tasks: list[asyncio.Task[Any]] = []
        pool = await pg_pool_factory(max_size=4)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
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
                (ns.name('lock-m1'), ns.run('lock-a'), 'user', 'Первый вопрос'),
                (ns.name('lock-m2'), ns.run('lock-a'), 'assistant', 'Первый ответ'),
                (ns.name('lock-m3'), source_run, 'user', 'Второй вопрос'),
                (ns.name('lock-m4'), source_run, 'assistant', 'Финальный ответ'),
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
            await runs.create(
                RunRecord(
                    run_id=source_run,
                    conversation_id=source,
                    thread_id=source,
                    user_id=user,
                    agent_id=_AGENT,
                    status=RunStatus.COMPLETED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            registry = AgentRegistry()
            registry.register(_spec())
            rewrite = StartForkedTurnUseCase(
                selection=ResolveAgentSelectionUseCase(registry=registry),
                runs=RunCoordinator(runs=runs, events=PostgresRunEventStore(pool=pool), clock=lambda: _NOW),
                execution_mode='worker',
                unit_of_work=_GatedUnitOfWork(
                    PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs),
                    snapshot_read=snapshot_read,
                    release=release,
                ),
                history=ConversationHistoryService(conversations=conversations, clock=lambda: _NOW),
                conversations=conversations,
                id_factory=lambda: branch,
                clock=lambda: _NOW,
            )
            ordinary_started = asyncio.Event()

            async def _ordinary_accept() -> RunRecord:
                ordinary = RunRecord(
                    run_id=ordinary_run,
                    conversation_id=source,
                    thread_id=source,
                    user_id=user,
                    agent_id=_AGENT,
                    status=RunStatus.ACCEPTED,
                    idempotency_key='rewrite-lock-ordinary-key',
                    created_at=_NOW,
                    updated_at=_NOW,
                )
                async with PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs).begin() as tx:
                    ordinary_started.set()
                    stored, created = await tx.runs.accept_with_input(
                        run=ordinary,
                        prompt='Новый вопрос пользователя',
                    )
                    assert created is True
                    await tx.conversations.append(
                        MessageRecord(
                            conversation_id=source,
                            message_id=ns.name('lock-new-user'),
                            run_id=ordinary_run,
                            role='user',
                            content='Новый вопрос пользователя',
                            created_at=_NOW,
                        ),
                        now=_NOW,
                    )
                    return stored

            rewrite_task = asyncio.create_task(rewrite.execute(rewrite_command))
            tasks.append(rewrite_task)
            await asyncio.wait_for(snapshot_read.wait(), timeout=5)
            ordinary_task = asyncio.create_task(_ordinary_accept())
            tasks.append(ordinary_task)
            await asyncio.wait_for(ordinary_started.wait(), timeout=5)
            await _wait_for_blocked_accept(pool=pool, ordinary_task=ordinary_task)
            assert not ordinary_task.done()
            release.set()
            accepted, stored_ordinary = await asyncio.gather(rewrite_task, ordinary_task)
            fork = await conversations.get_fork(branch)
            source_messages = await conversations.list_messages(source, limit=10)
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await pool.close()

        assert accepted.conversation_id == branch
        assert stored_ordinary.run_id == ordinary_run
        assert stored_ordinary.status is RunStatus.ACCEPTED
        assert fork is not None
        assert fork.source_excerpt == 'Второй вопрос'
        assert fork.context_messages == (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))
        assert [(item.role, item.content) for item in source_messages] == [
            ('user', 'Первый вопрос'),
            ('assistant', 'Первый ответ'),
            ('user', 'Второй вопрос'),
            ('assistant', 'Финальный ответ'),
            ('user', 'Новый вопрос пользователя'),
        ]

    selector_run(_scenario())
