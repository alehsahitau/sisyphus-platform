"""Общие fixtures интеграционных тестов, которым нужна изолированная тестовая БД.

Fixtures opt-in: модуль запрашивает `test_dsn` (и при необходимости
`run_namespace`/`cleanup_registry`/`pg_pool_factory`). Модули со своим DSN
продолжают работать как раньше — `tests/conftest.py` превращает их локальный
skip в failure при `--require-db`.

Тестовая БД задаётся только явной переменной `SISYPHUS_TEST_DATABASE_URL`.
Fallback на `DATABASE_URL` или dev-DSN запрещён: тест не должен получать право
записи в application-базу как побочный эффект. Если переменная не задана, тесты
с этими fixtures пропускаются локально; в обязательном DB-контуре (`--require-db`)
тот же skip становится ошибкой.

Очистка данных строится на namespace прогона: `RunNamespace` содержит уникальный
токен, а cleanup-функции удаляют только объекты с этим токеном. Регистрировать
cleanup нужно после успешного создания ресурса, чтобы недоступная БД не
перекрывала исходный skip ошибкой teardown.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.agent_core.persistence import PersistenceConfig, init_persistence_with_fallback
from src.bootstrap import create_app_container
from src.bootstrap.factories.storage import build_postgres_storage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterator

    from psycopg import AsyncConnection

    from src.bootstrap.container import AppContainer

_TEST_DSN_ENV = 'SISYPHUS_TEST_DATABASE_URL'
_RUN_NAMESPACE_ENV = 'SISYPHUS_TEST_RUN_ID'


def _normalize_dsn(raw: str) -> str:
    """Привести SQLAlchemy-DSN к conninfo, который понимает psycopg/asyncpg."""
    return raw.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')


def _worker_dsn(base_dsn: str) -> tuple[str, str, str]:
    """Создать копию тестовой БД из шаблона; вернуть base/admin/worker DSN."""
    params = conninfo_to_dict(base_dsn)
    base_db = str(params.get('dbname') or params.get('database') or '')
    if not base_db:
        raise RuntimeError('SISYPHUS_TEST_DATABASE_URL не содержит имя базы')
    admin_dsn = urlunsplit(urlsplit(base_dsn)._replace(path='/postgres'))
    worker_db = f'{base_db}_w{os.getpid()}_{uuid4().hex[:8]}'
    try:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL('CREATE DATABASE {} TEMPLATE {}').format(
                    sql.Identifier(worker_db),
                    sql.Identifier(base_db),
                )
            )
    except psycopg.Error as exc:
        if 'is being accessed by other users' in str(exc):
            raise RuntimeError(
                f'база-источник {base_db!r} занята другим соединением: '
                'CREATE DATABASE ... TEMPLATE требует отсутствия сессий к шаблону; '
                'остановите UI/worker на этой БД или запускайте integration отдельно.'
            ) from exc
        raise
    parts = urlsplit(base_dsn)
    worker_dsn = urlunsplit(parts._replace(path=f'/{worker_db}'))
    return admin_dsn, worker_dsn, worker_db


def _drop_worker_db(admin_dsn: str, worker_db: str) -> None:
    """Удалить копию БД, предварительно завершив её соединения."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(
            'SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()',
            (worker_db,),
        )
        conn.execute(sql.SQL('DROP DATABASE IF EXISTS {}').format(sql.Identifier(worker_db)))


@pytest.fixture(scope='session')
def test_dsn() -> Iterator[str]:
    """Изолированная копия тестовой БД на сессию, без fallback на application-БД.

    Схема копируется из явной `SISYPHUS_TEST_DATABASE_URL` через
    `CREATE DATABASE … TEMPLATE`; миграции не накатываются повторно. Копия
    удаляется после сессии, поэтому persistence-тесты не делят изменяемое
    состояние с другими прогонами.
    """
    raw = os.getenv(_TEST_DSN_ENV, '').strip()
    if not raw:
        pytest.skip(
            f'{_TEST_DSN_ENV} не задан: integration-тест требует явную тестовую БД '
            '(fallback на DATABASE_URL/dev-DSN запрещён).'
        )
    base_dsn = _normalize_dsn(raw)
    try:
        admin_dsn, worker_dsn, worker_db = _worker_dsn(base_dsn)
    except Exception as exc:  # noqa: BLE001 - конфигурация тестовой БД должна быть явной
        pytest.fail(f'не удалось создать копию тестовой БД из шаблона: {type(exc).__name__}: {exc}', pytrace=False)
    try:
        yield worker_dsn
    finally:
        _drop_worker_db(admin_dsn, worker_db)


@dataclass(frozen=True, slots=True)
class RunNamespace:
    """Идентификатор прогона для имён пользователей, запусков и разговоров.

    Все объекты теста получают один токен, поэтому cleanup может удалять их
    префиксом, не задевая данные других прогонов и разработчика.
    """

    token: str

    def name(self, suffix: str) -> str:
        """Собрать имя объекта, принадлежащее текущему прогону."""
        return f'it-{self.token}-{suffix}'

    def user(self, suffix: str = 'a') -> str:
        """Идентификатор пользователя текущего прогона."""
        return self.name(f'user-{suffix}')

    def conversation(self, suffix: str = 'a') -> str:
        """Идентификатор разговора текущего прогона."""
        return self.name(f'conv-{suffix}')

    def run(self, suffix: str = 'a') -> str:
        """Идентификатор запуска текущего прогона."""
        return self.name(f'run-{suffix}')

    @property
    def like(self) -> str:
        """LIKE-шаблон для удаления объектов только текущего прогона."""
        return f'it-{self.token}-%'


class CleanupRegistry:
    """Очередь cleanup-функций, зарегистрированных после создания ресурсов."""

    def __init__(self, dsn: str) -> None:
        """Запомнить DSN, чтобы cleanup не читал окружение повторно."""
        self._dsn = dsn
        self._callbacks: list[Callable[[], Coroutine[Any, Any, None]]] = []

    @property
    def dsn(self) -> str:
        """DSN тестовой БД, с которой работают зарегистрированные cleanup."""
        return self._dsn

    def register(self, callback: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Добавить cleanup; вызывать только после успешного seed."""
        self._callbacks.append(callback)

    def run_all(self) -> None:
        """Выполнить все cleanup в обратном порядке регистрации.

        Ошибка одного ресурса не отменяет очистку остальных. Ошибки не
        глотаются: одна пробрасывается как есть, несколько — как ExceptionGroup.
        """
        errors: list[Exception] = []
        while self._callbacks:
            callback = self._callbacks.pop()
            try:
                asyncio.run(callback(), loop_factory=asyncio.SelectorEventLoop)
            except Exception as exc:  # noqa: BLE001 - ошибки собираются для итогового raise
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup('cleanup завершился с ошибками', errors)


@pytest.fixture
def run_namespace() -> RunNamespace:
    """Уникальный namespace текущего теста (или общий id прогона из env)."""
    token = os.getenv(_RUN_NAMESPACE_ENV, '').strip() or uuid4().hex[:12]
    return RunNamespace(token=token)


@pytest.fixture
def cleanup_registry(test_dsn: str) -> Iterator[CleanupRegistry]:
    """Реестр cleanup: пустой при skip до seed, ошибки teardown не скрываются."""
    registry = CleanupRegistry(test_dsn)
    yield registry
    registry.run_all()


@pytest.fixture
def selector_run() -> Callable[[Any], Any]:
    """Выполнить корутину в селекторном цикле (совместимость psycopg на Windows)."""

    def _run(coro: Any) -> Any:
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)

    return _run


@pytest.fixture
def pg_pool_factory(test_dsn: str) -> Callable[..., Awaitable[AsyncConnectionPool[Any]]]:
    """Фабрика пула: соединение открывается внутри event loop вызывающего кода."""

    async def _open(*, max_size: int = 2) -> AsyncConnectionPool[Any]:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=test_dsn,
            min_size=1,
            max_size=max_size,
            open=False,
            kwargs={'autocommit': True, 'row_factory': dict_row},
        )
        await pool.open(wait=True)
        return pool

    return _open


@pytest.fixture
def asyncpg_connect(test_dsn: str) -> Callable[[], Awaitable[asyncpg.Connection]]:
    """Подключение asyncpg к тестовой БД (создаётся в loop вызывающего)."""

    async def _connect() -> asyncpg.Connection:
        connection: asyncpg.Connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
        return connection

    return _connect


@pytest.fixture
def selector_connection(test_dsn: str) -> Callable[..., Awaitable[AsyncConnection[Any]]]:
    """Async-подключение psycopg для сценариев без пула."""

    async def _connect(*, autocommit: bool = True) -> AsyncConnection[Any]:
        return await psycopg.AsyncConnection.connect(test_dsn, autocommit=autocommit)

    return _connect


@pytest.fixture
def pg_container_factory(test_dsn: str) -> Callable[[], Awaitable[AppContainer]]:
    """Фабрика контейнера нового PG-пути поверх тестовой копии БД."""

    async def _build() -> AppContainer:
        handle = await init_persistence_with_fallback(config=PersistenceConfig.load(dsn=test_dsn))
        runtime = handle.postgres_runtime
        if runtime is None:
            raise RuntimeError('тестовая БД не дала PostgreSQL runtime')
        return create_app_container(
            persistence=handle,
            storage=build_postgres_storage(runtime.pool),
        )

    return _build
