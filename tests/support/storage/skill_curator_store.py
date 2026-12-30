"""In-memory двойник control plane куратора скиллов для unit-тестов."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from src.application.conversations.visibility import (
    CONVERSATION_KIND_CHAT,
    CURATION_EXCLUDED_EXECUTION_CLASSES,
)
from src.application.errors import VersionConflictError
from src.application.skill_curator.dto import (
    PreparedSkillProposal,
    SkillCurationCommit,
    SkillCurationCommitKind,
    SkillCurationCommitResult,
    SkillCurationJob,
    SkillCuratorState,
    SkillProposal,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from src.application.memory_workspace.dto import MemoryCurationMessage, MemoryCurationRun

__all__ = ['InMemorySkillCuratorStore']


class InMemorySkillCuratorStore:
    """Общий двойник портов состояния, задач и предложений куратора скиллов."""

    def __init__(self) -> None:
        self.states: dict[str, SkillCuratorState] = {}
        self.jobs: dict[UUID, SkillCurationJob] = {}
        self.proposals: dict[UUID, SkillProposal] = {}
        self.curation_runs: dict[str, list[MemoryCurationRun]] = {}
        self.curation_messages: dict[str, list[MemoryCurationMessage]] = {}
        self.deleted_users: set[str] = set()
        self.due_users: list[str] = []
        self.fail_finalize: Exception | None = None

    # --- state ---------------------------------------------------------

    async def get_state(self, *, user_id: str) -> SkillCuratorState | None:
        return self.states.get(user_id)

    async def ensure_state(self, *, user_id: str, now: datetime) -> SkillCuratorState:
        state = self.states.get(user_id)
        if state is None:
            state = SkillCuratorState(user_id=user_id, updated_at=now)
            self.states[user_id] = state
        return state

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
        state = await self.ensure_state(user_id=user_id, now=now)
        updated = replace(
            state,
            automode_enabled=state.automode_enabled if automode_enabled is None else automode_enabled,
            automode_scope=state.automode_scope if automode_scope is None else automode_scope,
            automode_min_confidence=(
                state.automode_min_confidence if automode_min_confidence is None else automode_min_confidence
            ),
            update_paused=state.update_paused if curation_paused is None else curation_paused,
            updated_at=now,
        )
        self.states[user_id] = updated
        return updated

    async def list_due_users(self, *, now: datetime, due_before: datetime, limit: int) -> list[str]:
        del now, due_before
        return self.due_users[: max(1, limit)]

    # --- jobs ----------------------------------------------------------

    async def enqueue_or_get_active(
        self,
        *,
        user_id: str,
        trigger: str,
        window_upper_bound: datetime,
        now: datetime,
    ) -> tuple[SkillCurationJob, bool]:
        active = await self.get_active_for_user(user_id=user_id)
        if active is not None:
            return active, False
        job = SkillCurationJob(
            job_id=uuid4(),
            user_id=user_id,
            trigger=trigger,
            status='pending',
            lease_until=None,
            attempts=0,
            error_code=None,
            created_at=now,
            updated_at=now,
            finished_at=None,
            window_upper_bound=window_upper_bound,
        )
        self.jobs[job.job_id] = job
        return job, True

    async def list_claimable(self, *, now: datetime, limit: int) -> list[SkillCurationJob]:
        result: list[SkillCurationJob] = []
        for job in sorted(self.jobs.values(), key=lambda item: (item.created_at, item.job_id)):
            if job.user_id in self.deleted_users:
                continue
            state = self.states.get(job.user_id)
            if state is not None and state.update_paused:
                continue
            claimable = job.status == 'pending' or (
                job.status == 'running' and (job.lease_until is None or job.lease_until < now)
            )
            if claimable:
                result.append(job)
            if len(result) >= max(1, limit):
                break
        return result

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> SkillCurationJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.user_id in self.deleted_users:
            return None
        state = self.states.get(job.user_id)
        if state is not None and state.update_paused:
            return None
        claimable = job.status == 'pending' or (
            job.status == 'running' and (job.lease_until is None or job.lease_until < now)
        )
        if not claimable:
            return None
        updated = replace(
            job,
            status='running',
            attempts=job.attempts + 1,
            lease_until=now + _seconds(lease_seconds),
            error_code=None,
            window_upper_bound=job.window_upper_bound or now,
            updated_at=now,
        )
        self.jobs[job_id] = updated
        return updated

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempts: int,
        now: datetime,
        lease_seconds: float,
    ) -> bool:
        job = self.jobs.get(job_id)
        if (
            job is None
            or job.status != 'running'
            or job.attempts != attempts
            or job.lease_until is None
            or job.lease_until <= now
        ):
            return False
        self.jobs[job_id] = replace(job, lease_until=now + _seconds(lease_seconds), updated_at=now)
        return True

    async def finish_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        status: str,
        now: datetime,
        error_code: str | None = None,
    ) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return False
        self.jobs[job_id] = replace(
            job,
            status=status,
            error_code=error_code,
            lease_until=None,
            updated_at=now,
            finished_at=now,
        )
        return True

    async def defer_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        error_code: str | None,
        now: datetime,
    ) -> bool:
        job = self.jobs.get(job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return False
        self.jobs[job_id] = replace(
            job,
            status='pending',
            error_code=error_code,
            lease_until=None,
            updated_at=now,
            finished_at=None,
        )
        return True

    async def get_job(self, *, job_id: UUID) -> SkillCurationJob | None:
        return self.jobs.get(job_id)

    async def get_active_for_user(self, *, user_id: str) -> SkillCurationJob | None:
        for job in sorted(self.jobs.values(), key=lambda item: item.created_at):
            if job.user_id == user_id and job.status in {'pending', 'running'}:
                return job
        return None

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[SkillCurationJob]:
        items = sorted(
            (job for job in self.jobs.values() if job.user_id == user_id),
            key=lambda item: (item.created_at, item.job_id),
            reverse=True,
        )
        return items[: max(1, limit)]

    @staticmethod
    def _run_visible_for_curation(run: MemoryCurationRun) -> bool:
        """Повторить SQL-фильтр окна: только видимый chat без фоновых классов."""
        return (
            run.conversation_kind == CONVERSATION_KIND_CHAT
            and run.execution_class not in CURATION_EXCLUDED_EXECUTION_CLASSES
        )

    async def list_runs_for_curation(
        self,
        *,
        user_id: str,
        after_created_at: datetime | None,
        after_run_id: str,
        upper_bound: datetime,
        limit: int,
    ) -> list[MemoryCurationRun]:
        runs = self.curation_runs.get(user_id, [])
        selected = [
            run
            for run in runs
            if self._run_visible_for_curation(run)
            and run.created_at <= upper_bound
            and (after_created_at is None or (run.created_at, run.run_id) > (after_created_at, after_run_id))
        ]
        return selected[: max(1, limit)]

    async def list_curation_messages(
        self,
        *,
        user_id: str,
        run_ids: Sequence[str],
    ) -> list[MemoryCurationMessage]:
        selected = set(run_ids)
        hidden = {run.run_id for run in self.curation_runs.get(user_id, []) if not self._run_visible_for_curation(run)}
        return [
            message
            for message in self.curation_messages.get(user_id, [])
            if message.run_id in selected and message.run_id not in hidden and not message.is_system_origin
        ]

    async def finalize_skill_curation(self, commit: SkillCurationCommit) -> SkillCurationCommitResult:
        if self.fail_finalize is not None:
            raise self.fail_finalize
        job = self.jobs.get(commit.job_id)
        if job is None or job.user_id != commit.user_id or job.status != 'running' or job.attempts != commit.attempts:
            return SkillCurationCommitResult(kind=SkillCurationCommitKind.JOB_LOST)
        state = await self.ensure_state(user_id=commit.user_id, now=commit.now)
        if state.update_paused:
            self.jobs[commit.job_id] = replace(
                job,
                status='pending',
                error_code='paused',
                lease_until=None,
                updated_at=commit.now,
                finished_at=None,
            )
            return SkillCurationCommitResult(kind=SkillCurationCommitKind.PAUSED, error_code='paused')
        if not commit.proposals:
            self.states[commit.user_id] = replace(
                state,
                last_curated_at=commit.now,
                last_curated_run_created_at=commit.watermark_created_at,
                last_curated_run_id=commit.watermark_run_id,
                updated_at=commit.now,
            )
            self.jobs[commit.job_id] = replace(
                job,
                status='no_changes',
                error_code=None,
                lease_until=None,
                updated_at=commit.now,
                finished_at=commit.now,
            )
            return SkillCurationCommitResult(kind=SkillCurationCommitKind.NO_CHANGES)
        inserted: list[UUID] = []
        existing_keys = {(row.user_id, row.dedupe_key) for row in self.proposals.values()}
        for item in commit.proposals:
            if (commit.user_id, item.dedupe_key) in existing_keys:
                continue
            row = _proposal_from_prepared(commit, item)
            self.proposals[item.proposal_id] = row
            existing_keys.add((commit.user_id, item.dedupe_key))
            inserted.append(item.proposal_id)
        self.states[commit.user_id] = replace(
            state,
            last_curated_at=commit.now,
            last_curated_run_created_at=commit.watermark_created_at,
            last_curated_run_id=commit.watermark_run_id,
            updated_at=commit.now,
        )
        self.jobs[commit.job_id] = replace(
            job,
            status='completed',
            error_code=None,
            lease_until=None,
            updated_at=commit.now,
            finished_at=commit.now,
        )
        return SkillCurationCommitResult(
            kind=SkillCurationCommitKind.COMPLETED,
            inserted_proposal_ids=tuple(inserted),
        )

    # --- proposals -----------------------------------------------------

    async def get_proposal(self, *, user_id: str, proposal_id: UUID) -> SkillProposal | None:
        row = self.proposals.get(proposal_id)
        return row if row is not None and row.user_id == user_id else None

    async def list_proposals(self, *, user_id: str, status: str | None, limit: int) -> list[SkillProposal]:
        rows = sorted(
            (
                row
                for row in self.proposals.values()
                if row.user_id == user_id and (status is None or row.status == status)
            ),
            key=lambda item: (item.created_at, item.proposal_id),
            reverse=True,
        )
        return rows[: max(1, limit)]

    async def begin_apply(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'pending':
            return None
        return self._replace(row, status='applying', last_error_code=None, updated_at=now)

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
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'applying':
            return None
        return self._replace(
            row,
            status='applied',
            applied_mode=applied_mode,
            applied_skill_id=applied_skill_id,
            applied_revision=applied_revision,
            previous_revision=previous_revision,
            decided_at=row.decided_at or now,
            applied_at=now,
            updated_at=now,
            last_error_code=None,
        )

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
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'applying':
            return False
        self._replace(
            row,
            status='pending',
            last_error_code=error_code,
            auto_mode=row.auto_mode if auto_mode is None else auto_mode,
            auto_reason=row.auto_reason if auto_reason is None else auto_reason,
            updated_at=now,
        )
        return True

    async def reject_proposal(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'pending':
            return None
        return self._replace(row, status='rejected', decided_at=now, updated_at=now, last_error_code=None)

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
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'pending':
            return None
        return self._replace(
            row,
            auto_mode=auto_mode,
            auto_reason=auto_reason,
            risk_score=risk_score,
            updated_at=now,
        )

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
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'pending':
            return None
        duplicate = any(
            other.user_id == user_id and other.dedupe_key == dedupe_key and other.proposal_id != proposal_id
            for other in self.proposals.values()
        )
        if duplicate:
            raise VersionConflictError('Похожее предложение уже существует.')
        return self._replace(
            row,
            proposed_fingerprint=proposed_fingerprint,
            dedupe_key=dedupe_key,
            rationale_chars=rationale_chars,
            auto_mode='user_edited',
            auto_reason='user_edited',
            risk_score=None,
            last_error_code=None,
            updated_at=now,
        )

    async def begin_rollback(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'applied':
            return None
        return self._replace(row, status='rolling_back', last_error_code=None, updated_at=now)

    async def mark_rolled_back(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'rolling_back':
            return None
        return self._replace(
            row,
            status='rolled_back',
            rolled_back_at=now,
            updated_at=now,
            last_error_code=None,
        )

    async def revert_rollback(self, *, user_id: str, proposal_id: UUID, error_code: str, now: datetime) -> bool:
        row = self._owned(user_id, proposal_id)
        if row is None or row.status != 'rolling_back':
            return False
        self._replace(row, status='applied', last_error_code=error_code, updated_at=now)
        return True

    async def count_auto_applied_for_job(self, *, user_id: str, job_id: UUID) -> int:
        return sum(
            1
            for row in self.proposals.values()
            if row.user_id == user_id
            and row.source_job_id == job_id
            and row.status == 'applied'
            and row.applied_mode == 'auto'
        )

    def _owned(self, user_id: str, proposal_id: UUID) -> SkillProposal | None:
        row = self.proposals.get(proposal_id)
        return row if row is not None and row.user_id == user_id else None

    def _replace(self, row: SkillProposal, **changes: Any) -> SkillProposal:
        updated = replace(row, **changes)
        self.proposals[row.proposal_id] = updated
        return updated


def _seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def _proposal_from_prepared(commit: SkillCurationCommit, item: PreparedSkillProposal) -> SkillProposal:
    return SkillProposal(
        proposal_id=item.proposal_id,
        user_id=commit.user_id,
        source_job_id=commit.job_id,
        kind=item.kind,
        target_skill_id=item.target_skill_id,
        status='pending',
        base_revision=item.base_revision,
        proposed_fingerprint=item.proposed_fingerprint,
        dedupe_key=item.dedupe_key,
        object_key=item.object_key,
        rationale_chars=item.rationale_chars,
        source_conversation_ids=item.source_conversation_ids,
        auto_mode='disabled',
        auto_reason=None,
        risk_score=None,
        applied_mode=None,
        previous_revision=None,
        applied_revision=None,
        applied_skill_id=None,
        last_error_code=None,
        created_at=commit.now,
        updated_at=commit.now,
        decided_at=None,
        applied_at=None,
        rolled_back_at=None,
    )
