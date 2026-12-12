"""Управление жизненным циклом `AsyncPostgresSaver` и `AsyncPostgresStore`.

Модуль открывает общий пул `AsyncConnectionPool` (`psycopg`) и отдаёт
`PersistenceHandle` с checkpointer/store либо честный fallback на in-memory.
Пул используется и LangGraph, и `app.*`-адаптерами; второй пул не создаётся.
LZ4-компрессия и retention в этом модуле не реализованы: retention живёт в
SQL-функциях `maintenance.purge_*`. Legacy-таблицы рантаймом не используются.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlparse

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.agent_core.persistence.schema_version import (
    SchemaVersionError,
    SchemaVersionStatus,
    expected_schema_head,
    normalize_ledger_path,
)
from src.agent_core.persistence.settings import PersistenceConfig
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore

_log = get_logger(__name__)

#: Таблицы, без которых схема не считается готовой (release и `/readyz`).
REQUIRED_SCHEMA_TABLES: Final[tuple[str, ...]] = (
    'app.runs',
    'app.schema_migrations',
    'app.conversations',
    'app.memories',
    'langgraph.checkpoints',
    'langgraph.store',
)

#: Legacy-копии LangGraph в `public`: запрещены, удаляются миграцией 183 и maintenance 040.
PUBLIC_LANGGRAPH_COPIES: Final[tuple[str, ...]] = ('public.checkpoints', 'public.store')

#: Схемы DSN, пригодные для `psycopg`/`AsyncConnectionPool` (после отбрасывания драйвера).
_POSTGRES_SCHEMES: Final[frozenset[str]] = frozenset({'postgresql', 'postgres', 'psycopg'})


class PersistenceUnavailableError(RuntimeError):
    """Durable-хранилище недоступно, а fallback в память запрещён конфигурацией."""


class CheckpointStateError(RuntimeError):
    """Значение канала нельзя безопасно записать в checkpoint без потери смысла."""


#: C0-контролы, которые PostgreSQL JSONB не принимает или считает битой строкой.
#: Переводы строки, возврат каретки и табуляция — обычный текст и разрешены.
_UNSAFE_CONTROL_CHARS: Final[frozenset[str]] = frozenset(
    chr(code) for code in range(0x20) if chr(code) not in {'\n', '\r', '\t'}
)


#: Кэш guarded-классов: не создавать новый type на каждый пул.
_GUARDED_SAVER_TYPES: dict[type[Any], type[Any]] = {}


def _guarded_saver_class(base: Any) -> Any:
    """Вернуть guarded-подкласс saver; mock в тестах остаётся без изменений."""
    if not isinstance(base, type):
        return base
    guarded = _GUARDED_SAVER_TYPES.get(base)
    if guarded is None:
        guarded = type('_GuardedAsyncPostgresSaver', (_CheckpointGuardMixin, base), {})
        _GUARDED_SAVER_TYPES[base] = guarded
    return guarded


class _CheckpointGuardMixin:
    """Проверять primitive string channels перед штатной записью saver."""

    async def aput(
        self,
        config: Any,
        checkpoint: Any,
        metadata: Any,
        new_versions: Any,
    ) -> Any:
        """Проверить каналы и вызвать `aput` базового saver."""
        validate_checkpoint_channel_values(checkpoint.get('channel_values') or {})
        return await super().aput(config, checkpoint, metadata, new_versions)  # type: ignore[misc]


def validate_checkpoint_channel_values(channel_values: Mapping[str, Any]) -> None:
    """Проверить primitive string channels до записи в JSONB.

    Non-primitive значения уходят в msgpack и проверяются сериализатором;
    здесь закрыт только DB-specific случай: JSONB не хранит NUL и не должен
    молча принимать управляющие символы в отдельном строковом канале.

    Raises:
        CheckpointStateError: Строковый канал содержит NUL или C0-контрол.
    """
    for channel, value in channel_values.items():
        if not isinstance(value, str):
            continue
        if '\x00' in value or any(char in _UNSAFE_CONTROL_CHARS for char in value):
            _log.warning(
                'checkpoint channel отклонён: недопустимый строковый канал',
                extra={'channel': channel, 'error_type': 'CheckpointStateError'},
            )
            raise CheckpointStateError(
                f'checkpoint channel {channel!r} содержит NUL/управляющий символ; '
                'храните такой текст в messages/dict/list, а не в primitive string channel'
            )


class PersistenceBackend(StrEnum):
    """Активный бэкенд персистентности LangGraph."""

    POSTGRES = 'postgres'
    IN_MEMORY = 'in_memory'


def _connection_kwargs(*, prepared_statements: bool) -> dict[str, Any]:
    """Собрать kwargs соединения пула.

    `None` отключает server-side prepared statements: это нужно, когда
    PgBouncer в transaction mode не умеет их разделять между клиентами.
    """
    return {
        'autocommit': True,
        'row_factory': dict_row,
        'prepare_threshold': 0 if prepared_statements else None,
    }


@dataclass(slots=True)
class PostgresPersistenceRuntime:
    """Контейнер пула соединений, checkpointer и store для рантайма агентов.

    Attributes:
        config: Конфигурация персистентности.
        pool: Асинхронный пул соединений `psycopg_pool`.
        checkpointer: Экземпляр `AsyncPostgresSaver`.
        store: Экземпляр `AsyncPostgresStore`.
    """

    config: PersistenceConfig
    pool: AsyncConnectionPool[Any]
    checkpointer: AsyncPostgresSaver
    store: AsyncPostgresStore


@dataclass(slots=True)
class PersistenceHandle:
    """Готовый к работе слой персистентности: checkpointer, store и жизненный цикл пула.

    Attributes:
        backend: Активный бэкенд (`postgres` либо `in_memory`).
        checkpointer: `AsyncPostgresSaver` либо `InMemorySaver()`.
        store: `AsyncPostgresStore` либо `InMemoryStore()`.
        postgres_runtime: Пул и сервисы обслуживания БД (`None` в in-memory режиме).
        fallback_reason: Причина перехода на `InMemorySaver()` (`None` при живом PostgreSQL).
        close_hook: Внутренний колбэк освобождения пула; вызывается один раз из `aclose()`.
    """

    backend: PersistenceBackend
    checkpointer: Any
    store: Any
    postgres_runtime: PostgresPersistenceRuntime | None = None
    fallback_reason: str | None = None
    close_hook: Callable[[], Awaitable[None]] | None = None
    _close_task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def is_postgres(self) -> bool:
        """Вернуть `True`, если активен PostgreSQL (а не `InMemorySaver()`)."""
        return self.backend is PersistenceBackend.POSTGRES

    async def ping(self) -> bool:
        """Проверить живость БД одним `SELECT 1` (без DDL и инициализации).

        Returns:
            `True`, если пул открыт и запрос выполнился; иначе `False`.
        """
        runtime = self.postgres_runtime
        if runtime is None:
            return False
        try:
            async with runtime.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT 1')
                row = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - health-проверка не должна падать наружу
            _log.debug('ping PostgreSQL не прошёл', extra={'error_type': type(exc).__name__})
            return False
        return row is not None

    async def schema_ready(self) -> bool:
        """Проверить наличие обязательных схем/таблиц для readiness.

        Returns:
            `True`, если ledger, `app.runs` и LangGraph tables видны в БД.
        """
        runtime = self.postgres_runtime
        if runtime is None:
            return False
        values_sql = ', '.join(['(%s)'] * len(REQUIRED_SCHEMA_TABLES))
        try:
            async with runtime.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    f'SELECT count(*) = %s AS ready FROM (VALUES {values_sql}) AS required(name) '  # noqa: S608 - только static placeholders
                    'WHERE to_regclass(name) IS NOT NULL',
                    (len(REQUIRED_SCHEMA_TABLES), *REQUIRED_SCHEMA_TABLES),
                )
                row: Any = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001 - health-проверка не должна падать наружу
            _log.warning(
                'readiness схемы не проверена: запрос к БД не выполнился',
                extra={'error_type': type(exc).__name__},
            )
            return False
        # Пул открыт с `row_factory=dict_row`: позиционный индекс здесь дал бы
        # `KeyError`, который притворился бы «схема не готова».
        ready = bool(row and row['ready'])
        if not ready:
            _log.warning('схема LangGraph/app не готова: не все таблицы существуют')
        return ready

    async def applied_schema_head(self) -> str | None:
        """Вернуть последнюю применённую миграцию в формате сборки.

        Ledger хранит путь от корня репозитория (`db/migrations/...`), поэтому
        значение нормализуется к виду `<NNN_домен>/<файл>.sql` — тому же, что
        возвращает `expected_schema_head()`.

        Returns:
            Относительный путь последней миграции либо `None`, если ledger пуст
            или персистентность работает в памяти.

        Raises:
            Exception: Ошибка запроса к БД не скрывается: readiness отвечает
                503 и логирует причину, а не выдаёт сбой за расхождение версий.
        """
        runtime = self.postgres_runtime
        if runtime is None:
            return None
        async with runtime.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('SELECT path FROM app.schema_migrations ORDER BY path DESC LIMIT 1')
            row: Any = await cur.fetchone()
        if not row:
            return None
        return normalize_ledger_path(str(row['path']))

    async def schema_version_status(self) -> SchemaVersionStatus:
        """Сравнить последнюю миграцию ledger с версией текущей сборки.

        Версия сборки читается из `db/migrations` и не кэшируется ручной
        константой. Недоступный каталог возвращается как `error`, чтобы
        readiness отдал 503 и залогировал причину, а не упал трейсом.

        Returns:
            Статус с `expected`, `applied` и причиной недоступности сборки.
        """
        applied = await self.applied_schema_head()
        try:
            expected = expected_schema_head()
        except SchemaVersionError as exc:
            return SchemaVersionStatus(expected=None, applied=applied, error=str(exc))
        return SchemaVersionStatus(expected=expected, applied=applied)

    async def assert_no_public_langgraph_copies(self) -> None:
        """Fail-closed: не стартовать, если LangGraph-таблицы продублированы в `public`.

        Проверка вызывается сразу после открытия пула, до привязки прокси,
        регистрации MCP и provisioning: иначе при legacy-копиях успеют
        появиться побочные эффекты, а `ensure_runtime_ready` будет
        повторяться на каждом probe.

        Raises:
            RuntimeError: Если найдена копия; в тексте — путь к maintenance-файлу.
        """
        runtime = self.postgres_runtime
        if runtime is None:
            return
        found: list[str] = []
        async with runtime.pool.connection() as conn, conn.cursor() as cur:
            for table in PUBLIC_LANGGRAPH_COPIES:
                await cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (table,))
                row: Any = await cur.fetchone()
                if row is not None and row['present']:
                    found.append(table)
        if not found:
            return
        _log.error(
            'LangGraph-таблицы найдены в public: старт остановлен',
            extra={'tables': ', '.join(found)},
        )
        raise RuntimeError(
            f'LangGraph-таблицы найдены в public: {", ".join(found)}. '
            'Перенесите данные в langgraph и примените db/maintenance/040_drop_public_langgraph_copies.sql.'
        )

    async def aclose(self) -> None:
        """Освободить пул PostgreSQL (идемпотентно, безопасно для in-memory режима).

        Закрытие выполняется ровно один раз: повторные и параллельные вызовы
        дожидаются одной и той же задачи закрытия.
        """
        if self._close_task is None:
            hook = self.close_hook
            if hook is None:
                return
            self.close_hook = None
            self._close_task = asyncio.ensure_future(hook())
        await self._close_task


def create_in_memory_persistence(*, reason: str | None = None) -> PersistenceHandle:
    """Собрать in-memory слой персистентности (`InMemorySaver` + `InMemoryStore`).

    Args:
        reason: Причина выбора in-memory режима. Причины вида `initial_*` — это
            штатная стартовая привязка до `init_persistence_with_fallback()`, они
            логируются уровнем `DEBUG`; всё остальное считается реальной деградацией
            и логируется `WARNING`.

    Returns:
        Готовый `PersistenceHandle` без внешних ресурсов.
    """
    from langgraph.checkpoint.memory import InMemorySaver  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from langgraph.store.memory import InMemoryStore  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    is_bootstrap = reason is None or reason.startswith('initial_')
    if is_bootstrap:
        _log.debug('персистентность LangGraph инициализирована в памяти', extra={'reason': reason})
    else:
        _log.error('персистентность LangGraph переключена на InMemorySaver', extra={'reason': reason})
    return PersistenceHandle(
        backend=PersistenceBackend.IN_MEMORY,
        checkpointer=InMemorySaver(),
        store=InMemoryStore(),
        fallback_reason=reason,
    )


def _dsn_fallback_reason(config: PersistenceConfig) -> str | None:
    """Вернуть причину отказа от PostgreSQL по DSN либо `None`, если DSN пригоден.

    Args:
        config: Конфигурация персистентности.

    Returns:
        Причина fallback (`missing_dsn:*`, `non_postgres_dsn_scheme:*`) либо `None`.
    """
    try:
        dsn = config.resolved_raw_dsn()
    except ValueError as exc:
        return f'missing_dsn: {exc}'
    scheme = urlparse(dsn).scheme
    if scheme.split('+', maxsplit=1)[0] not in _POSTGRES_SCHEMES:
        return f'non_postgres_dsn_scheme:{scheme}'
    return None


async def _enter_postgres(
    config: PersistenceConfig,
) -> tuple[
    AbstractAsyncContextManager[PostgresPersistenceRuntime] | None, PostgresPersistenceRuntime | None, str | None
]:
    """Открыть PostgreSQL-рантайм персистентности, вернув причину сбоя вместо исключения.

    Args:
        config: Конфигурация персистентности.

    Returns:
        Кортеж `(менеджер контекста, рантайм, причина сбоя)`; при успехе причина `None`.
    """
    manager = create_postgres_persistence(config)
    try:
        runtime = await manager.__aenter__()
    except Exception as exc:  # noqa: BLE001 - старт приложения не должен падать из-за недоступной БД
        _log.error(
            'PostgreSQL для LangGraph недоступен, включён InMemorySaver',
            extra={'error_type': type(exc).__name__, 'schema': config.schema_name},
            exc_info=True,
        )
        return None, None, f'postgres_unavailable:{type(exc).__name__}: {exc}'
    return manager, runtime, None


def _fallback_handle(resolved: PersistenceConfig, reason: str) -> PersistenceHandle:
    """Вернуть in-memory handle либо остановить старт, если fallback запрещён."""
    if not resolved.allow_in_memory_fallback:
        _log.fatal(
            'durable-хранилище недоступно, fallback в память запрещён',
            extra={'reason': reason, 'profile': resolved.app_env.value},
        )
        raise PersistenceUnavailableError(reason)
    return create_in_memory_persistence(reason=reason)


@asynccontextmanager
async def create_persistence_with_fallback(
    config: PersistenceConfig | None = None,
) -> AsyncGenerator[PersistenceHandle, None]:
    """Открыть персистентность с автоматическим fallback на `InMemorySaver()`.

    Контекстный вариант для тестов и короткоживущих процессов: пул PostgreSQL
    закрывается при выходе из блока.

    Args:
        config: Конфигурация персистентности; при `None` загружается `PersistenceConfig.load()`.

    Yields:
        Активный `PersistenceHandle`.
    """
    resolved = config or PersistenceConfig.load()
    reason = _dsn_fallback_reason(resolved)
    if reason is not None:
        yield _fallback_handle(resolved, reason)
        return

    manager, runtime, failure = await _enter_postgres(resolved)
    if manager is None or runtime is None:
        yield _fallback_handle(resolved, failure or 'postgres_unavailable')
        return

    close = manager.__aexit__
    try:
        yield PersistenceHandle(
            backend=PersistenceBackend.POSTGRES,
            checkpointer=runtime.checkpointer,
            store=runtime.store,
            postgres_runtime=runtime,
        )
    finally:
        await close(None, None, None)


async def init_persistence_with_fallback(
    config: PersistenceConfig | None = None,
) -> PersistenceHandle:
    """Открыть долгоживущую персистентность процесса с fallback на `InMemorySaver()`.

    Args:
        config: Конфигурация персистентности; при `None` загружается `PersistenceConfig.load()`.

    Returns:
        Активный `PersistenceHandle`; пул закрывается через `handle.aclose()`.
    """
    resolved = config or PersistenceConfig.load()
    reason = _dsn_fallback_reason(resolved)
    if reason is not None:
        return _fallback_handle(resolved, reason)

    manager, runtime, failure = await _enter_postgres(resolved)
    if manager is None or runtime is None:
        return _fallback_handle(resolved, failure or 'postgres_unavailable')

    close = manager.__aexit__

    async def _close() -> None:
        await close(None, None, None)

    handle = PersistenceHandle(
        backend=PersistenceBackend.POSTGRES,
        checkpointer=runtime.checkpointer,
        store=runtime.store,
        postgres_runtime=runtime,
        close_hook=_close,
    )
    try:
        # Инвариант проверяется до возврата handle потребителям: иначе при
        # legacy-копиях `public` успеют выполниться bind/MCP/provisioning.
        await handle.assert_no_public_langgraph_copies()
    except BaseException:
        await handle.aclose()
        raise
    return handle


@asynccontextmanager
async def create_postgres_persistence(
    config: PersistenceConfig | None = None,
    *,
    run_setup: bool | None = None,
) -> AsyncGenerator[PostgresPersistenceRuntime, None]:
    """Открыть пул `AsyncConnectionPool` и инициализировать `AsyncPostgresSaver` и `AsyncPostgresStore`.

    Args:
        config: Конфигурация персистентности; при `None` загружается `PersistenceConfig.load()`.
        run_setup: Явно разрешить `setup()` для release-шага. `None` — брать
            значение из `config.auto_setup`.

    Yields:
        Готовый к работе `PostgresPersistenceRuntime`.
    """
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from langgraph.store.postgres.aio import AsyncPostgresStore  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    resolved = config or PersistenceConfig.load()
    try:
        conninfo = resolved.psycopg_conninfo()
    except ValueError as exc:
        _log.error(
            'конфигурация персистентности PostgreSQL неполна: отсутствует DSN',
            extra={'detail': str(exc)},
        )
        raise

    connection_kwargs = _connection_kwargs(prepared_statements=resolved.pool.prepared_statements)
    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        conninfo=conninfo,
        min_size=resolved.pool.min_size,
        max_size=resolved.pool.max_size,
        timeout=resolved.pool.timeout,
        max_idle=resolved.pool.max_idle,
        max_lifetime=resolved.pool.max_lifetime,
        kwargs=connection_kwargs,
        open=False,
    )

    opened = False
    try:
        try:
            await pool.open(wait=True)
        except Exception as exc:
            _log.error(
                'не удалось открыть пул соединений PostgreSQL для LangGraph',
                extra={'schema': resolved.schema_name, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise
        opened = True

        _log.info(
            'пул персистентности LangGraph PostgreSQL запущен',
            extra={
                'schema': resolved.schema_name,
                'min_size': resolved.pool.min_size,
                'max_size': resolved.pool.max_size,
                'auto_setup': resolved.auto_setup,
            },
        )

        # В тестах saver подменяется mock-объектом; mixin добавляется только
        # к реальному классу, иначе mock теряет identity и awaitable setup.
        checkpointer = _guarded_saver_class(AsyncPostgresSaver)(conn=pool)
        store = AsyncPostgresStore(conn=pool)
        if resolved.auto_setup if run_setup is None else run_setup:
            try:
                await checkpointer.setup()
                await store.setup()
            except Exception as exc:
                _log.error(
                    'схема LangGraph не создана',
                    extra={'schema': resolved.schema_name, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                raise
            _log.debug('схема LangGraph создана или уже существует', extra={'schema': resolved.schema_name})
        yield PostgresPersistenceRuntime(
            config=resolved,
            pool=pool,
            checkpointer=checkpointer,
            store=store,
        )
    finally:
        # Закрываем пул в любом исходе, но не маскируем исходную ошибку сбоем закрытия.
        with contextlib.suppress(Exception):
            await pool.close()
        if opened:
            _log.info('пул персистентности LangGraph PostgreSQL остановлен', extra={'schema': resolved.schema_name})
