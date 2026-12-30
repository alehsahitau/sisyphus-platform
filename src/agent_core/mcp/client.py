"""Порт MCP-клиента: discovery и вызов инструментов без зависимости от SDK.

Реализация живёт в `src/infrastructure/mcp`: она знает про транспорт и SDK,
а `agent_core` — только про контракт. Это позволяет тестировать политику и
сборку инструментов без запуска реального MCP-сервера.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'MCPCallError',
    'MCPCallResult',
    'MCPClientError',
    'MCPClientPort',
    'MCPContentKind',
    'MCPTimeoutError',
    'MCPToolSpec',
]

#: Тип сохранённого полезного содержимого ответа MCP.
type MCPContentKind = Literal['text', 'json']


@dataclass(frozen=True, slots=True)
class MCPToolSpec:
    """Инструмент, объявленный MCP-сервером.

    Attributes:
        name: Сырое имя инструмента на сервере.
        description: Описание от сервера (недоверенный текст).
        input_schema: JSON Schema аргументов (`input_schema` в SDK).
    """

    name: str
    description: str = ''
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MCPCallResult:
    """Нормализованный результат вызова MCP-инструмента.

    Attributes:
        text: Ограниченные текстовые блоки ответа (или сериализованный structured content).
        is_error: Сервер пометил результат как ошибку (`isError`).
        structured: Ограниченный структурированный ответ (`structuredContent`), если был.
        full_text: Санитизированный и отредактированный полный payload в пределах
            жёсткого лимита байт для pass-by-reference больших read-only ответов
            (скрыт из `repr`, чтобы не попадать в отладочный вывод).
        full_text_truncated: Был ли исходный ответ сервера урезан на жёстком
            пределе захвата байт до сохранения.
        content_kind: Формат `full_text` (`text` или `json`).
    """

    text: str
    is_error: bool = False
    structured: dict[str, Any] | None = None
    full_text: str | None = field(default=None, repr=False)
    full_text_truncated: bool = False
    content_kind: MCPContentKind = 'text'


class MCPClientError(RuntimeError):
    """MCP-сервер недоступен или вернул некорректный ответ."""


class MCPCallError(MCPClientError):
    """Нормализованный отказ MCP-вызова с машинным кодом и классом повтора.

    Attributes:
        code: Стабильный код envelope: `invalid_argument`, `mcp_error`,
            `input_required` или `unavailable`; серверный текст не переносится.
        retryable: Безопасно ли повторить вызов без проверки состояния.
        started: Был ли запрос передан серверу; до старта запись не исполнялась.
        impact: Уровень влияния для envelope.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = 'mcp_error',
        retryable: bool = False,
        started: bool = True,
        impact: str = 'medium',
    ) -> None:
        """Сохранить машинный код, класс повтора и признак начавшегося вызова."""
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.started = started
        self.impact = impact


class MCPTimeoutError(MCPClientError):
    """Ожидание MCP-вызова истекло.

    Attributes:
        started: `False` — запрос не был запущен и его можно безопасно повторить;
            `True` — вызов уже начался, исход неизвестен, повтор write-операции
            недопустим без подтверждения.
    """

    def __init__(self, message: str, *, started: bool) -> None:
        """Сохранить текст ошибки и признак начавшегося вызова."""
        super().__init__(message)
        self.started = started


@runtime_checkable
class MCPClientPort(Protocol):
    """Контракт MCP-клиента для сборки инструментов и политики."""

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        """Вернуть инструменты сервера (с пагинацией)."""
        ...

    async def call_tool(self, server: str, tool: str, arguments: Mapping[str, Any] | None = None) -> MCPCallResult:
        """Вызвать инструмент сервера."""
        ...

    async def aclose(self) -> None:
        """Закрыть соединения и дочерние процессы."""
        ...
