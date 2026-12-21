"""Единая точка входа parity-проверок: InMemory-двойники и PostgreSQL-адаптеры.

Контракт выбранного среза — **равенство наблюдаемого поведения порта**, а не
«фейк приблизительно похож на прод». Поэтому сценарий пишется один раз и
получает `StorageBundle` нужного бэкенда: ожидания не ветвятся по реализации.

Модуль импортируется из `tests.support.storage`, но тяжёлые зависимости
(composition root, psycopg-пул) подтягиваются внутри фабрики: unit-контур
не должен собирать bootstrap ради одного импорта константы.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from typing import Any

    from psycopg_pool import AsyncConnectionPool

    from src.bootstrap.factories.storage import StorageBundle

__all__ = ['PARITY_BACKENDS', 'ParityBackend', 'parity_storage']

#: Бэкенды parity-пары. Порядок фиксирован: id параметра в отчёте однозначен.
ParityBackend = Literal['memory', 'postgres']

PARITY_BACKENDS: tuple[ParityBackend, ...] = ('memory', 'postgres')


@asynccontextmanager
async def parity_storage(
    backend: ParityBackend,
    *,
    pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]] | None = None,
) -> AsyncGenerator[StorageBundle]:
    """Собрать `StorageBundle` на фейках или на PostgreSQL.

    Args:
        backend: `memory` — тестовые двойники, `postgres` — production-адаптеры.
        pool_factory: Фабрика пула из `tests/integration/conftest.py`; обязательна
            для `postgres` и не нужна для `memory`.

    Raises:
        RuntimeError: Для `postgres` не передана фабрика пула.

    Пул закрывается на выходе: сценарий не оставляет соединений тестовой БД.
    """
    if backend == 'memory':
        from tests.support.container import build_inmemory_storage  # noqa: PLC0415 - тяжёлый composition root не нужен unit-контуру

        yield build_inmemory_storage()
        return
    if pool_factory is None:
        raise RuntimeError('parity-бэкенд postgres требует фабрику пула из integration-conftest.')
    from src.bootstrap.factories.storage import build_postgres_storage  # noqa: PLC0415 - только для DB-параметра

    pool = await pool_factory(max_size=4)
    try:
        yield build_postgres_storage(pool)
    finally:
        await pool.close()
