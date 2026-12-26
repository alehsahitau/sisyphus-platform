# ruff: noqa: S608 - SQL собирается из констант колонок, значения передаются параметрами.
"""PostgreSQL-хранилище спекулятивных веток (`app.fork_groups` / `app.fork_group_branches`)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.application.errors import IdempotencyConflictError
from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
from src.domain.speculative_fork import BranchStrategy, ForkAdvice, ForkGroupKind, ForkGroupStatus
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresForkGroupRepository']

_log = get_logger(__name__)

_GROUP_COLUMNS = (
    'group_id, user_id, source_conversation_id, source_run_id, kind, status, suggestion, '
    'confidence, source_title, source_excerpt, winner_branch_id, adjudication, error_code, '
    'created_at, updated_at, decided_at, finished_at'
)
_GROUP_COLUMNS_P = (
    'g.group_id, g.user_id, g.source_conversation_id, g.source_run_id, g.kind, g.status, '
    'g.suggestion, g.confidence, g.source_title, g.source_excerpt, g.winner_branch_id, '
    'g.adjudication, g.error_code, g.created_at, g.updated_at, g.decided_at, g.finished_at'
)
_BRANCH_COLUMNS = 'branch_id, group_id, branch_index, conversation_id, run_id, strategy, adopted_at, created_at'
_BRANCH_COLUMNS_B = (
    'b.branch_id, b.group_id, b.branch_index, b.conversation_id, b.run_id, b.strategy, b.adopted_at, b.created_at'
)
_ADJUDICATION_KEYS = {
    'outcome',
    'winner_index',
    'confidence',
    'reason',
    'reverse_consistent',
    'error_type',
}


def _parse_uuid(raw: str) -> UUID | None:
    """Разобрать UUID-идентификатор; невалидный даёт `None` без SQL."""
    try:
        return UUID(str(raw))
    except (TypeError, ValueError, AttributeError) as exc:
        _log.debug(
            'fork groups: невалидный UUID отклонён до SQL',
            extra={'error_type': type(exc).__name__},
        )
        return None


def _uuid_list(raw: object) -> str | None:
    """Привести UUID-колонку к строке для DTO."""
    return str(raw) if raw is not None else None


def _json_object(raw: object) -> dict[str, Any] | None:
    """Прочитать JSONB-объект, оставив только структурные ключи adjudication."""
    value: object = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            _log.warning('fork groups: adjudication не разобран как JSON')
            return None
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items() if str(key) in _ADJUDICATION_KEYS}


def _to_group(row: dict[str, Any]) -> ForkGroupRecord:
    """Собрать `ForkGroupRecord` из строки `app.fork_groups`."""
    raw_confidence = row.get('confidence')
    confidence = float(raw_confidence) if raw_confidence is not None else None
    return ForkGroupRecord(
        group_id=str(row['group_id']),
        user_id=str(row['user_id']),
        source_conversation_id=str(row['source_conversation_id']),
        source_run_id=str(row['source_run_id']),
        kind=ForkGroupKind(str(row['kind'])),
        status=ForkGroupStatus(str(row['status'])),
        suggestion=ForkAdvice(str(row['suggestion'])),
        confidence=confidence,
        source_title=str(row.get('source_title') or ''),
        source_excerpt=str(row.get('source_excerpt') or ''),
        winner_branch_id=_uuid_list(row.get('winner_branch_id')),
        adjudication=_json_object(row.get('adjudication')),
        error_code=str(row['error_code']) if row.get('error_code') is not None else None,
        created_at=row.get('created_at'),
        updated_at=row.get('updated_at'),
        decided_at=row.get('decided_at'),
        finished_at=row.get('finished_at'),
    )


def _to_branch(row: dict[str, Any]) -> ForkBranchRecord:
    """Собрать `ForkBranchRecord` из строки `app.fork_group_branches`."""
    return ForkBranchRecord(
        branch_id=str(row['branch_id']),
        group_id=str(row['group_id']),
        branch_index=int(row['branch_index']),
        conversation_id=str(row['conversation_id']),
        run_id=str(row['run_id']),
        strategy=BranchStrategy(str(row['strategy'])),
        adopted_at=row.get('adopted_at'),
        created_at=row.get('created_at'),
    )


class PostgresForkGroupRepository:
    """Owner-scoped адаптер групп ветвления поверх пула или транзакции приёма."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        conn: AsyncConnection[Any] | None = None,
    ) -> None:
        """Сохранить пул и опциональное соединение внешней транзакции."""
        self._pool = pool
        self._conn = conn

    def _connection(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        """Вернуть транзакционное соединение либо открыть новое из пула."""
        if self._conn is not None:
            return _ExistingConnection(self._conn)
        return self._pool.connection()

    async def create_group(self, group: ForkGroupRecord) -> tuple[ForkGroupRecord, bool]:
        """Идемпотентно создать группу по уникальному `source_run_id`."""
        group_uuid = _parse_uuid(group.group_id)
        if group_uuid is None:
            raise ValueError('group_id должен быть UUID')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                INSERT INTO app.fork_groups (
                    group_id, user_id, source_conversation_id, source_run_id, kind, status,
                    suggestion, confidence, source_title, source_excerpt, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_run_id) DO NOTHING
                RETURNING {_GROUP_COLUMNS}
                """,
                (
                    group_uuid,
                    group.user_id,
                    group.source_conversation_id,
                    group.source_run_id,
                    group.kind.value,
                    group.status.value,
                    group.suggestion.value,
                    group.confidence,
                    group.source_title,
                    group.source_excerpt,
                    group.created_at,
                    group.updated_at,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_group(row), True
            await cur.execute(
                f'SELECT {_GROUP_COLUMNS} FROM app.fork_groups WHERE source_run_id = %s',
                (group.source_run_id,),
            )
            existing = await cur.fetchone()
        if existing is None:  # pragma: no cover - защита от гонки удаления исходного запуска
            raise RuntimeError('группа ветвления не сохранена')
        stored = _to_group(existing)
        if stored.kind is not group.kind:
            raise IdempotencyConflictError(
                'Группа ветвления для запуска уже создана с другим видом.',
                details={'source_run_id': group.source_run_id},
            )
        return stored, False

    async def add_branch(self, branch: ForkBranchRecord) -> tuple[ForkBranchRecord, bool]:
        """Идемпотентно добавить ветку (уникальны индекс, разговор и запуск)."""
        branch_uuid = _parse_uuid(branch.branch_id)
        group_uuid = _parse_uuid(branch.group_id)
        if branch_uuid is None or group_uuid is None:
            raise ValueError('branch_id/group_id должны быть UUID')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                INSERT INTO app.fork_group_branches (
                    branch_id, group_id, branch_index, conversation_id, run_id, strategy, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {_BRANCH_COLUMNS}
                """,
                (
                    branch_uuid,
                    group_uuid,
                    branch.branch_index,
                    branch.conversation_id,
                    branch.run_id,
                    branch.strategy.value,
                    branch.created_at,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_branch(row), True
            await cur.execute(
                f'SELECT {_BRANCH_COLUMNS} FROM app.fork_group_branches WHERE group_id = %s AND branch_index = %s',
                (group_uuid, branch.branch_index),
            )
            existing = await cur.fetchone()
        if existing is None:  # pragma: no cover - конфликт по conversation_id/run_id без строки группы
            raise IdempotencyConflictError(
                'Ветка с таким разговором или запуском уже существует.',
                details={'conversation_id': branch.conversation_id, 'run_id': branch.run_id},
            )
        stored = _to_branch(existing)
        if (
            stored.conversation_id != branch.conversation_id
            or stored.run_id != branch.run_id
            or stored.strategy is not branch.strategy
        ):
            raise IdempotencyConflictError(
                'Ветка с таким индексом уже связана с другим разговором или запуском.',
                details={'group_id': branch.group_id, 'branch_index': branch.branch_index},
            )
        return stored, False

    async def get_for_user(self, *, user_id: str, group_id: str) -> ForkGroupRecord | None:
        """Вернуть группу владельца; чужая/невалидный id — `None`."""
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return None
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_GROUP_COLUMNS} FROM app.fork_groups WHERE user_id = %s AND group_id = %s',
                (user_id, group_uuid),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def get_by_source_run_id(self, source_run_id: str) -> ForkGroupRecord | None:
        """Найти группу по уникальному исходному запуску."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_GROUP_COLUMNS} FROM app.fork_groups WHERE source_run_id = %s',
                (source_run_id,),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def get_by_branch_run_id(self, run_id: str) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Найти группу и ветку по запуску ветки."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_GROUP_COLUMNS_P},
                       b.branch_id AS branch_id,
                       b.branch_index AS branch_index,
                       b.conversation_id AS branch_conversation_id,
                       b.run_id AS branch_run_id,
                       b.strategy AS branch_strategy,
                       b.adopted_at AS adopted_at,
                       b.created_at AS branch_created_at
                  FROM app.fork_group_branches AS b
                  JOIN app.fork_groups AS g ON g.group_id = b.group_id
                 WHERE b.run_id = %s
                """,
                (run_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        branch_row = {
            'branch_id': row.get('branch_id'),
            'group_id': row.get('group_id'),
            'branch_index': row.get('branch_index'),
            'conversation_id': row.get('branch_conversation_id'),
            'run_id': row.get('branch_run_id'),
            'strategy': row.get('branch_strategy'),
            'adopted_at': row.get('adopted_at'),
            'created_at': row.get('branch_created_at', row.get('created_at')),
        }
        return _to_group(row), _to_branch(branch_row)

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        conversation_id: str,
        limit: int = 50,
    ) -> tuple[ForkGroupRecord, ...]:
        """Вернуть группы владельца по исходному разговору от новых к старым."""
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_GROUP_COLUMNS}
                  FROM app.fork_groups
                 WHERE user_id = %s AND source_conversation_id = %s
                 ORDER BY created_at DESC, group_id DESC
                 LIMIT %s
                """,
                (user_id, conversation_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_group(row) for row in rows)

    async def list_branches(self, group_id: str) -> tuple[ForkBranchRecord, ...]:
        """Вернуть ветки группы в порядке `branch_index`."""
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return ()
        async with self._connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_BRANCH_COLUMNS} FROM app.fork_group_branches WHERE group_id = %s ORDER BY branch_index',
                (group_uuid,),
            )
            rows = await cur.fetchall()
        return tuple(_to_branch(row) for row in rows)

    async def claim_adjudication(self, group_id: str, *, now: datetime) -> ForkGroupRecord | None:
        """CAS `running -> adjudicating` для спекулятивной группы."""
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return None
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.fork_groups
                   SET status = 'adjudicating', updated_at = %s
                 WHERE group_id = %s AND kind = 'speculative' AND status = 'running'
                RETURNING {_GROUP_COLUMNS}
                """,
                (now, group_uuid),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def complete_adjudication(
        self,
        group_id: str,
        *,
        status: ForkGroupStatus,
        winner_branch_id: str | None,
        adjudication: dict[str, Any],
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `adjudicating -> decided|tied` с итогом без текстов."""
        if status not in {ForkGroupStatus.DECIDED, ForkGroupStatus.TIED}:
            raise ValueError(f'недопустимый статус арбитража: {status.value}')
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return None
        winner_uuid = _parse_uuid(winner_branch_id) if winner_branch_id is not None else None
        if winner_branch_id is not None and winner_uuid is None:
            raise ValueError('winner_branch_id должен быть UUID')
        if status is ForkGroupStatus.TIED and winner_uuid is not None:
            raise ValueError('ничья не может иметь победителя')
        if status is ForkGroupStatus.DECIDED and winner_uuid is None:
            raise ValueError('победитель обязателен для decided')
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.fork_groups
                   SET status = %s,
                       winner_branch_id = %s,
                       adjudication = %s,
                       error_code = NULL,
                       updated_at = %s,
                       finished_at = %s
                 WHERE group_id = %s AND kind = 'speculative' AND status = 'adjudicating'
                RETURNING {_GROUP_COLUMNS}
                """,
                (
                    status.value,
                    winner_uuid,
                    Jsonb(adjudication),
                    now,
                    now,
                    group_uuid,
                ),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def fail_group(
        self,
        group_id: str,
        *,
        error_code: str,
        adjudication: dict[str, Any] | None,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `running|adjudicating -> failed` с кодом причины."""
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return None
        payload = Jsonb(adjudication) if adjudication is not None else None
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.fork_groups
                   SET status = 'failed',
                       error_code = %s,
                       adjudication = COALESCE(%s, adjudication),
                       updated_at = %s,
                       finished_at = %s
                 WHERE group_id = %s
                   AND kind = 'speculative'
                   AND status IN ('running', 'adjudicating')
                RETURNING {_GROUP_COLUMNS}
                """,
                (error_code, payload, now, now, group_uuid),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def resolve_proposal(
        self,
        *,
        user_id: str,
        group_id: str,
        action: str,
        now: datetime,
    ) -> ForkGroupRecord | None:
        """CAS `proposed -> accepted|dismissed` для предложения владельца."""
        normalized = str(action or '').strip().lower()
        if normalized == 'accept':
            target = ForkGroupStatus.ACCEPTED
        elif normalized == 'dismiss':
            target = ForkGroupStatus.DISMISSED
        else:
            raise ValueError(f'неизвестное действие: {action!r}')
        group_uuid = _parse_uuid(group_id)
        if group_uuid is None:
            return None
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.fork_groups
                   SET status = %s, decided_at = %s, updated_at = %s
                 WHERE user_id = %s AND group_id = %s AND kind = 'proposal' AND status = 'proposed'
                RETURNING {_GROUP_COLUMNS}
                """,
                (target.value, now, now, user_id, group_uuid),
            )
            row = await cur.fetchone()
        return _to_group(row) if row is not None else None

    async def adopt_branch(
        self,
        *,
        user_id: str,
        group_id: str,
        branch_id: str,
        now: datetime,
    ) -> tuple[ForkGroupRecord, ForkBranchRecord] | None:
        """Идемпотентно отметить ветку спекулятивной группы принятой владельцем."""
        group_uuid = _parse_uuid(group_id)
        branch_uuid = _parse_uuid(branch_id)
        if group_uuid is None or branch_uuid is None:
            return None
        async with self._connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE app.fork_group_branches AS b
                   SET adopted_at = COALESCE(b.adopted_at, %s)
                  FROM app.fork_groups AS g
                 WHERE b.group_id = g.group_id
                   AND b.branch_id = %s
                   AND b.group_id = %s
                   AND g.user_id = %s
                   AND g.kind = 'speculative'
                RETURNING branch_id
                """,
                (now, branch_uuid, group_uuid, user_id),
            )
            updated = await cur.fetchone()
            if updated is None:
                return None
            await cur.execute(
                f'SELECT {_GROUP_COLUMNS} FROM app.fork_groups WHERE group_id = %s AND user_id = %s',
                (group_uuid, user_id),
            )
            group_row = await cur.fetchone()
            await cur.execute(
                f'SELECT {_BRANCH_COLUMNS} FROM app.fork_group_branches WHERE branch_id = %s AND group_id = %s',
                (branch_uuid, group_uuid),
            )
            branch_row = await cur.fetchone()
        if group_row is None or branch_row is None:  # pragma: no cover - защита гонки удаления
            return None
        return _to_group(group_row), _to_branch(branch_row)


class _ExistingConnection:
    """Контекст-обёртка уже открытого соединения внешней транзакции."""

    def __init__(self, conn: AsyncConnection[Any]) -> None:
        self._conn = conn

    async def __aenter__(self) -> AsyncConnection[Any]:
        return self._conn

    async def __aexit__(self, *_exc: object) -> bool:
        return False
