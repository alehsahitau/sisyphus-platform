"""Контекст запуска для разрешения секретов по непрозрачным ссылкам.

Инструмент и пользовательский агент собираются на пользователя и живут в кэше
между запусками, поэтому конкретный снимок `secret_refs` нельзя зашить в
замыкание. Исполнитель привязывает `RunSecretAccess` через `ContextVar` на
время чтения потока графа; значение восстанавливается previous-value, а не
`ContextVar.reset(token)`, потому что async-генератор может продвигаться из
разных задач.

Вне запуска контекст пуст: вызов падает на `SecretVaultSecretNotFoundError`, а
не берёт секрет другого запуска того же пользователя.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.domain.secrets_vault import SecretScope, SecretVaultSecretNotFoundError, coerce_secret_scope

if TYPE_CHECKING:
    from src.application.secrets.dto import RunSecretRef, SecretValue
    from src.application.secrets.service import UserSecretsService

__all__ = [
    'CURRENT_RUN_SECRET_ACCESS',
    'RunSecretAccess',
    'current_run_secret_access',
    'resolve_egress_secret',
    'set_run_secret_access',
]


@dataclass(frozen=True, slots=True)
class RunSecretAccess:
    """Снимок ссылок секретов конкретного запуска и сервис их разрешения.

    Attributes:
        user_id: Владелец запуска (principal).
        refs: Непрозрачные ссылки, сохранённые при приёме запуска.
        service: Secret Vault service с owner-scoped проверкой.
    """

    user_id: str
    refs: tuple[RunSecretRef, ...]
    service: UserSecretsService = field(repr=False)

    def ref_for(self, *, scope: SecretScope | str, binding_key: str) -> RunSecretRef | None:
        """Найти ссылку запуска для области и привязки."""
        normalized_scope = coerce_secret_scope(scope)
        return next(
            (item for item in self.refs if item.scope is normalized_scope and item.binding_key == binding_key),
            None,
        )

    async def resolve(
        self,
        *,
        scope: SecretScope | str,
        binding_key: str,
        target_url: str,
    ) -> SecretValue:
        """Разрешить секрет запуска для egress на `target_url`.

        Raises:
            SecretVaultSecretNotFoundError: В снимке запуска нет этой привязки,
                секрет отозван или принадлежит другому владельцу.
            SecretEgressViolationError: Хост назначения не разрешён секретом.
        """
        ref = self.ref_for(scope=scope, binding_key=binding_key)
        if ref is None:
            raise SecretVaultSecretNotFoundError('Секрет не найден.')
        return await self.service.resolve_ref(self.user_id, ref, target_url=target_url)


_CURRENT_RUN_SECRET_ACCESS: ContextVar[RunSecretAccess | None] = ContextVar(
    'sisyphus_run_secret_access',
    default=None,
)

#: Публичное имя ContextVar для диагностики и тестов контекста.
CURRENT_RUN_SECRET_ACCESS = _CURRENT_RUN_SECRET_ACCESS


def current_run_secret_access() -> RunSecretAccess | None:
    """Вернуть доступ к секретам текущего запуска либо `None` вне запуска."""
    return _CURRENT_RUN_SECRET_ACCESS.get()


def set_run_secret_access(access: RunSecretAccess | None) -> RunSecretAccess | None:
    """Установить контекст и вернуть предыдущее значение для восстановления."""
    previous = _CURRENT_RUN_SECRET_ACCESS.get()
    _CURRENT_RUN_SECRET_ACCESS.set(access)
    return previous


async def resolve_egress_secret(
    *,
    user_id: str,
    scope: SecretScope | str,
    binding_key: str,
    target_url: str,
    service: UserSecretsService | None = None,
) -> SecretValue:
    """Разрешить секрет для egress: из снимка запуска, иначе по активной привязке.

    В worker-исполнении контекст запуска привязан, поэтому используется именно
    снимок `secret_refs` этого запуска. Прямые сценарии (probe в настройках,
    discovery) контекста не имеют и передают сервис для проверки активной
    привязки владельца.

    Raises:
        SecretVaultSecretNotFoundError: Секрет не найден в доступном контексте.
        SecretEgressViolationError: Хост назначения не разрешён.
    """
    access = current_run_secret_access()
    if access is not None and access.user_id == user_id:
        return await access.resolve(scope=scope, binding_key=binding_key, target_url=target_url)
    if service is None:
        raise SecretVaultSecretNotFoundError('Секрет не найден.')
    return await service.resolve_for_binding(
        user_id,
        scope=scope,
        binding_key=binding_key,
        target_url=target_url,
    )
