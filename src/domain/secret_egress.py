"""Доменное правило egress секрета: только разрешённый хост назначения.

Секрет из Secret Vault расшифровывается только для доверенной границы egress,
и эта граница обязана сверить хост назначения с `allowed_hosts` строки. Правило
живёт в домене, чтобы его одинаково применяли LLM-провайдер, MCP-транспорт и
прикладные сценарии, а не каждый адаптер по-своему.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from src.domain.secrets_vault import (
    SecretVaultError,
    SecretVaultValidationError,
    normalize_allowed_host,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ['SecretEgressViolationError', 'ensure_egress_allowed', 'secret_host_for_url']


class SecretEgressViolationError(SecretVaultError):
    """Хост назначения не входит в `allowed_hosts` секрета; запрос не отправлен."""


def secret_host_for_url(url: str) -> str:
    """Вернуть нормализованный хост URL для `allowed_hosts` секрета.

    Порт, путь, query и схема в разрешение не входят: `allowed_hosts` хранит
    только имя хоста. Пустой или недопустимый хост — ошибка валидации, а не
    разрешение по умолчанию.

    Raises:
        SecretVaultValidationError: URL без хоста или с недопустимым именем.
    """
    if not isinstance(url, str) or not url.strip():
        raise SecretVaultValidationError('URL для egress пуст.')
    parts = urlsplit(url.strip())
    if parts.scheme not in {'http', 'https'}:
        raise SecretVaultValidationError('URL для egress должен использовать http или https.')
    host = (parts.hostname or '').strip()
    if not host:
        raise SecretVaultValidationError('URL для egress не содержит хоста.')
    return normalize_allowed_host(host)


def ensure_egress_allowed(allowed_hosts: Iterable[str], target_url: str) -> str:
    """Проверить, что хост URL входит в разрешённые хосты секрета.

    Возвращает нормализованный хост назначения. Пустой `allowed_hosts`
    запрещает любой egress: секрет без явно разрешённого хоста не уходит в сеть.

    Raises:
        SecretEgressViolationError: Хост назначения не разрешён.
        SecretVaultValidationError: URL назначения некорректен.
    """
    target = secret_host_for_url(target_url)
    allowed = {normalize_allowed_host(item) for item in allowed_hosts if str(item).strip()}
    if target not in allowed:
        raise SecretEgressViolationError('Хост назначения не разрешён для секрета.')
    return target
