"""Идемпотентная инициализация общего S3-бакета пользовательских файлов.

Бакет `sisyphus-files` общий для бессрочной памяти/скиллов и короткоживущих
исходников: глобальный lifecycle удаления на нём запрещён, иначе память
исчезнет по таймеру. `STORAGE_TTL_DAYS` хранит заявленный срок исходных байтов
в приложении; автоматический sweeper для `users/<id>/input/` пока не
реализован (открытый долг в `docs/plans/plan.md`). Скрипт создаёт бакет,
проверяет отсутствие опасных expiration-правил и никогда не меняет lifecycle
молча: при найденном правиле он сообщает об ошибке с ненулевым кодом.
`--check` только читает состояние. Ключи и endpoint не печатаются.

Параметры подключения берутся из общего `StorageConfig` (`STORAGE_*` /
`STORAGE_S3__*`, включая `enc:`-секреты и dotenv стенда); CLI-аргументы —
явные override поверх окружения.

Пример:
    STORAGE_S3__ENDPOINT_URL=http://127.0.0.1:8333 \
    STORAGE_S3__ACCESS_KEY=... STORAGE_S3__SECRET_KEY=... \
    uv run python -m scripts.ops.storage_init --check
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error
from src.infrastructure.config.secrets import SecretStorageError
from src.infrastructure.config.storage import StorageConfig
from src.infrastructure.storage.object_store_s3 import build_s3_client

__all__ = [
    'DEFAULT_TIMEOUT',
    'LifecycleExpirationRule',
    'StorageConfig',
    'build_client',
    'load_config',
    'main',
    'safe_message',
]

DEFAULT_TIMEOUT = 30.0

_OK = 0
_FAILED = 1
_CONFIG_ERROR = 2

#: Регион, для которого S3 не принимает `CreateBucketConfiguration`.
_NO_LOCATION_REGION = 'us-east-1'

#: Корни постоянных пользовательских данных: lifecycle не должен их удалять.
_PROTECTED_ROOTS = ('users/', 'product/')


@dataclass(frozen=True, slots=True)
class LifecycleExpirationRule:
    """Включённое правило истечения объектов в бакете."""

    rule_id: str
    prefix: str
    days: int | None
    expires_on: str | None


class StorageConfigError(ValueError):
    """Не заданы обязательные параметры хранилища или они невалидны."""


def _validation_message(exc: ValidationError) -> str:
    """Краткое описание ошибок pydantic без значений (секреты не утекают)."""
    parts: list[str] = []
    for error in exc.errors(include_url=False):
        location = '.'.join(str(part) for part in error.get('loc', ()))
        message = str(error.get('msg', ''))
        parts.append(f'{location}: {message}' if location else message)
    return '; '.join(parts) or 'некорректная конфигурация хранилища'


def load_config(
    *,
    endpoint_url: str | None = None,
    bucket: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
    region: str | None = None,
    ttl_days: int | None = None,
) -> StorageConfig:
    """Собрать конфигурацию через общий `StorageConfig`; явные аргументы сильнее env."""
    overrides: dict[str, Any] = {'backend': 's3'}
    if ttl_days is not None:
        overrides['ttl_days'] = ttl_days
    s3_overrides: dict[str, str] = {}
    for name, value in (
        ('endpoint_url', endpoint_url),
        ('bucket', bucket),
        ('access_key', access_key),
        ('secret_key', secret_key),
        ('region', region),
    ):
        if value is not None:
            s3_overrides[name] = value.strip()
    if s3_overrides:
        overrides['s3'] = s3_overrides
    try:
        return StorageConfig.load(**overrides)
    except ValidationError as exc:
        raise StorageConfigError(_validation_message(exc)) from exc
    except SecretStorageError as exc:
        raise StorageConfigError(str(exc)) from exc


def _config_from_args(args: argparse.Namespace) -> StorageConfig:
    """Собрать конфигурацию из аргументов CLI и окружения."""
    return load_config(
        endpoint_url=args.endpoint_url,
        bucket=args.bucket,
        access_key=args.access_key,
        secret_key=args.secret_key,
        region=args.region,
        ttl_days=args.ttl_days,
    )


def build_client(config: StorageConfig, *, timeout: float = DEFAULT_TIMEOUT) -> Any:
    """Создать S3-клиент общим builder'ом приложения."""
    return build_s3_client(config.s3, connect_timeout=timeout, read_timeout=timeout)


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
    if config.s3.region == _NO_LOCATION_REGION:
        client.create_bucket(Bucket=config.s3.bucket)
        return
    client.create_bucket(
        Bucket=config.s3.bucket,
        CreateBucketConfiguration={'LocationConstraint': config.s3.region},
    )


def _ensure_bucket(client: Any, config: StorageConfig) -> None:
    """Создать бакет, если его ещё нет; повторный запуск ничего не ломает."""
    if _bucket_exists(client, config.s3.bucket):
        print('bucket: exists', flush=True)
        return
    _create_bucket(client, config)
    print('bucket: created', flush=True)


def _rule_prefix(rule: dict[str, Any]) -> str:
    """Извлечь префикс правила; неизвестный фильтр считается глобальным."""
    filter_value = rule.get('Filter')
    if isinstance(filter_value, dict):
        and_filter = filter_value.get('And')
        if isinstance(and_filter, dict):
            prefix = and_filter.get('Prefix')
            if isinstance(prefix, str):
                return prefix
        prefix = filter_value.get('Prefix')
        if isinstance(prefix, str):
            return prefix
        return ''
    prefix = rule.get('Prefix')
    return prefix if isinstance(prefix, str) else ''


def _lifecycle_expiration_rules(client: Any, bucket: str) -> tuple[LifecycleExpirationRule, ...]:
    """Прочитать включённые expiration-правила; отсутствие конфигурации — пусто."""
    try:
        response = client.get_bucket_lifecycle_configuration(Bucket=bucket)
    except ClientError as exc:
        code = str(exc.response.get('Error', {}).get('Code', ''))
        if code in {'NoSuchLifecycleConfiguration', 'NotFound', '404'}:
            return ()
        raise
    rules: list[LifecycleExpirationRule] = []
    for rule in response.get('Rules', ()):
        if not isinstance(rule, dict) or str(rule.get('Status', '')) != 'Enabled':
            continue
        expiration = rule.get('Expiration')
        if not isinstance(expiration, dict) or not expiration:
            continue
        days = expiration.get('Days')
        expires_on = expiration.get('Date')
        rules.append(
            LifecycleExpirationRule(
                rule_id=str(rule.get('ID', '')),
                prefix=_rule_prefix(rule),
                days=days if isinstance(days, int) else None,
                expires_on=str(expires_on) if expires_on is not None else None,
            )
        )
    return tuple(rules)


def _covers_protected_prefix(prefix: str) -> bool:
    """Проверить, может ли expiration-префикс удалить users/ или product/."""
    normalized = prefix.lstrip('/')
    if not normalized:
        return True
    return any(normalized == root.rstrip('/') or normalized.startswith(root) for root in _PROTECTED_ROOTS)


def _unsafe_expiration_rules(
    rules: tuple[LifecycleExpirationRule, ...],
) -> tuple[LifecycleExpirationRule, ...]:
    """Вернуть включённые expiration-правила, покрывающие постоянные данные."""
    return tuple(rule for rule in rules if _covers_protected_prefix(rule.prefix))


def _format_unsafe_rules(rules: tuple[LifecycleExpirationRule, ...]) -> str:
    """Кратко перечислить опасные правила без ключей и endpoint."""
    parts: list[str] = []
    for rule in rules:
        label = rule.rule_id or 'без-id'
        expiry = f'{rule.days}d' if rule.days is not None else (rule.expires_on or 'date')
        prefix = rule.prefix or '<весь бакет>'
        parts.append(f'{label}:{prefix}:{expiry}')
    return ', '.join(parts)


def _check_lifecycle(client: Any, config: StorageConfig) -> int:
    """Проверить отсутствие опасного lifecycle без изменения бакета."""
    rules = _lifecycle_expiration_rules(client, config.s3.bucket)
    unsafe = _unsafe_expiration_rules(rules)
    if unsafe:
        print(
            f'lifecycle: unsafe expiration covers users/ or product/: {_format_unsafe_rules(unsafe)}',
            flush=True,
        )
        return _FAILED
    if not rules:
        print('lifecycle: none', flush=True)
    else:
        print('lifecycle: ok', flush=True)
    return _OK


def _check(client: Any, config: StorageConfig) -> int:
    """Проверить бакет и отсутствие глобального TTL без записи."""
    if not _bucket_exists(client, config.s3.bucket):
        print('bucket: missing', flush=True)
        return _FAILED
    print('bucket: exists', flush=True)
    return _check_lifecycle(client, config)


def _wait_for_endpoint(operation: Callable[[], None], timeout: float) -> None:
    """Повторить операцию, пока S3 не поднимется в пределах таймаута."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            operation()
            return
        except BotoCoreError, OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))


def safe_message(exc: BaseException, config: StorageConfig | None) -> str:
    """Убрать из текста ошибки ключи и endpoint перед печатью."""
    endpoint = config.s3.endpoint_url if config is not None else ''
    message = sanitize_error(exc, endpoint)
    if config is not None:
        for secret in (
            config.s3.secret_key.get_secret_value(),
            config.s3.access_key.get_secret_value(),
        ):
            if secret:
                message = message.replace(secret, '<secret>')
    return message


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI; значения по умолчанию — из окружения."""
    parser = argparse.ArgumentParser(
        prog='storage_init.py',
        description='Создать общий S3-бакет и проверить отсутствие глобального lifecycle (idempotent).',
    )
    parser.add_argument('--endpoint-url', help='S3 endpoint; по умолчанию STORAGE_S3__ENDPOINT_URL')
    parser.add_argument('--bucket', help='S3 bucket; по умолчанию STORAGE_S3__BUCKET')
    parser.add_argument('--access-key', help='access key; по умолчанию STORAGE_S3__ACCESS_KEY')
    parser.add_argument('--secret-key', help='secret key; по умолчанию STORAGE_S3__SECRET_KEY')
    parser.add_argument('--region', help='регион; по умолчанию STORAGE_S3__REGION')
    parser.add_argument(
        '--ttl-days',
        type=int,
        default=None,
        help='заявленный срок исходных байтов в приложении; lifecycle бакета не задаёт',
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
        client = build_client(config, timeout=args.timeout)
        if args.check:
            return _check(client, config)
        _wait_for_endpoint(lambda: _ensure_bucket(client, config), args.timeout)
        return _check_lifecycle(client, config)
    except StorageConfigError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except (BotoCoreError, ClientError, OSError) as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _FAILED


if __name__ == '__main__':
    raise SystemExit(main())
