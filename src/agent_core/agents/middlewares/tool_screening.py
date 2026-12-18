"""Тонкий адаптер screening-слоя в ядре: проверка вызова до HITL и внешнего I/O.

Middleware не знает ни моделей, ни продуктовых имён инструментов: набор
наблюдаемых имён приходит данными из composition root, а оценку выполняет
узкий порт. Положительное решение не расширяет полномочия инструмента: HITL и
ACL остаются на своих местах, screening лишь снимает вызов раньше.

Сбой порта — baseline-исполнение вызова (`fail-open`): вероятностный фильтр не
является контролем доступа, и его недоступность не должна ломать сценарий.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ToolCallRequest
    from langgraph.types import Command

__all__ = [
    'ScreeningBinding',
    'ScreeningVerdict',
    'ToolScreeningMiddleware',
    'ToolScreeningOutcome',
    'ToolScreeningPort',
    'ToolScreeningRequest',
]

_log = get_logger(__name__)

#: Длина hex-дайджеста аргументов: достаточно, чтобы отличить повторы вызова.
_DIGEST_HEX: int = 16


class ScreeningVerdict(StrEnum):
    """Решение проверки в терминах ядра; адаптер переводит application-действие."""

    PASS = 'pass'  # noqa: S105 - вариант решения, не секрет
    BLOCK = 'block'
    ABSTAIN = 'abstain'


@dataclass(frozen=True, slots=True)
class ToolScreeningRequest:
    """Структурные признаки вызова: значения аргументов сюда не попадают."""

    run_id: str | None
    agent_id: str | None
    tool_name: str
    tool_call_id: str
    arg_keys: tuple[str, ...]
    args_digest: str


@dataclass(frozen=True, slots=True)
class ToolScreeningOutcome:
    """Исход проверки; `message` уходит агенту только при `BLOCK`."""

    action: ScreeningVerdict
    message: str


@runtime_checkable
class ToolScreeningPort(Protocol):
    """Узкий порт оценки вызова для middleware."""

    async def assess_tool(self, request: ToolScreeningRequest) -> ToolScreeningOutcome:
        """Вернуть исход проверки; собственные сбои адаптер сообщает исключением."""
        ...


@dataclass(frozen=True, slots=True)
class ScreeningBinding:
    """Порт и набор наблюдаемых имён, собранные composition root."""

    port: ToolScreeningPort
    monitored_tools: frozenset[str]


class ToolScreeningMiddleware(AgentMiddleware[Any, Any, Any]):
    """Проверять вызовы наблюдаемых инструментов до передачи в `ToolNode`."""

    def __init__(self, *, binding: ScreeningBinding) -> None:
        """Запомнить порт и набор наблюдаемых инструментов."""
        super().__init__()
        self._port = binding.port
        self._monitored_tools = binding.monitored_tools
        self._sync_baseline_logged = False

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Оценить вызов; `BLOCK` заменяется структурным отказом, остальное идёт дальше."""
        tool_name = str(request.tool_call.get('name') or '')
        if tool_name not in self._monitored_tools:
            return await handler(request)

        try:
            outcome = await self._port.assess_tool(self._build_request(request, tool_name))
        except (GraphBubbleUp, asyncio.CancelledError):
            raise
        except Exception as exc:  # noqa: BLE001 - baseline важнее сбоя вероятностного фильтра
            _log.error(
                'screening: проверка вызова недоступна',
                extra={'event': 'screening_adapter_error', 'error_type': type(exc).__name__, 'tool': tool_name},
            )
            return await handler(request)

        if outcome.action is ScreeningVerdict.BLOCK:
            _log.warning('screening: вызов инструмента снят', extra={'event': 'screening_block', 'tool': tool_name})
            # Код конверта нужен проекции `tool.error`; модель читает `message`.
            envelope = json.dumps(
                {'status': 'error', 'error_code': 'screening_blocked', 'message': outcome.message},
                ensure_ascii=False,
            )
            return ToolMessage(
                content=envelope,
                tool_call_id=str(request.tool_call.get('id') or ''),
                name=tool_name,
                status='error',
            )
        return await handler(request)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Синхронный путь не оценивается: worker исполняет граф асинхронно."""
        if not self._sync_baseline_logged:
            self._sync_baseline_logged = True
            _log.debug('screening: синхронный вызов без проверки', extra={'event': 'screening_sync_baseline'})
        return handler(request)

    def _build_request(self, request: ToolCallRequest, tool_name: str) -> ToolScreeningRequest:
        """Собрать структурный запрос: ключи и дайджест вместо значений аргументов."""
        raw_args = request.tool_call.get('args')
        args = raw_args if isinstance(raw_args, dict) else {}
        return ToolScreeningRequest(
            run_id=_current_run_id(),
            agent_id=_agent_id(request),
            tool_name=tool_name,
            tool_call_id=str(request.tool_call.get('id') or ''),
            arg_keys=tuple(sorted(str(key) for key in args)),
            args_digest=_args_digest(args),
        )


def _agent_id(request: ToolCallRequest) -> str | None:
    """Вернуть имя агента из метаданных запуска, если оно там есть."""
    config = request.runtime.config if request.runtime is not None else None
    metadata = config.get('metadata') if isinstance(config, dict) else None
    value = metadata.get('agent') if isinstance(metadata, dict) else None
    return str(value) if value else None


def _current_run_id() -> str | None:
    """Вернуть `run_id` текущего запуска из конфигурации графа."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути проверки вызова

        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return None
    configurable = config.get('configurable') if isinstance(config, dict) else None
    data = configurable if isinstance(configurable, dict) else {}
    value = str(data.get('run_id') or '').strip()
    return value or None


def _args_digest(args: dict[str, Any]) -> str:
    """Посчитать sha256 от канонической сериализации аргументов."""
    try:
        payload = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = repr(sorted((str(key), str(value)) for key, value in args.items()))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:_DIGEST_HEX]
