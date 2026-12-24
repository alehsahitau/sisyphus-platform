"""Повторить удаления из внешнего реестра после restore бэкапа или PITR.

Бэкап возвращает `app.*` и `langgraph.*` на момент копии: аккаунты, удалённые
после снятия дампа, снова появляются. Реестр `deletions.jsonl` живёт вне
восстанавливаемого окна, поэтому replay заново удаляет каждый `user_id` через
`PostgresAccountData.delete_user_data` (tombstone, `app.*`, checkpoints и
Store в одной транзакции).

DSN берётся только из `--dsn` или `REPLAY_DELETIONS_DATABASE_URL`; fallback на
`DATABASE_URL` запрещён, чтобы replay случайно не пошёл в рабочую БД. Перед
чтением DSN загружаются dotenv-файлы стенда (`environment/`), но переменная
процесса остаётся приоритетнее файла. Для проверки реестра без БД — `--dry-run`.

Коды выхода: 0 — успех, 1 — сбой replay, 2 — ошибка конфигурации или реестра.
Повторный запуск идемпотентен: отсутствие пользователя не ошибка, tombstone
всё равно фиксируется.

Запуск:
    REPLAY_DELETIONS_DATABASE_URL=postgresql://... \
        uv run python scripts/db/replay_deletions.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

# Прямой запуск не имеет корня репозитория в sys.path, а импорты проекта —
# абсолютные `src.*`; bootstrap возвращает проверенный корень.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from src.application.errors import DeletionLedgerError
from src.infrastructure.config.env import load_env_file
from src.infrastructure.logging import setup_logging
from src.infrastructure.persistence.identity.account_data_postgres import PostgresAccountData
from src.infrastructure.persistence.identity.deletion_ledger import (
    LEDGER_FILENAME,
    ledger_dir_from_env,
    read_deletion_records,
    unique_user_ids,
)
from src.infrastructure.persistence.postgres_pool import open_postgres_pool_for_dsn
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

__all__ = ['main']

DSN_ENV = 'REPLAY_DELETIONS_DATABASE_URL'


async def _replay_user_ids(user_ids: Sequence[str], *, account_data: Any) -> int:
    """Асинхронно применить удаление к каждому `user_id`."""
    for user_id in user_ids:
        await account_data.delete_user_data(user_id=user_id)
        print(f'replay: удаление применено для {user_id}')
    return len(user_ids)


async def _replay(dsn: str, user_ids: Sequence[str]) -> int:
    """Открыть пул с общими kwargs соединения, повторить удаления и закрыть пул."""
    async with open_postgres_pool_for_dsn(dsn, min_size=1, max_size=1) as pool:
        return await _replay_user_ids(user_ids, account_data=PostgresAccountData(pool=pool))


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать флаги replay; DSN из `DATABASE_URL` намеренно не читается."""
    parser = argparse.ArgumentParser(
        description='Повторить удаления аккаунтов из внешнего реестра после restore PostgreSQL.',
    )
    parser.add_argument('--dsn', default=None, help=f'DSN восстанавливаемой БД (или {DSN_ENV}).')
    parser.add_argument('--ledger-dir', default=None, help='Каталог реестра (или SISYPHUS_DELETION_LEDGER_DIR).')
    parser.add_argument('--dry-run', action='store_true', help='Показать пользователей без подключения к БД.')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Загрузить dotenv стенда, выполнить replay; вернуть код выхода процесса."""
    load_env_file()
    args = _parse_args(argv)
    ledger_dir = Path(args.ledger_dir) if args.ledger_dir else ledger_dir_from_env()
    ledger_file = ledger_dir / LEDGER_FILENAME
    try:
        records = read_deletion_records(ledger_file)
    except DeletionLedgerError as exc:
        print(f'[ERROR] {exc.message} ({ledger_file})', file=sys.stderr)
        return 2
    user_ids = unique_user_ids(records)
    if args.dry_run:
        for user_id in user_ids:
            print(f'replay (dry-run): будет удалён {user_id}')
        print(f'replay (dry-run): записей {len(records)}, пользователей {len(user_ids)}')
        return 0

    dsn = (args.dsn or os.getenv(DSN_ENV, '')).strip()
    if not dsn:
        print(f'[ERROR] DSN не задан: используйте --dsn или {DSN_ENV}', file=sys.stderr)
        return 2

    try:
        processed = run_compatible(_replay(dsn, user_ids))
    except Exception as exc:  # noqa: BLE001 - CLI возвращает код, а не трассировку с DSN
        print(f'[ERROR] replay удалений не выполнен: {type(exc).__name__}', file=sys.stderr)
        return 1
    print(f'replay завершён: записей {len(records)}, пользователей {processed}')
    return 0


if __name__ == '__main__':
    # CLI без DEBUG-шума; `main` не настраивает logging, чтобы тесты не меняли процесс.
    setup_logging(level='INFO')
    raise SystemExit(main())
