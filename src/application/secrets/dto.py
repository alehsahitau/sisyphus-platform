"""DTO Secret Vault без шифротекста и открытых значений."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.domain.secrets_vault import (
    SecretScope,
    SecretVaultValidationError,
    coerce_secret_scope,
    validate_binding_key,
    validate_secret_id,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

__all__ = [
    'RunSecretRef',
    'SecretValue',
    'UserSecretMetadata',
    'parse_run_secret_refs',
]

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class SecretValue:
    """Расшифрованное значение для доверенной границы egress.

    `repr`/`str` не раскрывают значение: случайный лог или исключение не
    должны печатать секрет. Значение доступно только явным `reveal()`.
    """

    _value: str

    def reveal(self) -> str:
        """Вернуть открытое значение вызывающему egress-границы."""
        return self._value

    def __repr__(self) -> str:
        """Скрыть значение в отладочном представлении."""
        return 'SecretValue(***)'

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class UserSecretMetadata:
    """Метаданные секрета владельца: без ciphertext, nonce и открытого значения.

    Attributes:
        secret_id: Идентификатор строки Secret Vault.
        scope: Область назначения секрета.
        binding_key: Ключ привязки внутри области.
        display_hint: Короткая маска (не длиннее 12 символов).
        allowed_hosts: Разрешённые хосты для egress (нормализованные).
        created_at: Время создания записи.
        updated_at: Время последнего изменения.
        last_used_at: Время последнего успешного разрешения, если было.
        revoked_at: Время отзыва; `None` — секрет активен.
    """

    secret_id: str
    scope: SecretScope
    binding_key: str
    display_hint: str
    allowed_hosts: tuple[str, ...]
    created_at: datetime
    updated_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunSecretRef:
    """Непрозрачная ссылка секрета в durable-входе запуска.

    Значение сюда не входит: запуск хранит только идентификатор строки Secret
    Vault, область и привязку. Worker по этой ссылке снова обращается к Vault,
    проверяя владельца и актуальность (отзыв действует до следующей попытки).

    Attributes:
        secret_id: Идентификатор строки `app.user_secrets`.
        scope: Область секрета (`llm_provider`/`user_mcp`/...).
        binding_key: Привязка внутри области (`provider.<id>`, `mcp.<id>`).
    """

    secret_id: str
    scope: SecretScope
    binding_key: str

    def __post_init__(self) -> None:
        """Проверить все компоненты ссылки до записи и чтения."""
        object.__setattr__(self, 'secret_id', validate_secret_id(self.secret_id))
        object.__setattr__(self, 'scope', coerce_secret_scope(self.scope))
        object.__setattr__(self, 'binding_key', validate_binding_key(self.binding_key))

    def to_dict(self) -> dict[str, str]:
        """Сериализовать ссылку в JSON-примитивы без значения секрета."""
        return {
            'secret_id': self.secret_id,
            'scope': self.scope.value,
            'binding_key': self.binding_key,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RunSecretRef:
        """Восстановить ссылку из JSON; лишние поля (включая сырое значение) игнорируются.

        Raises:
            SecretVaultValidationError: Обязательные поля отсутствуют или невалидны.
        """
        if not isinstance(raw, Mapping):
            raise SecretVaultValidationError('Ссылка на секрет должна быть объектом.')
        try:
            secret_id = raw['secret_id']
            scope = raw['scope']
            binding_key = raw['binding_key']
        except KeyError as exc:
            raise SecretVaultValidationError('Ссылка на секрет не содержит обязательного поля.') from exc
        return cls(secret_id=secret_id, scope=scope, binding_key=binding_key)


def parse_run_secret_refs(raw: Iterable[Mapping[str, Any]] | None) -> tuple[RunSecretRef, ...]:
    """Разобрать список ссылок из `app.run_inputs.secret_refs`.

    Некорректные элементы пропускаются: повреждённая строка не должна ломать
    запуск, а сырые поля значения никогда не читаются и не возвращаются.
    """
    if not raw:
        return ()
    refs: list[RunSecretRef] = []
    for item in raw:
        try:
            refs.append(RunSecretRef.from_dict(item))
        except (SecretVaultValidationError, TypeError) as exc:
            _log.warning(
                'ссылка секрета запуска пропущена',
                extra={'error_type': type(exc).__name__},
            )
            continue
    return tuple(refs)
