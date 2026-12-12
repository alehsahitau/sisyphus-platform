"""Определение и фабрика `ModelRetryMiddleware` для повторных вызовов LLM.

Модуль предоставляет явную фабричную функцию `create_model_retry_middleware()`
поверх `langchain.agents.middleware.ModelRetryMiddleware`. Особенно важен для
локального `ChatOllama`, где ретраи на уровне конструктора модели отсутствуют.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ModelRetryMiddleware as _BaseModelRetryMiddleware
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares._labels import model_label
from src.agent_core.agents.middlewares._retry_compat import (
    OnFailure,
    RetryOn,
    calculate_delay,
    default_retry_on,
    should_retry_exception,
)
from src.infrastructure.logging import RETRY_DETAIL_LIMIT, get_logger, masked_error_detail
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ModelRequest

_log = get_logger(__name__)


class ModelRetryMiddleware(_BaseModelRetryMiddleware):
    """`ModelRetryMiddleware` с логированием повторных попыток (`WARNING`) и исчерпания ретраев."""

    name = 'ModelRetryMiddleware'

    def _handle_failure(self, exc: Exception, attempts_made: int) -> ModelResponse[Any]:
        """Обработать исчерпание всех попыток вызова модели с логированием и маскированием PII."""
        if self.on_failure == 'error':
            _log.warning(
                'попытки вызова модели исчерпаны, передача ошибки внешнему слою',
                extra={
                    'attempts': attempts_made,
                    'error_type': type(exc).__name__,
                    'detail': masked_error_detail(exc),
                },
            )
            raise exc

        _log.warning(
            'попытки вызова модели исчерпаны, возврат сообщения деградации (continue)',
            extra={
                'attempts': attempts_made,
                'error_type': type(exc).__name__,
                'detail': masked_error_detail(exc),
            },
        )
        if callable(self.on_failure):
            content = mask_text(str(self.on_failure(exc)))
            ai_msg = AIMessage(content=content)
        else:
            raw_msg = self._format_failure_message(exc, attempts_made)
            ai_msg = AIMessage(content=mask_text(str(raw_msg.content)))
        return ModelResponse(result=[ai_msg])

    def _compute_and_log_delay(self, attempt: int, model_label: str, exc: Exception) -> float:
        """Вычислить задержку экспоненциального бэкоффа и залогировать `WARNING`."""
        delay = calculate_delay(
            attempt,
            backoff_factor=self.backoff_factor,
            initial_delay=self.initial_delay,
            max_delay=self.max_delay,
            jitter=self.jitter,
        )
        _log.warning(
            'повтор вызова модели после транзиентного сбоя (retry)',
            extra={
                'model': model_label,
                'retry_attempt': attempt + 1,
                'max_retries': self.max_retries,
                'delay_sec': round(delay, 3),
                'error_type': type(exc).__name__,
                'detail': masked_error_detail(exc, limit=RETRY_DETAIL_LIMIT),
            },
        )
        return delay

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        """Перехватить синхронный вызов модели и повторить при транзиентном сбое."""
        label = model_label(request.model)
        for attempt in range(self.max_retries + 1):
            try:
                return handler(request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                attempts_made = attempt + 1
                if not should_retry_exception(exc, self.retry_on):
                    raise
                if attempt < self.max_retries:
                    delay = self._compute_and_log_delay(attempt, label, exc)
                    if delay > 0:
                        time.sleep(delay)
                else:
                    return self._handle_failure(exc, attempts_made)
        msg = 'Unexpected: retry loop completed without returning'
        raise RuntimeError(msg)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        """Перехватить асинхронный вызов модели и повторить при транзиентном сбое."""
        label = model_label(request.model)
        for attempt in range(self.max_retries + 1):
            try:
                return await handler(request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                attempts_made = attempt + 1
                if not should_retry_exception(exc, self.retry_on):
                    raise
                if attempt < self.max_retries:
                    delay = self._compute_and_log_delay(attempt, label, exc)
                    if delay > 0:
                        await asyncio.sleep(delay)
                else:
                    return self._handle_failure(exc, attempts_made)
        msg = 'Unexpected: retry loop completed without returning'
        raise RuntimeError(msg)


def create_model_retry_middleware(
    *,
    max_retries: int = 2,
    retry_on: RetryOn = default_retry_on,
    on_failure: OnFailure = 'error',
    backoff_factor: float = 2.0,
    initial_delay: float = 0.5,
    max_delay: float = 30.0,
    jitter: bool = True,
) -> ModelRetryMiddleware:
    """Создать новый экземпляр `ModelRetryMiddleware`.

    По умолчанию `on_failure='error'`, чтобы после исчерпания попыток на основной
    модели исключение могло быть перехвачено внешним `ModelFallbackMiddleware`
    либо завершило шаг графа контролируемой ошибкой.

    Args:
        max_retries: Число повторных попыток вызова модели (`>= 0`).
        retry_on: Кортеж типов исключений или предикат `(Exception) -> bool`.
        on_failure: Поведение при исчерпании попыток (`'error'`, `'continue'`
            или функция форматирования).
        backoff_factor: Множитель экспоненциальной задержки.
        initial_delay: Начальная задержка перед первым повтором в секундах.
        max_delay: Максимальная задержка между попытками в секундах.
        jitter: Добавлять ли случайный джиттер (`±25%`).

    Returns:
        Новый экземпляр `ModelRetryMiddleware`.
    """
    return ModelRetryMiddleware(
        max_retries=max_retries,
        retry_on=retry_on,
        on_failure=on_failure,
        backoff_factor=backoff_factor,
        initial_delay=initial_delay,
        max_delay=max_delay,
        jitter=jitter,
    )
