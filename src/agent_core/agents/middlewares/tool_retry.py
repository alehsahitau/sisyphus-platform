"""Определение и фабрика `ToolRetryMiddleware` для повторных вызовов инструментов.

Модуль оборачивает `langchain.agents.middleware.ToolRetryMiddleware` в явную
фабричную функцию `create_tool_retry_middleware()`. Цикл ретраев, `retry_on`,
`on_failure` и `GraphBubbleUp` делегируются базовому классу pinned LangChain;
локальный слой добавляет логирование, маскирование PII и классификацию
терминальных ошибок инструмента.

Правило композиции с `ToolErrorMiddleware`:
    Если в стеке перед `ToolRetryMiddleware` стоит `ToolErrorMiddleware`,
    передавайте `on_failure='error'`, чтобы после исчерпания всех попыток
    исключение поднималось во внешний `ToolErrorMiddleware`, который выполнит
    структурное логирование и маскирование PII.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ToolRetryMiddleware as _BaseToolRetryMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares._retry_compat import (
    OnFailure,
    RetryOn,
    retry_tool_on,
    should_retry_exception,
)
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.infrastructure.logging import RETRY_DETAIL_LIMIT, get_logger, masked_error_detail
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.tools import BaseTool
    from langgraph.types import Command

_log = get_logger(__name__)


class ToolRetryMiddleware(_BaseToolRetryMiddleware):
    """`ToolRetryMiddleware` с логированием повторных попыток вызова инструмента (`WARNING`)."""

    name = 'ToolRetryMiddleware'

    def _handle_failure(
        self,
        tool_name: str,
        tool_call_id: str | None,
        exc: Exception,
        attempts_made: int,
    ) -> ToolMessage:
        """Обработать исчерпание всех попыток вызова инструмента с логированием и маскированием PII."""
        if self.on_failure == 'error':
            # Финальную ошибку и стек пишет ToolErrorMiddleware на границе;
            # здесь достаточно DEBUG, иначе один сбой даёт два WARNING.
            _log.debug(
                'попытки вызова инструмента исчерпаны',
                extra={
                    'tool': tool_name,
                    'attempts': attempts_made,
                    'error_type': type(exc).__name__,
                },
            )
            raise exc

        _log.warning(
            'инструмент деградирован после исчерпания попыток',
            extra={
                'tool': tool_name,
                'attempts': attempts_made,
                'error_type': type(exc).__name__,
                'detail': masked_error_detail(exc),
            },
        )
        content = (
            self.on_failure(exc)
            if callable(self.on_failure)
            else self._format_failure_message(tool_name, exc, attempts_made)
        )
        return ToolMessage(
            content=mask_text(str(content)),
            tool_call_id=tool_call_id,
            name=tool_name,
            status='error',
        )

    def _log_retry(self, attempt: int, tool_name: str, exc: Exception) -> None:
        """Залогировать предстоящий повтор, когда базовый цикл его действительно выполнит."""
        if attempt > self.max_retries or not should_retry_exception(exc, self.retry_on):
            return
        _log.warning(
            'повтор вызова инструмента после транзиентного сбоя (retry)',
            extra={
                'tool': tool_name,
                'retry_attempt': attempt,
                'max_retries': self.max_retries,
                'error_type': type(exc).__name__,
                'detail': masked_error_detail(exc, limit=RETRY_DETAIL_LIMIT),
            },
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Перехватить синхронный вызов инструмента и залогировать повтор при сбое."""
        tool_name = request.tool.name if request.tool else request.tool_call['name']
        if not self._should_retry_tool(tool_name):
            return super().wrap_tool_call(request, handler)
        attempts = [0]

        def _observed(attempt_request: ToolCallRequest) -> ToolMessage | Command[Any]:
            attempts[0] += 1
            try:
                return handler(attempt_request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                self._log_retry(attempts[0], tool_name, exc)
                raise

        return super().wrap_tool_call(request, _observed)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Перехватить асинхронный вызов инструмента и залогировать повтор при сбое."""
        tool_name = request.tool.name if request.tool else request.tool_call['name']
        if not self._should_retry_tool(tool_name):
            return await super().awrap_tool_call(request, handler)
        attempts = [0]

        async def _observed(attempt_request: ToolCallRequest) -> ToolMessage | Command[Any]:
            attempts[0] += 1
            try:
                return await handler(attempt_request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                self._log_retry(attempts[0], tool_name, exc)
                raise

        return await super().awrap_tool_call(request, _observed)


def create_tool_retry_middleware(
    *,
    max_retries: int = CAPABILITY_DEFAULTS.tool_retries,
    tools: Sequence[BaseTool | str] | None = None,
    retry_on: RetryOn = retry_tool_on,
    on_failure: OnFailure = 'continue',
    backoff_factor: float = 2.0,
    initial_delay: float = 0.5,
    max_delay: float = 30.0,
    jitter: bool = True,
) -> ToolRetryMiddleware:
    """Создать новый экземпляр `ToolRetryMiddleware`.

    Args:
        max_retries: Максимальное число повторных попыток после первого сбоя (`>= 0`).
        tools: Список инструментов или их имён, к которым применяется ретрай;
            при `None` применяется ко всем инструментам.
        retry_on: Кортеж типов исключений или предикат `(Exception) -> bool`.
        on_failure: Поведение при исчерпании попыток: `'continue'` (вернуть
            `ToolMessage` с ошибкой), `'error'` (пробросить исключение наружу,
            например в `ToolErrorMiddleware`) либо функция форматирования.
        backoff_factor: Множитель экспоненциальной задержки (`>= 0.0`).
        initial_delay: Начальная задержка перед первым повтором в секундах (`>= 0.0`).
        max_delay: Верхняя граница задержки между попытками в секундах (`>= 0.0`).
        jitter: Добавлять ли случайный джиттер (`±25%`) к задержке.

    Returns:
        Новый экземпляр `ToolRetryMiddleware`.
    """
    tool_list = list(tools) if tools is not None else None
    return ToolRetryMiddleware(
        max_retries=max_retries,
        tools=tool_list,
        retry_on=retry_on,
        on_failure=on_failure,
        backoff_factor=backoff_factor,
        initial_delay=initial_delay,
        max_delay=max_delay,
        jitter=jitter,
    )
