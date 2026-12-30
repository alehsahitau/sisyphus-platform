# ruff: noqa: S608 - весь SQL статический; подставляются только константы колонок.
"""PostgreSQL control plane куратора скиллов: состояние, очередь, предложения.

Контент предложений и снимков истории живёт в S3; таблицы хранят только
идентификаторы, статусы, отпечатки и watermark. Все пользовательские чтения и
переходы owner-scoped; lease и фиксация проверяют `attempts`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from psycopg.errors import UniqueViolation

from src.application.errors import VersionConflictError
from src.application.memory_workspace.dto import MemoryCurationMessage, MemoryCurationRun
from src.application.skill_curator.dto import (
    PreparedSkillProposal,
    SkillCurationCommit,
    SkillCurationCommitKind,
    SkillCurationCommitResult,
    SkillCurationJob,
    SkillCuratorState,
    SkillProposal,
)
from src.infrastructure.persistence.sql_visibility import (
    CURATION_EXCLUDED_EXECUTION_CLASSES_SQL,
    VISIBLE_MESSAGE_PREDICATE_M,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresSkillCuratorRepository']

_JOB_COLUMNS = (
    'job_id, user_id, "trigger", status, lease_until, attempts, error_code, '
    'created_at, updated_at, finished_at, window_upper_bound, requeue_count'
)
_STATE_COLUMNS = (
    'user_id, update_paused, automode_enabled, automode_scope, automode_min_confidence, '
    'last_curated_at, last_curated_run_created_at, last_curated_run_id, updated_at'
)
_PROPOSAL_COLUMNS = (
    'proposal_id, user_id, source_job_id, kind, target_skill_id, status, base_revision, '
    'proposed_fingerprint, dedupe_key, object_key, rationale_chars, source_conversation_ids, '
    'auto_mode, auto_reason, risk_score, applied_mode, previous_revision, applied_revision, '
    'applied_skill_id, last_error_code, created_at, updated_at, decided_at, applied_at, rolled_back_at'
)


def _to_job(row: dict[str, Any]) -> SkillCurationJob:
    """Преобразовать строку задачи в DTO."""
    return SkillCurationJob(
        job_id=UUID(str(row['job_id'])),
        user_id=str(row['user_id']),
        trigger=str(row['trigger']),
        status=str(row['status']),
        lease_until=row['lease_until'],
        attempts=int(row['attempts']),
        error_code=row['error_code'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        finished_at=row['finished_at'],
        window_upper_bound=row.get('window_upper_bound'),
        requeue_count=int(row.get('requeue_count') or 0),
    )


def _to_state(row: dict[str, Any]) -> SkillCuratorState:
    """Преобразовать строку состояния в DTO."""
    return SkillCuratorState(
        user_id=str(row['user_id']),
        update_paused=bool(row['update_paused']),
        automode_enabled=bool(row['automode_enabled']),
        automode_scope=str(row['automode_scope']),
        automode_min_confidence=float(row['automode_min_confidence']),
        last_curated_at=row['last_curated_at'],
        last_curated_run_created_at=row['last_curated_run_created_at'],
        last_curated_run_id=row['last_curated_run_id'],
        updated_at=row['updated_at'],
    )


def _to_proposal(row: dict[str, Any]) -> SkillProposal:
    """Преобразовать строку предложения в DTO."""
    sources = row.get('source_conversation_ids') or ()
    return SkillProposal(
        proposal_id=UUID(str(row['proposal_id'])),
        user_id=str(row['user_id']),
        source_job_id=UUID(str(row['source_job_id'])) if row['source_job_id'] is not None else None,
        kind=str(row['kind']),
        target_skill_id=row['target_skill_id'],
        status=str(row['status']),
        base_revision=row['base_revision'],
        proposed_fingerprint=str(row['proposed_fingerprint']),
        dedupe_key=str(row['dedupe_key']),
        object_key=str(row['object_key']),
        rationale_chars=int(row['rationale_chars']),
        source_conversation_ids=tuple(str(item) for item in sources),
        auto_mode=str(row['auto_mode']),
        auto_reason=row['auto_reason'],
        risk_score=float(row['risk_score']) if row['risk_score'] is not None else None,
        applied_mode=row['applied_mode'],
        previous_revision=row['previous_revision'],
        applied_revision=row['applied_revision'],
        applied_skill_id=row['applied_skill_id'],
        last_error_code=row['last_error_code'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        decided_at=row['decided_at'],
        applied_at=row['applied_at'],
        rolled_back_at=row['rolled_back_at'],
    )


class PostgresSkillCuratorRepository:
    """Реализация портов состояния, очереди и предложений куратора скиллов."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу."""
        self._pool = pool

    async def get_state(self, *, user_id: str) -> SkillCuratorState | None:
        """Вернуть состояние владельца или `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_STATE_COLUMNS} FROM app.skill_curator_state WHERE user_id = %s', (user_id,))
            row = await cur.fetchone()
            return _to_state(row) if row is not None else None

    async def ensure_state(self, *, user_id: str, now: datetime) -> SkillCuratorState:
        """Создать строку состояния при отсутствии и вернуть её."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.skill_curator_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            await cur.execute(f'SELECT {_STATE_COLUMNS} FROM app.skill_curator_state WHERE user_id = %s', (user_id,))
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('состояние куратора скиллов не создано')
            return _to_state(row)

    async def update_settings(
        self,
        *,
        user_id: str,
        automode_enabled: bool | None,
        automode_scope: str | None,
        automode_min_confidence: float | None,
        curation_paused: bool | None,
        now: datetime,
    ) -> SkillCuratorState:
        """Обновить переданные настройки владельца (None — оставить прежнее)."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.skill_curator_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            await cur.execute(
                f"""
                UPDATE app.skill_curator_state
                   SET automode_enabled = COALESCE(%s::boolean, automode_enabled),
                       automode_scope = COALESCE(%s::text, automode_scope),
                       automode_min_confidence = COALESCE(%s::double precision, automode_min_confidence),
                       update_paused = COALESCE(%s::boolean, update_paused),
                       updated_at = %s
                 WHERE user_id = %s
                RETURNING {_STATE_COLUMNS}
                """,
                (automode_enabled, automode_scope, automode_min_confidence, curation_paused, now, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('состояние куратора скиллов не найдено после обновления')
            return _to_state(row)

    async def list_due_users(
        self,
        *,
        now: datetime,
        due_before: datetime,
        limit: int,
    ) -> list[str]:
        """Вернуть пользователей с due-расписанием и новым completed-разговором."""
        del now
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT u.user_id
                  FROM app.users AS u
                  LEFT JOIN app.skill_curator_state AS s ON s.user_id = u.user_id
                 WHERE NOT EXISTS (
                       SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = u.user_id
                 )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.skill_curation_jobs AS j
                        WHERE j.user_id = u.user_id AND j.status IN ('pending', 'running')
                   )
                   AND NOT COALESCE(s.update_paused, FALSE)
                   AND (s.last_curated_at IS NULL OR s.last_curated_at <= %s)
                   AND EXISTS (
                       SELECT 1
                         FROM app.runs AS r
                        WHERE r.user_id = u.user_id
                          AND r.status = 'completed'
                          AND r.execution_class NOT IN ({CURATION_EXCLUDED_EXECUTION_CLASSES_SQL})
                          AND NOT EXISTS (
                              SELECT 1
                                FROM app.conversations AS c
                               WHERE c.conversation_id = r.conversation_id
                                 AND (c.deleted_at IS NOT NULL OR c.conversation_kind <> 'chat')
                          )
                          AND (
                              s.last_curated_run_created_at IS NULL
                              OR (r.created_at, r.run_id)
                                 > (s.last_curated_run_created_at, COALESCE(s.last_curated_run_id, ''))
                          )
                   )
                 ORDER BY s.last_curated_at ASC NULLS FIRST, u.user_id ASC
                 LIMIT %s
                """,
                (due_before, max(1, limit)),
            )
            return [str(row['user_id']) for row in await cur.fetchall()]

    async def enqueue_or_get_active(
        self,
        *,
        user_id: str,
        trigger: str,
        window_upper_bound: datetime,
        now: datetime,
    ) -> tuple[SkillCurationJob, bool]:
        """Вставить pending-job под уникальным активным индексом; вернуть `(job, создана)`."""
        job_id = uuid4()
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.skill_curation_jobs
                    (job_id, user_id, "trigger", status, window_upper_bound, created_at, updated_at)
                VALUES (%s, %s, %s, 'pending', %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {_JOB_COLUMNS}
                """,
                (job_id, user_id, trigger, window_upper_bound, now, now),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_job(row), True
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.skill_curation_jobs
                 WHERE user_id = %s AND status IN ('pending', 'running')
                 ORDER BY created_at ASC
                 LIMIT 1
                """,
                (user_id,),
            )
            existing = await cur.fetchone()
            if existing is None:
                raise RuntimeError('активная задача куратора скиллов не найдена после конфликта')
            return _to_job(existing), False

    async def list_claimable(self, *, now: datetime, limit: int) -> list[SkillCurationJob]:
        """Вернуть pending или просроченные running-jobs без паузы и tombstone."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.skill_curation_jobs AS j
                 WHERE (
                       j.status = 'pending'
                       OR (j.status = 'running' AND (j.lease_until IS NULL OR j.lease_until < %s))
                 )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.skill_curator_state AS s
                        WHERE s.user_id = j.user_id AND s.update_paused
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = j.user_id
                   )
                 ORDER BY j.created_at ASC, j.job_id ASC
                 LIMIT %s
                """,
                (now, max(1, limit)),
            )
            return [_to_job(row) for row in await cur.fetchall()]

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> SkillCurationJob | None:
        """Атомарно захватить конкретную pending/просроченную job."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                WITH candidate AS (
                    SELECT j.job_id
                      FROM app.skill_curation_jobs AS j
                     WHERE j.job_id = %s
                       AND (
                           j.status = 'pending'
                           OR (j.status = 'running' AND (j.lease_until IS NULL OR j.lease_until < %s))
                       )
                       AND NOT EXISTS (
                           SELECT 1
                             FROM app.skill_curator_state AS s
                            WHERE s.user_id = j.user_id AND s.update_paused
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = j.user_id
                       )
                     FOR UPDATE OF j SKIP LOCKED
                     LIMIT 1
                )
                UPDATE app.skill_curation_jobs AS j
                   SET status = 'running',
                       attempts = j.attempts + 1,
                       lease_until = %s::timestamptz + (%s::double precision * INTERVAL '1 second'),
                       error_code = NULL,
                       window_upper_bound = COALESCE(j.window_upper_bound, %s),
                       updated_at = %s
                  FROM candidate AS c
                 WHERE j.job_id = c.job_id
                RETURNING j.job_id, j.user_id, j."trigger", j.status, j.lease_until, j.attempts,
                          j.error_code, j.created_at, j.updated_at, j.finished_at,
                          j.window_upper_bound, j.requeue_count
                """,
                (job_id, now, now, lease_seconds, now, now),
            )
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempts: int,
        now: datetime,
        lease_seconds: float,
    ) -> bool:
        """Продлить lease только владельцу попытки с живым lease."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.skill_curation_jobs
                   SET lease_until = %s::timestamptz + (%s::double precision * INTERVAL '1 second'),
                       updated_at = %s
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                   AND lease_until IS NOT NULL AND lease_until > %s
                RETURNING job_id
                """,
                (now, lease_seconds, now, job_id, attempts, now),
            )
            return await cur.fetchone() is not None

    async def finish_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        status: str,
        now: datetime,
        error_code: str | None = None,
    ) -> bool:
        """CAS-финиш: только владелец попытки фиксирует терминальный статус."""
        if status not in {'completed', 'no_changes', 'discarded', 'failed'}:
            raise ValueError(f'недопустимый терминальный статус задачи: {status}')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.skill_curation_jobs
                   SET status = %s, error_code = %s, lease_until = NULL,
                       updated_at = %s, finished_at = %s
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                RETURNING job_id
                """,
                (status, error_code, now, now, job_id, attempts),
            )
            return await cur.fetchone() is not None

    async def defer_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        error_code: str | None,
        now: datetime,
    ) -> bool:
        """Вернуть running-job в pending без изменения состояния."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.skill_curation_jobs
                   SET status = 'pending', error_code = %s, lease_until = NULL,
                       updated_at = %s, finished_at = NULL
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                RETURNING job_id
                """,
                (error_code, now, job_id, attempts),
            )
            return await cur.fetchone() is not None

    async def get_job(self, *, job_id: UUID) -> SkillCurationJob | None:
        """Вернуть задачу по id."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_JOB_COLUMNS} FROM app.skill_curation_jobs WHERE job_id = %s', (job_id,))
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def get_active_for_user(self, *, user_id: str) -> SkillCurationJob | None:
        """Вернуть активную (`pending`/`running`) задачу пользователя."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.skill_curation_jobs
                 WHERE user_id = %s AND status IN ('pending', 'running')
                 ORDER BY created_at ASC
                 LIMIT 1
                """,
                (user_id,),
            )
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[SkillCurationJob]:
        """Вернуть задачи пользователя от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_JOB_COLUMNS} FROM app.skill_curation_jobs '
                'WHERE user_id = %s ORDER BY created_at DESC, job_id DESC LIMIT %s',
                (user_id, max(1, limit)),
            )
            return [_to_job(row) for row in await cur.fetchall()]

    async def list_runs_for_curation(
        self,
        *,
        user_id: str,
        after_created_at: datetime | None,
        after_run_id: str,
        upper_bound: datetime,
        limit: int,
    ) -> list[MemoryCurationRun]:
        """Вернуть completed-run'ы окна после watermark без research/deleted."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT r.run_id, r.conversation_id, r.created_at
                  FROM app.runs AS r
                 WHERE r.user_id = %s
                   AND r.status = 'completed'
                   AND r.execution_class NOT IN ({CURATION_EXCLUDED_EXECUTION_CLASSES_SQL})
                   AND r.created_at <= %s
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.conversations AS c
                        WHERE c.conversation_id = r.conversation_id
                          AND (c.deleted_at IS NOT NULL OR c.conversation_kind <> 'chat')
                   )
                   AND (
                       %s::timestamptz IS NULL
                       OR (r.created_at, r.run_id) > (%s, %s)
                   )
                 ORDER BY r.created_at ASC, r.run_id ASC
                 LIMIT %s
                """,
                (user_id, upper_bound, after_created_at, after_created_at, after_run_id, max(1, limit)),
            )
            rows = await cur.fetchall()
            return [
                MemoryCurationRun(
                    run_id=str(row['run_id']),
                    conversation_id=str(row['conversation_id']),
                    created_at=row['created_at'],
                )
                for row in rows
            ]

    async def list_curation_messages(
        self,
        *,
        user_id: str,
        run_ids: Sequence[str],
    ) -> list[MemoryCurationMessage]:
        """Вернуть сообщения user и финальный assistant выбранных run'ов."""
        if not run_ids:
            return []
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT m.run_id, m.role, m.content
                  FROM app.messages AS m
                  JOIN app.runs AS r ON r.run_id = m.run_id AND r.user_id = %s
                 WHERE m.run_id = ANY(%s::text[])
                   AND m.role IN ('user', 'assistant')
                   AND {VISIBLE_MESSAGE_PREDICATE_M}
                   AND (
                       m.role = 'user'
                       OR m.seq = (
                           SELECT MAX(m2.seq)
                             FROM app.messages AS m2
                            WHERE m2.run_id = m.run_id AND m2.role = 'assistant'
                       )
                   )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.conversations AS c
                        WHERE c.conversation_id = r.conversation_id
                          AND (c.deleted_at IS NOT NULL OR c.conversation_kind <> 'chat')
                   )
                 ORDER BY r.created_at ASC, r.run_id ASC, m.seq ASC
                """,
                (user_id, list(run_ids)),
            )
            rows = await cur.fetchall()
            return [
                MemoryCurationMessage(
                    run_id=str(row['run_id']),
                    role=str(row['role']),
                    content=str(row['content']),
                )
                for row in rows
            ]

    async def finalize_skill_curation(self, commit: SkillCurationCommit) -> SkillCurationCommitResult:
        """Атомарно зафиксировать предложения, watermark и статус job."""
        now = commit.now
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.skill_curator_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (commit.user_id, now),
            )
            await cur.execute(
                'SELECT update_paused FROM app.skill_curator_state WHERE user_id = %s FOR UPDATE',
                (commit.user_id,),
            )
            state_row = await cur.fetchone()
            if state_row is None:
                raise RuntimeError('состояние куратора скиллов не найдено')
            await cur.execute(
                f'SELECT {_JOB_COLUMNS} FROM app.skill_curation_jobs WHERE job_id = %s AND user_id = %s FOR UPDATE',
                (commit.job_id, commit.user_id),
            )
            job_row = await cur.fetchone()
            if job_row is None or str(job_row['status']) != 'running' or int(job_row['attempts']) != commit.attempts:
                return SkillCurationCommitResult(kind=SkillCurationCommitKind.JOB_LOST)
            if bool(state_row['update_paused']):
                await cur.execute(
                    """
                    UPDATE app.skill_curation_jobs
                       SET status = 'pending', error_code = 'paused', lease_until = NULL,
                           updated_at = %s, finished_at = NULL
                     WHERE job_id = %s AND status = 'running' AND attempts = %s
                    """,
                    (now, commit.job_id, commit.attempts),
                )
                return SkillCurationCommitResult(kind=SkillCurationCommitKind.PAUSED, error_code='paused')
            if not commit.proposals:
                await self._update_watermark(cur, commit, now)
                await cur.execute(
                    """
                    UPDATE app.skill_curation_jobs
                       SET status = 'no_changes', error_code = NULL, lease_until = NULL,
                           updated_at = %s, finished_at = %s
                     WHERE job_id = %s AND status = 'running' AND attempts = %s
                    """,
                    (now, now, commit.job_id, commit.attempts),
                )
                return SkillCurationCommitResult(kind=SkillCurationCommitKind.NO_CHANGES)
            inserted: list[UUID] = []
            for proposal in commit.proposals:
                inserted_id = await self._insert_proposal(cur, commit, proposal, now)
                if inserted_id is not None:
                    inserted.append(inserted_id)
            await self._update_watermark(cur, commit, now)
            await cur.execute(
                """
                UPDATE app.skill_curation_jobs
                   SET status = 'completed', error_code = NULL, lease_until = NULL,
                       updated_at = %s, finished_at = %s
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                """,
                (now, now, commit.job_id, commit.attempts),
            )
            return SkillCurationCommitResult(
                kind=SkillCurationCommitKind.COMPLETED,
                inserted_proposal_ids=tuple(inserted),
            )

    @staticmethod
    async def _insert_proposal(
        cur: Any,
        commit: SkillCurationCommit,
        proposal: PreparedSkillProposal,
        now: datetime,
    ) -> UUID | None:
        """Вставить предложение; существующий dedupe-ключ пропускается."""
        await cur.execute(
            """
            INSERT INTO app.skill_proposals
                (proposal_id, user_id, source_job_id, kind, target_skill_id, status,
                 base_revision, proposed_fingerprint, dedupe_key, object_key,
                 rationale_chars, source_conversation_ids, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s::text[], %s, %s)
            ON CONFLICT (user_id, dedupe_key) DO NOTHING
            RETURNING proposal_id
            """,
            (
                proposal.proposal_id,
                commit.user_id,
                commit.job_id,
                proposal.kind,
                proposal.target_skill_id,
                proposal.base_revision,
                proposal.proposed_fingerprint,
                proposal.dedupe_key,
                proposal.object_key,
                proposal.rationale_chars,
                list(proposal.source_conversation_ids),
                now,
                now,
            ),
        )
        row = await cur.fetchone()
        return UUID(str(row['proposal_id'])) if row is not None else None

    @staticmethod
    async def _update_watermark(cur: Any, commit: SkillCurationCommit, now: datetime) -> None:
        """Сдвинуть watermark окна и отметку последней курации."""
        await cur.execute(
            """
            UPDATE app.skill_curator_state
               SET last_curated_at = %s,
                   last_curated_run_created_at = %s,
                   last_curated_run_id = %s,
                   updated_at = %s
             WHERE user_id = %s
            """,
            (
                now,
                commit.watermark_created_at,
                commit.watermark_run_id,
                now,
                commit.user_id,
            ),
        )

    async def get_proposal(self, *, user_id: str, proposal_id: UUID) -> SkillProposal | None:
        """Вернуть предложение владельца; чужое неотличимо от отсутствующего."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_PROPOSAL_COLUMNS} FROM app.skill_proposals WHERE user_id = %s AND proposal_id = %s',
                (user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def list_proposals(
        self,
        *,
        user_id: str,
        status: str | None,
        limit: int,
    ) -> list[SkillProposal]:
        """Вернуть предложения владельца от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            if status is None:
                await cur.execute(
                    f'SELECT {_PROPOSAL_COLUMNS} FROM app.skill_proposals '
                    'WHERE user_id = %s ORDER BY created_at DESC, proposal_id DESC LIMIT %s',
                    (user_id, max(1, limit)),
                )
            else:
                await cur.execute(
                    f'SELECT {_PROPOSAL_COLUMNS} FROM app.skill_proposals '
                    'WHERE user_id = %s AND status = %s ORDER BY created_at DESC, proposal_id DESC LIMIT %s',
                    (user_id, status, max(1, limit)),
                )
            return [_to_proposal(row) for row in await cur.fetchall()]

    async def begin_apply(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `pending -> applying`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET status = 'applying', last_error_code = NULL, updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'pending'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (now, user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def mark_applied(
        self,
        *,
        user_id: str,
        proposal_id: UUID,
        applied_mode: str,
        applied_skill_id: str,
        applied_revision: str,
        previous_revision: str | None,
        now: datetime,
    ) -> SkillProposal | None:
        """CAS `applying -> applied` с ревизиями и режимом применения."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET status = 'applied',
                       applied_mode = %s,
                       applied_skill_id = %s,
                       applied_revision = %s,
                       previous_revision = %s,
                       decided_at = COALESCE(decided_at, %s),
                       applied_at = %s,
                       updated_at = %s,
                       last_error_code = NULL
                 WHERE user_id = %s AND proposal_id = %s AND status = 'applying'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (
                    applied_mode,
                    applied_skill_id,
                    applied_revision,
                    previous_revision,
                    now,
                    now,
                    now,
                    user_id,
                    proposal_id,
                ),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def revert_apply(
        self,
        *,
        user_id: str,
        proposal_id: UUID,
        error_code: str,
        now: datetime,
        auto_mode: str | None = None,
        auto_reason: str | None = None,
    ) -> bool:
        """Вернуть `applying -> pending` с безопасным кодом ошибки."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.skill_proposals
                   SET status = 'pending',
                       last_error_code = %s,
                       auto_mode = COALESCE(%s::text, auto_mode),
                       auto_reason = COALESCE(%s::text, auto_reason),
                       updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'applying'
                RETURNING proposal_id
                """,
                (error_code, auto_mode, auto_reason, now, user_id, proposal_id),
            )
            return await cur.fetchone() is not None

    async def reject_proposal(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `pending -> rejected`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET status = 'rejected', decided_at = %s, updated_at = %s, last_error_code = NULL
                 WHERE user_id = %s AND proposal_id = %s AND status = 'pending'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (now, now, user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def record_auto_decision(
        self,
        *,
        user_id: str,
        proposal_id: UUID,
        auto_mode: str,
        auto_reason: str,
        risk_score: float | None,
        now: datetime,
    ) -> SkillProposal | None:
        """Записать auto-mode решение по pending-предложению."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET auto_mode = %s, auto_reason = %s, risk_score = %s, updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'pending'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (auto_mode, auto_reason, risk_score, now, user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def update_proposed_content(
        self,
        *,
        user_id: str,
        proposal_id: UUID,
        proposed_fingerprint: str,
        dedupe_key: str,
        rationale_chars: int,
        now: datetime,
    ) -> SkillProposal | None:
        """Обновить отпечаток/dedupe после правки пользователем."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            try:
                await cur.execute(
                    f"""
                    UPDATE app.skill_proposals
                       SET proposed_fingerprint = %s,
                           dedupe_key = %s,
                           rationale_chars = %s,
                           auto_mode = 'user_edited',
                           auto_reason = 'user_edited',
                           risk_score = NULL,
                           last_error_code = NULL,
                           updated_at = %s
                     WHERE user_id = %s AND proposal_id = %s AND status = 'pending'
                    RETURNING {_PROPOSAL_COLUMNS}
                    """,
                    (proposed_fingerprint, dedupe_key, rationale_chars, now, user_id, proposal_id),
                )
            except UniqueViolation as exc:
                raise VersionConflictError('Похожее предложение уже существует.') from exc
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def begin_rollback(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `applied -> rolling_back`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET status = 'rolling_back', last_error_code = NULL, updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'applied'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (now, user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def mark_rolled_back(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `rolling_back -> rolled_back`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.skill_proposals
                   SET status = 'rolled_back', rolled_back_at = %s, updated_at = %s, last_error_code = NULL
                 WHERE user_id = %s AND proposal_id = %s AND status = 'rolling_back'
                RETURNING {_PROPOSAL_COLUMNS}
                """,
                (now, now, user_id, proposal_id),
            )
            row = await cur.fetchone()
            return _to_proposal(row) if row is not None else None

    async def revert_rollback(self, *, user_id: str, proposal_id: UUID, error_code: str, now: datetime) -> bool:
        """Вернуть `rolling_back -> applied` с безопасным кодом ошибки."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.skill_proposals
                   SET status = 'applied', last_error_code = %s, updated_at = %s
                 WHERE user_id = %s AND proposal_id = %s AND status = 'rolling_back'
                RETURNING proposal_id
                """,
                (error_code, now, user_id, proposal_id),
            )
            return await cur.fetchone() is not None

    async def count_auto_applied_for_job(self, *, user_id: str, job_id: UUID) -> int:
        """Посчитать уже применённые auto-mode предложения задачи."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT COUNT(*) AS total
                  FROM app.skill_proposals
                 WHERE user_id = %s AND source_job_id = %s
                   AND status = 'applied' AND applied_mode = 'auto'
                """,
                (user_id, job_id),
            )
            row = await cur.fetchone()
            return int(row['total']) if row is not None else 0
