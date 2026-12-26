"""Ротация KEK Secret Vault: перевыпуск `wrapped_dek` без перешифрования данных.

Скрипт читает строки `app.user_secrets` указанной старой версии KEK и
переоборачивает DEK новым KEK (`wrapped_dek = wrap_nonce || wrapped`), обновляя
`kek_version`. Шифротекст значения и его nonce не меняются: AAD строки остаётся
прежним. Батчи идут в отдельных транзакциях (`FOR UPDATE`), `--dry-run` только
считает строки. Ключи и открытые секреты в вывод не попадают; ошибки
санитизируются через `scripts._errors` (DSN → `<dsn>`).

DSN берётся из `--dsn`, затем `SECRETS_VAULT_DATABASE_URL`, затем `DATABASE_URL`
(через `resolve_env_value`, поэтому учитываются dotenv стенда и `enc:`).
KEK читаются из окружения: `SISYPHUS_SECRETS_KEK_V<FROM>` и `..._V<TO>`.

Коды выхода: 0 — успех, 1 — ошибка БД/ротации, 2 — конфигурация или ключи.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error
from src.domain.secrets_vault import SecretVaultError, secret_aad
from src.infrastructure.config.env import load_env_file, resolve_env_value
from src.infrastructure.config.secrets import SecretStorageError
from src.infrastructure.logging import setup_logging
from src.infrastructure.security.secrets_vault import (
    EnvKekProvider,
    rewrap_wrapped_dek,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['main', 'rotate_wrapped_dek_for_row']

DSN_ENV = 'SECRETS_VAULT_DATABASE_URL'
FALLBACK_DSN_ENV = 'DATABASE_URL'

_OK = 0
_RUNTIME_ERROR = 1
_CONFIG_ERROR = 2


class _ConfigError(RuntimeError):
    """Ошибка конфигурации ротации без секретов и DSN."""


def rotate_wrapped_dek_for_row(
    row: Sequence[Any],
    *,
    old_kek: bytes,
    new_kek: bytes,
) -> bytes:
    """Перевыпустить `wrapped_dek` одной строки по её AAD.

    Ожидает строку выборки в порядке
    `(secret_id, user_id, scope, binding_key, wrapped_dek)`.
    """
    secret_id, user_id, scope, binding_key, wrapped_dek = row
    aad = secret_aad(str(user_id), str(scope), str(binding_key), str(secret_id))
    return rewrap_wrapped_dek(bytes(wrapped_dek), aad=aad, old_kek=old_kek, new_kek=new_kek)


def _positive_int(raw: str) -> int:
    """Разобрать положительное целое для argparse."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('ожидается целое число') from exc
    if value < 1:
        raise argparse.ArgumentTypeError('ожидается положительное целое')
    return value


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать параметры ротации."""
    parser = argparse.ArgumentParser(
        description='Ротация KEK Secret Vault: перевыпуск wrapped_dek с версии from на to.',
    )
    parser.add_argument('--from-version', type=_positive_int, required=True, help='исходная версия KEK')
    parser.add_argument('--to-version', type=_positive_int, default=None, help='целевая версия (по умолчанию активная)')
    parser.add_argument('--batch-size', type=_positive_int, default=200, help='размер батча строк')
    parser.add_argument('--dry-run', action='store_true', help='только посчитать строки без записи')
    parser.add_argument('--dsn', default=None, help=f'DSN БД (или {DSN_ENV}/{FALLBACK_DSN_ENV})')
    return parser.parse_args(argv)


def _resolve_dsn(explicit: str | None) -> str:
    """Найти DSN: аргумент, затем SECRETS_VAULT_DATABASE_URL, затем DATABASE_URL."""
    if explicit and explicit.strip():
        return explicit.strip()
    for name in (DSN_ENV, FALLBACK_DSN_ENV):
        value = resolve_env_value(name).strip()
        if value:
            return value
    raise _ConfigError(f'DSN не задан: используйте --dsn, {DSN_ENV} или {FALLBACK_DSN_ENV}')


def _count_rows(conn: psycopg.Connection[Any], *, from_version: int) -> int:
    """Посчитать строки старой версии KEK без изменений."""
    with conn.cursor() as cur:
        cur.execute('SELECT count(*) FROM app.user_secrets WHERE kek_version = %s', (from_version,))
        row = cur.fetchone()
    return int(row[0]) if row is not None else 0


def _rotate_rows(
    conn: psycopg.Connection[Any],
    *,
    from_version: int,
    to_version: int,
    old_kek: bytes,
    new_kek: bytes,
    batch_size: int,
) -> int:
    """Перевыпустить обёртки DEK батчами и вернуть число обработанных строк."""
    rotated = 0
    while True:
        now = datetime.now(tz=UTC)
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                'SELECT secret_id, user_id, scope, binding_key, wrapped_dek '
                'FROM app.user_secrets WHERE kek_version = %s '
                'ORDER BY secret_id LIMIT %s FOR UPDATE',
                (from_version, batch_size),
            )
            rows = cur.fetchall()
            for row in rows:
                secret_id = str(row[0])
                new_wrapped = rotate_wrapped_dek_for_row(row, old_kek=old_kek, new_kek=new_kek)
                cur.execute(
                    'UPDATE app.user_secrets SET wrapped_dek = %s, kek_version = %s, updated_at = %s '
                    'WHERE secret_id = %s AND kek_version = %s',
                    (new_wrapped, to_version, now, secret_id, from_version),
                )
                if cur.rowcount != 1:
                    raise RuntimeError('строка Secret Vault изменилась во время ротации')
                rotated += 1
        if len(rows) < batch_size:
            return rotated


def _rotate(
    dsn: str,
    *,
    from_version: int,
    to_version: int,
    old_kek: bytes,
    new_kek: bytes,
    batch_size: int,
    dry_run: bool,
) -> int:
    """Выполнить ротацию (или подсчёт в dry-run) и вернуть число строк."""
    with psycopg.connect(dsn) as conn:
        if dry_run:
            return _count_rows(conn, from_version=from_version)
        return _rotate_rows(
            conn,
            from_version=from_version,
            to_version=to_version,
            old_kek=old_kek,
            new_kek=new_kek,
            batch_size=batch_size,
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI; возвращает код процесса без раскрытия ключей и DSN."""
    load_env_file()
    args = _parse_args(argv)
    dsn = ''
    try:
        provider = EnvKekProvider()
        to_version = args.to_version if args.to_version is not None else provider.active_version()
        if args.from_version == to_version:
            raise _ConfigError('исходная и целевая версии KEK совпадают')
        old_kek = provider.get_kek(args.from_version)
        new_kek = provider.get_kek(to_version)
        dsn = _resolve_dsn(args.dsn)
        processed = _rotate(
            dsn,
            from_version=args.from_version,
            to_version=to_version,
            old_kek=old_kek,
            new_kek=new_kek,
            batch_size=args.batch_size,
            dry_run=args.dry_run,
        )
    except (_ConfigError, SecretStorageError, SecretVaultError) as exc:
        print(f'[ERROR] ротация KEK: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return _CONFIG_ERROR
    except Exception as exc:  # noqa: BLE001 - CLI не печатает DSN/секреты
        print(
            f'[ERROR] ротация KEK не выполнена: {type(exc).__name__}: {sanitize_error(exc, dsn)}',
            file=sys.stderr,
        )
        return _RUNTIME_ERROR

    prefix = 'dry-run' if args.dry_run else 'rotated'
    print(f'{prefix}: rows={processed} from={args.from_version} to={to_version}')
    return _OK


if __name__ == '__main__':
    setup_logging(level='INFO')
    raise SystemExit(main())
