"""Политика публичной регистрации по профилю и env-флагам.

Безопасный default: на стендах регистрация включена, в production — выключена.
Включить её в prod можно только двумя явными флагами: `ENABLED=1` и
`ALLOW_PUBLIC=1`. Preflight ловит половинчатую настройку до релиза, а
`registration_enabled` применяет ту же политику в рантайме.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.config.app_config import TRUTHY_VALUES, Environment

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'REGISTRATION_ALLOW_PUBLIC_ENV',
    'REGISTRATION_ENABLED_ENV',
    'registration_enabled',
]

#: Явное включение/выключение публичной регистрации.
REGISTRATION_ENABLED_ENV = 'SISYPHUS_REGISTRATION_ENABLED'

#: Второй ключ для production: без него `ENABLED=1` не открывает регистрацию.
REGISTRATION_ALLOW_PUBLIC_ENV = 'SISYPHUS_REGISTRATION_ALLOW_PUBLIC'


def _flag(env: Mapping[str, str], name: str) -> bool:
    """Прочитать булев флаг (`1/true/yes/on`)."""
    return env.get(name, '').strip().lower() in TRUTHY_VALUES


def registration_enabled(env: Mapping[str, str], profile: Environment) -> bool:
    """Разрешена ли публичная регистрация на этом стенде.

    Args:
        env: Окружение процесса (чтение без побочных эффектов).
        profile: Профиль запуска (`local`/`test`/`prod`).

    Returns:
        `True`, если регистрация открыта. В prod — только при двух явных
        флагах; на остальных профилях — если флаг не выставлен в `0`.
    """
    raw = env.get(REGISTRATION_ENABLED_ENV)
    explicit = (
        profile is not Environment.PROD if raw is None or not raw.strip() else raw.strip().lower() in TRUTHY_VALUES
    )
    if profile is Environment.PROD:
        return explicit and _flag(env, REGISTRATION_ALLOW_PUBLIC_ENV)
    return explicit
