"""Поиск по MCP-инструментам: каталог, выключатель и вызов скрытого инструмента."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware import ModelRequest, ModelResponse, ToolSearchMiddleware
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import SecretStr

from src.agent_core.agents import AgentCapabilities, AgentSpec, build_agent
from src.agent_core.mcp.tools import mcp_tool_metadata
from src.bootstrap.tools.mcp_tool_search import (
    McpToolSearchMiddleware,
    mcp_tool_names,
    with_mcp_tool_search,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убрать env-переменные провайдеров, чтобы native-ветка зависела только от теста."""
    for name in (
        'OPENAI_API_BASE',
        'OPENAI_BASE_URL',
        'OPENAI_PROXY',
        'ANTHROPIC_API_URL',
        'ANTHROPIC_BASE_URL',
        'ANTHROPIC_PROXY',
    ):
        monkeypatch.delenv(name, raising=False)


def _noop(**_: Any) -> str:
    """Заглушка вызова инструмента."""
    return 'ok'


def _tool(name: str, *, mcp_server: str | None = None, description: str = 'Инструмент MCP.') -> StructuredTool:
    metadata = mcp_tool_metadata(mcp_server) if mcp_server is not None else None
    return StructuredTool.from_function(func=_noop, name=name, description=description, metadata=metadata)


def _spec(*, tools: tuple[Any, ...] = (), extra: tuple[Any, ...] = ()) -> AgentSpec:
    return AgentSpec(
        name='mcp_tool_search_test',
        system_prompt='Ты тестовый ассистент.',
        tools=tools,
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            extra_middleware=extra,
        ),
    )


def _search_middlewares(spec: Any) -> list[ToolSearchMiddleware]:
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, ToolSearchMiddleware)]


def _hybrid_middlewares(spec: Any) -> list[McpToolSearchMiddleware]:
    return [item for item in spec.capabilities.extra_middleware if isinstance(item, McpToolSearchMiddleware)]


def _tool_search_middlewares(spec: Any) -> list[Any]:
    return [
        item
        for item in spec.capabilities.extra_middleware
        if isinstance(item, (ToolSearchMiddleware, McpToolSearchMiddleware))
    ]


def _captured_tools(middleware: Any, model: Any, tools: tuple[Any, ...]) -> list[Any]:
    """Пропустить запрос через middleware и вернуть инструменты, увиденные моделью."""
    captured: list[Any] = []
    request = ModelRequest(model=model, messages=[], tools=list(tools), state={'messages': []})

    def _handler(req: ModelRequest[Any]) -> ModelResponse[Any]:
        captured.extend(req.tools)
        return ModelResponse(result=[AIMessage(content='ok')])

    middleware.wrap_model_call(request, _handler)
    return captured


def _deferred(tool: Any) -> bool:
    return bool((getattr(tool, 'extras', None) or {}).get('defer_loading') is True)


def test_mcp_tool_names_uses_provenance_marker_not_name_prefix() -> None:
    """В каталог попадают только помеченные MCP-инструменты, даже при похожем имени."""
    tools = (
        _tool('lookup_document'),
        _tool('mcp__fake__visible'),
        _tool('mcp__admin__quotes', mcp_server='admin'),
        _tool('mcp__user_jobs__list', mcp_server='user_jobs'),
    )

    assert mcp_tool_names(tools) == ('mcp__admin__quotes', 'mcp__user_jobs__list')


def test_non_mcp_tool_with_mcp_name_is_not_searchable() -> None:
    """Не-MCP инструмент с именем `mcp__…` не скрывается и не попадает в каталог."""
    visible_fake = _tool('mcp__fake__visible')
    admin = _tool('mcp__admin__quotes', mcp_server='admin')
    user = _tool('mcp__user_jobs__list', mcp_server='user_jobs')
    spec = _spec(tools=(_tool('lookup_document'), visible_fake, admin, user))

    result = with_mcp_tool_search(spec, spec.tools, tool_search_enabled=True)

    middleware = _search_middlewares(result)[0]
    assert middleware._static_names == {'mcp__admin__quotes', 'mcp__user_jobs__list'}
    assert visible_fake in result.tools


def test_helper_installs_one_search_middleware_and_preserves_others() -> None:
    """Повторная установка заменяет старый middleware, сохраняя остальные."""
    # Arrange: спека уже несёт middleware и постороннюю запись extra_middleware.
    other = object()
    stale = ToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'], loading='bind')
    spec = _spec(
        tools=(
            _tool('lookup_document'),
            _tool('mcp__admin__quotes', mcp_server='admin'),
            _tool('mcp__user_jobs__list', mcp_server='user_jobs'),
        ),
        extra=(stale, other),
    )

    # Act: установка и повторная установка.
    result = with_mcp_tool_search(spec, spec.tools, tool_search_enabled=True)
    again = with_mcp_tool_search(result, result.tools, tool_search_enabled=True)

    # Assert: ровно один middleware, каталог только MCP-имена, others сохранён.
    for candidate in (result, again):
        middlewares = _search_middlewares(candidate)
        assert len(middlewares) == 1
        assert middlewares[0] is not stale
        assert middlewares[0].loading == 'bind'
        assert middlewares[0]._static_names == {'mcp__admin__quotes', 'mcp__user_jobs__list'}
        assert any(item is other for item in candidate.capabilities.extra_middleware)


def test_helper_is_absent_when_disabled_or_no_mcp() -> None:
    """Без MCP-инструментов или при выключенном флаге middleware не добавляется."""
    stale = ToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'], loading='bind')
    with_mcp = _spec(tools=(_tool('mcp__admin__quotes', mcp_server='admin'),), extra=(stale,))
    static_only = _spec(tools=(_tool('lookup_document'),))

    disabled = with_mcp_tool_search(with_mcp, with_mcp.tools, tool_search_enabled=False)
    no_mcp = with_mcp_tool_search(static_only, static_only.tools, tool_search_enabled=True)

    assert _search_middlewares(disabled) == []
    assert _search_middlewares(no_mcp) == []
    assert no_mcp.tools[0].name == 'lookup_document'


class _RecordingToolModel(ToolSupportingFakeModel):
    """Fake-модель, записывающая имена привязанных инструментов на каждый шаг."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        names = tuple(
            str(tool.get('name', '')) if isinstance(tool, dict) else str(getattr(tool, 'name', '')) for tool in tools
        )
        object.__setattr__(self, 'bound_history', [*getattr(self, 'bound_history', []), names])
        return super().bind_tools(tools, **kwargs)


@pytest.mark.parametrize('native_enabled', [False, True])
async def test_hidden_mcp_tool_is_callable_after_tool_search(native_enabled: bool) -> None:
    """MCP-инструмент скрыт до поиска, но исполняется после найденного `tool_search`."""
    calls: list[str] = []

    async def _lookup_salary(query: str = '') -> str:
        calls.append(query)
        return f'salary:{query}'

    async def _read_document(section: str = '') -> str:
        return f'document:{section}'

    mcp_tool = StructuredTool.from_function(
        coroutine=_lookup_salary,
        name='mcp__admin__lookup_salary',
        description='Lookup salary percentiles for a role.',
        metadata=mcp_tool_metadata('admin'),
    )
    static_tool = StructuredTool.from_function(
        coroutine=_read_document,
        name='lookup_document',
        description='Read the document section.',
    )
    visible_fake = _tool('mcp__fake__visible')
    base_spec = _spec(tools=(static_tool, mcp_tool, visible_fake))
    spec = with_mcp_tool_search(
        base_spec,
        base_spec.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=native_enabled,
    )
    model = _RecordingToolModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'tool_search', 'args': {'query': 'salary lookup'}, 'id': 'search-1'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[
                        {
                            'name': 'mcp__admin__lookup_salary',
                            'args': {'query': 'engineer'},
                            'id': 'mcp-1',
                        }
                    ],
                ),
                AIMessage(content='готово'),
            ]
        )
    )

    handle = await build_agent(spec, model=model, tracing=False)
    state = await handle.ainvoke('Найди зарплату', thread_id='mcp-tool-search', run_id='run-mcp-tool-search')

    history: list[tuple[str, ...]] = getattr(model, 'bound_history', [])
    first_tools = history[0]
    assert 'lookup_document' in first_tools
    assert 'mcp__fake__visible' in first_tools
    assert 'tool_search' in first_tools
    assert 'mcp__admin__lookup_salary' not in first_tools
    assert any('mcp__admin__lookup_salary' in names for names in history[1:])
    assert calls == ['engineer']
    tool_messages = [message for message in state['messages'] if isinstance(message, ToolMessage)]
    assert any(
        message.name == 'mcp__admin__lookup_salary' and 'salary:engineer' in str(message.content)
        for message in tool_messages
    )


def test_native_opt_in_installs_hybrid_exposing_bind_contract() -> None:
    """Native-флаг ставит гибрид, отдающий tools и state schema bind-ветки."""
    # Arrange.
    spec = _spec(tools=(_tool('lookup_document'), _tool('mcp__admin__quotes', mcp_server='admin')))

    # Act.
    result = with_mcp_tool_search(
        spec,
        spec.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )

    # Assert.
    assert _search_middlewares(result) == []
    hybrids = _hybrid_middlewares(result)
    assert len(hybrids) == 1
    hybrid = hybrids[0]
    assert [tool.name for tool in hybrid.tools] == ['tool_search']
    assert 'tool_search_loaded' in hybrid.state_schema.__annotations__
    assert hybrid.bind.loading == 'bind'
    assert hybrid.native.loading == 'native'
    assert hybrid.bind._static_names == {'mcp__admin__quotes'}


def test_native_off_or_master_off_preserves_plain_bind_behavior() -> None:
    """Без native-флага и без мастер-выключателя остаётся прежний plain bind."""
    # Arrange.
    tools = (_tool('lookup_document'), _tool('mcp__admin__quotes', mcp_server='admin'))
    spec = _spec(tools=tools)

    # Act.
    plain = with_mcp_tool_search(spec, tools, tool_search_enabled=True)
    disabled = with_mcp_tool_search(spec, tools, tool_search_enabled=False, tool_search_native_enabled=True)

    # Assert.
    middlewares = _tool_search_middlewares(plain)
    assert len(middlewares) == 1
    assert type(middlewares[0]) is ToolSearchMiddleware
    assert middlewares[0].loading == 'bind'
    assert _tool_search_middlewares(disabled) == []


def test_fallback_providers_disable_native_entirely() -> None:
    """Непустые fallback_providers возвращают plain bind даже при native-флаге."""
    # Arrange.
    tools = (_tool('mcp__admin__quotes', mcp_server='admin'),)
    spec = _spec(tools=tools)

    # Act.
    result = with_mcp_tool_search(
        spec,
        tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
        fallback_providers=('mistral',),
    )

    # Assert.
    middlewares = _tool_search_middlewares(result)
    assert len(middlewares) == 1
    assert type(middlewares[0]) is ToolSearchMiddleware
    assert middlewares[0].loading == 'bind'
    assert _hybrid_middlewares(result) == []


def test_hybrid_cleanup_replaces_plain_and_hybrid_without_duplicates() -> None:
    """Пересборка заменяет plain и hybrid, сохраняя другие middleware и порядок."""
    # Arrange.
    other = object()
    stale = ToolSearchMiddleware(searchable_tools=['mcp__admin__quotes'], loading='bind')
    spec = _spec(tools=(_tool('mcp__admin__quotes', mcp_server='admin'),), extra=(stale, other))

    # Act.
    hybrid = with_mcp_tool_search(
        spec,
        spec.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    again = with_mcp_tool_search(
        hybrid,
        hybrid.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    plain = with_mcp_tool_search(
        again,
        again.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=False,
    )

    # Assert.
    for result in (hybrid, again):
        middlewares = _tool_search_middlewares(result)
        assert len(middlewares) == 1
        assert isinstance(middlewares[0], McpToolSearchMiddleware)
        assert all(item is not stale for item in result.capabilities.extra_middleware)
        assert result.capabilities.extra_middleware[0] is middlewares[0]
        assert any(item is other for item in result.capabilities.extra_middleware)
    middlewares = _tool_search_middlewares(plain)
    assert len(middlewares) == 1
    assert type(middlewares[0]) is ToolSearchMiddleware
    assert middlewares[0].loading == 'bind'
    assert any(item is other for item in plain.capabilities.extra_middleware)


@pytest.mark.parametrize(
    ('model_factory', 'descriptor'),
    [
        pytest.param(
            lambda: ChatOpenAI(model='gpt-4o-mini', api_key=SecretStr('sk-test')),
            {'type': 'tool_search'},
            id='openai',
        ),
        pytest.param(
            lambda: ChatAnthropic(  # type: ignore[call-arg]  # pydantic aliases не видны mypy
                model_name='claude-sonnet-4-5',
                api_key=SecretStr('sk-ant-test'),
            ),
            {'type': 'tool_search_tool_bm25_20251119', 'name': 'tool_search_tool_bm25'},
            id='anthropic',
        ),
    ],
)
def test_native_request_defers_mcp_and_uses_provider_search(
    model_factory: Any,
    descriptor: dict[str, str],
) -> None:
    """Native-запрос несёт defer_loading и дескриптор провайдера без tool_search."""
    # Arrange.
    tools = (
        _tool('lookup_document'),
        _tool('mcp__admin__quotes', mcp_server='admin'),
        _tool('mcp__fake__visible'),
    )
    spec = _spec(tools=tools)
    hybrid_spec = with_mcp_tool_search(
        spec,
        tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    middleware = _hybrid_middlewares(hybrid_spec)[0]

    # Act.
    seen = _captured_tools(middleware, model_factory(), (*middleware.tools, *hybrid_spec.tools))

    # Assert.
    by_name = {getattr(item, 'name', ''): item for item in seen if not isinstance(item, dict)}
    assert _deferred(by_name['mcp__admin__quotes'])
    assert not _deferred(by_name['lookup_document'])
    assert not _deferred(by_name['mcp__fake__visible'])
    assert 'tool_search' not in by_name
    assert [item for item in seen if isinstance(item, dict)] == [descriptor]


def test_hybrid_routes_per_request_to_bind_for_uncertified_models() -> None:
    """Один гибрид выбирает native для прямой модели и bind для шлюза/fake."""
    # Arrange.
    tools = (_tool('lookup_document'), _tool('mcp__admin__quotes', mcp_server='admin'))
    spec = _spec(tools=tools)
    hybrid_spec = with_mcp_tool_search(
        spec,
        tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    middleware = _hybrid_middlewares(hybrid_spec)[0]
    official = ChatOpenAI(model='gpt-4o-mini', api_key=SecretStr('sk-test'))
    gateway = ChatOpenAI(
        model='gpt-4o-mini',
        api_key=SecretStr('sk-test'),
        base_url='https://openrouter.ai/api/v1',
    )
    fake = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    available = (*middleware.tools, *hybrid_spec.tools)

    # Act.
    native_seen = _captured_tools(middleware, official, available)
    gateway_seen = _captured_tools(middleware, gateway, available)
    fake_seen = _captured_tools(middleware, fake, available)

    # Assert.
    assert any(isinstance(item, dict) for item in native_seen)
    for seen in (gateway_seen, fake_seen):
        names = {getattr(item, 'name', '') for item in seen if not isinstance(item, dict)}
        assert 'tool_search' in names
        assert 'lookup_document' in names
        assert 'mcp__admin__quotes' not in names
        assert not any(isinstance(item, dict) for item in seen)


def test_hybrid_before_agent_reloads_found_tools_from_history() -> None:
    """Гибрид сохраняет bind-reload найденных инструментов из истории сообщений."""
    # Arrange.
    tools = (_tool('mcp__admin__quotes', mcp_server='admin'),)
    spec = _spec(tools=tools)
    hybrid_spec = with_mcp_tool_search(
        spec,
        tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    middleware = _hybrid_middlewares(hybrid_spec)[0]
    message = ToolMessage(
        content='Found tools',
        name='tool_search',
        tool_call_id='search-1',
        artifact=['mcp__admin__quotes'],
    )

    # Act.
    update = middleware.before_agent({'messages': [message]}, None)

    # Assert.
    assert update == {'tool_search_loaded': {'mcp__admin__quotes': 'search-1'}}


async def test_mcp_write_still_interrupts_with_native_enabled_bind_fallback() -> None:
    """HITL write-инструмента срабатывает и в гибридном bind-fallback режиме."""
    # Arrange.
    calls: list[str] = []

    async def _write_quotes(query: str = '') -> str:
        calls.append(query)
        return f'written:{query}'

    write_tool = StructuredTool.from_function(
        coroutine=_write_quotes,
        name='mcp__admin__write_quotes',
        description='Write quotes for a role.',
        metadata=mcp_tool_metadata('admin'),
    )
    base = AgentSpec(
        name='mcp_native_hitl_test',
        system_prompt='Ты тестовый ассистент.',
        tools=(write_tool,),
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            interrupt_on={'mcp__admin__write_quotes': True},
        ),
    )
    spec = with_mcp_tool_search(
        base,
        base.tools,
        tool_search_enabled=True,
        tool_search_native_enabled=True,
    )
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'tool_search', 'args': {'query': 'write quotes'}, 'id': 'search-write'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[
                        {
                            'name': 'mcp__admin__write_quotes',
                            'args': {'query': 'engineer'},
                            'id': 'write-1',
                        }
                    ],
                ),
                AIMessage(content='готово'),
            ]
        )
    )
    handle = await build_agent(spec, model=model, checkpointer=MemorySaver(), tracing=False)
    config: Any = {'configurable': {'thread_id': 'mcp-native-hitl-thread'}}

    # Act: первый вызов останавливается на HITL до исполнения write.
    paused = await handle.graph.ainvoke({'messages': [HumanMessage(content='Запиши котировки')]}, config=config)
    paused_calls = list(calls)
    resumed = await handle.graph.ainvoke(Command(resume={'decisions': [{'type': 'approve'}]}), config=config)

    # Assert: до подтверждения write не исполнялся, после approve — исполнен.
    assert '__interrupt__' in paused
    assert paused_calls == []
    assert calls == ['engineer']
    assert resumed['messages'][-1].content == 'готово'
