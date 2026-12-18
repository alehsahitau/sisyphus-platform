"""Сборка subagent-only инструментов и подключение sandbox-воркеров к спекам."""

from __future__ import annotations

from typing import TYPE_CHECKING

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

    from src.agent_core.agents.settings import AgentSpec, SubAgentSpec
    from src.bootstrap.tools.sandbox_runner import _ExecBackend

__all__ = ['build_sandbox_worker_subagents', 'with_sandbox_workers']


def _with_side_effects(spec: SubAgentSpec) -> SubAgentSpec:
    """Передать воркеру глобальную классификацию side-effect инструментов."""
    side_effects = tuple(sorted(side_effect_tool_names()))
    capabilities = spec.capabilities.model_copy(update={'side_effect_tools': side_effects})
    return spec.model_copy(update={'capabilities': capabilities})


def build_sandbox_worker_subagents(
    *,
    backend: _ExecBackend,
    workspace_dir: str = '/workspace',
    timeout_sec: int = 60,
    include_integration: bool = False,
) -> tuple[SubAgentSpec, ...]:
    """Собрать sandbox-воркеров с их typed-tools.

    `integration_worker` с CLI-шимами `gws`/`gh` добавляется только
    benchmark-wrapper-ом (`include_integration=True`), чтобы не давать
    продуктовым агентам фиктивные интеграции.
    """
    browser_tools = build_browser_tools(backend=backend, workspace_dir=workspace_dir)
    code_worker = CODE_WORKER_SUBAGENT.model_copy(update={'tools': tuple(browser_tools)})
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
    data_analyst = DATA_ANALYST_SUBAGENT.model_copy(update={'tools': tuple(data_tools)})
    doc_analyst = DOC_ANALYST_SUBAGENT.model_copy(update={'tools': tuple(doc_tools)})
    workers: list[SubAgentSpec] = [
        _with_side_effects(code_worker),
        _with_side_effects(data_analyst),
        _with_side_effects(doc_analyst),
    ]
    if include_integration:
        workers.append(_with_side_effects(INTEGRATION_WORKER_SUBAGENT))
    return tuple(workers)


def with_sandbox_workers(spec: AgentSpec, workers: Sequence[SubAgentSpec]) -> AgentSpec:
    """Добавить sandbox-воркеры к копии спеки, не дублируя существующие имена."""
    existing = {sub.name for sub in spec.capabilities.subagents}
    additions = tuple(worker for worker in workers if worker.name not in existing)
    if not additions:
        return spec
    capabilities = spec.capabilities.model_copy(update={'subagents': (*spec.capabilities.subagents, *additions)})
    return spec.model_copy(update={'capabilities': capabilities})
