"""Определение и фабрика `SubAgentMiddleware` из пакета `deepagents`.

Нюанс `deepagents`:
    В обычном режиме добавлять `SubAgentMiddleware` вручную в `middleware=` **не нужно**:
    достаточно передать `subagents=...` в `create_deep_agent(subagents=...)`, и
    `create_deep_agent()` сам сконструирует и подключит `SubAgentMiddleware` с
    правильным `backend`, `interrupt_on` и `extra_middleware` профиля.

    Фабрика `create_subagent_middleware()` предназначена для продвинутых сценариев,
    когда нужно явно заменить встроенный `SubAgentMiddleware` по совпадению
    `.name == 'SubAgentMiddleware'` (начиная с `deepagents>=0.7`) с кастомными
    `system_prompt`, `task_description` или `private_state_keys`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from deepagents.backends import StateBackend
from deepagents.middleware import SubAgentMiddleware

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import BackendProtocol
    from deepagents.middleware.subagents import CompiledSubAgent, SubAgent


def create_subagent_middleware(
    *,
    subagents: Sequence[SubAgent | CompiledSubAgent],
    backend: BackendProtocol | None = None,
    system_prompt: str | None = None,
    task_description: str | None = None,
    private_state_keys: frozenset[str] | None = None,
    state_schema: type | None = None,
) -> SubAgentMiddleware:
    """Создать новый экземпляр `SubAgentMiddleware` (`deepagents`).

    При передаче в `create_deep_agent(middleware=[...])` заменяет встроенный
    `SubAgentMiddleware` на месте благодаря совпадению `.name == 'SubAgentMiddleware'`.

    Args:
        subagents: Непустая последовательность спецификаций `SubAgent` или
            `CompiledSubAgent`. Для декларативных `SubAgent` при прямом вызове
            этой фабрики должны быть явно заполнены `model`, `tools` и `middleware`.
        backend: Бэкенд виртуальной ФС (`BackendProtocol`); при `None` создаётся
            изолированный `StateBackend()`.
        system_prompt: Переопределение системной инструкции по использованию `task`.
        task_description: Переопределение описания инструмента `task`.
        private_state_keys: Дополнительные ключи состояния родителя, не передаваемые
            в изолированные субагенты.
        state_schema: Кастомная схема состояния субагента.

    Returns:
        Новый экземпляр `SubAgentMiddleware` (`.name == 'SubAgentMiddleware'`).

    Raises:
        ValueError: Если список `subagents` пуст.
    """
    if not subagents:
        raise ValueError('create_subagent_middleware требует хотя бы одного субагента в subagents')

    resolved_backend = backend if backend is not None else StateBackend()
    return SubAgentMiddleware(
        backend=resolved_backend,
        subagents=list(subagents),
        system_prompt=system_prompt,
        task_description=task_description,
        private_state_keys=private_state_keys,
        state_schema=state_schema,
    )
