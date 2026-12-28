# ruff: noqa: S105, S106 - тестовые идентификаторы и значения не являются секретами
"""Сценарии `UserSecretsService`: сохранение, владелец, отзыв и разрешение."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import SecretStr

from src.application.secrets.dto import SecretValue
from src.application.secrets.service import UserSecretsService
from src.domain.secrets_vault import (
    MAX_SECRET_VALUE_CHARS,
    SecretScope,
    SecretVaultSecretNotFoundError,
    SecretVaultSecretRevokedError,
    SecretVaultValidationError,
    secret_aad,
)
from src.infrastructure.security.secrets_vault import (
    KEK_ENV_PREFIX,
    EnvelopeSecretCipher,
    EnvKekProvider,
)

if TYPE_CHECKING:
    from src.application.secrets.dto import UserSecretMetadata
    from src.application.secrets.ports import UserSecretRecord

_NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
_SECRET = 'sk-live-super-secret-value-123456'
_NEW_SECRET = 'sk-live-rotated-secret-value-7890'
_KEY_ENV = f'{KEK_ENV_PREFIX}1'


class _Clock:
    """Управляемые часы для проверки `created_at`/`updated_at`/`last_used_at`."""

    def __init__(self, start: datetime) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int = 1) -> None:
        self.value = self.value + timedelta(seconds=seconds)


class _InMemorySecretRepository:
    """Owner-scoped двойник репозитория с частичным UNIQUE активной привязки."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], UserSecretRecord] = {}
        self.fail_touch = False
        self.skip_next_binding_lookup = False

    def _active_binding(self, user_id: str, scope: SecretScope, binding_key: str) -> UserSecretRecord | None:
        for record in self.records.values():
            if (
                record.user_id == user_id
                and record.scope == scope
                and record.binding_key == binding_key
                and record.revoked_at is None
            ):
                return record
        return None

    async def list_for_user(self, *, user_id: str, include_revoked: bool = False) -> list[UserSecretRecord]:
        values = [
            record
            for record in self.records.values()
            if record.user_id == user_id and (include_revoked or record.revoked_at is None)
        ]
        return sorted(values, key=lambda item: (item.updated_at, item.secret_id), reverse=True)

    async def get(self, *, user_id: str, secret_id: str) -> UserSecretRecord | None:
        return self.records.get((user_id, secret_id))

    async def get_active_by_binding(
        self,
        *,
        user_id: str,
        scope: SecretScope,
        binding_key: str,
    ) -> UserSecretRecord | None:
        if self.skip_next_binding_lookup:
            self.skip_next_binding_lookup = False
            return None
        return self._active_binding(user_id, scope, binding_key)

    async def upsert(self, record: UserSecretRecord) -> UserSecretRecord:
        existing = self._active_binding(record.user_id, record.scope, record.binding_key)
        if existing is not None and existing.secret_id != record.secret_id:
            stored = replace(
                existing,
                display_hint=record.display_hint,
                sealed=record.sealed,
                allowed_hosts=record.allowed_hosts,
                updated_at=record.updated_at,
                last_used_at=record.last_used_at or existing.last_used_at,
            )
            self.records[(record.user_id, existing.secret_id)] = stored
            return stored
        self.records[(record.user_id, record.secret_id)] = record
        return record

    async def revoke(self, *, user_id: str, secret_id: str, revoked_at: datetime) -> bool:
        record = self.records.get((user_id, secret_id))
        if record is None or record.revoked_at is not None:
            return False
        self.records[(user_id, secret_id)] = replace(record, revoked_at=revoked_at, updated_at=revoked_at)
        return True

    async def touch(self, *, user_id: str, secret_id: str, used_at: datetime) -> None:
        if self.fail_touch:
            raise RuntimeError('touch failed')
        record = self.records.get((user_id, secret_id))
        if record is not None and record.revoked_at is None:
            self.records[(user_id, secret_id)] = replace(record, last_used_at=used_at)


@dataclass
class _Bundle:
    service: UserSecretsService
    repository: _InMemorySecretRepository
    clock: _Clock


def _bundle() -> _Bundle:
    clock = _Clock(_NOW)
    repository = _InMemorySecretRepository()
    cipher = EnvelopeSecretCipher(
        kek_provider=EnvKekProvider(
            active_version=1,
            env={_KEY_ENV: base64.b64encode(b'k' * 32).decode('ascii')},
        )
    )
    counter = iter(f'secret-{index}' for index in range(1, 1000))
    service = UserSecretsService(
        repository=repository,
        cipher=cipher,
        clock=clock,
        id_factory=lambda: next(counter),
    )
    return _Bundle(service=service, repository=repository, clock=clock)


async def _save(
    bundle: _Bundle,
    user_id: str = 'user-a',
    *,
    scope: SecretScope | str = SecretScope.LLM_PROVIDER,
    binding_key: str = 'openai',
    value: str | object = _SECRET,
    allowed_hosts: tuple[str, ...] = (),
    secret_id: str | None = None,
) -> UserSecretMetadata:
    return await bundle.service.save_secret(
        user_id,
        scope=scope,
        binding_key=binding_key,
        value=value,
        allowed_hosts=allowed_hosts,
        secret_id=secret_id,
    )


async def test_save_returns_metadata_without_plaintext_or_ciphertext() -> None:
    """Сохранение отдаёт метаданные, маску <= 12 и нормализованные хосты."""
    # Arrange
    bundle = _bundle()

    # Act
    metadata = await _save(bundle, allowed_hosts=('API.OpenAI.com.', 'api.openai.com', 'gateway.openai.com'))

    # Assert
    assert metadata.secret_id == 'secret-1'
    assert metadata.scope is SecretScope.LLM_PROVIDER
    assert metadata.binding_key == 'openai'
    assert metadata.allowed_hosts == ('api.openai.com', 'gateway.openai.com')
    assert metadata.display_hint == 'sk...56'
    assert len(metadata.display_hint) <= 12
    assert not hasattr(metadata, 'sealed')
    assert not hasattr(metadata, 'value')
    stored = bundle.repository.records[('user-a', 'secret-1')]
    assert _SECRET.encode() not in stored.sealed.ciphertext


async def test_save_same_binding_updates_row_and_preserves_secret_id() -> None:
    """Повторное сохранение привязки обновляет конверт, даты и хосты без дубля."""
    # Arrange
    bundle = _bundle()
    first = await _save(bundle, allowed_hosts=('api.openai.com',))
    bundle.clock.advance(10)

    # Act
    second = await _save(bundle, value=_NEW_SECRET, allowed_hosts=('gateway.openai.com',))

    # Assert
    assert second.secret_id == first.secret_id
    assert second.created_at == first.created_at
    assert second.updated_at > first.updated_at
    assert second.allowed_hosts == ('gateway.openai.com',)
    assert second.display_hint != first.display_hint
    assert len(await bundle.service.list_secrets('user-a')) == 1
    resolved = await bundle.service.resolve_secret('user-a', second.secret_id)
    assert resolved.reveal() == _NEW_SECRET


async def test_same_binding_in_other_scope_or_owner_is_separate() -> None:
    """Уникальность активной привязки действует в пределах `(user, scope, binding)`."""
    # Arrange
    bundle = _bundle()

    # Act
    first = await _save(bundle, 'user-a', scope=SecretScope.LLM_PROVIDER)
    second = await _save(bundle, 'user-a', scope=SecretScope.USER_MCP)
    third = await _save(bundle, 'user-b', scope=SecretScope.LLM_PROVIDER)

    # Assert
    assert len({first.secret_id, second.secret_id, third.secret_id}) == 3
    assert len(await bundle.service.list_secrets('user-a')) == 2
    assert len(await bundle.service.list_secrets('user-b')) == 1


async def test_list_and_get_metadata_are_owner_scoped() -> None:
    """Пользователь B не видит метаданные секрета пользователя A."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, 'user-a')

    # Act
    foreign_metadata = await bundle.service.get_metadata('user-b', saved.secret_id)
    own_metadata = await bundle.service.get_metadata('user-a', saved.secret_id)

    # Assert
    assert foreign_metadata is None
    assert own_metadata is not None
    assert own_metadata.secret_id == saved.secret_id
    assert await bundle.service.list_secrets('user-b') == ()


async def test_revoke_is_idempotent_and_hides_from_default_list() -> None:
    """Отзыв возвращает `True` один раз, повтор безопасен, отозванный виден с флагом."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, 'user-a')
    other = await _save(bundle, 'user-b', value=_NEW_SECRET)

    # Act
    first = await bundle.service.revoke_secret('user-a', saved.secret_id)
    second = await bundle.service.revoke_secret('user-a', saved.secret_id)
    active = await bundle.service.list_secrets('user-a')
    with_revoked = await bundle.service.list_secrets('user-a', include_revoked=True)

    # Assert
    assert first is True
    assert second is False
    assert active == ()
    assert len(with_revoked) == 1
    assert with_revoked[0].revoked_at is not None
    assert (await bundle.service.list_secrets('user-b'))[0].secret_id == other.secret_id


async def test_foreign_revoke_does_not_modify_owner_secret() -> None:
    """B не может отозвать чужой секрет; строка A остаётся активной."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, 'user-a')

    # Act
    changed = await bundle.service.revoke_secret('user-b', saved.secret_id)

    # Assert
    assert changed is False
    assert bundle.repository.records[('user-a', saved.secret_id)].revoked_at is None
    assert (await bundle.service.get_metadata('user-a', saved.secret_id)) is not None


async def test_resolve_returns_secret_value_and_touches_last_used() -> None:
    """Разрешение расшифровывает значение, скрытое в repr, и обновляет `last_used_at`."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle)
    bundle.clock.advance(30)

    # Act
    value = await bundle.service.resolve_secret('user-a', saved.secret_id)
    metadata = await bundle.service.get_metadata('user-a', saved.secret_id)

    # Assert
    assert isinstance(value, SecretValue)
    assert value.reveal() == _SECRET
    assert str(value) == 'SecretValue(***)'
    assert repr(value) == 'SecretValue(***)'
    assert metadata is not None
    assert metadata.last_used_at == bundle.clock.value


async def test_resolve_owner_boundary_and_revoked_errors_do_not_leak_value() -> None:
    """Чужой/отсутствующий секрет неотличимы; отозванный отказывает без значения."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, 'user-a')

    # Act + Assert
    with pytest.raises(SecretVaultSecretNotFoundError) as foreign_error:
        await bundle.service.resolve_secret('user-b', saved.secret_id)
    assert _SECRET not in str(foreign_error.value)
    with pytest.raises(SecretVaultSecretNotFoundError):
        await bundle.service.resolve_secret('user-a', 'missing-secret')
    await bundle.service.revoke_secret('user-a', saved.secret_id)
    with pytest.raises(SecretVaultSecretRevokedError) as revoked_error:
        await bundle.service.resolve_secret('user-a', saved.secret_id)
    assert _SECRET not in str(revoked_error.value)


async def test_resolve_touch_failure_is_best_effort(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой `touch` не отменяет расшифровку и логируется без значения секрета."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle)
    bundle.repository.fail_touch = True

    # Act
    with caplog.at_level(logging.WARNING):
        value = await bundle.service.resolve_secret('user-a', saved.secret_id)

    # Assert
    assert value.reveal() == _SECRET
    assert any(record.__dict__.get('code') == 'secret_touch_failed' for record in caplog.records)
    assert _SECRET not in caplog.text


async def test_save_accepts_secret_str_and_trims_only_edges() -> None:
    """`SecretStr` поддерживается, края обрезаются, внутренние символы сохраняются."""
    # Arrange
    bundle = _bundle()

    # Act
    metadata = await _save(bundle, value=SecretStr('  key with inner spaces  '))

    # Assert
    resolved = await bundle.service.resolve_secret('user-a', metadata.secret_id)
    assert resolved.reveal() == 'key with inner spaces'
    assert metadata.display_hint == 'ke...es'


async def test_save_normalizes_binding_and_rejects_conflicting_secret_id() -> None:
    """`binding_key` нормализуется; чужой/другой `secret_id` при активной привязке отвергается."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, binding_key='OpenAI')

    # Act + Assert
    assert saved.binding_key == 'openai'
    with pytest.raises(SecretVaultValidationError):
        await _save(bundle, binding_key='openai', secret_id='other-secret-id')
    assert len(await bundle.service.list_secrets('user-a')) == 1


async def test_save_new_binding_rejects_already_used_owner_secret_id() -> None:
    """Явный `secret_id` существующей строки владельца нельзя переиспользовать для другой привязки."""
    # Arrange
    bundle = _bundle()
    first = await _save(bundle, binding_key='openai', secret_id='fixed-secret-id')

    # Act + Assert
    with pytest.raises(SecretVaultValidationError):
        await _save(bundle, binding_key='anthropic', secret_id=first.secret_id)


async def test_save_race_rewraps_under_winner_secret_id() -> None:
    """При гонке уникального индекса конверт перешифровывается под id победившей строки."""
    # Arrange
    bundle = _bundle()
    winner = await _save(bundle, value=_SECRET)
    bundle.repository.skip_next_binding_lookup = True

    # Act
    updated = await _save(bundle, value=_NEW_SECRET)

    # Assert
    assert updated.secret_id == winner.secret_id
    assert len(await bundle.service.list_secrets('user-a')) == 1
    resolved = await bundle.service.resolve_secret('user-a', winner.secret_id)
    assert resolved.reveal() == _NEW_SECRET


@pytest.mark.parametrize(
    'kwargs',
    [
        {'scope': 'unknown'},
        {'binding_key': 'bad:binding'},
        {'binding_key': ''},
        {'value': '   '},
        {'value': 'short-key'},
        {'value': 'x' * 11},
        {'value': 'has\x00nul'},
        {'value': 'x' * (MAX_SECRET_VALUE_CHARS + 1)},
        {'value': object()},
        {'allowed_hosts': ('*.example.com',)},
        {'allowed_hosts': ('https://api.example.com',)},
        {'allowed_hosts': ('api.example.com:443',)},
        {'allowed_hosts': ('api.example.com/path',)},
        {'allowed_hosts': ('',)},
        {'allowed_hosts': tuple(f'host{index}.example.com' for index in range(21))},
    ],
)
async def test_save_rejects_invalid_inputs_without_writes(kwargs: dict[str, Any]) -> None:
    """Невалидные область/привязка/значение/хосты отвергаются до записи."""
    # Arrange
    bundle = _bundle()
    payload: dict[str, Any] = {
        'scope': SecretScope.LLM_PROVIDER,
        'binding_key': 'openai',
        'value': _SECRET,
        'allowed_hosts': (),
    }
    payload.update(kwargs)

    # Act + Assert
    with pytest.raises(SecretVaultValidationError):
        await bundle.service.save_secret('user-a', **payload)
    assert bundle.repository.records == {}


@pytest.mark.parametrize('user_id', ['', '   ', 'bad:user'])
async def test_save_rejects_invalid_user_id(user_id: str) -> None:
    """Идентификатор владельца без пробелов и разделителя AAD."""
    bundle = _bundle()
    with pytest.raises(SecretVaultValidationError):
        await _save(bundle, user_id)


async def test_save_rejects_invalid_secret_id() -> None:
    """Явный `secret_id` с разделителем AAD отклоняется."""
    bundle = _bundle()
    with pytest.raises(SecretVaultValidationError):
        await _save(bundle, secret_id='bad:id')


async def test_service_logs_never_contain_secret_value(caplog: pytest.LogCaptureFixture) -> None:
    """INFO/DEBUG/WARNING логи сервиса не раскрывают значение секрета."""
    # Arrange
    bundle = _bundle()
    with caplog.at_level(logging.DEBUG):
        saved = await _save(bundle)
        await bundle.service.list_secrets('user-a')
        await bundle.service.get_metadata('user-a', saved.secret_id)
        await bundle.service.resolve_secret('user-a', saved.secret_id)
        await bundle.service.revoke_secret('user-a', saved.secret_id)

    # Assert
    assert _SECRET not in caplog.text
    assert 'secret_saved' in {record.__dict__.get('code') for record in caplog.records}


async def test_resolve_aad_binds_stored_identity() -> None:
    """AAD расшифровки совпадает с AAD сохранения и зависит от владельца/привязки."""
    # Arrange
    bundle = _bundle()
    saved = await _save(bundle, 'user-a', scope=SecretScope.USER_MCP, binding_key='mcp-1')
    stored = bundle.repository.records[('user-a', saved.secret_id)]
    expected_aad = secret_aad('user-a', SecretScope.USER_MCP, 'mcp-1', saved.secret_id)

    # Act
    value = await bundle.service.resolve_secret('user-a', saved.secret_id)

    # Assert
    assert value.reveal() == _SECRET
    assert stored.binding_key == 'mcp-1'
    assert expected_aad == b'user-a:user_mcp:mcp-1:' + saved.secret_id.encode()
