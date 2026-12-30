"""Подключение sandbox-workspace к декларативным спекам продуктовых агентов.

Спеки остаются декларативными: composition root решает, включён ли sandbox,
и только тогда расширяет capabilities до записи/shell и добавляет
материализованный backend. Саб-агенты получают тот же backend, но сохраняют
свои ограничения (например, read-only ревьюер).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

    from src.agent_core.agents.settings import AgentCapabilities, AgentSpec, AsyncSubAgentSpec

__all__ = ['SANDBOX_WORKSPACE_PROMPT', 'with_sandbox_workspace']

#: Инструкция модели о материализованном workspace; добавляется только при
#: активном sandbox, чтобы обычный VFS-промпт не менялся.
SANDBOX_WORKSPACE_PROMPT = (
    '\n\n<workspace>\n'
    'У тебя есть материализованный постоянный workspace в каталоге `/workspace` '
    '(он сохраняется между запусками этого разговора). Создавай и изменяй файлы '
    'в `/workspace`, shell-команды выполняются в изолированной песочнице без сети. '
    'Каталог `/skills/` — неизменяемая библиотека скиллов, его нельзя менять.\n'
    '</workspace>'
)


def with_sandbox_workspace(spec: AgentSpec, backend: BackendProtocol) -> AgentSpec:
    """Вернуть спеку с материализованным workspace и включёнными write/shell.

    Корневой продуктовый агент получает `filesystem_mode='all'` и
    `allow_shell_execute=True`; саб-агенты получают тот же backend, но их
    собственные ограничения (например, `read_only`) сохраняются.
    """
    capabilities: AgentCapabilities = spec.capabilities
    async_subagents: tuple[AsyncSubAgentSpec, ...] = tuple(
        worker.model_copy(update={'backend': backend}) for worker in capabilities.async_subagents
    )
    reviewers = tuple(
        reviewer.model_copy(update={'backend': backend}) for reviewer in capabilities.pre_action_reviewers
    )
    updated_capabilities = capabilities.model_copy(
        update={
            'filesystem_mode': 'all',
            'allow_shell_execute': True,
            'async_subagents': async_subagents,
            'pre_action_reviewers': reviewers,
        }
    )
    return spec.model_copy(
        update={
            'system_prompt': f'{spec.system_prompt}{SANDBOX_WORKSPACE_PROMPT}',
            'backend': backend,
            'capabilities': updated_capabilities,
        }
    )
