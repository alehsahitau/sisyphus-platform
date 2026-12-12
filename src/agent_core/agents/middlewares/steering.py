"""Доставка очереди сообщений в граф без остановки агента.

Middleware читает durable-очередь запуска на **каждом** вызове модели:
    * сообщения добавляются в текущий `ModelRequest` — модель видит их сразу;
    * `ExtendedModelResponse(command=Command(update={'messages': ...}))` кладёт
      их в состояние графа через reducer `add_messages`, поэтому они переживают
      checkpoint и попадают в следующие ходы;
    * `mark_delivered` идемпотентен по `message_id`, а `add_messages` дедуплицирует
      по id — повторная доставка (retry модели, субагент и координатор) не даёт дубля.

Middleware ставится **первым** в стек, чтобы выполняться один раз на вызов
модели, а не на каждую внутреннюю попытку `ModelRetryMiddleware`. Для субагентов
стек тот же: пока субагент работает, сообщение доставляется ему, а не ждёт
возврата в координатор.

Очередь читается через узкий порт: `agent_core` не знает ни PostgreSQL, ни
application-слоя, адаптер собирает composition root.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from langchain.agents.middleware.types import AgentMiddleware, ExtendedModelResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

__all__ = ['ModelSteeringMiddleware', 'SteeringMessage', 'SteeringQueuePort']

_log = get_logger(__name__)

#: Сколько сообщений доставлять за один вызов модели (предел очереди на запуск).
_STEERING_LIMIT = 3


@dataclass(frozen=True, slots=True)
class SteeringMessage:
    """Сообщение очереди, готовое к вставке в граф."""

    message_id: str
    text: str


@runtime_checkable
class SteeringQueuePort(Protocol):
    """Узкий порт очереди для middleware."""

    async def pending(self, run_id: str, *, limit: int = _STEERING_LIMIT) -> tuple[SteeringMessage, ...]:
        """Вернуть недоставленные сообщения запуска."""
        ...

    async def mark_delivered(self, message_ids: Sequence[str]) -> int:
        """Пометить доставленными; идемпотентно."""
        ...


class ModelSteeringMiddleware(AgentMiddleware):
    """Подмешивать очередь пользователя в ближайший вызов модели."""

    def __init__(self, *, queue: SteeringQueuePort) -> None:
        """Запомнить порт очереди."""
        super().__init__()
        self._queue = queue

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ExtendedModelResponse[Any] | ModelResponse[Any]:
        """Добавить очередь в запрос и закрепить её в состоянии графа."""
        run_id = _current_run_id()
        if not run_id:
            return await handler(request)
        try:
            pending = await self._queue.pending(run_id, limit=_STEERING_LIMIT)
        except Exception as exc:  # noqa: BLE001 - очередь не должна ронять ход
            _log.warning(
                'очередь сообщений недоступна',
                extra={'run_id': run_id, 'error_type': type(exc).__name__},
            )
            return await handler(request)
        known = {str(getattr(message, 'id', '') or '') for message in request.messages}
        fresh = [item for item in pending if item.message_id not in known]
        if not fresh:
            # Сообщения уже в контексте: доставка успела вставить их в состояние,
            # но не отметила (сбой `mark_delivered`) либо граф переиграл вызов.
            # Без отметки очередь остаётся `queued`, а outbox в UI не очищается.
            await self._mark_delivered(run_id, [item.message_id for item in pending])
            return await handler(request)

        injected = [HumanMessage(content=item.text, id=item.message_id) for item in fresh]
        response = await handler(request.override(messages=[*request.messages, *injected]))
        await self._mark_delivered(run_id, [item.message_id for item in fresh])
        _log.info(
            'очередь доставлена в контекст',
            extra={'run_id': run_id, 'count': len(injected)},
        )
        return ExtendedModelResponse(
            model_response=response,
            command=Command(update={'messages': injected}),
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Синхронный режим не используется (worker работает через `astream`)."""
        return handler(request)

    async def _mark_delivered(self, run_id: str, message_ids: Sequence[str]) -> None:
        """Зафиксировать доставку; сбой очереди не роняет ход модели."""
        try:
            await self._queue.mark_delivered(message_ids)
        except Exception as exc:  # noqa: BLE001 - доставка уже состоялась, повтор безопасен
            _log.warning(
                'не удалось отметить доставку сообщений',
                extra={'run_id': run_id, 'error_type': type(exc).__name__, 'count': len(message_ids)},
            )


def _current_run_id() -> str:
    """Вернуть `run_id` текущего запуска из конфигурации графа."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути доставки

        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) очереди нет
        return ''
    configurable = config.get('configurable') if isinstance(config, dict) else None
    data = configurable if isinstance(configurable, dict) else {}
    return str(data.get('run_id') or '').strip()
