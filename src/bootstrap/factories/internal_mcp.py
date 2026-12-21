"""Сборка внутреннего in-process MCP-шлюза и scoped-наборов агентов.

Шлюз — продуктовый composition root: `agent_core` не знает продуктовых имён
инструментов и границ агентов. Здесь фиксируются:

    * `assistant` — полный доменный bundle агента (обёртки помечаются
      `defer_loading` в его представлении);
    * `research_assistant` — только read-only bundle исследования;
    * `support_assistant` — строго справка и диагностика (+ обращение при
      настроенном публикаторе); набор регистрируется позже, когда собран
      `SupportProposalGateway`.

Проверка scope выполняется шлюзом на каждом вызове: скрытие схемы и отсутствие
инструмента в spec не являются авторизацией.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.mcp.internal import InternalMCPGateway
from src.agent_core.registry import ASSISTANT_ID, RESEARCH_ASSISTANT_ID, SUPPORT_ASSISTANT_ID
from src.bootstrap.tools.tool_bundles import BUNDLES

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from langchain_core.tools import StructuredTool

__all__ = [
    'SUPPORT_ALLOWED_TOOLS',
    'build_internal_mcp',
    'register_support_tools',
]

#: Единственные инструменты, допустимые в scope агента поддержки.
SUPPORT_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        'search_product_docs',
        'get_run_diagnostics',
        'propose_support_issue',
    }
)


def build_internal_mcp(tool_map: Mapping[str, Any]) -> InternalMCPGateway:
    """Собрать общий шлюз из доменных инструментов и зарегистрировать базовые scope.

    Args:
        tool_map: Доменные `StructuredTool`, собранные composition root'ом.

    Returns:
        Шлюз с зарегистрированными инструментами и scope агентов продукта и
        исследования. Scope поддержки добавляет `register_support_tools`.
    """
    gateway = InternalMCPGateway()
    for tool in tool_map.values():
        gateway.register_tool(tool)
    gateway.register_scope(ASSISTANT_ID, BUNDLES[ASSISTANT_ID])
    gateway.register_scope(RESEARCH_ASSISTANT_ID, BUNDLES[RESEARCH_ASSISTANT_ID])
    return gateway


def register_support_tools(
    gateway: InternalMCPGateway,
    tools: Sequence[StructuredTool],
) -> tuple[StructuredTool, ...]:
    """Зарегистрировать инструменты поддержки и собрать её scoped-обёртки.

    Набор поддержки — закрытый список: расширение требует явного продуктового
    решения, а не просто нового инструмента в фабрике.

    Raises:
        ValueError: В наборе инструмент вне разрешённого списка поддержки.
    """
    support_tools = tuple(tools)
    names = tuple(str(getattr(tool, 'name', '')) for tool in support_tools)
    unexpected = sorted(set(names) - SUPPORT_ALLOWED_TOOLS)
    if unexpected:
        raise ValueError(f'инструменты вне допустимого набора поддержки: {unexpected}')
    gateway.register_tools(support_tools)
    gateway.register_scope(SUPPORT_ASSISTANT_ID, names)
    return gateway.tools_for(SUPPORT_ASSISTANT_ID)
