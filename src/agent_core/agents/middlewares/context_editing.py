"""Фабрика `ContextEditingMiddleware` для очистки старых результатов инструментов.

Слой стоит раньше суммаризации по бюджету токенов: при превышении порога
`ClearToolUsesEdit` заменяет содержимое старых `ToolMessage` заглушкой, не
меняя историю целиком. Результаты инструментов, требующих подтверждения,
исключаются, чтобы HITL-решение и его артефакт оставались видимыми.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware

if TYPE_CHECKING:
    from collections.abc import Sequence


def create_context_editing_middleware(
    *,
    max_input_tokens: int,
    trigger_fraction: float,
    keep: int,
    exclude_tools: Sequence[str] = (),
) -> ContextEditingMiddleware[Any, Any]:
    """Создать очистку старых результатов инструментов по доле окна модели.

    Args:
        max_input_tokens: Предел входа модели из `model.profile`.
        trigger_fraction: Доля окна, при превышении которой старые результаты очищаются.
        keep: Сколько последних результатов инструментов сохранять.
        exclude_tools: Имена инструментов, чьи результаты нельзя очищать.

    Returns:
        Новый экземпляр `ContextEditingMiddleware`.

    Raises:
        ValueError: Если предел, доля или окно сохранения вне допустимого диапазона.
    """
    if max_input_tokens <= 0:
        raise ValueError(f'max_input_tokens={max_input_tokens} должен быть положительным')
    if not 0 < trigger_fraction < 1:
        raise ValueError(f'trigger_fraction={trigger_fraction} должен быть в диапазоне (0, 1)')
    if keep < 1:
        raise ValueError(f'keep={keep} должен быть не меньше 1')

    trigger = max(1, int(max_input_tokens * trigger_fraction))
    edit = ClearToolUsesEdit(
        trigger=trigger,
        keep=keep,
        exclude_tools=tuple(exclude_tools),
    )
    return ContextEditingMiddleware(edits=[edit])
