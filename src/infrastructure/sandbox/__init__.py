"""Опциональный sandbox-workspace для deepagents: Docker/E2B + VFS degradation."""

from src.infrastructure.sandbox.context import WorkspaceContext, current_workspace, workspace_scope
from src.infrastructure.sandbox.contracts import SandboxUnavailableError, WorkspaceKey, WorkspaceProvider
from src.infrastructure.sandbox.factory import (
    SandboxCleanupService,
    SandboxWorkspaceRuntime,
    build_sandbox_workspace,
    make_workspace_provider,
)
from src.infrastructure.sandbox.routing import SandboxWorkspaceBackend
from src.infrastructure.sandbox.settings import SandboxConfig, SandboxProviderKind

__all__ = [
    'SandboxCleanupService',
    'SandboxConfig',
    'SandboxProviderKind',
    'SandboxUnavailableError',
    'SandboxWorkspaceBackend',
    'SandboxWorkspaceRuntime',
    'WorkspaceContext',
    'WorkspaceKey',
    'WorkspaceProvider',
    'build_sandbox_workspace',
    'current_workspace',
    'make_workspace_provider',
    'workspace_scope',
]
