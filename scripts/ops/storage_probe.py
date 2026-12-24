"""Проверка S3-хранилища не-PII пробником: put → get → delete.

Скрипт пишет короткий технический объект, сравнивает прочитанные байты и
удаляет его. Ключи и endpoint не печатаются. Коды возврата: 0 — все три
операции успешны, 1 — проверка или удаление не удались, 2 — ошибка
конфигурации. Подключение берётся из общего `StorageConfig`, как у приложения
и `storage_init`.

Пример:
    STORAGE_S3__ENDPOINT_URL=http://127.0.0.1:8333 \
    STORAGE_S3__ACCESS_KEY=... STORAGE_S3__SECRET_KEY=... \
    uv run python -m scripts.ops.storage_probe
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts.ops.storage_init import (
    DEFAULT_TIMEOUT,
    StorageConfig,
    StorageConfigError,
    build_client,
    load_config,
    safe_message,
)

__all__ = ['main']

_OK = 0
_FAILED = 1
_CONFIG_ERROR = 2

#: Префикс пробных объектов: не пересекается с пользовательскими `users/`.
_PROBE_PREFIX = '_probe/'


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI; значения по умолчанию — из окружения."""
    parser = argparse.ArgumentParser(
        prog='storage_probe.py',
        description='Проверить S3-хранилище пробником put/get/delete.',
    )
    parser.add_argument('--endpoint-url', help='S3 endpoint; по умолчанию STORAGE_S3__ENDPOINT_URL')
    parser.add_argument('--bucket', help='S3 bucket; по умолчанию STORAGE_S3__BUCKET')
    parser.add_argument('--access-key', help='access key; по умолчанию STORAGE_S3__ACCESS_KEY')
    parser.add_argument('--secret-key', help='secret key; по умолчанию STORAGE_S3__SECRET_KEY')
    parser.add_argument('--region', help='регион; по умолчанию STORAGE_S3__REGION')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='таймаут операций, сек')
    return parser.parse_args(argv)


def _config_from_args(args: argparse.Namespace) -> StorageConfig:
    """Собрать параметры подключения из аргументов CLI и env."""
    return load_config(
        endpoint_url=args.endpoint_url,
        bucket=args.bucket,
        access_key=args.access_key,
        secret_key=args.secret_key,
        region=args.region,
    )


def _probe_body() -> bytes:
    """Содержимое пробника: метка времени без пользовательских данных."""
    return f'sisyphus storage probe {datetime.now(tz=UTC).isoformat()}'.encode()


def _delete_probe(client: Any, config: StorageConfig, key: str) -> None:
    """Удалить пробный объект, чтобы проверка не оставляла мусор."""
    client.delete_object(Bucket=config.s3.bucket, Key=key)
    print('delete: ok', flush=True)


def _run_probe(client: Any, config: StorageConfig) -> int:
    """Выполнить put→get→delete и вернуть код проверки."""
    key = f'{_PROBE_PREFIX}{uuid.uuid4().hex}.txt'
    body = _probe_body()
    created = False
    received = b''
    try:
        client.put_object(
            Bucket=config.s3.bucket,
            Key=key,
            Body=body,
            ContentType='text/plain',
        )
        created = True
        print('put: ok', flush=True)
        response = client.get_object(Bucket=config.s3.bucket, Key=key)
        received = response['Body'].read()
    finally:
        if created:
            _delete_probe(client, config, key)
    if received != body:
        print(f'get: mismatch ({len(received)} bytes)', flush=True)
        return _FAILED
    print(f'get: ok ({len(received)} bytes)', flush=True)
    return _OK


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    config: StorageConfig | None = None
    try:
        args = _parse_args(argv)
        config = _config_from_args(args)
        return _run_probe(build_client(config, timeout=args.timeout), config)
    except StorageConfigError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except (BotoCoreError, ClientError, OSError) as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _FAILED


if __name__ == '__main__':
    raise SystemExit(main())
