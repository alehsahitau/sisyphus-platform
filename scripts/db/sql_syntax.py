"""Офлайн-проверка синтаксиса SQL-файлов `db/` через `sqlglot`.

Парсер работает без PostgreSQL: читает bootstrap, migrations и maintenance
в глобальном порядке runner и разбирает каждый файл в диалекте PostgreSQL.
PL/pgSQL-блоки (`DO`, `CREATE FUNCTION`), `ALTER ... STORAGE/COMPRESSION` и
другие конструкции, которые sqlglot не разбирает полностью, он помечает как
`Command`; для них проверяется только целостность токенизации/разделения
операторов. Ошибка парсинга обычного DDL/DML возвращает ненулевой код выхода
и печатает файл и сообщение парсера.

Запуск:
    uv run python scripts/db/sql_syntax.py [пути ...]
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import ErrorLevel

if TYPE_CHECKING:
    from collections.abc import Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: sqlglot 30.41 не принимает `COMMENT ON CONSTRAINT ... ON ... IS`: заменяем на
#: `COMMENT ON TABLE ... IS` с тем же литералом; реальный SQL не исполняется.
_COMMENT_CONSTRAINT = re.compile(
    r'(?im)^[ \t]*COMMENT[ \t]+ON[ \t]+CONSTRAINT[ \t]+[A-Za-z_][A-Za-z0-9_]*[ \t]+ON[ \t]+'
    r"([A-Za-z_][A-Za-z0-9_.]*)\s+IS\s+('(?:[^']|'')*')\s*;"
)


def normalize_for_parser(text: str) -> str:
    """Подготовить SQL к разбору sqlglot, не меняя смысл проверяемых объектов."""
    return _COMMENT_CONSTRAINT.sub(lambda match: f'COMMENT ON TABLE {match.group(1)} IS {match.group(2)};', text)


def managed_sql_files(root: Path | None = None) -> list[Path]:
    """Вернуть SQL-файлы `db/` в порядке применения runner."""
    base = root or _REPO_ROOT
    db_root = base / 'db'
    return [
        *sorted(db_root.glob('bootstrap/*.sql')),
        *sorted(db_root.glob('migrations/*/*.sql')),
        *sorted(db_root.glob('maintenance/*.sql')),
    ]


def validate_sql_text(text: str, *, source: str = '<sql>') -> None:
    """Проверить синтаксис SQL-текста; поднять `ValueError` с позицией ошибки.

    Raises:
        ValueError: Если парсер PostgreSQL сообщил о синтаксической ошибке.
    """
    logger = logging.getLogger('sqlglot')
    previous_level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        sqlglot.parse(
            normalize_for_parser(text),
            read='postgres',
            error_level=ErrorLevel.RAISE,
        )
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f'{source}: {exc}') from exc
    finally:
        logger.setLevel(previous_level)


def validate_paths(paths: Sequence[Path]) -> int:
    """Проверить переданные файлы; вернуть число файлов или поднять `ValueError`."""
    for path in paths:
        if not path.is_file():
            raise ValueError(f'{path}: файл не найден')
        if not path.read_text(encoding='utf-8').strip():
            raise ValueError(f'{path}: пустой SQL-файл')
        validate_sql_text(path.read_text(encoding='utf-8'), source=str(path))
    return len(paths)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: проверить указанные файлы либо весь управляемый `db/`."""
    parser = argparse.ArgumentParser(description='Офлайн-проверка синтаксиса SQL-файлов db/ (sqlglot, PostgreSQL).')
    parser.add_argument('paths', nargs='*', type=Path, help='SQL-файлы; по умолчанию весь управляемый db/.')
    args = parser.parse_args(list(argv) if argv is not None else None)
    paths = list(args.paths) or managed_sql_files()
    if not paths:
        print('[ERROR] не найдено ни одного SQL-файла', file=sys.stderr)
        return 1
    try:
        count = validate_paths(paths)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1
    print(f'SQL syntax OK: {count} file(s), sqlglot {sqlglot.__version__}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
