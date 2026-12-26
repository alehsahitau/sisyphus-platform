"""Криптография Secret Vault: envelope, AAD, версии KEK и ротация."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import pytest
from scripts.ops.rotate_secrets_kek import rotate_wrapped_dek_for_row

from src.application.secrets.ports import SealedSecret
from src.domain.secrets_vault import (
    SecretVaultDecryptError,
    SecretVaultKeyError,
    secret_display_hint,
)
from src.infrastructure.security.secrets_vault import (
    DEK_BYTES,
    KEK_ACTIVE_ENV,
    KEK_ENV_PREFIX,
    NONCE_BYTES,
    WRAPPED_DEK_BYTES,
    EnvelopeSecretCipher,
    EnvKekProvider,
    KmsKekProvider,
    parse_kek_value,
    rewrap_sealed,
    rewrap_wrapped_dek,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

_AAD = b'user-1:llm_provider:openai:secret-1'
_OTHER_AAD = b'user-2:llm_provider:openai:secret-1'
_SECRET = 'sk-live-super-secret-value-123456'  # noqa: S105 - тестовое значение


def _key(byte: int) -> bytes:
    return bytes([byte]) * 32


def _env(version: int, key: bytes, **extra: str) -> dict[str, str]:
    env = {f'{KEK_ENV_PREFIX}{version}': base64.b64encode(key).decode('ascii')}
    env.update(extra)
    return env


def _provider(version: int = 1, key: bytes | None = None, extra: Mapping[str, str] | None = None) -> EnvKekProvider:
    env = _env(version, key or _key(version), **dict(extra or {}))
    return EnvKekProvider(active_version=version, env=env)


def _cipher(version: int = 1) -> EnvelopeSecretCipher:
    return EnvelopeSecretCipher(kek_provider=_provider(version))


def test_envelope_roundtrip_packs_nonce_and_wrapped_dek() -> None:
    """Секрет расшифровывается тем же KEK; открытого значения нет в конверте."""
    # Arrange
    cipher = _cipher()

    # Act
    sealed = cipher.wrap(_SECRET, aad=_AAD)
    restored = cipher.unwrap(sealed, aad=_AAD)

    # Assert
    assert restored == _SECRET
    assert sealed.kek_version == 1
    assert len(sealed.nonce) == NONCE_BYTES
    assert len(sealed.wrapped_dek) == WRAPPED_DEK_BYTES
    assert _SECRET.encode() not in sealed.ciphertext
    assert _SECRET.encode() not in sealed.wrapped_dek


def test_wrong_aad_fails_closed_without_plaintext() -> None:
    """Подмена пользователя/привязки в AAD ломает расшифровку без утечки."""
    # Arrange
    cipher = _cipher()
    sealed = cipher.wrap(_SECRET, aad=_AAD)

    # Act + Assert
    with pytest.raises(SecretVaultDecryptError) as exc_info:
        cipher.unwrap(sealed, aad=_OTHER_AAD)
    assert _SECRET not in str(exc_info.value)


@pytest.mark.parametrize('field', ['ciphertext', 'nonce', 'wrapped_dek'])
def test_tampering_any_envelope_field_fails_closed(field: str) -> None:
    """Порча ciphertext/nonce/wrapped_dek даёт типизированный отказ."""
    # Arrange
    cipher = _cipher()
    sealed = cipher.wrap(_SECRET, aad=_AAD)
    corrupted_bytes = bytearray(getattr(sealed, field))
    corrupted_bytes[0] ^= 0xFF
    corrupted = SealedSecret(
        ciphertext=bytes(corrupted_bytes) if field == 'ciphertext' else sealed.ciphertext,
        nonce=bytes(corrupted_bytes) if field == 'nonce' else sealed.nonce,
        wrapped_dek=bytes(corrupted_bytes) if field == 'wrapped_dek' else sealed.wrapped_dek,
        kek_version=sealed.kek_version,
    )

    # Act + Assert
    with pytest.raises(SecretVaultDecryptError) as exc_info:
        cipher.unwrap(corrupted, aad=_AAD)
    assert _SECRET not in str(exc_info.value)


def test_swapped_wrapped_dek_between_rows_fails_closed() -> None:
    """Обёртка DEK одной строки не подходит к AAD другой строки."""
    # Arrange
    cipher = _cipher()
    sealed_a = cipher.wrap(_SECRET, aad=_AAD)
    sealed_b = cipher.wrap('sk-other-secret-value-0000', aad=_OTHER_AAD)
    swapped = SealedSecret(
        ciphertext=sealed_a.ciphertext,
        nonce=sealed_a.nonce,
        wrapped_dek=sealed_b.wrapped_dek,
        kek_version=sealed_a.kek_version,
    )

    # Act + Assert
    with pytest.raises(SecretVaultDecryptError):
        cipher.unwrap(swapped, aad=_AAD)


def test_missing_kek_version_fails_with_key_error() -> None:
    """Конверт ссылается на отсутствующую версию KEK — ошибка ключа, не секрет."""
    # Arrange
    sealed = _cipher(1).wrap(_SECRET, aad=_AAD)
    provider_without_v1 = EnvKekProvider(active_version=2, env=_env(2, _key(2)))

    # Act + Assert
    with pytest.raises(SecretVaultKeyError) as exc_info:
        EnvelopeSecretCipher(kek_provider=provider_without_v1).unwrap(sealed, aad=_AAD)
    assert _SECRET not in str(exc_info.value)


def test_active_version_env_overrides_config_default() -> None:
    """`SISYPHUS_SECRETS_KEK_ACTIVE` сильнее версии из конфигурации."""
    # Arrange
    env = _env(1, _key(1), **{KEK_ENV_PREFIX + '2': base64.b64encode(_key(2)).decode('ascii'), KEK_ACTIVE_ENV: '2'})
    provider = EnvKekProvider(active_version=1, env=env)

    # Act
    active = provider.active_version()
    sealed = EnvelopeSecretCipher(kek_provider=provider).wrap(_SECRET, aad=_AAD)

    # Assert
    assert active == 2
    assert sealed.kek_version == 2


def test_rotation_rewraps_dek_without_changing_data_ciphertext() -> None:
    """Ротация меняет только wrapped_dek/kek_version, plaintext остаётся читаемым."""
    # Arrange
    old_key = _key(1)
    new_key = _key(2)
    env = {
        f'{KEK_ENV_PREFIX}1': base64.b64encode(old_key).decode(),
        f'{KEK_ENV_PREFIX}2': base64.b64encode(new_key).decode(),
    }
    cipher = EnvelopeSecretCipher(kek_provider=EnvKekProvider(active_version=1, env=env))
    sealed = cipher.wrap(_SECRET, aad=_AAD)

    # Act
    rotated = cipher.rotate_sealed(sealed, aad=_AAD, from_version=1, to_version=2)
    restored_with_new_only = EnvelopeSecretCipher(
        kek_provider=EnvKekProvider(active_version=2, env=_env(2, new_key))
    ).unwrap(rotated, aad=_AAD)

    # Assert
    assert rotated.kek_version == 2
    assert rotated.ciphertext == sealed.ciphertext
    assert rotated.nonce == sealed.nonce
    assert rotated.wrapped_dek != sealed.wrapped_dek
    assert restored_with_new_only == _SECRET


def test_pure_rewrap_and_script_helper_preserve_ciphertext() -> None:
    """Чистая функция rewrap и хелпер скрипта используют AAD строки и не трогают данные."""
    # Arrange
    old_key = _key(3)
    new_key = _key(4)
    env = {
        f'{KEK_ENV_PREFIX}3': base64.b64encode(old_key).decode(),
        f'{KEK_ENV_PREFIX}4': base64.b64encode(new_key).decode(),
    }
    sealed = EnvelopeSecretCipher(kek_provider=EnvKekProvider(active_version=3, env=env)).wrap(_SECRET, aad=_AAD)

    # Act
    rewrapped = rewrap_sealed(sealed, aad=_AAD, old_kek=old_key, new_kek=new_key, new_kek_version=4)
    helper_wrapped = rotate_wrapped_dek_for_row(
        ('secret-1', 'user-1', 'llm_provider', 'openai', sealed.wrapped_dek),
        old_kek=old_key,
        new_kek=new_key,
    )

    # Assert
    assert rewrapped.ciphertext == sealed.ciphertext
    assert rewrapped.nonce == sealed.nonce
    assert rewrapped.kek_version == 4
    assert rewrapped.wrapped_dek != sealed.wrapped_dek
    assert helper_wrapped != sealed.wrapped_dek
    assert len(rewrap_wrapped_dek(sealed.wrapped_dek, aad=_AAD, old_kek=old_key, new_kek=new_key)) == WRAPPED_DEK_BYTES
    restored = EnvelopeSecretCipher(kek_provider=EnvKekProvider(active_version=4, env=_env(4, new_key))).unwrap(
        SealedSecret(
            ciphertext=sealed.ciphertext,
            nonce=sealed.nonce,
            wrapped_dek=helper_wrapped,
            kek_version=4,
        ),
        aad=_AAD,
    )
    assert restored == _SECRET


def test_rotation_rejects_wrong_from_version_and_wrong_old_key() -> None:
    """Ротация с неверной исходной версией или чужим старым KEK отказывает."""
    # Arrange
    old_key = _key(1)
    new_key = _key(2)
    env = {
        f'{KEK_ENV_PREFIX}1': base64.b64encode(old_key).decode(),
        f'{KEK_ENV_PREFIX}2': base64.b64encode(new_key).decode(),
    }
    cipher = EnvelopeSecretCipher(kek_provider=EnvKekProvider(active_version=1, env=env))
    sealed = cipher.wrap(_SECRET, aad=_AAD)

    # Act + Assert
    with pytest.raises(SecretVaultDecryptError):
        cipher.rotate_sealed(sealed, aad=_AAD, from_version=2, to_version=2)
    with pytest.raises(SecretVaultDecryptError) as exc_info:
        rewrap_sealed(sealed, aad=_AAD, old_kek=_key(9), new_kek=new_key, new_kek_version=2)
    assert _SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    'raw',
    [
        '',
        'not-base64!!!',
        base64.b64encode(b'short').decode(),
        'a' * 63,
        'g' * 64,
    ],
)
def test_parse_kek_rejects_invalid_format_or_length(raw: str) -> None:
    """Некорректный или короткий KEK отвергается без печати значения."""
    # Act + Assert
    with pytest.raises(SecretVaultKeyError) as exc_info:
        parse_kek_value(raw, env_name='SISYPHUS_SECRETS_KEK_V1')
    if raw:
        assert raw not in str(exc_info.value)


def test_parse_kek_accepts_base64_and_hex_32_bytes() -> None:
    """Формат KEK: base64 32 байта; hex 64 символа — эквивалентный fallback."""
    # Arrange
    key = _key(7)

    # Act + Assert
    assert parse_kek_value(base64.b64encode(key).decode('ascii'), env_name='K') == key
    assert parse_kek_value(key.hex(), env_name='K') == key


def test_kms_stub_and_invalid_active_version_do_not_expose_keys() -> None:
    """Заглушка KMS и неверная версия отказывают типизированно."""
    with pytest.raises(SecretVaultKeyError):
        KmsKekProvider().active_version()
    with pytest.raises(SecretVaultKeyError):
        KmsKekProvider().get_kek(1)
    with pytest.raises(SecretVaultKeyError):
        EnvKekProvider(active_version=0, env={})


def test_display_hint_is_short_mask_without_full_value() -> None:
    """Подсказка не длиннее 12 символов; короткое значение скрыто целиком."""
    assert secret_display_hint(_SECRET) == f'{_SECRET[:3]}...{_SECRET[-4:]}'
    assert len(secret_display_hint(_SECRET)) <= 12
    assert secret_display_hint('short-key') == '***'
    assert _SECRET not in secret_display_hint(_SECRET)


def test_dek_size_constant_matches_envelope() -> None:
    """Конверт использует 32-байтный DEK и 12-байтный nonce."""
    assert DEK_BYTES == 32
    assert NONCE_BYTES == 12
