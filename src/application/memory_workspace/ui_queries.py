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


class MemoryUiFacade:
    """Единая прикладная поверхность UI для файловой памяти и скиллов."""

    def __init__(
        self,
        *,
        service: MemoryWorkspaceService | None,
        inbox: MemoryInboxService | None,
        skills: UserSkillsService | None,
        policy: FileMemoryPolicy,
    ) -> None:
        """Собрать фасад; при выключенной политике сервисы могут быть `None`."""
        self._service = service
        self._inbox = inbox
        self._skills = skills
        self._policy = policy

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
        inbox_count = len(await self._inbox.list_items(user_id)) if self._inbox is not None else 0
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
        snapshot = await service.get_snapshot(user_id, revision)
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
