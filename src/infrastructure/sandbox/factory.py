"""Сборка sandbox-workspace с graceful degradation и cleanup-сервисом."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.infrastructure.config.app_config import repo_root
from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.contracts import (
    CleanupReport,
    SandboxPolicyError,
    SandboxUnavailableError,
    WorkspaceKey,
)
from src.infrastructure.sandbox.docker import DockerCli, DockerWorkspaceProvider
from src.infrastructure.sandbox.e2b import E2BWorkspaceProvider
from src.infrastructure.sandbox.routing import SandboxWorkspaceBackend
from src.infrastructure.sandbox.settings import SandboxConfig, SandboxProviderKind

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

    from src.infrastructure.sandbox.contracts import WorkspaceProvider

_log = get_logger(__name__)

__all__ = [
    'SandboxCleanupService',
    'SandboxWorkspaceRuntime',
    'build_sandbox_workspace',
    'make_workspace_provider',
]


@dataclass(frozen=True, slots=True)
class SandboxWorkspaceRuntime:
    """Результат сборки sandbox-контура для composition root."""

    backend: BackendProtocol | None
    provider: WorkspaceProvider | None
    degraded: bool = False
    reason: str = ''


def make_workspace_provider(
    config: SandboxConfig,
    *,
    docker: DockerCli | None = None,
) -> WorkspaceProvider:
    """Собрать провайдер по конфигу без сетевого probe.

    Args:
        config: Валидированная конфигурация sandbox.
        docker: Тестовая/явная обёртка Docker CLI.

    Returns:
        Docker- или E2B-провайдер.
    """
    if config.provider == SandboxProviderKind.E2B:
        state_file = repo_root() / config.state_dir / 'e2b-sessions.json'
        return E2BWorkspaceProvider(
            api_key=config.e2b_api_key.get_secret_value(),
            template=config.e2b_template.strip(),
            timeout_sec=config.e2b_timeout_sec,
            workspace_dir=config.workspace_dir,
            command_timeout_sec=config.command_timeout_sec,
            max_output_bytes=config.max_output_bytes,
            state_file=state_file,
            workspace_ttl_sec=config.workspace_ttl_sec,
            max_workspaces_per_user=config.max_workspaces_per_user,
            max_total_workspaces=config.max_total_workspaces,
            max_file_bytes=config.max_file_bytes,
        )
    docker_cli = docker or DockerCli(binary=config.docker_bin)
    return DockerWorkspaceProvider(
        image=config.image,
        container_prefix=config.container_prefix,
        workspace_dir=config.workspace_dir,
        command_timeout_sec=config.command_timeout_sec,
        max_output_bytes=config.max_output_bytes,
        memory_limit=config.memory_limit,
        cpu_limit=config.cpu_limit,
        pids_limit=config.pids_limit,
        tmpfs_size_mb=config.tmpfs_size_mb,
        workspace_ttl_sec=config.workspace_ttl_sec,
        max_workspaces_per_user=config.max_workspaces_per_user,
        max_total_workspaces=config.max_total_workspaces,
        max_file_bytes=config.max_file_bytes,
        docker_runtime=config.docker_runtime,
        docker=docker_cli,
    )


def build_sandbox_workspace(
    config: SandboxConfig | None = None,
    *,
    provider: WorkspaceProvider | None = None,
) -> SandboxWorkspaceRuntime:
    """Собрать routing-backend, если sandbox включён и доступен.

    В production включённый sandbox всегда отклоняется fail-closed (даже если
    инстанс `SandboxConfig` создан в обход `check_invariants`). При выключенном
    флаге возвращается `backend=None`. При недоступном провайдере вне prod и
    `fallback_to_vfs=True` возвращается деградировавший runtime без backend:
    скиллы и VFS продолжают работать, причина остаётся в логе и `reason`.
    """
    cfg = config or SandboxConfig.load()
    if not cfg.enabled:
        return SandboxWorkspaceRuntime(backend=None, provider=None, degraded=False, reason='disabled')
    if cfg.is_production:
        raise SandboxPolicyError(
            'SANDBOX_ENABLED запрещён в production (fail-closed): подтверждённый isolated runtime не развёрнут'
        )
    try:
        active_provider = provider or make_workspace_provider(cfg)
        active_provider.probe()
    except Exception as exc:
        if not cfg.fallback_to_vfs:
            if isinstance(exc, SandboxUnavailableError):
                raise
            raise SandboxUnavailableError(f'sandbox недоступен: {type(exc).__name__}') from exc
        reason = f'{type(exc).__name__}: {exc}'
        _log.warning(
            'sandbox недоступен: сборка продолжает работу в VFS-режиме со скиллами',
            extra={'provider': cfg.provider.value, 'error_type': type(exc).__name__},
        )
        return SandboxWorkspaceRuntime(backend=None, provider=None, degraded=True, reason=reason)
    backend = SandboxWorkspaceBackend(active_provider, fallback_enabled=cfg.fallback_to_vfs)
    _log.info('sandbox-workspace включён', extra={'provider': cfg.provider.value})
    return SandboxWorkspaceRuntime(backend=backend, provider=active_provider, degraded=False, reason='enabled')


class SandboxCleanupService:
    """Async-обёртка удаления workspace-ов при удалении аккаунта и TTL-очистке."""

    def __init__(self, provider: WorkspaceProvider) -> None:
        """Привязать провайдер."""
        self._provider = provider

    async def delete_user_workspaces(self, user_id: str) -> int:
        """Удалить все workspace-ы владельца в рабочем потоке."""
        return await asyncio.to_thread(self._provider.remove_user, user_id)

    async def delete_workspace(self, conversation_id: str, *, user_id: str = '') -> bool:
        """Удалить workspace разговора в рабочем потоке."""
        return await asyncio.to_thread(self._provider.remove, WorkspaceKey(conversation_id, user_id))

    async def reap_expired_workspaces(self) -> CleanupReport:
        """Удалить истёкшие по TTL workspace в рабочем потоке."""
        reaper = getattr(self._provider, 'reap_expired', None)
        if not callable(reaper):
            return CleanupReport(provider=self._provider.name)
        report = await asyncio.to_thread(reaper)
        return report if isinstance(report, CleanupReport) else CleanupReport(provider=self._provider.name)
