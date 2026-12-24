"""Уровни reasoning: общий allowlist, нормализация и проверка по capability."""

from __future__ import annotations

from typing import Protocol

__all__ = [
    'ALLOWED_REASONING_EFFORTS',
    'DEFAULT_REASONING_EFFORT',
    'REASONING_EFFORT_ORDER',
    'ReasoningCapabilityLike',
    'capability_supports_level',
    'normalize_reasoning_level',
    'validate_reasoning_level',
]

#: Общие уровни reasoning, которые принимает приём хода; конкретную модель
#: дополнительно проверяет capability (см. `capability_supports_level`).
ALLOWED_REASONING_EFFORTS: frozenset[str] = frozenset(
    {'auto', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}
)

#: Уровень по умолчанию: не переопределять профиль модели.
DEFAULT_REASONING_EFFORT = 'auto'

#: Порядок уровней для UI и сообщений об ошибке.
REASONING_EFFORT_ORDER: tuple[str, ...] = (
    'auto',
    'none',
    'minimal',
    'low',
    'medium',
    'high',
    'xhigh',
    'max',
)


class ReasoningCapabilityLike(Protocol):
    """Минимальные поля capability, нужные для проверки уровня reasoning."""

    @property
    def reasoning_supported(self) -> bool | None:
        """Поддержка reasoning либо `None` (неизвестно)."""
        ...

    @property
    def reasoning_levels(self) -> tuple[str, ...]:
        """Известные уровни reasoning."""
        ...

    @property
    def reasoning_toggle(self) -> bool:
        """Можно ли выключить reasoning."""
        ...


def normalize_reasoning_level(value: str | None) -> str:
    """Привести уровень к нижнему регистру; пустое значение означает `auto`."""
    normalized = (value or '').strip().lower()
    return normalized or DEFAULT_REASONING_EFFORT


def validate_reasoning_level(value: str | None) -> str:
    """Нормализовать уровень и проверить его в общем allowlist.

    Raises:
        ValueError: Если значение не входит в `ALLOWED_REASONING_EFFORTS`.
    """
    normalized = normalize_reasoning_level(value)
    if normalized not in ALLOWED_REASONING_EFFORTS:
        allowed = ', '.join(REASONING_EFFORT_ORDER)
        raise ValueError(f'Недопустимый уровень reasoning {value!r}; допустимо: {allowed}')
    return normalized


def capability_supports_level(
    capability: ReasoningCapabilityLike | None,
    level: str,
) -> bool | None:
    """Проверить, допустим ли уровень reasoning для capability модели.

    Args:
        capability: Нормализованная capability (`ModelCapability`/`ModelOptionView`)
            либо `None`, если метаданных нет.
        level: Запрошенный уровень.

    Returns:
        `True` — уровень допустим, `False` — точно не поддержан, `None` —
        capability модели неизвестна (вызывающий выбирает fallback).
    """
    normalized = normalize_reasoning_level(level)
    if normalized == DEFAULT_REASONING_EFFORT:
        return True
    if capability is None:
        return None
    supported = capability.reasoning_supported
    if supported is None:
        return None
    if not supported:
        return False
    levels = {item.strip().lower() for item in capability.reasoning_levels if item.strip()}
    if levels:
        return normalized in levels or (normalized == 'none' and capability.reasoning_toggle)
    return True
