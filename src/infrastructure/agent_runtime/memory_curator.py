"""Адаптеры куратора памяти: скрытый агент реестра и продуктовая память.

Агент собирается эфемерно (`get_ephemeral_handle`) без общего checkpointer и
вызывается без `thread_id`/`user_id`, поэтому окно данных и результат модели не
оседают в checkpoint пользователя. Все блоки входа — недоверенные данные.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import ValidationError

from src.agent_core.memory import load_product_memory_files
from src.agent_core.memory.curator_contract import CuratorDecision as CuratorDecisionSchema
from src.agent_core.prompts import isolate_untrusted_block
from src.agent_core.registry import MEMORY_CURATOR_ID
from src.application.memory_workspace.curation import MemoryCurationAgentError
from src.application.memory_workspace.dto import CuratorDecision, CuratorOperation, CuratorRequest
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.agent_core.registry import AgentRegistry

__all__ = ['AgentCoreProductMemorySource', 'RegistryMemoryCuratorAgent', 'build_curator_prompt']

_log = get_logger(__name__)


def _format_active_memory(files: Mapping[str, str]) -> str:
    """Отформатировать активные файлы памяти как данные."""
    if not files:
        return '(активной памяти нет)'
    return '\n\n'.join(f'### {path}\n{files[path]}' for path in sorted(files))


def _format_user_edits(request: CuratorRequest) -> str:
    """Отформатировать сводку пользовательских правок и удалений без содержимого."""
    if not request.user_edits:
        return '(пользовательских правок с прошлой актуализации нет)'
    lines: list[str] = []
    for edit in request.user_edits:
        lines.append(
            f'Ревизия {edit.revision_id} (родитель {edit.parent_revision}): '
            f'добавлено={list(edit.added)}; изменено={list(edit.modified)}; удалено={list(edit.deleted)}'
        )
    return '\n'.join(lines)


def _format_conversations(request: CuratorRequest) -> str:
    """Отформатировать новые разговоры: только user и финальный assistant."""
    if not request.conversations:
        return '(новых завершённых разговоров нет)'
    blocks: list[str] = []
    for index, conversation in enumerate(request.conversations, start=1):
        lines = [f'[Разговор {index}]']
        for message in conversation.messages:
            role = 'Пользователь' if message.role == 'user' else 'Ассистент'
            lines.append(f'{role}: {message.content}')
        if not conversation.messages:
            lines.append('(сообщений нет)')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def _format_inbox(request: CuratorRequest) -> str:
    """Отформатировать pending inbox-предложения."""
    if not request.inbox_notes:
        return '(pending inbox-предложений нет)'
    return '\n'.join(f'- {note}' for note in request.inbox_notes)


def _format_product_memory(request: CuratorRequest) -> str:
    """Отформатировать продуктовую память как справочные данные."""
    if not request.product_memory:
        return '(продуктовая память не передана)'
    return '\n\n'.join(f'### {name}\n{request.product_memory[name]}' for name in sorted(request.product_memory))


def build_curator_prompt(request: CuratorRequest) -> str:
    """Собрать вход куратора из изолированных блоков недоверенных данных."""
    blocks = (
        isolate_untrusted_block('active_memory', _format_active_memory(request.memory_files)),
        isolate_untrusted_block('user_edits', _format_user_edits(request)),
        isolate_untrusted_block('new_conversations', _format_conversations(request)),
        isolate_untrusted_block('inbox_notes', _format_inbox(request)),
        isolate_untrusted_block('product_memory', _format_product_memory(request)),
    )
    active = f'Активная ревизия памяти: {request.active_revision if request.active_revision is not None else "нет"}.'
    return f'{active}\n\n' + '\n\n'.join(blocks)


class AgentCoreProductMemorySource:
    """Read-only источник продуктовой памяти из ресурсов пакета агентного ядра."""

    def load_files(self) -> Mapping[str, str]:
        """Вернуть проверенные файлы продуктовой памяти."""
        return load_product_memory_files()


class RegistryMemoryCuratorAgent:
    """Вызов скрытого куратора через эфемерный handle реестра."""

    def __init__(self, *, registry: AgentRegistry) -> None:
        """Сохранить реестр для сборки эфемерного графа на каждый вызов."""
        self._registry = registry

    async def curate(self, request: CuratorRequest) -> CuratorDecision:
        """Получить структурированное решение куратора без checkpoint и identity."""
        prompt = build_curator_prompt(request)
        try:
            handle = await self._registry.get_ephemeral_handle(MEMORY_CURATOR_ID)
            state = await handle.ainvoke(prompt, metadata={'job_id': str(request.job_id)})
        except Exception as exc:
            if isinstance(exc, MemoryCurationAgentError):
                raise
            raise MemoryCurationAgentError('model_failed') from exc
        raw = state.get('structured_response') if isinstance(state, dict) else None
        if raw is None:
            raise MemoryCurationAgentError('model_empty_response')
        try:
            parsed = raw if isinstance(raw, CuratorDecisionSchema) else CuratorDecisionSchema.model_validate(raw)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MemoryCurationAgentError('model_invalid_response') from exc
        return CuratorDecision(
            action=parsed.action,
            operations=tuple(
                CuratorOperation(action=operation.action, path=operation.path, content=operation.content)
                for operation in parsed.operations
            ),
        )
