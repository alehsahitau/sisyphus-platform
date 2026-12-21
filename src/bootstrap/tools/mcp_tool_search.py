"""Поиск по MCP-инструментам: клиентский `tool_search` и opt-in native-режим.

MCP-инструменты скрываются из начального списка модели и загружаются по
`tool_search`, чтобы каталог внешних серверов не раздувал запрос. Скрытие схемы
не является авторизацией: политика MCP и HITL-подтверждения проверяются на
каждом вызове, как и для видимого инструмента.

При включённом `tool_search_native_enabled` для сертифицированного прямого
провайдера запрос уходит с отложенными схемами MCP и серверным поиском
провайдера; остальные модели и fallback-ветка получают обычный bind-поиск.
Native отправляет отложенные схемы MCP на сторону провайдера — это отдельный
opt-in с отличающимся egress.

Инструменты MCP обоих источников помечаются provenance-метаданными
`metadata['mcp'] = {'server': ...}` при сборке (`build_mcp_tools` и
`build_user_mcp_tools`), поэтому каталог и очистка опираются на явный маркер,
а не на префикс имени. Статические продуктовые инструменты остаются видимыми
модели напрямую, даже если их имя похоже на MCP.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, ToolSearchMiddleware

from src.agent_core.mcp.internal import is_internal_mcp_tool
from src.agent_core.mcp.tools import MCP_TOOL_METADATA_KEY
from src.agent_core.models.tool_search import native_tool_search_provider
from src.bootstrap.tools.skill_tool_disclosure import with_native_tool_search_flag

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain_core.messages import AIMessage
    from langchain_core.tools import BaseTool

__all__ = [
    'McpToolSearchMiddleware',
    'is_external_mcp_tool',
    'is_internal_mcp_tool',
    'is_mcp_tool',
    'mcp_tool_names',
    'with_mcp_tool_search',
]


def is_mcp_tool(tool: Any) -> bool:
    """Отличить MCP-инструмент (внешний или внутренний) по provenance-маркеру."""
    metadata = getattr(tool, 'metadata', None)
    if not isinstance(metadata, dict):
        return False
    return MCP_TOOL_METADATA_KEY in metadata and metadata[MCP_TOOL_METADATA_KEY] is not None


def is_external_mcp_tool(tool: Any) -> bool:
    """Отличить внешний admin/пользовательский MCP-инструмент от внутреннего шлюза."""
    return is_mcp_tool(tool) and not is_internal_mcp_tool(tool)


def _is_deferred(tool: Any) -> bool:
    """Помечен ли инструмент отложенным (`defer_loading`) в представлении агента."""
    extras = getattr(tool, 'extras', None)
    return isinstance(extras, dict) and extras.get('defer_loading') is True


def mcp_tool_names(tools: Sequence[Any]) -> tuple[str, ...]:
    """Вернуть уникальные имена MCP-инструментов в порядке передачи.

    Args:
        tools: Инструменты спеки или собранный набор пользовательских MCP.
    """
    names = (
        str(name)
        for tool in tools
        if is_mcp_tool(tool)
        for name in (getattr(tool, 'name', ''),)
        if isinstance(name, str) and name
    )
    return tuple(dict.fromkeys(names))


class McpToolSearchMiddleware(AgentMiddleware[Any, Any, Any]):
    """Гибрид bind/native tool search: ветка выбирается по модели запроса.

    Наружу отдаются tools и state_schema bind-ветки: `tool_search` остаётся
    зарегистрированным для fallback, а reload найденных ранее инструментов
    работает при любом переключении. Native-ветка не добавляет клиентский
    `tool_search` в запрос провайдера.
    """

    def __init__(self, *, searchable_tools: Sequence[str]) -> None:
        """Собрать обе ветки над одним каталогом MCP-имён."""
        super().__init__()
        names = list(searchable_tools)
        self.bind = ToolSearchMiddleware(searchable_tools=names, loading='bind')
        self.native = ToolSearchMiddleware(searchable_tools=names, loading='native')
        self.tools: Sequence[BaseTool] = list(self.bind.tools)
        self.state_schema = cast('type[Any]', self.bind.state_schema)

    def _branch(self, request: ModelRequest[Any]) -> ToolSearchMiddleware:
        """Выбрать ветку по фактической модели запроса (учитывает fallback)."""
        if native_tool_search_provider(getattr(request, 'model', None)) is not None:
            return self.native
        return self.bind

    def before_agent(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """Перезагрузить инструменты, найденные поиском в истории сообщений."""
        return self.bind.before_agent(state, runtime)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        """Направить синхронный вызов модели в выбранную ветку."""
        return self._branch(request).wrap_model_call(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        """Направить асинхронный вызов модели в выбранную ветку."""
        return await self._branch(request).awrap_model_call(request, handler)


def _is_tool_search_middleware(item: Any) -> bool:
    """Распознать и прежний plain, и гибридный wrapper поиска."""
    return isinstance(item, (ToolSearchMiddleware, McpToolSearchMiddleware))


def _build_search_middleware(names: Sequence[str], *, native: bool) -> Any:
    """Собрать native-гибрид или bind-поиск над одним каталогом имён."""
    if native:
        return McpToolSearchMiddleware(searchable_tools=names)
    return ToolSearchMiddleware(searchable_tools=names, loading='bind')


def _install_search_middleware(existing: Sequence[Any], middleware: Any) -> tuple[Any, ...]:
    """Заменить прежний поиск на его позиции или добавить в конец."""
    kept: list[Any] = []
    insert_at: int | None = None
    for item in existing:
        if _is_tool_search_middleware(item):
            if insert_at is None:
                insert_at = len(kept)
            continue
        kept.append(item)
    if middleware is not None:
        if insert_at is not None and insert_at <= len(kept):
            kept.insert(insert_at, middleware)
        else:
            kept.append(middleware)
    return tuple(kept)


def with_mcp_tool_search(
    spec: Any,
    tools: Sequence[Any],
    *,
    tool_search_enabled: bool,
    tool_search_native_enabled: bool = False,
    fallback_providers: Sequence[str] = (),
) -> Any:
    """Установить ровно один middleware поиска по MCP-инструментам спеки.

    Старый `ToolSearchMiddleware` или гибридный wrapper удаляется до установки:
    перерегистрация и per-user сборка получают спеку, уже несущую middleware
    административных инструментов, и второй экземпляр зарегистрировал бы второе
    `tool_search`. Остальные записи `extra_middleware` сохраняются в прежнем
    порядке.

    Внутренний in-process шлюз не подчиняется `MCPConfig`: deferred-инструменты
    общего агента всегда получают поиск/скрытие, даже при
    `tool_search_enabled=false`; внешние admin/пользовательские MCP остаются
    видимыми при выключенном флаге. При `tool_search_native_enabled` и без
    fallback-провайдеров ставится гибрид `McpToolSearchMiddleware`: для
    сертифицированной прямой модели работает provider-native поиск, для
    остальных — bind-ветка. Флаг native-ветки синхронизируется с гейтом
    deferred-инструментов.

    Args:
        spec: `AgentSpec`, чьи `capabilities.extra_middleware` пересобираются.
        tools: Итоговый набор инструментов спеки (внутренние, админские и пользовательские).
        tool_search_enabled: Мастер-выключатель `MCPConfig.tool_search_enabled`
            для внешних MCP-инструментов.
        tool_search_native_enabled: Opt-in `MCPConfig.tool_search_native_enabled`.
        fallback_providers: Резервные провайдеры спеки; непустой список
            запрещает native-режим целиком.
    """
    existing = tuple(getattr(spec.capabilities, 'extra_middleware', ()) or ())
    internal_names = tuple(
        dict.fromkeys(
            str(getattr(tool, 'name', '')) for tool in tools if is_internal_mcp_tool(tool) and _is_deferred(tool)
        )
    )
    external_names = tuple(
        dict.fromkeys(str(getattr(tool, 'name', '')) for tool in tools if is_external_mcp_tool(tool))
    )
    native_enabled = tool_search_native_enabled and not tuple(fallback_providers)
    # Внутренний шлюз всегда скрывает свои deferred-схемы до скилла/поиска;
    # внешние MCP добавляются в каталог только при включённом флаге.
    searchable = (
        [*internal_names, *(external_names if tool_search_enabled else ())]
        if internal_names
        else (list(external_names) if tool_search_enabled else [])
    )
    middleware = _build_search_middleware(searchable, native=native_enabled) if searchable else None
    new_extra = _install_search_middleware(existing, middleware)

    result = spec
    if new_extra != existing:
        capabilities = spec.capabilities.model_copy(update={'extra_middleware': new_extra})
        result = spec.model_copy(update={'capabilities': capabilities})
    return with_native_tool_search_flag(
        result,
        enabled=bool(internal_names) and native_enabled,
    )
