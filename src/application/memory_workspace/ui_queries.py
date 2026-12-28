"""Прикладной UI-фасад файловой памяти и пользовательских скиллов.

UI не читает репозитории и S3 напрямую: фасад собирает обзор, снимок файла,
историю ревизий с diff, inbox-предложения, скиллы и управление паузами в
безопасные DTO без содержимого чужих ресурсов. Все проверки владельца
выполняются сервисами по `user_id` из подтверждённой сессии.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError, SourceUnavailableError
from src.application.memory_workspace.policy import require_memory_user
from src.application.skill_curator.dto import (
    SkillCurationRequestOutcome,
    SkillCurationRequestResult,
    SkillProposalDetailView,
    SkillProposalDiffView,
    SkillProposalView,
    UserSkillSettings,
)
from src.application.triggers.dto import (
    CreateTriggerCommand,
    ListTriggersCommand,
    ToggleTriggerCommand,
    TriggerView,
    UpdateTriggerCommand,
)
from src.domain.memory_workspace import MemoryPathError, is_core_memory_path, normalize_memory_path

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.memory_workspace.dto import (
        MemoryForgetResult,
        MemoryInboxItem,
        MemoryRevisionInfo,
        MemorySnapshot,
    )
    from src.application.memory_workspace.inbox import MemoryInboxService
    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.service import MemoryWorkspaceService
    from src.application.skill_curator.curation import SkillCurationService
    from src.application.skill_curator.ports import SkillCuratorStorePort
    from src.application.skill_curator.proposals import SkillProposalService
    from src.application.skill_curator.settings import UserSkillSettingsService
    from src.application.triggers.use_cases import UserTriggerService
    from src.application.user_skills.dto import UserSkillFields, UserSkillView
    from src.application.user_skills.service import UserSkillsService

__all__ = [
    'MemoryControlsView',
    'MemoryDiffChange',
    'MemoryFileMeta',
    'MemoryFileSnapshot',
    'MemoryInboxView',
    'MemoryOverview',
    'MemoryRevisionDiff',
    'MemoryRevisionSummary',
    'MemoryUiFacade',
    'SkillCurationStatusView',
    'SkillCuratorOverview',
]


@dataclass(frozen=True, slots=True)
class MemoryFileMeta:
    """Метаданные файла активной ревизии без содержимого."""

    path: str
    size_bytes: int
    is_core: bool = False


@dataclass(frozen=True, slots=True)
class MemoryOverview:
    """Сводка файловой памяти владельца для вкладок и панели управления."""

    enabled: bool
    curator_enabled: bool
    user_skills_enabled: bool
    active_revision: int | None
    read_paused: bool
    update_paused: bool
    files: tuple[MemoryFileMeta, ...]
    inbox_count: int
    last_curated_at: datetime | None
    max_file_bytes: int
    core_max_chars: int
    history_limit: int
    history_retention_days: int


@dataclass(frozen=True, slots=True)
class MemoryFileSnapshot:
    """Содержимое выбранного файла памяти на конкретной ревизии."""

    path: str
    revision: int | None
    content: str
    exists: bool
    size_bytes: int


@dataclass(frozen=True, slots=True)
class MemoryRevisionSummary:
    """Строка истории ревизий без текстов файлов."""

    revision_id: int
    parent_revision: int | None
    author: str
    created_at: datetime
    is_active: bool
    file_count: int
    changed_paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MemoryDiffChange:
    """Изменение одного файла между ревизией и её родителем."""

    path: str
    kind: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class MemoryRevisionDiff:
    """Изменения ревизии относительно родителя для unified-показа."""

    revision_id: int
    parent_revision: int | None
    changes: tuple[MemoryDiffChange, ...]


@dataclass(frozen=True, slots=True)
class MemoryInboxView:
    """Pending-предложение чат-агента; отсутствующий текст помечен честно."""

    inbox_id: str
    text: str
    content_missing: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class MemoryControlsView:
    """Сохранённые пользовательские паузы чтения и актуализации."""

    read_paused: bool
    update_paused: bool


@dataclass(frozen=True, slots=True)
class SkillCuratorOverview:
    """Флаги и настройки куратора скиллов владельца для UI."""

    memory_enabled: bool
    user_skills_enabled: bool
    skill_curator_enabled: bool
    skill_automode_enabled: bool = False
    skill_automode_scope: str = 'patches_only'
    skill_automode_min_confidence: float = 0.85
    skill_curator_paused: bool = False
    skill_curator_schedule_days: int = 30
    last_curated_at: datetime | None = None
    triggers_available: bool = False


@dataclass(frozen=True, slots=True)
class SkillCurationStatusView:
    """Безопасный статус последней или активной задачи куратора скиллов."""

    job_id: str = ''
    status: str = ''
    trigger: str = ''
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    finished_at: datetime | None = None


class MemoryUiFacade:
    """Единая прикладная поверхность UI для файловой памяти и скиллов."""

    def __init__(  # noqa: PLR0913 - явный DI прикладных сервисов памяти и куратора скиллов
        self,
        *,
        service: MemoryWorkspaceService | None,
        inbox: MemoryInboxService | None,
        skills: UserSkillsService | None,
        policy: FileMemoryPolicy,
        skill_curator: SkillCurationService | None = None,
        skill_proposals: SkillProposalService | None = None,
        skill_settings: UserSkillSettingsService | None = None,
        triggers: UserTriggerService | None = None,
        skill_store: SkillCuratorStorePort | None = None,
    ) -> None:
        """Собрать фасад; при выключенной политике сервисы могут быть `None`."""
        self._service = service
        self._inbox = inbox
        self._skills = skills
        self._policy = policy
        self._skill_curator = skill_curator
        self._skill_proposals = skill_proposals
        self._skill_settings = skill_settings
        self._triggers = triggers
        self._skill_store = skill_store

    async def overview(self, user_id: str) -> MemoryOverview:
        """Вернуть обзор активной ревизии, inbox и флагов без текстов файлов."""
        if not self._policy.enabled:
            return self._disabled_overview()
        service = self._require_service()
        state = await service.get_state(user_id)
        files: tuple[MemoryFileMeta, ...] = ()
        if state.active_revision is not None:
            infos = await service.history(user_id, limit=max(1, self._policy.revision_history_limit))
            active = next((info for info in infos if info.revision_id == state.active_revision), None)
            if active is not None:
                ordered = sorted(active.files, key=lambda entry: (not is_core_memory_path(entry.path), entry.path))
                files = tuple(
                    MemoryFileMeta(
                        path=entry.path,
                        size_bytes=entry.size_bytes,
                        is_core=is_core_memory_path(entry.path),
                    )
                    for entry in ordered
                )
        inbox_count = await self._inbox.count_pending(user_id) if self._inbox is not None else 0
        return MemoryOverview(
            enabled=True,
            curator_enabled=self._policy.curator_active,
            user_skills_enabled=self._policy.user_skills_active,
            active_revision=state.active_revision,
            read_paused=state.read_paused,
            update_paused=state.update_paused,
            files=files,
            inbox_count=inbox_count,
            last_curated_at=state.last_curated_at,
            max_file_bytes=self._policy.max_memory_file_bytes,
            core_max_chars=self._policy.core_max_chars,
            history_limit=self._policy.revision_history_limit,
            history_retention_days=self._policy.revision_retention_days,
        )

    async def read_file(self, user_id: str, path: str, *, revision: int | None = None) -> MemoryFileSnapshot:
        """Прочитать файл памяти активной или указанной ревизии владельца.

        Raises:
            InvalidCommandError: Путь не проходит доменные правила `.md`.
            NotFoundError: Ревизии или файла нет у владельца.
            SourceUnavailableError: Хранилище содержимого недоступно.
        """
        service = self._require_enabled_service()
        normalized = self._normalize_path(path)
        snapshot = await service.get_snapshot(user_id, revision, paths=(normalized,))
        content = snapshot.files.get(normalized)
        if snapshot.revision is None or content is None:
            raise NotFoundError('Файл памяти не найден.')
        return MemoryFileSnapshot(
            path=normalized,
            revision=snapshot.revision,
            content=content,
            exists=True,
            size_bytes=len(content.encode('utf-8')),
        )

    async def save_file(
        self,
        user_id: str,
        *,
        path: str,
        content: str,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать новую ревизию с сохранённым файлом через CAS активной ревизии."""
        service = self._require_enabled_service()
        return await service.save_file(
            user_id,
            path=path,
            content=content,
            expected_revision=expected_revision,
        )

    async def delete_file(
        self,
        user_id: str,
        *,
        path: str,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать новую ревизию без удалённого файла через CAS активной ревизии."""
        service = self._require_enabled_service()
        return await service.delete_file(user_id, path=path, expected_revision=expected_revision)

    async def list_revisions(
        self,
        user_id: str,
        *,
        limit: int | None = None,
    ) -> tuple[MemoryRevisionSummary, ...]:
        """Вернуть ревизии владельца от новых к старым с путями изменений."""
        service = self._require_enabled_service()
        effective_limit = self._policy.revision_history_limit if limit is None else limit
        if effective_limit < 1:
            raise InvalidCommandError('Лимит истории должен быть положительным.')
        infos = await service.history(user_id, limit=effective_limit)
        state = await service.get_state(user_id)
        by_revision = {info.revision_id: info for info in infos}
        summaries: list[MemoryRevisionSummary] = []
        for info in infos:
            parent = by_revision.get(info.parent_revision) if info.parent_revision is not None else None
            summaries.append(
                MemoryRevisionSummary(
                    revision_id=info.revision_id,
                    parent_revision=info.parent_revision,
                    author=info.author,
                    created_at=info.created_at,
                    is_active=info.revision_id == state.active_revision,
                    file_count=len(info.files),
                    changed_paths=_changed_paths(info, parent),
                )
            )
        return tuple(summaries)

    async def revision_diff(self, user_id: str, *, revision: int) -> MemoryRevisionDiff:
        """Сравнить ревизию владельца с её родителем по текстам файлов.

        Raises:
            NotFoundError: Ревизия или её родитель недоступны владельцу.
        """
        if revision < 1:
            raise NotFoundError('Ревизия памяти не найдена.')
        service = self._require_enabled_service()
        summaries = await self.list_revisions(user_id)
        summary = next((item for item in summaries if item.revision_id == revision), None)
        if summary is None:
            raise NotFoundError('Ревизия памяти не найдена.')
        current = await service.get_snapshot(user_id, revision)
        parent_files: dict[str, str] = {}
        if summary.parent_revision is not None:
            parent = await service.get_snapshot(user_id, summary.parent_revision)
            parent_files = dict(parent.files)
        changes: list[MemoryDiffChange] = []
        for path in sorted(current.files.keys() | parent_files.keys()):
            before = parent_files.get(path)
            after = current.files.get(path)
            if before == after:
                continue
            if before is None:
                kind = 'added'
            elif after is None:
                kind = 'removed'
            else:
                kind = 'changed'
            changes.append(
                MemoryDiffChange(
                    path=path,
                    kind=kind,
                    before=before or '',
                    after=after or '',
                )
            )
        return MemoryRevisionDiff(
            revision_id=revision,
            parent_revision=summary.parent_revision,
            changes=tuple(changes),
        )

    async def restore_revision(
        self,
        user_id: str,
        *,
        revision: int,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать новую ревизию из файлов выбранной версии, сохранив историю."""
        service = self._require_enabled_service()
        return await service.restore_revision(
            user_id,
            revision=revision,
            expected_revision=expected_revision,
        )

    async def list_inbox(self, user_id: str) -> tuple[MemoryInboxView, ...]:
        """Вернуть pending-предложения владельца; текст читается из хранилища."""
        if not self._policy.enabled or self._inbox is None:
            return ()
        items = await self._inbox.list_items(user_id)
        return tuple(_inbox_view(item) for item in items)

    async def discard_inbox_item(self, user_id: str, inbox_id: str) -> None:
        """Отклонить pending-предложение владельца и удалить его объект best-effort."""
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')
        inbox = self._require_inbox()
        await inbox.discard(user_id, inbox_id)

    async def set_controls(
        self,
        user_id: str,
        *,
        read_paused: bool | None = None,
        update_paused: bool | None = None,
    ) -> MemoryControlsView:
        """Сохранить паузы чтения и актуализации, вернуть фактическое состояние."""
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')
        service = self._require_enabled_service()
        state = await service.set_controls(user_id, read_paused=read_paused, update_paused=update_paused)
        return MemoryControlsView(read_paused=state.read_paused, update_paused=state.update_paused)

    async def forget_all(self, user_id: str) -> MemoryForgetResult:
        """Очистить файлы, историю и inbox владельца; скиллы и входные файлы не трогаются."""
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')
        service = self._require_enabled_service()
        return await service.forget_all(user_id)

    async def list_skills(self, user_id: str) -> tuple[UserSkillView, ...]:
        """Вернуть пользовательские скиллы владельца; при выключенном слое — пусто.

        Raises:
            SourceUnavailableError: Слой включён, но сервис скиллов не собран.
        """
        if not self._policy.user_skills_active:
            return ()
        skills = self._require_skills()
        return tuple(await skills.list_skills(user_id))

    async def save_skill(
        self,
        user_id: str,
        *,
        skill_id: str | None,
        fields: UserSkillFields,
        expected_revision: str | None,
    ) -> UserSkillView:
        """Создать или обновить пользовательский скилл владельца."""
        skills = self._require_skills()
        return await skills.save_skill(
            user_id,
            skill_id=skill_id,
            fields=fields,
            expected_revision=expected_revision,
        )

    async def delete_skill(
        self,
        user_id: str,
        *,
        skill_id: str,
        expected_revision: str | None,
    ) -> None:
        """Удалить пользовательский скилл владельца с проверкой ревизии."""
        skills = self._require_skills()
        await skills.delete_skill(user_id, skill_id, expected_revision=expected_revision)

    async def skill_curator_overview(self, user_id: str) -> SkillCuratorOverview:
        """Вернуть флаги и настройки куратора скиллов без содержимого предложений."""
        if not self._policy.enabled:
            return self._disabled_skill_overview()
        active = self._policy.skill_curator_active
        settings = UserSkillSettings(user_id=user_id)
        if active and self._skill_settings is not None:
            settings = await self._skill_settings.get(user_id)
        return SkillCuratorOverview(
            memory_enabled=True,
            user_skills_enabled=self._policy.user_skills_active,
            skill_curator_enabled=active,
            skill_automode_enabled=settings.automode_enabled if active else False,
            skill_automode_scope=settings.automode_scope if active else 'patches_only',
            skill_automode_min_confidence=settings.automode_min_confidence if active else 0.85,
            skill_curator_paused=settings.curation_paused if active else False,
            skill_curator_schedule_days=self._policy.skill_curator_schedule_days,
            last_curated_at=settings.last_curated_at if active else None,
            triggers_available=active and self._triggers is not None,
        )

    async def request_skill_curation(self, user_id: str) -> SkillCurationRequestResult:
        """Поставить ручной анализ диалогов; выключенный куратор честно отвечает `disabled`."""
        if not self._policy.skill_curator_active or self._skill_curator is None:
            return SkillCurationRequestResult(outcome=SkillCurationRequestOutcome.DISABLED.value)
        return await self._skill_curator.request_manual(user_id, trigger_source='manual')

    async def skill_curation_status(self, user_id: str) -> SkillCurationStatusView:
        """Вернуть активную или последнюю задачу куратора скиллов владельца."""
        if not self._policy.skill_curator_active or self._skill_store is None:
            return SkillCurationStatusView()
        actor = require_memory_user(user_id)
        job = await self._skill_store.get_active_for_user(user_id=actor)
        if job is None:
            jobs = await self._skill_store.list_jobs(user_id=actor, limit=1)
            job = jobs[0] if jobs else None
        if job is None:
            return SkillCurationStatusView()
        return SkillCurationStatusView(
            job_id=str(job.job_id),
            status=job.status,
            trigger=job.trigger,
            error_code=job.error_code,
            created_at=job.created_at,
            updated_at=job.updated_at,
            finished_at=job.finished_at,
        )

    async def list_skill_proposals(
        self,
        user_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> tuple[SkillProposalView, ...]:
        """Вернуть предложения куратора владельца; выключенный слой — пусто."""
        if not self._policy.skill_curator_active:
            return ()
        proposals = self._require_skill_proposals()
        normalized = status.strip() if isinstance(status, str) else None
        rows = await proposals.list_proposals(user_id, status=normalized or None, limit=limit)
        return tuple(rows)

    async def get_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Вернуть предложение владельца с полями формы; чужое — `NotFoundError`."""
        return await self._require_skill_proposals().get_proposal(user_id, proposal_id)

    async def skill_proposal_diff(self, user_id: str, proposal_id: str) -> SkillProposalDiffView:
        """Вернуть серверный field-level и unified diff предложения владельца."""
        return await self._require_skill_proposals().diff(user_id, proposal_id)

    async def approve_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Применить ожидающее предложение владельца вручную."""
        return await self._require_skill_proposals().approve(user_id, proposal_id)

    async def reject_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalView:
        """Отклонить ожидающее предложение владельца без изменения скиллов."""
        return await self._require_skill_proposals().reject(user_id, proposal_id)

    async def edit_skill_proposal(
        self,
        user_id: str,
        proposal_id: str,
        fields: UserSkillFields,
        *,
        rationale: str | None = None,
    ) -> SkillProposalDetailView:
        """Изменить только поля формы ожидающего предложения владельца."""
        return await self._require_skill_proposals().edit(user_id, proposal_id, fields, rationale=rationale)

    async def rollback_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Откатить применённое предложение владельца без затирания его правок."""
        return await self._require_skill_proposals().rollback(user_id, proposal_id)

    async def get_skill_settings(self, user_id: str) -> UserSkillSettings:
        """Вернуть настройки auto-mode и паузы владельца."""
        if not self._policy.skill_curator_active:
            return UserSkillSettings(user_id=user_id)
        return await self._require_skill_settings().get(user_id)

    async def update_skill_settings(
        self,
        user_id: str,
        *,
        automode_enabled: bool | None = None,
        automode_scope: str | None = None,
        automode_min_confidence: float | None = None,
        curation_paused: bool | None = None,
    ) -> UserSkillSettings:
        """Сохранить настройки куратора скиллов владельца; значения проверяет сервис."""
        return await self._require_skill_settings().update(
            user_id,
            automode_enabled=automode_enabled,
            automode_scope=automode_scope,
            automode_min_confidence=automode_min_confidence,
            curation_paused=curation_paused,
        )

    async def list_skill_curation_triggers(self, user_id: str) -> tuple[TriggerView, ...]:
        """Вернуть только триггеры расписания куратора скиллов владельца."""
        if not self._policy.skill_curator_active or self._triggers is None:
            return ()
        items = await self._triggers.list(ListTriggersCommand(user_id=user_id, limit=100))
        return tuple(item for item in items if item.kind == 'skill_curation')

    async def create_skill_curation_trigger(
        self,
        user_id: str,
        *,
        name: str,
        schedule_type: str,
        cron_expr: str | None = None,
        timezone: str = 'UTC',
        interval_seconds: int | None = None,
        enabled: bool = True,
    ) -> TriggerView:
        """Создать триггер `skill_curation` с проверкой расписания сервисом."""
        triggers = self._require_skill_curation_triggers()
        return await triggers.create(
            CreateTriggerCommand(
                user_id=user_id,
                name=name,
                kind='skill_curation',
                schedule_type=schedule_type,
                cron_expr=cron_expr,
                timezone=timezone,
                interval_seconds=interval_seconds,
                payload={},
                enabled=enabled,
            )
        )

    async def update_skill_curation_trigger(
        self,
        user_id: str,
        *,
        trigger_id: str,
        name: str,
        schedule_type: str,
        cron_expr: str | None = None,
        timezone: str = 'UTC',
        interval_seconds: int | None = None,
        enabled: bool = True,
    ) -> TriggerView:
        """Обновить только свой триггер `skill_curation`; чужой вид неотличим от отсутствия."""
        triggers = self._require_skill_curation_triggers()
        await self._require_skill_trigger(user_id, trigger_id)
        return await triggers.update(
            UpdateTriggerCommand(
                user_id=user_id,
                trigger_id=trigger_id,
                name=name,
                kind='skill_curation',
                schedule_type=schedule_type,
                cron_expr=cron_expr,
                timezone=timezone,
                interval_seconds=interval_seconds,
                payload={},
                enabled=enabled,
            )
        )

    async def toggle_skill_curation_trigger(
        self,
        user_id: str,
        *,
        trigger_id: str,
        enabled: bool,
    ) -> TriggerView:
        """Включить или выключить свой триггер `skill_curation`."""
        triggers = self._require_skill_curation_triggers()
        await self._require_skill_trigger(user_id, trigger_id)
        return await triggers.toggle(ToggleTriggerCommand(user_id=user_id, trigger_id=trigger_id, enabled=enabled))

    async def delete_skill_curation_trigger(self, user_id: str, *, trigger_id: str) -> bool:
        """Удалить свой триггер `skill_curation`; прочие виды триггеров недоступны UI."""
        triggers = self._require_skill_curation_triggers()
        await self._require_skill_trigger(user_id, trigger_id)
        return await triggers.delete(user_id=user_id, trigger_id=trigger_id)

    def _disabled_skill_overview(self) -> SkillCuratorOverview:
        """Выключенный обзор куратора скиллов без обращения к сервисам."""
        return SkillCuratorOverview(
            memory_enabled=False,
            user_skills_enabled=False,
            skill_curator_enabled=False,
            skill_curator_schedule_days=self._policy.skill_curator_schedule_days,
            triggers_available=False,
        )

    def _require_skill_proposals(self) -> SkillProposalService:
        """Вернуть сервис предложений или явный отказ выключенного/недоступного слоя."""
        if not self._policy.skill_curator_active:
            raise InvalidCommandError('Куратор скиллов выключен.')
        if self._skill_proposals is None:
            raise SourceUnavailableError('Куратор скиллов недоступен.')
        return self._skill_proposals

    def _require_skill_settings(self) -> UserSkillSettingsService:
        """Вернуть сервис настроек или явный отказ выключенного/недоступного слоя."""
        if not self._policy.skill_curator_active:
            raise InvalidCommandError('Куратор скиллов выключен.')
        if self._skill_settings is None:
            raise SourceUnavailableError('Настройки куратора скиллов недоступны.')
        return self._skill_settings

    def _require_skill_curation_triggers(self) -> UserTriggerService:
        """Вернуть сервис триггеров только для активного куратора скиллов."""
        if not self._policy.skill_curator_active:
            raise InvalidCommandError('Куратор скиллов выключен.')
        if self._triggers is None:
            raise SourceUnavailableError('Триггеры недоступны.')
        return self._triggers

    async def _require_skill_trigger(self, user_id: str, trigger_id: str) -> TriggerView:
        """Проверить владение и вид триггера до изменения расписания куратора."""
        triggers = self._require_skill_curation_triggers()
        target = await triggers.get(user_id=user_id, trigger_id=trigger_id)
        if target.kind != 'skill_curation':
            raise NotFoundError('Триггер не найден.', details={'trigger_id': trigger_id})
        return target

    def _disabled_overview(self) -> MemoryOverview:
        """Обзор выключенной подсистемы: без обращения к БД и S3."""
        return MemoryOverview(
            enabled=False,
            curator_enabled=False,
            user_skills_enabled=False,
            active_revision=None,
            read_paused=False,
            update_paused=False,
            files=(),
            inbox_count=0,
            last_curated_at=None,
            max_file_bytes=self._policy.max_memory_file_bytes,
            core_max_chars=self._policy.core_max_chars,
            history_limit=self._policy.revision_history_limit,
            history_retention_days=self._policy.revision_retention_days,
        )

    def _require_enabled_service(self) -> MemoryWorkspaceService:
        """Вернуть сервис только при включённой политике файловой памяти."""
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')
        return self._require_service()

    def _require_service(self) -> MemoryWorkspaceService:
        """Вернуть сервис файловой памяти или явную ошибку недоступности."""
        if self._service is None:
            raise SourceUnavailableError('Файловая память недоступна.')
        return self._service

    def _require_inbox(self) -> MemoryInboxService:
        """Вернуть сервис inbox или явную ошибку недоступности."""
        if self._inbox is None:
            raise SourceUnavailableError('Inbox памяти недоступен.')
        return self._inbox

    def _require_skills(self) -> UserSkillsService:
        """Вернуть сервис пользовательских скиллов или отказ выключенного слоя."""
        if not self._policy.user_skills_active:
            raise InvalidCommandError('Пользовательские скиллы выключены.')
        if self._skills is None:
            raise SourceUnavailableError('Хранилище скиллов недоступно.')
        return self._skills

    @staticmethod
    def _normalize_path(path: str) -> str:
        """Проверить путь файла памяти по доменным правилам до обращения к S3."""
        try:
            return normalize_memory_path(path)
        except MemoryPathError as exc:
            raise InvalidCommandError('Недопустимый путь файла памяти.') from exc


def _manifest_map(info: MemoryRevisionInfo) -> dict[str, tuple[int, str]]:
    """Сопоставить файлы ревизии с размером и sha256 для сравнения без S3."""
    return {entry.path: (entry.size_bytes, entry.sha256) for entry in info.files}


def _changed_paths(info: MemoryRevisionInfo, parent: MemoryRevisionInfo | None) -> tuple[str, ...]:
    """Вернуть пути, добавленные, удалённые или изменённые относительно родителя."""
    current = _manifest_map(info)
    if parent is None:
        return tuple(sorted(current))
    previous = _manifest_map(parent)
    return tuple(sorted(path for path in current.keys() | previous.keys() if current.get(path) != previous.get(path)))


def _inbox_view(item: MemoryInboxItem) -> MemoryInboxView:
    """Преобразовать доменную запись inbox в безопасный DTO UI."""
    return MemoryInboxView(
        inbox_id=str(item.inbox_id),
        text=item.text or '',
        content_missing=bool(item.content_missing or item.text is None),
        created_at=item.created_at,
    )
