"""Порты Secret Vault: шифрование конверта и хранилище записей."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from src.application.secrets.dto import RunSecretRef, UserSecretMetadata

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from src.domain.secrets_vault import SecretScope

__all__ = [
    'SealedSecret',
    'SecretCipherPort',
    'UserSecretMetadata',
    'UserSecretRecord',
    'UserSecretRefsPort',
    'UserSecretRepositoryPort',
]


@dataclass(frozen=True, slots=True)
class SealedSecret:
    """Криптографический конверт одной строки Secret Vault.

    Attributes:
        ciphertext: AES-256-GCM шифротекст значения вместе с тегом.
        nonce: 12-байтовый nonce шифрования значения.
        wrapped_dek: `wrap_nonce || wrapped_dek` — DEK, обёрнутый KEK версии.
        kek_version: Версия KEK, которой обёрнут DEK.
    """

    ciphertext: bytes
    nonce: bytes
    wrapped_dek: bytes
    kek_version: int


@dataclass(frozen=True, slots=True)
class UserSecretRecord:
    """Полная запись Secret Vault для репозитория и криптографии.

    В application-слой этот объект не выходит за пределы сервиса: наружу
    отдаётся `UserSecretMetadata` без `sealed`.
    """

    secret_id: str
    user_id: str
    scope: SecretScope
    binding_key: str
    display_hint: str
    sealed: SealedSecret
    allowed_hosts: tuple[str, ...]
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


@runtime_checkable
class SecretCipherPort(Protocol):
    """Шифрование и расшифровка значения с привязкой к AAD строки."""

    def wrap(self, plaintext: str, *, aad: bytes) -> SealedSecret:
        """Зашифровать значение и обернуть DEK активным KEK."""
        ...

    def unwrap(self, sealed: SealedSecret, *, aad: bytes) -> str:
        """Проверить AAD/версию KEK и вернуть открытое значение."""
        ...


@runtime_checkable
class UserSecretRepositoryPort(Protocol):
    """Хранилище записей Secret Vault с проверкой владельца в каждом запросе."""

    async def list_for_user(self, *, user_id: str, include_revoked: bool = False) -> list[UserSecretRecord]:
        """Вернуть секреты владельца в порядке последнего изменения."""
        ...

    async def get(self, *, user_id: str, secret_id: str) -> UserSecretRecord | None:
        """Вернуть строку только владельцу; чужая строка неотличима от отсутствия."""
        ...

    async def get_active_by_binding(
        self,
        *,
        user_id: str,
        scope: SecretScope,
        binding_key: str,
    ) -> UserSecretRecord | None:
        """Вернуть активную строку по `(user_id, scope, binding_key)`."""
        ...

    async def upsert(self, record: UserSecretRecord) -> UserSecretRecord:
        """Вставить или обновить активную строку привязки; вернуть сохранённое состояние."""
        ...

    async def revoke(self, *, user_id: str, secret_id: str, revoked_at: datetime) -> bool:
        """Отозвать активный секрет владельца; `False`, если менять нечего."""
        ...

    async def touch(self, *, user_id: str, secret_id: str, used_at: datetime) -> None:
        """Обновить `last_used_at` активного секрета владельца (best-effort)."""
        ...


@runtime_checkable
class UserSecretRefsPort(Protocol):
    """Узкий порт снимка непрозрачных ссылок владельца для приёма запуска."""

    async def refs_for_user(
        self,
        user_id: str,
        *,
        scopes: Sequence[SecretScope] | None = None,
    ) -> tuple[RunSecretRef, ...]:
        """Вернуть активные ссылки секретов владельца без значений."""
        ...
