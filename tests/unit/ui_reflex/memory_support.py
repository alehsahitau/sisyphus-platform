"""Тестовые двойники фасада памяти, куратора и скиллов для UI-тестов."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.memory_workspace.dto import MemoryForgetResult, MemorySnapshot
from src.application.memory_workspace.ui_queries import (
    MemoryControlsView,
    MemoryDiffChange,
    MemoryFileMeta,
    MemoryFileSnapshot,
    MemoryInboxView,
    MemoryOverview,
    MemoryRevisionDiff,
    MemoryRevisionSummary,
    SkillCurationStatusView,
    SkillCuratorOverview,
)
from src.application.skill_curator.dto import (
    SkillCurationRequestResult,
    SkillFieldDiff,
    SkillProposalDetailView,
    SkillProposalDiffView,
    SkillProposalView,
    UserSkillSettings,
)
from src.application.triggers.dto import TriggerView
from src.application.user_skills.dto import UserSkillFields, UserSkillView

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
USER = 'usr_memory_owner'


def make_overview(**overrides: Any) -> MemoryOverview:
    """Обзор включённой файловой памяти с двумя файлами."""
    defaults: dict[str, Any] = {
        'enabled': True,
        'curator_enabled': True,
        'user_skills_enabled': True,
        'active_revision': 2,
        'read_paused': False,
        'update_paused': False,
        'files': (
            MemoryFileMeta(path='MEMORY.md', size_bytes=12, is_core=True),
            MemoryFileMeta(path='notes/goals.md', size_bytes=7, is_core=False),
        ),
        'inbox_count': 1,
        'last_curated_at': NOW,
        'max_file_bytes': 32768,
        'core_max_chars': 4000,
        'history_limit': 20,
        'history_retention_days': 90,
    }
    defaults.update(overrides)
    return MemoryOverview(**defaults)


def make_revision(
    revision_id: int,
    parent_revision: int | None,
    *,
    author: str = 'user',
    is_active: bool = False,
    changed_paths: tuple[str, ...] = ('MEMORY.md',),
) -> MemoryRevisionSummary:
    """Строка истории ревизии для проекции и тестов."""
    return MemoryRevisionSummary(
        revision_id=revision_id,
        parent_revision=parent_revision,
        author=author,
        created_at=NOW,
        is_active=is_active,
        file_count=2,
        changed_paths=changed_paths,
    )


def make_skill(
    skill_id: str = 'weekly-review',
    *,
    revision: str = 'rev-1',
    name: str = 'Еженедельный обзор',
    description: str = 'Подводит итоги недели',
    steps: tuple[str, ...] = ('Собрать факты', 'Выделить следующий шаг'),
) -> UserSkillView:
    """Пользовательский скилл для списка и формы."""
    fields = UserSkillFields(
        name=name,
        description=description,
        when_to_use='нужен обзор недели',
        when_not_to_use='нет данных',
        steps=steps,
        boundaries='Не менять настройки',
        verification='Проверить факты',
    )
    return UserSkillView(
        skill_id=skill_id,
        revision=revision,
        fields=fields,
        description=f'{description}. Используй, когда нужен обзор недели. Не используй, когда нет данных.',
    )


def make_skill_proposal_view(  # noqa: PLR0913 - явные поля строки предложения для тестов
    proposal_id: str = 'prop-1',
    *,
    status: str = 'pending',
    kind: str = 'create',
    target_skill_id: str | None = None,
    auto_mode: str = 'disabled',
    auto_reason: str | None = None,
    risk_score: float | None = None,
    applied_mode: str | None = None,
    last_error_code: str | None = None,
    source_count: int = 1,
) -> SkillProposalView:
    """Краткое представление предложения куратора скиллов для UI-тестов."""
    return SkillProposalView(
        proposal_id=proposal_id,
        kind=kind,
        target_skill_id=target_skill_id,
        status=status,
        auto_mode=auto_mode,
        auto_reason=auto_reason,
        risk_score=risk_score,
        applied_mode=applied_mode,
        applied_skill_id='weekly-review' if status == 'applied' else None,
        applied_revision='rev-2' if status == 'applied' else None,
        previous_revision='rev-1' if status == 'applied' and kind == 'update' else None,
        rationale_chars=42,
        source_count=source_count,
        last_error_code=last_error_code,
        created_at=NOW,
        updated_at=NOW,
        decided_at=NOW if status in {'applied', 'rejected'} else None,
        applied_at=NOW if status == 'applied' else None,
        rolled_back_at=NOW if status == 'rolled_back' else None,
    )


def make_skill_fields(**overrides: Any) -> UserSkillFields:
    """Поля формы предложения скилла без технических ключей."""
    defaults: dict[str, Any] = {
        'name': 'План встречи',
        'description': 'Помогает подготовить повестку и заметки',
        'when_to_use': 'нужна повестка встречи',
        'when_not_to_use': 'нужен разбор конкретной задачи',
        'steps': ('Собери участников и цель', 'Зафиксируй решения'),
        'boundaries': 'Не придумывай факты.',
        'verification': 'Каждый пункт опирается на факт.',
    }
    defaults.update(overrides)
    return UserSkillFields(**defaults)


def make_skill_proposal_detail(
    proposal: SkillProposalView | None = None,
    *,
    fields: UserSkillFields | None = None,
    base_fields: UserSkillFields | None = None,
    rationale: str | None = 'Повторяемая процедура из разговора.',
    source_ids: tuple[str, ...] = ('run-1',),
    content_missing: bool = False,
) -> SkillProposalDetailView:
    """Детальное представление предложения с полями формы для правки."""
    view = proposal or make_skill_proposal_view()
    provided = fields if fields is not None else make_skill_fields()
    if content_missing:
        provided = None
    return SkillProposalDetailView(
        proposal=view,
        content_missing=content_missing,
        base_fields=base_fields,
        proposed_fields=provided,
        rationale=None if content_missing else rationale,
        source_conversation_ids=() if content_missing else source_ids,
        base_revision='rev-1' if view.target_skill_id else None,
        proposed_fingerprint='fingerprint-1',
    )


def make_skill_proposal_diff(
    proposal_id: str = 'prop-1',
    *,
    field_changes: tuple[SkillFieldDiff, ...] = (),
    unified_diff: str = '',
    content_missing: bool = False,
) -> SkillProposalDiffView:
    """Серверный diff предложения для UI-проекции."""
    return SkillProposalDiffView(
        proposal_id=proposal_id,
        kind='create',
        target_skill_id=None,
        preview_skill_id='meeting-plan',
        content_missing=content_missing,
        field_changes=field_changes,
        before_markdown='',
        after_markdown='',
        unified_diff=unified_diff,
    )


class FakeMemoryFacade:
    """Фасад памяти в памяти процесса: фиксирует вызовы и умеет падать."""

    def __init__(
        self,
        *,
        overview: MemoryOverview | None = None,
        files: dict[str, str] | None = None,
        revisions: list[MemoryRevisionSummary] | None = None,
        diffs: dict[int, MemoryRevisionDiff] | None = None,
        inbox: list[MemoryInboxView] | None = None,
        skills: list[UserSkillView] | None = None,
    ) -> None:
        self.overview_result: MemoryOverview = overview if overview is not None else make_overview()
        self.files: dict[str, str] = dict(
            files
            if files is not None
            else {
                'MEMORY.md': '# Память\nЦели и ограничения.',
                'notes/goals.md': 'Цели на квартал.',
            }
        )
        self.revisions: list[MemoryRevisionSummary] = list(
            revisions
            if revisions is not None
            else [
                make_revision(2, 1, is_active=True),
                make_revision(1, None),
            ]
        )
        self.diffs: dict[int, MemoryRevisionDiff] = dict(
            diffs
            if diffs is not None
            else {
                2: MemoryRevisionDiff(
                    revision_id=2,
                    parent_revision=1,
                    changes=(
                        MemoryDiffChange(
                            path='MEMORY.md',
                            kind='changed',
                            before='# Память',
                            after='# Память\nЦели и ограничения.',
                        ),
                    ),
                ),
            }
        )
        self.inbox_items: list[MemoryInboxView] = list(
            inbox
            if inbox is not None
            else [MemoryInboxView(inbox_id='inbox-1', text='Запомнить цель', content_missing=False, created_at=NOW)]
        )
        self.skills: list[UserSkillView] = list(skills if skills is not None else [make_skill()])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.failures: dict[str, Exception] = {}
        self.forget_result = MemoryForgetResult(
            memory_epoch=1,
            revisions_removed=2,
            inbox_removed=1,
            content_cleaned=True,
        )
        self._revision = int(self.overview_result.active_revision or 0)
        self.read_paused = self.overview_result.read_paused
        self.update_paused = self.overview_result.update_paused
        self.skill_overview: SkillCuratorOverview | None = None
        self.skill_settings = UserSkillSettings(user_id=USER, last_curated_at=NOW)
        self.skill_curation_status_result = SkillCurationStatusView()
        self.request_skill_curation_result = SkillCurationRequestResult(
            outcome='queued', job_id='skill-job-1', status='pending'
        )
        self.skill_proposals: list[SkillProposalView] = []
        self.skill_proposal_details: dict[str, SkillProposalDetailView] = {}
        self.skill_proposal_diffs: dict[str, SkillProposalDiffView] = {}
        self.skill_triggers: list[TriggerView] = []

    def _record(self, _method: str, **kwargs: Any) -> None:
        self.calls.append((_method, kwargs))
        failure = self.failures.get(_method)
        if failure is not None:
            raise failure

    def _snapshot(self, user_id: str) -> MemorySnapshot:
        return MemorySnapshot(
            user_id=user_id,
            revision=self._revision or None,
            files=dict(self.files),
            author='user',
            created_at=NOW,
            memory_epoch=1,
        )

    async def overview(self, user_id: str) -> MemoryOverview:
        """Вернуть обзор и учесть текущие паузы."""
        self._record('overview', user_id=user_id)
        return self.overview_result

    async def read_file(self, user_id: str, path: str, *, revision: int | None = None) -> MemoryFileSnapshot:
        """Прочитать файл из памяти процесса."""
        self._record('read_file', user_id=user_id, path=path, revision=revision)
        content = self.files.get(path)
        if content is None:
            from src.application.errors import NotFoundError  # noqa: PLC0415 - тестовый двойник

            raise NotFoundError('Файл памяти не найден.')
        return MemoryFileSnapshot(
            path=path,
            revision=self._revision or None,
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
        """Записать файл и увеличить ревизию."""
        self._record('save_file', user_id=user_id, path=path, content=content, expected_revision=expected_revision)
        self.files[path] = content
        self._revision += 1
        return self._snapshot(user_id)

    async def delete_file(
        self,
        user_id: str,
        *,
        path: str,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Удалить файл и увеличить ревизию."""
        self._record('delete_file', user_id=user_id, path=path, expected_revision=expected_revision)
        self.files.pop(path, None)
        self._revision += 1
        return self._snapshot(user_id)

    async def list_revisions(
        self,
        user_id: str,
        *,
        limit: int | None = None,
    ) -> tuple[MemoryRevisionSummary, ...]:
        """Вернуть ревизии владельца."""
        self._record('list_revisions', user_id=user_id, limit=limit)
        return tuple(self.revisions)

    async def revision_diff(self, user_id: str, *, revision: int) -> MemoryRevisionDiff:
        """Вернуть заранее заданный diff ревизии."""
        self._record('revision_diff', user_id=user_id, revision=revision)
        diff = self.diffs.get(revision)
        if diff is not None:
            return diff
        return MemoryRevisionDiff(revision_id=revision, parent_revision=None, changes=())

    async def restore_revision(
        self,
        user_id: str,
        *,
        revision: int,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Имитировать откат новой ревизией."""
        self._record('restore_revision', user_id=user_id, revision=revision, expected_revision=expected_revision)
        self._revision += 1
        return self._snapshot(user_id)

    async def list_inbox(self, user_id: str) -> tuple[MemoryInboxView, ...]:
        """Вернуть pending-предложения."""
        self._record('list_inbox', user_id=user_id)
        return tuple(self.inbox_items)

    async def discard_inbox_item(self, user_id: str, inbox_id: str) -> None:
        """Удалить предложение из списка."""
        self._record('discard_inbox_item', user_id=user_id, inbox_id=inbox_id)
        self.inbox_items = [item for item in self.inbox_items if item.inbox_id != inbox_id]

    async def set_controls(
        self,
        user_id: str,
        *,
        read_paused: bool | None = None,
        update_paused: bool | None = None,
    ) -> MemoryControlsView:
        """Сохранить паузы и вернуть фактическое состояние."""
        self._record('set_controls', user_id=user_id, read_paused=read_paused, update_paused=update_paused)
        if read_paused is not None:
            self.read_paused = read_paused
        if update_paused is not None:
            self.update_paused = update_paused
        return MemoryControlsView(read_paused=self.read_paused, update_paused=self.update_paused)

    async def forget_all(self, user_id: str) -> MemoryForgetResult:
        """Очистить память и вернуть заданный результат."""
        self._record('forget_all', user_id=user_id)
        self.files = {}
        self._revision = 0
        self.inbox_items = []
        previous = self.overview_result
        self.overview_result = MemoryOverview(
            enabled=previous.enabled,
            curator_enabled=previous.curator_enabled,
            user_skills_enabled=previous.user_skills_enabled,
            active_revision=None,
            read_paused=self.read_paused,
            update_paused=self.update_paused,
            files=(),
            inbox_count=0,
            last_curated_at=None,
            max_file_bytes=previous.max_file_bytes,
            core_max_chars=previous.core_max_chars,
            history_limit=previous.history_limit,
            history_retention_days=previous.history_retention_days,
        )
        return self.forget_result

    async def list_skills(self, user_id: str) -> tuple[UserSkillView, ...]:
        """Вернуть скиллы владельца."""
        self._record('list_skills', user_id=user_id)
        return tuple(self.skills)

    async def save_skill(
        self,
        user_id: str,
        *,
        skill_id: str | None,
        fields: UserSkillFields,
        expected_revision: str | None,
    ) -> UserSkillView:
        """Сохранить скилл и вернуть представление с новой ревизией."""
        self._record(
            'save_skill',
            user_id=user_id,
            skill_id=skill_id,
            fields=fields,
            expected_revision=expected_revision,
        )
        view = UserSkillView(
            skill_id=skill_id or 'weekly-review',
            revision='rev-2',
            fields=fields,
            description=f'{fields.description}. Используй, когда {fields.when_to_use}. Не используй, когда {fields.when_not_to_use}.',
        )
        self.skills = [item for item in self.skills if item.skill_id != view.skill_id] + [view]
        return view

    async def delete_skill(
        self,
        user_id: str,
        *,
        skill_id: str,
        expected_revision: str | None,
    ) -> None:
        """Удалить скилл из списка."""
        self._record(
            'delete_skill',
            user_id=user_id,
            skill_id=skill_id,
            expected_revision=expected_revision,
        )
        self.skills = [item for item in self.skills if item.skill_id != skill_id]

    # --- куратор скиллов -------------------------------------------------

    async def skill_curator_overview(self, user_id: str) -> SkillCuratorOverview:
        """Вернуть флаги/настройки куратора скиллов или настроенный обзор."""
        self._record('skill_curator_overview', user_id=user_id)
        if self.skill_overview is not None:
            return self.skill_overview
        enabled = bool(self.overview_result.enabled and self.overview_result.user_skills_enabled)
        if not enabled:
            return SkillCuratorOverview(
                memory_enabled=self.overview_result.enabled,
                user_skills_enabled=self.overview_result.user_skills_enabled,
                skill_curator_enabled=False,
                triggers_available=False,
            )
        settings = self.skill_settings
        return SkillCuratorOverview(
            memory_enabled=True,
            user_skills_enabled=True,
            skill_curator_enabled=True,
            skill_automode_enabled=settings.automode_enabled,
            skill_automode_scope=settings.automode_scope,
            skill_automode_min_confidence=settings.automode_min_confidence,
            skill_curator_paused=settings.curation_paused,
            skill_curator_schedule_days=30,
            last_curated_at=settings.last_curated_at or NOW,
            triggers_available=True,
        )

    async def request_skill_curation(self, user_id: str) -> SkillCurationRequestResult:
        """Запомнить ручной запуск и вернуть настроенный исход."""
        self._record('request_skill_curation', user_id=user_id)
        return self.request_skill_curation_result

    async def skill_curation_status(self, user_id: str) -> SkillCurationStatusView:
        """Вернуть настроенный статус задачи куратора скиллов."""
        self._record('skill_curation_status', user_id=user_id)
        return self.skill_curation_status_result

    async def list_skill_proposals(
        self,
        user_id: str,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> tuple[SkillProposalView, ...]:
        """Вернуть предложения с фильтром по статусу."""
        self._record('list_skill_proposals', user_id=user_id, status=status, limit=limit)
        rows = [item for item in self.skill_proposals if status is None or item.status == status]
        return tuple(rows[:limit])

    async def get_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Вернуть seeded detail предложения; чужой id неотличим от отсутствия."""
        self._record('get_skill_proposal', user_id=user_id, proposal_id=proposal_id)
        detail = self.skill_proposal_details.get(proposal_id)
        if detail is None:
            raise NotFoundError('Предложение скилла не найдено.')
        return detail

    async def skill_proposal_diff(self, user_id: str, proposal_id: str) -> SkillProposalDiffView:
        """Вернуть seeded diff предложения."""
        self._record('skill_proposal_diff', user_id=user_id, proposal_id=proposal_id)
        diff = self.skill_proposal_diffs.get(proposal_id)
        if diff is None:
            raise NotFoundError('Предложение скилла не найдено.')
        return diff

    async def approve_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Отметить предложение применённым и вернуть обновлённый detail."""
        self._record('approve_skill_proposal', user_id=user_id, proposal_id=proposal_id)
        return self._set_proposal_status(proposal_id, 'applied', applied_mode='manual')

    async def reject_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalView:
        """Отметить предложение отклонённым."""
        self._record('reject_skill_proposal', user_id=user_id, proposal_id=proposal_id)
        return self._set_proposal_status(proposal_id, 'rejected').proposal

    async def edit_skill_proposal(
        self,
        user_id: str,
        proposal_id: str,
        fields: UserSkillFields,
        *,
        rationale: str | None = None,
    ) -> SkillProposalDetailView:
        """Обновить предложенные поля формы в seeded detail."""
        self._record(
            'edit_skill_proposal', user_id=user_id, proposal_id=proposal_id, fields=fields, rationale=rationale
        )
        detail = self.skill_proposal_details.get(proposal_id)
        if detail is None:
            raise NotFoundError('Предложение скилла не найдено.')
        if detail.proposal.status != 'pending':
            raise VersionConflictError('Предложение уже обработано.')
        updated = replace(
            detail,
            proposed_fields=fields,
            rationale=detail.rationale if rationale is None else rationale,
            proposal=replace(detail.proposal, auto_mode='user_edited', auto_reason='user_edited'),
        )
        self.skill_proposal_details[proposal_id] = updated
        self._replace_proposal_row(updated.proposal)
        return updated

    async def rollback_skill_proposal(self, user_id: str, proposal_id: str) -> SkillProposalDetailView:
        """Отметить применение откаченным."""
        self._record('rollback_skill_proposal', user_id=user_id, proposal_id=proposal_id)
        return self._set_proposal_status(proposal_id, 'rolled_back', rolled_back=True)

    async def get_skill_settings(self, user_id: str) -> UserSkillSettings:
        """Вернуть текущие настройки куратора."""
        self._record('get_skill_settings', user_id=user_id)
        return self.skill_settings

    async def update_skill_settings(
        self,
        user_id: str,
        *,
        automode_enabled: bool | None = None,
        automode_scope: str | None = None,
        automode_min_confidence: float | None = None,
        curation_paused: bool | None = None,
    ) -> UserSkillSettings:
        """Применить переданные настройки и вернуть канонические значения."""
        self._record(
            'update_skill_settings',
            user_id=user_id,
            automode_enabled=automode_enabled,
            automode_scope=automode_scope,
            automode_min_confidence=automode_min_confidence,
            curation_paused=curation_paused,
        )
        if automode_scope is not None and automode_scope not in {'patches_only', 'create_and_patch'}:
            raise InvalidCommandError('Неизвестная область auto-mode.')
        self.skill_settings = replace(
            self.skill_settings,
            automode_enabled=(self.skill_settings.automode_enabled if automode_enabled is None else automode_enabled),
            automode_scope=self.skill_settings.automode_scope if automode_scope is None else automode_scope,
            automode_min_confidence=(
                self.skill_settings.automode_min_confidence
                if automode_min_confidence is None
                else automode_min_confidence
            ),
            curation_paused=self.skill_settings.curation_paused if curation_paused is None else curation_paused,
        )
        return self.skill_settings

    async def list_skill_curation_triggers(self, user_id: str) -> tuple[TriggerView, ...]:
        """Вернуть seeded расписания куратора скиллов."""
        self._record('list_skill_curation_triggers', user_id=user_id)
        return tuple(item for item in self.skill_triggers if item.kind == 'skill_curation')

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
        """Создать расписание в памяти процесса."""
        self._record(
            'create_skill_curation_trigger',
            user_id=user_id,
            name=name,
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            timezone=timezone,
            interval_seconds=interval_seconds,
            enabled=enabled,
        )
        trigger = TriggerView(
            trigger_id=f'skill-trigger-{len(self.skill_triggers) + 1}',
            name=name,
            kind='skill_curation',
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            timezone=timezone,
            interval_seconds=interval_seconds,
            event_type=None,
            payload={},
            enabled=enabled,
            max_runs_per_day=4,
            next_fire_at=NOW,
            last_fired_at=None,
            last_status=None,
            consecutive_failures=0,
            created_at=NOW,
            updated_at=NOW,
        )
        self.skill_triggers.append(trigger)
        return trigger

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
        """Обновить расписание в памяти процесса; чужое — NotFound."""
        self._record(
            'update_skill_curation_trigger',
            user_id=user_id,
            trigger_id=trigger_id,
            name=name,
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            timezone=timezone,
            interval_seconds=interval_seconds,
            enabled=enabled,
        )
        index = next((i for i, item in enumerate(self.skill_triggers) if item.trigger_id == trigger_id), None)
        if index is None:
            raise NotFoundError('Триггер не найден.')
        updated = replace(
            self.skill_triggers[index],
            name=name,
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            timezone=timezone,
            interval_seconds=interval_seconds,
            enabled=enabled,
            next_fire_at=NOW,
            updated_at=NOW,
        )
        self.skill_triggers[index] = updated
        return updated

    async def toggle_skill_curation_trigger(
        self,
        user_id: str,
        *,
        trigger_id: str,
        enabled: bool,
    ) -> TriggerView:
        """Переключить расписание в памяти процесса."""
        self._record(
            'toggle_skill_curation_trigger',
            user_id=user_id,
            trigger_id=trigger_id,
            enabled=enabled,
        )
        index = next((i for i, item in enumerate(self.skill_triggers) if item.trigger_id == trigger_id), None)
        if index is None:
            raise NotFoundError('Триггер не найден.')
        updated = replace(self.skill_triggers[index], enabled=enabled, next_fire_at=NOW if enabled else None)
        self.skill_triggers[index] = updated
        return updated

    async def delete_skill_curation_trigger(self, user_id: str, *, trigger_id: str) -> bool:
        """Удалить расписание в памяти процесса."""
        self._record('delete_skill_curation_trigger', user_id=user_id, trigger_id=trigger_id)
        before = len(self.skill_triggers)
        self.skill_triggers = [item for item in self.skill_triggers if item.trigger_id != trigger_id]
        if len(self.skill_triggers) == before:
            raise NotFoundError('Триггер не найден.')
        return True

    def _replace_proposal_row(self, row: SkillProposalView) -> None:
        """Заменить строку списка предложений без дубля."""
        self.skill_proposals = [row if item.proposal_id == row.proposal_id else item for item in self.skill_proposals]

    def _set_proposal_status(
        self,
        proposal_id: str,
        status: str,
        *,
        applied_mode: str | None = None,
        rolled_back: bool = False,
    ) -> SkillProposalDetailView:
        """Перевести seeded предложение в терминальный статус для UI-сценариев."""
        detail = self.skill_proposal_details.get(proposal_id)
        if detail is None:
            row = next((item for item in self.skill_proposals if item.proposal_id == proposal_id), None)
            if row is None:
                raise NotFoundError('Предложение скилла не найдено.')
            detail = SkillProposalDetailView(
                proposal=row,
                content_missing=False,
                base_fields=None,
                proposed_fields=None,
                rationale='',
                source_conversation_ids=(),
                base_revision=row.previous_revision,
                proposed_fingerprint='',
            )
        if status == 'applied' and detail.proposal.status != 'pending':
            raise VersionConflictError('Предложение уже обработано.')
        if status == 'rejected' and detail.proposal.status != 'pending':
            raise VersionConflictError('Предложение уже обработано.')
        if status == 'rolled_back' and detail.proposal.status != 'applied':
            raise VersionConflictError('Предложение уже обработано.')
        row = replace(
            detail.proposal,
            status=status,
            applied_mode=applied_mode or detail.proposal.applied_mode,
            applied_skill_id='weekly-review' if status == 'applied' else detail.proposal.applied_skill_id,
            applied_revision='rev-2' if status == 'applied' else detail.proposal.applied_revision,
            rolled_back_at=NOW if rolled_back else detail.proposal.rolled_back_at,
            decided_at=NOW if status in {'applied', 'rejected'} else detail.proposal.decided_at,
        )
        updated = replace(detail, proposal=row)
        self.skill_proposal_details[proposal_id] = updated
        self._replace_proposal_row(row)
        return updated


class FakeCurationRequestUseCase:
    """Фейк use case постановки задачи куратора."""

    def __init__(
        self,
        *,
        outcome: str = 'queued',
        job_id: str = 'job-1',
        status: str = 'pending',
        error_code: str = '',
    ) -> None:
        self.result = SimpleNamespace(outcome=outcome, job_id=job_id, status=status, error_code=error_code)
        self.calls: list[str] = []
        self.failure: Exception | None = None

    async def execute(self, *, user_id: str) -> Any:
        """Запомнить владельца и вернуть заданный исход."""
        self.calls.append(user_id)
        if self.failure is not None:
            raise self.failure
        return self.result


class FakeCurationStatusQuery:
    """Фейк запроса статуса задачи куратора с очередью ответов."""

    def __init__(
        self,
        results: list[Any] | None = None,
        *,
        status: str = 'completed',
        job_id: str = 'job-1',
        error_code: str = '',
    ) -> None:
        self.results = list(results or [])
        self.default_result = SimpleNamespace(
            job_id=job_id,
            status=status,
            trigger='manual',
            error_code=error_code,
            created_at=NOW,
            updated_at=NOW,
            finished_at=NOW,
            last_curated_at=NOW,
        )
        self.calls: list[str] = []
        self.failure: Exception | None = None

    async def execute(self, *, user_id: str) -> Any:
        """Вернуть следующий заданный статус или значение по умолчанию."""
        self.calls.append(user_id)
        if self.failure is not None:
            raise self.failure
        if self.results:
            return self.results.pop(0)
        return self.default_result


def make_container(
    *,
    facade: FakeMemoryFacade | None = None,
    request_use_case: FakeCurationRequestUseCase | None = None,
    status_query: FakeCurationStatusQuery | None = None,
) -> SimpleNamespace:
    """Контейнер только с полями памяти, которые нужны UI-разделу."""
    return SimpleNamespace(
        memory_ui_service=facade or FakeMemoryFacade(),
        request_memory_curation_use_case=request_use_case or FakeCurationRequestUseCase(),
        get_memory_curation_status_query=status_query or FakeCurationStatusQuery(),
    )
