"""Retention чекпоинтов удаляет thread целиком и не трогает активный запуск."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Callable


def test_checkpoint_retention_deletes_whole_thread_and_keeps_active(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Namespace одного thread не удаляется частично; активный run защищает thread."""
    selector_run(_case(test_dsn))


async def _case(dsn: str) -> None:
    """Выполнить сценарий в транзакции с откатом (живая БД не меняется)."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    tx = connection.transaction()
    await tx.start()
    try:
        idle = f'thread-idle-{uuid4().hex}'
        active = f'thread-active-{uuid4().hex}'
        await _seed_thread(connection, idle, namespaces=('', 'subgraph'))
        await _seed_thread(connection, active, namespaces=('', 'subgraph'))
        await connection.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) '
            "VALUES ($1, $1, $2, $3, $4, 'running')",
            f'run-{uuid4().hex}',
            active,
            'usr-retention',
            'agent-retention',
        )
        await connection.execute("SELECT maintenance.purge_old_checkpoints(INTERVAL '1 day', 100)")

        remaining = await connection.fetch(
            'SELECT thread_id, checkpoint_ns FROM langgraph.checkpoints WHERE thread_id = ANY($1::text[])',
            [idle, active],
        )
        assert {row['thread_id'] for row in remaining} == {active}
        assert {row['checkpoint_ns'] for row in remaining} == {'', 'subgraph'}
    finally:
        # Откат обязателен: `asyncpg`-контекст-менеджер коммитит, а «running»-сид
        # без lease иначе попадает в reconcile соседних тестов общей сессии.
        await tx.rollback()
        await connection.close()


def test_checkpoint_retention_matches_conversation_retention(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Тред старше 90 дней живёт до 6 месяцев; свежий чекпоинт продлевает его.

    Политика: retention чекпоинтов равен retention разговора. Продолжение
    давнего чата создаёт новый чекпоинт, поэтому MAX(created_at) сдвигается и
    старый тред не теряется на 90-й день.
    """
    selector_run(_case_six_month_policy(test_dsn))


async def _case_six_month_policy(dsn: str) -> None:
    """Проверить 6-месячный retention в транзакции с откатом."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    tx = connection.transaction()
    await tx.start()
    try:
        continued = f'thread-continued-{uuid4().hex}'
        idle = f'thread-idle-old-{uuid4().hex}'
        resumed_after_90d = f'thread-resumed-{uuid4().hex}'
        await _seed_thread(connection, continued, namespaces=('',), age_days=200)
        await _seed_thread(connection, continued, namespaces=('live',), age_days=0)
        await _seed_thread(connection, idle, namespaces=('',), age_days=200)
        await _seed_thread(connection, resumed_after_90d, namespaces=('',), age_days=100)

        await connection.execute("SELECT maintenance.purge_old_checkpoints(INTERVAL '6 months', 100)")

        remaining = await connection.fetch(
            'SELECT DISTINCT thread_id FROM langgraph.checkpoints WHERE thread_id = ANY($1::text[]) ORDER BY thread_id',
            [continued, idle, resumed_after_90d],
        )
        assert {row['thread_id'] for row in remaining} == {continued, resumed_after_90d}
    finally:
        await tx.rollback()
        await connection.close()


async def _seed_thread(
    connection: Any,
    thread_id: str,
    *,
    namespaces: tuple[str, ...],
    age_days: int = 10,
) -> None:
    """Создать по одному чекпоинту в каждом namespace с заданным возрастом."""
    for namespace in namespaces:
        await connection.execute(
            'INSERT INTO langgraph.checkpoints '
            '(thread_id, checkpoint_ns, checkpoint_id, checkpoint, created_at) '
            "VALUES ($1, $2, $3, '{}'::jsonb, NOW() - make_interval(days => $4))",
            thread_id,
            namespace,
            f'checkpoint-{uuid4().hex}',
            age_days,
        )
