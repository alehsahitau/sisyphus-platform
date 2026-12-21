"""Smoke апгрейда схемы: данные релиза N-1 переживают новые миграции.

Порядок: пустая БД → bootstrap → все миграции, кроме последней → минимальные
строки пользователя, цели, разговора и запуска → оставшаяся миграция → проверка
ledger, данных и условий `/readyz`. Чистая схема и повторный `db_setup` не
показывают миграцию, несовместимую с уже существующими строками; этот сценарий
показывает. Он же проверяет, что версия сборки совпадает с head ledger.

DSN берётся только из `UPGRADE_SMOKE_DATABASE_URL`: fallback на `DATABASE_URL`
запрещён, иначе smoke мог бы писать в рабочую БД. База должна быть пустой —
ledger создаёт сам скрипт; создание и удаление базы остаются за вызывающей
стороной (`createdb`/`dropdb`, CI service).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

from psycopg import AsyncConnection
from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT as ROOT
from scripts._errors import sanitize_error
from src.agent_core.persistence import (
    MIGRATIONS_DIR,
    PersistenceBackend,
    PersistenceConfig,
    PersistenceHandle,
    create_postgres_persistence,
    migration_files,
)
from src.infrastructure.config import Environment
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import LiteralString

#: Переменная DSN: отдельное имя не даёт smoke случайно взять рабочую БД.
_DSN_ENV = 'UPGRADE_SMOKE_DATABASE_URL'

#: Фиксированные идентификаторы seed-строк: база пустая, поэтому переиспользование
#: безопасно, а diff в логе читается без случайных значений.
_USER_ID = 'upgrade-smoke-user'
_GOAL_ID = 'upgrade-smoke-goal'
_CONVERSATION_ID = 'upgrade-smoke-conversation'
_RUN_ID = 'upgrade-smoke-run'

#: Ledger повторяет DDL `db_manager.sh`: путь от корня репозитория и SHA-256.
_LEDGER_DDL = """
    CREATE SCHEMA IF NOT EXISTS app;
    CREATE TABLE IF NOT EXISTS app.schema_migrations (
        path TEXT PRIMARY KEY,
        checksum TEXT NOT NULL,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
"""

#: Апгрейд-путь имеет смысл только при наличии схемы N-1 и хотя бы одной новой.
_MIN_MIGRATIONS = 2


class UpgradeSmokeError(RuntimeError):
    """Smoke не прошёл: апгрейд схемы или данных небезопасен."""


def _normalize_dsn(raw: str) -> str:
    """Убрать SQLAlchemy-драйвер: `psycopg` понимает обычный `postgresql://`."""
    return raw.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')


def _checksum(path: Path) -> str:
    """SHA-256 содержимого без CR: NTFS-дерево и CI дают один и тот же хэш."""
    return hashlib.sha256(path.read_bytes().replace(b'\r', b'')).hexdigest()


def _ledger_path(relative: str) -> str:
    """Путь ledger в формате `db_manager.sh`: от корня репозитория."""
    return (PurePosixPath(MIGRATIONS_DIR) / relative).as_posix()


def _sql_files(relative: Sequence[str]) -> list[tuple[str, Path]]:
    """Сопоставить относительные пути миграций файлам на диске."""
    base = ROOT / Path(MIGRATIONS_DIR)
    return [(item, base / item) for item in relative]


async def _apply_untracked(conn: AsyncConnection[Any], path: Path) -> None:
    """Применить SQL без ledger (bootstrap повторяется на каждом setup)."""
    sql = path.read_text(encoding='utf-8')  # noqa: ASYNC240 - CLI читает файл один раз, event loop не обслуживает
    if not sql.strip():
        raise UpgradeSmokeError(f'пустой SQL-файл: {path}')
    async with conn.transaction():
        await conn.execute(cast('LiteralString', sql))  # SQL читается из доверенной миграции репозитория


async def _apply_tracked(conn: AsyncConnection[Any], relative: str, path: Path) -> None:
    """Применить миграцию одной транзакцией с записью ledger."""
    sql = path.read_text(encoding='utf-8')  # noqa: ASYNC240 - CLI читает файл один раз, event loop не обслуживает
    if not sql.strip():
        raise UpgradeSmokeError(f'пустой SQL-файл: {path}')
    async with conn.transaction():
        await conn.execute(cast('LiteralString', sql))  # SQL читается из доверенной миграции репозитория
        await conn.execute(
            'INSERT INTO app.schema_migrations (path, checksum) VALUES (%s, %s)',
            (_ledger_path(relative), _checksum(path)),
        )


async def _ensure_empty_database(conn: AsyncConnection[Any]) -> None:
    """Отказаться работать с БД, где ledger уже есть.

    Иначе smoke смешает свою историю с чужой, а частично применённые миграции
    выглядят как успешный апгрейд. Вызывающая сторона должна дать пустую БД.
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT to_regclass('app.schema_migrations') IS NOT NULL AS present")
        row = await cur.fetchone()
    if row is not None and row[0]:
        raise UpgradeSmokeError(
            'БД уже содержит app.schema_migrations: smoke требует пустую базу. '
            'Создайте одноразовую базу и передайте её DSN.'
        )


async def _bootstrap(conn: AsyncConnection[Any]) -> None:
    """Применить `db/bootstrap/*.sql` до первой миграции."""
    files = sorted((ROOT / 'db' / 'bootstrap').glob('*.sql'))
    if not files:
        raise UpgradeSmokeError('в db/bootstrap нет SQL-файлов')
    for path in files:
        await _apply_untracked(conn, path)
    print(f'[INFO] upgrade smoke: bootstrap={len(files)}', file=sys.stderr)


async def _seed_previous_release(conn: AsyncConnection[Any]) -> None:
    """Вставить минимальные строки, которые обязаны пережить новые миграции."""
    statements = (
        (
            'app.users',
            'INSERT INTO app.users (user_id, username, password_hash) VALUES (%s, %s, %s)',
            (_USER_ID, _USER_ID, 'smoke'),
        ),
        (
            'app.goals',
            'INSERT INTO app.goals (goal_id, user_id, conversation_id, agent_id, title, status) VALUES (%s, %s, %s, %s, %s, %s)',
            (_GOAL_ID, _USER_ID, _CONVERSATION_ID, 'default', 'upgrade smoke', 'completed'),
        ),
        (
            'app.conversations',
            'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title) VALUES (%s, %s, %s, %s, %s)',
            (_CONVERSATION_ID, _USER_ID, _CONVERSATION_ID, 'default', 'upgrade smoke'),
        ),
        (
            'app.runs',
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status) VALUES (%s, %s, %s, %s, %s, %s)',
            (_RUN_ID, _CONVERSATION_ID, _CONVERSATION_ID, _USER_ID, 'default', 'completed'),
        ),
    )
    async with conn.transaction():
        for _table, statement, params in statements:
            await conn.execute(statement, params)
    print(f'[INFO] upgrade smoke: seed={len(statements)} строк (users/goals/conversations/runs)', file=sys.stderr)


async def _verify_ledger(conn: AsyncConnection[Any], expected: Sequence[str]) -> None:
    """Сверить ledger с файлами: полнота, порядок и неизменные checksums."""
    async with conn.cursor() as cur:
        await cur.execute('SELECT path, checksum FROM app.schema_migrations')
        rows = await cur.fetchall()
    recorded = {str(row[0]): str(row[1]) for row in rows}
    expected_paths = {_ledger_path(item) for item in expected}
    missing = sorted(expected_paths - recorded.keys())
    extra = sorted(recorded.keys() - expected_paths)
    if missing or extra:
        raise UpgradeSmokeError(f'ledger расходится с файлами: missing={missing}, extra={extra}')
    changed = [path for path, checksum in recorded.items() if checksum != _checksum(_sql_path(path))]
    if changed:
        raise UpgradeSmokeError(f'применённые миграции изменены: {changed}')


def _sql_path(ledger_path: str) -> Path:
    """Вернуть файл по пути ledger (`db/migrations/...`)."""
    return ROOT / Path(ledger_path)


async def _verify_seed_data(conn: AsyncConnection[Any]) -> None:
    """Проверить, что новые миграции не потеряли и не исказили строки."""
    async with conn.cursor() as cur:
        await cur.execute('SELECT count(*) FROM app.users WHERE user_id = %s', (_USER_ID,))
        users = await cur.fetchone()
        await cur.execute('SELECT status FROM app.goals WHERE goal_id = %s', (_GOAL_ID,))
        goal = await cur.fetchone()
        await cur.execute(
            'SELECT count(*) FROM app.conversations WHERE conversation_id = %s',
            (_CONVERSATION_ID,),
        )
        conversations = await cur.fetchone()
        await cur.execute('SELECT status FROM app.runs WHERE run_id = %s', (_RUN_ID,))
        run = await cur.fetchone()
    if users is None or users[0] != 1:
        raise UpgradeSmokeError('строка пользователя не пережила апгрейд')
    if goal is None or goal[0] != 'completed':
        raise UpgradeSmokeError('цель не пережила апгрейд')
    if conversations is None or conversations[0] != 1:
        raise UpgradeSmokeError('разговор не пережил апгрейд')
    if run is None or run[0] != 'completed':
        raise UpgradeSmokeError('запуск не пережил апгрейд')


async def _verify_readyz_equivalent(dsn: str) -> None:
    """Проверить те же условия, что `/readyz`: ping, таблицы и версия схемы.

    Используется продуктовый `PersistenceHandle`, а не копия SQL: иначе smoke
    проверял бы не тот код, который отдаёт readiness.
    """
    config = PersistenceConfig(
        dsn=SecretStr(dsn),
        app_env=Environment.LOCAL,
        auto_setup=False,
        allow_in_memory_fallback=False,
    )
    async with create_postgres_persistence(config, run_setup=False) as runtime:
        handle = PersistenceHandle(
            backend=PersistenceBackend.POSTGRES,
            checkpointer=runtime.checkpointer,
            store=runtime.store,
            postgres_runtime=runtime,
        )
        if not await handle.ping():
            raise UpgradeSmokeError('ping PostgreSQL не прошёл после апгрейда')
        if not await handle.schema_ready():
            raise UpgradeSmokeError('обязательные таблицы отсутствуют после апгрейда')
        status = await handle.schema_version_status()
    if status.error is not None:
        raise UpgradeSmokeError(f'версия схемы сборки недоступна: {status.error}')
    if not status.matches:
        raise UpgradeSmokeError(f'версия схемы не совпала: expected={status.expected}, applied={status.applied}')
    print(f'[INFO] upgrade smoke: readyz-equivalent OK, schema_head={status.applied}', file=sys.stderr)


async def _upgrade_smoke(dsn: str, *, prepare_only: bool = False) -> None:
    """Выполнить сценарий N-1 → новая миграция на пустой БД.

    `prepare_only` останавливается после bootstrap, миграций N-1 и seed: БД
    остаётся в состоянии прошлого релиза для `pg_dump` и restore drill.
    """
    all_migrations = migration_files()
    if len(all_migrations) < _MIN_MIGRATIONS:
        raise UpgradeSmokeError('нужно минимум две миграции: апгрейд-путь проверяет переход с N-1')
    previous_release = all_migrations[:-1]
    pending = all_migrations[-1:]

    conn = await AsyncConnection.connect(dsn, autocommit=False)
    try:
        await _ensure_empty_database(conn)
        await _bootstrap(conn)
        await conn.execute(_LEDGER_DDL)
        await conn.commit()

        for relative, path in _sql_files(previous_release):
            await _apply_tracked(conn, relative, path)
        print(f'[INFO] upgrade smoke: применено миграций N-1={len(previous_release)}', file=sys.stderr)

        await _seed_previous_release(conn)
        if prepare_only:
            print(
                f'[INFO] upgrade smoke: подготовлена схема N-1 ({len(previous_release)} миграций) для dump',
                file=sys.stderr,
            )
            return

        for relative, path in _sql_files(pending):
            await _apply_tracked(conn, relative, path)
        print(f'[INFO] upgrade smoke: применено новых миграций={len(pending)}', file=sys.stderr)

        await _verify_ledger(conn, all_migrations)
        await _verify_seed_data(conn)
    finally:
        await conn.close()

    await _verify_readyz_equivalent(dsn)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: явный DSN, ненулевой код при любом расхождении."""
    parser = argparse.ArgumentParser(description='Smoke апгрейда схемы с N-1')
    parser.add_argument(
        '--prepare',
        action='store_true',
        help='остановиться после bootstrap, миграций N-1 и seed (для dump/restore drill)',
    )
    args = parser.parse_args(argv)
    raw = os.getenv(_DSN_ENV, '').strip()
    if not raw:
        print(f'[ERROR] upgrade smoke: задайте {_DSN_ENV} (fallback на DATABASE_URL запрещён)', file=sys.stderr)
        return 2
    dsn = _normalize_dsn(raw)
    try:
        run_compatible(_upgrade_smoke(dsn, prepare_only=args.prepare))
    except Exception as exc:  # noqa: BLE001 - CLI сообщает причину и код, а не трейс
        message = sanitize_error(exc, raw)
        message = sanitize_error(RuntimeError(message), dsn)
        print(f'[ERROR] upgrade smoke: {type(exc).__name__}: {message}', file=sys.stderr)
        return 1
    if args.prepare:
        print('upgrade smoke: схема N-1 подготовлена для dump')
    else:
        print('upgrade smoke завершён: ledger, данные и /readyz-эквивалент совпали')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
