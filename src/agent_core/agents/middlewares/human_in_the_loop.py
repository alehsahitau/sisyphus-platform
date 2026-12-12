"""Определение и фабрика `HumanInTheLoopMiddleware` для подтверждения вызовов инструментов.

Нюанс `deepagents`:
    В стандартном сценарии правила прерывания передаются напрямую в параметр
    `create_deep_agent(interrupt_on=...)`: `create_deep_agent()` сам объединяет
    их с `permissions` (в режиме `'interrupt'`), создаёт `HumanInTheLoopMiddleware`
    в конце стека и пробрасывает `interrupt_on` в декларативные субагенты.

    Фабрика `create_human_in_the_loop_middleware()` используется тогда, когда
    требуется явно переопределить `description_prefix`, `edit_notice` или
    `interrupt_mode` через замену по `.name == 'HumanInTheLoopMiddleware'` в
    параметре `middleware=`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import HumanInTheLoopMiddleware

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langchain.agents.middleware.human_in_the_loop import InterruptOnConfig

#: Режим группировки прерываний (`batched` — пакетное решение, `per_tool` — по одному).
type InterruptMode = Literal['batched', 'per_tool']


def create_human_in_the_loop_middleware(
    interrupt_on: Mapping[str, bool | InterruptOnConfig],
    *,
    description_prefix: str = 'Выполнение инструмента требует подтверждения пользователя',
    edit_notice: str | None = None,
    interrupt_mode: InterruptMode = 'batched',
) -> HumanInTheLoopMiddleware[Any, Any]:
    """Создать новый экземпляр `HumanInTheLoopMiddleware`.

    Args:
        interrupt_on: Словарь `имя_инструмента -> bool | InterruptOnConfig`.
        description_prefix: Префикс описания в запросе подтверждения.
        edit_notice: Заметка для модели, если ревьюер отредактировал аргументы вызова;
            при `None` используется дефолт `HumanInTheLoopMiddleware`.
        interrupt_mode: Режим прерывания (`'batched'` или `'per_tool'`).

    Returns:
        Новый экземпляр `HumanInTheLoopMiddleware` (`.name == 'HumanInTheLoopMiddleware'`).

    Raises:
        ValueError: Если словарь `interrupt_on` пуст.
    """
    if not interrupt_on:
        raise ValueError('create_human_in_the_loop_middleware требует непустой словарь interrupt_on')

    kwargs: dict[str, Any] = {
        'description_prefix': description_prefix,
        'interrupt_mode': interrupt_mode,
    }
    if edit_notice is not None:
        kwargs['edit_notice'] = edit_notice

    return HumanInTheLoopMiddleware(dict(interrupt_on), **kwargs)
