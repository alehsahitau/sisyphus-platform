"""Гарантии единственности ролей worker'а.

`app.runs` и `app.memory_jobs` защищены lease, но lease не делает side effects
идемпотентными. Пока роль не масштабируется, второй процесс обязан не стартовать.

Блокировка — session-level advisory lock PostgreSQL на **отдельном прямом
соединении**, а не на общем пуле: в transaction mode PgBouncer session-level
lock ненадёжен. Соединение живёт ровно столько, сколько живёт процесс; падение
освобождает lock автоматически.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

__all__ = [
    'MEMORY_WORKER_LOCK_KEY',
    'WORKER_LOCK_KEY',
    'single_memory_worker_lock',
    'single_worker_lock',
]

_log = get_logger(__name__)

#: Ключ в пространстве `maintenance` (11–14 заняты retention-функциями).
WORKER_LOCK_KEY = (72401, 21)

#: Отдельный ключ extraction: memory-worker не делит lock с run-worker.
MEMORY_WORKER_LOCK_KEY = (72401, 22)


async def _connect(conninfo: str) -> Any:
    """Открыть отдельное автокоммит-соединение с `dict_row`."""
    # Generic `Row` у classmethod `connect` по умолчанию TupleRow, поэтому dict_row
    # не проходит статическую проверку; runtime возвращает строки по именам колонок.
    return await AsyncConnection.connect(
        conninfo,
        autocommit=True,
        row_factory=dict_row,  # ty: ignore[invalid-argument-type]
    )


@asynccontextmanager
async def _single_lock(conninfo: str, key: tuple[int, int]) -> AsyncGenerator[bool]:
    """Захватить advisory lock на отдельном соединении."""
    conn = await _connect(conninfo)
    try:
        async with conn.cursor() as cur:
            # Пул/соединение с `dict_row`: значение читается по имени колонки.
            await cur.execute('SELECT pg_try_advisory_lock(%s, %s) AS acquired', key)
            row: Any = await cur.fetchone()
            acquired = bool(row and row['acquired'])
        lock_key = f'{key[0]}:{key[1]}'
        if acquired:
            _log.info('advisory lock worker-а захвачен', extra={'lock_key': lock_key})
        else:
            _log.warning('advisory lock worker-а занят другим процессом', extra={'lock_key': lock_key})
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    async with conn.cursor() as cur:
                        await cur.execute('SELECT pg_advisory_unlock(%s, %s)', key)
                except Exception as exc:  # noqa: BLE001 - lock освободится закрытием соединения
                    _log.warning(
                        'advisory lock worker-а не освобождён явно',
                        extra={'lock_key': lock_key, 'error_type': type(exc).__name__},
                        exc_info=True,
                    )
    finally:
        try:
            await conn.close()
        except Exception as exc:  # noqa: BLE001 - закрытие не должно подменять исход
            _log.warning('соединение advisory lock не закрыто', extra={'error_type': type(exc).__name__})


@asynccontextmanager
async def single_worker_lock(conninfo: str) -> AsyncGenerator[bool]:
    """Захватить право быть единственным run-worker'ом.

    Args:
        conninfo: DSN прямого соединения (не PgBouncer transaction mode).

    Yields:
        `True`, если lock захвачен; `False`, если worker уже запущен.
    """
    async with _single_lock(conninfo, WORKER_LOCK_KEY) as acquired:
        yield acquired


@asynccontextmanager
async def single_memory_worker_lock(conninfo: str) -> AsyncGenerator[bool]:
    """Захватить право быть единственным memory-worker'ом.

    Yields:
        `True`, если lock захвачен; `False`, если memory-worker уже запущен.
    """
    async with _single_lock(conninfo, MEMORY_WORKER_LOCK_KEY) as acquired:
        yield acquired
