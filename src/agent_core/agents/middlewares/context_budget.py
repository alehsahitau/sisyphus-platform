"""Расчёт контекстного бюджета агента и общий token counter.

Окно модели может прийти из явных серверных метаданных (`context_window`) или
из `model.profile['max_input_tokens']`. При известном окне пороги суммаризации и
очистки результатов инструментов задаются абсолютными токенами, чтобы не
зависеть от профиля внутри `deepagents` и не мутировать общий экземпляр модели.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from langchain.agents.middleware import ClearToolUsesEdit
from langchain_core.messages.utils import count_tokens_approximately

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from langchain_core.language_models import BaseChatModel

    type TokenCounter = Callable[..., int]


def profile_max_input_tokens(model: BaseChatModel | None) -> int | None:
    """Вернуть `profile['max_input_tokens']`, если профиль задаёт положительное целое."""
    if model is None:
        return None
    profile = getattr(model, 'profile', None)
    if not isinstance(profile, dict):
        return None
    value = profile.get('max_input_tokens')
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def resolve_context_window(model: BaseChatModel | None, explicit: int | None = None) -> int | None:
    """Выбрать окно модели: явное значение приоритетнее профиля.

    Raises:
        ValueError: Если явное окно не положительное целое.
    """
    if explicit is not None:
        if isinstance(explicit, bool) or not isinstance(explicit, int) or explicit <= 0:
            raise ValueError(f'context_window={explicit!r} должен быть положительным целым')
        return explicit
    return profile_max_input_tokens(model)


#: Бюджет дословного хвоста `tail_mode='lean'` как доля окна модели и его границы.
LEAN_TAIL_FRACTION = 0.025
LEAN_TAIL_MIN_TOKENS = 4000
LEAN_TAIL_MAX_TOKENS = 20000
#: Разумный fallback, когда окно модели неизвестно.
LEAN_TAIL_FALLBACK_TOKENS = 8000


def lean_tail_token_limit(context_window: int | None) -> int:
    """Вернуть токенный предел дословного хвоста `lean`.

    При известном окне это `clamp(0.025 * window, 4000, 20000)`; без окна —
    фиксированный `LEAN_TAIL_FALLBACK_TOKENS`. Отрицательное окно отклоняется.
    """
    if context_window is None:
        return LEAN_TAIL_FALLBACK_TOKENS
    if context_window <= 0:
        raise ValueError(f'context_window={context_window} должен быть положительным')
    scaled = int(context_window * LEAN_TAIL_FRACTION)
    return max(LEAN_TAIL_MIN_TOKENS, min(LEAN_TAIL_MAX_TOKENS, scaled))


def token_thresholds(
    context_window: int,
    *,
    trigger_fraction: float,
    keep_fraction: float,
) -> tuple[int, int]:
    """Посчитать порог сжатия и удержания в токенах окна модели.

    Raises:
        ValueError: Если окно не положительное или удержание не меньше порога.
    """
    if context_window <= 0:
        raise ValueError(f'context_window={context_window} должен быть положительным')
    trigger = max(1, int(context_window * trigger_fraction))
    keep = max(1, int(context_window * keep_fraction))
    if keep >= trigger:
        raise ValueError(
            f'context_window={context_window} даёт keep={keep} не меньше trigger={trigger}; '
            'окно слишком мало для заданных долей суммаризации'
        )
    return trigger, keep


def usage_aware_token_counter(model: BaseChatModel | None = None) -> TokenCounter:
    """Вернуть приблизительный счётчик, учитывающий usage metadata последней модели."""
    llm_type = str(getattr(model, '_llm_type', '') or '')
    if llm_type.startswith('anthropic-chat'):
        return partial(count_tokens_approximately, use_usage_metadata_scaling=True, chars_per_token=3.3)
    return partial(count_tokens_approximately, use_usage_metadata_scaling=True)


def build_clear_tool_uses_edit(
    *,
    max_input_tokens: int,
    trigger_fraction: float,
    keep: int,
    exclude_tools: Sequence[str] = (),
    clear_tool_inputs: bool = True,
) -> ClearToolUsesEdit:
    """Собрать `ClearToolUsesEdit` с токенным порогом от окна модели.

    Raises:
        ValueError: Если окно, доля или число сохраняемых результатов вне диапазона.
    """
    if max_input_tokens <= 0:
        raise ValueError(f'max_input_tokens={max_input_tokens} должен быть положительным')
    if not 0 < trigger_fraction < 1:
        raise ValueError(f'trigger_fraction={trigger_fraction} должен быть в диапазоне (0, 1)')
    if keep < 1:
        raise ValueError(f'keep={keep} должен быть не меньше 1')

    trigger = max(1, int(max_input_tokens * trigger_fraction))
    return ClearToolUsesEdit(
        trigger=trigger,
        keep=keep,
        clear_tool_inputs=clear_tool_inputs,
        exclude_tools=tuple(exclude_tools),
    )
