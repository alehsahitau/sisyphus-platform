"""SQL-контракт PostgreSQL-адаптеров AdaptiveAutonomy на fake pool."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from src.application.spend.dto import UserSpendAggregate
from src.domain.autonomy import AutonomyMode
from src.infrastructure.persistence.autonomy.postgres import PostgresUserAutonomySettingsRepository
from src.infrastructure.persistence.autonomy.spend_postgres import PostgresUserSpendRepository

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _Cursor:
    """Курсор-двойник: записывает SQL/params и отдаёт заданные строки."""

    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = list(rows or [])
        self.queries: list[tuple[str, Any]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((' '.join(query.split()), params))

    async def fetchone(self) -> Any:
        return self._rows.pop(0) if self._rows else None


class _Transaction:
    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor
        self.transactions = 0

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Transaction:
        self.transactions += 1
        return _Transaction()

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self.connection_ = _Connection(cursor)

    def connection(self) -> _Connection:
        return self.connection_


async def test_settings_get_reads_owner_mode_or_none() -> None:
    """Чтение адресуется `user_id` и разбирает mode; отсутствие строки — `None`."""
    cursor = _Cursor([{'mode': 'high'}, None])
    pool = _Pool(cursor)
    repo = PostgresUserAutonomySettingsRepository(pool=pool)  # ty: ignore[invalid-argument-type] - тестовый двойник пула

    high = await repo.get('usr_a')
    missing = await repo.get('usr_b')

    assert high is AutonomyMode.HIGH
    assert missing is None
    sql, params = cursor.queries[0]
    assert 'FROM app.user_autonomy_settings' in sql
    assert 'WHERE user_id = %s' in sql
    assert params == ('usr_a',)


async def test_settings_get_rejects_unknown_stored_mode() -> None:
    """Испорченное значение в БД не превращается в manual молча."""
    repo = PostgresUserAutonomySettingsRepository(pool=_Pool(_Cursor([{'mode': 'auto'}])))  # ty: ignore[invalid-argument-type] - тестовый двойник пула

    with pytest.raises(ValueError, match='Неизвестный режим автономии'):
        await repo.get('usr_a')


async def test_settings_set_upserts_owner_mode_in_transaction() -> None:
    """Сохранение — `INSERT ... ON CONFLICT (user_id) DO UPDATE` с валидацией enum."""
    cursor = _Cursor()
    pool = _Pool(cursor)
    repo = PostgresUserAutonomySettingsRepository(pool=pool)  # ty: ignore[invalid-argument-type] - тестовый двойник пула

    await repo.set('usr_a', AutonomyMode.UNATTENDED, _NOW)

    sql, params = cursor.queries[0]
    assert 'INSERT INTO app.user_autonomy_settings (user_id, mode, updated_at)' in sql
    assert 'ON CONFLICT (user_id) DO UPDATE' in sql
    assert 'mode = EXCLUDED.mode' in sql
    assert params == ('usr_a', 'unattended', _NOW)
    assert pool.connection_.transactions == 1


async def test_settings_set_rejects_non_enum_before_sql() -> None:
    """Невалидный режим отклоняется до обращения к БД."""
    cursor = _Cursor()
    repo = PostgresUserAutonomySettingsRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type] - тестовый двойник пула

    with pytest.raises(ValueError, match='Неизвестный режим автономии'):
        await repo.set('usr_a', 'auto', _NOW)  # ty: ignore[invalid-argument-type] - намеренно невалидный режим

    assert cursor.queries == []


async def test_spend_summarize_sql_is_owner_scoped_and_counts_unpriced() -> None:
    """Агрегат соединяет метрики с runs владельца и возвращает все поля."""
    row = {
        'today_cost_usd': Decimal('0.500000'),
        'today_runs': 1,
        'month_cost_usd': Decimal('1.250000'),
        'month_runs': 3,
        'month_tokens': 700,
        'priced_runs': 2,
        'unpriced_runs': 1,
    }
    cursor = _Cursor([row])
    repo = PostgresUserSpendRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type] - тестовый двойник пула
    today_start = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
    month_start = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)

    aggregate = await repo.summarize(
        'usr_a',
        today_start=today_start,
        month_start=month_start,
        now=_NOW,
    )

    assert aggregate == UserSpendAggregate(
        today_cost_usd=0.5,
        month_cost_usd=1.25,
        today_runs=1,
        month_runs=3,
        month_tokens=700,
        priced_runs=2,
        unpriced_runs=1,
    )
    sql, params = cursor.queries[0]
    assert 'FROM app.run_metrics AS m' in sql
    assert 'JOIN app.runs AS r ON r.run_id = m.run_id' in sql
    assert 'WHERE r.user_id = %s' in sql
    assert 'm.cost_usd IS NULL' in sql
    assert 'm.cost_usd IS NOT NULL' in sql
    assert params[-1] == 'usr_a'
    assert params[:6] == (today_start, _NOW, today_start, _NOW, month_start, _NOW)
    assert len(params) == 15


async def test_spend_summarize_handles_tuple_row_and_empty_aggregate() -> None:
    """Кортеж без строк (NULL/нули) даёт нулевую сводку, а не ошибку."""
    cursor = _Cursor([(None, None, None, None, None, None, None)])
    repo = PostgresUserSpendRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type] - тестовый двойник пула

    aggregate = await repo.summarize(
        'usr_a',
        today_start=_NOW,
        month_start=_NOW,
        now=_NOW,
    )

    assert aggregate == UserSpendAggregate()
