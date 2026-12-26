"""Доменные режимы адаптивной автономии и жёсткий приоритет P0.

Режим задаёт пользователь, а не модель: `manual` сохраняет прежний HITL,
`high` разрешает авто-резолв только локальных не-P0 действий через decision
model, `unattended` дополнительно разрешает MCP read/write. P0 (обращения в
поддержку, destructive и неизвестные MCP, незнакомые виды) всегда остаётся
ручным HITL — ни один классификатор не может разрешить его автономно.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    'AUTONOMY_MODES',
    'AutonomyMode',
    'AutonomyOutcome',
    'AutonomyPriority',
    'parse_autonomy_mode',
]


class AutonomyMode(StrEnum):
    """Режим автономии пользователя для не-P0 действий HITL."""

    MANUAL = 'manual'
    HIGH = 'high'
    UNATTENDED = 'unattended'


class AutonomyOutcome(StrEnum):
    """Исход проверки автономии для предложения."""

    ASK_USER = 'ask_user'
    SILENT_EXECUTE = 'silent_execute'


class AutonomyPriority(StrEnum):
    """Приоритет действия: P0 — только человек, non_p0 — кандидат на авто-резолв."""

    P0 = 'p0'
    NON_P0 = 'non_p0'


#: Полный набор режимов в порядке показа пользователю.
AUTONOMY_MODES: tuple[AutonomyMode, ...] = (
    AutonomyMode.MANUAL,
    AutonomyMode.HIGH,
    AutonomyMode.UNATTENDED,
)


def parse_autonomy_mode(value: AutonomyMode | str) -> AutonomyMode:
    """Разобрать режим из enum или строки без учёта регистра и пробелов.

    Raises:
        ValueError: Значение не входит в `AUTONOMY_MODES`.
    """
    if isinstance(value, AutonomyMode):
        return value
    normalized = str(value).strip().lower()
    try:
        return AutonomyMode(normalized)
    except ValueError as exc:
        raise ValueError(f'Неизвестный режим автономии: {value!r}') from exc
