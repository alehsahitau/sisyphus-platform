"""Мягкий выход из цикла: бюджетные предупреждения и финальный synthesis-шаг.

Зачем этот middleware
---------------------
`ModelCallLimitMiddleware` (LangChain 1.4) при исчерпании лимита делает
`jump_to='end'` и подмешивает техническое `AIMessage` «лимит превышен». Для
пользователя это обрыв без итога: модель не успевает сказать, что сделано, что
нет и что нужно для продолжения. Требуется явный synthesis-шаг.
Контракт порядка
----------------
* Middleware ставится в стек **после** `ModelCallLimitMiddleware` (позже в
  списке `middleware=`), чтобы в state уже существовал ключ
  `run_model_call_count`, который ведёт LangChain.
* `ModelCallLimitMiddleware` остаётся жёстким backstop'ом на 100% лимита:
  если модель проигнорирует снятие tools, граф всё равно завершится.
* Счётчик берётся из state, а не из `ContextVar`: state привязан к конкретному
  графу/thread и не смешивается между параллельными запусками.

Порог финализации — `limit - 1` от уже сделанных вызовов: `run_model_call_count`
инкрементируется после ответа модели, поэтому на последнем разрешённом вызове
счётчик равен `limit - 1`. Для `limit=1` финализация происходит сразу:
инструменты в таком бюджете недоступны by design.

Наблюдаемость
-------------
Финализация помечает запуск `degraded` с причиной `budget_finalize`. Причина
пишется через `mark_degraded`, который сохраняет **первую** причину: если run
уже деградировал из-за `stuck_loop`, бюджет не перетирает корневую причину.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import HumanMessage

from src.agent_core.agents.middlewares.degraded import degraded_reason, mark_degraded
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import (
        ExtendedModelResponse,
        ModelRequest,
        ModelResponse,
    )
    from langchain_core.messages import AIMessage

_log = get_logger(__name__)

#: Инструкция на финальном вызове: без инструментов, только честный итог.
FINALIZE_INSTRUCTION = (
    'Бюджет вызовов модели исчерпан. Не вызывай инструменты. '
    'Кратко и честно сформулируй: 1) что уже сделано; 2) что не сделано и почему; '
    '3) что нужно, чтобы продолжить. Не выдавай частичный результат за полный.'
)

#: Предупреждение до финализации: модель должна сузить план и готовить итог.
BUDGET_WARNING_INSTRUCTION = (
    'Приближается лимит вызовов модели. Сузь план: не начинай новые ветки работы, '
    'заверши текущую проверку и готовь итоговый ответ с явным списком того, '
    'что осталось несделанным.'
)

#: Результат вызова модели в терминах LangChain 1.4.
type _ModelCallResult = ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]


class BudgetFinalizeMiddleware(AgentMiddleware[Any, Any, Any]):
    """Добавить предупреждение и финальный synthesis-вызов до жёсткого лимита.

    Attributes:
        model_call_limit: Жёсткий лимит вызовов модели (тот же, что у
            `ModelCallLimitMiddleware`).
        warn_fraction: Доля лимита, на которой добавляется эфемерное
            предупреждение (по умолчанию 0.75).
        warn_at: Номер вызова, на котором звучит предупреждение.
        finalize_at: Номер вызова, на котором снимаются инструменты.
    """

    name = 'BudgetFinalizeMiddleware'

    def __init__(
        self,
        *,
        model_call_limit: int,
        warn_fraction: float = CAPABILITY_DEFAULTS.budget_warn_fraction,
    ) -> None:
        """Собрать middleware для конкретного лимита вызовов модели.

        Args:
            model_call_limit: Жёсткий лимит вызовов модели (`> 0`).
            warn_fraction: Доля лимита для предупреждения, строго между 0 и 1.

        Raises:
            ValueError: Если лимит `<= 0` или доля вне `(0, 1)`.
        """
        super().__init__()
        if model_call_limit <= 0:
            raise ValueError(f'model_call_limit должен быть > 0, получено {model_call_limit}')
        if not 0 < warn_fraction < 1:
            raise ValueError(f'warn_fraction должен быть в (0, 1), получено {warn_fraction}')
        self.model_call_limit = model_call_limit
        self.warn_fraction = warn_fraction
        self.warn_at = max(1, int(model_call_limit * warn_fraction))
        self.finalize_at = max(0, model_call_limit - 1)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], _ModelCallResult],
    ) -> _ModelCallResult:
        """Подготовить запрос к модели по текущему счётчику вызовов."""
        return handler(self._prepare_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[_ModelCallResult]],
    ) -> _ModelCallResult:
        """Асинхронный вариант `wrap_model_call`."""
        return await handler(self._prepare_request(request))

    def _prepare_request(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Добавить эфемерную инструкцию и/или снять инструменты.

        Сообщения добавляются только в текущий `ModelRequest`, а не в историю
        графа: после вызова они исчезают и не раздувают контекст следующих ходов.
        """
        count = _model_call_count(request.state)
        stuck = degraded_reason() == 'stuck_loop'

        if count >= self.finalize_at or stuck:
            mark_degraded('stuck_loop' if stuck else 'budget_finalize')
            _log.warning(
                'финальный synthesis без инструментов',
                extra={
                    'reason': 'stuck_loop' if stuck else 'budget_finalize',
                    'model_call_count': count,
                    'model_call_limit': self.model_call_limit,
                },
            )
            return request.override(
                tools=[],
                tool_choice=None,
                messages=[*request.messages, HumanMessage(content=FINALIZE_INSTRUCTION)],
            )

        if count == self.warn_at:
            _log.info(
                'приближается лимит вызовов модели: добавлено бюджетное предупреждение',
                extra={
                    'model_call_count': count,
                    'model_call_limit': self.model_call_limit,
                    'warn_at': self.warn_at,
                },
            )
            return request.override(
                messages=[*request.messages, HumanMessage(content=BUDGET_WARNING_INSTRUCTION)],
            )

        return request


def _model_call_count(state: Any) -> int:
    """Прочитать `run_model_call_count` из state, устойчиво к `None` и мокам."""
    if not isinstance(state, dict):
        return 0
    raw = state.get('run_model_call_count', 0)
    try:
        return max(0, int(raw or 0))
    except TypeError, ValueError:
        return 0


__all__ = [
    'BUDGET_WARNING_INSTRUCTION',
    'FINALIZE_INSTRUCTION',
    'BudgetFinalizeMiddleware',
]
