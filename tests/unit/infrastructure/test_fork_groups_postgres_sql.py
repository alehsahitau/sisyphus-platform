"""SQL-контракт PostgresForkGroupRepository, скрытых фильтров и кураторов на fake pool."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from src.application.errors import IdempotencyConflictError
from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
from src.domain.speculative_fork import BranchStrategy, ForkAdvice, ForkGroupKind, ForkGroupStatus
from src.infrastructure.persistence.conversations.conversation_read_model_postgres import (
    PostgresConversationReadModel,
)
from src.infrastructure.persistence.conversations.fork_store_postgres import hidden_speculative_branch_sql
from src.infrastructure.persistence.conversations.history_store_postgres import PostgresConversationRepository
from src.infrastructure.persistence.memory_workspace.curation_postgres import PostgresMemoryCurationJobRepository
from src.infrastructure.persistence.skill_curator.postgres import PostgresSkillCuratorRepository
from src.infrastructure.persistence.speculative_fork.postgres import PostgresForkGroupRepository
from src.infrastructure.persistence.triggers.trigger_repository_postgres import PostgresUserTriggerRepository

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_GROUP_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
_BRANCH_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'


class _Txn:
    async def __aenter__(self) -> _Txn:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Cursor:
    def __init__(self, conn: _Conn, row_factory: Any = None) -> None:
        del row_factory
        self._conn = conn
        self._rows: list[Any] = []
        self._index = 0

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._conn._pool.queries.append((' '.join(sql.split()), params))
        self._rows = self._conn._pool.next_rows()
        self._index = 0

    async def fetchone(self) -> Any:
        if not self._rows:
            return None
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    async def fetchall(self) -> list[Any]:
        rows = self._rows[self._index :]
        self._index = len(self._rows)
        return rows


class _Conn:
    def __init__(self, pool: _Pool) -> None:
        self._pool = pool

    async def __aenter__(self) -> _Conn:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Txn:
        return _Txn()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        return _Cursor(self, row_factory)

    async def execute(self, sql: str, params: Any = None) -> _Cursor:
        cursor = _Cursor(self)
        await cursor.execute(sql, params)
        return cursor


class _Pool:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.queries: list[tuple[str, Any]] = []

    def next_rows(self) -> list[Any]:
        value = self._responses.pop(0) if self._responses else []
        if value is None:
            return []
        if isinstance(value, dict):
            return [value]
        return list(value)

    def push(self, *responses: Any) -> None:
        self._responses.extend(responses)

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[_Conn]:
        yield _Conn(self)


def _group_row(
    *,
    group_id: str = _GROUP_ID,
    kind: str = 'speculative',
    status: str = 'running',
    suggestion: str = 'speculative_auto_fork',
    source_run_id: str = 'run-source',
    user_id: str = 'usr-a',
) -> dict[str, Any]:
    return {
        'group_id': group_id,
        'user_id': user_id,
        'source_conversation_id': 'conv-source',
        'source_run_id': source_run_id,
        'kind': kind,
        'status': status,
        'suggestion': suggestion,
        'confidence': 0.9,
        'source_title': 'title',
        'source_excerpt': 'excerpt',
        'winner_branch_id': None,
        'adjudication': None,
        'error_code': None,
        'created_at': _NOW,
        'updated_at': _NOW,
        'decided_at': None,
        'finished_at': None,
    }


def _branch_row(
    *,
    branch_id: str = _BRANCH_ID,
    group_id: str = _GROUP_ID,
    branch_index: int = 0,
    conversation_id: str = 'conv-branch-0',
    run_id: str = 'run-branch-0',
    strategy: str = 'direct',
    adopted_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        'branch_id': branch_id,
        'group_id': group_id,
        'branch_index': branch_index,
        'conversation_id': conversation_id,
        'run_id': run_id,
        'strategy': strategy,
        'adopted_at': adopted_at,
        'created_at': _NOW,
    }


def _group(group_id: str = _GROUP_ID, *, kind: str = 'speculative') -> ForkGroupRecord:
    return ForkGroupRecord(
        group_id=group_id,
        user_id='usr-a',
        source_conversation_id='conv-source',
        source_run_id='run-source',
        kind=ForkGroupKind(kind),
        status=ForkGroupStatus.RUNNING if kind == 'speculative' else ForkGroupStatus.PROPOSED,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK if kind == 'speculative' else ForkAdvice.PROPOSE_FORK,
        confidence=0.9,
        source_excerpt='excerpt',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _branch(branch_id: str = _BRANCH_ID, *, index: int = 0) -> ForkBranchRecord:
    return ForkBranchRecord(
        branch_id=branch_id,
        group_id=_GROUP_ID,
        branch_index=index,
        conversation_id=f'conv-branch-{index}',
        run_id=f'run-branch-{index}',
        strategy=BranchStrategy.DIRECT if index == 0 else BranchStrategy.ALTERNATIVE,
        created_at=_NOW,
    )


async def test_create_group_inserts_idempotently_and_rejects_kind_conflict() -> None:
    """`create_group` вставляет с ON CONFLICT(source_run_id), повтор возвращает запись."""
    pool = _Pool(
        _group_row(),
        None,
        _group_row(),
        None,
        _group_row(kind='speculative', suggestion='speculative_auto_fork'),
    )
    repo = PostgresForkGroupRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    created, is_new = await repo.create_group(_group())
    repeated, repeated_new = await repo.create_group(_group())
    conflict = None
    try:
        await repo.create_group(_group(kind='proposal'))
    except IdempotencyConflictError:
        conflict = 'conflict'

    sql, params = pool.queries[0]
    assert 'INSERT INTO app.fork_groups' in sql
    assert 'ON CONFLICT (source_run_id) DO NOTHING' in sql
    assert is_new is True
    assert created.group_id == _GROUP_ID
    assert repeated_new is False
    assert repeated.group_id == _GROUP_ID
    assert conflict == 'conflict'
    assert params[1:4] == ('usr-a', 'conv-source', 'run-source')


async def test_add_branch_idempotent_and_conflict() -> None:
    """`add_branch` идемпотентна по индексу и отклоняет другой разговор/запуск."""
    pool = _Pool(_branch_row(), None, _branch_row(), None, _branch_row(conversation_id='other-conv'))
    repo = PostgresForkGroupRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    stored, created = await repo.add_branch(_branch())
    duplicate, duplicate_created = await repo.add_branch(_branch())
    conflict = None
    try:
        await repo.add_branch(_branch())
    except IdempotencyConflictError:
        conflict = 'conflict'

    sql, _params = pool.queries[0]
    assert 'INSERT INTO app.fork_group_branches' in sql
    assert 'ON CONFLICT DO NOTHING' in sql
    assert created is True
    assert duplicate_created is False
    assert duplicate.branch_id == stored.branch_id
    assert conflict == 'conflict'


async def test_owner_scoped_reads_and_invalid_uuid() -> None:
    """Чтение адресуется владельцем; невалидный UUID не делает SQL."""
    pool = _Pool(_group_row())
    repo = PostgresForkGroupRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    found = await repo.get_for_user(user_id='usr-a', group_id=_GROUP_ID)
    invalid = await repo.get_for_user(user_id='usr-a', group_id='not-a-uuid')
    foreign = await repo.get_for_user(user_id='usr-b', group_id=_GROUP_ID)

    assert found is not None
    assert found.group_id == _GROUP_ID
    assert invalid is None
    assert foreign is None
    assert len(pool.queries) == 2
    assert 'WHERE user_id = %s AND group_id = %s' in pool.queries[0][0]


async def test_get_by_branch_run_id_join_lists_and_branches() -> None:
    """Поиск по run_id соединяет ветку и группу; список фильтруется владельцем."""
    combined = {
        **_group_row(),
        'branch_id': _BRANCH_ID,
        'branch_index': 0,
        'branch_conversation_id': 'conv-branch-0',
        'branch_run_id': 'run-branch-0',
        'branch_strategy': 'direct',
        'adopted_at': None,
        'branch_created_at': _NOW,
    }
    pool = _Pool(combined, [_group_row()], [_branch_row(), _branch_row(branch_id=str(uuid4()), branch_index=1)])
    repo = PostgresForkGroupRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    pair = await repo.get_by_branch_run_id('run-branch-0')
    groups = await repo.list_for_conversation(user_id='usr-a', conversation_id='conv-source', limit=10)
    branches = await repo.list_branches(_GROUP_ID)

    assert pair is not None
    assert pair[0].group_id == _GROUP_ID
    assert pair[1].run_id == 'run-branch-0'
    assert len(groups) == 1
    assert len(branches) == 2
    assert 'JOIN app.fork_groups' in pool.queries[0][0]
    assert 'WHERE user_id = %s AND source_conversation_id = %s' in pool.queries[1][0]
    assert 'ORDER BY branch_index' in pool.queries[2][0]


async def test_cas_transitions_sql() -> None:
    """CAS claim/complete/fail/resolve/adopt параметризованы и проверяют статус."""
    pool = _Pool(
        _group_row(status='adjudicating'),
        _group_row(status='decided'),
        _group_row(status='failed'),
        _group_row(kind='proposal', status='accepted', suggestion='propose_fork'),
        _branch_row(adopted_at=_NOW),
        _group_row(status='decided'),
        _branch_row(adopted_at=_NOW),
    )
    repo = PostgresForkGroupRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    claimed = await repo.claim_adjudication(_GROUP_ID, now=_NOW)
    decided = await repo.complete_adjudication(
        _GROUP_ID,
        status=ForkGroupStatus.DECIDED,
        winner_branch_id=_BRANCH_ID,
        adjudication={'outcome': 'winner', 'winner_index': 0, 'reason': 'reverse_consistent'},
        now=_NOW,
    )
    failed = await repo.fail_group(
        _GROUP_ID,
        error_code='adjudicator_error',
        adjudication={'outcome': 'error', 'reason': 'adjudicator_call_failed'},
        now=_NOW,
    )
    resolved = await repo.resolve_proposal(user_id='usr-a', group_id=_GROUP_ID, action='accept', now=_NOW)
    adopted = await repo.adopt_branch(user_id='usr-a', group_id=_GROUP_ID, branch_id=_BRANCH_ID, now=_NOW)
    assert claimed is not None
    assert claimed.status is ForkGroupStatus.ADJUDICATING
    assert decided is not None
    assert decided.status is ForkGroupStatus.DECIDED
    assert failed is not None
    assert failed.status is ForkGroupStatus.FAILED
    assert resolved is not None
    assert resolved.status is ForkGroupStatus.ACCEPTED
    assert adopted is not None
    assert adopted[1].adopted_at == _NOW
    claim_sql, claim_params = pool.queries[0]
    assert "status = 'adjudicating'" in claim_sql
    assert "kind = 'speculative' AND status = 'running'" in claim_sql
    assert claim_params[0] == _NOW
    complete_sql, complete_params = pool.queries[1]
    assert "kind = 'speculative' AND status = 'adjudicating'" in complete_sql
    assert complete_params[0] == 'decided'
    assert complete_params[1] is not None
    fail_sql, _ = pool.queries[2]
    assert "status IN ('running', 'adjudicating')" in fail_sql
    assert 'COALESCE(%s, adjudication)' in fail_sql
    resolve_sql, _ = pool.queries[3]
    assert "kind = 'proposal' AND status = 'proposed'" in resolve_sql
    adopt_sql, _ = pool.queries[4]
    assert 'COALESCE(b.adopted_at, %s)' in adopt_sql
    assert "g.kind = 'speculative'" in adopt_sql

    with pytest.raises(ValueError, match='ничья'):
        await repo.complete_adjudication(
            _GROUP_ID,
            status=ForkGroupStatus.TIED,
            winner_branch_id=_BRANCH_ID,
            adjudication={},
            now=_NOW,
        )
    with pytest.raises(ValueError, match='неизвестное действие'):
        await repo.resolve_proposal(user_id='usr-a', group_id=_GROUP_ID, action='weird', now=_NOW)


async def test_hidden_filters_wrap_conversation_list_search_and_repo() -> None:
    """Список/поиск и репозиторий исключают непринятые спекулятивные ветки в SQL."""
    pool = _Pool([], [], [])
    read_model = PostgresConversationReadModel(pool=pool)  # ty: ignore[invalid-argument-type]
    await read_model.list_conversations(user_id='usr-a', limit=5)
    await read_model.search_conversations_by_title(user_id='usr-a', title_pattern='%x%', limit=5)
    await read_model.search_conversations_by_title(user_id='usr-a', title_pattern='%x%', limit=5)
    repo = PostgresConversationRepository(pool=pool)  # ty: ignore[invalid-argument-type]
    await repo.list_for_user(user_id='usr-a', limit=5)

    predicate = hidden_speculative_branch_sql('c')
    assert 'app.fork_group_branches' in predicate
    assert 'adopted_at IS NULL' in predicate
    for sql, _params in pool.queries:
        if 'FROM app.conversations' in sql:
            assert 'app.fork_group_branches' in sql
            assert 'adopted_at IS NULL' in sql
            assert "fg.kind = 'speculative'" in sql


async def test_curators_and_triggers_exclude_speculative_fork_runs() -> None:
    """Кураторы памяти/скиллов и триггеры не читают speculative_fork как обычный ход."""
    pool = _Pool([], [], [], {'total': 0})
    memory_jobs = PostgresMemoryCurationJobRepository(pool=pool)  # ty: ignore[invalid-argument-type]
    skill_curator = PostgresSkillCuratorRepository(pool=pool)  # ty: ignore[invalid-argument-type]
    triggers = PostgresUserTriggerRepository(pool=pool)  # ty: ignore[invalid-argument-type]
    await memory_jobs.list_due_users(now=_NOW, due_before=_NOW, limit=5)
    await memory_jobs.list_runs_for_curation(
        user_id='usr-a',
        after_created_at=None,
        after_run_id='',
        upper_bound=_NOW,
        limit=5,
    )
    await skill_curator.list_due_users(now=_NOW, due_before=_NOW, limit=5)
    await triggers.count_completed_runs(user_id='usr-a', since=_NOW, until=_NOW)

    assert len(pool.queries) == 4
    for sql, _params in pool.queries:
        assert 'speculative_fork' in sql
    assert "r.execution_class NOT IN ('research', 'speculative_fork', 'subagent')" in pool.queries[0][0]
    assert (
        "execution_class NOT IN ('scheduled', 'speculative_fork', 'subagent', 'subagent_followup')"
        in pool.queries[3][0]
    )


async def test_curators_filter_system_origin_input_and_background_runs() -> None:
    """Кураторы не считают служебный followup-вход словами пользователя."""
    pool = _Pool([], [], [], [])
    memory_jobs = PostgresMemoryCurationJobRepository(pool=pool)  # ty: ignore[invalid-argument-type]
    skill_curator = PostgresSkillCuratorRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    await memory_jobs.list_curation_messages(user_id='usr-a', run_ids=['run-1'])
    await skill_curator.list_curation_messages(user_id='usr-a', run_ids=['run-1'])

    assert len(pool.queries) == 2
    for sql, _params in pool.queries:
        normalized = ' '.join(sql.split())
        assert "COALESCE(m.metadata->>'origin', '') IN ('subagent_followup')" in normalized
        assert "m.role = 'user'" in normalized
        assert "c.conversation_kind <> 'chat'" in normalized
