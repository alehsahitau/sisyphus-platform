"""Миграция `350_smart_steer_triage` и SQL-контракт репозитория предложений."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from src.application.errors import IdempotencyConflictError
from src.domain.steer_triage import SteerBranchProposal, SteerBranchProposalStatus, steer_content_fingerprint
from src.infrastructure.persistence.steer_triage.postgres import PostgresSteerProposalRepository

_MIGRATION = Path('db/migrations/350_smart_steer_triage/010_smart_steer_triage.sql')
_PREVIOUS = Path('db/migrations/349_skill_curator/010_skill_curator.sql')
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def test_steer_triage_migration_sorts_after_skill_curator() -> None:
    """Домен сортируется после последней применённой миграции `349_skill_curator`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_steer_triage_migration_declares_table_constraints_and_comments() -> None:
    """Таблица хранит pending-текст до решения, ключ идемпотентности и CAS-статусы."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'CREATE TABLE IF NOT EXISTS app.steer_branch_proposals' in sql
    for column in (
        'proposal_id UUID PRIMARY KEY',
        'user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE',
        'conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE',
        'run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE',
        "content TEXT NOT NULL DEFAULT ''",
        'idempotency_key TEXT NOT NULL',
        'content_fingerprint TEXT NOT NULL',
        "status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'enqueued', 'dismissed', 'expired'))",
        'resolved_conversation_id TEXT NULL',
        'resolved_run_id TEXT NULL',
        'resolved_message_id TEXT NULL',
        'decided_at TIMESTAMPTZ NULL',
    ):
        assert column in sql, column
    assert 'UNIQUE (run_id, idempotency_key)' in sql
    assert "(status = 'pending' AND length(content) > 0 AND decided_at IS NULL)" in sql
    assert "(status <> 'pending' AND content = '' AND decided_at IS NOT NULL)" in sql
    assert 'steer_branch_proposals_user_conversation_idx' in sql
    assert 'steer_branch_proposals_run_status_idx' in sql
    assert 'steer_branch_proposals_pending_idx' in sql
    assert 'COMMENT ON TABLE app.steer_branch_proposals' in sql
    assert 'COMMENT ON COLUMN app.steer_branch_proposals.content' in sql


class _Cursor:
    """Курсор-двойник: записывает SQL и отдаёт заранее заданные строки."""

    def __init__(self, results: list[Any] | None = None) -> None:
        self._results = list(results or [])
        self.queries: list[tuple[str, Any]] = []

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._results.pop(0) if self._results else None

    async def fetchall(self) -> list[Any]:
        return []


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

    def cursor(self, **_kwargs: object) -> _Cursor:
        return self._cursor


class _Pool:
    """Пул с заранее собранным соединением."""

    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def _row(*, proposal_id: str, fingerprint: str = 'fp-1', status: str = 'pending') -> dict[str, Any]:
    return {
        'proposal_id': proposal_id,
        'user_id': 'usr-1',
        'conversation_id': 'conv-1',
        'run_id': 'run-1',
        'content': 'Текст' if status == 'pending' else '',
        'idempotency_key': 'k1',
        'content_fingerprint': fingerprint,
        'status': status,
        'resolved_conversation_id': None,
        'resolved_run_id': None,
        'resolved_message_id': None,
        'created_at': _NOW,
        'updated_at': _NOW,
        'decided_at': None if status == 'pending' else _NOW,
    }


def _proposal(*, proposal_id: str, content: str = 'Текст') -> SteerBranchProposal:
    return SteerBranchProposal(
        proposal_id=proposal_id,
        user_id='usr-1',
        conversation_id='conv-1',
        run_id='run-1',
        content=content,
        idempotency_key='k1',
        content_fingerprint=steer_content_fingerprint(content),
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_repository_create_pending_uses_advisory_lock_and_clears_resolution() -> None:
    """Создание идёт под advisory-lock; CAS очищает текст и ставит decided_at."""
    proposal_id = str(uuid4())
    cursor = _Cursor(
        results=[None, {'n': 0}, _row(proposal_id=proposal_id), _row(proposal_id=proposal_id, status='dismissed')]
    )
    repo = PostgresSteerProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # двойник пула psycopg

    stored, created = asyncio.run(repo.create_pending(_proposal(proposal_id=proposal_id), pending_limit=3))
    updated = asyncio.run(
        repo.transition_pending(
            user_id='usr-1',
            proposal_id=proposal_id,
            new_status=SteerBranchProposalStatus.DISMISSED,
            now=_NOW,
        )
    )

    assert created is True
    assert stored.proposal_id == proposal_id
    assert updated is not None
    assert updated.status is SteerBranchProposalStatus.DISMISSED
    assert updated.content == ''
    assert 'pg_advisory_xact_lock' in cursor.queries[0][0]
    assert 'INSERT INTO app.steer_branch_proposals' in cursor.queries[3][0]
    assert 'ON CONFLICT (run_id, idempotency_key) DO NOTHING' in cursor.queries[3][0]
    transition_sql, transition_params = cursor.queries[-1]
    assert "content = ''" in transition_sql
    assert "status = 'pending'" in transition_sql
    assert transition_params[0] == 'dismissed'
    assert transition_params[5] == _NOW


def test_repository_create_pending_detects_conflict_by_fingerprint() -> None:
    """Тот же ключ с другим отпечатком — конфликт до проверки лимита."""
    proposal_id = str(uuid4())
    cursor = _Cursor(results=[_row(proposal_id=proposal_id, fingerprint='other-fingerprint')])
    repo = PostgresSteerProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    with pytest.raises(IdempotencyConflictError):
        asyncio.run(repo.create_pending(_proposal(proposal_id=proposal_id), pending_limit=3))
    assert len(cursor.queries) == 2


def test_repository_get_for_user_rejects_invalid_uuid_without_query() -> None:
    """Невалидный UUID не доходит до SQL и не раскрывает ошибку."""
    cursor = _Cursor()
    repo = PostgresSteerProposalRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    assert asyncio.run(repo.get_for_user(user_id='usr-1', proposal_id='not-a-uuid')) is None
    assert cursor.queries == []
