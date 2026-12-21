"""Миграция research-задач и SQL-границы обычного пользовательского списка."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.infrastructure.persistence.memory.jobs_postgres import PostgresMemoryJobRepository
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository

_MIGRATION = Path('db/migrations/270_research_tasks/010_research_tasks.sql')
_PREVIOUS = Path('db/migrations/260_run_trace_id/010_run_trace_id.sql')
_RETENTION = Path('db/maintenance/010_retention.sql')


def test_research_migration_sorts_after_previous_and_declares_contract() -> None:
    """Новая миграция идёт после 260 и фиксирует таблицу, вид разговора и класс запуска."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())
    assert 'CREATE TABLE IF NOT EXISTS app.research_tasks' in sql
    assert 'run_id TEXT UNIQUE REFERENCES app.runs (run_id) ON DELETE SET NULL' in sql
    assert "status IN ('queued', 'running', 'completed', 'failed', 'cancelled', 'degraded')" in sql
    assert 'ADD COLUMN IF NOT EXISTS conversation_kind' in sql
    assert "conversation_kind IN ('chat', 'research')" in sql
    assert "execution_class IN ('interactive', 'goal', 'watch', 'research')" in sql
    assert sql.count('$$') % 2 == 0


def test_inactive_conversation_purge_excludes_research_conversations() -> None:
    """Inactivity-retention не удаляет скрытый research-разговор и результат задачи."""
    sql = _RETENTION.read_text(encoding='utf-8')
    start = sql.index('CREATE OR REPLACE FUNCTION maintenance.purge_inactive_conversations')
    end = sql.index('CREATE OR REPLACE FUNCTION maintenance.purge_deleted_conversations', start)
    body = sql[start:end]

    assert "AND c.conversation_kind = 'chat'" in body
    assert 'до удаления аккаунта' in body
    assert body.count('$$') % 2 == 0


class _Cursor:
    """Курсор-заглушка, запоминающий SQL запросов."""

    def __init__(self, sqls: list[str]) -> None:
        self._sqls = sqls

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: object = None) -> None:
        del params
        self._sqls.append(' '.join(sql.split()))

    async def fetchone(self) -> None:
        return None

    async def fetchall(self) -> list[Any]:
        return []


class _Connection:
    """Соединение-заглушка для одного запроса."""

    def __init__(self, sqls: list[str]) -> None:
        self._cursor = _Cursor(sqls)

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул с одним записывающим соединением."""

    def __init__(self, sqls: list[str]) -> None:
        self._conn = _Connection(sqls)

    def connection(self) -> _Connection:
        return self._conn


async def test_user_run_list_sql_excludes_research() -> None:
    """Обычный список запусков пользователя не содержит research-класс."""
    sqls: list[str] = []
    repository = PostgresRunRepository(pool=_Pool(sqls))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    assert await repository.list_for_user(user_id='user-a', limit=10) == ()

    assert sqls
    assert "execution_class <> 'research'" in sqls[-1]


async def test_memory_job_reconcile_sql_excludes_research() -> None:
    """Reconcile памяти не ставит job для research-запусков."""
    sqls: list[str] = []
    repository = PostgresMemoryJobRepository(pool=_Pool(sqls))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    assert (
        await repository.list_completed_without_job(
            created_after=datetime(2026, 12, 16, tzinfo=UTC),
            limit=10,
        )
        == []
    )

    assert sqls
    assert "r.execution_class <> 'research'" in sqls[-1]


def test_research_run_record_carries_execution_class() -> None:
    """Класс `research` сохраняется в DTO запуска без отдельного поля."""
    record = RunRecord(
        run_id='r-1',
        conversation_id='c-1',
        thread_id='c-1',
        user_id='user-a',
        agent_id='research_assistant',
        execution_class='research',
        status=RunStatus.ACCEPTED,
    )

    assert record.execution_class == 'research'
