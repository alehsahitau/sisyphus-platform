"""Сборка subagent-only инструментов и подключение sandbox-воркеров к спекам.

Воркеры описаны `AsyncSubAgentSpec` и исполняются durable-запусками `app.runs`.
Composition root передаёт им workspace backend, typed-tools и классификацию
side-effect инструментов; `with_sandbox_workers` монтирует только async-воркеры.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.registry.workers import (
    CODE_WORKER_SUBAGENT,
    DATA_ANALYST_SUBAGENT,
    DOC_ANALYST_SUBAGENT,
    INTEGRATION_WORKER_SUBAGENT,
)
from src.bootstrap.tools.browser_tools import build_browser_tools
from src.bootstrap.tools.data_tools import build_data_analyst_tools
from src.bootstrap.tools.doc_tools import build_doc_analyst_tools
from src.bootstrap.tools.tool_catalog import side_effect_tool_names

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import BackendProtocol

    from src.agent_core.agents.settings import AgentSpec, AsyncSubAgentSpec
    from src.bootstrap.tools.sandbox_runner import _ExecBackend

__all__ = [
    'SANDBOX_SIDE_EFFECT_TOOLS',
    'build_sandbox_worker_subagents',
    'with_sandbox_workers',
]

#: Side-effect инструменты, которые пишут только внутри sandbox-задачи:
#: классификация остаётся side-effect, но `AsyncSubAgentSpec` разрешает их явным allow-list.
SANDBOX_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset({'execute', 'render_chart', 'export_table'})


def _with_side_effects(spec: AsyncSubAgentSpec) -> AsyncSubAgentSpec:
    """Передать воркеру классификацию side-effect инструментов из composition root."""
    side_effects = tuple(sorted(side_effect_tool_names()))
    capabilities = spec.capabilities.model_copy(update={'side_effect_tools': side_effects})
    tool_names = {str(getattr(tool, 'name', '') or '') for tool in spec.tools}
    allowed = set(SANDBOX_SIDE_EFFECT_TOOLS & tool_names)
    if spec.capabilities.allow_shell_execute:
        allowed.add('execute')
    return spec.model_copy(
        update={
            'capabilities': capabilities,
            'sandbox_side_effect_tools': tuple(sorted(allowed)),
        }
    )


def build_sandbox_worker_subagents(
    *,
    backend: _ExecBackend,
    workspace_dir: str = '/workspace',
    timeout_sec: int = 60,
    include_integration: bool = False,
    agent_backend: BackendProtocol | None = None,
) -> tuple[AsyncSubAgentSpec, ...]:
    """Собрать sandbox-воркеров с их typed-tools.

    `integration_worker` с CLI-шимами `gws`/`gh` добавляется только
    benchmark-wrapper-ом (`include_integration=True`), чтобы не давать
    продуктовым агентам фиктивные интеграции.

    Args:
        backend: Исполнительный backend для typed-tools (shell/browser/data/doc).
        workspace_dir: Корень workspace в sandbox.
        timeout_sec: Таймаут команд sandbox.
        include_integration: Добавить benchmark-only `integration_worker`.
        agent_backend: Файловый backend самого графа воркера (composite с
            `/skills/`); при `None` остаётся значение спеки.
    """
    browser_tools = build_browser_tools(backend=backend, workspace_dir=workspace_dir)
    data_tools = build_data_analyst_tools(
        backend=backend,
        workspace_dir=workspace_dir,
        timeout_sec=timeout_sec,
    )
    doc_tools = build_doc_analyst_tools(
        backend=backend,
        workspace_dir=workspace_dir,
        timeout_sec=timeout_sec,
    )

    def _with_backend(spec: AsyncSubAgentSpec, tools: tuple[Any, ...] = ()) -> AsyncSubAgentSpec:
        updates: dict[str, Any] = {'tools': tuple(tools)}
        if agent_backend is not None:
            updates['backend'] = agent_backend
        return spec.model_copy(update=updates)

    code_worker = _with_backend(CODE_WORKER_SUBAGENT, tuple(browser_tools))
    data_analyst = _with_backend(DATA_ANALYST_SUBAGENT, tuple(data_tools))
    doc_analyst = _with_backend(DOC_ANALYST_SUBAGENT, tuple(doc_tools))
    workers: list[AsyncSubAgentSpec] = [
        _with_side_effects(code_worker),
        _with_side_effects(data_analyst),
        _with_side_effects(doc_analyst),
    ]
    if include_integration:
        workers.append(_with_side_effects(_with_backend(INTEGRATION_WORKER_SUBAGENT)))
    return tuple(workers)


def with_sandbox_workers(
    spec: AgentSpec,
    workers: Sequence[AsyncSubAgentSpec],
) -> AgentSpec:
    """Добавить sandbox-воркеры к копии спеки, не дублируя существующих.

    Воркеры монтируются в `capabilities.async_subagents` (контур фонового
    делегирования); повторный вызов с теми же типами идемпотентен.
    """
    if not workers:
        return spec
    capabilities = spec.capabilities
    existing_types = {item.agent_type for item in capabilities.async_subagents}
    additions = tuple(worker for worker in workers if worker.agent_type not in existing_types)
    if not additions:
        return spec
    updated = capabilities.model_copy(update={'async_subagents': (*capabilities.async_subagents, *additions)})
    return spec.model_copy(update={'capabilities': updated})
