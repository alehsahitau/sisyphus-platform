"""Общие контракты sandbox-провайдеров и workspace-ключей."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

__all__ = ['SandboxUnavailableError', 'WorkspaceKey', 'WorkspaceProvider']


class SandboxUnavailableError(RuntimeError):
    """Провайдер sandbox недоступен или не смог создать workspace."""


@dataclass(frozen=True, slots=True)
class WorkspaceKey:
    """Стабильный ключ постоянного workspace разговора.

    В имена контейнеров/метки попадают только хеши: сырой `conversation_id`
    или `user_id` не должен утекать в Docker metadata/логи провайдера.
    """

    conversation_id: str
    user_id: str = ''

    @property
    def conversation_hash(self) -> str:
        """Короткий стабильный хеш разговора."""
        return hashlib.sha256(self.conversation_id.encode('utf-8')).hexdigest()[:16]

    @property
    def user_hash(self) -> str:
        """Короткий стабильный хеш владельца (пустая строка без user_id)."""
        if not self.user_id:
            return ''
        return hashlib.sha256(self.user_id.encode('utf-8')).hexdigest()[:16]


class WorkspaceProvider(Protocol):
    """Провайдер материализованных workspace-песочниц."""

    @property
    def name(self) -> str:
        """Имя провайдера для логов и метаданных."""
        ...

    def probe(self) -> None:
        """Проверить готовность провайдера; ошибка — `SandboxUnavailableError`."""
        ...

    def ensure(self, key: WorkspaceKey) -> BackendProtocol:
        """Создать или переподключить workspace разговора."""
        ...

    def remove(self, key: WorkspaceKey) -> bool:
        """Удалить workspace разговора (идемпотентно)."""
        ...

    def remove_user(self, user_id: str) -> int:
        """Удалить все workspace-ы владельца; вернуть число удалённых."""
        ...
