"""Общие контракты sandbox-провайдеров, ошибок, инвентаризации и workspace-ключей."""

from __future__ import annotations

import hashlib
import posixpath
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

__all__ = [
    'CleanupReport',
    'SandboxOwnershipError',
    'SandboxPolicyError',
    'SandboxQuotaExceededError',
    'SandboxUnavailableError',
    'WorkspaceInventoryItem',
    'WorkspaceKey',
    'WorkspaceProvider',
    'normalize_workspace_path',
]


class SandboxUnavailableError(RuntimeError):
    """Провайдер sandbox недоступен или не смог создать workspace."""


class SandboxPolicyError(SandboxUnavailableError):
    """Нарушена политика безопасности/изоляции песочницы (fail-closed)."""


class SandboxOwnershipError(PermissionError):
    """Попытка доступа к workspace другого владельца (cross-tenant violation)."""


class SandboxQuotaExceededError(SandboxUnavailableError):
    """Превышена квота активных workspace пользователя или провайдера."""


_DEEPAGENTS_EDIT_TMP_RE = re.compile(r'^\.deepagents_edit_[A-Za-z0-9._-]+$')


def normalize_workspace_path(
    path: str,
    workspace_dir: str,
    *,
    allow_deepagents_tmp: bool = False,
) -> str | None:
    """Нормализовать POSIX-путь и проверить, что он лежит строго внутри `workspace_dir`.

    Отклоняет относительные пути, выход через `..`, сам корень `workspace_dir`
    (как цель файлового upload/download) и нулевые байты. При
    `allow_deepagents_tmp=True` дополнительно допускается ровно один уровень
    временных файлов редактирования deepagents `/tmp/.deepagents_edit_<id>`.
    """
    if not path or '\x00' in path or '\\' in path or not path.startswith('/'):
        return None
    root = posixpath.normpath(workspace_dir).rstrip('/')
    if not root or root == '/':
        return None
    normalized = posixpath.normpath(path)
    if normalized != root and normalized.startswith(f'{root}/'):
        return normalized
    if allow_deepagents_tmp:
        parent, name = posixpath.split(normalized)
        if parent == '/tmp' and _DEEPAGENTS_EDIT_TMP_RE.match(name):  # noqa: S108 - путь внутри tmpfs контейнера
            return normalized
    return None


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


@dataclass(frozen=True, slots=True)
class WorkspaceInventoryItem:
    """Запись инвентаризации управляемого workspace без сырых ID и PII."""

    name: str
    provider: str
    conversation_hash: str
    user_hash: str
    running: bool
    created_at: int | None
    expires_at: int | None
    expired: bool


@dataclass(frozen=True, slots=True)
class CleanupReport:
    """Итог детерминированной очистки истёкших workspace."""

    provider: str
    removed_containers: int = 0
    removed_volumes: int = 0
    active_remaining: int = 0
    errors: tuple[str, ...] = ()

    @property
    def removed_total(self) -> int:
        """Общее число удалённых объектов."""
        return self.removed_containers + self.removed_volumes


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
