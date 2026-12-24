"""Тестовые двойники фасада памяти, куратора и скиллов для UI-тестов."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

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
)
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

    def _record(self, name: str, **kwargs: Any) -> None:
        self.calls.append((name, kwargs))
        failure = self.failures.get(name)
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
