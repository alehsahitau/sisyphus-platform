"""Доменные порты (Ports) — интерфейсы инверсии зависимостей (`typing.Protocol`).

Назначение:
    Абстрактные контракты, которые реализуются в `src/infrastructure/`:
    - `UserRepositoryPort` — учётные записи и статусы онбординга;
    - `ObjectStorePort` — приватное объектное хранилище тяжёлых байтов.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.domain.entities import User
    from src.domain.value_objects import OnboardingStatus


@runtime_checkable
class UserRepositoryPort(Protocol):
    """Порт репозитория учётных записей пользователей (`users`)."""

    async def get_by_id(self, user_id: str) -> User | None:
        """Найти пользователя по стабильному внутреннему `user.id`."""
        ...

    async def get_by_username(self, username: str) -> User | None:
        """Найти пользователя по логину / email."""
        ...

    async def save(self, user: User) -> User:
        """Сохранить или обновить пользователя."""
        ...

    async def update_onboarding_status(self, user_id: str, status: OnboardingStatus) -> User:
        """Обновить статус онбординга пользователя с проверкой допустимости перехода."""
        ...


@runtime_checkable
class ObjectStorePort(Protocol):
    """Порт приватного объектного хранилища для тяжёлых байтов (вложения, экспорты).

    Байты — самый тяжёлый и короткоживущий слой данных: после извлечения
    текста они нужны только для повторной обработки, поэтому живут вне БД и
    удаляются по TTL. Ключ непрозрачен для домена: формат ключа задаёт
    адаптер, а не вызывающий код.
    """

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = 'application/octet-stream',
        sha256: str = '',
    ) -> None:
        """Записать объект целиком.

        Raises:
            Exception: Любая ошибка транспорта пробрасывается: вызывающий код
                обязан трактовать недоступное хранилище как отказ операции.
        """
        ...

    async def get(self, key: str) -> bytes | None:
        """Вернуть байты объекта либо `None`, если объекта нет (например, истёк TTL)."""
        ...

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно; вернуть `True`, если объект существовал."""
        ...

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты с префиксом; вернуть число удалённых."""
        ...

    async def exists(self, key: str) -> bool:
        """Проверить наличие объекта без чтения байтов."""
        ...


__all__ = [
    'ObjectStorePort',
    'UserRepositoryPort',
]
