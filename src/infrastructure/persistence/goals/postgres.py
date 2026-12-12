"""Цели в PostgreSQL: схема `app`, общий пул `psycopg`.

Переход статуса обновляется с предикатом по ожидаемому статусу: две
параллельные попытки не могут обе записать свой переход. Открытая цель на
разговор дополнительно держится частичным уникальным индексом.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from psycopg import errors as pg_errors

from src.application.errors import VersionConflictError
from src.domain.goal import Goal, GoalArtifactType, GoalBudget, GoalStatus, steps_from

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresGoalRepository']

_COLUMNS = (
    'goal_id, user_id, conversation_id, agent_id, title, result_contract, status, profile_version, '
    'context_ref, steps, artifact_type, artifact_ref, artifact_version, '
    'budget_tokens, budget_cost_usd, budget_wall_sec, consumed_tokens, consumed_cost_usd, '
    'consumed_wall_sec, blocking_reason, created_at, updated_at, decided_at'
)

_OPEN_STATUSES = (
    GoalStatus.DRAFT.value,
    GoalStatus.RUNNING.value,
    GoalStatus.AWAITING_REVIEW.value,
    GoalStatus.PAUSED.value,
)


class PostgresGoalRepository:
    """Цели пользователей в PostgreSQL."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать репозиторий поверх общего пула `psycopg`."""
        self._pool = pool

    async def create(self, goal: Goal) -> Goal:
        """Сохранить новую цель; повтор с тем же id возвращает существующую."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    f"""
                    INSERT INTO app.goals ({_COLUMNS})
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (goal_id) DO NOTHING
                    RETURNING {_COLUMNS}
                    """,  # noqa: S608 - подставляется только константа списка колонок
                    _params(goal),
                )
            except pg_errors.UniqueViolation as exc:
                # Частичный индекс «одна открытая цель на разговор» — гонка, не дефект.
                raise VersionConflictError('В разговоре уже есть открытая цель.') from exc
            row = await cur.fetchone()
            if row is not None:
                return _goal(row)
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.goals WHERE goal_id = %s',  # noqa: S608 - константа колонок
                (goal.goal_id,),
            )
            row = await cur.fetchone()
        if row is None:  # pragma: no cover - конфликт без строки невозможен
            return goal
        return _goal(row)

    async def get(self, goal_id: str) -> Goal | None:
        """Вернуть цель по id без проверки владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.goals WHERE goal_id = %s',  # noqa: S608 - константа колонок
                (goal_id,),
            )
            row = await cur.fetchone()
        return _goal(row) if row is not None else None

    async def find_open_by_conversation(self, conversation_id: str) -> Goal | None:
        """Вернуть открытую цель разговора."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.goals WHERE conversation_id = %s AND status = ANY(%s) LIMIT 1',  # noqa: S608 - константа колонок
                (conversation_id, list(_OPEN_STATUSES)),
            )
            row = await cur.fetchone()
        return _goal(row) if row is not None else None

    async def save(self, goal: Goal, *, expected_status: GoalStatus) -> Goal:
        """Сохранить переход; конфликт ожидаемого статуса — ошибка."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.goals
                SET status = %s, steps = %s::jsonb, artifact_type = %s, artifact_ref = %s,
                    artifact_version = %s, budget_tokens = %s, budget_cost_usd = %s,
                    budget_wall_sec = %s, consumed_tokens = %s, consumed_cost_usd = %s,
                    consumed_wall_sec = %s, blocking_reason = %s, updated_at = %s, decided_at = %s
                WHERE goal_id = %s AND status = %s
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - подставляется только константа списка колонок
                (
                    goal.status.value,
                    _steps_json(goal),
                    goal.artifact_type.value if goal.artifact_type else None,
                    goal.artifact_ref or None,
                    goal.artifact_version or None,
                    goal.budget.tokens,
                    goal.budget.cost_usd,
                    goal.budget.wall_sec,
                    goal.budget.consumed_tokens,
                    goal.budget.consumed_cost_usd,
                    goal.budget.consumed_wall_sec,
                    goal.blocking_reason or None,
                    goal.updated_at,
                    goal.decided_at,
                    goal.goal_id,
                    expected_status.value,
                ),
            )
            row = await cur.fetchone()
        if row is None:
            raise VersionConflictError('Цель уже изменилась.', details={'goal_id': goal.goal_id})
        return _goal(row)

    async def list_stuck_running(self, *, updated_before: Any, limit: int) -> tuple[Goal, ...]:
        """Вернуть `running`-цели, не обновлявшиеся дольше порога."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS}
                FROM app.goals
                WHERE status = 'running' AND updated_at < %s
                ORDER BY updated_at
                LIMIT %s
                """,  # noqa: S608 - подставляется только константа списка колонок
                (updated_before, limit),
            )
            rows = await cur.fetchall()
        return tuple(_goal(row) for row in rows)

    async def charge_run(
        self,
        *,
        goal_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float | None,
        wall_sec: int,
    ) -> bool:
        """Начислить расход запуска один раз и обновить счётчики цели."""
        cost = None if cost_usd is None else max(float(cost_usd), 0.0)
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.goal_runs (goal_id, run_id, charged_at, usage_tokens, cost_usd, wall_sec)
                VALUES (%s, %s, NOW(), %s, %s, %s)
                ON CONFLICT (goal_id, run_id) DO NOTHING
                RETURNING run_id
                """,
                (goal_id, run_id, max(tokens, 0), cost, max(wall_sec, 0)),
            )
            if await cur.fetchone() is None:
                return False
            await cur.execute(
                """
                UPDATE app.goals
                SET consumed_tokens = consumed_tokens + %s,
                    consumed_cost_usd = consumed_cost_usd + COALESCE(%s, 0),
                    consumed_wall_sec = consumed_wall_sec + %s,
                    updated_at = NOW()
                WHERE goal_id = %s
                """,
                (max(tokens, 0), cost, max(wall_sec, 0), goal_id),
            )
        return True

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[Goal, ...]:
        """Вернуть цели владельца от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS}
                FROM app.goals
                WHERE user_id = %s
                ORDER BY created_at DESC, goal_id DESC
                LIMIT %s
                """,  # noqa: S608 - подставляется только константа списка колонок
                (user_id, limit),
            )
            rows = await cur.fetchall()
        return tuple(_goal(row) for row in rows)


def _params(goal: Goal) -> tuple[Any, ...]:
    """Параметры вставки цели."""
    return (
        goal.goal_id,
        goal.user_id,
        goal.conversation_id,
        goal.agent_id,
        goal.title,
        goal.result_contract,
        goal.status.value,
        goal.profile_version,
        goal.context_ref or None,
        _steps_json(goal),
        goal.artifact_type.value if goal.artifact_type else None,
        goal.artifact_ref or None,
        goal.artifact_version or None,
        goal.budget.tokens,
        goal.budget.cost_usd,
        goal.budget.wall_sec,
        goal.budget.consumed_tokens,
        goal.budget.consumed_cost_usd,
        goal.budget.consumed_wall_sec,
        goal.blocking_reason or None,
        goal.created_at,
        goal.updated_at,
        goal.decided_at,
    )


def _steps_json(goal: Goal) -> str:
    """Сериализовать шаги цели для JSONB."""
    return json.dumps(
        [
            {
                'content': step.content,
                'status': step.status,
                'input_refs': list(step.input_refs),
                'output_refs': list(step.output_refs),
                'verification': step.verification,
                'blocking_reason': step.blocking_reason,
            }
            for step in goal.steps
        ],
        ensure_ascii=False,
    )


def _goal(row: Any) -> Goal:
    """Собрать доменную цель из строки."""
    artifact_type = row['artifact_type']
    return Goal(
        goal_id=str(row['goal_id']),
        user_id=str(row['user_id']),
        conversation_id=str(row['conversation_id']),
        agent_id=str(row['agent_id']),
        title=str(row['title']),
        result_contract=str(row['result_contract']),
        status=GoalStatus(str(row['status'])),
        profile_version=int(row['profile_version'] or 0),
        context_ref=str(row['context_ref'] or ''),
        steps=steps_from(row['steps']),
        artifact_type=GoalArtifactType(str(artifact_type)) if artifact_type else None,
        artifact_ref=str(row['artifact_ref'] or ''),
        artifact_version=int(row['artifact_version'] or 0),
        budget=GoalBudget(
            tokens=row['budget_tokens'],
            cost_usd=float(row['budget_cost_usd']) if row['budget_cost_usd'] is not None else None,
            wall_sec=row['budget_wall_sec'],
            consumed_tokens=int(row['consumed_tokens'] or 0),
            consumed_cost_usd=float(row['consumed_cost_usd'] or 0),
            consumed_wall_sec=int(row['consumed_wall_sec'] or 0),
        ),
        blocking_reason=str(row['blocking_reason'] or ''),
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        decided_at=row['decided_at'],
    )
