"""Определение и фабрика `TodoListMiddleware` для планирования через инструмент `write_todos`."""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import TodoListMiddleware


def create_todo_list_middleware(
    *,
    system_prompt: str | None = None,
    tool_description: str | None = None,
) -> TodoListMiddleware:
    """Создать новый экземпляр `TodoListMiddleware`.

    Args:
        system_prompt: Кастомная инструкция для системного промпта по работе с
            `write_todos`; при `None` используется стандартный промпт `TodoListMiddleware`.
        tool_description: Кастомное описание инструмента `write_todos`; при `None`
            используется стандартное описание.

    Returns:
        Новый экземпляр `TodoListMiddleware` (`.name == 'TodoListMiddleware'`).
    """
    kwargs: dict[str, Any] = {}
    if system_prompt is not None:
        kwargs['system_prompt'] = system_prompt
    if tool_description is not None:
        kwargs['tool_description'] = tool_description
    return TodoListMiddleware(**kwargs)
