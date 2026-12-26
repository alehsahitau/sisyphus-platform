"""Адаптер `MemoryFlushPort`: тихая запись pre-compaction заметки в inbox памяти.

Слой infrastructure связывает узкий порт `agent_core` с прикладным
`MemoryInboxService`: owner берётся из проверенного `request.user_id`, текст
проходит сканер C1 и санитайзер сервиса, лимит pending-заметок проверяет
репозиторий. Выключенная политика памяти — честный no-op, ошибка записи —
WARNING без текста заметки и без отмены run.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.agent_core.agents.middlewares.memory_flush import MemoryFlushRequest
    from src.application.memory_workspace.inbox import MemoryInboxService
    from src.application.memory_workspace.policy import FileMemoryPolicy

__all__ = ['MemoryInboxFlushAdapter']

_log = get_logger(__name__)


class MemoryInboxFlushAdapter:
    """Пишет компактную заметку flush в inbox владельца через `add_note`."""

    def __init__(
        self,
        *,
        inbox: MemoryInboxService | None = None,
        policy: FileMemoryPolicy | None = None,
    ) -> None:
        """Собрать адаптер на сервисе inbox и политике файловой памяти."""
        self._inbox = inbox
        self._policy = policy

    async def flush(self, request: MemoryFlushRequest) -> bool:
        """Записать заметку в inbox; сбой/выключенная память возвращают `False`."""
        if self._policy is not None and not self._policy.enabled:
            return False
        if self._inbox is None:
            return False
        user_id = request.user_id.strip() if isinstance(request.user_id, str) else ''
        note = request.note.strip() if isinstance(request.note, str) else ''
        if not user_id or not note:
            return False
        run_id = request.run_id.strip() if isinstance(request.run_id, str) and request.run_id.strip() else None
        try:
            await self._inbox.add_note(user_id, note, source_run_id=run_id)
        except InvalidCommandError as exc:
            _log.warning(
                'memory flush отклонён inbox',
                extra={
                    'event': 'memory_flush_rejected',
                    'user_id': user_id,
                    'run_id': run_id,
                    'error_type': type(exc).__name__,
                },
            )
            return False
        except Exception as exc:  # noqa: BLE001 - flush не должен ронять run
            _log.warning(
                'memory flush не записан в inbox',
                extra={
                    'event': 'memory_flush_failed',
                    'user_id': user_id,
                    'run_id': run_id,
                    'error_type': type(exc).__name__,
                },
            )
            return False
        return True
