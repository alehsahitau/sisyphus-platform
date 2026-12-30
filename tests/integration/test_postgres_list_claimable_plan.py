"""PostgreSQL: форма запроса `list_claimable` остаётся одним агрегатом.

Round-trip-тест ловит перенос подсчёта в Python, но реверс CTE-агрегата в
коррелированный подзапрос — по-прежнему один statement, поэтому EXPLAIN
проверяет форму: подсчёт активных запусков должен быть отдельной ветвью
соединения, а не агрегатом внутри `SubPlan`, который считается на каждую
кандидатную строку. Проверка не зависит от узлов, выбираемых планировщиком
(`HashAggregate`/`GroupAggregate` и т.п.).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.infrastructure.persistence.runs.run_repository_postgres import _LIST_CLAIMABLE_SQL
from src.infrastructure.persistence.runs.run_repository_queue import _claimable_params

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_LIMIT = 100
_MAX_ACTIVE_PER_USER = 5
_MAX_RUNNING_SUBAGENT = 2
_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
_SUBPLAN_HEADER = re.compile(r'^SubPlan \d+$')


def _subplan_blocks(lines: list[str]) -> list[str]:
    """Нарезать текст плана на блоки `SubPlan N`: заголовок и вложенные строки.

    Границы определяются отступом, а не именем узла: проверка не привязана к
    конкретному типу агрегата, который выберет планировщик.
    """
    blocks: list[list[str]] = []
    current: list[str] | None = None
    base_indent = 0
    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if _SUBPLAN_HEADER.match(stripped):
            if current is not None:
                blocks.append(current)
            current = [stripped]
            base_indent = indent
        elif current is not None and indent > base_indent:
            current.append(stripped)
        elif current is not None:
            blocks.append(current)
            current = None
    if current is not None:
        blocks.append(current)
    return ['\n'.join(block) for block in blocks]


def test_list_claimable_plan_keeps_aggregate_out_of_correlated_subplan(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    selector_run: Callable[[Any], Any],
) -> None:
    """Активные запуски агрегируются отдельной ветвью, а не подзапросом на строку."""

    async def _explain() -> list[str]:
        pool = await pg_pool_factory(max_size=1)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                params = _claimable_params(
                    now=_NOW,
                    limit=_LIMIT,
                    max_active_per_user=_MAX_ACTIVE_PER_USER,
                    max_running_subagent=_MAX_RUNNING_SUBAGENT,
                    background_age_boost_after_sec=120.0,
                    max_background_candidates=None,
                    prefer_foreground=False,
                )
                await cur.execute('EXPLAIN ' + _LIST_CLAIMABLE_SQL, params)
                return [str(row['QUERY PLAN']) for row in await cur.fetchall()]
        finally:
            await pool.close()

    lines = selector_run(_explain())
    plan = '\n'.join(lines)
    blocks = _subplan_blocks(lines)

    # Assert: агрегаты — отдельные ветви, а не `SubPlan` на каждую строку;
    # PostgreSQL inlines CTE, поэтому наличие CTE проверяем по тексту SQL.
    assert 'WITH RUNNING AS' in _LIST_CLAIMABLE_SQL.upper()
    assert 'BACKGROUND_RUNNING AS' in _LIST_CLAIMABLE_SQL.upper()
    assert 'ROW_NUMBER() OVER' in _LIST_CLAIMABLE_SQL.upper()
    assert 'Aggregate' in plan
    assert not any('Aggregate' in block for block in blocks), blocks


def test_list_claimable_plan_does_not_sequential_scan_runs_when_enabled_off(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    selector_run: Callable[[Any], Any],
) -> None:
    """При выключенном seqscan claim-выборка использует индексы `app.runs`."""

    async def _explain() -> str:
        pool = await pg_pool_factory(max_size=1)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SET enable_seqscan = off')
                params = _claimable_params(
                    now=_NOW,
                    limit=_LIMIT,
                    max_active_per_user=_MAX_ACTIVE_PER_USER,
                    max_running_subagent=_MAX_RUNNING_SUBAGENT,
                    background_age_boost_after_sec=120.0,
                    max_background_candidates=None,
                    prefer_foreground=True,
                )
                await cur.execute('EXPLAIN ' + _LIST_CLAIMABLE_SQL, params)
                return '\n'.join(str(row['QUERY PLAN']) for row in await cur.fetchall())
        finally:
            await pool.close()

    # Внешняя транзакция нужна для `SET LOCAL`; в `EXPLAIN` без ANALYZE данных нет,
    # поэтому форма плана детерминирована, а не зависит от объёма общей БД.
    plan = selector_run(_explain())

    assert 'Seq Scan on app.runs' not in plan
    assert 'Index' in plan
