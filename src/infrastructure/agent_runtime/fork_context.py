"""Загрузка сохранённого контекста ветки в первый запуск разговора-ветки."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage, HumanMessage

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.application.shared.dto import RunRequest

_log = get_logger(__name__)

_MESSAGE_PAIR_LEN = 2

#: Провайдер нормализованного контекста ветки по `(conversation_id, user_id)`.
ForkContextProvider = Callable[[str, str], Awaitable[Sequence[tuple[str, str]] | None]]

__all__ = ['ForkContextProvider', 'build_run_graph_input']


async def build_run_graph_input(
    request: RunRequest,
    handle: Any,
    *,
    prompt: str,
    fork_context_provider: ForkContextProvider | None,
) -> Any:
    """Собрать вход первого запуска: seed-сообщения ветки плюс новый prompt.

    Seed применяется только для не-resume запуска, когда провайдер вернул
    непустой контекст, а checkpoint треда ещё не содержит сообщений. Ошибка
    провайдера или проверки checkpoint не теряет ход: возвращается обычный prompt.
    """
    if fork_context_provider is None or not request.conversation_id:
        return prompt
    # Сначала checkpoint: у повторных ходов обычного разговора контекст ветки
    # не читается из БД и не тратит запрос впустую.
    if await _checkpoint_has_messages(handle, request) is not False:
        return prompt
    context = await _load_fork_context(fork_context_provider, request)
    if not context:
        return prompt
    messages: list[HumanMessage | AIMessage] = []
    for item in context:
        if not (isinstance(item, (tuple, list)) and len(item) == _MESSAGE_PAIR_LEN):
            continue
        role, content = item
        if not isinstance(role, str) or not isinstance(content, str):
            continue
        if role == 'user':
            messages.append(HumanMessage(content=content))
        elif role == 'assistant':
            messages.append(AIMessage(content=content))
    if not messages:
        return prompt
    messages.append(HumanMessage(content=prompt))
    _log.debug(
        'fork-контекст загружен в первый ход ветки',
        extra={
            'run_id': request.run_id,
            'conversation_id': request.conversation_id,
            'count': len(messages) - 1,
        },
    )
    return {'messages': messages}


async def _load_fork_context(
    provider: ForkContextProvider,
    request: RunRequest,
) -> Sequence[tuple[str, str]] | None:
    """Прочитать контекст ветки; сбой остаётся предупреждением."""
    try:
        return await provider(request.conversation_id, request.user_id)
    except Exception as exc:  # noqa: BLE001 - контекст ветки не должен терять ход
        _log.warning(
            'не удалось прочитать fork-контекст разговора',
            extra={
                'run_id': request.run_id,
                'conversation_id': request.conversation_id,
                'error_type': type(exc).__name__,
            },
        )
        return None


async def _checkpoint_has_messages(handle: Any, request: RunRequest) -> bool | None:
    """Проверить наличие сообщений в checkpoint; `None` — проверка не удалась."""
    graph = getattr(handle, 'graph', None)
    aget_state = getattr(graph, 'aget_state', None)
    if aget_state is None:
        _log.warning(
            'граф не отдаёт состояние checkpoint: fork-контекст не загружен',
            extra={'run_id': request.run_id, 'conversation_id': request.conversation_id},
        )
        return None
    try:
        state = await aget_state({'configurable': {'thread_id': request.thread_id}})
    except Exception as exc:  # noqa: BLE001 - проверка checkpoint не должна терять ход
        _log.warning(
            'не удалось проверить checkpoint перед загрузкой fork-контекста',
            extra={
                'run_id': request.run_id,
                'conversation_id': request.conversation_id,
                'error_type': type(exc).__name__,
            },
        )
        return None
    if state is None:
        return False
    values = getattr(state, 'values', None)
    if values is None:
        return False
    if not isinstance(values, Mapping):
        return None
    return bool(values.get('messages'))
