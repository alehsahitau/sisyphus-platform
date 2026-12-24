"""Синхронизация продуктовой Markdown-памяти в S3-префикс `product/`.

Библиотека читается из пакета `src.agent_core.memory` — ядро `PRODUCT.md` и
дополнительный файл `MEMORY_AND_EVIDENCE.md` — и проверяется до обращения к S3.
Каждый файл идемпотентно перезаписывается под ключом
`product/<путь>`; чужие ключи и lifecycle бакета не меняются. `--check` только
сверяет наличие и совпадение байтов и ничего не пишет. Ключи, endpoint и
секреты не печатаются, ошибки санитизируются общим `safe_message`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Прямой запуск кладёт scripts/ops в sys.path[0], где secrets.py затеняет
# stdlib secrets при импорте deepagents через src.agent_core.
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() != _SCRIPT_DIR]
sys.path.insert(0, str(_SCRIPT_DIR.parents[1]))

from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402 - импорт после настройки sys.path

import scripts._bootstrap  # noqa: E402, F401 - проверка корня до импорта src.*
from scripts.ops.storage_init import (  # noqa: E402 - после настройки sys.path
    DEFAULT_TIMEOUT,
    StorageConfig,
    StorageConfigError,
    build_client,
    load_config,
    safe_message,
)
from src.agent_core.memory import (  # noqa: E402 - после настройки sys.path
    PRODUCT_MEMORY_ROOT,
    ProductMemoryError,
    load_product_memory_files,
    product_memory_object_key,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = ['main']

_OK = 0
_FAILED = 1
_CONFIG_ERROR = 2
_CONTENT_TYPE = 'text/markdown; charset=utf-8'
_MISSING_CODES = frozenset({'NoSuchKey', 'NotFound', '404'})


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать флаги CLI; параметры подключения по умолчанию — из окружения."""
    parser = argparse.ArgumentParser(
        prog='product_memory_sync.py',
        description='Идемпотентно синхронизировать продуктовую Markdown-память в S3-префикс product/.',
    )
    parser.add_argument('--endpoint-url', help='S3 endpoint; по умолчанию STORAGE_S3__ENDPOINT_URL')
    parser.add_argument('--bucket', help='S3 bucket; по умолчанию STORAGE_S3__BUCKET')
    parser.add_argument('--access-key', help='access key; по умолчанию STORAGE_S3__ACCESS_KEY')
    parser.add_argument('--secret-key', help='secret key; по умолчанию STORAGE_S3__SECRET_KEY')
    parser.add_argument('--region', help='регион; по умолчанию STORAGE_S3__REGION')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='таймаут операций S3, сек')
    parser.add_argument('--check', action='store_true', help='только сверить наличие и совпадение, не писать')
    return parser.parse_args(argv)


def _config_from_args(args: argparse.Namespace) -> StorageConfig:
    """Собрать параметры подключения из аргументов CLI и окружения."""
    return load_config(
        endpoint_url=args.endpoint_url,
        bucket=args.bucket,
        access_key=args.access_key,
        secret_key=args.secret_key,
        region=args.region,
    )


def _memory_targets(files: Mapping[str, str] | None = None) -> list[tuple[str, bytes]]:
    """Собрать S3-ключи и UTF-8 байты всех файлов библиотеки."""
    library = files if files is not None else load_product_memory_files()
    return [
        (product_memory_object_key(relative_path), text.encode('utf-8'))
        for relative_path, text in sorted(library.items())
    ]


def _is_missing_object(exc: ClientError) -> bool:
    """Отличить отсутствие объекта от ошибки бакета или доступа."""
    error = exc.response.get('Error', {})
    code = str(error.get('Code', '')).strip() if isinstance(error, dict) else ''
    return code in _MISSING_CODES


def _read_body(response: Any) -> bytes:
    """Прочитать и закрыть тело GET-ответа S3."""
    body = response.get('Body') if isinstance(response, dict) else None
    if body is None:
        return b''
    try:
        return bytes(body.read())
    finally:
        close = getattr(body, 'close', None)
        if callable(close):
            close()


def _check_objects(
    client: Any,
    bucket: str,
    targets: Sequence[tuple[str, bytes]],
) -> tuple[int, int]:
    """Вернуть `(missing, different)` по GET без изменения объектов."""
    missing = different = 0
    for key, expected in targets:
        try:
            response = client.get_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            if _is_missing_object(exc):
                missing += 1
                continue
            raise
        if _read_body(response) != expected:
            different += 1
    return missing, different


def _run_check(client: Any, config: StorageConfig, targets: Sequence[tuple[str, bytes]]) -> int:
    """Проверить наличие и содержимое объектов, ничего не записывая."""
    missing, different = _check_objects(client, config.s3.bucket, targets)
    if missing or different:
        print(f'product-memory: missing={missing} different={different}', flush=True)
        return _FAILED
    print(f'product-memory: ok ({len(targets)} files)', flush=True)
    return _OK


def _run_sync(client: Any, config: StorageConfig, targets: Sequence[tuple[str, bytes]]) -> int:
    """Перезаписать все файлы библиотеки с Markdown content-type."""
    for key, body in targets:
        client.put_object(
            Bucket=config.s3.bucket,
            Key=key,
            Body=body,
            ContentType=_CONTENT_TYPE,
        )
    print(f'product-memory: synced={len(targets)} prefix={PRODUCT_MEMORY_ROOT}', flush=True)
    return _OK


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI; возвращает код процесса."""
    config: StorageConfig | None = None
    try:
        args = _parse_args(argv)
        config = _config_from_args(args)
        targets = _memory_targets()
        client = build_client(config, timeout=args.timeout)
        if args.check:
            return _run_check(client, config, targets)
        return _run_sync(client, config, targets)
    except StorageConfigError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except ProductMemoryError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except ValueError as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _CONFIG_ERROR
    except (BotoCoreError, ClientError, OSError) as exc:
        print(f'[ERROR] {safe_message(exc, config)}', file=sys.stderr)
        return _FAILED


if __name__ == '__main__':
    raise SystemExit(main())
