"""Сценарии Secret Vault: сохранение, список, отзыв и разрешение секрета.

Границы:
    * значение секрета не логируется и не возвращается в метаданных;
    * каждый запрос адресуется владельцу (`user_id` из principal), чужая
      строка для владельца выглядит как отсутствующая;
    * один активный секрет на `(user_id, scope, binding_key)`: повторное
      сохранение обновляет конверт, маску и разрешённые хосты, сохраняя
      `secret_id`, и не плодит дубли;
    * отзыв идемпотентен: повторный вызов возвращает `False` без ошибки;
    * расшифровка выполняется только доверенной границей egress и только для
      активного секрета владельца.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.secrets.dto import RunSecretRef, SecretValue, UserSecretMetadata
from src.application.secrets.ports import UserSecretRecord
from src.domain.secret_egress import ensure_egress_allowed
from src.domain.secrets_vault import (
    SecretScope,
    SecretVaultError,
    SecretVaultSecretNotFoundError,
    SecretVaultSecretRevokedError,
    SecretVaultValidationError,
    coerce_secret_scope,
    normalize_allowed_hosts,
    normalize_secret_value,
    secret_aad,
    secret_display_hint,
    validate_binding_key,
    validate_secret_id,
    validate_user_id,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.application.secrets.ports import SecretCipherPort, UserSecretRepositoryPort

__all__ = ['UserSecretsService']

_log = logging.getLogger(__name__)

#: Попытки согласовать `secret_id` при гонке первого сохранения одной привязки.
_SAVE_ID_RETRY_ATTEMPTS = 2


class UserSecretsService:
    """Прикладной сервис Secret Vault с явными зависимостями."""

    def __init__(
        self,
        *,
        repository: UserSecretRepositoryPort,
        cipher: SecretCipherPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            repository: Хранилище записей Secret Vault с owner-scoped SQL.
            cipher: Шифр конверта (AES-256-GCM + KEK).
            clock: Источник времени (тесты); по умолчанию UTC-время.
            id_factory: Генератор `secret_id` (тесты); по умолчанию uuid4 hex.
        """
        self._repository = repository
        self._cipher = cipher
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def save_secret(
        self,
        user_id: str,
        *,
        scope: SecretScope | str,
        binding_key: str,
        value: object,
        allowed_hosts: Sequence[str] = (),
        secret_id: str | None = None,
    ) -> UserSecretMetadata:
        """Сохранить секрет владельца и вернуть метаданные без значения.

        `value` принимает строку или `SecretStr` (`get_secret_value()`); края
        значения обрезаются, внутренние пробелы и переводы строк сохраняются.
        Для существующей активной привязки обновляется её строка с тем же
        `secret_id`.

        Raises:
            SecretVaultValidationError: Некорректные идентификаторы, привязка,
                хосты, значение или конфликт переданного `secret_id`.
            SecretVaultKeyError: Активный KEK не настроен или некорректен.
        """
        actor = validate_user_id(user_id)
        normalized_scope = coerce_secret_scope(scope)
        normalized_binding = validate_binding_key(binding_key)
        normalized_value = normalize_secret_value(_secret_text(value))
        hosts = normalize_allowed_hosts(allowed_hosts)
        requested_id = validate_secret_id(secret_id) if secret_id is not None else None

        now = self._clock()
        existing = await self._repository.get_active_by_binding(
            user_id=actor,
            scope=normalized_scope,
            binding_key=normalized_binding,
        )
        if existing is not None:
            if requested_id is not None and requested_id != existing.secret_id:
                raise SecretVaultValidationError('secret_id не совпадает с активным секретом этой привязки.')
            target_id = existing.secret_id
        else:
            target_id = requested_id or validate_secret_id(self._id_factory())
            if requested_id is not None and await self._repository.get(user_id=actor, secret_id=target_id) is not None:
                raise SecretVaultValidationError('secret_id уже используется.')

        record = self._sealed_record(
            actor=actor,
            scope=normalized_scope,
            binding_key=normalized_binding,
            value=normalized_value,
            hosts=hosts,
            target_id=target_id,
            existing=existing,
            now=now,
        )
        saved = await self._repository.upsert(record)
        # Гонка двух первых сохранений одной привязки: уникальный индекс оставил
        # строку с чужим id, поэтому конверт обязан быть перешифрован под него.
        attempts = 0
        while saved.secret_id != record.secret_id and attempts < _SAVE_ID_RETRY_ATTEMPTS:
            attempts += 1
            record = self._sealed_record(
                actor=actor,
                scope=normalized_scope,
                binding_key=normalized_binding,
                value=normalized_value,
                hosts=hosts,
                target_id=saved.secret_id,
                existing=saved,
                now=now,
            )
            saved = await self._repository.upsert(record)
        if saved.secret_id != record.secret_id:
            raise SecretVaultError('Не удалось согласовать идентификатор секрета при сохранении.')

        _log.info(
            'секрет сохранён',
            extra={
                'user_id': actor,
                'secret_id': saved.secret_id,
                'scope': normalized_scope.value,
                'code': 'secret_saved',
            },
        )
        return _metadata(saved)

    async def list_secrets(
        self,
        user_id: str,
        *,
        include_revoked: bool = False,
    ) -> tuple[UserSecretMetadata, ...]:
        """Вернуть метаданные секретов владельца; по умолчанию без отозванных."""
        actor = validate_user_id(user_id)
        records = await self._repository.list_for_user(user_id=actor, include_revoked=include_revoked)
        return tuple(_metadata(record) for record in records if record.user_id == actor)

    async def get_metadata(self, user_id: str, secret_id: str) -> UserSecretMetadata | None:
        """Вернуть метаданные секрета владельца либо `None` для чужого/отсутствующего."""
        actor = validate_user_id(user_id)
        sid = validate_secret_id(secret_id)
        record = await self._repository.get(user_id=actor, secret_id=sid)
        if record is None or record.user_id != actor:
            return None
        return _metadata(record)

    async def revoke_secret(self, user_id: str, secret_id: str) -> bool:
        """Отозвать активный секрет владельца; повторный отзыв безопасен.

        Returns:
            `True`, если активная строка владельца была отозвана этим вызовом.
        """
        actor = validate_user_id(user_id)
        sid = validate_secret_id(secret_id)
        changed = await self._repository.revoke(user_id=actor, secret_id=sid, revoked_at=self._clock())
        if changed:
            _log.info(
                'секрет отозван',
                extra={'user_id': actor, 'secret_id': sid, 'code': 'secret_revoked'},
            )
        return changed

    async def refs_for_user(
        self,
        user_id: str,
        *,
        scopes: Sequence[SecretScope | str] | None = None,
    ) -> tuple[RunSecretRef, ...]:
        """Вернуть активные непрозрачные ссылки владельца без значений.

        Снимок используется durable-входом запуска и не содержит ни значения,
        ни шифротекста: только `secret_id`, область и привязку. Повторное
        разрешение на worker'е снова проверяет владельца и отзыв в Vault.
        """
        actor = validate_user_id(user_id)
        allowed = {coerce_secret_scope(item) for item in scopes} if scopes is not None else None
        records = await self._repository.list_for_user(user_id=actor, include_revoked=False)
        refs = [
            RunSecretRef(secret_id=record.secret_id, scope=record.scope, binding_key=record.binding_key)
            for record in records
            if record.user_id == actor
            and record.revoked_at is None
            and (allowed is None or coerce_secret_scope(record.scope) in allowed)
        ]
        refs.sort(key=lambda item: (item.scope.value, item.binding_key, item.secret_id))
        return tuple(refs)

    async def ref_for_binding(
        self,
        user_id: str,
        *,
        scope: SecretScope | str,
        binding_key: str,
    ) -> RunSecretRef | None:
        """Вернуть активную ссылку конкретной привязки владельца либо `None`."""
        actor = validate_user_id(user_id)
        normalized_scope = coerce_secret_scope(scope)
        normalized_binding = validate_binding_key(binding_key)
        record = await self._repository.get_active_by_binding(
            user_id=actor,
            scope=normalized_scope,
            binding_key=normalized_binding,
        )
        if record is None or record.user_id != actor or record.revoked_at is not None:
            return None
        return RunSecretRef(secret_id=record.secret_id, scope=record.scope, binding_key=record.binding_key)

    async def get_active_metadata(
        self,
        user_id: str,
        *,
        scope: SecretScope | str,
        binding_key: str,
    ) -> UserSecretMetadata | None:
        """Вернуть метаданные активного секрета привязки без открытого значения."""
        actor = validate_user_id(user_id)
        record = await self._repository.get_active_by_binding(
            user_id=actor,
            scope=coerce_secret_scope(scope),
            binding_key=validate_binding_key(binding_key),
        )
        if record is None or record.user_id != actor or record.revoked_at is not None:
            return None
        return _metadata(record)

    async def revoke_by_binding(
        self,
        user_id: str,
        *,
        scope: SecretScope | str,
        binding_key: str,
    ) -> bool:
        """Отозвать активный секрет привязки владельца; идемпотентно."""
        actor = validate_user_id(user_id)
        normalized_scope = coerce_secret_scope(scope)
        normalized_binding = validate_binding_key(binding_key)
        record = await self._repository.get_active_by_binding(
            user_id=actor,
            scope=normalized_scope,
            binding_key=normalized_binding,
        )
        if record is None or record.user_id != actor or record.revoked_at is not None:
            return False
        return await self.revoke_secret(actor, record.secret_id)

    async def resolve_for_binding(
        self,
        user_id: str,
        *,
        scope: SecretScope | str,
        binding_key: str,
        target_url: str,
    ) -> SecretValue:
        """Разрешить активный секрет привязки владельца для egress на `target_url`.

        Хост назначения сверяется с `allowed_hosts` до расшифровки: секрет не
        покидает границу, если URL ведёт на другой хост.

        Raises:
            SecretVaultSecretNotFoundError: Активного секрета привязки нет.
            SecretEgressViolationError: Хост назначения не разрешён.
            SecretVaultSecretRevokedError: Секрет отозван.
            SecretVaultKeyError: KEK версии недоступен.
            SecretVaultDecryptError: Конверт не расшифровался.
        """
        actor = validate_user_id(user_id)
        normalized_scope = coerce_secret_scope(scope)
        normalized_binding = validate_binding_key(binding_key)
        record = await self._repository.get_active_by_binding(
            user_id=actor,
            scope=normalized_scope,
            binding_key=normalized_binding,
        )
        if record is None or record.user_id != actor:
            raise SecretVaultSecretNotFoundError('Секрет не найден.')
        if record.revoked_at is not None:
            raise SecretVaultSecretRevokedError('Секрет отозван.')
        ensure_egress_allowed(record.allowed_hosts, target_url)
        return await self.resolve_secret(actor, record.secret_id)

    async def resolve_ref(
        self,
        user_id: str,
        ref: RunSecretRef,
        *,
        target_url: str,
    ) -> SecretValue:
        """Разрешить секрет по ссылке запуска, подтвердив привязку и egress.

        Ссылка не даёт права на чужой секрет или на секрет другой привязки:
        несовпадение области/привязки выглядит как отсутствие секрета.

        Raises:
            SecretVaultSecretNotFoundError: Секрета нет, он чужой или не совпал с привязкой.
            SecretEgressViolationError: Хост назначения не разрешён.
            SecretVaultSecretRevokedError: Секрет отозван.
        """
        actor = validate_user_id(user_id)
        if not isinstance(ref, RunSecretRef):
            raise SecretVaultValidationError('Ожидалась ссылка на секрет запуска.')
        record = await self._repository.get(user_id=actor, secret_id=ref.secret_id)
        if (
            record is None
            or record.user_id != actor
            or coerce_secret_scope(record.scope) is not ref.scope
            or record.binding_key != ref.binding_key
        ):
            raise SecretVaultSecretNotFoundError('Секрет не найден.')
        if record.revoked_at is not None:
            raise SecretVaultSecretRevokedError('Секрет отозван.')
        ensure_egress_allowed(record.allowed_hosts, target_url)
        return await self.resolve_secret(actor, ref.secret_id)

    async def resolve_secret(self, user_id: str, secret_id: str) -> SecretValue:
        """Расшифровать активный секрет владельца для доверенной границы egress.

        Raises:
            SecretVaultSecretNotFoundError: Секрета нет или он чужой.
            SecretVaultSecretRevokedError: Секрет владельца отозван.
            SecretVaultKeyError: KEK версии конверта недоступен.
            SecretVaultDecryptError: AAD/ключ/шифротекст не сошлись.
        """
        actor = validate_user_id(user_id)
        sid = validate_secret_id(secret_id)
        record = await self._repository.get(user_id=actor, secret_id=sid)
        if record is None or record.user_id != actor:
            raise SecretVaultSecretNotFoundError('Секрет не найден.')
        if record.revoked_at is not None:
            raise SecretVaultSecretRevokedError('Секрет отозван.')
        aad = secret_aad(record.user_id, record.scope, record.binding_key, record.secret_id)
        plaintext = self._cipher.unwrap(record.sealed, aad=aad)
        await self._touch_best_effort(actor, sid)
        _log.debug(
            'секрет разрешён для egress',
            extra={
                'user_id': actor,
                'secret_id': sid,
                'scope': coerce_secret_scope(record.scope).value,
                'code': 'secret_resolved',
            },
        )
        return SecretValue(plaintext)

    def _sealed_record(
        self,
        *,
        actor: str,
        scope: SecretScope,
        binding_key: str,
        value: str,
        hosts: tuple[str, ...],
        target_id: str,
        existing: UserSecretRecord | None,
        now: datetime,
    ) -> UserSecretRecord:
        """Зашифровать значение под AAD конкретной строки и собрать запись."""
        aad = secret_aad(actor, scope, binding_key, target_id)
        sealed = self._cipher.wrap(value, aad=aad)
        return UserSecretRecord(
            secret_id=target_id,
            user_id=actor,
            scope=scope,
            binding_key=binding_key,
            display_hint=secret_display_hint(value),
            sealed=sealed,
            allowed_hosts=hosts,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
            last_used_at=existing.last_used_at if existing is not None else None,
            revoked_at=None,
        )

    async def _touch_best_effort(self, user_id: str, secret_id: str) -> None:
        """Обновить `last_used_at`; сбой метки не отменяет успешное чтение секрета."""
        try:
            await self._repository.touch(user_id=user_id, secret_id=secret_id, used_at=self._clock())
        except Exception as exc:  # noqa: BLE001 - метка использования не должна ломать egress
            _log.warning(
                'не удалось обновить время использования секрета',
                extra={
                    'user_id': user_id,
                    'secret_id': secret_id,
                    'error_type': type(exc).__name__,
                    'code': 'secret_touch_failed',
                },
            )


def _secret_text(value: object) -> str:
    """Достать строку из `str` или объекта с `get_secret_value()` (`SecretStr`)."""
    if isinstance(value, str):
        return value
    getter = getattr(value, 'get_secret_value', None)
    if callable(getter):
        raw = getter()
        if isinstance(raw, str):
            return raw
    raise SecretVaultValidationError('Значение секрета должно быть строкой или SecretStr.')


def _metadata(record: UserSecretRecord) -> UserSecretMetadata:
    """Преобразовать запись хранилища в метаданные без шифротекста."""
    return UserSecretMetadata(
        secret_id=record.secret_id,
        scope=coerce_secret_scope(record.scope),
        binding_key=record.binding_key,
        display_hint=record.display_hint,
        allowed_hosts=tuple(record.allowed_hosts),
        created_at=record.created_at,
        updated_at=record.updated_at,
        last_used_at=record.last_used_at,
        revoked_at=record.revoked_at,
    )
