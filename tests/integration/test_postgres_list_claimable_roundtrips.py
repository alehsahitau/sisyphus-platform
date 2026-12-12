"""PostgreSQL: `list_claimable` не делает отдельный запрос на каждого кандидата.

Тест меряет число SQL-round-trip'ов, а не только результат. `list_claimable`
считает активные запуски одним агрегатом внутри одного `SELECT`, поэтому число
обращений к БД не зависит от количества кандидатных строк. Регрессия — перенос
подсчёта в Python (запрос active-count на каждого кандидата) — проявится ростом
счётчика вместе с числом строк.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from psycopg import AsyncConnection

from src.application.runs.dto import RunRecord
from src.infrastructure.persistence import PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
_MAX_ACTIVE_PER_USER = 5


class _ExecuteCounter:
    """Число вызовов `execute`, которые репозиторий сделал через прокси-пул."""

    def __init__(self) -> None:
        self.executes = 0

    def reset(self) -> None:
        self.executes = 0


class _CountingCursor:
    """Прокси курсора: считает `execute` и передаёт остальное реальному курсору."""

    def __init__(self, cursor: Any, counter: _ExecuteCounter) -> None:
        self._cursor = cursor
        self._counter = counter

    async def execute(self, query: str, params: Any = None, **kwargs: Any) -> Any:
        self._counter.executes += 1
        return await self._cursor.execute(query, params, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class _CursorContext:
    """Контекстный менеджер `conn.cursor()`: отдаёт считающий курсор."""

    def __init__(self, cursor_cm: Any, counter: _ExecuteCounter) -> None:
        self._cursor_cm = cursor_cm
        self._counter = counter

    async def __aenter__(self) -> _CountingCursor:
        return _CountingCursor(await self._cursor_cm.__aenter__(), self._counter)

    async def __aexit__(self, *exc: object) -> Any:
        return await self._cursor_cm.__aexit__(*exc)


class _CountingConnection:
    """Прокси соединения: подменяет только `cursor()`, остальное делегирует."""

    def __init__(self, connection: Any, counter: _ExecuteCounter) -> None:
        self._connection = connection
        self._counter = counter

    def cursor(self, *args: Any, **kwargs: Any) -> _CursorContext:
        return _CursorContext(self._connection.cursor(*args, **kwargs), self._counter)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


class _ConnectionContext:
    """Контекстный менеджер `pool.connection()`: отдаёт считающее соединение."""

    def __init__(self, connection_cm: Any, counter: _ExecuteCounter) -> None:
        self._connection_cm = connection_cm
        self._counter = counter

    async def __aenter__(self) -> _CountingConnection:
        return _CountingConnection(await self._connection_cm.__aenter__(), self._counter)

    async def __aexit__(self, *exc: object) -> Any:
        return await self._connection_cm.__aexit__(*exc)


class _CountingPool:
    """Прокси пула: репозиторий видит его как обычный пул, а мы считаем `execute`.

    Считаются только курсорные `execute` самого репозитория, поэтому служебные
    действия пула (health-check, reset) в число не попадают.
    """

    def __init__(self, pool: AsyncConnectionPool[Any]) -> None:
        self._pool = pool
        self.counter = _ExecuteCounter()

    def connection(self, *args: Any, **kwargs: Any) -> _ConnectionContext:
        return _ConnectionContext(self._pool.connection(*args, **kwargs), self.counter)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски namespace: входные ходы уходят каскадом."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.runs WHERE run_id LIKE %s', (ns.like,))
        finally:
            await connection.close()

    registry.register(_cleanup)


def _run_record(ns: Any, *, prefix: str, index: int) -> RunRecord:
    """Собрать принятый запуск с отдельным разговором под активный-уникальный индекс."""
    conversation_id = ns.name(f'{prefix}-conv-{index:02d}')
    return RunRecord(
        run_id=ns.run(f'{prefix}-{index:02d}'),
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=ns.user(prefix),
        agent_id='assistant',
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _seed(repo: PostgresRunRepository, ns: Any, *, prefix: str, count: int) -> list[str]:
    """Принять `count` кандидатных запусков (с входом) и вернуть их run_id."""
    run_ids: list[str] = []
    for index in range(count):
        run = _run_record(ns, prefix=prefix, index=index)
        await repo.accept_with_input(run=run, prompt=f'ход {index}', fingerprint=f'{prefix}-{index}')
        run_ids.append(run.run_id)
    return run_ids


async def _delete_runs(pool: AsyncConnectionPool[Any], run_ids: list[str]) -> None:
    """Убрать запуски первой фазы, чтобы второй замер шёл по контролируемому набору."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute('DELETE FROM app.runs WHERE run_id = ANY(%s)', (run_ids,))


async def _measure(
    repo: PostgresRunRepository,
    pool: _CountingPool,
    ns: Any,
    *,
    prefix: str,
) -> tuple[int, int]:
    """Вызвать `list_claimable` и вернуть (число `execute`, число своих кандидатов)."""
    pool.counter.reset()
    rows = await repo.list_claimable(now=_NOW, limit=100, max_active_per_user=_MAX_ACTIVE_PER_USER)
    scoped = [run_id for run_id in rows if run_id.startswith(ns.run(prefix))]
    return pool.counter.executes, len(scoped)


def test_list_claimable_roundtrips_independent_of_candidate_count(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Один кандидат и десять кандидатов дают одинаковое число SQL-round-trip'ов."""
    ns = run_namespace
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> dict[str, tuple[int, int]]:
        real_pool = await pg_pool_factory(max_size=2)
        try:
            counting = _CountingPool(real_pool)
            repo = PostgresRunRepository(pool=cast('Any', counting))

            # Arrange: ровно один кандидат в очереди на claim.
            one_ids = await _seed(repo, ns, prefix='one', count=1)
            one = await _measure(repo, counting, ns, prefix='one')
            await _delete_runs(real_pool, one_ids)

            # Arrange: тот же замер, но кандидатов десять.
            await _seed(repo, ns, prefix='ten', count=10)
            ten = await _measure(repo, counting, ns, prefix='ten')
            return {'one': one, 'ten': ten}
        finally:
            await real_pool.close()

    measured = selector_run(_scenario())

    # Assert: результат содержит всех своих кандидатов, но число обращений — одно.
    assert measured['one'] == (1, 1)
    assert measured['ten'] == (1, 10)
    assert measured['one'][0] == measured['ten'][0]
