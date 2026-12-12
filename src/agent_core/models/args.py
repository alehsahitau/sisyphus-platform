"""Матрица аргументов генерации по видам провайдеров.

Модуль отделяет канонические имена аргументов (`temperature`, `max_tokens`)
от имён, которые ожидает конкретный SDK (`num_predict`, `random_seed`).
Сборщики моделей вызывают `managed_values()` и переводят значения в поля
своего конструктора; валидация конфига использует `validate_args_for_kind()`
и `params_conflicts()`, чтобы не отправлять неподдерживаемый аргумент молча.

`params` остаётся escape hatch, но не имеет права перекрывать типизированный
аргумент: в билдерах `**params` идёт после именованных kwargs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.models.settings import ProviderKind

if TYPE_CHECKING:
    from src.agent_core.models.settings import ModelArgsSection

#: Канонические аргументы генерации, которыми управляет каталог `[models.*]`.
MANAGED_ARGS: frozenset[str] = frozenset(
    {
        'temperature',
        'top_p',
        'top_k',
        'min_p',
        'presence_penalty',
        'frequency_penalty',
        'repetition_penalty',
        'seed',
        'max_tokens',
        'reasoning_effort',
        'verbosity',
        'extra_body',
    }
)

#: Аргументы, которые можно явно исключить из запроса через `omit`.
OMITTABLE_ARGS: frozenset[str] = MANAGED_ARGS

#: Поддерживаемые аргументы по виду провайдера.
SUPPORTED_ARGS: dict[ProviderKind, frozenset[str]] = {
    ProviderKind.OLLAMA: frozenset(
        {
            'temperature',
            'top_p',
            'top_k',
            'repetition_penalty',
            'seed',
            'max_tokens',
            'reasoning_effort',
        }
    ),
    ProviderKind.MISTRALAI: frozenset({'temperature', 'top_p', 'seed', 'max_tokens', 'reasoning_effort'}),
    ProviderKind.OPENAI: frozenset(
        {
            'temperature',
            'top_p',
            'presence_penalty',
            'frequency_penalty',
            'seed',
            'max_tokens',
            'reasoning_effort',
            'verbosity',
        }
    ),
    ProviderKind.DEEPSEEK: frozenset(
        {
            'temperature',
            'top_p',
            'presence_penalty',
            'frequency_penalty',
            'seed',
            'max_tokens',
            'reasoning_effort',
        }
    ),
    ProviderKind.OPENAI_COMPATIBLE: frozenset(
        {
            'temperature',
            'top_p',
            'top_k',
            'min_p',
            'presence_penalty',
            'frequency_penalty',
            'repetition_penalty',
            'seed',
            'max_tokens',
            'reasoning_effort',
            'extra_body',
        }
    ),
}

#: Каноническое имя -> имя поля в конструкторе конкретного SDK.
ALIAS_TARGETS: dict[ProviderKind, dict[str, str]] = {
    ProviderKind.OLLAMA: {
        'max_tokens': 'num_predict',
        'repetition_penalty': 'repeat_penalty',
        'reasoning_effort': 'reasoning',
    },
    ProviderKind.MISTRALAI: {
        'seed': 'random_seed',
    },
}


def managed_values(section: ModelArgsSection) -> dict[str, Any]:
    """Вернуть заданные аргументы в канонических именах.

    Args:
        section: Секция аргументов модели.

    Returns:
        Словарь только для заполненных полей; `extra_body` включается, если
        непустой. `omit` не входит в результат.
    """
    values: dict[str, Any] = {}
    for name in MANAGED_ARGS:
        value = getattr(section, name, None)
        if name == 'extra_body':
            if value:
                values[name] = dict(value)
            continue
        if value is not None:
            values[name] = value
    return values


def validate_args_for_kind(kind: ProviderKind, section: ModelArgsSection) -> None:
    """Проверить, что аргументы поддержаны видом провайдера.

    Args:
        kind: Вид провайдера.
        section: Секция аргументов модели.

    Raises:
        ValueError: Если аргумент не поддержан или `omit` содержит неизвестное имя.
    """
    unknown_omit = set(section.omit) - OMITTABLE_ARGS
    if unknown_omit:
        raise ValueError(f'omit содержит неизвестные аргументы: {sorted(unknown_omit)}')

    supported = SUPPORTED_ARGS[kind]
    unsupported = set(managed_values(section)) - supported
    if unsupported:
        raise ValueError(f'Провайдер {kind.value!r} не поддерживает аргументы: {sorted(unsupported)}')
    if section.extra_body and kind is not ProviderKind.OPENAI_COMPATIBLE:
        raise ValueError(f'extra_body разрешён только для openai-compatible профилей, получен {kind.value!r}')


def params_conflicts(
    kind: ProviderKind,
    params: dict[str, Any],
    section: ModelArgsSection,
) -> set[str]:
    """Вернуть ключи `params`, перекрывающие типизированные аргументы.

    Проверяются и канонические имена, и имена полей конкретного SDK:
    `max_tokens` в секции конфликтует с `num_predict` в `params` для Ollama,
    `seed` — с `random_seed` для Mistral.

    Args:
        kind: Вид провайдера.
        params: Сырые kwargs конструктора.
        section: Секция аргументов модели.

    Returns:
        Множество конфликтующих ключей `params`.
    """
    if not params:
        return set()
    configured = set(managed_values(section))
    aliases = ALIAS_TARGETS.get(kind, {})
    forbidden = configured | {aliases[name] for name in configured if name in aliases}
    if section.extra_body and 'extra_body' in params:
        forbidden.add('extra_body')
    return set(params) & forbidden


def omit_param_keys(kind: ProviderKind, omit: tuple[str, ...]) -> set[str]:
    """Вернуть ключи `params`, которые нужно удалить при `omit`.

    Args:
        kind: Вид провайдера.
        omit: Канонические имена исключаемых аргументов.

    Returns:
        Канонические имена и их SDK-алиасы.
    """
    aliases = ALIAS_TARGETS.get(kind, {})
    keys = set(omit)
    keys.update(aliases[name] for name in omit if name in aliases)
    return keys
