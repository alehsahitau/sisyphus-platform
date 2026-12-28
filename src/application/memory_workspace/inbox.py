"""Inbox-предложения чат-агента: метаданные в PostgreSQL, текст в S3."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from src.application.errors import (
    InvalidCommandError,
    NotFoundError,
    SourceUnavailableError,
    VersionConflictError,
)
from src.application.memory_workspace.policy import require_memory_user
from src.domain.memory_workspace import InboxStatus
from src.domain.security import ScanResult, Verdict, sanitize_untrusted_text, scan_text
from src.domain.user_storage import inbox_object_key, user_inbox_prefix

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.application.memory_workspace.dto import MemoryInboxItem
    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import MemoryContentPort, MemoryInboxRepositoryPort

__all__ = ['MemoryInboxService']

_log = logging.getLogger(__name__)

_DEFAULT_MAX_NOTE_CHARS = 4000


class MemoryInboxService:
    """Заметки чат-агента о том, что стоит запомнить в файловой памяти."""

    def __init__(
        self,
        *,
        repository: MemoryInboxRepositoryPort,
        content: MemoryContentPort,
        policy: FileMemoryPolicy,
        clock: Callable[[], datetime] | None = None,
        max_note_chars: int = _DEFAULT_MAX_NOTE_CHARS,
    ) -> None:
        """Собрать сервис inbox на портах контента и метаданных."""
        if max_note_chars <= 0:
            raise ValueError('max_note_chars должен быть положительным')
        self._repository = repository
        self._content = content
        self._policy = policy
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._max_note_chars = max_note_chars

    async def add_note(
        self,
        user_id: str,
        text: str,
        *,
        source_run_id: str | None = None,
        max_len: int | None = None,
    ) -> MemoryInboxItem:
        """Записать заметку в S3 и её метаданные в PostgreSQL.

        Пустая заметка и превышение длины отклоняются; лимит pending-заметок
        проверяется в транзакции, а объект сверх лимита удаляется best-effort.
        """
        user_id = require_memory_user(user_id)
        if not self._policy.enabled:
            raise InvalidCommandError('Файловая память выключена.')
        normalized, inbox_id = self._prepare_note(user_id, text, max_len)
        source = source_run_id.strip() if isinstance(source_run_id, str) and source_run_id.strip() else None
        now = self._now()
        key = inbox_object_key(user_id, inbox_id)
        try:
            await self._content.write_content(key, normalized)
        except Exception as exc:
            _log.error(
                'не удалось записать заметку inbox в хранилище',
                extra={'user_id': user_id, 'inbox_id': str(inbox_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise SourceUnavailableError('Хранилище inbox недоступно.') from exc
        try:
            item = await self._repository.create_inbox_item(
                inbox_id=inbox_id,
                user_id=user_id,
                object_key=key,
                source_run_id=source,
                max_items=self._policy.inbox_max_items,
                now=now,
            )
        except BaseException:
            await self._discard_object(key, user_id=user_id, inbox_id=inbox_id)
            raise
        if item is None:
            await self._discard_object(key, user_id=user_id, inbox_id=inbox_id)
            raise InvalidCommandError('Достигнут лимит inbox-предложений.')
        _log.info(
            'заметка inbox сохранена',
            extra={'user_id': user_id, 'inbox_id': str(inbox_id), 'source_run_id': source},
        )
        return replace(item, text=normalized, content_missing=False)

    async def list_items(self, user_id: str) -> list[MemoryInboxItem]:
        """Вернуть pending-заметки с текстом; отсутствующий объект не роняет список."""
        user_id = require_memory_user(user_id)
        items = await self._repository.list_inbox_items(
            user_id=user_id,
            status=InboxStatus.PENDING.value,
            limit=self._policy.inbox_max_items,
        )
        result: list[MemoryInboxItem] = []
        for item in items:
            try:
                text = await self._content.read_content(item.object_key)
            except Exception as exc:  # noqa: BLE001 - одна заметка не роняет список inbox
                _log.error(
                    'не удалось прочитать заметку inbox',
                    extra={'user_id': user_id, 'inbox_id': str(item.inbox_id), 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                result.append(replace(item, text=None, content_missing=True))
                continue
            if text is None:
                _log.warning(
                    'объект заметки inbox отсутствует',
                    extra={'user_id': user_id, 'inbox_id': str(item.inbox_id)},
                )
                result.append(replace(item, text=None, content_missing=True))
                continue
            result.append(replace(item, text=text, content_missing=False))
        return result

    async def count_pending(self, user_id: str) -> int:
        """Вернуть число pending-заметок владельца без чтения их текста из S3."""
        user_id = require_memory_user(user_id)
        return await self._repository.count_pending_for_user(user_id=user_id)

    async def discard(self, user_id: str, inbox_id: UUID | str) -> MemoryInboxItem:
        """Отклонить pending-заметку владельца, удалить объект best-effort."""
        user_id = require_memory_user(user_id)
        parsed = self._parse_uuid(inbox_id, message='Некорректный идентификатор inbox-заметки.')
        now = self._now()
        item = await self._repository.discard_inbox_item(
            user_id=user_id,
            inbox_id=parsed,
            actor='user',
            now=now,
        )
        if item is None:
            raise NotFoundError('Заметка inbox не найдена.')
        if item.status == InboxStatus.PROCESSED.value:
            raise VersionConflictError('Заметка inbox уже обработана.')
        try:
            await self._content.delete(item.object_key)
        except Exception as exc:  # noqa: BLE001 - статус уже discarded, удаление объекта best-effort
            _log.error(
                'объект отклонённой заметки inbox не удалён',
                extra={'user_id': user_id, 'inbox_id': str(parsed), 'error_type': type(exc).__name__},
                exc_info=True,
            )
        _log.info('заметка inbox отклонена', extra={'user_id': user_id, 'inbox_id': str(parsed)})
        return replace(item, text=None)

    async def mark_processed(
        self,
        user_id: str,
        ids: Sequence[UUID | str],
        job_id: UUID | str | None,
    ) -> int:
        """Пометить выбранные pending-заметки владельца обработанными (текст остаётся)."""
        user_id = require_memory_user(user_id)
        parsed_ids: list[UUID] = []
        seen: set[UUID] = set()
        for raw in ids:
            parsed = self._parse_uuid(raw, message='Некорректный идентификатор inbox-заметки.')
            if parsed not in seen:
                seen.add(parsed)
                parsed_ids.append(parsed)
        if not parsed_ids:
            return 0
        parsed_job = (
            None if job_id is None else self._parse_uuid(job_id, message='Некорректный идентификатор задачи куратора.')
        )
        updated = await self._repository.mark_inbox_processed(
            user_id=user_id,
            inbox_ids=parsed_ids,
            job_id=parsed_job,
            actor='curator',
            now=self._now(),
        )
        if updated:
            _log.info(
                'заметки inbox обработаны',
                extra={
                    'user_id': user_id,
                    'count': updated,
                    'job_id': str(parsed_job) if parsed_job is not None else None,
                },
            )
        return updated

    async def clear_all(self, user_id: str) -> int:
        """Удалить все метаданные inbox и S3-префикс inbox владельца."""
        user_id = require_memory_user(user_id)
        removed = await self._repository.delete_all_inbox(user_id=user_id)
        try:
            await self._content.delete_prefix(user_inbox_prefix(user_id))
        except Exception as exc:  # noqa: BLE001 - метаданные уже удалены, S3 чистится best-effort
            _log.error(
                'объекты inbox не очищены',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
        if removed:
            _log.info('inbox предложений очищен', extra={'user_id': user_id, 'count': removed})
        return removed

    async def has_pending_since(self, user_id: str, *, since: datetime | None) -> bool:
        """Проверить наличие pending-заметки новее отметки прошлой актуализации."""
        user_id = require_memory_user(user_id)
        return await self._repository.has_pending_since(user_id=user_id, since=since)

    def _prepare_note(self, user_id: str, text: object, max_len: int | None) -> tuple[str, UUID]:
        """Проверить тип, длину и содержимое заметки сканером до записи в S3."""
        if not isinstance(text, str):
            raise InvalidCommandError('Заметка памяти должна быть текстом.')
        normalized = text.strip()
        if not normalized:
            raise InvalidCommandError('Заметка памяти пуста.')
        limit = self._max_note_chars if max_len is None else max_len
        if limit <= 0:
            raise InvalidCommandError('Лимит длины заметки должен быть положительным.')
        inbox_id = uuid4()
        scan = scan_text(normalized)
        if scan.verdict is not Verdict.ALLOW:
            self._log_rejected_note(user_id=user_id, inbox_id=inbox_id, scan=scan)
            if scan.verdict is Verdict.BLOCK:
                raise InvalidCommandError('Заметка памяти отклонена: обнаружено подозрительное содержимое.')
            raise InvalidCommandError('Заметка памяти отклонена: содержимое требует проверки.')
        sanitized = sanitize_untrusted_text(normalized).strip()
        if not sanitized:
            raise InvalidCommandError('Заметка памяти пуста.')
        if len(sanitized) > limit:
            raise InvalidCommandError('Заметка памяти превышает допустимую длину.')
        return sanitized, inbox_id

    def _log_rejected_note(self, *, user_id: str, inbox_id: UUID, scan: ScanResult) -> None:
        """Записать отказ по заметке без её текста и персональных данных."""
        context = {
            'user_id': user_id,
            'inbox_id': str(inbox_id),
            'rule_ids': list(scan.rule_ids),
            'score': scan.score,
            'error_type': 'InvalidCommandError',
        }
        if scan.verdict is Verdict.BLOCK:
            _log.error(
                'заметка inbox отклонена: инъекция',
                extra={'event': 'memory_injection_blocked', **context},
            )
            return
        _log.warning(
            'заметка inbox помечена как подозрительная',
            extra={'event': 'injection_quarantined', **context},
        )

    def _now(self) -> datetime:
        """Текущее время с fallback на UTC при naive-clock."""
        value = self._clock()
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    async def _discard_object(self, key: str, *, user_id: str, inbox_id: UUID) -> None:
        """Удалить объект заметки, для которой не появилось строки/лимит исчерпан."""
        try:
            await self._content.delete(key)
        except Exception as exc:  # noqa: BLE001 - компенсация не подменяет исходную ошибку
            _log.warning(
                'объект заметки inbox не удалён при компенсации',
                extra={'user_id': user_id, 'inbox_id': str(inbox_id), 'error_type': type(exc).__name__},
            )

    @staticmethod
    def _parse_uuid(value: UUID | str, *, message: str) -> UUID:
        """Разобрать UUID из DTO или строкового id, иначе `InvalidCommandError`."""
        if isinstance(value, UUID):
            return value
        try:
            return UUID(str(value).strip())
        except (AttributeError, TypeError, ValueError) as exc:
            raise InvalidCommandError(message) from exc
