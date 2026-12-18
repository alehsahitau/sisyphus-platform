"""Фабрика `SummarizationMiddleware` из `deepagents` для управления окном контекста.

`create_deep_agent()` по умолчанию ставит суммаризатор с `.name ==
'SummarizationMiddleware'`. Переданный экземпляр заменяет встроенный по этому
имени на месте, поэтому история выгружается в тот же backend, что и файлы агента.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from deepagents.middleware.summarization import SummarizationMiddleware

if TYPE_CHECKING:
    from collections.abc import Mapping

    from deepagents.backends.protocol import BackendProtocol
    from langchain_core.language_models import BaseChatModel

#: Тип спецификации порога/окна удержания для `SummarizationMiddleware`.
type SummarizationWindowSpec = (
    tuple[Literal['messages'], int] | tuple[Literal['tokens'], int] | tuple[Literal['fraction'], float]
)


def model_max_input_tokens(model: BaseChatModel | None) -> int | None:
    """Вернуть `profile['max_input_tokens']`, если профиль задаёт целое число токенов."""
    if model is None:
        return None
    profile = getattr(model, 'profile', None)
    if not isinstance(profile, dict):
        return None
    value = profile.get('max_input_tokens')
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def create_summarization_middleware(
    model: BaseChatModel,
    *,
    backend: BackendProtocol,
    trigger: SummarizationWindowSpec = ('messages', 60),
    keep: SummarizationWindowSpec = ('messages', 20),
    trim_tokens_to_summarize: int | None = 4000,
    summary_prompt: str | None = None,
    truncate_args_settings: Mapping[str, Any] | None = None,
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

    return SummarizationMiddleware(**kwargs)
