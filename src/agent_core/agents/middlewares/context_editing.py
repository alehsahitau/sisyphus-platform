"""Фабрика `ContextEditingMiddleware` для очистки старых результатов инструментов.

Очистка срабатывает раньше суммаризации по бюджету токенов: суммаризатор
получает тот же `ClearToolUsesEdit` и применяет его до проверки порога.
При превышении порога `ClearToolUsesEdit` заменяет содержимое старых
`ToolMessage` заглушкой, не меняя историю целиком. Результаты инструментов,
требующих подтверждения или имеющих побочный эффект, исключаются, чтобы
HITL-решение и его артефакт оставались видимыми.

Серверный Anthropic `context_management` (`clear_tool_uses_20250919`) не
подключается: поле есть в pinned SDK, но per-request override и поведение через
шлюзы/прокси не подтверждены; контракт — клиентский `ClearToolUsesEdit`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware

from src.agent_core.agents.middlewares.context_budget import (
    build_clear_tool_uses_edit,
    usage_aware_token_counter,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain.agents.middleware.context_editing import TokenCounter


def create_context_editing_middleware(
    *,
    max_input_tokens: int,
    trigger_fraction: float,
    keep: int,
    exclude_tools: Sequence[str] = (),
    clear_tool_inputs: bool = True,
    token_counter: TokenCounter | None = None,
) -> ContextEditingMiddleware[Any, Any]:
    """Создать очистку старых результатов инструментов по доле окна модели.

    Args:
        max_input_tokens: Предел входа модели (явное окно или `model.profile`).
        trigger_fraction: Доля окна, при превышении которой старые результаты очищаются.
        keep: Сколько последних результатов инструментов сохранять.
        exclude_tools: Имена инструментов, чьи результаты нельзя очищать.
        clear_tool_inputs: Удалять аргументы исходного tool call вместе с результатом.
        token_counter: Общий usage-aware счётчик токенов; при `None` создаётся
            приблизительный счётчик с учётом usage metadata.

    Returns:
        Новый экземпляр `ContextEditingMiddleware`.

    Raises:
        ValueError: Если предел, доля или окно сохранения вне допустимого диапазона.
    """
    edit = build_clear_tool_uses_edit(
        max_input_tokens=max_input_tokens,
        trigger_fraction=trigger_fraction,
        keep=keep,
        exclude_tools=exclude_tools,
        clear_tool_inputs=clear_tool_inputs,
    )
    return ContextEditingMiddleware(
        edits=[edit],
        token_counter=token_counter or usage_aware_token_counter(),
    )


__all__ = [
    'ClearToolUsesEdit',
    'ContextEditingMiddleware',
    'create_context_editing_middleware',
]
