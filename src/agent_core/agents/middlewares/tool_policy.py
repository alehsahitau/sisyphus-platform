"""Определение и фабрика `AgentToolPolicyMiddleware` для по-агентной фильтрации инструментов ФС."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ExtendedModelResponse, ToolCallRequest
    from langgraph.types import Command

    from src.agent_core.agents.settings import AgentCapabilities, FilesystemToolsMode

_log = get_logger(__name__)

#: Полный набор инструментов `FilesystemMiddleware` в `deepagents`.
ALL_FILESYSTEM_TOOLS: frozenset[str] = frozenset(
    {'ls', 'read_file', 'write_file', 'edit_file', 'delete', 'glob', 'grep', 'execute'}
)

#: Мутирующие и shell-инструменты `FilesystemMiddleware`, отключаемые в режиме `read_only`.
WRITE_FILESYSTEM_TOOLS: frozenset[str] = frozenset({'write_file', 'edit_file', 'delete', 'execute'})


def resolve_excluded_tools_by_mode(
    *,
    filesystem_mode: FilesystemToolsMode = 'read_only',
    allow_shell_execute: bool = False,
) -> frozenset[str]:
    """Вычислить набор скрываемых инструментов ФС по режиму `filesystem_mode` и `allow_shell_execute`.

    Args:
        filesystem_mode: Режим ФС (`'all'`, `'read_only'`, `'none'`).
        allow_shell_execute: Разрешать ли инструмент `execute`.

    Returns:
        Неизменяемое множество исключаемых имён инструментов.
    """
    if filesystem_mode == 'none':
        excluded = set(ALL_FILESYSTEM_TOOLS)
    elif filesystem_mode == 'read_only':
        excluded = set(WRITE_FILESYSTEM_TOOLS)
    else:
        excluded = set()

    if not allow_shell_execute:
        excluded.add('execute')
    elif 'execute' in excluded and filesystem_mode != 'none':
        excluded.discard('execute')

    return frozenset(excluded)


def resolve_excluded_tools(capabilities: AgentCapabilities) -> frozenset[str]:
    """Вычислить множество инструментов ФС/shell, скрываемых для данной спеки агента.

    Args:
        capabilities: Способности агента из `AgentSpec`.

    Returns:
        Неизменяемое множество имён инструментов, которые должны быть скрыты.
    """
    return resolve_excluded_tools_by_mode(
        filesystem_mode=capabilities.filesystem_mode,
        allow_shell_execute=capabilities.allow_shell_execute,
    )


def _extract_tool_name(tool: BaseTool | dict[str, Any]) -> str:
    """Извлечь имя инструмента из `BaseTool` или словаря."""
    if isinstance(tool, BaseTool):
        return tool.name
    if isinstance(tool, dict):
        fn = tool.get('function')
        if isinstance(fn, dict) and isinstance(fn.get('name'), str):
            return str(fn['name'])
        return str(tool.get('name', ''))
    return str(getattr(tool, 'name', ''))


class AgentToolPolicyMiddleware(AgentMiddleware[Any, Any, Any]):
    """По-агентная фильтрация инструментов виртуальной ФС и `execute`.

    В отличие от глобального `HarnessProfile.excluded_tools`, этот middleware
    создаётся при сборке конкретного агента и не затрагивает другие агенты
    на том же провайдере/модели.

    Attributes:
        excluded_tools: Множество скрываемых инструментов для данного агента.
    """

    def __init__(self, *, excluded_tools: frozenset[str]) -> None:
        """Инициализировать `AgentToolPolicyMiddleware`.

        Args:
            excluded_tools: Набор имён инструментов для исключения.
        """
        self.excluded_tools = excluded_tools

    def _filter_request(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Убрать исключённые инструменты из `ModelRequest`."""
        if not self.excluded_tools or not request.tools:
            return request
        filtered = [tool for tool in request.tools if _extract_tool_name(tool) not in self.excluded_tools]
        if len(filtered) != len(request.tools):
            _log.debug(
                'инструменты отфильтрованы политикой безопасности агента',
                extra={'removed_count': len(request.tools) - len(filtered)},
            )
            return request.override(tools=filtered)
        return request

    def _reject_call(self, request: ToolCallRequest) -> ToolMessage | None:
        """Отклонить вызов исключённого инструмента на границе `ToolNode`."""
        name = str(request.tool_call.get('name') or '')
        if name not in self.excluded_tools:
            return None
        _log.warning(
            'попытка вызова инструмента, отключённого политикой безопасности агента',
            extra={'tool': name, 'tool_call_id': str(request.tool_call.get('id') or '')},
        )
        return ToolMessage(
            content=f'Ошибка: инструмент {name!r} отключён политикой безопасности агента.',
            tool_call_id=str(request.tool_call.get('id') or ''),
            name=name,
            status='error',
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Синхронная фильтрация инструментов."""
        return handler(self._filter_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Асинхронная фильтрация инструментов."""
        return await handler(self._filter_request(request))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Синхронная блокировка запрещённого инструмента."""
        rejected = self._reject_call(request)
        return rejected if rejected is not None else handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Асинхронная блокировка запрещённого инструмента."""
        rejected = self._reject_call(request)
        return rejected if rejected is not None else await handler(request)


def create_agent_tool_policy_middleware(
    *,
    filesystem_mode: FilesystemToolsMode = 'read_only',
    allow_shell_execute: bool = False,
    extra_excluded_tools: frozenset[str] = frozenset(),
) -> AgentToolPolicyMiddleware | None:
    """Создать экземпляр `AgentToolPolicyMiddleware` либо вернуть `None`, если ограничений нет.

    Args:
        filesystem_mode: Режим доступа к инструментам ФС (`'all'`, `'read_only'`, `'none'`).
        allow_shell_execute: Разрешать ли инструмент `execute`.
        extra_excluded_tools: Дополнительные имена скрываемых инструментов.

    Returns:
        Экземпляр `AgentToolPolicyMiddleware` или `None`, если множество исключений пусто.
    """
    excluded = (
        resolve_excluded_tools_by_mode(
            filesystem_mode=filesystem_mode,
            allow_shell_execute=allow_shell_execute,
        )
        | extra_excluded_tools
    )
    if not excluded:
        return None
    return AgentToolPolicyMiddleware(excluded_tools=excluded)
