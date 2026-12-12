"""Диагностика PostgreSQL для worker-пути: транзакции на ход и вклад fsync.

Замер `perf_bench` показывает «сколько», но не «почему». Этот скрипт отвечает на
два вопроса без изменения конфигурации сервера:

1. Сколько autocommit-транзакций (`xact_commit`) приходится на один ход.
2. Сколько времени даёт отключение синхронной фиксации на уровне соединений пула
   (`options='-c synchronous_commit=off'`) — то есть какая доля времени уходит
   на ожидание fsync.

Запуск: `uv run python -m devtools.audit.perf_db_trace` (нужен локальный PostgreSQL).
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import asyncpg
from devtools.audit import perf as bench
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.application.runs.coordinator import RunCoordinator
from src.infrastructure.persistence import (
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

_SETTINGS = ('synchronous_commit', 'fsync', 'wal_sync_method', 'commit_delay')


async def _xact_commit(connection: asyncpg.Connection) -> int:
    value = await connection.fetchval('SELECT xact_commit FROM pg_stat_database WHERE datname = current_database()')
    return int(value)


async def _settings(connection: asyncpg.Connection) -> dict[str, str]:
    rows = await connection.fetch(
        'SELECT name, setting FROM pg_settings WHERE name = ANY($1::text[])',
        list(_SETTINGS),
    )
    return {str(row['name']): str(row['setting']) for row in rows}


async def _seed(coordinator: RunCoordinator, count: int) -> None:
    """Создать `count` принятых ходов с входом (как это делает UI)."""
    for index in range(count):
        conversation = f'{bench._RUN_PREFIX}trace-{index}'
        record = await coordinator.accept(
            conversation_id=conversation,
            thread_id=conversation,
            user_id='perf-user',
            agent_id='agent',
            run_id=f'{bench._RUN_PREFIX}trace-{index}-{time.perf_counter_ns()}',
        )
        await coordinator.save_input(run_id=record.run_id, prompt='запрос')


async def _drain(options: str, *, count: int) -> tuple[float, int, int]:
    """Один worker обрабатывает `count` ходов; вернуть (мс, транзакции, ходы)."""
    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        conninfo=bench._plain_dsn(),
        min_size=1,
        max_size=2,
        open=False,
        kwargs={'autocommit': True, 'row_factory': dict_row, 'options': options},
    )
    await pool.open(wait=True)
    runs = PostgresRunRepository(pool=pool)
    events = PostgresRunEventStore(pool=pool)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=lambda: datetime.now(tz=UTC),
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    state = {'pool': pool, 'coordinator': coordinator}
    connection = await asyncpg.connect(dsn=bench._plain_dsn())
    try:
        await _seed(coordinator, count)
        before = await _xact_commit(connection)
        started = time.perf_counter()
        processed = await bench._pg_worker_body_factory(1)(state)
        elapsed_ms = (time.perf_counter() - started) * 1000
        after = await _xact_commit(connection)
        return elapsed_ms, after - before, processed
    finally:
        await connection.close()
        await bench._pg_teardown(state)


async def main() -> None:
    """Напечатать настройки, транзакции на ход и сравнение sync on/off."""
    count = bench._WORKER_PG_BATCH
    connection = await asyncpg.connect(dsn=bench._plain_dsn())
    try:
        print('settings', await _settings(connection))
    finally:
        await connection.close()

    elapsed_on, xacts, processed = await _drain('-c synchronous_commit=on', count=count)
    print(f'sync=on : {elapsed_on:.1f} ms, {xacts} транзакций, {processed} ходов')
    print(f'          {xacts / processed:.2f} транзакции/ход, {elapsed_on / processed:.2f} мс/ход')

    elapsed_off, _xacts_off, _processed_off = await _drain('-c synchronous_commit=off', count=count)
    print(f'sync=off: {elapsed_off:.1f} ms, {elapsed_off / count:.2f} мс/ход')
    print(f'доля ожидания fsync: {(1 - elapsed_off / elapsed_on):.0%}')


if __name__ == '__main__':
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
