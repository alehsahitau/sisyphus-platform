"""Общие helper'ы workspace-стейтов: подтверждённый principal и роль.

Функции принимают состояние параметром, а не наследуются: Reflex не переносит
event-хендлеры из обычных mixin'ов, поэтому общая логика живёт в plain-модуле.
"""

from __future__ import annotations

from typing import Any

from src.application.identity.user_locale import DEFAULT_LOCALE, normalize_locale
from src.ui_reflex.auth.state import PrincipalState

__all__ = ['ensure_principal', 'ensure_principal_and_role']


async def ensure_principal(state: Any) -> str | None:
    """Вернуть user_id подтверждённой сессии и обновить locale-зеркало."""
    try:
        principal: Any = await state.get_state(PrincipalState)
    except Exception:  # noqa: BLE001 - вне event-контекста сессии нет
        return None
    user_id = str(await principal.ensure_valid() or '')
    state.locale = normalize_locale(str(getattr(principal, 'locale', '') or DEFAULT_LOCALE))
    return user_id or None


async def ensure_principal_and_role(state: Any) -> tuple[str | None, str]:
    """Вернуть подтверждённый principal и его роль для серверной ACL-проверки."""
    try:
        principal: Any = await state.get_state(PrincipalState)
    except Exception:  # noqa: BLE001 - вне event-контекста роли нет
        return None, 'user'
    user_id = str(await principal.ensure_valid() or '')
    state.locale = normalize_locale(str(getattr(principal, 'locale', '') or DEFAULT_LOCALE))
    return (user_id or None), str(getattr(principal, 'role', 'user') or 'user')
