# ruff: noqa: S608 - весь SQL статический; подставляются только константы колонок.
"""PostgreSQL-очередь и атомарная фиксация задач куратора файловой памяти."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from src.application.memory_workspace.dto import (
    CurationCommitKind,
    MemoryCurationCommit,
    MemoryCurationCommitResult,
    MemoryCurationJob,
    MemoryCurationMessage,
    MemoryCurationRun,
)
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence.sql_visibility import (
    CURATION_EXCLUDED_EXECUTION_CLASSES_SQL,
    VISIBLE_MESSAGE_PREDICATE_M,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresMemoryCurationJobRepository']

_log = get_logger(__name__)

_JOB_COLUMNS = (
    'job_id, user_id, "trigger", status, expected_epoch, base_revision, lease_until, '
    'attempts, error_code, created_at, updated_at, finished_at, window_upper_bound, requeue_count'
)


def _to_job(row: dict[str, Any]) -> MemoryCurationJob:
    """Преобразовать строку задачи куратора в DTO."""
    return MemoryCurationJob(
        job_id=UUID(str(row['job_id'])),
        user_id=str(row['user_id']),
        trigger=str(row['trigger']),
        status=str(row['status']),
        expected_epoch=int(row['expected_epoch']),
        base_revision=int(row['base_revision']) if row['base_revision'] is not None else None,
        lease_until=row['lease_until'],
        attempts=int(row['attempts']),
        error_code=row['error_code'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        finished_at=row['finished_at'],
        window_upper_bound=row.get('window_upper_bound'),
        requeue_count=int(row.get('requeue_count') or 0),
    )


class PostgresMemoryCurationJobRepository:
    """Очередь задач куратора: enqueue, claim/lease, окно чтения и атомарный фиксинг."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу."""
        self._pool = pool

    async def enqueue(
        self,
        *,
        user_id: str,
        trigger: str,
        expected_epoch: int,
        base_revision: int | None,
        now: datetime,
        window_upper_bound: datetime | None = None,
    ) -> MemoryCurationJob:
        """Создать pending-задачу или вернуть уже активную задачу пользователя."""
        job, _created = await self.enqueue_or_get_active(
            user_id=user_id,
            trigger=trigger,
            expected_epoch=expected_epoch,
            base_revision=base_revision,
            window_upper_bound=window_upper_bound or now,
            now=now,
        )
        return job

    async def enqueue_or_get_active(
        self,
        *,
        user_id: str,
        trigger: str,
        expected_epoch: int,
        base_revision: int | None,
        window_upper_bound: datetime,
        now: datetime,
    ) -> tuple[MemoryCurationJob, bool]:
        """Вставить pending-job под уникальным активным индексом; вернуть `(job, создана)`."""
        job_id = uuid4()
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.memory_curation_jobs
                    (job_id, user_id, "trigger", status, expected_epoch, base_revision,
                     window_upper_bound, created_at, updated_at)
                VALUES (%s, %s, %s, 'pending', %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {_JOB_COLUMNS}
                """,
                (job_id, user_id, trigger, expected_epoch, base_revision, window_upper_bound, now, now),
            )
            row = await cur.fetchone()
            if row is not None:
                return _to_job(row), True
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.memory_curation_jobs
                 WHERE user_id = %s AND status IN ('pending', 'running')
                 ORDER BY created_at ASC
                 LIMIT 1
                """,
                (user_id,),
            )
            existing = await cur.fetchone()
            if existing is None:
                raise RuntimeError('активная задача куратора не найдена после конфликта')
            return _to_job(existing), False

    async def list_claimable(self, *, now: datetime, limit: int) -> list[MemoryCurationJob]:
        """Вернуть pending или просроченные running-jobs без паузы и tombstone."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.memory_curation_jobs AS j
                 WHERE (
                       j.status = 'pending'
                       OR (j.status = 'running' AND (j.lease_until IS NULL OR j.lease_until < %s))
                 )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.memory_workspace_state AS s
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
    ) -> MemoryCurationJob | None:
        """Атомарно захватить конкретную pending/просроченную job."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                WITH candidate AS (
                    SELECT j.job_id
                      FROM app.memory_curation_jobs AS j
                     WHERE j.job_id = %s
                       AND (
                           j.status = 'pending'
                           OR (j.status = 'running' AND (j.lease_until IS NULL OR j.lease_until < %s))
                       )
                       AND NOT EXISTS (
                           SELECT 1
                             FROM app.memory_workspace_state AS s
                            WHERE s.user_id = j.user_id AND s.update_paused
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = j.user_id
                       )
                     FOR UPDATE OF j SKIP LOCKED
                     LIMIT 1
                )
                UPDATE app.memory_curation_jobs AS j
                   SET status = 'running',
                       attempts = j.attempts + 1,
                       lease_until = %s::timestamptz + (%s::double precision * INTERVAL '1 second'),
                       error_code = NULL,
                       window_upper_bound = COALESCE(j.window_upper_bound, %s),
                       updated_at = %s
                  FROM candidate AS c
                 WHERE j.job_id = c.job_id
                RETURNING j.job_id, j.user_id, j."trigger", j.status, j.expected_epoch,
                          j.base_revision, j.lease_until, j.attempts, j.error_code,
                          j.created_at, j.updated_at, j.finished_at, j.window_upper_bound,
                          j.requeue_count
                """,
                (job_id, now, now, lease_seconds, now, now),
            )
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def claim_next(self, *, now: datetime, lease_seconds: float) -> MemoryCurationJob | None:
        """Забрать pending или просроченную running-задачу с lease."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                WITH candidate AS (
                    SELECT j.job_id
                      FROM app.memory_curation_jobs AS j
                     WHERE (
                           j.status = 'pending'
                           OR (j.status = 'running' AND (j.lease_until IS NULL OR j.lease_until < %s))
                     )
                       AND NOT EXISTS (
                           SELECT 1
                             FROM app.memory_workspace_state AS s
                            WHERE s.user_id = j.user_id AND s.update_paused
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = j.user_id
                       )
                     ORDER BY j.created_at ASC, j.job_id ASC
                     FOR UPDATE OF j SKIP LOCKED
                     LIMIT 1
                )
                UPDATE app.memory_curation_jobs AS j
                   SET status = 'running',
                       attempts = j.attempts + 1,
                       lease_until = %s::timestamptz + (%s::double precision * INTERVAL '1 second'),
                       error_code = NULL,
                       window_upper_bound = COALESCE(j.window_upper_bound, %s),
                       updated_at = %s
                  FROM candidate AS c
                 WHERE j.job_id = c.job_id
                RETURNING j.job_id, j.user_id, j."trigger", j.status, j.expected_epoch,
                          j.base_revision, j.lease_until, j.attempts, j.error_code,
                          j.created_at, j.updated_at, j.finished_at, j.window_upper_bound,
                          j.requeue_count
                """,
                (now, now, lease_seconds, now, now),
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
        """Продлить lease только владельцу попытки (`attempts`) с живым lease."""
        if lease_seconds <= 0:
            raise ValueError('lease_seconds должен быть положительным')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memory_curation_jobs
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
        """CAS-финиш: только владелец попытки может зафиксировать терминальный статус."""
        if status not in {'completed', 'no_changes', 'discarded', 'failed'}:
            raise ValueError(f'недопустимый терминальный статус задачи: {status}')
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memory_curation_jobs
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
        """Вернуть running-job в pending без изменения состояния памяти."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memory_curation_jobs
                   SET status = 'pending', error_code = %s, lease_until = NULL,
                       updated_at = %s, finished_at = NULL
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                RETURNING job_id
                """,
                (error_code, now, job_id, attempts),
            )
            return await cur.fetchone() is not None

    async def get_job(self, *, job_id: UUID) -> MemoryCurationJob | None:
        """Вернуть задачу по id."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f'SELECT {_JOB_COLUMNS} FROM app.memory_curation_jobs WHERE job_id = %s', (job_id,))
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def get_active_for_user(self, *, user_id: str) -> MemoryCurationJob | None:
        """Вернуть активную (`pending`/`running`) задачу пользователя."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_JOB_COLUMNS}
                  FROM app.memory_curation_jobs
                 WHERE user_id = %s AND status IN ('pending', 'running')
                 ORDER BY created_at ASC
                 LIMIT 1
                """,
                (user_id,),
            )
            row = await cur.fetchone()
            return _to_job(row) if row is not None else None

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[MemoryCurationJob]:
        """Вернуть задачи пользователя от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_JOB_COLUMNS} FROM app.memory_curation_jobs '
                'WHERE user_id = %s ORDER BY created_at DESC, job_id DESC LIMIT %s',
                (user_id, max(1, limit)),
            )
            return [_to_job(row) for row in await cur.fetchall()]

    async def list_due_users(
        self,
        *,
        now: datetime,
        due_before: datetime,
        limit: int,
    ) -> list[str]:
        """Вернуть пользователей с due-расписанием и новым входом для куратора.

        Пользователь без строки state выбирается через LEFT JOIN: для него
        watermark/отметки пусты, поэтому любой completed-run, pending-inbox или
        пользовательская ревизия считаются новым входом.
        """
        del now
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT u.user_id
                  FROM app.users AS u
                  LEFT JOIN app.memory_workspace_state AS s ON s.user_id = u.user_id
                 WHERE NOT EXISTS (
                       SELECT 1 FROM app.deleted_users AS d WHERE d.user_id = u.user_id
                 )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.memory_curation_jobs AS j
                        WHERE j.user_id = u.user_id AND j.status IN ('pending', 'running')
                   )
                   AND NOT COALESCE(s.update_paused, FALSE)
                   AND (s.last_curated_at IS NULL OR s.last_curated_at <= %s)
                   AND (
                       EXISTS (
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
                       OR EXISTS (
                           SELECT 1
                             FROM app.memory_inbox AS i
                            WHERE i.user_id = u.user_id
                              AND i.status = 'pending'
                              AND (s.last_curated_at IS NULL OR i.created_at > s.last_curated_at)
                       )
                       OR EXISTS (
                           SELECT 1
                             FROM app.memory_workspace_revisions AS rev
                            WHERE rev.user_id = u.user_id
                              AND rev.author = 'user'
                              AND rev.revision_id > COALESCE(s.last_curated_revision, 0)
                       )
                   )
                 ORDER BY s.last_curated_at ASC NULLS FIRST, u.user_id ASC
                 LIMIT %s
                """,
                (due_before, max(1, limit)),
            )
            return [str(row['user_id']) for row in await cur.fetchall()]

    async def has_pending_inbox_since(
        self,
        *,
        user_id: str,
        since: datetime | None,
    ) -> bool:
        """Есть ли pending-заметка inbox новее отметки прошлой актуализации."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                      FROM app.memory_inbox
                     WHERE user_id = %s
                       AND status = 'pending'
                       AND (%s::timestamptz IS NULL OR created_at > %s)
                ) AS present
                """,
                (user_id, since, since),
            )
            row = await cur.fetchone()
            return bool(row and row['present'])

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

    async def finalize_curation(self, commit: MemoryCurationCommit) -> MemoryCurationCommitResult:
        """Атомарно зафиксировать ревизию/no_changes, watermark, inbox и job.

        Блокировка строк идёт в порядке state → job (как у Forget All), поэтому
        параллельные операции не создают цикл ожидания; stale attempt не может
        активировать ревизию из-за проверки `status='running' AND attempts`.
        """
        now = commit.now
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.memory_workspace_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (commit.user_id, now),
            )
            await cur.execute(
                'SELECT active_revision, memory_epoch, update_paused FROM app.memory_workspace_state '
                'WHERE user_id = %s FOR UPDATE',
                (commit.user_id,),
            )
            state_row = await cur.fetchone()
            if state_row is None:
                raise RuntimeError('состояние файловой памяти не найдено')
            await cur.execute(
                f'SELECT {_JOB_COLUMNS} FROM app.memory_curation_jobs WHERE job_id = %s AND user_id = %s FOR UPDATE',
                (commit.job_id, commit.user_id),
            )
            job_row = await cur.fetchone()
            if job_row is None or str(job_row['status']) != 'running' or int(job_row['attempts']) != commit.attempts:
                return MemoryCurationCommitResult(kind=CurationCommitKind.JOB_LOST)
            if bool(state_row['update_paused']):
                await self._release_paused(cur, commit, now)
                return MemoryCurationCommitResult(kind=CurationCommitKind.PAUSED, error_code='paused')
            actual_epoch = int(state_row['memory_epoch'])
            if actual_epoch != commit.expected_epoch:
                await self._discard_stale_epoch(cur, commit, now)
                return MemoryCurationCommitResult(kind=CurationCommitKind.DISCARDED, error_code='epoch_changed')
            actual_revision = int(state_row['active_revision']) if state_row['active_revision'] is not None else None
            if actual_revision != commit.expected_revision:
                return await self._handle_revision_conflict(cur, commit, job_row, now)
            if commit.revision_id is None:
                await self._commit_no_changes_rows(cur, commit, now)
                await self._mark_inbox_processed(cur, commit, now)
                return MemoryCurationCommitResult(kind=CurationCommitKind.NO_CHANGES)
            await self._commit_revision_rows(cur, commit, now)
            await self._mark_inbox_processed(cur, commit, now)
            return MemoryCurationCommitResult(
                kind=CurationCommitKind.COMPLETED,
                revision_id=commit.revision_id,
            )

    async def _release_paused(self, cur: Any, commit: MemoryCurationCommit, now: datetime) -> None:
        """Вернуть задачу в pending при паузе обновления."""
        await cur.execute(
            """
            UPDATE app.memory_curation_jobs
               SET status = 'pending', error_code = 'paused', lease_until = NULL,
                   updated_at = %s, finished_at = NULL
             WHERE job_id = %s AND status = 'running' AND attempts = %s
            """,
            (now, commit.job_id, commit.attempts),
        )

    async def _discard_stale_epoch(self, cur: Any, commit: MemoryCurationCommit, now: datetime) -> None:
        """Отбросить задачу, чьё поколение памяти уже сменилось."""
        await cur.execute(
            """
            UPDATE app.memory_curation_jobs
               SET status = 'discarded', error_code = 'epoch_changed', lease_until = NULL,
                   updated_at = %s, finished_at = %s
             WHERE job_id = %s AND status = 'running' AND attempts = %s
            """,
            (now, now, commit.job_id, commit.attempts),
        )

    async def _handle_revision_conflict(
        self,
        cur: Any,
        commit: MemoryCurationCommit,
        job_row: dict[str, Any],
        now: datetime,
    ) -> MemoryCurationCommitResult:
        """Переоткрыть задачу от новой активной ревизии или завершить failed по лимиту."""
        next_count = int(job_row.get('requeue_count') or 0) + 1
        if next_count >= commit.max_conflict_retries:
            await cur.execute(
                """
                UPDATE app.memory_curation_jobs
                   SET status = 'failed', error_code = 'revision_conflict', lease_until = NULL,
                       requeue_count = %s, updated_at = %s, finished_at = %s
                 WHERE job_id = %s AND status = 'running' AND attempts = %s
                """,
                (next_count, now, now, commit.job_id, commit.attempts),
            )
            return MemoryCurationCommitResult(kind=CurationCommitKind.FAILED, error_code='revision_conflict')
        await cur.execute(
            """
            UPDATE app.memory_curation_jobs
               SET status = 'pending', error_code = 'revision_conflict', lease_until = NULL,
                   requeue_count = %s, updated_at = %s, finished_at = NULL
             WHERE job_id = %s AND status = 'running' AND attempts = %s
            """,
            (next_count, now, commit.job_id, commit.attempts),
        )
        return MemoryCurationCommitResult(kind=CurationCommitKind.RETRY, error_code='revision_conflict')

    async def _commit_revision_rows(self, cur: Any, commit: MemoryCurationCommit, now: datetime) -> None:
        """Вставить кураторскую ревизию и обновить активное состояние."""
        if commit.revision_id is None or commit.manifest is None:
            raise RuntimeError('ревизия куратора без revision_id/manifest')
        await cur.execute(
            """
            INSERT INTO app.memory_workspace_revisions
                (revision_id, user_id, parent_revision, author, source_job_id, manifest, created_at)
            OVERRIDING SYSTEM VALUE
            VALUES (%s, %s, %s, 'curator', %s, %s, %s)
            """,
            (
                commit.revision_id,
                commit.user_id,
                commit.expected_revision,
                commit.job_id,
                Jsonb(commit.manifest),
                now,
            ),
        )
        await cur.execute(
            """
            UPDATE app.memory_workspace_state
               SET active_revision = %s,
                   last_curated_at = %s,
                   last_curated_run_created_at = %s,
                   last_curated_run_id = %s,
                   last_curated_revision = %s,
                   updated_at = %s
             WHERE user_id = %s
            """,
            (
                commit.revision_id,
                now,
                commit.watermark_created_at,
                commit.watermark_run_id,
                commit.revision_id,
                now,
                commit.user_id,
            ),
        )
        metadata = dict(commit.event_metadata)
        metadata.setdefault('parent_revision', commit.expected_revision)
        metadata.setdefault('file_count', len(commit.manifest.get('files', [])))
        metadata.setdefault('author', 'curator')
        metadata.setdefault('source_job_id', str(commit.job_id))
        await cur.execute(
            """
            INSERT INTO app.memory_workspace_events
                (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
            VALUES (%s, %s, %s, 'revision.created', 'curator', %s, %s)
            """,
            (uuid4(), commit.user_id, commit.revision_id, Jsonb(metadata), now),
        )
        await cur.execute(
            """
            UPDATE app.memory_curation_jobs
               SET status = 'completed', error_code = NULL, lease_until = NULL,
                   updated_at = %s, finished_at = %s
             WHERE job_id = %s AND status = 'running' AND attempts = %s
            """,
            (now, now, commit.job_id, commit.attempts),
        )

    async def _commit_no_changes_rows(self, cur: Any, commit: MemoryCurationCommit, now: datetime) -> None:
        """Обновить watermark/last_curated_revision без создания ревизии."""
        await cur.execute(
            """
            UPDATE app.memory_workspace_state
               SET last_curated_at = %s,
                   last_curated_run_created_at = %s,
                   last_curated_run_id = %s,
                   last_curated_revision = %s,
                   updated_at = %s
             WHERE user_id = %s
            """,
            (
                now,
                commit.watermark_created_at,
                commit.watermark_run_id,
                commit.expected_revision,
                now,
                commit.user_id,
            ),
        )
        await cur.execute(
            """
            UPDATE app.memory_curation_jobs
               SET status = 'no_changes', error_code = NULL, lease_until = NULL,
                   updated_at = %s, finished_at = %s
             WHERE job_id = %s AND status = 'running' AND attempts = %s
            """,
            (now, now, commit.job_id, commit.attempts),
        )

    async def _mark_inbox_processed(self, cur: Any, commit: MemoryCurationCommit, now: datetime) -> None:
        """Отметить processed только фактически вошедшие pending-заметки."""
        if not commit.inbox_ids:
            return
        await cur.execute(
            """
            UPDATE app.memory_inbox
               SET status = 'processed', processed_at = %s, processed_job_id = %s
             WHERE user_id = %s AND status = 'pending' AND inbox_id = ANY(%s::uuid[])
            RETURNING inbox_id
            """,
            (now, commit.job_id, commit.user_id, list(commit.inbox_ids)),
        )
        updated = len(await cur.fetchall())
        if not updated:
            return
        await cur.execute(
            """
            INSERT INTO app.memory_workspace_events
                (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
            VALUES (%s, %s, NULL, 'inbox.processed', 'curator', %s, %s)
            """,
            (
                uuid4(),
                commit.user_id,
                Jsonb({'count': updated, 'job_id': str(commit.job_id)}),
                now,
            ),
        )

    async def list_completed_runs_after_watermark(self, *, user_id: str, limit: int = 50) -> list[str]:
        """Вернуть completed-run'ы после watermark Forget All/куратора.

        Условие строгое (`created_at > last_curated_run_created_at`), поэтому
        Forget All отсекает старые run'ы с `created_at <= now`; новые run'ы
        после Forget All попадают в окно. Пользователь без строки state тоже
        выбирается: watermark NULL, epoch 0, `update_paused=false`.
        `update_paused` останавливает выборку куратора, не затрагивая
        пользовательские операции.
        """
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT r.run_id
                  FROM app.runs AS r
                  LEFT JOIN app.memory_workspace_state AS s ON s.user_id = r.user_id
                 WHERE r.user_id = %s
                   AND r.status = 'completed'
                   AND r.execution_class NOT IN ({CURATION_EXCLUDED_EXECUTION_CLASSES_SQL})
                   AND NOT EXISTS (
                       SELECT 1
                         FROM app.conversations AS c
                        WHERE c.conversation_id = r.conversation_id
                          AND (c.deleted_at IS NOT NULL OR c.conversation_kind <> 'chat')
                   )
                   AND (s.last_curated_run_created_at IS NULL
                        OR r.created_at > s.last_curated_run_created_at)
                   AND NOT COALESCE(s.update_paused, FALSE)
                 ORDER BY r.created_at ASC, r.run_id ASC
                 LIMIT %s
                """,
                (user_id, max(1, limit)),
            )
            return [str(row['run_id']) for row in await cur.fetchall()]
