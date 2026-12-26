"""Порты куратора скиллов, предложений и auto-mode."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from src.application.memory_workspace.dto import MemoryCurationMessage, MemoryCurationRun
    from src.application.skill_curator.dto import (
        SkillAutoModeDecision,
        SkillAutoModeRequest,
        SkillCurationCommit,
        SkillCurationCommitResult,
        SkillCurationJob,
        SkillCuratorAgentDecision,
        SkillCuratorRequest,
        SkillCuratorState,
        SkillProposal,
    )

__all__ = [
    'SkillAutoModeGatePort',
    'SkillContentPort',
    'SkillCuratorAgentPort',
    'SkillCuratorRepositoryPort',
    'SkillCuratorStorePort',
    'SkillProposalRepositoryPort',
]


@runtime_checkable
class SkillContentPort(Protocol):
    """Текстовый content plane S3 по готовым ключам домена."""

    async def read_content(self, key: str) -> str | None:
        """Прочитать текст; `None` — объекта нет, транспортные ошибки — исключение."""
        ...

    async def write_content(self, key: str, text: str) -> None:
        """Записать текст целиком; ошибка транспорта пробрасывается."""
        ...

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты префикса; вернуть число удалённых."""
        ...

    async def list_keys(self, prefix: str) -> list[str]:
        """Вернуть ключи префикса постранично."""
        ...


@runtime_checkable
class SkillCuratorRepositoryPort(Protocol):
    """Control plane состояния и durable-очереди куратора скиллов."""

    async def get_state(self, *, user_id: str) -> SkillCuratorState | None:
        """Вернуть состояние владельца или `None`."""
        ...

    async def ensure_state(self, *, user_id: str, now: datetime) -> SkillCuratorState:
        """Создать состояние при отсутствии без гонок."""
        ...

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
        """Обновить переданные настройки владельца и вернуть состояние."""
        ...

    async def list_due_users(
        self,
        *,
        now: datetime,
        due_before: datetime,
        limit: int,
    ) -> list[str]:
        """Вернуть пользователей с due-расписанием и новым окном run'ов."""
        ...

    async def enqueue_or_get_active(
        self,
        *,
        user_id: str,
        trigger: str,
        window_upper_bound: datetime,
        now: datetime,
    ) -> tuple[SkillCurationJob, bool]:
        """Создать pending-job либо вернуть активную; `True` — создана новая."""
        ...

    async def list_claimable(self, *, now: datetime, limit: int) -> list[SkillCurationJob]:
        """Вернуть pending или просроченные running-jobs без паузы и tombstone."""
        ...

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> SkillCurationJob | None:
        """Атомарно захватить job с `attempts+1` и lease."""
        ...

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempts: int,
        now: datetime,
        lease_seconds: float,
    ) -> bool:
        """Продлить lease только владельцу попытки."""
        ...

    async def finish_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        status: str,
        now: datetime,
        error_code: str | None = None,
    ) -> bool:
        """CAS-финиш задачи владельцем попытки."""
        ...

    async def defer_job(
        self,
        *,
        job_id: UUID,
        attempts: int,
        error_code: str | None,
        now: datetime,
    ) -> bool:
        """Вернуть running-job в pending без движения watermark."""
        ...

    async def get_job(self, *, job_id: UUID) -> SkillCurationJob | None:
        """Вернуть job по id."""
        ...

    async def get_active_for_user(self, *, user_id: str) -> SkillCurationJob | None:
        """Вернуть активную (`pending`/`running`) job пользователя."""
        ...

    async def list_jobs(self, *, user_id: str, limit: int = 20) -> list[SkillCurationJob]:
        """Вернуть jobs пользователя от новых к старым."""
        ...

    async def list_runs_for_curation(
        self,
        *,
        user_id: str,
        after_created_at: datetime | None,
        after_run_id: str,
        upper_bound: datetime,
        limit: int,
    ) -> list[MemoryCurationRun]:
        """Вернуть completed-разговоры окна после watermark без research/deleted."""
        ...

    async def list_curation_messages(
        self,
        *,
        user_id: str,
        run_ids: Sequence[str],
    ) -> list[MemoryCurationMessage]:
        """Вернуть сообщения user и финальный assistant выбранных run'ов."""
        ...

    async def finalize_skill_curation(self, commit: SkillCurationCommit) -> SkillCurationCommitResult:
        """Одной транзакцией зафиксировать предложения, watermark и статус job."""
        ...


@runtime_checkable
class SkillProposalRepositoryPort(Protocol):
    """Durable-переходы предложений скиллов с CAS и ownership."""

    async def get_proposal(self, *, user_id: str, proposal_id: UUID) -> SkillProposal | None:
        """Вернуть предложение владельца; чужое неотличимо от отсутствующего."""
        ...

    async def list_proposals(
        self,
        *,
        user_id: str,
        status: str | None,
        limit: int,
    ) -> list[SkillProposal]:
        """Вернуть предложения владельца от новых к старым."""
        ...

    async def begin_apply(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `pending -> applying`; `None` — статус уже изменился."""
        ...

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
        ...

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
        ...

    async def reject_proposal(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `pending -> rejected`."""
        ...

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
        ...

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
        """Обновить отпечаток/dedupe после правки пользователем; конфликт — исключение."""
        ...

    async def begin_rollback(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `applied -> rolling_back`."""
        ...

    async def mark_rolled_back(self, *, user_id: str, proposal_id: UUID, now: datetime) -> SkillProposal | None:
        """CAS `rolling_back -> rolled_back`."""
        ...

    async def revert_rollback(self, *, user_id: str, proposal_id: UUID, error_code: str, now: datetime) -> bool:
        """Вернуть `rolling_back -> applied` с безопасным кодом ошибки."""
        ...

    async def count_auto_applied_for_job(self, *, user_id: str, job_id: UUID) -> int:
        """Сколько предложений задачи уже применено auto-mode."""
        ...

    async def finalize_skill_curation(self, commit: SkillCurationCommit) -> SkillCurationCommitResult:
        """Фиксация задачи: реализует тот же адаптер, что и curation repository."""
        ...


@runtime_checkable
class SkillCuratorStorePort(SkillCuratorRepositoryPort, SkillProposalRepositoryPort, Protocol):
    """Единый PostgreSQL-адаптер состояния, задач и предложений куратора скиллов."""


@runtime_checkable
class SkillCuratorAgentPort(Protocol):
    """Узкий порт вызова скрытого куратора скиллов."""

    async def curate(self, request: SkillCuratorRequest) -> SkillCuratorAgentDecision:
        """Получить валидированное по схеме решение; ошибка — исключение."""
        ...


@runtime_checkable
class SkillAutoModeGatePort(Protocol):
    """Детерминированный гейт и классификатор риска auto-mode."""

    async def evaluate(self, request: SkillAutoModeRequest) -> SkillAutoModeDecision:
        """Вернуть fail-closed решение auto-mode без побочных эффектов."""
        ...
