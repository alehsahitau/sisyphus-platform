"""Опциональный sandbox-workspace для deepagents: Docker/E2B + VFS degradation."""

from src.infrastructure.sandbox.context import WorkspaceContext, current_workspace, workspace_scope
from src.infrastructure.sandbox.contracts import (
    CleanupReport,
    SandboxOwnershipError,
    SandboxPolicyError,
    SandboxQuotaExceededError,
    SandboxUnavailableError,
    WorkspaceInventoryItem,
    WorkspaceKey,
    WorkspaceProvider,
    normalize_workspace_path,
)
from src.infrastructure.sandbox.factory import (
    SandboxCleanupService,
    SandboxWorkspaceRuntime,
    build_sandbox_workspace,
    make_workspace_provider,
)
from src.infrastructure.sandbox.readiness import (
    TRUSTED_ISOLATION_RUNTIMES,
    ReadinessStatus,
    SandboxReadinessCheck,
    SandboxReadinessReport,
    evaluate_production_readiness,
    is_digest_pinned_image,
    sandbox_config_from_env_for_readiness,
)
from src.infrastructure.sandbox.routing import SandboxWorkspaceBackend
from src.infrastructure.sandbox.settings import SandboxConfig, SandboxProviderKind, parse_memory_limit_bytes
from src.infrastructure.sandbox.task_scope import (
    TaskScope,
    TaskScopeError,
    bind_task_scope,
    current_task_scope,
    task_scope,
)
from src.infrastructure.sandbox.workspace_guard import (
    InMemoryWorkspaceWriteGuard,
    PinnedWorkspaceWriteGuard,
    WorkspaceWriteGuardPort,
    bind_workspace_write_guard,
    current_workspace_write_guard,
)

__all__ = [
    'TRUSTED_ISOLATION_RUNTIMES',
    'CleanupReport',
    'ReadinessStatus',
    'SandboxCleanupService',
    'SandboxConfig',
    'SandboxOwnershipError',
    'SandboxPolicyError',
    'SandboxProviderKind',
    'SandboxQuotaExceededError',
    'SandboxReadinessCheck',
    'SandboxReadinessReport',
    'SandboxUnavailableError',
    'SandboxWorkspaceBackend',
    'SandboxWorkspaceRuntime',
    'TaskScope',
    'TaskScopeError',
    'WorkspaceContext',
    'WorkspaceInventoryItem',
    'WorkspaceKey',
    'WorkspaceProvider',
    'WorkspaceWriteGuardPort',
    'bind_task_scope',
    'bind_workspace_write_guard',
    'build_sandbox_workspace',
    'current_task_scope',
    'current_workspace',
    'current_workspace_write_guard',
    'evaluate_production_readiness',
    'is_digest_pinned_image',
    'make_workspace_provider',
    'normalize_workspace_path',
    'parse_memory_limit_bytes',
    'sandbox_config_from_env_for_readiness',
    'task_scope',
    'workspace_scope',
]
