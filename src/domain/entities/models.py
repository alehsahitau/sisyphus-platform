"""Доменные сущности и агрегаты (Entities & Aggregates).

Инвариант Clean Architecture: в пакете нет импортов внешних фреймворков
(`langchain`, `sqlalchemy`, `httpx`, `phoenix`).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

from src.domain.value_objects import OnboardingStatus


def _utc_now() -> datetime:
    """Вернуть текущее время в UTC (timezone-aware по правилу DTZ)."""
    return datetime.now(tz=UTC)


#: Роли учётной записи; совпадает с CHECK-ограничением `app.users.role`.
type UserRole = Literal['user', 'admin']
USER_ROLES: frozenset[str] = frozenset({'user', 'admin'})

#: Языки интерфейса; совпадает с CHECK-ограничением `app.users.locale`.
type UserLocale = Literal['ru', 'en']
USER_LOCALES: frozenset[str] = frozenset({'ru', 'en'})

#: Язык по умолчанию: анонимный посетитель и аккаунт без явного выбора видят RU.
DEFAULT_LOCALE = 'ru'


@dataclass(frozen=True, slots=True)
class User:
    """Учётная запись пользователя со стабильным внутренним идентификатором.

    Attributes:
        id: Внутренний стабильный идентификатор владельца данных; не email и не
            токен сессии. UI получает его только из проверенной серверной сессии.
        username: Логин или email пользователя.
        role: Роль доступа из закрытого набора `USER_ROLES` (`'user'`, `'admin'`).
            Поле остаётся `str`, пока `UserRole` не распространён на инфраструктурные
            порты; закрытый набор на этой границе держит `__post_init__`.
        onboarding_status: Текущий статус первичного онбординга (`OnboardingStatus`).
        created_at: Момент создания учётной записи (UTC).
        email: Необязательный адрес восстановления доступа (нижний регистр).
        disabled_at: Момент выключения аккаунта; `None` — активен.
        locale: Язык интерфейса из закрытого набора `USER_LOCALES`.
        palette: Имя схемы оформления из конфигурации UI; `None` — схема поставки.
            Набор имён живёт в `config/ui.toml`, поэтому домен его не перечисляет.

    Raises:
        ValueError: Если `id`/`username` пусты, роль или локаль вне допустимого набора.
    """

    id: str
    username: str
    role: str = 'user'
    onboarding_status: OnboardingStatus = OnboardingStatus.REGISTERED
    created_at: datetime = field(default_factory=_utc_now)
    #: Необязательный адрес восстановления доступа; `None` — аккаунт без email.
    email: str | None = None
    #: Момент выключения оператором; `None` — аккаунт активен.
    disabled_at: datetime | None = None
    #: Язык интерфейса аккаунта; переживает устройства, поэтому хранится в профиле.
    locale: str = DEFAULT_LOCALE
    #: Схема оформления; `None` — схема поставки, имя сверяется в конфигурации UI.
    palette: str | None = None

    def __post_init__(self) -> None:
        """Проверить обязательные поля сущности пользователя."""
        if not self.id.strip():
            raise ValueError('User.id не может быть пустым')
        if not self.username.strip():
            raise ValueError('User.username не может быть пустым')
        if self.role not in USER_ROLES:
            raise ValueError(f'User.role должен быть одним из {sorted(USER_ROLES)}, получено {self.role!r}')
        if self.locale not in USER_LOCALES:
            raise ValueError(f'User.locale должен быть одним из {sorted(USER_LOCALES)}, получено {self.locale!r}')

    def with_onboarding_status(self, target: OnboardingStatus) -> User:
        """Вернуть обновлённого пользователя с валидированным переходом статуса онбординга."""
        next_status = self.onboarding_status.transition_to(target)
        return replace(self, onboarding_status=next_status)

    def with_locale(self, locale: str) -> User:
        """Вернуть пользователя с другим языком интерфейса (валидация через `__post_init__`)."""
        return replace(self, locale=locale)


__all__ = [
    'DEFAULT_LOCALE',
    'USER_LOCALES',
    'USER_ROLES',
    'User',
    'UserLocale',
    'UserRole',
]
