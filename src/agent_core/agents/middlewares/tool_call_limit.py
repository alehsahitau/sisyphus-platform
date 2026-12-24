"""Определение и фабрика `ToolCallLimitMiddleware` для ограничения числа вызовов инструментов."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import ToolCallLimitMiddleware as _BaseToolCallLimitMiddleware
from langchain.agents.middleware.types import hook_config

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langgraph.runtime import Runtime

_log = get_logger(__name__)

#: Поведение при достижении лимита вызовов инструмента (`continue`, `end`, `error`).
type ToolLimitExitBehavior = Literal['continue', 'end', 'error']


class ToolCallLimitMiddleware(_BaseToolCallLimitMiddleware[Any, Any]):
    """`ToolCallLimitMiddleware` с логированием блокировки лишних вызовов инструментов."""

    @hook_config(can_jump_to=['end'])
    def after_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Проверить лимит вызовов инструментов после ответа модели и залогировать превышение."""
        try:
            result = super().after_model(state, runtime)
        except Exception as exc:
            _log.error(
                'превышен лимит вызовов инструмента (exit_behavior=error)',
                extra={
                    'tool': self.tool_name or 'all_tools',
                    'run_limit': self.run_limit,
                    'thread_limit': self.thread_limit,
                    'error_type': type(exc).__name__,
                },
            )
            raise
        if isinstance(result, dict) and ('messages' in result or result.get('jump_to') == 'end'):
            mark_degraded('tool_call_limit')
            _log.warning(
                'достигнут лимит вызовов инструмента: лишние вызовы заблокированы (graceful degradation)',
                extra={
                    'tool': self.tool_name or 'all_tools',
                    'run_limit': self.run_limit,
                    'thread_limit': self.thread_limit,
                    'exit_behavior': self.exit_behavior,
                },
            )
        return result

    @hook_config(can_jump_to=['end'])
    async def aafter_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Асинхронная проверка лимита вызовов инструментов после ответа модели."""
        return self.after_model(state, runtime)


def create_tool_call_limit_middleware(
    *,
    run_limit: int | None = CAPABILITY_DEFAULTS.tool_call_limit,
    thread_limit: int | None = None,
    tool_name: str | None = None,
    exit_behavior: ToolLimitExitBehavior = 'continue',
) -> ToolCallLimitMiddleware:
    """Создать новый экземпляр `ToolCallLimitMiddleware`.

    Args:
        run_limit: Предел вызовов за один запуск (`ainvoke`/`astream`).
        thread_limit: Предел вызовов в рамках всего треда (`thread_id`).
        tool_name: Имя конкретного инструмента; при `None` лимит общий на все инструменты.
        exit_behavior: Действие при превышении лимита:
            - `'continue'` — заблокировать лишний вызов и вернуть `ToolMessage` с пояснением;
            - `'end'` — завершить цикл агента;
            - `'error'` — поднять исключение `ToolCallLimitExceededError`.

    Returns:
        Новый экземпляр `ToolCallLimitMiddleware`.

    Raises:
        ValueError: Если не задан ни `run_limit`, ни `thread_limit`, либо лимит `<= 0`.
    """
    if run_limit is None and thread_limit is None:
        raise ValueError('create_tool_call_limit_middleware требует run_limit и/или thread_limit')
    if run_limit is not None and run_limit <= 0:
        raise ValueError(f'run_limit должен быть > 0, получено {run_limit}')
    if thread_limit is not None and thread_limit <= 0:
        raise ValueError(f'thread_limit должен быть > 0, получено {thread_limit}')

    return ToolCallLimitMiddleware(
        tool_name=tool_name,
        run_limit=run_limit,
        thread_limit=thread_limit,
        exit_behavior=exit_behavior,
    )
