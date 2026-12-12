"""Определение и фабрика `SummarizationMiddleware` для управления окном контекста.

Нюанс `deepagents>=0.7`:
    `create_deep_agent()` по умолчанию включает собственный суммаризатор с
    именем `.name == 'SummarizationMiddleware'`. Если передать экземпляр,
    созданный `create_summarization_middleware()`, в параметр `middleware=`,
    `create_deep_agent()` заменит встроенный суммаризатор **на месте** по
    совпадению `.name`, сохранив позицию в базовом стеке.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware import SummarizationMiddleware

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

#: Тип спецификации порога/окна удержания для `SummarizationMiddleware`.
type SummarizationWindowSpec = (
    tuple[Literal['messages'], int] | tuple[Literal['tokens'], int] | tuple[Literal['fraction'], float]
)


def create_summarization_middleware(
    model: BaseChatModel,
    *,
    trigger: SummarizationWindowSpec = ('messages', 60),
    keep: SummarizationWindowSpec = ('messages', 20),
    trim_tokens_to_summarize: int | None = 4000,
    summary_prompt: str | None = None,
) -> SummarizationMiddleware[Any]:
    """Создать новый экземпляр `SummarizationMiddleware` с явно внедрённой моделью.

    Args:
        model: Экземпляр `BaseChatModel`, выполняющий сжатие истории диалога.
        trigger: Условие запуска суммаризации (по умолчанию `('messages', 60)`).
        keep: Сколько последних сообщений/токенов оставлять несжатыми
            (по умолчанию `('messages', 20)`).
        trim_tokens_to_summarize: Лимит токенов, подаваемых в суммаризатор за раз.
        summary_prompt: Опциональный кастомный промпт суммаризации; при `None`
            используется встроенный промпт `SummarizationMiddleware`.

    Returns:
        Новый экземпляр `SummarizationMiddleware` (`.name == 'SummarizationMiddleware'`).

    Raises:
        ValueError: Если оба параметра `trigger` и `keep` заданы в одинаковых единицах
            и `keep >= trigger`.
    """
    if trigger[0] == keep[0] and keep[1] >= trigger[1]:
        raise ValueError(f'keep={keep} должен быть строго меньше trigger={trigger}')

    kwargs: dict[str, Any] = {
        'model': model,
        'trigger': trigger,
        'keep': keep,
        'trim_tokens_to_summarize': trim_tokens_to_summarize,
    }
    if summary_prompt is not None:
        kwargs['summary_prompt'] = summary_prompt

    return SummarizationMiddleware(**kwargs)
