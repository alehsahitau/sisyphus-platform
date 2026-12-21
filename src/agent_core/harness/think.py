"""Provider-neutral `ThinkMiddleware` для межинструментальной рефлексии.

Модуль реализует клиентский no-op инструмент `think(thought=...)`, который:

    * регистрируется через `AgentMiddleware.tools`;
    * расширяет состояние графа (`ThinkState(AgentState)`) счётчиками с
      редьюсером `operator.add` (безопасно при параллельных tool-вызовах);
    * считает бюджет вызовов на один ход пользователя (после последнего
      внешнего `HumanMessage`), не конфликтуя с `AsyncPostgresSaver`;
    * автоматически скрывает инструмент `think` из `request.tools`, когда
      per-turn бюджет исчерпан или рефлексия выключена;
    * маскирует PII/секреты в тексте заметки перед сохранением в состояние.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, NotRequired

from langchain.agents.middleware.types import AgentMiddleware, AgentState, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.types import Command
from pydantic import BaseModel, Field

from src.agent_core.harness.settings import THINK_MAX_CALLS_PER_TURN, THINK_MAX_THOUGHT_CHARS
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ExtendedModelResponse, ToolCallRequest

_log = get_logger(__name__)

#: Имя инструмента рефлексии.
THINK_TOOL_NAME: str = 'think'

#: Описание инструмента рефлексии по умолчанию.
DEFAULT_THINK_DESCRIPTION: str = (
    'Зафиксировать краткое промежуточное размышление на развилке между вызовами инструментов. '
    'Инструмент не меняет внешние системы и не запрашивает данные, а даёт структурированный '
    'черновик для оценки полученных результатов, проверки гипотез и выбора следующего шага.'
)


class ThinkState(AgentState[Any]):
    """Расширение состояния агента для учёта бюджета `ThinkMiddleware`."""

    think_total_call_count: NotRequired[Annotated[int, operator.add]]
    think_character_count: NotRequired[Annotated[int, operator.add]]


@dataclass(frozen=True, slots=True)
class ThinkSettings:
    """Бюджеты инструмента `think`, вычисленные из harness-секции.

    Attributes:
        max_calls_per_turn: Максимум вызовов `think` за один ход пользователя.
        max_thought_chars: Максимальная длина заметки в символах.
        ack_message: Текст подтверждения в `ToolMessage`.
    """

    max_calls_per_turn: int
    max_thought_chars: int
    ack_message: str


class ThinkArgs(BaseModel):
    """Схема аргументов инструмента `think`.

    Attributes:
        thought: Структурированная заметка с анализом текущего шага и планом действий.
    """

    thought: str = Field(
        min_length=1,
        description='Краткая структурная заметка: оценка полученных данных, проверка гипотез и выбор следующего шага.',
    )


def count_turn_think_calls(messages: list[AnyMessage] | tuple[AnyMessage, ...]) -> int:
    """Подсчитать число вызовов `think` с момента последнего `HumanMessage`.

    Счётчик вычисляется по текущему ходу пользователя, поэтому сохранение
    истории в `AsyncPostgresSaver` не блокирует вызовы `think` в следующих
    сообщениях диалога.

    Args:
        messages: История сообщений из состояния графа.

    Returns:
        Количество вызовов инструмента `think` в текущем ходе.
    """
    last_human_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if isinstance(messages[idx], HumanMessage):
            last_human_idx = idx
            break

    recent = messages[last_human_idx + 1 :] if last_human_idx >= 0 else messages
    count = 0
    for msg in recent:
        if isinstance(msg, AIMessage) and msg.tool_calls:
            count += sum(1 for call in msg.tool_calls if call.get('name') == THINK_TOOL_NAME)
    return count


def _tool_name(tool_obj: BaseTool | dict[str, Any]) -> str:
    """Извлечь имя инструмента из `BaseTool` или словаря схемы."""
    if isinstance(tool_obj, BaseTool):
        return tool_obj.name
    if isinstance(tool_obj, dict):
        fn = tool_obj.get('function')
        if isinstance(fn, dict) and isinstance(fn.get('name'), str):
            return str(fn['name'])
        return str(tool_obj.get('name', ''))
    return str(getattr(tool_obj, 'name', ''))


class ThinkMiddleware(AgentMiddleware[Any, Any, Any]):
    """Class-based middleware для управляемой рефлексии через инструмент `think`.

    Attributes:
        enabled: Разрешён ли инструмент `think`.
        max_calls_per_turn: Максимум вызовов `think` за один ход пользователя.
        max_thought_chars: Максимальная длина заметки `thought` в символах.
        ack_message: Текст подтверждения в `ToolMessage`.
    """

    state_schema = ThinkState

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_calls_per_turn: int = THINK_MAX_CALLS_PER_TURN,
        max_thought_chars: int = THINK_MAX_THOUGHT_CHARS,
        ack_message: str = 'Размышление зафиксировано. Переходи к следующему действию или итоговому ответу.',
        tool_description: str = DEFAULT_THINK_DESCRIPTION,
    ) -> None:
        """Инициализировать `ThinkMiddleware`.

        Args:
            enabled: Включить или отключить инструмент `think`.
            max_calls_per_turn: Лимит вызовов `think` за один ход пользователя (`>= 0`).
            max_thought_chars: Лимит символов одной мысли (`> 0`).
            ack_message: Сообщение-подтверждение, возвращаемое в `ToolMessage`.
            tool_description: Описание инструмента `think` для модели.

        Raises:
            ValueError: Если параметры бюджета некорректны.
        """
        if max_calls_per_turn < 0:
            raise ValueError(f'max_calls_per_turn должен быть >= 0, получено {max_calls_per_turn}')
        if max_thought_chars <= 0:
            raise ValueError(f'max_thought_chars должен быть > 0, получено {max_thought_chars}')

        self.enabled = enabled and max_calls_per_turn > 0
        self.max_calls_per_turn = max_calls_per_turn
        self.max_thought_chars = max_thought_chars
        self.ack_message = ack_message
        self._tool_description = tool_description
        self.tools: Sequence[BaseTool] = [self._build_tool()] if self.enabled else []

    def _build_tool(self) -> StructuredTool:
        """Собрать клиентский no-op инструмент `think`."""

        def _noop_sync(thought: str) -> str:
            return self._sanitize_thought(thought)[1]

        async def _noop_async(thought: str) -> str:
            return self._sanitize_thought(thought)[1]

        return StructuredTool.from_function(
            func=_noop_sync,
            coroutine=_noop_async,
            name=THINK_TOOL_NAME,
            description=self._tool_description,
            args_schema=ThinkArgs,
        )

    def _sanitize_thought(self, raw_thought: str) -> tuple[str, str]:
        """Ограничить длину мысли, замаскировать PII и вернуть кортеж `(cleaned, ack)`."""
        clipped = raw_thought.strip()[: self.max_thought_chars]
        masked = mask_text(clipped)
        return masked, self.ack_message

    def _prepare_request(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Скрыть инструмент `think`, если рефлексия отключена или бюджет хода исчерпан."""
        state_messages = list(request.state.get('messages') or []) if isinstance(request.state, dict) else []
        all_messages = state_messages or list(request.messages)
        calls_used = count_turn_think_calls(all_messages)

        if not self.enabled or calls_used >= self.max_calls_per_turn:
            filtered = [tool for tool in request.tools if _tool_name(tool) != THINK_TOOL_NAME]
            if len(filtered) != len(request.tools):
                if self.enabled and calls_used >= self.max_calls_per_turn:
                    _log.warning(
                        'бюджет инструмента think на текущий ход исчерпан: инструмент скрыт из запроса',
                        extra={'calls_used': calls_used, 'max_calls_per_turn': self.max_calls_per_turn},
                    )
                else:
                    _log.debug('инструмент think скрыт из запроса (рефлексия отключена)')
                return request.override(tools=filtered)
        return request

    def _handle_think_call(self, request: ToolCallRequest) -> Command[Any] | None:
        """Перехватить вызов `think` и вернуть `Command` с обновлением счётчиков."""
        if request.tool_call.get('name') != THINK_TOOL_NAME:
            return None

        args = request.tool_call.get('args') or {}
        raw_thought = str(args.get('thought', '')) if isinstance(args, dict) else str(args)
        cleaned, ack = self._sanitize_thought(raw_thought)
        call_id = str(request.tool_call.get('id') or '')

        _log.debug(
            'выполнен вызов инструмента рефлексии think',
            extra={'tool_call_id': call_id, 'think_chars': len(cleaned)},
        )

        tool_msg = ToolMessage(
            content=ack,
            tool_call_id=call_id,
            name=THINK_TOOL_NAME,
            additional_kwargs={'think_chars': len(cleaned), 'internal_scratchpad': True},
        )
        return Command(
            update={
                'messages': [tool_msg],
                'think_total_call_count': 1,
                'think_character_count': len(cleaned),
            }
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Синхронный перехват вызова модели с контролем бюджета `think`."""
        return handler(self._prepare_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Асинхронный перехват вызова модели с контролем бюджета `think`."""
        return await handler(self._prepare_request(request))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Синхронный перехват вызова инструмента `think`."""
        intercepted = self._handle_think_call(request)
        if intercepted is not None:
            return intercepted
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Асинхронный перехват вызова инструмента `think`."""
        intercepted = self._handle_think_call(request)
        if intercepted is not None:
            return intercepted
        return await handler(request)
