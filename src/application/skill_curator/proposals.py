"""Durable-предложения пользовательских скиллов: approve, reject, edit, rollback.

Содержимое предложения (поля формы, rationale, источники) хранится в S3 JSON;
PostgreSQL хранит только control plane и защищает переходы CAS. Применение и
откат идут через `UserSkillsService`, поэтому серверная сборка `SKILL.md`,
CAS по ревизии и проверка сканером остаются единственным путём изменения
пользовательского скилла.
"""

from __future__ import annotations

import difflib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from src.application.errors import (
    InvalidCommandError,
    NotFoundError,
    SourceUnavailableError,
    VersionConflictError,
)
from src.application.memory_workspace.policy import require_memory_user
from src.application.skill_curator.dto import (
    SkillFieldDiff,
    SkillProposalDetailView,
    SkillProposalDiffView,
    SkillProposalPayload,
    SkillProposalView,
)
from src.application.skill_curator.validation import (
    SkillCurationValidationError,
    dedupe_key_for,
    deserialize_proposal_payload,
    diff_skill_fields,
    sanitize_rationale,
    serialize_proposal_payload,
    validate_proposal_fields,
)
from src.application.user_skills.render import render_skill_markdown, slugify_user_skill_name
from src.application.user_skills.service import user_skill_object_key
from src.domain.skill_proposal import (
    SKILL_PROPOSAL_SCHEMA_VERSION,
    SkillAppliedMode,
    SkillProposalKind,
    SkillProposalStatus,
)
from src.domain.user_storage import skill_history_object_key

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.skill_curator.dto import SkillProposal
    from src.application.skill_curator.ports import SkillContentPort, SkillProposalRepositoryPort
    from src.application.user_skills.dto import UserSkillFields, UserSkillView
    from src.application.user_skills.service import UserSkillsService

__all__ = ['SkillProposalService']

_log = logging.getLogger(__name__)

_VALID_STATUSES = frozenset(status.value for status in SkillProposalStatus)


def _parse_proposal_id(value: str | UUID) -> UUID:
    """Привести идентификатор предложения к UUID; мусор неотличим от отсутствия."""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except TypeError, ValueError:
        raise NotFoundError('Предложение скилла не найдено.') from None


def _normalize_now(value: datetime) -> datetime:
    """Привести время к UTC, если часы вернули naive-значение."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class SkillProposalService:
    """Прикладные операции над durable-предложениями скиллов."""

    def __init__(
        self,
        *,
        repository: SkillProposalRepositoryPort,
        content: SkillContentPort,
        skills: UserSkillsService,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис на портах без импорта инфраструктуры."""
        self._repository = repository
        self._content = content
        self._skills = skills
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def list_proposals(
        self,
        user_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[SkillProposalView]:
        """Вернуть предложения владельца от новых к старым."""
        actor = require_memory_user(user_id)
        if status is not None and status not in _VALID_STATUSES:
            raise InvalidCommandError('Неизвестный статус предложения.')
        rows = await self._repository.list_proposals(user_id=actor, status=status, limit=max(1, min(limit, 200)))
        return [_view(row) for row in rows]

    async def get_proposal(self, user_id: str, proposal_id: str | UUID) -> SkillProposalDetailView:
        """Вернуть предложение владельца с полями из S3; чужое — NotFound."""
        actor = require_memory_user(user_id)
        proposal = await self._require_proposal(actor, _parse_proposal_id(proposal_id))
        payload, missing = await self._read_payload_for_view(proposal)
        return self._detail(proposal, payload, missing)

    async def diff(self, user_id: str, proposal_id: str | UUID) -> SkillProposalDiffView:
        """Построить серверный field-level и unified diff предложения."""
        actor = require_memory_user(user_id)
        proposal = await self._require_proposal(actor, _parse_proposal_id(proposal_id))
        payload, missing = await self._read_payload_for_view(proposal)
        if payload is None:
            return SkillProposalDiffView(
                proposal_id=str(proposal.proposal_id),
                kind=proposal.kind,
                target_skill_id=proposal.target_skill_id,
                preview_skill_id=proposal.target_skill_id or '',
                content_missing=missing,
                field_changes=(),
                before_markdown='',
                after_markdown='',
                unified_diff='',
            )
        preview_slug = proposal.target_skill_id or slugify_user_skill_name(
            payload.proposed_fields.name,
            fallback_seed=str(proposal.proposal_id),
        )
        base_fields = payload.base_fields if proposal.kind == SkillProposalKind.UPDATE.value else None
        before = ''
        if base_fields is not None:
            try:
                before = render_skill_markdown(base_fields, preview_slug)
            except InvalidCommandError:  # observability noqa L2: битый base показывает пустой diff
                before = ''
        try:
            after = render_skill_markdown(payload.proposed_fields, preview_slug)
        except InvalidCommandError:  # observability noqa L2: битое предложение показывает пустой diff
            after = ''
        unified = '\n'.join(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile=f'base/{preview_slug}/SKILL.md',
                tofile=f'proposed/{preview_slug}/SKILL.md',
                lineterm='',
            )
        )
        changes = tuple(
            SkillFieldDiff(field=name, before=before_value, after=after_value)
            for name, before_value, after_value in diff_skill_fields(base_fields, payload.proposed_fields)
        )
        return SkillProposalDiffView(
            proposal_id=str(proposal.proposal_id),
            kind=proposal.kind,
            target_skill_id=proposal.target_skill_id,
            preview_skill_id=preview_slug,
            content_missing=False,
            field_changes=changes,
            before_markdown=before,
            after_markdown=after,
            unified_diff=unified,
        )

    async def approve(self, user_id: str, proposal_id: str | UUID) -> SkillProposalDetailView:
        """Применить pending-предложение вручную от имени владельца."""
        actor = require_memory_user(user_id)
        return await self._apply(actor, _parse_proposal_id(proposal_id), applied_mode=SkillAppliedMode.MANUAL.value)

    async def apply_auto(self, user_id: str, proposal_id: str | UUID) -> SkillProposalDetailView:
        """Применить pending-предложение в режиме auto-mode (те же проверки)."""
        actor = require_memory_user(user_id)
        return await self._apply(actor, _parse_proposal_id(proposal_id), applied_mode=SkillAppliedMode.AUTO.value)

    async def reject(self, user_id: str, proposal_id: str | UUID) -> SkillProposalView:
        """Отклонить pending-предложение без изменения скиллов."""
        actor = require_memory_user(user_id)
        pid = _parse_proposal_id(proposal_id)
        proposal = await self._require_proposal(actor, pid)
        if proposal.status != SkillProposalStatus.PENDING.value:
            raise VersionConflictError('Предложение уже обработано.')
        now = self._now()
        updated = await self._repository.reject_proposal(user_id=actor, proposal_id=pid, now=now)
        if updated is None:
            raise VersionConflictError('Предложение уже обработано.')
        _log.info(
            'предложение скилла отклонено',
            extra={'user_id': actor, 'proposal_id': str(pid), 'kind': proposal.kind},
        )
        return _view(updated)

    async def edit(
        self,
        user_id: str,
        proposal_id: str | UUID,
        fields: UserSkillFields,
        *,
        rationale: str | None = None,
    ) -> SkillProposalDetailView:
        """Изменить поля pending-предложения и переписать его JSON в S3."""
        actor = require_memory_user(user_id)
        pid = _parse_proposal_id(proposal_id)
        proposal = await self._require_proposal(actor, pid)
        if proposal.status != SkillProposalStatus.PENDING.value:
            raise VersionConflictError('Редактировать можно только ожидающее предложение.')
        payload = await self._load_payload_strict(actor, proposal)
        preview_slug = proposal.target_skill_id or slugify_user_skill_name(
            fields.name,
            fallback_seed=str(pid),
        )
        try:
            normalized, _rendered = validate_proposal_fields(fields, skill_id=preview_slug)
            new_rationale = payload.rationale if rationale is None else sanitize_rationale(rationale)
        except SkillCurationValidationError as exc:
            raise self._validation_error(exc) from None
        new_payload = SkillProposalPayload(
            schema_version=SKILL_PROPOSAL_SCHEMA_VERSION,
            kind=payload.kind,
            target_skill_id=payload.target_skill_id,
            base_revision=payload.base_revision,
            base_fields=payload.base_fields,
            proposed_fields=normalized,
            rationale=new_rationale,
            source_conversation_ids=payload.source_conversation_ids,
        )
        fingerprint, dedupe_key = dedupe_key_for(
            kind=payload.kind,
            target_skill_id=payload.target_skill_id,
            fields=normalized,
            slug_hint=preview_slug,
        )
        old_raw = await self._read_object(actor, proposal.object_key)
        if old_raw is None:
            raise SourceUnavailableError('Содержимое предложения недоступно.')
        new_raw = serialize_proposal_payload(new_payload)
        try:
            await self._content.write_content(proposal.object_key, new_raw)
        except Exception as exc:
            _log.error(
                'не удалось переписать предложение скилла в хранилище',
                extra={'user_id': actor, 'proposal_id': str(pid), 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище предложений недоступно.') from exc
        try:
            updated = await self._repository.update_proposed_content(
                user_id=actor,
                proposal_id=pid,
                proposed_fingerprint=fingerprint,
                dedupe_key=dedupe_key,
                rationale_chars=len(new_rationale),
                now=self._now(),
            )
        except VersionConflictError:
            await self._restore_object_best_effort(actor, pid, proposal.object_key, old_raw)
            raise
        except Exception as exc:
            await self._restore_object_best_effort(actor, pid, proposal.object_key, old_raw)
            _log.error(
                'не удалось обновить предложение скилла после правки',
                extra={'user_id': actor, 'proposal_id': str(pid), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise SourceUnavailableError('Хранилище предложений недоступно.') from exc
        if updated is None:
            await self._restore_object_best_effort(actor, pid, proposal.object_key, old_raw)
            raise VersionConflictError('Предложение уже обработано.')
        _log.info(
            'предложение скилла изменено пользователем',
            extra={'user_id': actor, 'proposal_id': str(pid), 'kind': proposal.kind},
        )
        return self._detail(updated, new_payload, False)

    async def rollback(self, user_id: str, proposal_id: str | UUID) -> SkillProposalDetailView:
        """Откатить применённое предложение, не затирая последующие правки пользователя."""
        actor = require_memory_user(user_id)
        pid = _parse_proposal_id(proposal_id)
        proposal = await self._require_proposal(actor, pid)
        if proposal.status != SkillProposalStatus.APPLIED.value:
            raise VersionConflictError('Откатить можно только применённое предложение.')
        now = self._now()
        rolling = await self._repository.begin_rollback(user_id=actor, proposal_id=pid, now=now)
        if rolling is None:
            raise VersionConflictError('Предложение уже изменяет статус.')
        try:
            payload = await self._load_payload_strict(actor, proposal)
            if payload.kind == SkillProposalKind.CREATE.value:
                await self._rollback_create(actor, rolling, payload)
            else:
                await self._rollback_update(actor, rolling, payload)
            rolled = await self._repository.mark_rolled_back(user_id=actor, proposal_id=pid, now=self._now())
            if rolled is None:
                raise VersionConflictError('Не удалось зафиксировать откат предложения.')
            _log.info(
                'предложение скилла откатано',
                extra={'user_id': actor, 'proposal_id': str(pid), 'kind': rolled.kind},
            )
            return self._detail(rolled, payload, False)
        except VersionConflictError, NotFoundError:
            await self._revert_rollback(actor, pid, 'user_changed')
            raise VersionConflictError('Скилл изменён пользователем: откат не выполнен.') from None
        except SkillCurationValidationError, InvalidCommandError:
            await self._revert_rollback(actor, pid, 'invalid_proposal')
            raise InvalidCommandError('Содержимое предложения больше не может быть откачено.') from None
        except SourceUnavailableError:
            await self._revert_rollback(actor, pid, 'storage_unavailable')
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from None
        except Exception as exc:  # noqa: BLE001 - любой сбой откатывает статус к applied
            _log.error(
                'не удалось откатить предложение скилла',
                extra={'user_id': actor, 'proposal_id': str(pid), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._revert_rollback(actor, pid, 'rollback_failed')
            raise InvalidCommandError('Не удалось откатить предложение.') from None

    async def _apply(self, actor: str, pid: UUID, *, applied_mode: str) -> SkillProposalDetailView:
        """CAS pending→applying, применить скилл и зафиксировать applied или вернуть pending."""
        proposal = await self._require_proposal(actor, pid)
        if proposal.status != SkillProposalStatus.PENDING.value:
            raise VersionConflictError('Предложение уже обработано.')
        now = self._now()
        applying = await self._repository.begin_apply(user_id=actor, proposal_id=pid, now=now)
        if applying is None:
            raise VersionConflictError('Предложение уже обработано.')
        try:
            payload = await self._load_payload_strict(actor, proposal)
            await self._ensure_apply_preconditions(actor, applying, payload)
            normalized, _rendered = self._validate_payload_for_apply(proposal, payload)
            applied_view = await self._mutate_skill(actor, proposal, applying, normalized)
            applied = await self._repository.mark_applied(
                user_id=actor,
                proposal_id=pid,
                applied_mode=applied_mode,
                applied_skill_id=applied_view.skill_id,
                applied_revision=applied_view.revision,
                previous_revision=applying.base_revision,
                now=self._now(),
            )
            if applied is None:
                await self._compensate_apply(actor, proposal, payload, applied_view)
                raise VersionConflictError('Не удалось зафиксировать применение предложения.')
            _log.info(
                'предложение скилла применено',
                extra={
                    'user_id': actor,
                    'proposal_id': str(pid),
                    'kind': proposal.kind,
                    'applied_mode': applied_mode,
                },
            )
            return self._detail(applied, payload, False)
        except Exception as exc:
            code = self._error_code(exc)
            auto_mode = 'error' if applied_mode == SkillAppliedMode.AUTO.value else None
            auto_reason = code if auto_mode is not None else None
            try:
                await self._repository.revert_apply(
                    user_id=actor,
                    proposal_id=pid,
                    error_code=code,
                    now=self._now(),
                    auto_mode=auto_mode,
                    auto_reason=auto_reason,
                )
            except Exception as revert_exc:  # noqa: BLE001 - возврат статуса best-effort не маскирует исход
                _log.error(
                    'не удалось вернуть pending после ошибки применения предложения',
                    extra={
                        'user_id': actor,
                        'proposal_id': str(pid),
                        'error_type': type(revert_exc).__name__,
                    },
                    exc_info=True,
                )
            if isinstance(exc, (VersionConflictError, NotFoundError, SourceUnavailableError, InvalidCommandError)):
                _log.warning(
                    'применение предложения скилла отклонено',
                    extra={'user_id': actor, 'proposal_id': str(pid), 'code': code, 'error_type': type(exc).__name__},
                )
                if isinstance(exc, VersionConflictError):
                    raise VersionConflictError('Скилл или предложение изменились. Обновите данные.') from None
                if isinstance(exc, NotFoundError):
                    raise VersionConflictError('Базовый скилл не найден: применить обновление нельзя.') from None
                if isinstance(exc, InvalidCommandError):
                    raise InvalidCommandError('Предложение не прошло проверку и не применено.') from None
                raise
            _log.error(
                'не удалось применить предложение скилла',
                extra={'user_id': actor, 'proposal_id': str(pid), 'code': code, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise InvalidCommandError('Не удалось применить предложение.') from None

    async def _ensure_apply_preconditions(
        self,
        actor: str,
        proposal: SkillProposal,
        payload: SkillProposalPayload,
    ) -> None:
        """Проверить соответствие JSON предложению и базовую ревизию до записи."""
        if payload.kind != proposal.kind or payload.target_skill_id != proposal.target_skill_id:
            raise SkillCurationValidationError('invalid_payload')
        if payload.base_revision != proposal.base_revision:
            raise SkillCurationValidationError('invalid_payload')
        if proposal.kind == SkillProposalKind.CREATE.value:
            if payload.base_fields is not None or proposal.target_skill_id is not None:
                raise SkillCurationValidationError('invalid_payload')
            return
        if payload.base_fields is None or proposal.target_skill_id is None or proposal.base_revision is None:
            raise SkillCurationValidationError('invalid_payload')
        current = await self._skills.get_skill(actor, proposal.target_skill_id)
        if current.revision != proposal.base_revision:
            raise VersionConflictError('Базовая ревизия скилла изменилась.')

    def _validate_payload_for_apply(
        self,
        proposal: SkillProposal,
        payload: SkillProposalPayload,
    ) -> tuple[UserSkillFields, str]:
        """Перепроверить поля предложения серверной сборкой и сканером."""
        if proposal.kind == SkillProposalKind.CREATE.value:
            preview_slug = slugify_user_skill_name(
                payload.proposed_fields.name,
                fallback_seed=str(proposal.proposal_id),
            )
        else:
            if proposal.target_skill_id is None:
                raise InvalidCommandError('Предложение обновления без целевого скилла.')
            preview_slug = proposal.target_skill_id
        try:
            return validate_proposal_fields(payload.proposed_fields, skill_id=preview_slug)
        except SkillCurationValidationError as exc:
            raise self._validation_error(exc) from None

    async def _mutate_skill(
        self,
        actor: str,
        proposal: SkillProposal,
        applying: SkillProposal,
        normalized: UserSkillFields,
    ) -> UserSkillView:
        """Применить изменение через `UserSkillsService` и сохранить снимок истории."""
        if proposal.kind == SkillProposalKind.CREATE.value:
            view = await self._skills.save_skill(actor, fields=normalized)
            await self._snapshot_applied(actor, view.skill_id, view.revision, required=False)
            return view
        if proposal.target_skill_id is None or applying.base_revision is None:
            raise InvalidCommandError('Предложение обновления без базовой ревизии.')
        previous_raw = await self._read_object(actor, user_skill_object_key(actor, proposal.target_skill_id))
        if previous_raw is None:
            raise NotFoundError('Базовый скилл не найден.')
        await self._snapshot_history(
            actor,
            proposal.target_skill_id,
            applying.base_revision,
            previous_raw,
            required=True,
        )
        view = await self._skills.save_skill(
            actor,
            skill_id=proposal.target_skill_id,
            fields=normalized,
            expected_revision=applying.base_revision,
        )
        await self._snapshot_applied(actor, view.skill_id, view.revision, required=False)
        return view

    async def _rollback_create(
        self,
        actor: str,
        proposal: SkillProposal,
        payload: SkillProposalPayload,
    ) -> None:
        """Удалить созданный предложением скилл, если пользователь его не менял."""
        target = proposal.applied_skill_id
        if target is None or proposal.applied_revision is None:
            raise InvalidCommandError('Предложение не содержит созданного скилла.')
        current = await self._skills.get_skill(actor, target)
        if current.revision != proposal.applied_revision:
            raise VersionConflictError('Скилл изменён пользователем.')
        await self._skills.delete_skill(actor, target, expected_revision=proposal.applied_revision)
        del payload

    async def _rollback_update(
        self,
        actor: str,
        proposal: SkillProposal,
        payload: SkillProposalPayload,
    ) -> None:
        """Вернуть поля базовой ревизии новой ревизией, если скилл не менялся."""
        target = proposal.target_skill_id
        if target is None or proposal.applied_revision is None or payload.base_fields is None:
            raise InvalidCommandError('Предложение не содержит базовых полей для отката.')
        current = await self._skills.get_skill(actor, target)
        if current.revision != proposal.applied_revision:
            raise VersionConflictError('Скилл изменён пользователем.')
        await self._snapshot_applied(actor, target, proposal.applied_revision, required=False)
        view = await self._skills.save_skill(
            actor,
            skill_id=target,
            fields=payload.base_fields,
            expected_revision=proposal.applied_revision,
        )
        await self._snapshot_applied(actor, view.skill_id, view.revision, required=False)

    async def _compensate_apply(
        self,
        actor: str,
        proposal: SkillProposal,
        payload: SkillProposalPayload,
        applied_view: UserSkillView,
    ) -> None:
        """Вернуть скилл к состоянию до применения, если БД не зафиксировала applied."""
        try:
            if proposal.kind == SkillProposalKind.CREATE.value:
                await self._skills.delete_skill(
                    actor,
                    applied_view.skill_id,
                    expected_revision=applied_view.revision,
                )
                await self._delete_history_snapshot_best_effort(
                    actor,
                    applied_view.skill_id,
                    applied_view.revision,
                )
            elif proposal.target_skill_id is not None and payload.base_fields is not None:
                await self._skills.save_skill(
                    actor,
                    skill_id=proposal.target_skill_id,
                    fields=payload.base_fields,
                    expected_revision=applied_view.revision,
                )
        except Exception as exc:  # noqa: BLE001 - компенсация best-effort, ошибка логируется
            _log.error(
                'не удалось компенсировать применение предложения скилла',
                extra={
                    'user_id': actor,
                    'proposal_id': str(proposal.proposal_id),
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )

    async def _delete_history_snapshot_best_effort(self, actor: str, skill_id: str, revision: str) -> None:
        """Удалить снимок отменённого create, чтобы компенсация не оставляла сироту."""
        try:
            await self._content.delete(skill_history_object_key(actor, skill_id, revision))
        except Exception as exc:  # noqa: BLE001 - компенсация best-effort, ошибка логируется
            _log.warning(
                'не удалось удалить снимок отменённого скилла',
                extra={'user_id': actor, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )

    async def _snapshot_applied(self, actor: str, skill_id: str, revision: str, *, required: bool) -> None:
        """Записать immutable-снимок применённой ревизии `SKILL.md`."""
        raw = await self._read_object(actor, user_skill_object_key(actor, skill_id))
        if raw is None:
            if required:
                raise NotFoundError('Скилл не найден для снимка истории.')
            return
        await self._snapshot_history(actor, skill_id, revision, raw, required=required)

    async def _snapshot_history(
        self,
        actor: str,
        skill_id: str,
        revision: str,
        raw: str,
        *,
        required: bool,
    ) -> None:
        """Записать снимок ревизии в `skills_history/<slug>/<revision>/SKILL.md`."""
        key = skill_history_object_key(actor, skill_id, revision)
        try:
            await self._content.write_content(key, raw)
        except Exception as exc:
            if required:
                _log.error(
                    'не удалось сохранить снимок истории скилла',
                    extra={'user_id': actor, 'skill_id': skill_id, 'error_type': type(exc).__name__},
                )
                raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc
            _log.warning(
                'снимок истории скилла не сохранён',
                extra={'user_id': actor, 'skill_id': skill_id, 'error_type': type(exc).__name__},
            )

    async def _load_payload_strict(self, actor: str, proposal: SkillProposal) -> SkillProposalPayload:
        """Прочитать JSON предложения; отсутствие — ошибка, а не пустое значение."""
        raw = await self._read_object(actor, proposal.object_key)
        if raw is None:
            raise SourceUnavailableError('Содержимое предложения недоступно.')
        try:
            return deserialize_proposal_payload(raw)
        except SkillCurationValidationError:
            raise InvalidCommandError('Содержимое предложения повреждено.') from None

    async def _read_payload_for_view(
        self,
        proposal: SkillProposal,
    ) -> tuple[SkillProposalPayload | None, bool]:
        """Прочитать payload для просмотра; битый объект помечается missing без исключения."""
        raw = await self._read_object(proposal.user_id, proposal.object_key)
        if raw is None:
            return None, True
        try:
            return deserialize_proposal_payload(raw), False
        except SkillCurationValidationError:
            _log.warning(
                'содержимое предложения скилла повреждено',
                extra={'user_id': proposal.user_id, 'proposal_id': str(proposal.proposal_id)},
            )
            return None, True

    async def _read_object(self, actor: str, key: str) -> str | None:
        """Прочитать S3-объект; транспортная ошибка типизируется без содержимого."""
        try:
            return await self._content.read_content(key)
        except Exception as exc:
            _log.error(
                'не удалось прочитать объект предложения скилла',
                extra={'user_id': actor, 'error_type': type(exc).__name__},
            )
            raise SourceUnavailableError('Хранилище скиллов недоступно.') from exc

    async def _restore_object_best_effort(self, actor: str, pid: UUID, key: str, raw: str) -> None:
        """Вернуть прежний JSON предложения после конфликта обновления."""
        try:
            await self._content.write_content(key, raw)
        except Exception as exc:  # noqa: BLE001 - компенсация best-effort, ошибка логируется
            _log.error(
                'не удалось восстановить JSON предложения скилла',
                extra={'user_id': actor, 'proposal_id': str(pid), 'error_type': type(exc).__name__},
            )

    async def _revert_rollback(self, actor: str, pid: UUID, code: str) -> None:
        """Вернуть статус `rolling_back -> applied` при неудачном откате."""
        try:
            await self._repository.revert_rollback(
                user_id=actor,
                proposal_id=pid,
                error_code=code,
                now=self._now(),
            )
        except Exception as exc:  # noqa: BLE001 - сбой возврата статуса логируется
            _log.error(
                'не удалось вернуть статус предложения после ошибки отката',
                extra={'user_id': actor, 'proposal_id': str(pid), 'error_type': type(exc).__name__},
                exc_info=True,
            )

    async def _require_proposal(self, actor: str, pid: UUID) -> SkillProposal:
        """Вернуть предложение владельца или NotFound."""
        proposal = await self._repository.get_proposal(user_id=actor, proposal_id=pid)
        if proposal is None:
            raise NotFoundError('Предложение скилла не найдено.')
        return proposal

    def _detail(
        self,
        proposal: SkillProposal,
        payload: SkillProposalPayload | None,
        missing: bool,
    ) -> SkillProposalDetailView:
        """Собрать детальное представление из строки БД и payload S3."""
        return SkillProposalDetailView(
            proposal=_view(proposal),
            content_missing=missing,
            base_fields=payload.base_fields if payload is not None else None,
            proposed_fields=payload.proposed_fields if payload is not None else None,
            rationale=payload.rationale if payload is not None else None,
            source_conversation_ids=payload.source_conversation_ids if payload is not None else (),
            base_revision=proposal.base_revision,
            proposed_fingerprint=proposal.proposed_fingerprint,
        )

    def _validation_error(self, exc: SkillCurationValidationError) -> Exception:
        """Перевести ошибку валидации в безопасное прикладное исключение."""
        if exc.code.startswith('injection_') or exc.code == 'secret_detected':
            return InvalidCommandError('Предложение отклонено проверкой безопасности.')
        return InvalidCommandError('Предложение не прошло проверку полей.')

    @staticmethod
    def _error_code(exc: Exception) -> str:  # noqa: PLR0911 - явная карта безопасных кодов
        """Вернуть безопасный машинный код причины отказа применения."""
        if isinstance(exc, SourceUnavailableError):
            return 'storage_unavailable'
        if isinstance(exc, VersionConflictError):
            return 'base_conflict'
        if isinstance(exc, NotFoundError):
            return 'base_missing'
        if isinstance(exc, SkillCurationValidationError):
            return exc.code if exc.code.startswith(('injection_', 'secret_')) else 'invalid_proposal'
        if isinstance(exc, InvalidCommandError):
            text = str(exc)
            if 'системн' in text:
                return 'reserved_name'
            if 'лимит' in text:
                return 'skill_limit'
            if 'секрет' in text:
                return 'secret_detected'
            return 'invalid_proposal'
        return 'apply_failed'

    def _now(self) -> datetime:
        """Текущее время с UTC fallback."""
        return _normalize_now(self._clock())


def _view(row: SkillProposal) -> SkillProposalView:
    """Спроецировать durable-предложение в безопасное представление."""
    return SkillProposalView(
        proposal_id=str(row.proposal_id),
        kind=row.kind,
        target_skill_id=row.target_skill_id,
        status=row.status,
        auto_mode=row.auto_mode,
        auto_reason=row.auto_reason,
        risk_score=row.risk_score,
        applied_mode=row.applied_mode,
        applied_skill_id=row.applied_skill_id,
        applied_revision=row.applied_revision,
        previous_revision=row.previous_revision,
        rationale_chars=row.rationale_chars,
        source_count=len(row.source_conversation_ids),
        last_error_code=row.last_error_code,
        created_at=row.created_at,
        updated_at=row.updated_at,
        decided_at=row.decided_at,
        applied_at=row.applied_at,
        rolled_back_at=row.rolled_back_at,
    )
