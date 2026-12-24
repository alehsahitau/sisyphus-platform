"""Фабрика `SummarizationMiddleware` из `deepagents` для управления окном контекста.

`create_deep_agent()` по умолчанию ставит суммаризатор с `.name ==
'SummarizationMiddleware'`. Переданный экземпляр заменяет встроенный по этому
имени на месте, поэтому история выгружается в тот же backend, что и файлы агента.
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal

from deepagents.middleware.summarization import SummarizationMiddleware, _is_context_overflow

from src.agent_core.agents.middlewares.context_budget import profile_max_input_tokens

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from deepagents.backends.protocol import BackendProtocol
    from langchain.agents.middleware import ClearToolUsesEdit
    from langchain.agents.middleware.context_editing import TokenCounter
    from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
    from langchain_core.language_models import BaseChatModel

#: Тип спецификации порога/окна удержания для `SummarizationMiddleware`.
type SummarizationWindowSpec = (
    tuple[Literal['messages'], int] | tuple[Literal['tokens'], int] | tuple[Literal['fraction'], float]
)


def model_max_input_tokens(model: BaseChatModel | None) -> int | None:
    """Вернуть `profile['max_input_tokens']`, если профиль задаёт целое число токенов."""
    return profile_max_input_tokens(model)


class ContextEditSummarizationMiddleware(SummarizationMiddleware):
    """Суммаризатор, применяющий очистку tool results до проверки порога сжатия.

    Наследует state-схему `deepagents`, поэтому `_summarization_event` и
    offload истории остаются штатными. Если очистка опускает запрос ниже порога
    суммаризации, модель получает edited request без изменения state; иначе
    делегирует штатной суммаризации по исходной истории.
    """

    excluded_as = SummarizationMiddleware

    def __init__(
        self,
        model: BaseChatModel | str,
        *,
        backend: BackendProtocol,
        clear_tool_uses_edit: ClearToolUsesEdit,
        **kwargs: Any,
    ) -> None:
        """Собрать суммаризатор с очисткой результатов до проверки порога."""
        super().__init__(model, backend=backend, **kwargs)
        self._clear_tool_uses_edit = clear_tool_uses_edit

    @property
    def name(self) -> str:
        """Вернуть публичный слот `SummarizationMiddleware` для замены core."""
        return 'SummarizationMiddleware'

    def _edited_request(self, request: ModelRequest[Any]) -> ModelRequest[Any] | None:
        """Вернуть request после очистки, если она опускает токены ниже порога."""
        effective = self._get_effective_messages(request)
        total = self._count_tokens(effective, request.system_message, request.tools)
        if not self._should_summarize(effective, total):
            return None
        edited = deepcopy(list(effective))
        self._clear_tool_uses_edit.apply(edited, count_tokens=self.token_counter)
        edited_total = self._count_tokens(edited, request.system_message, request.tools)
        if self._should_summarize(edited, edited_total):
            return None
        return request.override(messages=edited)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Сначала очистить результаты инструментов, затем при необходимости сжать историю."""
        edited = self._edited_request(request)
        if edited is None:
            return super().wrap_model_call(request, handler)
        try:
            return handler(edited)
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            return super().wrap_model_call(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Асинхронный twin: очистка до суммаризации на копии запроса."""
        edited = self._edited_request(request)
        if edited is None:
            return await super().awrap_model_call(request, handler)
        try:
            return await handler(edited)
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            return await super().awrap_model_call(request, handler)


def create_summarization_middleware(  # noqa: PLR0913 - явный DI суммаризатора
    model: BaseChatModel,
    *,
    backend: BackendProtocol,
    trigger: SummarizationWindowSpec = ('messages', 60),
    keep: SummarizationWindowSpec = ('messages', 20),
    trim_tokens_to_summarize: int | None = 4000,
    summary_prompt: str | None = None,
    truncate_args_settings: Mapping[str, Any] | None = None,
    token_counter: TokenCounter | None = None,
    clear_tool_uses_edit: ClearToolUsesEdit | None = None,
) -> SummarizationMiddleware:
    """Создать суммаризатор с выгрузкой вытесненной истории в общий backend агента.

    Args:
        model: Модель, сжимающая историю диалога.
        backend: Тот же backend, что у графа агента; второй экземпляр не создаётся.
        trigger: Условие запуска суммаризации.
        keep: Сколько последних сообщений/токенов/доли окна оставлять без сжатия.
        trim_tokens_to_summarize: Лимит токенов старой истории, подаваемой в модель.
        summary_prompt: Кастомный промпт; при `None` используется промпт `deepagents`.
        truncate_args_settings: Настройки укорачивания аргументов инструментов
            в старых сообщениях; `None` отключает укорачивание.
        token_counter: Общий usage-aware счётчик токенов; при `None` остаётся
            штатный счётчик `deepagents`.
        clear_tool_uses_edit: Очистка результатов инструментов перед проверкой
            порога суммаризации; при `None` порядок остаётся штатным.

    Returns:
        Экземпляр `deepagents`-суммаризатора (`.name == 'SummarizationMiddleware'`).

    Raises:
        ValueError: Если `keep` в тех же единицах не меньше `trigger`.
    """
    if trigger[0] == keep[0] and keep[1] >= trigger[1]:
        raise ValueError(f'keep={keep} должен быть строго меньше trigger={trigger}')

    kwargs: dict[str, Any] = {
        'model': model,
        'backend': backend,
        'trigger': trigger,
        'keep': keep,
        'trim_tokens_to_summarize': trim_tokens_to_summarize,
    }
    if summary_prompt is not None:
        kwargs['summary_prompt'] = summary_prompt
    if truncate_args_settings is not None:
        kwargs['truncate_args_settings'] = dict(truncate_args_settings)
    if token_counter is not None:
        kwargs['token_counter'] = token_counter
    if clear_tool_uses_edit is not None:
        return ContextEditSummarizationMiddleware(
            clear_tool_uses_edit=clear_tool_uses_edit,
            **kwargs,
        )
    return SummarizationMiddleware(**kwargs)


__all__ = [
    'ContextEditSummarizationMiddleware',
    'SummarizationMiddleware',
    'SummarizationWindowSpec',
    'create_summarization_middleware',
    'model_max_input_tokens',
]
