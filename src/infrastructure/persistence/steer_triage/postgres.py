# ruff: noqa: S608 - весь SQL статический; подставляются только константы колонок.
"""PostgreSQL-хранилище предложений отдельной ветки SmartSteerTriage.

Все чтения и переходы owner-scoped; идемпотентность по `(run_id, idempotency_key)`
и лимит pending на запуск проверяются под advisory-lock запуска в одной
транзакции. Исходный текст очищается CAS-переходом из `pending`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg.rows import dict_row

from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.runs.queue import QUEUEABLE_RUN_STATUSES
from src.domain.steer_triage import SteerBranchProposal, SteerBranchProposalStatus
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresSteerProposalRepository']

_log = get_logger(__name__)

_COLUMNS = (
    'proposal_id, user_id, conversation_id, run_id, content, idempotency_key, '
    'content_fingerprint, status, resolved_conversation_id, resolved_run_id, '
    'resolved_message_id, created_at, updated_at, decided_at'
)
_P_COLUMNS = (
    'p.proposal_id, p.user_id, p.conversation_id, p.run_id, p.content, p.idempotency_key, '
    'p.content_fingerprint, p.status, p.resolved_conversation_id, p.resolved_run_id, '
    'p.resolved_message_id, p.created_at, p.updated_at, p.decided_at'
)
_RESOLVED_STATUSES = frozenset(
    {
        SteerBranchProposalStatus.ACCEPTED,
        SteerBranchProposalStatus.ENQUEUED,
        SteerBranchProposalStatus.DISMISSED,
        SteerBranchProposalStatus.EXPIRED,
    }
)


def _to_proposal(row: dict[str, Any]) -> SteerBranchProposal:
    """Преобразовать строку `app.steer_branch_proposals` в доменную запись."""
    return SteerBranchProposal(
        proposal_id=str(row['proposal_id']),
        user_id=str(row['user_id']),
        conversation_id=str(row['conversation_id']),
        run_id=str(row['run_id']),
        content=str(row['content']),
        idempotency_key=str(row['idempotency_key']),
        content_fingerprint=str(row['content_fingerprint']),
        status=SteerBranchProposalStatus(str(row['status'])),
        resolved_conversation_id=row['resolved_conversation_id'],
        resolved_run_id=row['resolved_run_id'],
        resolved_message_id=row['resolved_message_id'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        decided_at=row['decided_at'],
    )


class PostgresSteerProposalRepository:
    """Owner-scoped реализация `SteerProposalRepositoryPort` на общем пуле."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к пулу соединений."""
        self._pool = pool

    async def create_pending(
        self,
        proposal: SteerBranchProposal,
        *,
        pending_limit: int,
    ) -> tuple[SteerBranchProposal, bool]:
        """Идемпотентно вставить pending-предложение под advisory-lock запуска."""
        if not proposal.content.strip():
            raise InvalidCommandError('Текст предложения пуст.', details={'reason': 'empty_text'})
        if pending_limit < 1:
            raise ValueError('pending_limit должен быть >= 1')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (f'steer:{proposal.run_id}',),
            )
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.steer_branch_proposals WHERE run_id = %s AND idempotency_key = %s',
                (proposal.run_id, proposal.idempotency_key),
            )
            existing = await cur.fetchone()
            if existing is not None:
                return self._existing(existing, proposal.content_fingerprint)
            await cur.execute(
                "SELECT count(*) AS n FROM app.steer_branch_proposals WHERE run_id = %s AND status = 'pending'",
                (proposal.run_id,),
            )
            pending_row = await cur.fetchone()
            pending = int(pending_row['n']) if pending_row is not None else 0
            if pending >= pending_limit:
                raise InvalidCommandError(
                    f'Лимит предложений ветки для запуска: не больше {pending_limit}.',
                    details={'reason': 'steer_proposal_limit', 'limit': pending_limit},
                )
            await cur.execute(
                f"""
                INSERT INTO app.steer_branch_proposals
                    (proposal_id, user_id, conversation_id, run_id, content, idempotency_key,
                     content_fingerprint, status, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
                ON CONFLICT (run_id, idempotency_key) DO NOTHING
                RETURNING {_COLUMNS}
                """,
                (
                    UUID(proposal.proposal_id),
                    proposal.user_id,
                    proposal.conversation_id,
                    proposal.run_id,
                    proposal.content,
                    proposal.idempotency_key,
                    proposal.content_fingerprint,
                    proposal.created_at,
                    proposal.updated_at or proposal.created_at,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_proposal(row), True
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.steer_branch_proposals WHERE run_id = %s AND idempotency_key = %s',
                (proposal.run_id, proposal.idempotency_key),
            )
            conflict = await cur.fetchone()
            if conflict is None:  # pragma: no cover - защита от гонки удаления запуска
                raise RuntimeError('предложение ветки не сохранено')
            return self._existing(conflict, proposal.content_fingerprint)

    @staticmethod
    def _existing(row: dict[str, Any], fingerprint: str) -> tuple[SteerBranchProposal, bool]:
        """Вернуть существующее предложение или конфликт ключа идемпотентности."""
        stored = _to_proposal(row)
        if stored.content_fingerprint != fingerprint:
            raise IdempotencyConflictError(
                'Ключ идемпотентности уже связан с другим сообщением.',
                details={'run_id': stored.run_id, 'idempotency_key': stored.idempotency_key},
            )
        return stored, False

    async def get_for_user(self, *, user_id: str, proposal_id: str) -> SteerBranchProposal | None:
        """Вернуть предложение владельца; чужое неотличимо от отсутствующего."""
        try:
            parsed_id = UUID(proposal_id)
        except (TypeError, ValueError) as exc:
            _log.warning(
                'steer triage: невалидный идентификатор предложения',
                extra={'code': 'steer_proposal_invalid_id', 'error_type': type(exc).__name__},
            )
            return None
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.steer_branch_proposals WHERE user_id = %s AND proposal_id = %s',
                (user_id, parsed_id),
            )
            row = await cur.fetchone()
        return _to_proposal(row) if row is not None else None

    async def find_by_idempotency(
        self,
        *,
        user_id: str,
        run_id: str,
        idempotency_key: str,
    ) -> SteerBranchProposal | None:
        """Найти предложение владельца по `(run_id, idempotency_key)`."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.steer_branch_proposals '
                'WHERE user_id = %s AND run_id = %s AND idempotency_key = %s',
                (user_id, run_id, idempotency_key),
            )
            row = await cur.fetchone()
        return _to_proposal(row) if row is not None else None

    async def list_pending_for_active_run(
        self,
        *,
        user_id: str,
        conversation_id: str,
        run_id: str,
        limit: int = 10,
    ) -> tuple[SteerBranchProposal, ...]:
        """Вернуть pending-предложения только у активного запуска владельца."""
        active_statuses = sorted(status.value for status in QUEUEABLE_RUN_STATUSES)
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_P_COLUMNS}
                  FROM app.steer_branch_proposals AS p
                  JOIN app.runs AS r
                    ON r.run_id = p.run_id AND r.user_id = p.user_id
                 WHERE p.user_id = %s
                   AND p.conversation_id = %s
                   AND p.run_id = %s
                   AND p.status = 'pending'
                   AND r.status = ANY(%s::text[])
                 ORDER BY p.created_at DESC, p.proposal_id DESC
                 LIMIT %s
                """,
                (user_id, conversation_id, run_id, active_statuses, max(1, limit)),
            )
            rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def count_pending(self, *, user_id: str, run_id: str) -> int:
        """Посчитать pending-предложения запуска владельца."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'SELECT count(*) AS n FROM app.steer_branch_proposals '
                "WHERE user_id = %s AND run_id = %s AND status = 'pending'",
                (user_id, run_id),
            )
            row = await cur.fetchone()
        return int(row['n']) if row is not None else 0

    async def transition_pending(
        self,
        *,
        user_id: str,
        proposal_id: str,
        new_status: SteerBranchProposalStatus,
        now: datetime,
        resolved_conversation_id: str | None = None,
        resolved_run_id: str | None = None,
        resolved_message_id: str | None = None,
    ) -> SteerBranchProposal | None:
        """CAS `pending -> new_status` с очисткой исходного текста и временем решения."""
        if new_status not in _RESOLVED_STATUSES:
            raise ValueError(f'недопустимый статус разрешения предложения: {new_status.value}')
        try:
            parsed_id = UUID(proposal_id)
        except (TypeError, ValueError) as exc:
            _log.warning(
                'steer triage: невалидный идентификатор предложения',
                extra={'code': 'steer_proposal_transition_invalid_id', 'error_type': type(exc).__name__},
            )
            return None
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE app.steer_branch_proposals
                   SET status = %s,
                       content = '',
                       resolved_conversation_id = %s,
                       resolved_run_id = %s,
                       resolved_message_id = %s,
                       decided_at = %s,
                       updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'pending'
                RETURNING {_COLUMNS}
                """,
                (
                    new_status.value,
                    resolved_conversation_id,
                    resolved_run_id,
                    resolved_message_id,
                    now,
                    now,
                    user_id,
                    parsed_id,
                ),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return _to_proposal(row)
