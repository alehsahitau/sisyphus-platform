"""Курация пользовательских скиллов: lease, окно run'ов, предложения и auto-mode.

Пайплайн повторяет дисциплину куратора памяти: задача захватывается с lease,
вход ограничен завершёнными chat-разговорами после watermark, ответ модели не
является границей доверия. Подготовленные предложения пишутся в S3 (staging →
`skill_proposals/`), затем одной транзакцией PostgreSQL фиксируются строки
предложений, watermark и статус job. После commit оценивается auto-mode; ошибка
любого шага не оставляет частично применённого скилла.
"""

from __future__ import annotations

import asyncio
import logging
import math
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.application.memory_workspace.policy import require_memory_user
from src.application.skill_curator.curation_input import collect_skill_curation_input
from src.application.skill_curator.dto import (
    PreparedSkillProposal,
    SkillAutoModeDecision,
    SkillAutoModeRequest,
    SkillCurationCommit,
    SkillCurationCommitKind,
    SkillCurationCommitResult,
    SkillCurationJob,
    SkillCurationRequestOutcome,
    SkillCurationRequestResult,
    SkillCuratorAgentDecision,
    SkillCuratorRequest,
    SkillCuratorState,
    SkillProposalPayload,
    UserSkillSettings,
)
from src.application.skill_curator.validation import (
    SkillCurationValidationError,
    prepare_skill_proposals,
    serialize_proposal_payload,
)
from src.application.user_skills.service import DEFAULT_MAX_SKILLS_PER_USER
from src.domain.notification import NotificationKind
from src.domain.skill_proposal import SKILL_PROPOSAL_SCHEMA_VERSION, SkillAutoMode
from src.domain.user_storage import skill_staging_job_prefix, skill_staging_object_key

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from uuid import UUID

    from src.application.identity.ports import DeletionTombstonePort
    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryProductMemoryPort
    from src.application.notifications.service import NotificationService
    from src.application.skill_curator.ports import (
        SkillAutoModeGatePort,
        SkillContentPort,
        SkillCuratorAgentPort,
        SkillCuratorRepositoryPort,
        SkillProposalRepositoryPort,
    )
    from src.application.skill_curator.proposals import SkillProposalService
    from src.application.user_skills.service import UserSkillsService

__all__ = ['SkillCurationService', 'SkillCuratorAgentError']

_log = logging.getLogger(__name__)

_MANUAL_TRIGGERS = frozenset({'manual', 'cron_trigger'})


class SkillCuratorAgentError(RuntimeError):
    """Ошибка вызова скрытого куратора скиллов с безопасным машинным кодом."""

    def __init__(self, code: str) -> None:
        """Сохранить код причины; сообщение не содержит PII и содержимого."""
        super().__init__(code)
        self.code = code


def _normalize_now(value: datetime) -> datetime:
    """Привести время к UTC, если часы вернули naive-значение."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _settings_from_state(state: SkillCuratorState | None, *, user_id: str) -> UserSkillSettings:
    """Собрать настройки пользователя из state (или дефолты при отсутствии строки)."""
    if state is None:
        return UserSkillSettings(user_id=user_id)
    return UserSkillSettings(
        user_id=state.user_id,
        automode_enabled=state.automode_enabled,
        automode_scope=state.automode_scope,
        automode_min_confidence=state.automode_min_confidence,
        curation_paused=state.update_paused,
        last_curated_at=state.last_curated_at,
        updated_at=state.updated_at,
    )


def _proposal_payload(prepared: PreparedSkillProposal) -> SkillProposalPayload:
    """Собрать JSON-payload предложения из подготовленной записи."""
    return SkillProposalPayload(
        schema_version=SKILL_PROPOSAL_SCHEMA_VERSION,
        kind=prepared.kind,
        target_skill_id=prepared.target_skill_id,
        base_revision=prepared.base_revision,
        base_fields=prepared.base_fields,
        proposed_fields=prepared.proposed_fields,
        rationale=prepared.rationale,
        source_conversation_ids=prepared.source_conversation_ids,
    )


def _proposal_text(prepared: PreparedSkillProposal) -> str:
    """Текст для классификатора риска без служебных путей и секретов."""
    fields = prepared.proposed_fields
    steps = '; '.join(fields.steps)
    return (
        f'kind={prepared.kind}; target={prepared.target_skill_id or "(new)"}; '
        f'name={fields.name}; description={fields.description}; when={fields.when_to_use}; '
        f'when_not={fields.when_not_to_use}; steps={steps}; boundaries={fields.boundaries}; '
        f'verification={fields.verification}; rationale={prepared.rationale}'
    )


class SkillCurationService:
    """Планировщик и исполнитель курации пользовательских скиллов."""

    def __init__(  # noqa: PLR0913 - явный DI портов, политики, агента и часов
        self,
        *,
        repository: SkillCuratorRepositoryPort,
        proposals: SkillProposalRepositoryPort,
        content: SkillContentPort,
        skills: UserSkillsService,
        agent: SkillCuratorAgentPort | None,
        policy: FileMemoryPolicy,
        notifications: NotificationService | None = None,
        tombstones: DeletionTombstonePort | None = None,
        product_memory: MemoryProductMemoryPort | None = None,
        proposal_service: SkillProposalService | None = None,
        automode_gate: SkillAutoModeGatePort | None = None,
        reserved_names: Collection[str] = (),
        max_skills_per_user: int = DEFAULT_MAX_SKILLS_PER_USER,
        clock: Callable[[], datetime] | None = None,
        agent_timeout_seconds: float | None = None,
    ) -> None:
        """Собрать сервис на прикладных портах без импорта инфраструктуры."""
        self._repository = repository
        self._proposals_repo = proposals
        self._content = content
        self._skills = skills
        self._agent = agent
        self._policy = policy
        self._notifications = notifications
        self._tombstones = tombstones
        self._product_memory = product_memory
        self._proposal_service = proposal_service
        self._automode_gate = automode_gate
        self._reserved_names = reserved_names
        self._max_skills_per_user = max_skills_per_user
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._agent_timeout_seconds = agent_timeout_seconds

    @property
    def scan_seconds(self) -> float:
        """Интервал автоматического скана из политики."""
        return self._policy.skill_curator_policy.scan_seconds

    @property
    def lease_seconds(self) -> float:
        """Длительность lease задачи из политики."""
        return self._policy.skill_curator_policy.lease_seconds

    @property
    def policy(self) -> FileMemoryPolicy:
        """Вернуть политику, которой руководствуется сервис."""
        return self._policy

    @property
    def active(self) -> bool:
        """Активен ли куратор скиллов по флагам политики."""
        return self._policy.skill_curator_active

    async def scan_due_users(self, now: datetime | None = None, limit: int = 20) -> list[str]:
        """Вернуть пользователей, которым пора планово актуализировать скиллы."""
        if not self.active:
            return []
        current = self._now() if now is None else _normalize_now(now)
        skill_policy = self._policy.skill_curator_policy
        due_before = current - timedelta(days=skill_policy.schedule_days)
        return await self._repository.list_due_users(now=current, due_before=due_before, limit=max(1, limit))

    async def enqueue_due(self, now: datetime | None = None, limit: int = 20) -> int:
        """Поставить плановые задачи due-пользователям; вернуть число новых."""
        if not self.active:
            return 0
        current = self._now() if now is None else _normalize_now(now)
        due_users = await self.scan_due_users(now=current, limit=limit)
        created_count = 0
        for user_id in due_users:
            try:
                state = await self._repository.get_state(user_id=user_id)
                if state is not None and state.update_paused:
                    continue
                job, created = await self._repository.enqueue_or_get_active(
                    user_id=user_id,
                    trigger='schedule',
                    window_upper_bound=current,
                    now=current,
                )
            except Exception as exc:  # noqa: BLE001 - один пользователь не срывает скан
                _log.warning(
                    'не удалось поставить плановую задачу куратора скиллов',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                )
                continue
            if created:
                created_count += 1
                _log.info(
                    'задача куратора скиллов поставлена',
                    extra={'user_id': user_id, 'job_id': str(job.job_id), 'trigger': job.trigger},
                )
        return created_count

    async def list_claimable_jobs(self, *, now: datetime, limit: int) -> list[SkillCurationJob]:
        """Вернуть задачи, доступные к claim (для task-loop)."""
        if not self.active:
            return []
        return await self._repository.list_claimable(now=_normalize_now(now), limit=max(1, limit))

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> SkillCurationJob | None:
        """Захватить конкретную задачу с lease (для task-loop)."""
        if not self.active:
            return None
        return await self._repository.claim_job(
            job_id=job_id,
            now=_normalize_now(now),
            lease_seconds=lease_seconds,
        )

    async def run_claimed(self, *, job_id: UUID, attempts: int, now: datetime | None = None) -> None:
        """Загрузить захваченную job и обработать её, проверив владение попыткой."""
        job = await self._repository.get_job(job_id=job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return
        await self.process_claimed(job, attempts=attempts, now=now)

    async def request_manual(  # noqa: PLR0911 - явные исходы ручного запроса
        self,
        user_id: str,
        trigger_source: str = 'manual',
    ) -> SkillCurationRequestResult:
        """Запустить ручную/триггерную курацию с проверками policy, паузы и tombstone."""
        actor = require_memory_user(user_id)
        if trigger_source not in _MANUAL_TRIGGERS:
            raise InvalidCommandError('Некорректный источник запуска курации скиллов.')
        if not self.active:
            return SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.DISABLED.value)
        try:
            deleted = await self._is_deleted(actor)
        except Exception as exc:  # noqa: BLE001 - явный отказ до постановки job
            _log.error(
                'проверка удалённого аккаунта недоступна',
                extra={'user_id': actor, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return SkillCurationRequestResult(
                outcome=SkillCurationRequestOutcome.FAILED.value,
                error_code='tombstone_unavailable',
            )
        if deleted:
            return SkillCurationRequestResult(
                outcome=SkillCurationRequestOutcome.DISABLED.value,
                error_code='account_deleted',
            )
        state = await self._repository.get_state(user_id=actor)
        active = await self._repository.get_active_for_user(user_id=actor)
        if state is not None and state.update_paused:
            return SkillCurationRequestResult(
                outcome=SkillCurationRequestOutcome.PAUSED.value,
                job_id=str(active.job_id) if active is not None else None,
                status=active.status if active is not None else '',
            )
        if active is not None:
            return SkillCurationRequestResult(
                outcome=SkillCurationRequestOutcome.ALREADY_RUNNING.value,
                job_id=str(active.job_id),
                status=active.status,
            )
        now = self._now()
        job, created = await self._repository.enqueue_or_get_active(
            user_id=actor,
            trigger=trigger_source,
            window_upper_bound=now,
            now=now,
        )
        if not created:
            return SkillCurationRequestResult(
                outcome=SkillCurationRequestOutcome.ALREADY_RUNNING.value,
                job_id=str(job.job_id),
                status=job.status,
            )
        _log.info(
            'задача куратора скиллов поставлена',
            extra={'user_id': actor, 'job_id': str(job.job_id), 'trigger': job.trigger},
        )
        return SkillCurationRequestResult(
            outcome=SkillCurationRequestOutcome.QUEUED.value,
            job_id=str(job.job_id),
            status=job.status,
        )

    async def process_claimed(  # noqa: C901, PLR0911 - явный линейный пайплайн с отказами
        self,
        job: SkillCurationJob,
        *,
        attempts: int | None = None,
        now: datetime | None = None,
    ) -> None:
        """Обработать захваченную задачу куратора скиллов по полному контракту."""
        if not self.active:
            return
        attempt = job.attempts if attempts is None else attempts
        if job.status != 'running' or job.attempts != attempt:
            return
        current = self._now() if now is None else _normalize_now(now)
        if not await self._guard_tombstone(job, attempt, current):
            return
        try:
            state = await self._repository.get_state(user_id=job.user_id)
        except Exception as exc:  # noqa: BLE001 - состояние недоступно, job терминален
            _log.error(
                'не удалось прочитать состояние куратора скиллов',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'state_unavailable', current)
            return
        effective_state = state or SkillCuratorState(user_id=job.user_id)
        if effective_state.update_paused:
            await self._defer_paused(job, attempt, current)
            return
        skill_policy = self._policy.skill_curator_policy
        try:
            collected = await collect_skill_curation_input(
                repository=self._repository,
                skills=self._skills,
                product_memory=self._product_memory,
                job=job,
                state=effective_state,
                policy=self._policy,
                now=current,
            )
        except SkillCurationValidationError as exc:  # observability noqa L2: отказ логируется ниже
            self._log_validation_failure(job, exc, message='куратор скиллов: вход не прошёл проверку')
            await self._fail_job(job, attempt, exc.code, current)
            return
        except Exception as exc:  # noqa: BLE001 - сбой чтения окна: watermark не двигаем
            _log.error(
                'не удалось собрать окно куратора скиллов',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'input_unavailable', current)
            return
        request = collected.request
        current_skills = collected.current_skills
        if not collected.runs:
            await self._finish_simple(
                job,
                attempt,
                'no_changes',
                None,
                current,
                message='куратор скиллов: новых разговоров нет',
            )
            return
        try:
            decision = await self._curate_with_lease(job, attempt, request)
        except SkillCuratorAgentError as exc:
            _log.error(
                'куратор скиллов: модель не дала валидного решения',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'code': exc.code},
            )
            await self._fail_job(job, attempt, exc.code, current)
            return
        except Exception as exc:  # noqa: BLE001 - технический сбой модели не оставляет job running
            _log.error(
                'куратор скиллов: вызов модели завершился сбоем',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'model_failed', current)
            return
        if decision is None:
            _log.warning(
                'задача куратора скиллов потеряла lease',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'attempt': attempt},
            )
            return
        try:
            prepared = prepare_skill_proposals(
                decision,
                user_id=job.user_id,
                job_id=job.job_id,
                current_skills=current_skills,
                window_run_ids=[run.run_id for run in collected.runs],
                policy=skill_policy,
                reserved_names=self._reserved_names,
                max_skills_per_user=self._max_skills_per_user,
            )
        except SkillCurationValidationError as exc:  # observability noqa L2: отказ логируется ниже
            self._log_validation_failure(job, exc, message='куратор скиллов: решение не прошло проверку')
            await self._fail_job(job, attempt, exc.code, current)
            return
        await self._commit_prepared(
            job,
            attempt,
            prepared,
            watermark_at=collected.watermark_at,
            watermark_id=collected.watermark_id,
            now=current,
        )

    async def _commit_prepared(
        self,
        job: SkillCurationJob,
        attempt: int,
        prepared: tuple[PreparedSkillProposal, ...],
        *,
        watermark_at: datetime | None,
        watermark_id: str | None,
        now: datetime,
    ) -> None:
        """Записать предложения в S3, атомарно зафиксировать в PG и выполнить post-commit."""
        staging_prefix = skill_staging_job_prefix(job.user_id, job.job_id)
        written_final: list[str] = []
        try:
            for proposal in prepared:
                payload_raw = serialize_proposal_payload(_proposal_payload(proposal))
                staging_key = skill_staging_object_key(job.user_id, job.job_id, f'{proposal.proposal_id}.json')
                await self._content.write_content(staging_key, payload_raw)
                await self._content.write_content(proposal.object_key, payload_raw)
                written_final.append(proposal.object_key)
        except Exception as exc:  # noqa: BLE001 - S3 до commit не оставляет строк в PG
            _log.error(
                'не удалось записать предложения скиллов в хранилище',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._cleanup_failed_commit(job, written_final, staging_prefix)
            await self._fail_job(job, attempt, 'storage_unavailable', now)
            return
        commit = SkillCurationCommit(
            user_id=job.user_id,
            job_id=job.job_id,
            attempts=attempt,
            proposals=prepared,
            watermark_created_at=watermark_at,
            watermark_run_id=watermark_id,
            now=now,
        )
        try:
            result = await self._repository.finalize_skill_curation(commit)
        except Exception as exc:  # noqa: BLE001 - откат транзакции удаляет S3-объекты
            _log.error(
                'не удалось зафиксировать предложения скиллов в PostgreSQL',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._cleanup_failed_commit(job, written_final, staging_prefix)
            await self._fail_job(job, attempt, 'finalize_failed', now)
            return
        await self._cleanup_prefix_best_effort(staging_prefix, user_id=job.user_id, job_id=job.job_id)
        if result.kind is SkillCurationCommitKind.COMPLETED:
            inserted = set(result.inserted_proposal_ids)
            await self._delete_duplicate_objects(job, prepared, inserted)
            _log.info(
                'предложения куратора скиллов зафиксированы',
                extra={
                    'user_id': job.user_id,
                    'job_id': str(job.job_id),
                    'count': len(inserted),
                    'trigger': job.trigger,
                },
            )
            await self._after_commit(job, prepared, inserted)
            return
        await self._delete_keys_best_effort(
            list(written_final),
            user_id=job.user_id,
            job_id=job.job_id,
        )
        self._log_non_completed(job, result)

    async def _after_commit(
        self,
        job: SkillCurationJob,
        prepared: tuple[PreparedSkillProposal, ...],
        inserted: set[UUID],
    ) -> None:
        """Оценить auto-mode для вставленных предложений и опубликовать уведомления."""
        if not inserted:
            return
        current = self._now()
        try:
            state = await self._repository.get_state(user_id=job.user_id)
        except Exception as exc:  # noqa: BLE001 - fallback к дефолтным настройкам безопаснее отказа
            _log.warning(
                'не удалось перечитать настройки после фиксации предложений',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
            )
            state = None
        settings = _settings_from_state(state, user_id=job.user_id)
        for proposal in prepared:
            if proposal.proposal_id not in inserted:
                continue
            await self._process_proposal_after_commit(job, proposal, settings, current)

    async def _process_proposal_after_commit(
        self,
        job: SkillCurationJob,
        proposal: PreparedSkillProposal,
        settings: UserSkillSettings,
        now: datetime,
    ) -> None:
        """Выполнить auto-mode гейт и применить предложение, либо уведомить о готовности."""
        auto_mode = SkillAutoMode.DISABLED.value
        auto_reason = 'automode_unavailable'
        risk_score: float | None = None
        if self._automode_gate is not None and self._proposal_service is not None:
            request = await self._build_automode_request(job, proposal, settings)
            try:
                decision = await self._automode_gate.evaluate(request)
            except Exception as exc:  # noqa: BLE001 - fail-closed: любая ошибка = error
                _log.error(
                    'гейт auto-mode скиллов завершился сбоем',
                    extra={
                        'user_id': job.user_id,
                        'job_id': str(job.job_id),
                        'proposal_id': str(proposal.proposal_id),
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                decision = SkillAutoModeDecision(auto_mode=SkillAutoMode.ERROR.value, auto_reason='gate_failed')
            if decision.auto_mode not in {mode.value for mode in SkillAutoMode}:
                decision = SkillAutoModeDecision(
                    auto_mode=SkillAutoMode.ERROR.value,
                    auto_reason='invalid_gate_decision',
                )
            risk_score = _validated_risk(decision.risk_score)
            if decision.auto_mode == SkillAutoMode.ALLOWED.value and risk_score is None:
                decision = SkillAutoModeDecision(
                    auto_mode=SkillAutoMode.ERROR.value,
                    auto_reason='invalid_risk_score',
                )
            auto_mode = decision.auto_mode
            auto_reason = decision.auto_reason or auto_mode
        try:
            recorded = await self._proposals_repo.record_auto_decision(
                user_id=job.user_id,
                proposal_id=proposal.proposal_id,
                auto_mode=auto_mode,
                auto_reason=auto_reason,
                risk_score=risk_score,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - запись решения не должна ронять уведомление
            _log.error(
                'не удалось записать решение auto-mode по предложению скилла',
                extra={
                    'user_id': job.user_id,
                    'proposal_id': str(proposal.proposal_id),
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            recorded = None
        if recorded is None:
            _log.warning(
                'предложение скилла изменилось до записи auto-mode',
                extra={'user_id': job.user_id, 'proposal_id': str(proposal.proposal_id)},
            )
            return
        if auto_mode == SkillAutoMode.ALLOWED.value and self._proposal_service is not None:
            try:
                await self._proposal_service.apply_auto(job.user_id, proposal.proposal_id)
            except Exception as exc:  # noqa: BLE001 - сбой применения никогда не auto
                _log.warning(
                    'auto-mode не смог применить предложение скилла',
                    extra={
                        'user_id': job.user_id,
                        'proposal_id': str(proposal.proposal_id),
                        'error_type': type(exc).__name__,
                    },
                )
                await self._mark_auto_error(job, proposal.proposal_id, 'apply_failed')
                current_row = await self._proposals_repo.get_proposal(
                    user_id=job.user_id,
                    proposal_id=proposal.proposal_id,
                )
                if current_row is not None and current_row.status == 'pending':
                    await self._notify_proposal(job, proposal.proposal_id, NotificationKind.SKILL_PROPOSAL_READY)
                return
            _log.info(
                'предложение скилла применено автоматически',
                extra={
                    'user_id': job.user_id,
                    'job_id': str(job.job_id),
                    'proposal_id': str(proposal.proposal_id),
                    'auto_mode': auto_mode,
                },
            )
            await self._notify_proposal(job, proposal.proposal_id, NotificationKind.SKILL_AUTO_APPLIED)
            return
        await self._notify_proposal(job, proposal.proposal_id, NotificationKind.SKILL_PROPOSAL_READY)

    async def _mark_auto_error(self, job: SkillCurationJob, proposal_id: UUID, reason: str) -> None:
        """Зафиксировать error auto-mode, чтобы сбой применения никогда не выглядел разрешённым."""
        try:
            await self._proposals_repo.record_auto_decision(
                user_id=job.user_id,
                proposal_id=proposal_id,
                auto_mode=SkillAutoMode.ERROR.value,
                auto_reason=reason,
                risk_score=None,
                now=self._now(),
            )
        except Exception as exc:  # noqa: BLE001 - запись ошибки не должна маскировать исход
            _log.error(
                'не удалось записать ошибку auto-mode предложения скилла',
                extra={
                    'user_id': job.user_id,
                    'proposal_id': str(proposal_id),
                    'error_type': type(exc).__name__,
                },
            )

    async def _build_automode_request(
        self,
        job: SkillCurationJob,
        proposal: PreparedSkillProposal,
        settings: UserSkillSettings,
    ) -> SkillAutoModeRequest:
        """Собрать детерминированные факты для гейта auto-mode."""
        base_matches = True
        if proposal.kind == 'update' and proposal.target_skill_id is not None:
            try:
                current = await self._skills.get_skill(job.user_id, proposal.target_skill_id)
                base_matches = current.revision == proposal.base_revision
            except Exception as exc:  # noqa: BLE001 - отсутствие базы = не совпадает
                _log.warning(
                    'auto-mode: не удалось проверить базовую ревизию скилла',
                    extra={
                        'user_id': job.user_id,
                        'proposal_id': str(proposal.proposal_id),
                        'error_type': type(exc).__name__,
                    },
                )
                base_matches = False
        try:
            applied_for_job = await self._proposals_repo.count_auto_applied_for_job(
                user_id=job.user_id,
                job_id=job.job_id,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed: считаем лимит исчерпанным
            _log.warning(
                'auto-mode: не удалось посчитать применённые предложения задачи',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
            )
            applied_for_job = self._policy.skill_curator_policy.automode_max_applied_per_job
        return SkillAutoModeRequest(
            job_id=job.job_id,
            user_id=job.user_id,
            proposal_id=proposal.proposal_id,
            kind=proposal.kind,
            target_skill_id=proposal.target_skill_id,
            proposal_text=_proposal_text(proposal),
            settings=settings,
            source_count=len(proposal.source_conversation_ids),
            max_sources=self._policy.skill_curator_policy.max_sources,
            base_matches=base_matches,
            scanner_allowed=True,
            tools_changed=False,
            applied_for_job=applied_for_job,
            max_applied_per_job=self._policy.skill_curator_policy.automode_max_applied_per_job,
        )

    async def _notify_proposal(
        self,
        job: SkillCurationJob,
        proposal_id: UUID,
        kind: NotificationKind,
    ) -> None:
        """Опубликовать уведомление о предложении после commit; сбой не откатывает данные."""
        if self._notifications is None:
            return
        try:
            if await self._is_deleted(job.user_id):
                _log.warning(
                    'уведомление о предложении скилла не создано: аккаунт удалён',
                    extra={'user_id': job.user_id, 'proposal_id': str(proposal_id)},
                )
                return
            await self._notifications.publish(
                user_id=job.user_id,
                kind=kind,
                artifact_id=str(proposal_id),
            )
        except Exception as exc:  # noqa: BLE001 - фиксация уже состоялась
            _log.error(
                'уведомление о предложении скилла не создано',
                extra={
                    'user_id': job.user_id,
                    'proposal_id': str(proposal_id),
                    'kind': kind.value,
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )

    async def _curate_with_lease(
        self,
        job: SkillCurationJob,
        attempt: int,
        request: SkillCuratorRequest,
    ) -> SkillCuratorAgentDecision | None:
        """Вызвать агента, продлевая lease; `None` — владение попыткой потеряно."""
        if self._agent is None:
            raise SkillCuratorAgentError('agent_unavailable')
        agent_task = asyncio.create_task(self._agent.curate(request))
        lost = asyncio.Event()
        renew_task = asyncio.create_task(self._renew_loop(job, attempt, lost, agent_task))
        timeout = self._agent_timeout_seconds or self.lease_seconds
        try:
            return await asyncio.wait_for(agent_task, timeout=timeout)
        except asyncio.CancelledError:  # observability noqa L3: потеря lease/внешняя отмена
            if lost.is_set():
                return None
            raise
        except TimeoutError as exc:  # observability noqa L3: таймаут -> code job
            raise SkillCuratorAgentError('timeout') from exc
        finally:
            lost.set()
            renew_task.cancel()
            with suppress(asyncio.CancelledError):  # observability noqa L3: renew отменён
                await renew_task
            if not agent_task.done():
                agent_task.cancel()
            with suppress(Exception, asyncio.CancelledError):  # observability noqa L3: исход обработан
                await agent_task

    async def _renew_loop(
        self,
        job: SkillCurationJob,
        attempt: int,
        lost: asyncio.Event,
        agent_task: asyncio.Task[SkillCuratorAgentDecision],
    ) -> None:
        """Периодически продлевать lease и отменять вызов при потере владения."""
        interval = max(0.01, self.lease_seconds / 3.0)
        while not lost.is_set():
            await asyncio.sleep(interval)
            if lost.is_set():
                return
            try:
                renewed = await self._repository.renew_lease(
                    job_id=job.job_id,
                    attempts=attempt,
                    now=self._now(),
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - сбой продления трактуется как потеря lease
                _log.warning(
                    'не удалось продлить lease задачи куратора скиллов',
                    extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                )
                renewed = False
            if renewed:
                continue
            lost.set()
            if not agent_task.done():
                agent_task.cancel()
            return

    async def _guard_tombstone(self, job: SkillCurationJob, attempt: int, now: datetime) -> bool:
        """Отбросить job удалённого аккаунта; вернуть `False`, если работа остановлена."""
        try:
            deleted = await self._is_deleted(job.user_id)
        except Exception as exc:  # noqa: BLE001 - проверка tombstone недоступна
            _log.error(
                'не удалось проверить tombstone аккаунта куратора скиллов',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'tombstone_unavailable', now)
            return False
        if deleted:
            await self._finish_simple(
                job,
                attempt,
                'discarded',
                'account_deleted',
                now,
                message='задача куратора скиллов отброшена: аккаунт удалён',
            )
            return False
        return True

    async def _defer_paused(self, job: SkillCurationJob, attempt: int, now: datetime) -> None:
        """Вернуть задачу в pending при паузе курации без движения watermark."""
        await self._repository.defer_job(job_id=job.job_id, attempts=attempt, error_code='paused', now=now)
        _log.info(
            'задача куратора скиллов отложена: пауза курации',
            extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
        )

    async def _finish_simple(
        self,
        job: SkillCurationJob,
        attempt: int,
        status: str,
        error_code: str | None,
        now: datetime,
        *,
        message: str = '',
    ) -> None:
        """CAS-зафиксировать терминальный статус без изменения состояния."""
        finished = await self._repository.finish_job(
            job_id=job.job_id,
            attempts=attempt,
            status=status,
            now=now,
            error_code=error_code,
        )
        extra = {'user_id': job.user_id, 'job_id': str(job.job_id), 'status': status}
        if not finished:
            _log.warning('статус задачи куратора скиллов не зафиксирован: попытка устарела', extra=extra)
            return
        if message:
            _log.info(message, extra=extra)

    async def _fail_job(
        self,
        job: SkillCurationJob,
        attempt: int,
        code: str,
        now: datetime,
    ) -> None:
        """Зафиксировать failed с безопасным кодом, не двигая watermark."""
        await self._finish_simple(job, attempt, 'failed', code, now)

    def _log_validation_failure(
        self,
        job: SkillCurationJob,
        exc: SkillCurationValidationError,
        *,
        message: str,
    ) -> None:
        """Записать отказ валидации без содержимого разговоров и полей."""
        extra: dict[str, object] = {
            'user_id': job.user_id,
            'job_id': str(job.job_id),
            'code': exc.code,
            'error_type': type(exc).__name__,
        }
        if exc.code.startswith('injection_'):
            extra.update(
                {
                    'event': 'skill_injection_blocked',
                    'rule_ids': list(exc.rule_ids),
                    'score': exc.score,
                    'verdict': exc.verdict,
                }
            )
            message = 'куратор скиллов: подозрительное содержимое отклонено'
        _log.error(message, extra=extra)

    def _log_non_completed(self, job: SkillCurationJob, result: SkillCurationCommitResult) -> None:
        """Записать ожидаемый исход без фиксации предложений."""
        extra = {
            'user_id': job.user_id,
            'job_id': str(job.job_id),
            'outcome': result.kind.value,
            'error_code': result.error_code,
        }
        if result.kind is SkillCurationCommitKind.PAUSED:
            _log.info('задача куратора скиллов отложена до снятия паузы', extra=extra)
        elif result.kind is SkillCurationCommitKind.JOB_LOST:
            _log.warning('задача куратора скиллов потеряла владение попыткой', extra=extra)
        else:
            _log.warning('задача куратора скиллов завершена без фиксации предложений', extra=extra)

    async def _cleanup_failed_commit(
        self,
        job: SkillCurationJob,
        written_final: Sequence[str],
        staging_prefix: str,
    ) -> None:
        """Удалить staging и уже записанные финальные объекты после сбоя."""
        await self._delete_keys_best_effort(written_final, user_id=job.user_id, job_id=job.job_id)
        await self._cleanup_prefix_best_effort(staging_prefix, user_id=job.user_id, job_id=job.job_id)

    async def _delete_duplicate_objects(
        self,
        job: SkillCurationJob,
        prepared: Sequence[PreparedSkillProposal],
        inserted: set[UUID],
    ) -> None:
        """Удалить S3-объекты предложений, не вставленных из-за dedupe-конфликта."""
        keys = [item.object_key for item in prepared if item.proposal_id not in inserted]
        if keys:
            await self._delete_keys_best_effort(keys, user_id=job.user_id, job_id=job.job_id)

    async def _delete_keys_best_effort(
        self,
        keys: Sequence[str],
        *,
        user_id: str,
        job_id: UUID,
    ) -> None:
        """Идемпотентно удалить перечисленные ключи S3, логируя сбой."""
        for key in keys:
            try:
                await self._content.delete(key)
            except Exception as exc:  # noqa: BLE001 - компенсация best-effort
                _log.warning(
                    'не удалось удалить объект предложения скилла',
                    extra={
                        'user_id': user_id,
                        'job_id': str(job_id),
                        'error_type': type(exc).__name__,
                    },
                )

    async def _cleanup_prefix_best_effort(self, prefix: str, *, user_id: str, job_id: UUID) -> None:
        """Удалить staging-префикс задачи best-effort."""
        try:
            await self._content.delete_prefix(prefix)
        except Exception as exc:  # noqa: BLE001 - очистка staging не должна ронять job
            _log.warning(
                'не удалось очистить staging куратора скиллов',
                extra={'user_id': user_id, 'job_id': str(job_id), 'error_type': type(exc).__name__},
            )

    async def _is_deleted(self, user_id: str) -> bool:
        """Проверить durable tombstone удалённого аккаунта, если порт подключён."""
        if self._tombstones is None:
            return False
        return await self._tombstones.is_user_deleted(user_id=user_id)

    def _now(self) -> datetime:
        """Текущее время с UTC fallback."""
        return _normalize_now(self._clock())


def _validated_risk(value: float | None) -> float | None:
    """Пропустить только конечный риск в диапазоне [0, 1]."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        return None
    return numeric
