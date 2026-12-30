"""SQL-контракт P-03: частичные индексы TTL и пакетные чтения/обновления."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.approvals.dto import ProposalStatus
from src.infrastructure.persistence.hitl.hitl_store_postgres import PostgresProposalRepository
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_MIGRATION = Path('db/migrations/271_run_status_indexes/010_run_status_indexes.sql')
_PREVIOUS = Path('db/migrations/270_research_tasks/010_research_tasks.sql')


class _Cursor:
    """Курсор-заглушка: запоминает SQL/params и возвращает заданные строки."""

    def __init__(self, *, fetchone: Any = None, fetchall: list[Any] | None = None) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._fetchone = fetchone
        self._fetchall = fetchall or []
        self.rowcount = 0

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._fetchone

    async def fetchall(self) -> list[Any]:
        return self._fetchall


class _Transaction:
    """Контекст транзакции fake-соединения."""

    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    """Соединение с одним общим fake-курсором."""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Transaction:
        return _Transaction()

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул, отдающий заранее собранное соединение."""

    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def test_new_migration_sorts_last_and_adds_partial_indexes() -> None:
    """Миграция 271 идёт после применённой 270 и индексирует только рабочие статусы."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())
    assert 'ON app.proposals (created_at)' in sql
    assert 'ON app.proposals (run_id)' in sql
    assert 'ON app.runs (updated_at)' in sql
    assert sql.count("WHERE status = 'pending'") == 2
    assert sql.count("WHERE status = 'awaiting_decision'") == 1


async def test_run_get_many_uses_single_any_query() -> None:
    """Пакетное чтение запусков — один SELECT с `ANY` и без дублей id."""
    cursor = _Cursor(fetchall=[])
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    result = await repository.get_many(('run-a', 'run-a', 'run-b'))

    assert result == {}
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'FROM app.runs WHERE run_id = ANY(%s)' in sql
    assert params == (['run-a', 'run-b'],)


async def test_run_get_many_empty_does_not_query() -> None:
    """Пустой набор не делает лишний round-trip."""
    cursor = _Cursor()
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    assert await repository.get_many(()) == {}

    assert cursor.queries == []


async def test_run_claim_rejects_any_live_lease_without_pre_read() -> None:
    """Claim отклоняет живой lease (в том числе свой) в атомарном UPDATE."""
    cursor = _Cursor(fetchone=None)
    repository = PostgresRunRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    result = await repository.claim(
        run_id='run-1',
        worker_id='worker-a',
        lease_seconds=30,
        now=_NOW,
    )

    assert result is None
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'r.lease_expires_at IS NULL' in sql
    assert 'r.lease_expires_at <= %(now)s' in sql
    assert 'r.leased_by =' not in sql
    assert params['run_id'] == 'run-1'
    assert params['worker_id'] == 'worker-a'
    assert params['background_limit'] is None
    assert params['max_active_per_user'] is None


async def test_proposal_list_by_runs_uses_one_any_select() -> None:
    """Предложения набора запусков читаются одним SELECT с `ANY` и без дублей id."""
    cursor = _Cursor(fetchall=[])
    repository = PostgresProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    result = await repository.list_by_runs(run_ids=('run-a', 'run-a', 'run-b'))

    assert result == {}
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'FROM app.proposals' in sql
    assert 'run_id = ANY(%s)' in sql
    assert params == (['run-a', 'run-b'],)


async def test_proposal_list_by_runs_empty_does_not_query() -> None:
    """Пустой набор запусков не делает лишний round-trip."""
    cursor = _Cursor()
    repository = PostgresProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    assert await repository.list_by_runs(run_ids=()) == {}

    assert cursor.queries == []


async def test_proposal_expire_many_updates_only_pending_in_one_query() -> None:
    """Батч-гашение proposals — один UPDATE ... ANY ... RETURNING."""
    cursor = _Cursor(fetchall=[])
    repository = PostgresProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    expired = await repository.expire_pending_many(('prop-1', 'prop-2', 'prop-1'), now=_NOW)

    assert expired == ()
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'UPDATE app.proposals' in sql
    assert 'proposal_id = ANY(%s) AND status = %s' in sql
    assert 'RETURNING' in sql
    assert params == (ProposalStatus.EXPIRED.value, _NOW, ['prop-1', 'prop-2'], ProposalStatus.PENDING.value)


async def test_proposal_pending_runs_uses_one_select() -> None:
    """Проверка pending-предложений набора запусков — один SELECT DISTINCT."""
    cursor = _Cursor(fetchall=[])
    repository = PostgresProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    run_ids = await repository.list_run_ids_with_pending(run_ids=('run-a', 'run-a', 'run-b'))

    assert run_ids == ()
    assert len(cursor.queries) == 1
    sql, params = cursor.queries[0]
    assert 'SELECT DISTINCT run_id FROM app.proposals' in sql
    assert 'run_id = ANY(%s) AND status = %s' in sql
    assert params == (['run-a', 'run-b'], ProposalStatus.PENDING.value)
