"""Subagent-only workers: code_worker, data_analyst, doc_analyst и их sandbox tools."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from deepagents.backends import StateBackend
from langchain_core.messages import AIMessage

import src.bootstrap.factories.agent_stack as agent_stack_module
from src.agent_core.agents.builders import build_middlewares_for_subagent_spec
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.middlewares.tool_policy import AgentToolPolicyMiddleware
from src.agent_core.agents.settings import (
    AgentRuntimeConfig,
    AgentSpec,
    AsyncSubAgentSpec,
)
from src.agent_core.registry import (
    ASSISTANT_ID,
    CODE_WORKER_AGENT_ID,
    CODE_WORKER_ID,
    CODE_WORKER_SUBAGENT,
    DATA_ANALYST_AGENT_ID,
    DATA_ANALYST_ID,
    DATA_ANALYST_SUBAGENT,
    DOC_ANALYST_AGENT_ID,
    DOC_ANALYST_ID,
    DOC_ANALYST_SUBAGENT,
    INTEGRATION_WORKER_AGENT_ID,
    INTEGRATION_WORKER_ID,
    AgentRegistry,
)
from src.bootstrap.factories.sandbox_workers import (
    build_sandbox_worker_subagents,
    with_sandbox_workers,
)
from src.bootstrap.tools.data_tools import build_data_analyst_tools
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.sandbox import SandboxConfig
from src.infrastructure.sandbox.factory import SandboxWorkspaceRuntime
from tests.support.container import build_test_container
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    import pytest


class _FakeExecBackend:
    """Фейковый sandbox backend: отдаёт заранее заданный результат runner-а."""

    def __init__(self, payload: dict[str, Any] | None = None, *, exit_code: int = 0) -> None:
        self.payload = payload or {
            'ok': True,
            'data': {'path': '/workspace/iris.csv', 'rows': 150, 'columns': []},
            'error_code': '',
            'message': '',
        }
        self.exit_code = exit_code
        self.calls: list[tuple[str, int | None]] = []

    def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
        self.calls.append((command, timeout))
        if self.exit_code != 0:
            return SimpleNamespace(output='VFS fallback: execute disabled', exit_code=self.exit_code)
        return SimpleNamespace(
            output='warning: pandas noise\n__SISYPHUS_DATA_RESULT__' + json.dumps(self.payload),
            exit_code=0,
        )


def _tools(backend: _FakeExecBackend) -> dict[str, Any]:
    return {
        tool.name: tool
        for tool in build_data_analyst_tools(
            backend=backend,
            workspace_dir='/workspace',
            timeout_sec=17,
        )
    }


async def test_data_tools_are_typed_and_return_sandbox_provenance() -> None:
    """Data-инструменты шлют base64-запрос в sandbox, таймаут и envelope untrusted_data."""
    backend = _FakeExecBackend()
    tools = _tools(backend)

    assert list(tools) == ['inspect_dataset', 'query_dataset', 'render_chart', 'export_table']
    result = await tools['inspect_dataset'].ainvoke({'path': 'iris.csv', 'sample_rows': 3})

    assert result['status'] == 'ok'
    assert result['provenance']['trust_level'] == 'untrusted_data'
    assert result['data']['rows'] == 150
    assert backend.calls[0][1] == 17
    command = backend.calls[0][0]
    assert 'python3 -c' in command
    assert 'iris.csv' not in command
    assert command.startswith('cd /workspace && ')


async def test_data_tools_reject_path_traversal_before_sandbox(caplog: pytest.LogCaptureFixture) -> None:
    """Выход из workspace отклоняется на хосте и не запускает sandbox-команду."""
    backend = _FakeExecBackend()
    tools = _tools(backend)

    with caplog.at_level('DEBUG', logger='src.bootstrap.tools.data_tools'):
        result = await tools['query_dataset'].ainvoke({'path': '../secret.csv', 'sql': 'SELECT * FROM dataset'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'invalid_argument'
    assert backend.calls == []
    assert any(record.levelname == 'DEBUG' and 'отклонил путь' in record.getMessage() for record in caplog.records)


async def test_data_tools_map_vfs_fallback_to_unavailable() -> None:
    """Если sandbox недоступен (VFS fallback), инструмент честно отвечает unavailable."""
    backend = _FakeExecBackend(exit_code=1)
    tools = _tools(backend)

    result = await tools['inspect_dataset'].ainvoke({'path': '/workspace/data.csv'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'unavailable'


async def test_data_tools_mask_runner_error_message_before_envelope() -> None:
    """Сообщение ошибки data-runner маскируется на хосте: email/DSN/ключ не уходят."""
    backend = _FakeExecBackend(
        {
            'ok': False,
            'data': {},
            'error_code': 'internal',
            'message': 'RuntimeError: ivan@example.com postgresql://u:secret@db/app sk-1234567890abcdef1234567890abcdef',
        }
    )
    tools = _tools(backend)

    result = await tools['inspect_dataset'].ainvoke({'path': '/workspace/data.csv'})

    assert result['status'] == 'error'
    assert 'ivan@example.com' not in str(result)
    assert 'secret@db' not in str(result)
    assert 'sk-1234567890abcdef' not in str(result)
    assert '<EMAIL>' in result['message']
    assert '<API_KEY>' in result['message']


async def test_chart_tool_exposes_artifact_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """render_chart возвращает artifact_ref из результата runner-а."""
    backend = _FakeExecBackend(
        {
            'ok': True,
            'data': {
                'path': '/workspace/chart.png',
                'artifact_ref': '/workspace/chart.png',
                'chart_type': 'bar',
                'rows_plotted': 3,
                'truncated': False,
            },
            'error_code': '',
            'message': '',
        }
    )
    tools = _tools(backend)

    result = await tools['render_chart'].ainvoke(
        {'path': 'iris.csv', 'output': 'chart.png', 'chart_type': 'bar', 'x': 'Name', 'y': 'PetalLength'}
    )

    assert result['status'] == 'ok'
    assert result['artifact_ref'] == '/workspace/chart.png'


def test_worker_specs_have_distinct_capabilities_and_tools() -> None:
    """code_worker умеет all+shell, data_analyst — файлы без shell и только data tools."""
    backend = _FakeExecBackend()
    workers = {worker.name: worker for worker in build_sandbox_worker_subagents(backend=backend)}
    code_tools = {tool.name for tool in workers[CODE_WORKER_AGENT_ID].tools}
    data_tools = {tool.name for tool in workers[DATA_ANALYST_AGENT_ID].tools}
    doc_tools = {tool.name for tool in workers[DOC_ANALYST_AGENT_ID].tools}
    all_bundled = {name for names in BUNDLES.values() for name in names}

    assert set(workers) == {CODE_WORKER_AGENT_ID, DATA_ANALYST_AGENT_ID, DOC_ANALYST_AGENT_ID}
    assert all(isinstance(worker, AsyncSubAgentSpec) for worker in workers.values())
    code = workers[CODE_WORKER_AGENT_ID]
    data = workers[DATA_ANALYST_AGENT_ID]
    doc = workers[DOC_ANALYST_AGENT_ID]
    assert (code.agent_type, code.workspace_access, code.update_strategy, code.deadline_sec) == (
        CODE_WORKER_ID,
        'exclusive',
        'enqueue',
        1800,
    )
    assert (data.agent_type, data.workspace_access, data.update_strategy, data.deadline_sec) == (
        DATA_ANALYST_ID,
        'artifacts',
        'interrupt',
        900,
    )
    assert (doc.agent_type, doc.workspace_access, doc.update_strategy, doc.deadline_sec) == (
        DOC_ANALYST_ID,
        'artifacts',
        'interrupt',
        900,
    )
    assert code.capabilities.filesystem_mode == 'all'
    assert code.capabilities.allow_shell_execute is True
    assert data.capabilities.filesystem_mode == 'all'
    assert data.capabilities.allow_shell_execute is False
    assert doc.capabilities.filesystem_mode == 'all'
    assert doc.capabilities.allow_shell_execute is False
    for worker in (code, data, doc):
        assert worker.capabilities.model_call_limit == 30
        assert worker.capabilities.tool_call_limit == 25
        assert worker.capabilities.allow_user_mcp is False
        assert worker.capabilities.interrupt_on == {}
        assert worker.allowed_roles == ('system',)
        assert worker.metadata.get('system_only') is True
    assert code_tools == {'run_playwright'}
    assert data_tools == {'inspect_dataset', 'query_dataset', 'render_chart', 'export_table'}
    assert doc_tools == {'extract_document_text', 'search_document'}
    assert (code_tools | data_tools | doc_tools).isdisjoint(all_bundled)
    assert set(code.sandbox_side_effect_tools) == {'execute'}
    assert set(data.sandbox_side_effect_tools) == {'render_chart', 'export_table'}
    assert doc.sandbox_side_effect_tools == ()
    assert {'render_chart', 'export_table', 'execute'} <= set(data.capabilities.side_effect_tools)
    assert DATA_ANALYST_SUBAGENT.tools == ()
    assert DOC_ANALYST_SUBAGENT.tools == ()
    assert CODE_WORKER_SUBAGENT.tools == ()


def test_worker_middleware_honors_allow_shell_execute() -> None:
    """Tool policy скрывает execute у аналитиков, но не у code_worker."""
    code_stack = build_middlewares_for_subagent_spec(CODE_WORKER_SUBAGENT)
    data_stack = build_middlewares_for_subagent_spec(DATA_ANALYST_SUBAGENT)
    doc_stack = build_middlewares_for_subagent_spec(DOC_ANALYST_SUBAGENT)

    assert not any(isinstance(item, AgentToolPolicyMiddleware) for item in code_stack)
    for stack in (data_stack, doc_stack):
        policy = next(item for item in stack if isinstance(item, AgentToolPolicyMiddleware))
        assert 'execute' in policy.excluded_tools
        assert 'write_file' not in policy.excluded_tools


def test_with_sandbox_workers_adds_without_duplicating() -> None:
    """Повторное подключение воркеров не дублирует async-субагентов."""
    spec = AgentSpec(name='demo', system_prompt='Ты агент.')
    workers = build_sandbox_worker_subagents(backend=_FakeExecBackend())

    first = with_sandbox_workers(spec, workers)
    second = with_sandbox_workers(first, workers)

    assert [worker.agent_type for worker in second.capabilities.async_subagents] == [
        CODE_WORKER_ID,
        DATA_ANALYST_ID,
        DOC_ANALYST_ID,
    ]


def test_composition_root_attaches_workers_only_when_sandbox_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """При активном sandbox продуктовые спеки получают async-воркеров, а main bundle не меняется."""
    config = SandboxConfig(enabled=True)
    monkeypatch.setattr(SandboxConfig, 'load', classmethod(lambda cls, **_kwargs: config))
    runtime = SandboxWorkspaceRuntime(backend=StateBackend(), provider=None, degraded=False, reason='enabled')
    monkeypatch.setattr(agent_stack_module, 'build_sandbox_workspace', lambda *_args, **_kwargs: runtime)
    monkeypatch.setattr(agent_stack_module, 'set_shell_execute_allowed', lambda _enabled: False)

    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec(ASSISTANT_ID)
    async_workers = {worker.agent_type: worker for worker in spec.capabilities.async_subagents}

    assert set(async_workers) == {CODE_WORKER_ID, DATA_ANALYST_ID, DOC_ANALYST_ID}
    assert spec.capabilities.pre_action_review is None
    assert spec.capabilities.pre_action_reviewers == ()
    assert {tool.name for tool in async_workers[DATA_ANALYST_ID].tools} == {
        'inspect_dataset',
        'query_dataset',
        'render_chart',
        'export_table',
    }
    assert {tool.name for tool in async_workers[DOC_ANALYST_ID].tools} == {
        'extract_document_text',
        'search_document',
    }
    assert {tool.name for tool in spec.tools} == set(BUNDLES[ASSISTANT_ID])
    assert all(worker.backend is not None for worker in async_workers.values())
    for agent_id in (CODE_WORKER_AGENT_ID, DATA_ANALYST_AGENT_ID, DOC_ANALYST_AGENT_ID):
        registered = container.registry.get_spec(agent_id)
        assert isinstance(registered, AsyncSubAgentSpec)
        assert registered.allowed_roles == ('system',)
        assert any(
            getattr(item, 'name', '') == 'AnthropicPromptCachingMiddleware'
            for item in registered.capabilities.extra_middleware
        )
    assert all(
        spec_item.name not in {CODE_WORKER_AGENT_ID, DATA_ANALYST_AGENT_ID, DOC_ANALYST_AGENT_ID}
        for spec_item in container.registry.allowed_specs(user_role='user')
    )
    research = container.registry.get_spec('research_assistant')
    speculative = container.registry.get_spec('speculative_fork_assistant')
    assert research.capabilities.async_subagents == ()
    assert speculative.capabilities.async_subagents == ()
    assert container.registry.get_spec('memory_curator').capabilities.async_subagents == ()
    assert container.registry.get_spec('skill_curator').capabilities.async_subagents == ()
    assert container.subagent_task_wiring is not None
    assert container.registry.middleware_deps is not None
    assert container.registry.middleware_deps.subagent_tasks is container.subagent_task_wiring.port


async def test_sandbox_composition_builds_async_product_and_worker_graphs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Продукт с sandbox собирает async-граф с портом, а root-воркер — в sync."""
    config = SandboxConfig(enabled=True)
    monkeypatch.setattr(SandboxConfig, 'load', classmethod(lambda cls, **_kwargs: config))
    runtime = SandboxWorkspaceRuntime(backend=StateBackend(), provider=None, degraded=False, reason='enabled')
    monkeypatch.setattr(agent_stack_module, 'build_sandbox_workspace', lambda *_args, **_kwargs: runtime)
    monkeypatch.setattr(agent_stack_module, 'set_shell_execute_allowed', lambda _enabled: False)
    container = build_test_container(registry=AgentRegistry())
    agent_spec = container.registry.get_spec(ASSISTANT_ID)
    assert container.registry.middleware_deps is not None

    agent_handle = await build_agent(
        agent_spec,
        config=AgentRuntimeConfig(checkpoint_durability='sync'),
        model=ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')])),
        deps=container.registry.middleware_deps,
        tracing=False,
    )
    worker_handle = await container.registry.get_handle(
        CODE_WORKER_AGENT_ID,
        model=ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')])),
        tracing=False,
    )

    assert 'DurableSubAgentMiddleware' in agent_handle.middleware
    assert 'SubAgentMiddleware' not in agent_handle.middleware
    assert agent_handle.requires_sync_checkpoint is True
    assert worker_handle.checkpoint_durability == 'sync'
    assert worker_handle.requires_sync_checkpoint is True


def test_composition_root_has_no_async_workers_without_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный sandbox сохраняет поведение по умолчанию: async-воркеров нет."""
    config = SandboxConfig(enabled=False)
    monkeypatch.setattr(SandboxConfig, 'load', classmethod(lambda cls, **_kwargs: config))
    runtime = SandboxWorkspaceRuntime(backend=None, provider=None, degraded=False, reason='disabled')
    monkeypatch.setattr(agent_stack_module, 'build_sandbox_workspace', lambda *_args, **_kwargs: runtime)

    container = build_test_container(registry=AgentRegistry())
    spec = container.registry.get_spec(ASSISTANT_ID)

    assert spec.capabilities.async_subagents == ()
    assert CODE_WORKER_AGENT_ID not in container.registry.names()


def test_integration_worker_is_benchmark_only_and_has_shell() -> None:
    """integration_worker подключается только по флагу wrapper-а и умеет shell."""
    default_types = {worker.agent_type for worker in build_sandbox_worker_subagents(backend=_FakeExecBackend())}
    benchmark_workers = {
        worker.agent_type: worker
        for worker in build_sandbox_worker_subagents(backend=_FakeExecBackend(), include_integration=True)
    }

    assert INTEGRATION_WORKER_ID not in default_types
    assert INTEGRATION_WORKER_ID in benchmark_workers
    integration = benchmark_workers[INTEGRATION_WORKER_ID]
    assert isinstance(integration, AsyncSubAgentSpec)
    assert integration.name == INTEGRATION_WORKER_AGENT_ID
    assert integration.capabilities.allow_shell_execute is True
    assert integration.workspace_access == 'exclusive'
    assert integration.update_strategy == 'enqueue'
    assert integration.tools == ()
