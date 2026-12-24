"""Контракт внутреннего in-process MCP-шлюза платформы."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.runnables import RunnableConfig  # noqa: TC002 - нужен в runtime для схемы инструмента
from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from src.agent_core.mcp.internal import (
    INTERNAL_MCP_SERVER,
    InternalMCPAccessDeniedError,
    InternalMCPClosedError,
    InternalMCPDuplicateToolError,
    InternalMCPGateway,
    InternalMCPPolicyError,
    InternalMCPUnknownToolError,
    internal_mcp_tool_metadata,
    is_internal_mcp_tool,
)
from src.bootstrap.factories.internal_mcp import register_support_tools

_ROOT = Path(__file__).resolve().parents[3]
_INTERNAL_MODULE = _ROOT / 'src/agent_core/mcp/internal.py'


class _Args(BaseModel):
    """Аргументы тестового инструмента."""

    section: str = 'summary'


def _source_tool(
    *,
    name: str = 'propose_memory_note',
    seen: list[dict[str, Any]] | None = None,
    fail: Exception | None = None,
) -> StructuredTool:
    """Собрать исходный инструмент, читающий скрытый `RunnableConfig`."""
    calls = seen if seen is not None else []

    async def _invoke(config: RunnableConfig, section: str = 'summary') -> dict[str, Any] | str:
        configurable = config.get('configurable') if isinstance(config, dict) else {}
        calls.append({'section': section, 'configurable': dict(configurable or {})})
        if fail is not None:
            raise fail
        if name == 'text_tool':
            return f'plain:{section}'
        return {
            'status': 'ok',
            'data': {'section': section, 'user_id': (configurable or {}).get('user_id')},
            'error_code': None,
        }

    return StructuredTool.from_function(
        coroutine=_invoke,
        name=name,
        description=f'Инструмент {name}.',
        args_schema=_Args,
    )


def _gateway_with_scope(
    *tools: StructuredTool,
    agent: str = 'assistant',
) -> InternalMCPGateway:
    gateway = InternalMCPGateway()
    gateway.register_tools(tools)
    gateway.register_scope(agent, [tool.name for tool in tools])
    return gateway


@pytest.mark.parametrize('name', ['assistant', 'support_assistant', 'research_assistant'])
def test_canonical_tool_names_have_no_mcp_prefix(name: str) -> None:
    """Канонические имена сохраняются как есть, без `mcp__server__`."""
    tool = _source_tool()
    gateway = _gateway_with_scope(tool, agent=name)

    [wrapper] = gateway.tools_for(name)

    assert wrapper.name == tool.name == 'propose_memory_note'
    assert not wrapper.name.startswith('mcp__')


def test_duplicate_registration_is_build_error() -> None:
    """Два инструмента с одним именем нельзя зарегистрировать в шлюзе."""
    gateway = InternalMCPGateway()
    gateway.register_tool(_source_tool())

    with pytest.raises(InternalMCPDuplicateToolError, match='propose_memory_note'):
        gateway.register_tool(_source_tool())


def test_scope_is_immutable_and_unknown_tool_rejected() -> None:
    """Scope фиксируется сборкой спеки; неизвестный инструмент в scope — ошибка."""
    tool = _source_tool()
    gateway = _gateway_with_scope(tool)

    with pytest.raises(InternalMCPPolicyError, match='уже зарегистрирован'):
        gateway.register_scope('assistant', ['propose_memory_note'])
    with pytest.raises(InternalMCPUnknownToolError, match='ghost'):
        gateway.register_scope('other-agent', ['ghost'])


def test_wrapper_metadata_marks_internal_mcp_not_external() -> None:
    """Обёртки несут маркер внутреннего шлюза, отличимый от внешнего MCP."""
    wrapper = _gateway_with_scope(_source_tool()).tools_for('assistant')[0]

    assert wrapper.metadata == internal_mcp_tool_metadata()
    assert wrapper.metadata == {'mcp': {'server': INTERNAL_MCP_SERVER, 'internal': True}}
    assert is_internal_mcp_tool(wrapper) is True
    assert is_internal_mcp_tool(_source_tool()) is False


def test_deferred_flag_is_not_mutating_source() -> None:
    """Пометка `defer_loading` живёт на представлении агента, не на исходном инструменте."""
    tool = _source_tool()
    gateway = _gateway_with_scope(tool)

    deferred = gateway.tools_for('assistant', deferred=True)[0]
    plain = gateway.tools_for('assistant')[0]

    assert (deferred.extras or {}).get('defer_loading') is True
    assert (plain.extras or {}).get('defer_loading') is None
    assert tool.extras is None


async def test_wrapper_passes_hidden_runnable_config_to_source() -> None:
    """Скрытый `RunnableConfig` не в JSON Schema, но доходит до исходного инструмента."""
    seen: list[dict[str, Any]] = []
    source = _source_tool(seen=seen)
    wrapper = _gateway_with_scope(source).tools_for('assistant')[0]

    assert 'config' not in wrapper.args
    assert set(wrapper.args) == {'section'}

    result = await wrapper.ainvoke(
        {'section': 'experience'},
        config={'configurable': {'user_id': 'usr_1', 'run_id': 'run_1', 'thread_id': 'thread_1'}},
    )

    payload = json.loads(str(result))
    assert payload['status'] == 'ok'
    assert payload['data'] == {'section': 'experience', 'user_id': 'usr_1'}
    assert seen == [
        {
            'section': 'experience',
            'configurable': {'user_id': 'usr_1', 'run_id': 'run_1', 'thread_id': 'thread_1'},
        }
    ]


async def test_dict_envelope_is_json_string_without_double_wrapping() -> None:
    """Словарь ACI-envelope отдаётся JSON-строкой верхнего уровня без `data`-обёртки."""
    wrapper = _gateway_with_scope(_source_tool()).tools_for('assistant')[0]

    raw = await wrapper.ainvoke({'section': 'summary'}, config={'configurable': {'user_id': 'u'}})

    assert isinstance(raw, str)
    payload = json.loads(raw)
    assert payload['status'] == 'ok'
    assert payload['data']['section'] == 'summary'
    assert 'data' not in payload['data']


async def test_string_result_passes_through_unchanged() -> None:
    """Строковый результат не сериализуется повторно."""
    wrapper = _gateway_with_scope(_source_tool(name='text_tool')).tools_for('assistant')[0]

    assert await wrapper.ainvoke({'section': 'summary'}, config={'configurable': {}}) == 'plain:summary'


async def test_source_exception_propagates() -> None:
    """Исключение исходного инструмента не маскируется шлюзом."""
    source = _source_tool(fail=RuntimeError('boom'))
    wrapper = _gateway_with_scope(source).tools_for('assistant')[0]

    with pytest.raises(RuntimeError, match='boom'):
        await wrapper.ainvoke({'section': 'summary'}, config={'configurable': {}})


async def test_dispatch_denies_tool_outside_scope_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Scope проверяется на каждом вызове: чужой инструмент отклоняется и логируется."""
    assistant_tool = _source_tool(name='propose_memory_note')
    support = _source_tool(name='search_product_docs')
    gateway = InternalMCPGateway()
    gateway.register_tools((assistant_tool, support))
    gateway.register_scope('support_assistant', ['search_product_docs'])
    caplog.set_level('WARNING')

    with pytest.raises(InternalMCPAccessDeniedError, match='propose_memory_note'):
        await gateway.dispatch(
            agent='support_assistant',
            tool_name='propose_memory_note',
            arguments={'section': 'summary'},
            config={'configurable': {}},
        )

    records = [record for record in caplog.records if record.levelname == 'WARNING']
    assert records
    assert getattr(records[-1], 'agent', None) == 'support_assistant'
    assert getattr(records[-1], 'tool', None) == 'propose_memory_note'


async def test_dispatch_unknown_agent_denies_without_touching_tools() -> None:
    """Агент без scope не получает ни одного инструмента."""
    seen: list[dict[str, Any]] = []
    tool = _source_tool(seen=seen)
    gateway = _gateway_with_scope(tool)

    with pytest.raises(InternalMCPAccessDeniedError):
        await gateway.dispatch(agent='ghost', tool_name=tool.name, arguments={}, config=None)
    assert seen == []


async def test_aclose_is_idempotent_and_blocks_new_calls() -> None:
    """`aclose` закрывает шлюз; повтор безопасен, вызов после закрытия отклонён."""
    gateway = _gateway_with_scope(_source_tool())

    await gateway.aclose()
    await gateway.aclose()

    with pytest.raises(InternalMCPClosedError):
        await gateway.dispatch(
            agent='assistant',
            tool_name='propose_memory_note',
            arguments={},
            config=None,
        )


async def test_support_scope_denies_assistant_tool_without_executing_source() -> None:
    """Scope поддержки — строго справка/диагностика; инструмент общего агента отклонён."""
    seen: list[dict[str, Any]] = []
    assistant_tool = _source_tool(name='propose_memory_note', seen=seen)
    docs = _source_tool(name='search_product_docs')
    diagnostics = _source_tool(name='get_run_diagnostics')
    gateway = InternalMCPGateway()
    gateway.register_tools((assistant_tool,))
    gateway.register_scope('assistant', ['propose_memory_note'])
    support_tools = (docs, diagnostics)

    scope = register_support_tools(gateway, support_tools)

    assert [tool.name for tool in scope] == ['search_product_docs', 'get_run_diagnostics']
    with pytest.raises(InternalMCPAccessDeniedError):
        await gateway.dispatch(
            agent='support_assistant',
            tool_name='propose_memory_note',
            arguments={'section': 'summary'},
            config={'configurable': {'user_id': 'usr_support'}},
        )
    assert seen == []


async def test_research_scope_denies_write_tool_without_executing_source() -> None:
    """Scope исследовательского агента read-only: write-инструмент отклонён шлюзом."""
    seen: list[dict[str, Any]] = []
    read_tool = _source_tool(name='search_public_web')
    write_tool = _source_tool(name='propose_memory_note', seen=seen)
    gateway = InternalMCPGateway()
    gateway.register_tools((read_tool, write_tool))
    gateway.register_scope('research_assistant', ['search_public_web'])

    with pytest.raises(InternalMCPAccessDeniedError):
        await gateway.dispatch(
            agent='research_assistant',
            tool_name='propose_memory_note',
            arguments={'section': 'summary'},
            config={'configurable': {'user_id': 'usr_research'}},
        )
    assert seen == []


def test_internal_gateway_has_no_network_process_or_server_transport_imports() -> None:
    """Шлюз не импортирует сети, сокеты, subprocess и MCP-серверный SDK."""
    tree = ast.parse(_INTERNAL_MODULE.read_text(encoding='utf-8'))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    forbidden = ('socket', 'subprocess', 'http', 'httpx', 'aiohttp', 'requests', 'mcp', 'uvicorn', 'starlette')
    offenders = sorted(
        module
        for module in imported
        if module.split('.')[0] in forbidden or module.startswith('src.infrastructure.mcp')
    )

    assert offenders == []
