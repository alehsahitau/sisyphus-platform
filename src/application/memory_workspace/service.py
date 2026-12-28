"""Сервис файловой памяти: ревизии, CAS-активация, история, ядро и Forget All.

Порядок записи: снимок активной ревизии → выделение id → запись файлов в S3
по immutable-префиксу ревизии → CAS-активация в PostgreSQL. Транзакция БД
никогда не удерживается на S3 I/O; при отказе после записи S3 orphan-префикс
удаляется best-effort.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.errors import (
    InvalidCommandError,
    MemoryEpochChangedError,
    NotFoundError,
    SourceUnavailableError,
    VersionConflictError,
)
from src.application.memory_workspace.dto import (
    ActiveMemoryReading,
    CoreMemory,
    CoreMemoryStatus,
    MemoryForgetResult,
    MemoryRevisionInfo,
    MemorySnapshot,
    MemoryWorkspaceState,
)
from src.application.memory_workspace.policy import require_memory_user
from src.domain.memory_workspace import (
    CORE_MEMORY_FILENAME,
    MemoryAuthor,
    MemoryPathError,
    build_manifest,
    is_core_memory_path,
    normalize_memory_path,
)
from src.domain.user_storage import (
    memory_object_key,
    memory_revision_prefix,
    user_inbox_prefix,
    user_memory_prefix,
    user_staging_job_prefix,
    user_staging_prefix,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from uuid import UUID

    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryContentPort, MemoryWorkspaceRepositoryPort
    from src.domain.memory_workspace import MemoryManifestEntry

__all__ = ['MemoryWorkspaceService']

_log = logging.getLogger(__name__)


class MemoryWorkspaceService:
    """Пользовательская и runtime-граница файловой памяти в S3 + PostgreSQL."""

    def __init__(
        self,
        *,
        repository: MemoryWorkspaceRepositoryPort,
        content: MemoryContentPort | None,
        policy: FileMemoryPolicy,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис на портах; `content=None` допустим для операций без S3."""
        self._repository = repository
        self._content = content
        self._policy = policy
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def get_state(self, user_id: str) -> MemoryWorkspaceState:
        """Вернуть состояние, создав строку при первом обращении без гонок."""
        user_id = require_memory_user(user_id)
        return await self._repository.ensure_state(user_id=user_id, now=self._now())

    async def get_snapshot(
        self,
        user_id: str,
        revision: int | None = None,
        *,
        paths: Collection[str] | None = None,
    ) -> MemorySnapshot:
        """Вернуть активную или указанную ревизию; `paths` ограничивает чтение файлов."""
        user_id = require_memory_user(user_id)
        state = await self.get_state(user_id)
        target = state.active_revision if revision is None else revision
        if target is None:
            return MemorySnapshot(
                user_id=user_id,
                revision=None,
                files={},
                author=None,
                created_at=None,
                memory_epoch=state.memory_epoch,
            )
        if target < 1:
            raise NotFoundError('Ревизия памяти не найдена.')
        info = await self._repository.get_revision(user_id=user_id, revision_id=target)
        if info is None:
            raise NotFoundError('Ревизия памяти не найдена.')
        entries: tuple[MemoryManifestEntry, ...] | None = None
        if paths is not None:
            selected = frozenset(paths)
            entries = tuple(entry for entry in info.files if entry.path in selected)
        files = await self._read_revision_files(user_id=user_id, info=info, entries=entries)
        return MemorySnapshot(
            user_id=user_id,
            revision=info.revision_id,
            files=files,
            author=info.author,
            created_at=info.created_at,
            memory_epoch=state.memory_epoch,
        )

    async def save_file(
        self,
        user_id: str,
        *,
        path: str,
        content: str,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать ревизию с добавленным/заменённым файлом и активировать её."""
        user_id = require_memory_user(user_id)
        self._require_enabled()
        normalized = self._normalize_path(path)
        self._validate_file(normalized, content)
        now = self._now()
        state = await self._repository.ensure_state(user_id=user_id, now=now)
        self._require_expected(state=state, expected_revision=expected_revision)
        files = await self._current_files(user_id=user_id, state=state)
        files[normalized] = content
        metadata = {'operation': 'save_file', 'parent_revision': state.active_revision, 'file_count': len(files)}
        return await self._commit_revision(
            user_id=user_id,
            state=state,
            files=files,
            expected_revision=expected_revision,
            event_type='revision.created',
            event_metadata=metadata,
            now=now,
        )

    async def delete_file(
        self,
        user_id: str,
        *,
        path: str,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать ревизию без удалённого файла и активировать её."""
        user_id = require_memory_user(user_id)
        self._require_enabled()
        normalized = self._normalize_path(path)
        now = self._now()
        state = await self._repository.ensure_state(user_id=user_id, now=now)
        self._require_expected(state=state, expected_revision=expected_revision)
        files = await self._current_files(user_id=user_id, state=state)
        if normalized not in files:
            raise NotFoundError('Файл памяти не найден.')
        del files[normalized]
        metadata = {'operation': 'delete_file', 'parent_revision': state.active_revision, 'file_count': len(files)}
        return await self._commit_revision(
            user_id=user_id,
            state=state,
            files=files,
            expected_revision=expected_revision,
            event_type='revision.created',
            event_metadata=metadata,
            now=now,
        )

    async def restore_revision(
        self,
        user_id: str,
        *,
        revision: int,
        expected_revision: int | None,
    ) -> MemorySnapshot:
        """Создать новую ревизию из файлов указанной ревизии (author=user)."""
        user_id = require_memory_user(user_id)
        self._require_enabled()
        if revision < 1:
            raise NotFoundError('Ревизия памяти не найдена.')
        now = self._now()
        state = await self._repository.ensure_state(user_id=user_id, now=now)
        self._require_expected(state=state, expected_revision=expected_revision)
        source = await self._repository.get_revision(user_id=user_id, revision_id=revision)
        if source is None:
            raise NotFoundError('Ревизия памяти не найдена.')
        files = await self._read_revision_files(user_id=user_id, info=source)
        metadata = {
            'operation': 'restore_revision',
            'source_revision': revision,
            'parent_revision': state.active_revision,
            'file_count': len(files),
        }
        return await self._commit_revision(
            user_id=user_id,
            state=state,
            files=files,
            expected_revision=expected_revision,
            event_type='revision.restored',
            event_metadata=metadata,
            now=now,
        )

    async def commit_prepared_revision(
        self,
        user_id: str,
        *,
        files: Mapping[str, str],
        expected_revision: int | None,
        author: str = MemoryAuthor.CURATOR.value,
        source_job_id: UUID | None = None,
        expected_epoch: int | None = None,
        event_type: str = 'revision.created',
        event_metadata: dict[str, object] | None = None,
    ) -> MemorySnapshot:
        """Активировать подготовленную ревизию (контракт куратора/системы).

        Принимает полный набор файлов, проверяет пути и лимиты и активирует
        ревизию тем же CAS по активной ревизии и epoch. Автор по умолчанию
        `curator`; пользовательские методы остаются `author='user'`.
        Паузу актуализации (`update_paused`) проверяет планировщик/блок C.
        """
        user_id = require_memory_user(user_id)
        self._require_enabled()
        try:
            parsed_author = MemoryAuthor(author).value
        except ValueError as exc:
            raise InvalidCommandError('Недопустимый автор ревизии памяти.') from exc
        if not isinstance(event_type, str) or not event_type.strip():
            raise InvalidCommandError('Тип события ревизии памяти должен быть непустым.')
        if expected_epoch is not None and expected_epoch < 0:
            raise InvalidCommandError('Поколение памяти должно быть неотрицательным.')
        normalized_files = self._normalize_files(files)
        now = self._now()
        state = await self._repository.ensure_state(user_id=user_id, now=now)
        self._require_expected(state=state, expected_revision=expected_revision)
        if expected_epoch is not None and expected_epoch != state.memory_epoch:
            raise MemoryEpochChangedError('Поколение памяти изменилось; ревизия не активирована.')
        metadata = dict(event_metadata or {})
        metadata.setdefault('parent_revision', state.active_revision)
        metadata.setdefault('file_count', len(normalized_files))
        metadata.setdefault('author', parsed_author)
        if source_job_id is not None:
            metadata.setdefault('source_job_id', str(source_job_id))
        return await self._commit_revision(
            user_id=user_id,
            state=state,
            files=normalized_files,
            expected_revision=expected_revision,
            author=parsed_author,
            source_job_id=source_job_id,
            expected_epoch=expected_epoch,
            event_type=event_type.strip(),
            event_metadata=metadata,
            now=now,
        )

    async def history(self, user_id: str, limit: int = 20) -> list[MemoryRevisionInfo]:
        """Вернуть метаданные ревизий от новых к старым без чтения S3."""
        user_id = require_memory_user(user_id)
        if limit < 1:
            raise InvalidCommandError('Лимит истории должен быть положительным.')
        items = await self._repository.list_revisions(user_id=user_id, limit=limit)
        state = await self._repository.get_state(user_id=user_id)
        if state is None or state.active_revision is None:
            return items
        if any(item.revision_id == state.active_revision for item in items):
            return items
        active = await self._repository.get_revision(user_id=user_id, revision_id=state.active_revision)
        if active is None:
            return items
        combined = [active, *(item for item in items if item.revision_id != active.revision_id)]
        return combined[:limit]

    async def get_revision_info(self, user_id: str, revision_id: int) -> MemoryRevisionInfo | None:
        """Вернуть метаданные ревизии владельца без чтения S3."""
        user_id = require_memory_user(user_id)
        if revision_id < 1:
            return None
        return await self._repository.get_revision(user_id=user_id, revision_id=revision_id)

    async def list_user_revisions_after(
        self,
        user_id: str,
        *,
        after_revision_id: int,
        limit: int = 100,
    ) -> list[MemoryRevisionInfo]:
        """Вернуть пользовательские ревизии после отметки прошлой актуализации."""
        user_id = require_memory_user(user_id)
        return await self._repository.list_user_revisions_after(
            user_id=user_id,
            after_revision_id=max(0, after_revision_id),
            limit=max(1, limit),
        )

    async def allocate_revision_id(self) -> int:
        """Выделить следующий `revision_id` для подготовленной кураторской ревизии."""
        return await self._repository.allocate_revision_id()

    def normalize_files(self, files: Mapping[str, str]) -> dict[str, str]:
        """Проверить полный набор файлов памяти и вернуть канонические пути."""
        return self._normalize_files(files)

    async def prepare_curation_objects(
        self,
        *,
        user_id: str,
        revision_id: int,
        files: Mapping[str, str],
        job_id: UUID,
    ) -> None:
        """Записать файлы куратора через staging и immutable-префикс ревизии.

        S3-операции предшествуют транзакции PostgreSQL; при сбое удаляются и
        staging, и финальный префикс, чтобы не осталось объектов без ревизии.
        """
        user_id = require_memory_user(user_id)
        normalized = self._normalize_files(files)
        content = self._require_content()
        staging_prefix = user_staging_job_prefix(user_id, job_id)
        revision_prefix = memory_revision_prefix(user_id, revision_id)
        try:
            for path in sorted(normalized):
                await content.write_content(f'{staging_prefix}{path}', normalized[path])
            for path in sorted(normalized):
                await content.write_content(memory_object_key(user_id, revision_id, path), normalized[path])
        except Exception as exc:
            _log.error(
                'не удалось подготовить файлы ревизии куратора',
                extra={
                    'user_id': user_id,
                    'revision_id': revision_id,
                    'job_id': str(job_id),
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            await self._delete_prefixes_best_effort(
                user_id=user_id,
                prefixes=(staging_prefix, revision_prefix),
                context='подготовка ревизии куратора',
            )
            raise SourceUnavailableError('Хранилище памяти недоступно.') from exc
        await self._delete_prefixes_best_effort(
            user_id=user_id,
            prefixes=(staging_prefix,),
            context='очистка staging куратора',
        )

    async def discard_curation_objects(
        self,
        *,
        user_id: str,
        revision_id: int,
        job_id: UUID,
    ) -> None:
        """Удалить staging и финальный префикс неактивированной ревизии best-effort."""
        user_id = require_memory_user(user_id)
        await self._delete_prefixes_best_effort(
            user_id=user_id,
            prefixes=(
                user_staging_job_prefix(user_id, job_id),
                memory_revision_prefix(user_id, revision_id),
            ),
            context='очистка неактивированной ревизии куратора',
        )

    async def cleanup_history(self, user_id: str, *, now: datetime | None = None) -> int:
        """Удалить ревизии вне окна (последние N и не старше срока), кроме активной."""
        user_id = require_memory_user(user_id)
        current = now if now is not None else self._now()
        cutoff = current - timedelta(days=self._policy.revision_retention_days)
        state = await self._repository.get_state(user_id=user_id)
        active = state.active_revision if state is not None else None
        candidates = await self._repository.list_cleanup_candidates(
            user_id=user_id,
            keep_limit=self._policy.revision_history_limit,
            older_than=cutoff,
            active_revision=active,
        )
        removed = 0
        for candidate in candidates:
            if candidate.revision_id == active:
                continue
            deleted = await self._repository.delete_revision(user_id=user_id, revision_id=candidate.revision_id)
            if not deleted:
                continue
            removed += 1
            await self._delete_revision_objects(user_id=user_id, revision_id=candidate.revision_id)
        if removed:
            _log.info('старые ревизии памяти очищены', extra={'user_id': user_id, 'count': removed})
        return removed

    async def get_core(self, user_id: str) -> CoreMemory:  # noqa: PLR0911 - каждый статус деградации возвращается явно
        """Вернуть `MEMORY.md` активной ревизии; деградация вместо исключения."""
        user_id = require_memory_user(user_id)
        if not self._policy.enabled:
            return CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.DISABLED,
            )
        try:
            state = await self._repository.get_state(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'состояние файловой памяти недоступно',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.UNAVAILABLE,
            )
        if state is None:
            return CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.OK,
            )
        if state.read_paused:
            return self._paused_core(user_id=user_id, active_revision=state.active_revision)
        if state.active_revision is None:
            return CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.OK,
            )
        revision = state.active_revision
        try:
            info = await self._repository.get_revision(user_id=user_id, revision_id=revision)
            if info is None:
                raise LookupError('активная ревизия отсутствует')
            core, _raw_text = await self._read_core_for_revision(
                user_id=user_id,
                revision=revision,
                info=info,
            )
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'ядро файловой памяти недоступно',
                extra={'user_id': user_id, 'revision_id': revision, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return CoreMemory(
                user_id=user_id,
                active_revision=revision,
                text='',
                degradation_status=CoreMemoryStatus.UNAVAILABLE,
            )
        try:
            state_after = await self._repository.get_state(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'состояние файловой памяти недоступно после чтения ядра',
                extra={'user_id': user_id, 'revision_id': revision, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return CoreMemory(
                user_id=user_id,
                active_revision=revision,
                text='',
                degradation_status=CoreMemoryStatus.UNAVAILABLE,
            )
        if state_after is not None and state_after.read_paused:
            return self._paused_core(user_id=user_id, active_revision=revision)
        return core

    @staticmethod
    def _paused_core(*, user_id: str, active_revision: int | None) -> CoreMemory:
        """Вернуть пустое ядро для паузы чтения, не раскрывая прочитанный текст."""
        return CoreMemory(
            user_id=user_id,
            active_revision=active_revision,
            text='',
            degradation_status=CoreMemoryStatus.READ_PAUSED,
        )

    async def get_active_reading(self, user_id: str) -> ActiveMemoryReading:  # noqa: C901, PLR0911 - явные статусы чтения
        """Прочитать ядро и снимок активной ревизии за один проход state/revision.

        После чтения файлов пауза чтения перепроверяется по состоянию
        пользователя, чтобы не отдать содержимое, прочитанное до паузы.
        """
        user_id = require_memory_user(user_id)
        if not self._policy.enabled:
            return ActiveMemoryReading(
                status=CoreMemoryStatus.DISABLED,
                core=CoreMemory(
                    user_id=user_id,
                    active_revision=None,
                    text='',
                    degradation_status=CoreMemoryStatus.DISABLED,
                ),
            )
        try:
            state = await self._repository.get_state(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'состояние файловой памяти недоступно',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return ActiveMemoryReading(
                status=CoreMemoryStatus.UNAVAILABLE,
                core=CoreMemory(
                    user_id=user_id,
                    active_revision=None,
                    text='',
                    degradation_status=CoreMemoryStatus.UNAVAILABLE,
                ),
            )
        if state is None:
            return self._empty_reading(user_id=user_id, memory_epoch=0)
        if state.read_paused:
            return ActiveMemoryReading(
                status=CoreMemoryStatus.READ_PAUSED,
                core=self._paused_core(user_id=user_id, active_revision=state.active_revision),
            )
        if state.active_revision is None:
            return self._empty_reading(user_id=user_id, memory_epoch=state.memory_epoch)
        revision = state.active_revision
        try:
            info = await self._repository.get_revision(user_id=user_id, revision_id=revision)
            if info is None:
                raise LookupError('активная ревизия отсутствует')
            core, core_text = await self._read_core_for_revision(
                user_id=user_id,
                revision=revision,
                info=info,
            )
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'ядро файловой памяти недоступно',
                extra={'user_id': user_id, 'revision_id': revision, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return ActiveMemoryReading(
                status=CoreMemoryStatus.UNAVAILABLE,
                core=CoreMemory(
                    user_id=user_id,
                    active_revision=revision,
                    text='',
                    degradation_status=CoreMemoryStatus.UNAVAILABLE,
                ),
            )
        try:
            self._require_content()
            files: dict[str, str] = {}
            if core_text is not None:
                files[CORE_MEMORY_FILENAME] = core_text
            remaining = tuple(entry for entry in info.files if not is_core_memory_path(entry.path))
            if remaining:
                files.update(await self._read_revision_files(user_id=user_id, info=info, entries=remaining))
            snapshot = MemorySnapshot(
                user_id=user_id,
                revision=revision,
                files=files,
                author=info.author,
                created_at=info.created_at,
                memory_epoch=state.memory_epoch,
            )
            state_after = await self._repository.get_state(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
            _log.error(
                'активная ревизия файловой памяти недоступна',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return ActiveMemoryReading(status=CoreMemoryStatus.UNAVAILABLE, core=core)
        if state_after is not None and state_after.read_paused:
            return ActiveMemoryReading(
                status=CoreMemoryStatus.READ_PAUSED,
                core=self._paused_core(user_id=user_id, active_revision=revision),
            )
        return ActiveMemoryReading(status=CoreMemoryStatus.OK, core=core, snapshot=snapshot)

    @staticmethod
    def _empty_reading(*, user_id: str, memory_epoch: int) -> ActiveMemoryReading:
        """Пустая активная ревизия: ядро и снимок без обращения к S3."""
        return ActiveMemoryReading(
            status=CoreMemoryStatus.OK,
            core=CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.OK,
            ),
            snapshot=MemorySnapshot(
                user_id=user_id,
                revision=None,
                files={},
                author=None,
                created_at=None,
                memory_epoch=memory_epoch,
            ),
        )

    async def set_controls(
        self,
        user_id: str,
        *,
        read_paused: bool | None = None,
        update_paused: bool | None = None,
    ) -> MemoryWorkspaceState:
        """Сохранить переключатели `read_paused`/`update_paused`."""
        user_id = require_memory_user(user_id)
        state = await self._repository.set_controls(
            user_id=user_id,
            read_paused=read_paused,
            update_paused=update_paused,
            actor=MemoryAuthor.USER.value,
            now=self._now(),
        )
        _log.info(
            'управление файловой памятью обновлено',
            extra={'user_id': user_id, 'read_paused': state.read_paused, 'update_paused': state.update_paused},
        )
        return state

    async def forget_all(self, user_id: str) -> MemoryForgetResult:
        """Forget All: epochs++, очистка памяти/inbox (PG и S3), skills/input целы."""
        user_id = require_memory_user(user_id)
        now = self._now()
        result = await self._repository.forget_all(
            user_id=user_id,
            actor=MemoryAuthor.USER.value,
            now=now,
        )
        content_cleaned = True
        if self._content is None:
            content_cleaned = False
            _log.warning(
                'хранилище контента не сконфигурировано: файлы памяти не удалены',
                extra={'user_id': user_id, 'error_type': 'ContentStoreMissing'},
            )
        else:
            for prefix in (user_memory_prefix(user_id), user_inbox_prefix(user_id), user_staging_prefix(user_id)):
                try:
                    await self._content.delete_prefix(prefix)
                except Exception as exc:  # noqa: BLE001 - строки уже забыты, S3 чистится best-effort
                    content_cleaned = False
                    _log.error(
                        'объекты файловой памяти не удалены после forget_all',
                        extra={'user_id': user_id, 'error_type': type(exc).__name__},
                        exc_info=True,
                    )
        final = MemoryForgetResult(
            memory_epoch=result.memory_epoch,
            revisions_removed=result.revisions_removed,
            inbox_removed=result.inbox_removed,
            content_cleaned=content_cleaned,
        )
        _log.info(
            'файловая память пользователя очищена',
            extra={
                'user_id': user_id,
                'memory_epoch': final.memory_epoch,
                'revisions_removed': final.revisions_removed,
                'inbox_removed': final.inbox_removed,
                'content_cleaned': final.content_cleaned,
            },
        )
        return final

    def _now(self) -> datetime:
        """Текущее время с fallback на UTC при naive-clock."""
        value = self._clock()
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    def _require_enabled(self) -> None:
        """Отклонить мутацию при выключенной файловой памяти."""
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')

    def _require_content(self) -> MemoryContentPort:
        """Вернуть content-порт или явную ошибку недоступности хранилища."""
        if self._content is None:
            raise SourceUnavailableError('Хранилище контента памяти недоступно.')
        return self._content

    def _normalize_path(self, path: str) -> str:
        """Проверить путь памяти и перевести доменную ошибку в `InvalidCommandError`."""
        try:
            return normalize_memory_path(path)
        except MemoryPathError as exc:
            raise InvalidCommandError('Недопустимый путь файла памяти.') from exc

    def _validate_file(self, path: str, content: str) -> None:
        """Проверить размер файла и лимит символов ядра `MEMORY.md`."""
        if not isinstance(content, str):
            raise InvalidCommandError('Содержимое файла памяти должно быть текстом.')
        size_bytes = len(content.encode('utf-8'))
        if size_bytes > self._policy.max_memory_file_bytes:
            raise InvalidCommandError('Файл памяти превышает допустимый размер.')
        if is_core_memory_path(path) and len(content) > self._policy.core_max_chars:
            raise InvalidCommandError('MEMORY.md превышает допустимый размер ядра памяти.')

    def _normalize_files(self, files: Mapping[str, str]) -> dict[str, str]:
        """Проверить подготовленный набор файлов и вернуть канонические пути."""
        normalized: dict[str, str] = {}
        for raw_path, content in files.items():
            path = self._normalize_path(raw_path)
            self._validate_file(path, content)
            if path in normalized:
                raise InvalidCommandError('Путь файла памяти указан дважды.')
            normalized[path] = content
        return normalized

    def _require_expected(self, *, state: MemoryWorkspaceState, expected_revision: int | None) -> None:
        """Ранняя проверка ожидаемой ревизии до записи в S3."""
        if expected_revision != state.active_revision:
            raise VersionConflictError('Активная ревизия памяти изменилась.')

    async def _current_files(self, *, user_id: str, state: MemoryWorkspaceState) -> dict[str, str]:
        """Прочитать файлы текущей активной ревизии (или пустое состояние)."""
        if state.active_revision is None:
            return {}
        info = await self._repository.get_revision(user_id=user_id, revision_id=state.active_revision)
        if info is None:
            raise NotFoundError('Активная ревизия памяти не найдена.')
        return await self._read_revision_files(user_id=user_id, info=info)

    async def _read_core_for_revision(
        self,
        *,
        user_id: str,
        revision: int,
        info: MemoryRevisionInfo,
    ) -> tuple[CoreMemory, str | None]:
        """Прочитать `MEMORY.md` ревизии; вернуть ядро и сырой текст для снимка."""
        core_entry = next((entry for entry in info.files if is_core_memory_path(entry.path)), None)
        if core_entry is None:
            return (
                CoreMemory(
                    user_id=user_id,
                    active_revision=revision,
                    text='',
                    degradation_status=CoreMemoryStatus.OK,
                ),
                None,
            )
        content = self._require_content()
        text = await content.read_content(memory_object_key(user_id, revision, core_entry.path))
        if text is None:
            raise LookupError('объект MEMORY.md отсутствует')
        truncated = len(text) > self._policy.core_max_chars
        return (
            CoreMemory(
                user_id=user_id,
                active_revision=revision,
                text=text[: self._policy.core_max_chars] if truncated else text,
                degradation_status=CoreMemoryStatus.OK,
                truncated=truncated,
            ),
            text,
        )

    async def _read_revision_files(
        self,
        *,
        user_id: str,
        info: MemoryRevisionInfo,
        entries: Sequence[MemoryManifestEntry] | None = None,
    ) -> dict[str, str]:
        """Прочитать файлы ревизии из S3 (или выбранные `entries`); ошибки типизированы."""
        content = self._require_content()
        files: dict[str, str] = {}
        for entry in info.files if entries is None else entries:
            key = memory_object_key(user_id, info.revision_id, entry.path)
            try:
                text = await content.read_content(key)
            except Exception as exc:
                _log.error(
                    'не удалось прочитать файл ревизии памяти',
                    extra={
                        'user_id': user_id,
                        'revision_id': info.revision_id,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
                raise SourceUnavailableError('Хранилище памяти недоступно.') from exc
            if text is None:
                _log.error(
                    'файл ревизии памяти отсутствует в хранилище',
                    extra={'user_id': user_id, 'revision_id': info.revision_id},
                )
                raise SourceUnavailableError('Содержимое ревизии памяти недоступно.')
            files[entry.path] = text
        return files

    async def _commit_revision(  # noqa: PLR0913 - единый CAS-контракт записи ревизии
        self,
        *,
        user_id: str,
        state: MemoryWorkspaceState,
        files: dict[str, str],
        expected_revision: int | None,
        event_type: str,
        event_metadata: dict[str, object],
        now: datetime,
        author: str = MemoryAuthor.USER.value,
        source_job_id: UUID | None = None,
        expected_epoch: int | None = None,
    ) -> MemorySnapshot:
        """Записать полный снимок в S3, затем CAS-активировать ревизию в PostgreSQL."""
        content = self._require_content()
        revision_id = await self._repository.allocate_revision_id()
        prefix = memory_revision_prefix(user_id, revision_id)
        target_epoch = state.memory_epoch if expected_epoch is None else expected_epoch
        try:
            for path in sorted(files):
                try:
                    await content.write_content(memory_object_key(user_id, revision_id, path), files[path])
                except Exception as exc:
                    _log.error(
                        'не удалось записать файл ревизии памяти',
                        extra={
                            'user_id': user_id,
                            'revision_id': revision_id,
                            'error_type': type(exc).__name__,
                        },
                        exc_info=True,
                    )
                    raise SourceUnavailableError('Хранилище памяти недоступно.') from exc
            manifest = build_manifest(files)
            updated = await self._repository.activate_revision(
                user_id=user_id,
                revision_id=revision_id,
                parent_revision=state.active_revision,
                author=author,
                source_job_id=source_job_id,
                manifest=manifest,
                expected_revision=expected_revision,
                expected_epoch=target_epoch,
                event_type=event_type,
                event_metadata=event_metadata,
                now=now,
            )
        except BaseException:
            # Отмена/ошибка до commit не должна оставлять файлы без строки ревизии.
            await self._discard_orphan_prefix(user_id=user_id, revision_id=revision_id, prefix=prefix)
            raise
        _log.info(
            'ревизия файловой памяти активирована',
            extra={
                'user_id': user_id,
                'revision_id': revision_id,
                'parent_revision': state.active_revision,
                'author': author,
                'file_count': len(files),
                'memory_epoch': updated.memory_epoch,
            },
        )
        await self.cleanup_history_best_effort(user_id, now=now)
        return MemorySnapshot(
            user_id=user_id,
            revision=revision_id,
            files=dict(files),
            author=author,
            created_at=now,
            memory_epoch=updated.memory_epoch,
        )

    async def cleanup_history_best_effort(self, user_id: str, *, now: datetime | None = None) -> None:
        """Применить retention истории после успешной записи, не ломая её результат.

        Сбой очистки логируется WARNING без содержимого файлов: активная
        ревизия уже активирована и должна остаться доступной.
        """
        try:
            await self.cleanup_history(user_id, now=now)
        except Exception as exc:  # noqa: BLE001 - retention не отменяет успешную ревизию
            _log.warning(
                'не удалось очистить старые ревизии памяти',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )

    async def _discard_orphan_prefix(self, *, user_id: str, revision_id: int, prefix: str) -> None:
        """Удалить S3-префикс неактивированной ревизии best-effort."""
        if self._content is None:
            return
        try:
            await self._content.delete_prefix(prefix)
        except Exception as exc:  # noqa: BLE001 - компенсация не подменяет исходную ошибку
            _log.warning(
                'временная ревизия памяти не удалена из хранилища',
                extra={'user_id': user_id, 'revision_id': revision_id, 'error_type': type(exc).__name__},
            )

    async def _delete_prefixes_best_effort(
        self,
        *,
        user_id: str,
        prefixes: tuple[str, ...],
        context: str,
    ) -> None:
        """Удалить перечисленные S3-префиксы, не подменяя исходную ошибку."""
        if self._content is None:
            return
        for prefix in prefixes:
            try:
                await self._content.delete_prefix(prefix)
            except Exception as exc:  # noqa: BLE001 - очистка best-effort, причина видна в логе
                _log.warning(
                    'объекты файловой памяти не удалены',
                    extra={
                        'user_id': user_id,
                        'prefix': prefix,
                        'context': context,
                        'error_type': type(exc).__name__,
                    },
                )

    async def _delete_revision_objects(self, *, user_id: str, revision_id: int) -> None:
        """Удалить S3-префикс очищенной ревизии best-effort."""
        if self._content is None:
            return
        try:
            await self._content.delete_prefix(memory_revision_prefix(user_id, revision_id))
        except Exception as exc:  # noqa: BLE001 - метаданные уже удалены, S3 чистится best-effort
            _log.warning(
                'файлы удалённой ревизии памяти не очищены',
                extra={'user_id': user_id, 'revision_id': revision_id, 'error_type': type(exc).__name__},
            )
