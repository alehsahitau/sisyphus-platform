"""Конфиг байтового хранилища: dev-дефолт, prod fail-closed и маскирование.

`backend=postgres` — прежнее поведение разработки; production обязан хранить
исходные байты вне БД, иначе TTL и удаление объекта не работают.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from src.infrastructure.config import StorageConfig, StorageS3Config
from src.infrastructure.config.app_config import Environment, clear_config_cache

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    """Конфиг кэшируется на класс: изолируем тесты друг от друга."""
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Код-дефолты не подменяются ни `environment/.env.local`, ни env процесса."""
    monkeypatch.setattr(StorageConfig, 'env_files', ())
    for name in tuple(os.environ):
        if name.startswith('STORAGE_'):
            monkeypatch.delenv(name, raising=False)


def _s3(**overrides: str) -> StorageS3Config:
    """Собрать валидную секцию S3 с явными кредами."""
    values: dict[str, Any] = {
        'endpoint_url': 'https://files.internal',
        'bucket': 'sisyphus-files',
        'access_key': 'access',
        'secret_key': 'secret',
    }
    values.update(overrides)
    return StorageS3Config(**values)


def test_dev_defaults_keep_bytes_in_postgres() -> None:
    """По умолчанию байты остаются в БД: dev не требует S3."""
    config = StorageConfig.load()

    assert config.backend == 'postgres'
    assert config.ttl_days == 3
    assert config.allow_db_fallback is False
    assert config.s3.bucket == 'sisyphus-files'
    assert config.s3.addressing_style == 'path'


def test_production_requires_s3_backend() -> None:
    """Production с байтами в БД отклоняется на старте."""
    with pytest.raises(ValidationError, match='s3'):
        StorageConfig(app_env=Environment.PROD, backend='postgres')


def test_production_forbids_db_fallback() -> None:
    """Запись байтов в БД вопреки prod-политике — ошибка конфигурации."""
    with pytest.raises(ValidationError, match='ALLOW_DB_FALLBACK'):
        StorageConfig(
            app_env=Environment.PROD,
            backend='s3',
            allow_db_fallback=True,
            s3=_s3(),
        )


def test_s3_backend_requires_credentials() -> None:
    """S3 без endpoint и ключей не собирается: fail-closed на старте."""
    with pytest.raises(ValidationError, match='STORAGE_S3__'):
        StorageConfig(backend='s3')


def test_ttl_bounds_are_enforced() -> None:
    """TTL вне диапазона 1..30 дней — ошибка, а не тихое значение."""
    with pytest.raises(ValidationError):
        StorageConfig(ttl_days=0)
    with pytest.raises(ValidationError):
        StorageConfig(ttl_days=31)


def test_env_overrides_backend_and_s3_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env с вложенными ключами `STORAGE_S3__*` собирает секцию S3."""
    monkeypatch.setenv('STORAGE_BACKEND', 's3')
    monkeypatch.setenv('STORAGE_TTL_DAYS', '5')
    monkeypatch.setenv('STORAGE_S3__ENDPOINT_URL', 'https://files.internal')
    monkeypatch.setenv('STORAGE_S3__BUCKET', 'resume-bytes')
    monkeypatch.setenv('STORAGE_S3__ACCESS_KEY', 'access')
    monkeypatch.setenv('STORAGE_S3__SECRET_KEY', 'secret')
    monkeypatch.setenv('STORAGE_S3__CA_PATH', '/etc/ssl/files-ca.pem')

    config = StorageConfig.load()

    assert config.backend == 's3'
    assert config.ttl_days == 5
    assert config.s3.endpoint_url == 'https://files.internal'
    assert config.s3.bucket == 'resume-bytes'
    assert config.s3.access_key.get_secret_value() == 'access'
    assert config.s3.secret_key.get_secret_value() == 'secret'
    assert config.s3.ca_path == '/etc/ssl/files-ca.pem'


def test_safe_dump_masks_s3_secrets() -> None:
    """Секреты не попадают в дамп конфига и repr."""
    fake_access = 'AKIA-FAKE-ACCESS'
    fake_secret = 'TOP-SECRET-VALUE'  # noqa: S105 - тестовый литерал, не кредо
    config = StorageConfig(
        backend='s3',
        s3=_s3(access_key=fake_access, secret_key=fake_secret),
    )

    dumped = config.safe_dump()
    rendered = repr(config)

    assert fake_secret not in rendered
    assert fake_access not in rendered
    assert dumped['s3']['secret_key'] != fake_secret
    assert dumped['s3']['access_key'] != fake_access
