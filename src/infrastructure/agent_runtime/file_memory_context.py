"""Pinned-контекст файловой памяти для `memory_context` в промпте хода.

Адаптер отдаёт executor'у объект с `to_json()`, `is_empty` и `manifest`:
непустое ядро `MEMORY.md` активной ревизии попадает в
`<memory_context trust_level="untrusted_data">`, а пустое/`read_paused`/
`disabled`/`unavailable` считается пустым контекстом (при возобновлении хода
старый блок аннулируется). Ошибки S3/PostgreSQL не отменяют ход.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.application.memory_workspace.dto import CoreMemoryStatus
from src.domain.security import Verdict, sanitize_untrusted_text, scan_text

if TYPE_CHECKING:
    from src.application.memory_workspace.service import MemoryWorkspaceService

__all__ = ['FileMemoryContext', 'build_file_memory_context_provider']

_log = logging.getLogger(__name__)

_CONTEXT_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class FileMemoryContext:
    """Ядро файловой памяти как pinned-контекст хода."""

    memory_revision: int | None
    memory_epoch: int | None
    degradation_status: str
    text: str
    truncated: bool = False

    @property
    def is_empty(self) -> bool:
        """Доставлять ли блок: нужен статус `ok` и непустой текст."""
        return self.degradation_status != CoreMemoryStatus.OK.value or not self.text.strip()

    @property
    def manifest(self) -> dict[str, Any]:
        """Безопасные метаданные для лога (без текста памяти)."""
        return {
            'memory_revision': self.memory_revision,
            'memory_epoch': self.memory_epoch,
            'degradation_status': self.degradation_status,
            'truncated': self.truncated,
            'chars': len(self.text),
        }

    def to_payload(self) -> dict[str, Any]:
        """Сериализуемый payload блока памяти."""
        revision = self.memory_revision
        epoch = self.memory_epoch
        reference = f'memory:rev{revision if revision is not None else "none"}'
        if epoch is not None:
            reference = f'{reference}:epoch{epoch}'
        return {
            'schema_version': _CONTEXT_SCHEMA_VERSION,
            'memory_revision': revision,
            'memory_epoch': epoch,
            'reference': reference,
            'degradation_status': self.degradation_status,
            'truncated': self.truncated,
            'text': self.text,
        }

    def to_json(self) -> str:
        """JSON для вставки в committed user prompt."""
        return json.dumps(self.to_payload(), ensure_ascii=False, sort_keys=True)


def build_file_memory_context_provider(service: MemoryWorkspaceService) -> Any:
    """Собрать async-провайдер pinned-контекста по `user_id`."""

    async def _provider(user_id: str) -> FileMemoryContext:
        return await _read_context(service, user_id)

    return _provider


async def _read_context(service: MemoryWorkspaceService, user_id: str) -> FileMemoryContext:
    """Собрать контекст ядра; сбой хранилища даёт пустой `unavailable` без исключения."""
    try:
        core = await service.get_core(user_id)
    except Exception as exc:  # noqa: BLE001 - сбой памяти не отменяет ход
        _log.error(
            'не удалось прочитать файловый контекст памяти',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        return FileMemoryContext(
            memory_revision=None,
            memory_epoch=None,
            degradation_status=CoreMemoryStatus.UNAVAILABLE.value,
            text='',
        )
    status = core.degradation_status.value
    if core.degradation_status is not CoreMemoryStatus.OK or not core.text.strip():
        return FileMemoryContext(
            memory_revision=core.active_revision,
            memory_epoch=None,
            degradation_status=status,
            text='',
            truncated=core.truncated,
        )
    scan = scan_text(core.text)
    if scan.verdict is not Verdict.ALLOW:
        _log.error(
            'ядро файловой памяти отклонено сканером',
            extra={
                'event': 'memory_injection_blocked',
                'user_id': user_id,
                'revision_id': core.active_revision,
                'verdict': scan.verdict.value,
                'rule_ids': list(scan.rule_ids),
                'score': scan.score,
                'error_type': 'InjectionBlocked',
            },
        )
        return FileMemoryContext(
            memory_revision=core.active_revision,
            memory_epoch=None,
            degradation_status=CoreMemoryStatus.UNAVAILABLE.value,
            text='',
            truncated=core.truncated,
        )
    text = sanitize_untrusted_text(core.text)
    epoch: int | None = None
    try:
        state = await service.get_state(user_id)
        epoch = state.memory_epoch
    except Exception as exc:  # noqa: BLE001 - эпоха необязательна, контекст остаётся полезным
        _log.warning(
            'эпоха файловой памяти недоступна при сборке контекста',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
        )
    return FileMemoryContext(
        memory_revision=core.active_revision,
        memory_epoch=epoch,
        degradation_status=status,
        text=text,
        truncated=core.truncated,
    )
