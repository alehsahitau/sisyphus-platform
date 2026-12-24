"""Политика lifecycle бакета: глобальный TTL не создаётся, опасное правило ловится."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts.ops import storage_init

from src.infrastructure.config.storage import StorageConfig, StorageS3Config


def _config() -> StorageConfig:
    """Конфигурация S3-бакета для ops-скрипта."""
    return StorageConfig(
        backend='s3',
        s3=StorageS3Config(
            endpoint_url='http://127.0.0.1:8333',
            bucket='sisyphus-files',
            access_key='access',
            secret_key='secret',  # noqa: S106 - тестовый литерал
        ),
    )


class _Client:
    """Фейк S3: lifecycle чтение и запрет любых мутаций lifecycle."""

    def __init__(
        self,
        *,
        bucket_exists: bool = True,
        rules: list[dict[str, Any]] | None = None,
        lifecycle_missing: bool = False,
    ) -> None:
        self.bucket_exists = bucket_exists
        self.rules = rules
        self.lifecycle_missing = lifecycle_missing
        self.created: list[str] = []
        self.lifecycle_mutations: list[str] = []

    def head_bucket(self, **kwargs: Any) -> None:
        if not self.bucket_exists:
            raise ClientError(
                {'Error': {'Code': '404', 'Message': 'missing'}, 'ResponseMetadata': {'HTTPStatusCode': 404}},
                'HeadBucket',
            )

    def create_bucket(self, **kwargs: Any) -> None:
        self.bucket_exists = True
        self.created.append(str(kwargs['Bucket']))

    def get_bucket_lifecycle_configuration(self, **kwargs: Any) -> dict[str, Any]:
        if self.lifecycle_missing:
            raise ClientError(
                {
                    'Error': {'Code': 'NoSuchLifecycleConfiguration', 'Message': 'none'},
                    'ResponseMetadata': {'HTTPStatusCode': 404},
                },
                'GetBucketLifecycleConfiguration',
            )
        return {'Rules': list(self.rules or [])}

    def put_bucket_lifecycle_configuration(self, **kwargs: Any) -> None:
        self.lifecycle_mutations.append('put')

    def delete_bucket_lifecycle_configuration(self, **kwargs: Any) -> None:
        self.lifecycle_mutations.append('delete')


@pytest.mark.parametrize(
    'rule',
    [
        {'ID': 'global', 'Status': 'Enabled', 'Filter': {'Prefix': ''}, 'Expiration': {'Days': 3}},
        {'ID': 'users', 'Status': 'Enabled', 'Filter': {'Prefix': 'users/'}, 'Expiration': {'Days': 3}},
        {
            'ID': 'memory',
            'Status': 'Enabled',
            'Filter': {'Prefix': 'users/u1/memory/'},
            'Expiration': {'Days': 30},
        },
        {'ID': 'product', 'Status': 'Enabled', 'Filter': {'Prefix': 'product/'}, 'Expiration': {'Date': '2030-01-01'}},
    ],
)
def test_unsafe_expiration_rules_fail_check(rule: dict[str, Any]) -> None:
    """Правило, покрывающее users/ или product/, валит `--check` с явным сообщением."""
    client = _Client(rules=[rule])

    code = storage_init._check(client, _config())

    assert code == storage_init._FAILED
    assert client.lifecycle_mutations == []


def test_missing_lifecycle_is_ok(capsys: pytest.CaptureFixture[str]) -> None:
    """Отсутствие lifecycle — штатное состояние: bucket lifecycle TTL не задаёт."""
    client = _Client(lifecycle_missing=True)

    code = storage_init._check(client, _config())

    assert code == storage_init._OK
    assert 'lifecycle: none' in capsys.readouterr().out


def test_safe_probe_rule_is_allowed() -> None:
    """Правило только для `_probe/` не задевает память и пользователей."""
    client = _Client(
        rules=[{'ID': 'probe', 'Status': 'Enabled', 'Filter': {'Prefix': '_probe/'}, 'Expiration': {'Days': 1}}]
    )

    assert storage_init._check(client, _config()) == storage_init._OK


@pytest.mark.parametrize(
    ('prefix', 'expected'),
    [
        ('', True),
        ('/', True),
        ('users', True),
        ('users/', True),
        ('users/u1/memory/', True),
        ('product', True),
        ('product/', True),
        ('product/x/', True),
        ('products/', False),
        ('usersx/', False),
        ('_probe/', False),
        ('other/', False),
    ],
)
def test_protected_prefix_uses_segment_boundary(prefix: str, expected: bool) -> None:
    """Похожие имена (`products/`, `usersx/`) не считаются защищёнными корнями."""
    assert storage_init._covers_protected_prefix(prefix) is expected


def test_similar_prefix_lifecycle_rules_are_allowed() -> None:
    """Expiration на `products/` и `usersx/` не покрывает `product/` и `users/`."""
    client = _Client(
        rules=[
            {'ID': 'products', 'Status': 'Enabled', 'Filter': {'Prefix': 'products/'}, 'Expiration': {'Days': 1}},
            {'ID': 'usersx', 'Status': 'Enabled', 'Filter': {'Prefix': 'usersx/'}, 'Expiration': {'Days': 1}},
        ]
    )

    assert storage_init._check(client, _config()) == storage_init._OK


def test_disabled_global_rule_is_not_unsafe() -> None:
    """Выключенное правило не удаляет объекты и не считается опасным."""
    client = _Client(rules=[{'ID': 'old', 'Status': 'Disabled', 'Filter': {'Prefix': ''}, 'Expiration': {'Days': 3}}])

    assert storage_init._check(client, _config()) == storage_init._OK


def test_init_reports_unsafe_lifecycle_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`storage_init` не вызывает delete/put lifecycle молча при опасном правиле."""
    client = _Client(
        bucket_exists=True,
        rules=[{'ID': 'expire-user-input', 'Status': 'Enabled', 'Filter': {'Prefix': ''}, 'Expiration': {'Days': 3}}],
    )
    monkeypatch.setattr(storage_init, 'load_config', lambda **kwargs: _config())
    monkeypatch.setattr(storage_init, 'build_client', lambda config, timeout=30.0: client)

    code = storage_init.main([])

    out = capsys.readouterr().out
    assert code == storage_init._FAILED
    assert 'lifecycle: unsafe' in out
    assert 'expire-user-input' in out
    assert client.lifecycle_mutations == []


def test_init_creates_bucket_without_writing_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Инициализация создаёт отсутствующий бакет и не пишет lifecycle."""
    client = _Client(bucket_exists=False, lifecycle_missing=True)
    monkeypatch.setattr(storage_init, 'load_config', lambda **kwargs: _config())
    monkeypatch.setattr(storage_init, 'build_client', lambda config, timeout=30.0: client)

    code = storage_init.main([])

    assert code == storage_init._OK
    assert client.created == ['sisyphus-files']
    assert client.lifecycle_mutations == []
