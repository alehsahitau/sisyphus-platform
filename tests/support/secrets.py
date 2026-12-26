"""Тестовые помощники Secret Vault: реальный сервис поверх in-memory репозитория."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from typing import TYPE_CHECKING

from src.application.secrets.dto import RunSecretRef
from src.application.secrets.run_context import RunSecretAccess, set_run_secret_access
from src.application.secrets.service import UserSecretsService
from src.domain.secret_bindings import mcp_server_binding_key
from src.domain.secrets_vault import SecretScope
from src.infrastructure.security.secrets_vault import EnvelopeSecretCipher, EnvKekProvider
from tests.support.storage.secrets_repository import InMemoryUserSecretRepository

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from src.application.secrets.dto import UserSecretMetadata

__all__ = [
    'MCPSecretFixture',
    'bind_test_run_secrets',
    'build_test_secrets_service',
    'save_test_secret',
]

#: Тестовый 32-байтный KEK (не секрет стенда).
_TEST_KEK_ENV = {'SISYPHUS_SECRETS_KEK_V1': base64.b64encode(b't' * 32).decode('ascii')}


def build_test_secrets_service(*, repository: InMemoryUserSecretRepository | None = None) -> UserSecretsService:
    """Собрать реальный `UserSecretsService` с тестовым KEK и in-memory хранилищем."""
    cipher = EnvelopeSecretCipher(kek_provider=EnvKekProvider(active_version=1, env=_TEST_KEK_ENV))
    counter = iter(f'secret-{index}' for index in range(1, 10_000))
    return UserSecretsService(
        repository=repository or InMemoryUserSecretRepository(),
        cipher=cipher,
        id_factory=lambda: next(counter),
    )


async def save_test_secret(
    service: UserSecretsService,
    user_id: str,
    *,
    scope: SecretScope | str = SecretScope.USER_MCP,
    binding_key: str,
    value: str,
    allowed_hosts: Iterable[str] = ('mcp.example.com', 'mcp.example'),
) -> tuple[UserSecretMetadata, RunSecretRef]:
    """Сохранить секрет и вернуть метаданные и непрозрачную ссылку запуска."""
    metadata = await service.save_secret(
        user_id,
        scope=scope,
        binding_key=binding_key,
        value=value,
        allowed_hosts=tuple(allowed_hosts),
    )
    return metadata, RunSecretRef(
        secret_id=metadata.secret_id,
        scope=metadata.scope,
        binding_key=metadata.binding_key,
    )


@contextmanager
def bind_test_run_secrets(
    *,
    user_id: str,
    service: UserSecretsService,
    refs: Iterable[RunSecretRef],
) -> Generator[None]:
    """Привязать снимок ссылок запуска к контексту (как делает executor)."""
    previous = set_run_secret_access(RunSecretAccess(user_id=user_id, refs=tuple(refs), service=service))
    try:
        yield
    finally:
        set_run_secret_access(previous)


class MCPSecretFixture:
    """Тестовый vault-backed аналог старого in-memory store токенов MCP."""

    def __init__(self, service: UserSecretsService | None = None) -> None:
        self.service = service or build_test_secrets_service()
        self._refs: dict[tuple[str, str], RunSecretRef] = {}
        set_run_secret_access(None)

    async def set(self, *, user_id: str, server_id: str, token: str, run_id: str = '') -> None:
        """Сохранить токен в Vault и привязать снимок ссылок пользователя."""
        del run_id
        metadata, ref = await save_test_secret(
            self.service,
            user_id,
            scope=SecretScope.USER_MCP,
            binding_key=mcp_server_binding_key(server_id),
            value=token,
        )
        del metadata
        self._refs[(user_id, server_id)] = ref
        refs = tuple(ref for (uid, _sid), ref in self._refs.items() if uid == user_id)
        set_run_secret_access(RunSecretAccess(user_id=user_id, refs=refs, service=self.service))
