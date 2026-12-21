"""Внутренний in-process MCP-шлюз Sisyphus без транспорта и сети.

Доменные инструменты продукта доступны агентам через единый реестр и
диспетчер: вызов идёт напрямую в исходный `StructuredTool` в том же процессе.
Шлюз не является внешним MCP-сервером: у него нет сокетов, портов,
HTTP-маршрутов, subprocess и файловых секретов. Канонические имена
инструментов сохраняются без префикса `mcp__`, иначе ломаются `ProposalService`,
критическая рубрика, `interrupt_on` и UI-подписи.

Инварианты:

    * scope агента фиксируется при сборке спеки и проверяется на каждом вызове:
      скрытие схемы — не авторизация;
    * имена уникальны: дубль при регистрации — ошибка сборки;
    * результат-словарь ACI-envelope отдаётся строкой верхнего уровня без
      двойной обёртки; строковый результат не меняется;
    * исключения исходного инструмента пробрасываются без подмены (в
      in-process нет сетевого таймаута и неизвестного исхода);
    * скрытый `RunnableConfig` не входит в JSON Schema аргументов и
      передаётся исходному инструменту, поэтому `user_id`, `run_id`,
      `thread_id` читаются тем же кодом, что и раньше.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from langchain_core.runnables import RunnableConfig  # noqa: TC002 - нужен в runtime для схемы инструмента
from langchain_core.tools import BaseTool, StructuredTool

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = [
    'INTERNAL_MCP_SERVER',
    'InternalMCPAccessDeniedError',
    'InternalMCPClosedError',
    'InternalMCPDuplicateToolError',
    'InternalMCPError',
    'InternalMCPGateway',
    'InternalMCPPolicyError',
    'InternalMCPUnknownToolError',
    'internal_mcp_tool_metadata',
    'is_internal_mcp_tool',
]

_log = get_logger(__name__)

#: Имя внутреннего сервера в маркере происхождения инструмента.
INTERNAL_MCP_SERVER = 'sisyphus'

_MCP_METADATA_KEY = 'mcp'


class InternalMCPError(Exception):
    """Базовая ошибка внутреннего MCP-шлюза."""


class InternalMCPPolicyError(InternalMCPError):
    """Ошибка сборки/политики шлюза (scope, закрытый шлюз)."""


class InternalMCPDuplicateToolError(ValueError):
    """Попытка зарегистрировать два инструмента с одним каноническим именем."""


class InternalMCPUnknownToolError(LookupError):
    """Запрошен незарегистрированный инструмент шлюза."""


class InternalMCPAccessDeniedError(PermissionError):
    """Инструмент не входит в scope агента; вызов отклонён."""


class InternalMCPClosedError(RuntimeError):
    """Шлюз закрыт и больше не обслуживает вызовы."""


def internal_mcp_tool_metadata() -> dict[str, Any]:
    """Маркер происхождения внутреннего инструмента.

    `metadata['mcp']['internal'] is True` отличает встроенный шлюз от внешних
    admin/пользовательских MCP-инструментов при перерегистрации спек.
    """
    return {_MCP_METADATA_KEY: {'server': INTERNAL_MCP_SERVER, 'internal': True}}


def is_internal_mcp_tool(tool: Any) -> bool:
    """Распознать инструмент внутреннего шлюза по явному маркеру metadata."""
    metadata = getattr(tool, 'metadata', None)
    if not isinstance(metadata, dict):
        return False
    marker = metadata.get(_MCP_METADATA_KEY)
    return isinstance(marker, dict) and marker.get('internal') is True


def _encode_result(result: Any) -> Any:
    """Отдать dict/list-результат JSON-строкой верхнего уровня без обёртки."""
    if isinstance(result, dict | list):
        return json.dumps(result, ensure_ascii=False)
    return result


class InternalMCPGateway:
    """Транспортно-независимый реестр инструментов и scoped-диспетчер.

    Attributes:
        server: Имя внутреннего сервера в маркере metadata.
    """

    def __init__(self, *, server: str = INTERNAL_MCP_SERVER) -> None:
        """Создать пустой шлюз.

        Args:
            server: Имя сервера для маркера metadata; по умолчанию `sisyphus`.
        """
        self.server = server
        self._tools: dict[str, BaseTool] = {}
        self._scopes: dict[str, tuple[str, ...]] = {}
        self._closed = False

    @property
    def tool_names(self) -> tuple[str, ...]:
        """Имена зарегистрированных инструментов в порядке регистрации."""
        return tuple(self._tools)

    def register_tool(self, tool: BaseTool) -> None:
        """Зарегистрировать исходный инструмент под его каноническим именем.

        Raises:
            ValueError: У инструмента нет непустого имени.
            InternalMCPDuplicateToolError: Имя уже занято.
        """
        name = str(getattr(tool, 'name', '') or '').strip()
        if not name:
            raise ValueError('внутренний MCP-инструмент без имени')
        if not isinstance(tool, BaseTool):
            raise TypeError(f'внутренний MCP-инструмент {name!r} должен быть BaseTool')
        if name in self._tools:
            raise InternalMCPDuplicateToolError(f'внутренний MCP-инструмент {name!r} уже зарегистрирован')
        self._tools[name] = tool

    def register_tools(self, tools: Iterable[BaseTool]) -> None:
        """Зарегистрировать набор инструментов; дубли отклоняются."""
        for tool in tools:
            self.register_tool(tool)

    def register_scope(self, agent: str, tool_names: Iterable[str]) -> None:
        """Зафиксировать неизменяемый scope агента.

        Scope только добавляется: повтор для того же агента — ошибка сборки, а
        поздняя регистрация support добавляет новый непересекающийся scope.

        Raises:
            InternalMCPPolicyError: Scope агента уже зарегистрирован или пуст.
            InternalMCPUnknownToolError: В scope есть незарегистрированный инструмент.
        """
        if agent in self._scopes:
            raise InternalMCPPolicyError(f'scope агента {agent!r} уже зарегистрирован')
        names = tuple(dict.fromkeys(str(name) for name in tool_names if str(name)))
        if not names:
            raise InternalMCPPolicyError(f'scope агента {agent!r} пуст')
        missing = [name for name in names if name not in self._tools]
        if missing:
            raise InternalMCPUnknownToolError(f'инструменты не зарегистрированы для {agent!r}: {missing}')
        self._scopes[agent] = names

    def scope_names(self, agent: str) -> tuple[str, ...]:
        """Вернуть имена инструментов scope агента."""
        try:
            return self._scopes[agent]
        except KeyError as exc:
            raise InternalMCPPolicyError(f'у агента {agent!r} нет scope внутреннего шлюза') from exc

    def tools_for(self, agent: str, *, deferred: bool = False) -> tuple[StructuredTool, ...]:
        """Собрать LangChain-обёртки для scope агента в порядке регистрации.

        Args:
            agent: Имя агента, чей scope выбран.
            deferred: Пометить обёртки `defer_loading` в этом представлении,
                не меняя общий исходный инструмент. Субагент получает копии
                без этого флага сам.
        """
        names = self.scope_names(agent)
        return tuple(self._wrap(agent=agent, tool_name=name, deferred=deferred) for name in names)

    def _wrap(self, *, agent: str, tool_name: str, deferred: bool) -> StructuredTool:
        """Собрать одну обёртку, привязанную к scope и имени инструмента."""
        source = self._tools[tool_name]
        extras = {'defer_loading': True} if deferred else None

        async def _call(config: RunnableConfig, **kwargs: Any) -> Any:
            return await self.dispatch(
                agent=agent,
                tool_name=tool_name,
                arguments=kwargs,
                config=config,
            )

        return StructuredTool.from_function(
            coroutine=_call,
            name=tool_name,
            description=source.description,
            args_schema=source.args_schema,
            metadata=internal_mcp_tool_metadata(),
            extras=extras,
        )

    async def dispatch(
        self,
        *,
        agent: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        config: RunnableConfig | None = None,
    ) -> Any:
        """Проверить scope и вызвать исходный инструмент в текущем процессе.

        Raises:
            InternalMCPClosedError: Шлюз закрыт.
            InternalMCPAccessDeniedError: Инструмент вне scope агента.
            InternalMCPUnknownToolError: Инструмент не зарегистрирован.
            Exception: Любое исключение исходного инструмента пробрасывается.
        """
        if self._closed:
            raise InternalMCPClosedError('внутренний MCP-шлюз закрыт')
        allowed = self._scopes.get(agent, ())
        if tool_name not in allowed:
            _log.warning(
                'внутренний MCP-вызов вне scope агента',
                extra={'agent': agent, 'tool': tool_name},
            )
            raise InternalMCPAccessDeniedError(f'инструмент {tool_name!r} недоступен агенту {agent!r}')
        source = self._tools.get(tool_name)
        if source is None:
            raise InternalMCPUnknownToolError(f'инструмент {tool_name!r} не зарегистрирован')
        result = await source.ainvoke(dict(arguments), config=config)
        return _encode_result(result)

    async def aclose(self) -> None:
        """Закрыть шлюз (идемпотентно); ресурсов и транспортов у него нет."""
        self._closed = True
