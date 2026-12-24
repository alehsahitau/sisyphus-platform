"""Ops-скрипты S3 используют общий StorageConfig и builder клиента."""

from __future__ import annotations

import argparse
from typing import Any

import pytest
from scripts.ops import storage_init, storage_probe

from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.config.secrets import encrypt_value as storage_init_secret_encrypt
from src.infrastructure.config.storage import StorageConfig, StorageS3Config


@pytest.fixture(autouse=True)
def _isolated_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолировать StorageConfig от личного `.env.local` и переменных процесса."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    for name in (
        'STORAGE_BACKEND',
        'STORAGE_TTL_DAYS',
        'STORAGE_ALLOW_DB_FALLBACK',
        'STORAGE_S3__ENDPOINT_URL',
        'STORAGE_S3__BUCKET',
        'STORAGE_S3__ACCESS_KEY',
        'STORAGE_S3__SECRET_KEY',
        'STORAGE_S3__REGION',
        'STORAGE_S3__ADDRESSING_STYLE',
        'STORAGE_S3__CA_PATH',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('STORAGE_S3__ENDPOINT_URL', 'http://127.0.0.1:8333')
    monkeypatch.setenv('STORAGE_S3__ACCESS_KEY', 'env-access')
    monkeypatch.setenv('STORAGE_S3__SECRET_KEY', 'env-secret')


def test_ops_load_config_uses_storage_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """TTL, bucket, region, addressing и CA берутся из общего StorageConfig."""
    monkeypatch.setenv('STORAGE_TTL_DAYS', '5')
    monkeypatch.setenv('STORAGE_S3__ADDRESSING_STYLE', 'virtual')
    monkeypatch.setenv('STORAGE_S3__CA_PATH', '/etc/ssl/s3-ca.pem')
    monkeypatch.setenv('STORAGE_S3__BUCKET', 'user-bucket')
    monkeypatch.setenv('STORAGE_S3__REGION', 'eu-central-1')

    config = storage_init.load_config()

    assert isinstance(config, StorageConfig)
    assert config.backend == 's3'
    assert config.ttl_days == 5
    assert config.s3.endpoint_url == 'http://127.0.0.1:8333'
    assert config.s3.bucket == 'user-bucket'
    assert config.s3.region == 'eu-central-1'
    assert config.s3.addressing_style == 'virtual'
    assert config.s3.ca_path == '/etc/ssl/s3-ca.pem'
    assert config.s3.access_key.get_secret_value() == 'env-access'
    assert config.s3.secret_key.get_secret_value() == 'env-secret'


def test_ops_defaults_match_config_class() -> None:
    """Без override действуют дефолты StorageS3Config: path-style и TTL 3 дня."""
    config = storage_init.load_config()

    assert config.ttl_days == 3
    assert config.s3.bucket == StorageS3Config().bucket == 'sisyphus-files'
    assert config.s3.region == 'us-east-1'
    assert config.s3.addressing_style == 'path'


def test_ops_cli_overrides_keep_other_env_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI override меняет только переданные поля, сохраняя env/dotenv остальных."""
    monkeypatch.setenv('STORAGE_S3__ADDRESSING_STYLE', 'virtual')
    monkeypatch.setenv('STORAGE_S3__CA_PATH', '/ca.pem')

    config = storage_init.load_config(
        endpoint_url='https://s3.internal:9443',
        bucket='cli-bucket',
        access_key='cli-access',
        secret_key='cli-secret',  # noqa: S106 - тестовый литерал
        region='us-west-2',
        ttl_days=7,
    )

    assert config.s3.endpoint_url == 'https://s3.internal:9443'
    assert config.s3.bucket == 'cli-bucket'
    assert config.s3.access_key.get_secret_value() == 'cli-access'
    assert config.s3.secret_key.get_secret_value() == 'cli-secret'
    assert config.s3.region == 'us-west-2'
    assert config.ttl_days == 7
    assert config.s3.addressing_style == 'virtual'
    assert config.s3.ca_path == '/ca.pem'


def test_ops_config_error_names_missing_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка конфигурации не прячет имя отсутствующей переменной и не содержит секретов."""
    monkeypatch.delenv('STORAGE_S3__ENDPOINT_URL')

    with pytest.raises(storage_init.StorageConfigError) as exc_info:
        storage_init.load_config()

    message = str(exc_info.value)
    assert 'STORAGE_S3__ENDPOINT_URL' in message
    assert 'env-secret' not in message


def test_ops_encrypted_secret_without_key_names_env_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зашифрованный S3-секрет без `APPLICATION_KEY` называет STORAGE_S3__SECRET_KEY."""
    monkeypatch.setenv('APPLICATION_KEY', 'ops-test-key')
    token = storage_init_secret_encrypt('plain-secret')
    monkeypatch.delenv('APPLICATION_KEY')
    monkeypatch.setenv('STORAGE_S3__SECRET_KEY', token)

    with pytest.raises(storage_init.StorageConfigError, match='STORAGE_S3__SECRET_KEY'):
        storage_init.load_config()


def test_ops_build_client_uses_shared_addressing_and_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    """Builder передаёт addressing style, CA и TTL/таймауты в boto3 без дубля."""
    seen: dict[str, Any] = {}

    def _fake_client(service: str, **kwargs: Any) -> object:
        seen['service'] = service
        seen.update(kwargs)
        return object()

    monkeypatch.setattr('src.infrastructure.storage.object_store_s3.boto3.client', _fake_client)
    config = StorageConfig(
        backend='s3',
        ttl_days=4,
        s3=StorageS3Config(
            endpoint_url='https://s3.internal:9443',
            bucket='user-bucket',
            access_key='access',
            secret_key='secret',  # noqa: S106 - тестовый литерал
            addressing_style='virtual',
            ca_path='/ca.pem',
        ),
    )

    storage_init.build_client(config, timeout=12.0)

    assert seen['service'] == 's3'
    assert seen['endpoint_url'] == 'https://s3.internal:9443'
    assert seen['aws_access_key_id'] == 'access'
    assert seen['aws_secret_access_key'] == 'secret'  # noqa: S105 - тестовый литерал
    assert seen['verify'] == '/ca.pem'
    boto_cfg = seen['config']
    assert boto_cfg.s3 == {'addressing_style': 'virtual'}
    assert boto_cfg.connect_timeout == 12.0
    assert boto_cfg.read_timeout == 12.0
    assert boto_cfg.retries == {'max_attempts': 3, 'mode': 'standard'}


def test_probe_uses_shared_config_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    """`storage_probe` пишет/читает/удаляет объект в bucket из общего StorageConfig."""
    monkeypatch.setenv('STORAGE_S3__BUCKET', 'probe-bucket')
    calls: list[tuple[str, str]] = []

    class _Body:
        def read(self) -> bytes:
            return b'probe-body'

    class _Client:
        def put_object(self, **kwargs: Any) -> None:
            calls.append(('put', str(kwargs['Bucket'])))

        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(('get', str(kwargs['Bucket'])))
            return {'Body': _Body()}

        def delete_object(self, **kwargs: Any) -> None:
            calls.append(('delete', str(kwargs['Bucket'])))

    monkeypatch.setattr(storage_probe, '_probe_body', lambda: b'probe-body')
    config = storage_probe._config_from_args(
        argparse.Namespace(
            endpoint_url=None,
            bucket=None,
            access_key=None,
            secret_key=None,
            region=None,
        )
    )

    assert storage_probe._run_probe(_Client(), config) == 0
    assert calls == [('put', 'probe-bucket'), ('get', 'probe-bucket'), ('delete', 'probe-bucket')]


def test_safe_message_removes_s3_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение об ошибке S3 санитизирует ключи и endpoint."""
    config = storage_init.load_config(endpoint_url='http://10.0.0.5:8333')

    message = storage_init.safe_message(
        RuntimeError('failed http://10.0.0.5:8333 key env-access env-secret'),
        config,
    )

    assert 'http://10.0.0.5:8333' not in message
    assert 'env-access' not in message
    assert 'env-secret' not in message


def test_storage_probe_build_client_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe передаёт CLI timeout в общий builder, а не держит свой клиент."""
    seen: dict[str, Any] = {}

    def _fake_client(service: str, **kwargs: Any) -> object:
        seen['timeout'] = kwargs['config'].read_timeout
        return object()

    monkeypatch.setattr('src.infrastructure.storage.object_store_s3.boto3.client', _fake_client)
    args = storage_probe._parse_args(['--timeout', '41'])

    storage_probe.build_client(storage_probe._config_from_args(args), timeout=args.timeout)

    assert seen['timeout'] == 41
