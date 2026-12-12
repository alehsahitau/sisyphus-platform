"""Идемпотентная инициализация бакета S3 для исходных байтов объектов.

Создаёт бакет и правило lifecycle с `Expiration.Days`, чтобы исходный объект
удалялся даже при сбое приложения. `--check` только читает состояние и ничего
не меняет. Коды возврата: 0 — успех, 1 — операция или проверка не удалась,
2 — ошибка конфигурации. Ключи и endpoint не печатаются.

Пример:
    STORAGE_S3__ENDPOINT_URL=http://127.0.0.1:8333 \
    STORAGE_S3__ACCESS_KEY=... STORAGE_S3__SECRET_KEY=... \
    uv run python -m scripts.ops.storage_init --check
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402 - путь расширяется выше

__all__ = ['main']

DEFAULT_BUCKET = 'sisyphus-files'
DEFAULT_REGION = 'us-east-1'
DEFAULT_TTL_DAYS = 3
DEFAULT_TIMEOUT = 30.0

_OK = 0
_FAILED = 1
_CONFIG_ERROR = 2

#: Регион, для которого S3 не принимает `CreateBucketConfiguration`.
_NO_LOCATION_REGION = 'us-east-1'


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """Параметры подключения к S3, собранные из env и аргументов CLI."""

    endpoint_url: str
    bucket: str
    access_key: str
    secret_key: str
    region: str
    ttl_days: int
    timeout: float


class StorageConfigError(ValueError):
    """Не заданы обязательные параметры хранилища."""


def _env(name: str, default: str = '') -> str:
    """Прочитать переменную окружения без пробелов по краям."""
    return os.getenv(name, default).strip()


def _int_env(name: str, default: int) -> int:
    """Разобрать целочисленную переменную, не скрывая ошибку формата."""
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise StorageConfigError(f'{name} должен быть целым числом') from exc


def load_config(
    *,
    endpoint_url: str | None = None,
    bucket: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
    region: str | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
    timeout: float = DEFAULT_TIMEOUT,
) -> StorageConfig:
    """Собрать конфигурацию из явных значений и env; явное сильнее env."""
    endpoint = (endpoint_url or _env('STORAGE_S3__ENDPOINT_URL')).strip()
    bucket_name = (bucket or _env('STORAGE_S3__BUCKET', DEFAULT_BUCKET)).strip()
    access = (access_key or _env('STORAGE_S3__ACCESS_KEY')).strip()
    secret = (secret_key or _env('STORAGE_S3__SECRET_KEY')).strip()
    region_name = (region or _env('STORAGE_S3__REGION', DEFAULT_REGION)).strip()
    if not endpoint:
        raise StorageConfigError('не задан STORAGE_S3__ENDPOINT_URL')
    if not bucket_name:
        raise StorageConfigError('не задан STORAGE_S3__BUCKET')
    if not access or not secret:
        raise StorageConfigError('не заданы STORAGE_S3__ACCESS_KEY/STORAGE_S3__SECRET_KEY')
    if ttl_days <= 0:
        raise StorageConfigError('TTL должен быть положительным числом дней')
    return StorageConfig(
        endpoint_url=endpoint,
        bucket=bucket_name,
        access_key=access,
        secret_key=secret,
        region=region_name,
        ttl_days=ttl_days,
        timeout=timeout,
    )


def _config_from_args(args: argparse.Namespace) -> StorageConfig:
    """Собрать конфигурацию из аргументов CLI и env."""
    return load_config(
        endpoint_url=args.endpoint_url,
        bucket=args.bucket,
        access_key=args.access_key,
        secret_key=args.secret_key,
        region=args.region,
        ttl_days=args.ttl_days,
        timeout=args.timeout,
    )


def build_client(config: StorageConfig) -> Any:
    """Создать S3-клиент с path-style адресацией и повторами SDK."""
    return boto3.client(
        's3',
        endpoint_url=config.endpoint_url,
        aws_access_key_id=config.access_key,
        aws_secret_access_key=config.secret_key,
        region_name=config.region,
        config=Config(
            s3={'addressing_style': 'path'},
            signature_version='s3v4',
            connect_timeout=config.timeout,
            read_timeout=config.timeout,
            retries={'max_attempts': 3, 'mode': 'standard'},
        ),
    )


def _is_missing_bucket(exc: ClientError) -> bool:
    """Отличить отсутствие бакета от остальных ошибок S3."""
    code = str(exc.response.get('Error', {}).get('Code', ''))
    return code in {'404', 'NoSuchBucket', 'NotFound'}


def _bucket_exists(client: Any, bucket: str) -> bool:
    """Проверить бакет через head; отсутствие — это `False`, не ошибка."""
    try:
        client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        if _is_missing_bucket(exc):
            return False
        raise
    return True


def _create_bucket(client: Any, config: StorageConfig) -> None:
    """Создать бакет; для не-дефолтного региона передать расположение."""
    if config.region == _NO_LOCATION_REGION:
        client.create_bucket(Bucket=config.bucket)
        return
    client.create_bucket(
        Bucket=config.bucket,
        CreateBucketConfiguration={'LocationConstraint': config.region},
    )


def _ensure_bucket(client: Any, config: StorageConfig) -> None:
    """Создать бакет, если его ещё нет; повторный запуск ничего не ломает."""
    if _bucket_exists(client, config.bucket):
        print('bucket: exists', flush=True)
        return
    _create_bucket(client, config)
    print('bucket: created', flush=True)


def _put_lifecycle(client: Any, config: StorageConfig) -> None:
    """Выставить единственное правило истечения объектов."""
    client.put_bucket_lifecycle_configuration(
        Bucket=config.bucket,
        LifecycleConfiguration={
            'Rules': [
                {
                    'ID': 'expire-object-bytes',
                    'Status': 'Enabled',
                    'Filter': {'Prefix': ''},
                    'Expiration': {'Days': config.ttl_days},
                }
            ]
        },
    )
    print(f'lifecycle: expiration {config.ttl_days}d', flush=True)


def _lifecycle_days(client: Any, bucket: str) -> int | None:
    """Вернуть дни первого включённого правила истечения или `None`."""
    try:
        response = client.get_bucket_lifecycle_configuration(Bucket=bucket)
    except ClientError as exc:
        code = str(exc.response.get('Error', {}).get('Code', ''))
        if code in {'NoSuchLifecycleConfiguration', 'NoSuchBucket', '404'}:
            return None
        raise
    for rule in response.get('Rules', []):
        expiration = rule.get('Expiration')
        if rule.get('Status') == 'Enabled' and isinstance(expiration, dict):
            days = expiration.get('Days')
            if isinstance(days, int):
                return days
    return None


def _check(client: Any, config: StorageConfig) -> int:
    """Проверить бакет и TTL без записи."""
    if not _bucket_exists(client, config.bucket):
        print('bucket: missing', flush=True)
        return _FAILED
    print('bucket: exists', flush=True)
    days = _lifecycle_days(client, config.bucket)
    if days is None:
        print('lifecycle: missing', flush=True)
        return _FAILED
    if days != config.ttl_days:
        print(f'lifecycle: expiration {days}d, expected {config.ttl_days}d', flush=True)
        return _FAILED
    print(f'lifecycle: expiration {days}d', flush=True)
    return _OK


def _wait_for_endpoint(operation: Callable[[], None], timeout: float) -> None:
    """Повторить операцию, пока S3 не поднимется в пределах таймаута."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            operation()
            return
        except (BotoCoreError, OSError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))


def safe_message(exc: BaseException, config: StorageConfig | None) -> str:
    """Убрать из текста ошибки ключи и endpoint перед печатью."""
    message = sanitize_error(exc, config.endpoint_url if config else '')
    if config is not None:
        for secret in (config.secret_key, config.access_key):
            if secret:
                message = message.replace(secret, '<secret>')
    return message


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI; значения по умолчанию — из env."""
    parser = argparse.ArgumentParser(
        prog='storage_init.py',
        description='Создать бакет S3 и lifecycle исходных байтов объектов (idempotent).',
    )
    parser.add_argument('--endpoint-url', help='S3 endpoint; по умолчанию STORAGE_S3__ENDPOINT_URL')
    parser.add_argument('--bucket', help=f'S3 bucket; по умолчанию STORAGE_S3__BUCKET или {DEFAULT_BUCKET}')
    parser.add_argument('--access-key', help='access key; по умолчанию STORAGE_S3__ACCESS_KEY')
    parser.add_argument('--secret-key', help='secret key; по умолчанию STORAGE_S3__SECRET_KEY')
    parser.add_argument('--region', help=f'регион; по умолчанию STORAGE_S3__REGION или {DEFAULT_REGION}')
    parser.add_argument(
        '--ttl-days',
        type=int,
        default=_int_env('STORAGE_TTL_DAYS', DEFAULT_TTL_DAYS),
        help='срок жизни исходных байтов, дней',
    )
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='ожидание доступности S3, сек')
    parser.add_argument('--check', action='store_true', help='только проверить бакет и lifecycle')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    config: StorageConfig | None = None
    try:
        args = _parse_args(argv)
        config = _config_from_args(args)
        client = build_client(config)
        if args.check:
            return _check(client, config)
        _wait_for_endpoint(lambda: _ensure_bucket(client, config), config.timeout)
        _wait_for_endpoint(lambda: _put_lifecycle(client, config), config.timeout)
        return _OK
    except StorageConfigError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except (BotoCoreError, ClientError, OSError) as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _FAILED


if __name__ == '__main__':
    raise SystemExit(main())
