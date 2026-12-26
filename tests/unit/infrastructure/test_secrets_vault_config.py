"""Конфигурация Secret Vault: префикс env, активная версия KEK и fail-closed."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import pytest

from src.domain.secrets_vault import SecretVaultKeyError
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.secrets_vault import SecretsVaultConfig

if TYPE_CHECKING:
    from collections.abc import Iterator

_KEY_ENV = 'SISYPHUS_SECRETS_KEK_V1'
_KEY_ENV_V2 = 'SISYPHUS_SECRETS_KEK_V2'
_ACTIVE_ENV = 'SISYPHUS_SECRETS_KEK_ACTIVE'


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Не читать личный dotenv и сбрасывать кэш конфигов между тестами."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    for name in (
        'APP_ENV',
        'SECRETS_VAULT_PROVIDER',
        'SECRETS_VAULT_ACTIVE_KEK_VERSION',
        'SECRETS_VAULT_REQUIRE_KEK_IN_PROD',
        _ACTIVE_ENV,
        _KEY_ENV,
        _KEY_ENV_V2,
    ):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def test_defaults_and_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """TOML-файла нет; поля читаются с префиксом `SECRETS_VAULT_`."""
    # Arrange
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('SECRETS_VAULT_ACTIVE_KEK_VERSION', '3')
    monkeypatch.setenv('SECRETS_VAULT_REQUIRE_KEK_IN_PROD', '0')

    # Act
    config = SecretsVaultConfig.load()

    # Assert
    assert SecretsVaultConfig.config_files == ()
    assert config.provider == 'env'
    assert config.active_kek_version == 3
    assert config.require_kek_in_prod is False


def test_active_kek_version_must_be_positive() -> None:
    """Нулевая версия KEK отвергается до любого обращения к ключу."""
    with pytest.raises(ValueError, match='active_kek_version'):
        SecretsVaultConfig(active_kek_version=0)


def test_prod_requires_kek_and_validate_active_kek_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """В `prod` политика требует KEK; валидатор отказывает без ключа."""
    # Arrange
    monkeypatch.setenv('APP_ENV', 'prod')
    config = SecretsVaultConfig.load()

    # Act + Assert
    assert config.is_production
    assert config.require_kek_in_prod is True
    with pytest.raises(SecretVaultKeyError):
        config.validate_active_kek(env={})


def test_validate_active_kek_prefers_env_active_and_returns_version() -> None:
    """Активная версия из env сильнее поля конфигурации; валидный ключ принимается."""
    # Arrange
    config = SecretsVaultConfig(active_kek_version=1)
    env = {
        _KEY_ENV: base64.b64encode(b'a' * 32).decode('ascii'),
        _KEY_ENV_V2: base64.b64encode(b'b' * 32).decode('ascii'),
        _ACTIVE_ENV: '2',
    }

    # Act
    version = config.validate_active_kek(env=env)

    # Assert
    assert version == 2
