"""Определение и фабрика `AgentToolPolicyMiddleware` для по-агентной фильтрации инструментов ФС."""

from __future__ import annotations

from typing import TYPE_CHECKING

from deepagents.middleware._tool_exclusion import _ToolExclusionMiddleware
from langchain_core.messages import ToolMessage

from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.agent_core.harness.tool_names import (
    ALL_FILESYSTEM_TOOLS,
    EXECUTE_TOOL_NAME,
    WRITE_FILESYSTEM_TOOLS,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain.agents.middleware.types import ToolCallRequest

    from src.agent_core.agents.settings import AgentCapabilities, FilesystemToolsMode

_log = get_logger(__name__)


def resolve_excluded_tools_by_mode(
    *,
    filesystem_mode: FilesystemToolsMode = CAPABILITY_DEFAULTS.filesystem_mode,
    allow_shell_execute: bool = CAPABILITY_DEFAULTS.allow_shell_execute,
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
        excluded.add(EXECUTE_TOOL_NAME)
    elif EXECUTE_TOOL_NAME in excluded and filesystem_mode != 'none':
        excluded.discard(EXECUTE_TOOL_NAME)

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


class AgentToolPolicyMiddleware(_ToolExclusionMiddleware):
    """По-агентная фильтрация инструментов виртуальной ФС и `execute`.

    В отличие от глобального `HarnessProfile.excluded_tools`, этот middleware
    создаётся при сборке конкретного агента и не затрагивает другие агенты
    на том же провайдере/модели. Фильтрация модели и отклонение вызова
    делегированы pinned `deepagents._ToolExclusionMiddleware`; локальный слой
    добавляет только русское сообщение об отказе и `WARNING`-лог попытки.

    Attributes:
        excluded_tools: Множество скрываемых инструментов для данного агента.
    """

    def __init__(self, *, excluded_tools: frozenset[str]) -> None:
        """Инициализировать `AgentToolPolicyMiddleware`.

        Args:
            excluded_tools: Набор имён инструментов для исключения.
        """
        super().__init__(excluded=excluded_tools)
        self.excluded_tools = excluded_tools

    def _rejection(self, request: ToolCallRequest) -> ToolMessage | None:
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


def create_agent_tool_policy_middleware(
    *,
    filesystem_mode: FilesystemToolsMode = CAPABILITY_DEFAULTS.filesystem_mode,
    allow_shell_execute: bool = CAPABILITY_DEFAULTS.allow_shell_execute,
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
