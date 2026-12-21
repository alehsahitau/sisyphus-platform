"""Единый SQL redaction очереди запуска (`app.run_messages`)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.infrastructure.persistence.runs import message_redaction
from src.infrastructure.persistence.runs.message_redaction import (
    CANCEL_QUEUED_MESSAGES_SQL,
    REDACT_MESSAGES_SQL,
    REDACT_TERMINAL_MESSAGES_MANY_SQL,
    REDACT_TERMINAL_MESSAGES_SQL,
    REDACTED_CONTENT,
)
from src.infrastructure.persistence.runs.run_message_queue_postgres import PostgresRunMessageQueue

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_RUNS_DIR = Path('src/infrastructure/persistence/runs')


class _Cursor:
    """Курсор, запоминающий выполненные SQL и параметры."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, Any]] = []
        self.rowcount = 3

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))


class _Connection:
    """Соединение с одним курсором и транзакцией."""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Connection:
        return self

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул с заранее собранным соединением."""

    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def test_redaction_sql_has_single_source_in_runs_package() -> None:
    """Литерал и условие redaction задаются только в `message_redaction`."""
    for name in (
        'run_repository_queue.py',
        'run_repository_reconcile.py',
        'run_finalizer_postgres.py',
        'run_message_queue_postgres.py',
    ):
        text = (_RUNS_DIR / name).read_text(encoding='utf-8')
        assert "content = '[redacted]'" not in text, name
        assert 'redacted_at = COALESCE' not in text, name
        assert 'REDACTED_CONTENT' in text, name
    queue_repo_text = (_RUNS_DIR / 'run_repository_queue.py').read_text(encoding='utf-8')
    reconcile_text = (_RUNS_DIR / 'run_repository_reconcile.py').read_text(encoding='utf-8')
    finalizer_text = (_RUNS_DIR / 'run_finalizer_postgres.py').read_text(encoding='utf-8')
    queue_text = (_RUNS_DIR / 'run_message_queue_postgres.py').read_text(encoding='utf-8')
    assert 'REDACT_TERMINAL_MESSAGES_SQL' in queue_repo_text
    assert 'REDACT_TERMINAL_MESSAGES_MANY_SQL' in reconcile_text
    assert 'REDACT_TERMINAL_MESSAGES_SQL' in finalizer_text
    assert 'REDACT_MESSAGES_SQL' in queue_text
    assert 'CANCEL_QUEUED_MESSAGES_SQL' in queue_text


def test_redaction_sql_constants_share_guard_and_placeholder_counts() -> None:
    """Все варианты redaction несут одно условие и ожидают одинаковые параметры."""
    guard = "state = 'queued' OR redacted_at IS NULL"
    assert message_redaction.REDACTED_CONTENT == '[redacted]'
    assert REDACTED_CONTENT == '[redacted]'
    for sql, placeholders in (
        (REDACT_TERMINAL_MESSAGES_SQL, 3),
        (REDACT_TERMINAL_MESSAGES_MANY_SQL, 3),
        (REDACT_MESSAGES_SQL, 3),
        (CANCEL_QUEUED_MESSAGES_SQL, 1),
    ):
        assert sql.count('%s') == placeholders
    assert guard in REDACT_TERMINAL_MESSAGES_SQL
    assert guard in REDACT_TERMINAL_MESSAGES_MANY_SQL
    assert guard in REDACT_MESSAGES_SQL
    assert 'CASE WHEN state' not in REDACT_MESSAGES_SQL
    assert 'SET content = %s' in REDACT_MESSAGES_SQL


async def test_cancel_pending_uses_shared_redaction_and_cancel_sql() -> None:
    """Отмена очереди выполняет общий redaction-фрагмент и снимает только `queued`."""
    cursor = _Cursor()
    queue = PostgresRunMessageQueue(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    cancelled = await queue.cancel_pending('run-1', now=_NOW)

    assert cancelled == 3
    assert len(cursor.queries) == 2
    assert cursor.queries[0] == (REDACT_MESSAGES_SQL, (REDACTED_CONTENT, _NOW, 'run-1'))
    assert cursor.queries[1] == (CANCEL_QUEUED_MESSAGES_SQL, ('run-1',))
