"""SQL-контракт PostgreSQL-репозитория куратора скиллов на fake pool."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from src.application.skill_curator.dto import (
    PreparedSkillProposal,
    SkillCurationCommit,
    SkillCurationCommitKind,
)
from src.application.user_skills.dto import UserSkillFields
from src.infrastructure.persistence import PostgresSkillCuratorRepository

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


class _Cursor:
    def __init__(
        self, sqls: list[tuple[str, Any]], one: list[dict[str, Any] | None], many: list[list[dict[str, Any]]]
    ) -> None:
        self._sqls = sqls
        self._one = list(one)
        self._many = list(many)

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        del exc
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._sqls.append((' '.join(sql.split()), params))

    async def fetchone(self) -> dict[str, Any] | None:
        return self._one.pop(0) if self._one else None

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._many.pop(0) if self._many else []


class _Transaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        del exc
        return False


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        del exc
        return False

    def cursor(self) -> _Cursor:
        return self._cursor

    def transaction(self) -> _Transaction:
        return _Transaction()


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self._conn = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._conn


def _cursor(
    *,
    one: list[dict[str, Any] | None] | None = None,
    many: list[list[dict[str, Any]]] | None = None,
) -> tuple[_Cursor, list[tuple[str, Any]]]:
    sqls: list[tuple[str, Any]] = []
    return _Cursor(sqls, one or [], many or []), sqls


def _repo(cursor: _Cursor) -> PostgresSkillCuratorRepository:
    return PostgresSkillCuratorRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]


def _fields() -> UserSkillFields:
    return UserSkillFields(
        name='План релиза',
        description='Помогает собрать вопросы и факты',
        when_to_use='нужна подготовка',
        when_not_to_use='нужен разбор задачи',
        steps=('Собери требования',),
        boundaries='Не придумывай факты.',
        verification='',
    )


def _prepared(user_id: str, proposal_id: UUID) -> PreparedSkillProposal:
    return PreparedSkillProposal(
        proposal_id=proposal_id,
        kind='create',
        target_skill_id=None,
        base_revision=None,
        base_fields=None,
        proposed_fields=_fields(),
        rationale='секретный текст обоснования',
        source_conversation_ids=('run-1',),
        proposed_fingerprint='fp-1',
        dedupe_key='create:plan:fp-1',
        object_key=f'users/{user_id}/skill_proposals/{proposal_id}.json',
        rationale_chars=25,
        preview_skill_id='plan',
        rendered_preview='# не должен попадать в SQL',
    )


def _job_row(user_id: str, job_id: UUID, *, attempts: int = 1, status: str = 'running') -> dict[str, Any]:
    return {
        'job_id': str(job_id),
        'user_id': user_id,
        'trigger': 'manual',
        'status': status,
        'lease_until': _NOW,
        'attempts': attempts,
        'error_code': None,
        'created_at': _NOW,
        'updated_at': _NOW,
        'finished_at': None,
        'window_upper_bound': _NOW,
        'requeue_count': 0,
    }


async def test_finalize_completed_inserts_proposal_and_never_sends_content() -> None:
    """Фиксация вставляет строку, двигает watermark и не передаёт контент в SQL."""
    user_id = 'u1'
    job_id = uuid4()
    proposal_id = uuid4()
    cursor, sqls = _cursor(
        one=[
            {'update_paused': False},
            _job_row(user_id, job_id),
            {'proposal_id': str(proposal_id)},
        ]
    )
    repo = _repo(cursor)
    proposal = _prepared(user_id, proposal_id)
    commit = SkillCurationCommit(
        user_id=user_id,
        job_id=job_id,
        attempts=1,
        proposals=(proposal,),
        watermark_created_at=_NOW,
        watermark_run_id='run-1',
        now=_NOW,
    )

    result = await repo.finalize_skill_curation(commit)

    assert result.kind is SkillCurationCommitKind.COMPLETED
    assert result.inserted_proposal_ids == (proposal_id,)
    queries = [sql for sql, _params in sqls]
    assert any('INSERT INTO app.skill_proposals' in sql for sql in queries)
    assert any("status = 'completed'" in sql for sql in queries)
    assert any('UPDATE app.skill_curator_state' in sql for sql in queries)
    assert any('FOR UPDATE' in sql for sql in queries)
    insert_params = next(params for sql, params in sqls if 'INSERT INTO app.skill_proposals' in sql)
    serialized = str(insert_params)
    assert 'секретный текст обоснования' not in serialized
    assert 'не должен попадать в SQL' not in serialized
    assert proposal.proposed_fingerprint in serialized
    assert proposal.dedupe_key in serialized
    assert 'ON CONFLICT (user_id, dedupe_key) DO NOTHING' in next(
        sql for sql in queries if 'INSERT INTO app.skill_proposals' in sql
    )


async def test_finalize_paused_defers_without_inserting_proposals_or_watermark() -> None:
    """Пауза в транзакции возвращает pending и не вставляет предложения."""
    user_id = 'u1'
    job_id = uuid4()
    cursor, sqls = _cursor(one=[{'update_paused': True}, _job_row(user_id, job_id)])
    repo = _repo(cursor)
    commit = SkillCurationCommit(
        user_id=user_id,
        job_id=job_id,
        attempts=1,
        proposals=(_prepared(user_id, uuid4()),),
        watermark_created_at=_NOW,
        watermark_run_id='run-1',
        now=_NOW,
    )

    result = await repo.finalize_skill_curation(commit)

    assert result.kind is SkillCurationCommitKind.PAUSED
    assert result.error_code == 'paused'
    queries = [sql for sql, _params in sqls]
    assert not any('INSERT INTO app.skill_proposals' in sql for sql in queries)
    assert not any('UPDATE app.skill_curator_state' in sql for sql in queries)
    paused_sql = next(sql for sql in queries if "status = 'pending'" in sql)
    assert "error_code = 'paused'" in paused_sql
    assert "status = 'running' AND attempts = %s" in paused_sql


async def test_finalize_lost_job_returns_job_lost() -> None:
    """Несовпадение attempts/status не позволяет фиксировать предложения."""
    cursor, sqls = _cursor(one=[{'update_paused': False}, _job_row('u1', uuid4(), attempts=2)])
    repo = _repo(cursor)

    result = await repo.finalize_skill_curation(
        SkillCurationCommit(
            user_id='u1',
            job_id=uuid4(),
            attempts=1,
            proposals=(_prepared('u1', uuid4()),),
            watermark_created_at=_NOW,
            watermark_run_id='run-1',
            now=_NOW,
        )
    )

    assert result.kind is SkillCurationCommitKind.JOB_LOST
    assert not any('INSERT INTO app.skill_proposals' in sql for sql, _ in sqls)


def _proposal_row(user_id: str, proposal_id: UUID) -> dict[str, Any]:
    return {
        'proposal_id': str(proposal_id),
        'user_id': user_id,
        'source_job_id': str(uuid4()),
        'kind': 'create',
        'target_skill_id': None,
        'status': 'pending',
        'base_revision': None,
        'proposed_fingerprint': 'fp',
        'dedupe_key': 'dedupe',
        'object_key': f'users/{user_id}/skill_proposals/{proposal_id}.json',
        'rationale_chars': 10,
        'source_conversation_ids': ['run-1'],
        'auto_mode': 'disabled',
        'auto_reason': None,
        'risk_score': None,
        'applied_mode': None,
        'previous_revision': None,
        'applied_revision': None,
        'applied_skill_id': None,
        'last_error_code': None,
        'created_at': _NOW,
        'updated_at': _NOW,
        'decided_at': None,
        'applied_at': None,
        'rolled_back_at': None,
    }


async def test_proposal_reads_and_transitions_are_owner_scoped_cas_sql() -> None:
    """Чтения фильтруют user_id; переходы статусов защищены CAS-условием."""
    user_id = 'u1'
    proposal_id = uuid4()
    cursor, sqls = _cursor(
        one=[_proposal_row(user_id, proposal_id), None, None, None],
        many=[[], []],
    )
    repo = _repo(cursor)

    found = await repo.get_proposal(user_id=user_id, proposal_id=proposal_id)
    foreign = await repo.get_proposal(user_id='u2', proposal_id=proposal_id)
    rejected = await repo.reject_proposal(user_id=user_id, proposal_id=proposal_id, now=_NOW)
    applied = await repo.mark_applied(
        user_id=user_id,
        proposal_id=proposal_id,
        applied_mode='manual',
        applied_skill_id='plan',
        applied_revision='rev-2',
        previous_revision=None,
        now=_NOW,
    )
    assert found is not None
    assert found.user_id == user_id
    assert found.source_conversation_ids == ('run-1',)
    assert foreign is None
    assert rejected is None
    assert applied is None

    get_sql, get_params = sqls[0]
    assert 'WHERE user_id = %s AND proposal_id = %s' in get_sql
    assert get_params == (user_id, proposal_id)
    reject_sql, reject_params = sqls[2]
    assert "status = 'pending'" in reject_sql
    assert reject_params == (_NOW, _NOW, user_id, proposal_id)
    apply_sql, apply_params = sqls[3]
    assert "status = 'applying'" in apply_sql
    assert 'applied_mode = %s' in apply_sql
    assert apply_params[-2:] == (user_id, proposal_id)


async def test_list_count_and_rollback_sql_contracts() -> None:
    """Список фильтрует владельца/статус; rollback и авто-счётчик используют CAS/агрегат."""
    user_id = 'u1'
    proposal_id = uuid4()
    cursor, sqls = _cursor(
        one=[None, None, None, {'total': 2}],
        many=[[_proposal_row(user_id, proposal_id)], []],
    )
    repo = _repo(cursor)

    listed = await repo.list_proposals(user_id=user_id, status='pending', limit=10)
    await repo.begin_apply(user_id=user_id, proposal_id=proposal_id, now=_NOW)
    begin_rollback_result = await repo.begin_rollback(user_id=user_id, proposal_id=proposal_id, now=_NOW)
    revert_rollback = await repo.revert_rollback(
        user_id=user_id,
        proposal_id=proposal_id,
        error_code='user_changed',
        now=_NOW,
    )
    count = await repo.count_auto_applied_for_job(user_id=user_id, job_id=proposal_id)

    assert len(listed) == 1
    assert begin_rollback_result is None
    assert revert_rollback is False
    assert count == 2
    assert 'WHERE user_id = %s AND status = %s' in sqls[0][0]
    assert "status = 'applying'" in sqls[1][0]
    assert "status = 'applied'" in sqls[2][0]
    assert "status = 'rolling_back'" in sqls[3][0]
    assert "status = 'applied' AND applied_mode = 'auto'" in sqls[4][0]


async def test_update_proposed_content_sets_user_edited_and_dedupe_sql() -> None:
    """Правка предложения выставляет user_edited и обновляет отпечаток/dedupe."""
    user_id = 'u1'
    proposal_id = uuid4()
    row = _proposal_row(user_id, proposal_id)
    row.update({'auto_mode': 'user_edited', 'auto_reason': 'user_edited'})
    cursor, sqls = _cursor(one=[row])
    repo = _repo(cursor)

    updated = await repo.update_proposed_content(
        user_id=user_id,
        proposal_id=proposal_id,
        proposed_fingerprint='fp-new',
        dedupe_key='dedupe-new',
        rationale_chars=12,
        now=_NOW,
    )

    assert updated is not None
    assert updated.auto_mode == 'user_edited'
    sql, params = sqls[0]
    assert "auto_mode = 'user_edited'" in sql
    assert "status = 'pending'" in sql
    assert params == ('fp-new', 'dedupe-new', 12, _NOW, user_id, proposal_id)


async def test_claim_and_renew_lease_sql_check_attempts_and_skip_locked() -> None:
    """Claim/lease SQL исключает паузу/deleted и проверяет attempts."""
    user_id = 'u1'
    job_id = uuid4()
    cursor, sqls = _cursor(one=[_job_row(user_id, job_id), None])
    repo = _repo(cursor)

    claimed = await repo.claim_job(job_id=job_id, now=_NOW, lease_seconds=60)
    renewed = await repo.renew_lease(job_id=job_id, attempts=1, now=_NOW, lease_seconds=60)

    assert claimed is not None
    assert claimed.attempts == 1
    assert renewed is False
    claim_sql, claim_params = sqls[0]
    assert 'FOR UPDATE OF j SKIP LOCKED' in claim_sql
    assert 'attempts = j.attempts + 1' in claim_sql
    assert 'app.deleted_users' in claim_sql
    assert 'app.skill_curator_state' in claim_sql
    assert "j.status IN ('pending', 'running')" not in claim_sql
    assert claim_params[:2] == (job_id, _NOW)
    renew_sql, renew_params = sqls[1]
    assert "status = 'running' AND attempts = %s" in renew_sql
    assert renew_params == (_NOW, 60.0, _NOW, job_id, 1, _NOW)


async def test_list_claimable_and_due_sql_exclude_research_deleted_paused() -> None:
    """Очередь и due-скан фильтруют research/deleted/paused и watermark run'ов."""
    cursor, sqls = _cursor(many=[[], []])
    repo = _repo(cursor)

    await repo.list_claimable(now=_NOW, limit=5)
    await repo.list_due_users(now=_NOW, due_before=_NOW, limit=5)

    claimable_sql = sqls[0][0]
    assert "j.status = 'pending'" in claimable_sql
    assert 'app.deleted_users' in claimable_sql
    assert 'update_paused' in claimable_sql
    due_sql = sqls[1][0]
    assert "r.execution_class NOT IN ('research', 'speculative_fork', 'subagent')" in due_sql
    assert 'c.deleted_at IS NOT NULL' in due_sql
    assert 'last_curated_run_created_at' in due_sql
    assert 'app.deleted_users' in due_sql


async def test_curation_messages_filter_system_origin_input_sql() -> None:
    """Выборка сообщений куратора исключает metadata.origin служебного входа."""
    cursor, sqls = _cursor(many=[[], []])
    repo = _repo(cursor)

    await repo.list_curation_messages(user_id='u1', run_ids=['run-1'])
    await repo.list_runs_for_curation(
        user_id='u1',
        after_created_at=None,
        after_run_id='',
        upper_bound=_NOW,
        limit=5,
    )

    message_sql = sqls[0][0]
    assert "COALESCE(m.metadata->>'origin', '') IN ('subagent_followup')" in message_sql
    assert "c.conversation_kind <> 'chat'" in message_sql
    runs_sql = sqls[1][0]
    assert "r.execution_class NOT IN ('research', 'speculative_fork', 'subagent')" in runs_sql
