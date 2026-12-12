"""Бейджи и служебные сообщения на семантических токенах.

Radix рисует soft-бейдж из пары «шаг 3 + шаг 11» своей палитры. Для зелёного и
янтарного это 4.21:1 и 4.25:1 — ниже порога AA для обычного текста, поэтому
фон и текст берутся из токенов состояния: пары подобраны под 4.5:1 и совпадают
с остальной семантикой интерфейса.

Тон сообщения (`error`/`success`/`info`) — та же пара токенов, что у бейджа:
ошибка и подтверждение больше не выглядят одной жёлтой плашкой.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import RADII
from src.ui_reflex.design.tokens import TOKENS

__all__ = ['notice_tone', 'status_badge', 'tone_pair']

#: Роль состояния: фон и текст пары.
_TONES: dict[str, tuple[str, str]] = {
    'neutral': (TOKENS.surface_muted_bg, TOKENS.text_secondary),
    'accent': (TOKENS.accent_subtle_bg, TOKENS.accent_text),
    'success': (TOKENS.success_bg, TOKENS.success_text),
    'warning': (TOKENS.notice_bg, TOKENS.warning_text),
    'danger': (TOKENS.danger_bg, TOKENS.danger_text),
}

#: Тон служебного сообщения → роль состояния. `info` остаётся янтарной: это
#: нейтральное объяснение (пауза, деградация, «занято»), а не успех и не отказ.
_NOTICE_TONES: tuple[tuple[str, str], ...] = (('error', 'danger'), ('success', 'success'))


def tone_pair(tone: Any) -> tuple[Any, Any]:
    """Пара «фон + текст» для роли состояния.

    Args:
        tone: Имя роли (`neutral`, `accent`, `success`, `warning`, `danger`)
            либо `Var`, разрешаемый в одну из ролей на клиенте.

    Returns:
        Фон и цвет текста из токенов; неизвестная роль даёт нейтральную пару.
    """
    if isinstance(tone, str):
        return _TONES[tone]
    default = _TONES['neutral']
    background = rx.match(tone, *[(name, pair[0]) for name, pair in _TONES.items()], default[0])
    color = rx.match(tone, *[(name, pair[1]) for name, pair in _TONES.items()], default[1])
    return background, color


def notice_tone(kind: Any) -> Any:
    """Роль состояния для тона сообщения (`error`/`success`/`info`).

    Литеральный тон разрешается сразу: серверу незачем отдавать клиенту ветвление,
    которое уже известно. Тон из состояния разрешается `rx.match` на клиенте.
    """
    if isinstance(kind, str):
        return dict(_NOTICE_TONES).get(kind, 'warning')
    return rx.match(kind, *_NOTICE_TONES, 'warning')


def status_badge(label: Any, tone: Any = 'neutral', **props: Any) -> rx.Component:
    """Собрать бейдж состояния с контрастной парой «фон + текст».

    Args:
        label: Текст или `Var` с текстом бейджа.
        tone: Роль состояния (`neutral`, `accent`, `success`, `warning`,
            `danger`) либо `Var`, разрешаемый в одну из ролей.
        **props: Дополнительные props `rx.badge` (размер, радиус, id).

    Returns:
        Бейдж с явными цветами; `variant` Radix не используется, иначе он
        перекрасит пару через палитру. Радиус — `RADII.control` (8): при
        `theme.radius = 'large'` Radix считает бейджу `max(4.5px, 0)`, и он
        выглядит почти квадратным.
    """
    background, color = tone_pair(tone)
    component: rx.Component = rx.badge(
        label,
        background=background,
        color=color,
        border_radius=RADII.control,
        **props,
    )
    return component
