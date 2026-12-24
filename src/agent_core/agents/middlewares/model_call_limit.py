"""Определение и фабрика `ModelCallLimitMiddleware` для ограничения числа вызовов LLM."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import ModelCallLimitMiddleware as _BaseModelCallLimitMiddleware
from langchain.agents.middleware.types import hook_config

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langgraph.runtime import Runtime

_log = get_logger(__name__)

#: Поведение при достижении лимита вызовов модели.
type ModelLimitExitBehavior = Literal['end', 'error']


class ModelCallLimitMiddleware(_BaseModelCallLimitMiddleware[Any, Any]):
    """`ModelCallLimitMiddleware` с логированием достижения лимитов (`WARNING` при `'end'`, `ERROR` при `'error'`)."""

    name = 'ModelCallLimitMiddleware'

    @hook_config(can_jump_to=['end'])
    def before_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Проверить лимит вызовов модели и залогировать срабатывание предохранителя."""
        try:
            result = super().before_model(state, runtime)
        except Exception as exc:
            _log.error(
                'превышен лимит вызовов модели (exit_behavior=error)',
                extra={
                    'run_limit': self.run_limit,
                    'thread_limit': self.thread_limit,
                    'error_type': type(exc).__name__,
                },
            )
            raise
        if isinstance(result, dict) and result.get('jump_to') == 'end':
            mark_degraded('model_call_limit')
            _log.warning(
                'достигнут лимит вызовов модели: цикл агента завершён досрочно (graceful degradation)',
                extra={
                    'run_limit': self.run_limit,
                    'thread_limit': self.thread_limit,
                },
            )
        return result

    @hook_config(can_jump_to=['end'])
    async def abefore_model(self, state: Any, runtime: Runtime[Any]) -> dict[str, Any] | None:
        """Асинхронная проверка лимита вызовов модели с логированием."""
        return self.before_model(state, runtime)


def create_model_call_limit_middleware(
    *,
    run_limit: int | None = CAPABILITY_DEFAULTS.model_call_limit,
    thread_limit: int | None = None,
    exit_behavior: ModelLimitExitBehavior = 'end',
) -> ModelCallLimitMiddleware:
    """Создать новый экземпляр `ModelCallLimitMiddleware`.

    Args:
        run_limit: Максимальное число вызовов модели за один запуск (`ainvoke`/`astream`).
        thread_limit: Максимальное число вызовов модели за всё время жизни `thread_id`.
        exit_behavior: Действие при достижении лимита: `'end'` (завершить ход)
            или `'error'` (поднять исключение).

    Returns:
        Новый экземпляр `ModelCallLimitMiddleware`.

    Raises:
        ValueError: Если не задан ни `run_limit`, ни `thread_limit`, либо лимит `<= 0`.
    """
    if run_limit is None and thread_limit is None:
        raise ValueError('create_model_call_limit_middleware требует run_limit и/или thread_limit')
    if run_limit is not None and run_limit <= 0:
        raise ValueError(f'run_limit должен быть > 0, получено {run_limit}')
    if thread_limit is not None and thread_limit <= 0:
        raise ValueError(f'thread_limit должен быть > 0, получено {thread_limit}')

    return ModelCallLimitMiddleware(
        run_limit=run_limit,
        thread_limit=thread_limit,
        exit_behavior=exit_behavior,
    )
