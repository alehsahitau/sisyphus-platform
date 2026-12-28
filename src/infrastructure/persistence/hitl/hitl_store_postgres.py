# ruff: noqa: S608 - весь SQL статический; подставляются только константы списков колонок.
"""PostgreSQL-реализации журнала операций и durable HITL (`app.operations`/`app.proposals`/`app.decisions`).

Используют общий пул `psycopg_pool.AsyncConnectionPool` из `PostgresPersistenceRuntime`.
Атомарность решений обеспечивается одним `UPDATE ... WHERE status='pending' RETURNING`
внутри транзакции вместе с вставкой решения: два конкурентных «Approve» не применят правку дважды.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast

from psycopg.types.json import Jsonb

from src.application.approvals.dto import (
    Decision,
    DecisionValue,
    OperationRecord,
    OperationStatus,
    Proposal,
    ProposalStatus,
)
from src.application.approvals.ports import ProposalDecisionContext
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence
    from datetime import datetime

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

_log = get_logger(__name__)

_OPERATION_COLUMNS = (
    'operation_id, run_id, tool_name, payload_hash, status, request, result, '
    'error_code, error_message, created_at, updated_at, committed_at'
)

_PROPOSAL_COLUMNS = (
    'proposal_id, run_id, conversation_id, user_id, profile_id, section, before_text, after_text, '
    'rationale, base_version, proposal_hash, batch_id, action_index, status, tool_call_id, '
    'origin_subagent, created_at, updated_at, decided_at, evidence'
)

_DECISION_COLUMNS = (
    'decision_id, proposal_id, actor_id, decision, comment, edited_after_text, created_at, '
    'actor_kind, autonomy_mode, autonomy_outcome'
)


def _to_operation(row: dict[str, Any]) -> OperationRecord:
    """Преобразовать строку `app.operations` в DTO."""
    return OperationRecord(
        operation_id=str(row['operation_id']),
        run_id=str(row['run_id']),
        tool_name=str(row['tool_name']),
        payload_hash=str(row['payload_hash']),
        status=OperationStatus(str(row['status'])),
        request=dict(row['request'] or {}),
        result=dict(row['result']) if row['result'] is not None else None,
        error_code=row['error_code'],
        error_message=row['error_message'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        committed_at=row['committed_at'],
    )


def _to_proposal(row: dict[str, Any]) -> Proposal:
    """Преобразовать строку `app.proposals` в DTO."""
    return Proposal(
        proposal_id=str(row['proposal_id']),
        run_id=str(row['run_id']),
        conversation_id=str(row['conversation_id']),
        user_id=str(row['user_id']),
        profile_id=str(row['profile_id']),
        section=str(row['section']),
        before_text=str(row['before_text']),
        after_text=str(row['after_text']),
        rationale=str(row['rationale'] or ''),
        base_version=int(row['base_version']),
        proposal_hash=str(row['proposal_hash']),
        batch_id=str(row['batch_id'] or ''),
        action_index=int(row['action_index'] or 0),
        status=ProposalStatus(str(row['status'])),
        tool_call_id=row['tool_call_id'],
        origin_subagent=str(row['origin_subagent'] or ''),
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        decided_at=row['decided_at'],
        evidence=dict(row['evidence'] or {}),
    )


def _to_decision(row: Mapping[str, Any]) -> Decision:
    """Преобразовать строку `app.decisions` в DTO (старые строки — `actor_kind=user`)."""
    return Decision(
        decision_id=str(row['decision_id']),
        proposal_id=str(row['proposal_id']),
        actor_id=str(row['actor_id']),
        decision=cast('DecisionValue', str(row['decision'])),
        comment=str(row['comment'] or ''),
        edited_after_text=str(row.get('edited_after_text') or ''),
        created_at=row['created_at'],
        actor_kind=str(row.get('actor_kind') or 'user'),
        autonomy_mode=row.get('autonomy_mode'),
        autonomy_outcome=row.get('autonomy_outcome'),
    )


class _PoolBound:
    """Общая привязка к пулу или уже открытой транзакции."""

    def __init__(self, *, pool: AsyncConnectionPool[Any], conn: AsyncConnection[Any] | None = None) -> None:
        self._pool = pool
        self._conn = conn

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[AsyncConnection[Any]]:
        """Вернуть транзакционное соединение либо взять новое из пула."""
        if self._conn is not None:
            yield self._conn
            return
        async with self._pool.connection() as conn:
            yield conn

    @asynccontextmanager
    async def _transaction(self, conn: AsyncConnection[Any]) -> AsyncGenerator[None]:
        """Открыть транзакцию только для самостоятельного соединения."""
        if self._conn is not None:
            yield
            return
        async with conn.transaction():
            yield


class PostgresWriteOperationJournal(_PoolBound):
    """Журнал write-операций в `app.operations`."""

    async def begin(
        self,
        *,
        operation_id: str,
        run_id: str,
        tool_name: str,
        payload_hash: str,
        request: Mapping[str, object],
        now: datetime,
    ) -> tuple[OperationRecord, bool]:
        """Создать операцию либо вернуть существующую с тем же payload."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.operations (
                    operation_id, run_id, tool_name, payload_hash, status, request, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, tool_name, payload_hash) DO NOTHING
                RETURNING {_OPERATION_COLUMNS}
                """,
                (
                    operation_id,
                    run_id,
                    tool_name,
                    payload_hash,
                    OperationStatus.PENDING.value,
                    Jsonb(dict(request)),
                    now,
                    now,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_operation(row), True
            await cur.execute(
                f"""
                SELECT {_OPERATION_COLUMNS} FROM app.operations
                 WHERE run_id = %s AND tool_name = %s AND payload_hash = %s
                """,
                (run_id, tool_name, payload_hash),
            )
            existing = await cur.fetchone()
            if existing is None:  # pragma: no cover - гонка исключена уникальным индексом
                raise RuntimeError('Не удалось ни создать, ни прочитать операцию')
            return _to_operation(existing), False

    async def get(self, operation_id: str) -> OperationRecord | None:
        """Вернуть операцию по ключу."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_OPERATION_COLUMNS} FROM app.operations WHERE operation_id = %s',
                (operation_id,),
            )
            row = await cur.fetchone()
        return _to_operation(row) if row is not None else None

    async def commit(self, *, operation_id: str, result: Mapping[str, object], now: datetime) -> OperationRecord | None:
        """Зафиксировать результат (идемпотентно)."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.operations
                   SET status = %s, result = %s, updated_at = %s, committed_at = %s
                 WHERE operation_id = %s AND status <> %s
                RETURNING {_OPERATION_COLUMNS}
                """,
                (
                    OperationStatus.COMMITTED.value,
                    Jsonb(dict(result)),
                    now,
                    now,
                    operation_id,
                    OperationStatus.COMMITTED.value,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                await cur.execute(
                    f'SELECT {_OPERATION_COLUMNS} FROM app.operations WHERE operation_id = %s',
                    (operation_id,),
                )
                row = await cur.fetchone()
            return _to_operation(row) if row is not None else None

    async def fail(
        self,
        *,
        operation_id: str,
        error_code: str,
        error_message: str,
        now: datetime,
    ) -> OperationRecord | None:
        """Зафиксировать типизированную ошибку."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.operations
                   SET status = %s, error_code = %s, error_message = %s, updated_at = %s
                 WHERE operation_id = %s AND status NOT IN (%s, %s)
                RETURNING {_OPERATION_COLUMNS}
                """,
                (
                    OperationStatus.FAILED.value,
                    error_code,
                    error_message,
                    now,
                    operation_id,
                    OperationStatus.COMMITTED.value,
                    OperationStatus.FAILED.value,
                ),
            )
            row = await cur.fetchone()
        return _to_operation(row) if row is not None else await self.get(operation_id)

    async def mark_unknown(self, *, operation_id: str, now: datetime) -> OperationRecord | None:
        """Пометить операцию как `unknown`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.operations
                   SET status = %s, updated_at = %s
                 WHERE operation_id = %s AND status NOT IN (%s, %s)
                RETURNING {_OPERATION_COLUMNS}
                """,
                (
                    OperationStatus.UNKNOWN.value,
                    now,
                    operation_id,
                    OperationStatus.COMMITTED.value,
                    OperationStatus.UNKNOWN.value,
                ),
            )
            row = await cur.fetchone()
        return _to_operation(row) if row is not None else await self.get(operation_id)


class PostgresProposalRepository(_PoolBound):
    """Предложения и решения в `app.proposals` / `app.decisions`."""

    async def create(self, proposal: Proposal) -> Proposal:
        """Сохранить предложение (идемпотентно по `(run_id, proposal_hash)`)."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.proposals (
                    proposal_id, run_id, conversation_id, user_id, profile_id, section,
                    before_text, after_text, rationale, base_version, proposal_hash,
                    batch_id, action_index, status, tool_call_id, origin_subagent,
                    created_at, updated_at, evidence
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, batch_id, proposal_hash) DO NOTHING
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (
                    proposal.proposal_id,
                    proposal.run_id,
                    proposal.conversation_id,
                    proposal.user_id,
                    proposal.profile_id,
                    proposal.section,
                    proposal.before_text,
                    proposal.after_text,
                    proposal.rationale,
                    proposal.base_version,
                    proposal.proposal_hash,
                    proposal.batch_id,
                    proposal.action_index,
                    proposal.status.value,
                    proposal.tool_call_id,
                    proposal.origin_subagent,
                    proposal.created_at,
                    proposal.updated_at,
                    Jsonb(proposal.evidence or {}),
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                _log.debug(
                    'предложение HITL сохранено',
                    extra={'proposal_id': proposal.proposal_id, 'run_id': proposal.run_id, 'section': proposal.section},
                )
                return _to_proposal(row)
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = %s AND batch_id = %s AND proposal_hash = %s
                """,
                (proposal.run_id, proposal.batch_id, proposal.proposal_hash),
            )
            existing = await cur.fetchone()
            if existing is None:  # pragma: no cover - гонка исключена уникальным индексом
                raise RuntimeError('Не удалось ни создать, ни прочитать предложение')
            return _to_proposal(existing)

    async def get(self, proposal_id: str) -> Proposal | None:
        """Вернуть предложение по идентификатору."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_PROPOSAL_COLUMNS} FROM app.proposals WHERE proposal_id = %s',
                (proposal_id,),
            )
            row = await cur.fetchone()
        return _to_proposal(row) if row is not None else None

    async def list_by_ids(self, proposal_ids: Sequence[str], *, user_id: str) -> tuple[Proposal, ...]:
        """Вернуть предложения владельца по набору id одним запросом в порядке списка."""
        ids = list(dict.fromkeys(proposal_ids))
        if not ids:
            return ()
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE proposal_id = ANY(%s) AND user_id = %s
                """,
                (ids, user_id),
            )
            rows = await cur.fetchall()
        by_id = {str(row['proposal_id']): _to_proposal(row) for row in rows}
        return tuple(by_id[proposal_id] for proposal_id in ids if proposal_id in by_id)

    async def find_by_run(self, *, run_id: str, proposal_hash: str) -> Proposal | None:
        """Найти самое свежее предложение запуска по хэшу diff (текущий batch)."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = %s AND proposal_hash = %s
                 ORDER BY created_at DESC, action_index DESC, batch_id DESC
                 LIMIT 1
                """,
                (run_id, proposal_hash),
            )
            row = await cur.fetchone()
        return _to_proposal(row) if row is not None else None

    async def find_pending_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть ожидающие решения предложения одного interrupt'а."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = %s AND batch_id = %s AND status = %s
                 ORDER BY action_index, created_at
                """,
                (run_id, batch_id, ProposalStatus.PENDING.value),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_by_batch(self, *, run_id: str, batch_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения одного interrupt'а в порядке `action_index`."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = %s AND batch_id = %s
                 ORDER BY action_index, created_at
                """,
                (run_id, batch_id),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_by_run(self, *, run_id: str) -> tuple[Proposal, ...]:
        """Вернуть все предложения запуска в порядке создания."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = %s
                 ORDER BY created_at, action_index
                """,
                (run_id,),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_by_runs(self, *, run_ids: Sequence[str]) -> dict[str, tuple[Proposal, ...]]:
        """Вернуть предложения набора запусков одним SELECT с группировкой по run_id."""
        ids = list(dict.fromkeys(run_ids))
        if not ids:
            return {}
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE run_id = ANY(%s)
                 ORDER BY run_id, created_at, action_index
                """,
                (ids,),
            )
            rows = await cur.fetchall()
        grouped: dict[str, list[Proposal]] = {}
        for row in rows:
            proposal = _to_proposal(row)
            grouped.setdefault(proposal.run_id, []).append(proposal)
        return {run_id: tuple(grouped[run_id]) for run_id in ids if run_id in grouped}

    async def expire_pending_by_run(self, *, run_id: str, now: datetime) -> int:
        """Погасить все `pending`-предложения запуска."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.proposals
                   SET status = %s, updated_at = %s
                 WHERE run_id = %s AND status = %s
                """,
                (ProposalStatus.EXPIRED.value, now, run_id, ProposalStatus.PENDING.value),
            )
            return max(0, int(cur.rowcount))

    async def list_pending(self, *, limit: int = 500) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения в порядке создания."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE status = %s
                 ORDER BY created_at
                 LIMIT %s
                """,
                (ProposalStatus.PENDING.value, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_run_ids_with_pending(self, *, run_ids: Sequence[str]) -> tuple[str, ...]:
        """Вернуть id запусков набора, у которых есть `pending`-предложение."""
        ids = list(dict.fromkeys(run_ids))
        if not ids:
            return ()
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT DISTINCT run_id FROM app.proposals
                 WHERE run_id = ANY(%s) AND status = %s
                 ORDER BY run_id
                """,
                (ids, ProposalStatus.PENDING.value),
            )
            rows = await cur.fetchall()
        return tuple(str(row['run_id']) for row in rows)

    async def expire_pending_many(self, proposal_ids: Sequence[str], *, now: datetime) -> tuple[Proposal, ...]:
        """Погасить перечисленные `pending`-предложения одним UPDATE."""
        ids = list(dict.fromkeys(proposal_ids))
        if not ids:
            return ()
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.proposals
                   SET status = %s, updated_at = %s
                 WHERE proposal_id = ANY(%s) AND status = %s
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (
                    ProposalStatus.EXPIRED.value,
                    now,
                    ids,
                    ProposalStatus.PENDING.value,
                ),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_pending_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть `pending`-предложения владельца в порядке создания."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE status = %s AND user_id = %s
                 ORDER BY created_at
                 LIMIT %s
                """,
                (ProposalStatus.PENDING.value, user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def list_recent_for_user(self, *, user_id: str, limit: int = 200) -> tuple[Proposal, ...]:
        """Вернуть все предложения владельца, свежие сверху."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_PROPOSAL_COLUMNS} FROM app.proposals
                 WHERE user_id = %s
                 ORDER BY created_at DESC
                 LIMIT %s
                """,
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def expire(self, proposal_id: str, *, now: datetime) -> Proposal | None:
        """Перевести `pending`-предложение в `expired` (идемпотентно)."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.proposals
                   SET status = %s, updated_at = %s
                 WHERE proposal_id = %s AND status = %s
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (ProposalStatus.EXPIRED.value, now, proposal_id, ProposalStatus.PENDING.value),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_proposal(row)
        return await self.get(proposal_id)

    async def get_decision(self, proposal_id: str) -> Decision | None:
        """Вернуть записанное решение по предложению."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_DECISION_COLUMNS} FROM app.decisions WHERE proposal_id = %s',
                (proposal_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return _to_decision(row)

    async def get_decisions(self, proposal_ids: Sequence[str]) -> dict[str, Decision]:
        """Вернуть записанные решения по набору предложений одним запросом."""
        ids = list(proposal_ids)
        if not ids:
            return {}
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_DECISION_COLUMNS} FROM app.decisions WHERE proposal_id = ANY(%s)',
                (ids,),
            )
            rows = await cur.fetchall()
        return {str(row['proposal_id']): _to_decision(row) for row in rows}

    async def decide(self, *, decision: Decision, now: datetime) -> Proposal | None:
        """Записать решение и перевести предложение из `pending` (атомарно)."""
        new_status = ProposalStatus.APPROVED if decision.decision == 'approve' else ProposalStatus.REJECTED
        # UPDATE proposal и INSERT decision — одной транзакцией: крэш между ними оставит proposal решённым без записи решения.
        async with self._connection() as conn, self._transaction(conn), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.proposals
                   SET status = %s, decided_at = %s, updated_at = %s
                 WHERE proposal_id = %s AND status = %s
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (new_status.value, now, now, decision.proposal_id, ProposalStatus.PENDING.value),
            )
            row = await cur.fetchone()
            if row is None:
                # Уже решено (идемпотентность) или не найдено: читаем тем же соединением, без второго из пула.
                await cur.execute(
                    f'SELECT {_PROPOSAL_COLUMNS} FROM app.proposals WHERE proposal_id = %s',
                    (decision.proposal_id,),
                )
                row = await cur.fetchone()
                return _to_proposal(row) if row is not None else None
            await cur.execute(
                f"""
                INSERT INTO app.decisions ({_DECISION_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (proposal_id) DO NOTHING
                """,
                (
                    decision.decision_id,
                    decision.proposal_id,
                    decision.actor_id,
                    decision.decision,
                    decision.comment,
                    decision.edited_after_text,
                    decision.created_at,
                    decision.actor_kind,
                    decision.autonomy_mode,
                    decision.autonomy_outcome,
                ),
            )
        _log.debug(
            'решение HITL записано',
            extra={'proposal_id': decision.proposal_id, 'decision_id': decision.decision_id},
        )
        return _to_proposal(row)


class PostgresProposalDecisionUnitOfWork:
    """UoW решения HITL: блокировка proposal+run и общая транзакция для всех портов."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Собрать UoW поверх общего пула."""
        self._pool = pool

    @asynccontextmanager
    async def begin(self, *, proposal_id: str) -> AsyncGenerator[ProposalDecisionContext]:
        """Открыть транзакцию и заблокировать proposal и его run."""
        from src.application.errors import NotFoundError  # noqa: PLC0415 - локально: модуль не тянет errors на импорте
        from src.application.events import RunStatus  # noqa: PLC0415 - локально: модуль не тянет events на импорте

        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_PROPOSAL_COLUMNS} FROM app.proposals WHERE proposal_id = %s FOR UPDATE',
                (proposal_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError('Предложение не найдено.', details={'proposal_id': proposal_id})
            proposal = _to_proposal(row)
            await cur.execute(
                'SELECT status FROM app.runs WHERE run_id = %s FOR UPDATE',
                (proposal.run_id,),
            )
            run_row = await cur.fetchone()
            run_status = RunStatus(str(run_row['status'])) if run_row is not None else None
            yield ProposalDecisionContext(
                proposal=proposal,
                run_status=run_status,
                proposals=PostgresProposalRepository(pool=self._pool, conn=conn),
                journal=PostgresWriteOperationJournal(pool=self._pool, conn=conn),
            )
