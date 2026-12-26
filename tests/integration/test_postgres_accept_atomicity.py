# ruff: noqa: S106 - тестовые ссылки не являются секретами
"""Атомарное принятие запуска и fingerprint идемпотентной команды на PostgreSQL.

Проверяется то, чего не видно в unit-тестах: run и `app.run_inputs` появляются
одной транзакцией, повтор не перезаписывает вход, а тот же ключ с другим
содержимым даёт типизированный конфликт без изменения БД. Конкурентные сценарии
используют независимые пулы и `asyncio.Barrier`.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from psycopg import AsyncConnection

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.dto import ConversationRecord
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import (
    BusyError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    TurnAcceptWriteError,
)
from src.application.events import RunStatus
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.runs.ports import TurnAcceptContext
from src.application.runs.turn import AcceptTurnUseCase, command_fingerprint
from src.application.secrets.dto import RunSecretRef
from src.application.shared.dto import SubmitTurnCommand
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
    PostgresTurnAcceptUnitOfWork,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

    from src.application.conversations.ports import ConversationRepositoryPort

_AGENT = 'assistant'
_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
_LEASE_SECONDS = 30.0
_REF = RunSecretRef(secret_id='secret-late', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить объекты namespace после теста (события и входы уходят каскадом)."""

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


async def _open_coordinator(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
) -> tuple[AsyncConnectionPool[Any], RunCoordinator]:
    """Собрать независимый пул и координатор с фиксированными часами."""
    pool = await pg_pool_factory(max_size=1)
    coordinator = RunCoordinator(
        runs=PostgresRunRepository(pool=pool),
        events=PostgresRunEventStore(pool=pool),
        clock=lambda: _NOW,
        lease_seconds=_LEASE_SECONDS,
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return pool, coordinator


def _record(*, run_id: str, conversation: str, user: str, key: str) -> RunRecord:
    """Запись запуска для прямого вызова атомарного порта."""
    return RunRecord(
        run_id=run_id,
        conversation_id=conversation,
        thread_id=conversation,
        user_id=user,
        agent_id='agent',
        idempotency_key=key,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _count(pool: AsyncConnectionPool[Any], sql: str, params: tuple[Any, ...]) -> int:
    """Выполнить `SELECT count(*)` и вернуть число."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, params)
        row = await cur.fetchone()
    return int(row['n']) if row is not None else 0


def test_accept_with_empty_prompt_rolls_back_the_run(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сбой вставки входа откатывает и запуск: состояния «run без input» нет."""
    ns = run_namespace
    conversation = ns.conversation('atomic')
    user = ns.user('a')
    run_id = ns.run('atomic')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int]:
        pool = await pg_pool_factory(max_size=1)
        try:
            repository = PostgresRunRepository(pool=pool)
            with pytest.raises(InvalidCommandError):
                await repository.accept_with_input(
                    run=_record(run_id=run_id, conversation=conversation, user=user, key=ns.name('key')),
                    prompt='',
                    fingerprint='fp-empty',
                )
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE run_id = %s', (run_id,))
            inputs = await _count(pool, 'SELECT count(*) AS n FROM app.run_inputs WHERE run_id = %s', (run_id,))
            return runs, inputs
        finally:
            await pool.close()

    runs, inputs = selector_run(_scenario())

    assert runs == 0
    assert inputs == 0


def test_retry_same_key_and_fingerprint_returns_existing_input(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор с тем же fingerprint возвращает исходный run и не перезаписывает prompt."""
    ns = run_namespace
    conversation = ns.conversation('retry')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, str, str | None, tuple[RunSecretRef, ...], int, int]:
        pool, coordinator = await _open_coordinator(pg_pool_factory)
        try:
            first = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user,
                agent_id='agent',
                idempotency_key=key,
                run_id=ns.run('retry-1'),
                prompt='первый ход',
                fingerprint='fp-1',
            )
            second = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user,
                agent_id='agent',
                idempotency_key=key,
                run_id=ns.run('retry-2'),
                prompt='второй ход',
                secret_refs=(_REF,),
                fingerprint='fp-1',
            )
            prompt = await coordinator.input_for(first.run_id)
            secret_refs = await coordinator.secret_refs_for(first.run_id)
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            inputs = await _count(pool, 'SELECT count(*) AS n FROM app.run_inputs WHERE run_id = %s', (first.run_id,))
            return first.run_id, second.run_id, prompt, secret_refs, runs, inputs
        finally:
            await pool.close()

    first_id, second_id, prompt, secret_refs, runs, inputs = selector_run(_scenario())

    assert first_id == second_id
    assert prompt == 'первый ход'
    assert secret_refs == (_REF,)
    assert runs == 1
    assert inputs == 1


def test_same_key_with_different_fingerprint_conflicts_without_db_change(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Другой fingerprint при том же ключе — конфликт; БД сохраняет исходный run и вход."""
    ns = run_namespace
    conversation = ns.conversation('conflict')
    user = ns.user('a')
    key = ns.name('key')
    first_run = ns.run('conflict-1')
    second_run = ns.run('conflict-2')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str | None, str | None, str | None, int, int]:
        pool, coordinator = await _open_coordinator(pg_pool_factory)
        try:
            first = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user,
                agent_id='agent',
                idempotency_key=key,
                run_id=first_run,
                prompt='первый ход',
                fingerprint='fp-1',
            )
            with pytest.raises(IdempotencyConflictError):
                await coordinator.accept(
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=user,
                    agent_id='agent',
                    idempotency_key=key,
                    run_id=second_run,
                    prompt='второй ход',
                    fingerprint='fp-2',
                )
            stored_run = await coordinator.get(first.run_id)
            prompt = await coordinator.input_for(first.run_id)
            stored_second = await coordinator.get(second_run)
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT command_fingerprint FROM app.runs WHERE run_id = %s', (first.run_id,))
                fingerprint = (await cur.fetchone())['command_fingerprint']
            return (  # ty: ignore[unsound-return]  # строки БД не типизированы
                stored_run.idempotency_key if stored_run is not None else None,
                prompt,
                stored_second.run_id if stored_second is not None else None,
                runs,
                fingerprint,
            )
        finally:
            await pool.close()

    idempotency_key, prompt, second_id, runs, fingerprint = selector_run(_scenario())

    assert idempotency_key == key
    assert prompt == 'первый ход'
    assert second_id is None
    assert runs == 1
    assert fingerprint == 'fp-1'


def test_concurrent_same_key_and_content_has_one_winner(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Две конкурентные доставки одной команды создают один run и один input."""
    ns = run_namespace
    conversation = ns.conversation('race-same')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[list[str], int, int, str | None]:
        first_pool, first = await _open_coordinator(pg_pool_factory)
        second_pool, second = await _open_coordinator(pg_pool_factory)
        try:
            barrier = asyncio.Barrier(2)

            async def _accept(coordinator: RunCoordinator, run_id: str) -> str:
                await barrier.wait()
                record = await coordinator.accept(
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=user,
                    agent_id='agent',
                    idempotency_key=key,
                    run_id=run_id,
                    prompt='один и тот же ход',
                    fingerprint='fp-same',
                )
                return record.run_id

            results = await asyncio.gather(
                _accept(first, ns.run('same-1')),
                _accept(second, ns.run('same-2')),
            )
            runs = await _count(
                first_pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,)
            )
            inputs = await _count(
                first_pool,
                'SELECT count(*) AS n FROM app.run_inputs WHERE run_id = %s',
                (results[0],),
            )
            prompt = await first.input_for(results[0])
            return list(results), runs, inputs, prompt
        finally:
            await first_pool.close()
            await second_pool.close()

    run_ids, runs, inputs, prompt = selector_run(_scenario())

    assert run_ids[0] == run_ids[1]
    assert runs == 1
    assert inputs == 1
    assert prompt == 'один и тот же ход'


def test_concurrent_same_key_different_content_yields_one_conflict(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """При разных fingerprint один запуск побеждает, второй получает конфликт."""
    ns = run_namespace
    conversation = ns.conversation('race-conflict')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[list[Any], int, int]:
        first_pool, first = await _open_coordinator(pg_pool_factory)
        second_pool, second = await _open_coordinator(pg_pool_factory)
        try:
            barrier = asyncio.Barrier(2)

            async def _accept(coordinator: RunCoordinator, run_id: str, prompt: str, fingerprint: str) -> Any:
                await barrier.wait()
                try:
                    record = await coordinator.accept(
                        conversation_id=conversation,
                        thread_id=conversation,
                        user_id=user,
                        agent_id='agent',
                        idempotency_key=key,
                        run_id=run_id,
                        prompt=prompt,
                        fingerprint=fingerprint,
                    )
                except IdempotencyConflictError as exc:
                    return exc
                return record

            results = await asyncio.gather(
                _accept(first, ns.run('conflict-a'), 'вопрос A', 'fp-a'),
                _accept(second, ns.run('conflict-b'), 'вопрос B', 'fp-b'),
            )
            runs = await _count(
                first_pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,)
            )
            inputs = await _count(
                first_pool,
                'SELECT count(*) AS n FROM app.run_inputs WHERE run_id LIKE %s',
                (ns.like,),
            )
            return list(results), runs, inputs
        finally:
            await first_pool.close()
            await second_pool.close()

    results, runs, inputs = selector_run(_scenario())

    conflicts = [item for item in results if isinstance(item, IdempotencyConflictError)]
    records = [item for item in results if isinstance(item, RunRecord)]
    assert len(conflicts) == 1
    assert len(records) == 1
    assert runs == 1
    assert inputs == 1


class _SignalingRunRepository(PostgresRunRepository):
    """Репозиторий, сигналящий о входе в блокирующий `accept_with_input`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any], entered: asyncio.Event) -> None:
        super().__init__(pool=pool)
        self._entered = entered

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> tuple[RunRecord, bool]:
        """Отметить вход в ожидание блокировки и выполнить запись."""
        self._entered.set()
        return await super().accept_with_input(
            run=run,
            prompt=prompt,
            secret_refs=secret_refs,
            fingerprint=fingerprint,
            conn=conn,
        )


def test_repeat_during_claim_returns_current_status(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор, попавший в окно claim, возвращает `running`, а не устаревший `accepted`.

    `FOR SHARE` держит строку, не меняя её версию: INSERT повтора проходит
    key-share проверку, а чтение под `FOR UPDATE` ждёт. Claim в той же
    транзакции меняет статус на `running`; повтор обязан вернуть зафиксированное
    состояние, а не снимок, прочитанный до блокировки.
    """
    ns = run_namespace
    conversation = ns.conversation('claim-race')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> RunStatus:
        pool = await pg_pool_factory(max_size=1)
        entered = asyncio.Event()
        coordinator = RunCoordinator(
            runs=_SignalingRunRepository(pool=pool, entered=entered),
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: _NOW,
            lease_seconds=_LEASE_SECONDS,
            finalizer=PostgresRunFinalizer(pool=pool),
        )
        try:
            first = await coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=user,
                agent_id='agent',
                idempotency_key=key,
                run_id=ns.run('claim-race-1'),
                prompt='вопрос',
                fingerprint='fp-1',
            )
            claimer = await AsyncConnection.connect(test_dsn, autocommit=False)
            try:
                async with claimer.cursor() as cur:
                    await cur.execute(
                        'SELECT run_id FROM app.runs WHERE run_id = %s FOR SHARE',
                        (first.run_id,),
                    )
                repeat = asyncio.create_task(
                    coordinator.accept(
                        conversation_id=conversation,
                        thread_id=conversation,
                        user_id=user,
                        agent_id='agent',
                        idempotency_key=key,
                        run_id=ns.run('claim-race-2'),
                        prompt='вопрос',
                        secret_refs=(_REF,),
                        fingerprint='fp-1',
                    )
                )
                await asyncio.wait_for(entered.wait(), timeout=5.0)
                assert not repeat.done(), 'повтор должен ждать блокировку строки'
                async with claimer.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE app.runs
                           SET status = 'running',
                               leased_by = 'worker-race',
                               lease_expires_at = NOW() + INTERVAL '30 seconds'
                         WHERE run_id = %s
                        """,
                        (first.run_id,),
                    )
                await claimer.commit()
                record = await repeat
                return record.status
            finally:
                await claimer.close()
        finally:
            await pool.close()

    status = selector_run(_scenario())

    assert status is RunStatus.RUNNING


class _Resolver:
    """Детерминированный вывод несекретных имён ключей."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self._names = names

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        del user_id, provider
        return self._names


class _FailingConversations:
    """Делегат истории, падающий на `append` после реального `upsert`."""

    def __init__(self, inner: ConversationRepositoryPort) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def append(self, message: Any, *, now: datetime) -> Any:
        del message, now
        raise RuntimeError('append failed')


class _FailingUoW:
    """Единица работы, чья транзакция падает на записи сообщения."""

    def __init__(self, inner: PostgresTurnAcceptUnitOfWork) -> None:
        self._inner = inner

    @asynccontextmanager
    async def begin(self) -> AsyncGenerator[TurnAcceptContext]:
        async with self._inner.begin() as tx:
            yield TurnAcceptContext(
                conversations=cast('ConversationRepositoryPort', _FailingConversations(tx.conversations)),
                runs=tx.runs,
            )


def _selection() -> ResolveAgentSelectionUseCase:
    registry = AgentRegistry()
    registry.register(
        AgentSpec(
            name=_AGENT,
            system_prompt='x',
            provider='ollama',
            capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
        )
    )
    return ResolveAgentSelectionUseCase(registry=registry)


def _command(*, conversation: str, user: str, key: str) -> SubmitTurnCommand:
    return SubmitTurnCommand(
        user_id=user,
        user_role='user',
        conversation_id=conversation,
        thread_id=conversation,
        prompt='Разбери задачу',
        modes={'agent': _AGENT},
        idempotency_key=key,
    )


def _open_acceptor(
    pool: AsyncConnectionPool[Any],
    *,
    credentials: Any | None = None,
    uow: Any | None = None,
) -> tuple[
    AcceptTurnUseCase,
    RunCoordinator,
    PostgresConversationRepository,
    ConversationHistoryService,
    PostgresRunRepository,
    Any,
]:
    """Собрать приём хода поверх транзакции PostgreSQL."""
    conversations = PostgresConversationRepository(pool=pool)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    runs = PostgresRunRepository(pool=pool)
    coordinator = RunCoordinator(
        runs=runs,
        events=PostgresRunEventStore(pool=pool),
        clock=lambda: _NOW,
        lease_seconds=_LEASE_SECONDS,
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    unit_of_work = uow or PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs)
    use_case = AcceptTurnUseCase(
        selection=_selection(),
        runs=coordinator,
        execution_mode='worker',
        unit_of_work=unit_of_work,
        history=history,
        conversations=conversations,
        credentials=credentials,
    )
    return use_case, coordinator, conversations, history, runs, unit_of_work


def test_history_failure_rolls_back_run_input_and_conversation(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сбой записи хода откатывает запуск, вход, сообщение и разговор."""
    ns = run_namespace
    conversation = ns.conversation('atomic')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int, int, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            _use_case, coordinator, conversations, history, _runs, uow = _open_acceptor(pool)
            failing = AcceptTurnUseCase(
                selection=_selection(),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=_FailingUoW(uow),
                history=history,
                conversations=conversations,
            )
            with pytest.raises(TurnAcceptWriteError):
                await failing.execute(_command(conversation=conversation, user=user, key=key))
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            inputs = await _count(
                pool,
                'SELECT count(*) AS n FROM app.run_inputs AS i JOIN app.runs AS r ON r.run_id = i.run_id '
                'WHERE r.conversation_id = %s',
                (conversation,),
            )
            messages = await _count(
                pool, 'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s', (conversation,)
            )
            stored_conversations = await _count(
                pool, 'SELECT count(*) AS n FROM app.conversations WHERE conversation_id = %s', (conversation,)
            )
            return runs, inputs, messages, stored_conversations
        finally:
            await pool.close()

    counts = selector_run(_scenario())

    assert counts == (0, 0, 0, 0)


def test_retry_same_key_after_history_failure_creates_one_run_and_one_message(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор тем же ключом после отказа даёт один запуск, вход и сообщение."""
    ns = run_namespace
    conversation = ns.conversation('retry-atomic')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)
    command = _command(conversation=conversation, user=user, key=key)

    async def _scenario() -> tuple[int, int, int, int, str | None, str | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            _use_case, coordinator, conversations, history, _runs, uow = _open_acceptor(pool)
            failing = AcceptTurnUseCase(
                selection=_selection(),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=_FailingUoW(uow),
                history=history,
                conversations=conversations,
            )
            with pytest.raises(TurnAcceptWriteError):
                await failing.execute(command)
            retry = AcceptTurnUseCase(
                selection=_selection(),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=uow,
                history=history,
                conversations=conversations,
            )
            record = await retry.execute(command)
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            inputs = await _count(pool, 'SELECT count(*) AS n FROM app.run_inputs WHERE run_id = %s', (record.run_id,))
            messages = await _count(
                pool, 'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s', (conversation,)
            )
            stored_conversations = await _count(
                pool, 'SELECT count(*) AS n FROM app.conversations WHERE conversation_id = %s', (conversation,)
            )
            prompt = await coordinator.input_for(record.run_id)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT command_fingerprint FROM app.runs WHERE run_id = %s', (record.run_id,))
                fingerprint = (await cur.fetchone())['command_fingerprint']
            return runs, inputs, messages, stored_conversations, prompt, fingerprint  # ty: ignore[unsound-return]  # строки БД не типизированы
        finally:
            await pool.close()

    runs, inputs, messages, stored_conversations, prompt, fingerprint = selector_run(_scenario())

    assert runs == 1
    assert inputs == 1
    assert messages == 1
    assert stored_conversations == 1
    assert prompt == 'Разбери задачу'
    assert fingerprint == command_fingerprint(command, agent_id=_AGENT)


def test_concurrent_accepts_with_different_keys_leave_no_loser_history(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Гонка разных ключей: один `BusyError`, без осаждённой истории проигравшего."""
    ns = run_namespace
    conversation = ns.conversation('race-atomic')
    user = ns.user('a')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[list[Any], int, int, int, int]:
        first_pool = await pg_pool_factory(max_size=2)
        second_pool = await pg_pool_factory(max_size=2)
        try:
            first_use_case, _c1, _v1, _h1, _r1, _u1 = _open_acceptor(first_pool)
            second_use_case, _c2, _v2, _h2, _r2, _u2 = _open_acceptor(second_pool)
            barrier = asyncio.Barrier(2)

            async def _accept(use_case: AcceptTurnUseCase, key: str) -> Any:
                await barrier.wait()
                try:
                    return await use_case.execute(_command(conversation=conversation, user=user, key=key))
                except BusyError as exc:
                    return exc

            results = await asyncio.gather(
                _accept(first_use_case, ns.name('key-a')),
                _accept(second_use_case, ns.name('key-b')),
            )
            runs = await _count(
                first_pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,)
            )
            inputs = await _count(
                first_pool,
                'SELECT count(*) AS n FROM app.run_inputs AS i JOIN app.runs AS r ON r.run_id = i.run_id '
                'WHERE r.conversation_id = %s',
                (conversation,),
            )
            messages = await _count(
                first_pool, 'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s', (conversation,)
            )
            stored_conversations = await _count(
                first_pool, 'SELECT count(*) AS n FROM app.conversations WHERE conversation_id = %s', (conversation,)
            )
            return list(results), runs, inputs, messages, stored_conversations
        finally:
            await first_pool.close()
            await second_pool.close()

    results, runs, inputs, messages, stored_conversations = selector_run(_scenario())

    conflicts = [item for item in results if isinstance(item, BusyError)]
    records = [item for item in results if isinstance(item, RunRecord)]
    assert len(conflicts) == 1
    assert len(records) == 1
    assert runs == 1
    assert inputs == 1
    assert messages == 1
    assert stored_conversations == 1


def test_required_credentials_persist_and_survive_terminal_status(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Имена ключей переживают терминальный статус: колонка в `app.runs`, не во входе."""
    ns = run_namespace
    conversation = ns.conversation('credentials')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str, ...]:
        pool = await pg_pool_factory(max_size=2)
        try:
            use_case, coordinator, _conversations, _history, runs, _uow = _open_acceptor(
                pool, credentials=_Resolver(('llm:opencode', 'mcp:srv-1'))
            )
            record = await use_case.execute(_command(conversation=conversation, user=user, key=key))
            await coordinator.claim(record.run_id, worker_id='worker-a')
            await coordinator.finish(record.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
            await coordinator.drop_input(record.run_id)
            stored = await runs.get(record.run_id)
            return stored.required_credentials if stored is not None else ('missing',)
        finally:
            await pool.close()

    credentials = selector_run(_scenario())

    assert credentials == ('llm:opencode', 'mcp:srv-1')


def test_tombstoned_conversation_accept_writes_no_history(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Ход из удалённого разговора не создаёт ни запуск, ни вход, ни сообщение."""
    ns = run_namespace
    conversation = ns.conversation('tombstone')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            use_case, _coordinator, conversations, _history, _runs, _uow = _open_acceptor(pool)
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=conversation,
                    user_id=user,
                    thread_id=conversation,
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            await conversations.delete(conversation_id=conversation, user_id=user, now=_NOW)
            with pytest.raises(NotFoundError):
                await use_case.execute(_command(conversation=conversation, user=user, key=key))
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            inputs = await _count(
                pool,
                'SELECT count(*) AS n FROM app.run_inputs AS i JOIN app.runs AS r ON r.run_id = i.run_id '
                'WHERE r.conversation_id = %s',
                (conversation,),
            )
            messages = await _count(
                pool, 'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s', (conversation,)
            )
            return runs, inputs, messages
        finally:
            await pool.close()

    runs, inputs, messages = selector_run(_scenario())

    assert (runs, inputs, messages) == (0, 0, 0)


def test_repeat_same_key_returns_same_required_credentials(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор ключа возвращает тот же запуск с теми же именами ключей, без второго."""
    ns = run_namespace
    conversation = ns.conversation('credentials-repeat')
    user = ns.user('a')
    key = ns.name('key')
    _register_cleanup(cleanup_registry, ns)
    command = _command(conversation=conversation, user=user, key=key)

    async def _scenario() -> tuple[str, str, tuple[str, ...], tuple[str, ...], int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            use_case, _coordinator, _conversations, _history, _runs, _uow = _open_acceptor(
                pool, credentials=_Resolver(('llm:opencode', 'mcp:srv-1'))
            )
            first = await use_case.execute(command)
            repeat = await use_case.execute(command)
            runs = await _count(pool, 'SELECT count(*) AS n FROM app.runs WHERE conversation_id = %s', (conversation,))
            return first.run_id, repeat.run_id, first.required_credentials, repeat.required_credentials, runs
        finally:
            await pool.close()

    first_id, repeat_id, first_names, repeat_names, runs = selector_run(_scenario())

    assert first_id == repeat_id
    assert first_names == repeat_names == ('llm:opencode', 'mcp:srv-1')
    assert runs == 1


def test_required_credentials_do_not_leak_between_runs(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Имена ключей принадлежат своему запуску: второй user/run их не наследует."""
    ns = run_namespace
    first_conversation = ns.conversation('credentials-a')
    second_conversation = ns.conversation('credentials-b')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[tuple[str, ...], tuple[str, ...]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            first_use_case, *_first_stack = _open_acceptor(pool, credentials=_Resolver(('llm:mistral',)))
            second_use_case, *_second_stack = _open_acceptor(pool, credentials=_Resolver(('mcp:srv-b',)))
            first = await first_use_case.execute(
                _command(conversation=first_conversation, user=ns.user('a'), key=ns.name('key-a'))
            )
            second = await second_use_case.execute(
                _command(conversation=second_conversation, user=ns.user('b'), key=ns.name('key-b'))
            )
            return first.required_credentials, second.required_credentials
        finally:
            await pool.close()

    first_names, second_names = selector_run(_scenario())

    assert first_names == ('llm:mistral',)
    assert second_names == ('mcp:srv-b',)
