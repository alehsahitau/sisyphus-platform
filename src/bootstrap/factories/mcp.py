"""Регистрация MCP-инструментов и декорация спек агентов.

Перерегистрация стартует от спеки, уже собранной composition root'ом
(`registry.get_spec`): монтированный backend, источники скиллов и полный
bundle инструментов переносятся автоматически; прежние MCP-инструменты по
provenance-маркеру заменяются новым набором, статические продуктовые
инструменты остаются нетронутыми. Отдельная выборка bundle здесь не производится —
composition root уже сделал её, и повторная выборка из неполного каталога
теряла бы инструменты (например поиск) вместе с монтированным backend'ом.
Сбой MCP не блокирует чат — инструменты просто не добавляются, причина
остаётся в логе.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.mcp import (
    MCPConfig,
    MCPPolicy,
    build_mcp_result_slice_tool,
    build_mcp_tools,
    configure_mcp_result_store,
    is_mcp_result_slice_tool,
    mcp_approval_tools,
)
from src.agent_core.registry import ASSISTANT_ID
from src.bootstrap.tools.mcp_tool_search import is_external_mcp_tool, with_mcp_tool_search
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)

#: Спеки, которым доступны внешние административные MCP-инструменты.
_MCP_AGENT_IDS: tuple[str, ...] = (ASSISTANT_ID,)


def with_mcp_approvals(spec: Any, approvals: tuple[str, ...]) -> Any:
    """Добавить HITL для write-инструментов административных MCP-серверов.

    Список приходит из `write_tools` конфига: сервер сам не сообщает риск, а
    молчаливое доверие к его описанию нарушило бы default-deny.
    """
    if not approvals:
        return spec
    interrupt_on = {**spec.capabilities.interrupt_on, **dict.fromkeys(approvals, True)}
    capabilities = spec.capabilities.model_copy(update={'interrupt_on': interrupt_on})
    return spec.model_copy(update={'capabilities': capabilities})


def with_required_tools(spec: Any) -> Any:
    """Добавить в спеку критичность инструментов для честного `degraded`.

    `TOOL_CRITICALITY` живёт в composition root: `agent_core` не должен знать
    продуктовые имена инструментов. Сбой required-инструмента превращает run в
    `degraded(required_tool_unavailable)`, сбой optional — нет. Явно заданный
    спекой `required_tools` (включая пустой кортеж общего агента) не
    перезаписывается: глобальный каталог дополняет только спеки без явного
    набора и только именами, реально присутствующими в bundle агента.
    """
    if 'required_tools' in spec.capabilities.model_fields_set:
        return spec
    available = {getattr(tool, 'name', '') for tool in spec.tools}
    required = tuple(
        dict.fromkeys(
            (
                *spec.capabilities.required_tools,
                *(name for name, kind in TOOL_CRITICALITY.items() if kind == 'required' and name in available),
            )
        )
    )
    capabilities = spec.capabilities.model_copy(update={'required_tools': required})
    return spec.model_copy(update={'capabilities': capabilities})


async def register_mcp_tools(container: AppContainer) -> None:
    """Обнаружить MCP-инструменты и перерегистрировать спеки с ними.

    Политика проверяется и при сборке, и при каждом вызове инструмента.
    """
    if container.mcp_manager is None:
        _log.debug('MCP-слой выключен конфигурацией: инструменты не регистрируются')
        return
    config = MCPConfig.load()
    result_store = configure_mcp_result_store(config)
    try:
        tools = await build_mcp_tools(
            config=config,
            policy=MCPPolicy.from_config(config),
            client=container.mcp_manager,
            result_store=result_store,
        )
    except Exception as exc:  # noqa: BLE001 - MCP не должен блокировать старт
        _log.warning('MCP-инструменты не подключены', extra={'error_type': type(exc).__name__})
        return
    if not tools:
        _log.warning('MCP включён, но разрешённых инструментов нет: проверьте allow-list')
        return
    container.mcp_tools = tools
    approvals = mcp_approval_tools(config)
    approval_set = frozenset(approvals)
    has_read_only = any(str(getattr(tool, 'name', '')) not in approval_set for tool in tools)
    slice_tools = (build_mcp_result_slice_tool(store=result_store),) if has_read_only else ()
    for name in _MCP_AGENT_IDS:
        if name not in container.registry.names():
            continue
        registered = container.registry.get_spec(name)
        old_mcp_names = {str(getattr(tool, 'name', '')) for tool in registered.tools if is_external_mcp_tool(tool)}
        # Внутренний in-process шлюз сохраняет свои обёртки как статические:
        # внешняя регистрация заменяет только внешние MCP-инструменты и прошлый reader фрагментов.
        static_tools = tuple(
            tool for tool in registered.tools if not is_external_mcp_tool(tool) and not is_mcp_result_slice_tool(tool)
        )
        combined_tools = (*static_tools, *tools, *slice_tools)
        with_tools = registered.model_copy(update={'tools': combined_tools})
        if old_mcp_names:
            interrupt_on = {
                tool_name: required
                for tool_name, required in registered.capabilities.interrupt_on.items()
                if tool_name not in old_mcp_names
            }
            capabilities = registered.capabilities.model_copy(update={'interrupt_on': interrupt_on})
            with_tools = with_tools.model_copy(update={'capabilities': capabilities})
        approved = with_mcp_approvals(with_tools, approvals)
        with_search = with_mcp_tool_search(
            approved,
            combined_tools,
            tool_search_enabled=config.tool_search_enabled,
            tool_search_native_enabled=config.tool_search_native_enabled,
            fallback_providers=registered.capabilities.fallback_providers,
        )
        container.registry.register(
            with_required_tools(with_search),
            is_default=(name == ASSISTANT_ID),
        )
    _log.info('MCP-инструменты подключены', extra={'tools': [tool.name for tool in tools]})


__all__ = [
    'register_mcp_tools',
    'with_mcp_approvals',
    'with_required_tools',
]
