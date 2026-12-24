"""Жизненный цикл общего пула соединений PostgreSQL для персистентности LangGraph.

Пул `AsyncConnectionPool` принадлежит инфраструктурному слою: LangGraph-checkpointer
и прикладные адаптеры получают уже открытый пул и не управляют его созданием.
"""

from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.agent_core.persistence.schema import LANGGRAPH_SCHEMA
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from src.agent_core.persistence.settings import PersistenceConfig

_log = get_logger(__name__)


def connection_kwargs(*, prepared_statements: bool) -> dict[str, Any]:
    """Собрать kwargs соединения пула.

    `None` отключает server-side prepared statements: это нужно, когда
    PgBouncer в transaction mode не умеет их разделять между клиентами.
    """
    return {
        'autocommit': True,
        'row_factory': dict_row,
        'prepare_threshold': 0 if prepared_statements else None,
    }


def build_async_pool(
    *,
    conninfo: str,
    min_size: int,
    max_size: int,
    timeout: float = 10.0,
    max_idle: float = 300.0,
    max_lifetime: float = 3600.0,
    prepared_statements: bool = True,
) -> AsyncConnectionPool[Any]:
    """Собрать закрытый `AsyncConnectionPool` с едиными kwargs соединения."""
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        max_idle=max_idle,
        max_lifetime=max_lifetime,
        kwargs=connection_kwargs(prepared_statements=prepared_statements),
        open=False,
    )


@asynccontextmanager
async def open_postgres_pool(config: PersistenceConfig) -> AsyncGenerator[AsyncConnectionPool[Any], None]:  # noqa: UP043 - явный send type совместим с Python 3.12
    """Открыть общий пул `AsyncConnectionPool` и закрыть его в любом исходе.

    Пул закрывается и при ошибке `open()`, чтобы повторные попытки не оставляли
    незакрытые пулы. Ошибка закрытия подавляется: исходное исключение не маскируется.

    Args:
        config: Конфигурация персистентности с DSN и параметрами пула.

    Yields:
        Открытый пул соединений.

    Raises:
        ValueError: DSN не задан; ошибка логируется.
        Exception: Ошибка открытия пула; ошибка логируется и пробрасывается.
    """
    try:
        conninfo = config.psycopg_conninfo()
    except ValueError as exc:
        _log.error(
            'конфигурация персистентности PostgreSQL неполна: отсутствует DSN',
            extra={'detail': str(exc)},
        )
        raise

    pool = build_async_pool(
        conninfo=conninfo,
        min_size=config.pool.min_size,
        max_size=config.pool.max_size,
        timeout=config.pool.timeout,
        max_idle=config.pool.max_idle,
        max_lifetime=config.pool.max_lifetime,
        prepared_statements=config.pool.prepared_statements,
    )

    opened = False
    try:
        try:
            await pool.open(wait=True)
        except Exception as exc:
            _log.error(
                'не удалось открыть пул соединений PostgreSQL для LangGraph',
                extra={'schema': LANGGRAPH_SCHEMA, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise
        opened = True

        _log.info(
            'пул персистентности LangGraph PostgreSQL запущен',
            extra={
                'schema': LANGGRAPH_SCHEMA,
                'min_size': config.pool.min_size,
                'max_size': config.pool.max_size,
                'auto_setup': config.auto_setup,
            },
        )

        yield pool
    finally:
        # Закрываем пул в любом исходе, но не маскируем исходную ошибку сбоем закрытия.
        with contextlib.suppress(Exception):
            await pool.close()
        if opened:
            _log.info('пул персистентности LangGraph PostgreSQL остановлен', extra={'schema': LANGGRAPH_SCHEMA})


@asynccontextmanager
async def open_postgres_pool_for_dsn(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 1,
    pool_timeout: float = 10.0,
    max_idle: float = 300.0,
    max_lifetime: float = 3600.0,
    prepared_statements: bool = True,
) -> AsyncGenerator[AsyncConnectionPool[Any], None]:  # noqa: UP043 - явный send type совместим с Python 3.12
    """Открыть пул по готовому DSN с теми же kwargs, что у общего пула приложения.

    Нужен CLI-скриптам (replay удалений и т.п.), которым некорректно читать
    конфиг приложения и его env-переменные: параметры соединения всё равно
    приходят из одного `connection_kwargs`.
    """
    pool = build_async_pool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        timeout=pool_timeout,
        max_idle=max_idle,
        max_lifetime=max_lifetime,
        prepared_statements=prepared_statements,
    )
    try:
        try:
            await pool.open(wait=True)
        except Exception as exc:
            _log.error(
                'не удалось открыть пул соединений PostgreSQL',
                extra={'error_type': type(exc).__name__},
            )
            raise
        yield pool
    finally:
        with contextlib.suppress(Exception):
            await pool.close()
