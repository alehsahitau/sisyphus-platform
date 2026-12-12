"""Версия схемы БД, вычисленная из файлов миграций текущей сборки.

Readiness сравнивает последнюю запись `app.schema_migrations` с последним
файлом `db/migrations/<домен>/<файл>.sql`. Версия не хранится ручной
константой: ожидание вычисляется из тех же файлов, которые применяет release.
Поэтому отставший образ, неполный ledger или миграция, вставленная в середину,
видны как расхождение версий и ответ 503, а не как тихое изменение поведения.

Формат версии — относительный путь от `db/migrations`
(`<NNN_домен>/<NNN_файл>.sql`). Ledger `db_manager.sh` пишет путь от корня
репозитория (`db/migrations/...`), поэтому фактическое значение нормализуется
той же функцией, что и ожидаемое.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

__all__ = [
    'MIGRATIONS_DIR',
    'SchemaVersionError',
    'SchemaVersionStatus',
    'expected_schema_head',
    'migration_files',
    'normalize_ledger_path',
]

#: Каталог миграций относительно корня репозитория (в образе — `/app`).
MIGRATIONS_DIR: Final = PurePosixPath('db/migrations')

#: Префикс пути в ledger: `db_manager.sh` пишет путь от корня репозитория.
_LEDGER_PREFIX: Final = 'db/migrations/'

#: Глубина `parents`, отделяющая `src/agent_core/persistence/<файл>` от корня.
_REPOSITORY_ROOT_DEPTH: Final = 3


class SchemaVersionError(RuntimeError):
    """Каталог миграций недоступен или пуст: версию сборки определить нельзя."""


@dataclass(frozen=True, slots=True)
class SchemaVersionStatus:
    """Сравнение версии схемы БД со сборкой без исключения на границе readiness.

    Attributes:
        expected: Последняя миграция сборки; `None`, если файлы недоступны.
        applied: Последняя применённая миграция; `None`, если ledger пуст.
        error: Причина недоступности версии сборки (для лога), либо `None`.
    """

    expected: str | None
    applied: str | None
    error: str | None = None

    @property
    def matches(self) -> bool:
        """Вернуть `True`, только если обе версии известны и совпадают."""
        return self.error is None and self.expected is not None and self.applied == self.expected


def repository_root() -> Path:
    """Вернуть корень репозитория/образа, относительно которого лежит `db/`."""
    return Path(__file__).resolve().parents[_REPOSITORY_ROOT_DEPTH]


def migration_files(root: Path | None = None) -> tuple[str, ...]:
    """Вернуть файлы миграций в порядке применения.

    Args:
        root: Каталог миграций; по умолчанию `db/migrations` рядом с проектом.

    Returns:
        Относительные POSIX-пути вида `<NNN_домен>/<NNN_файл>.sql`, отсортированные.

    Raises:
        SchemaVersionError: Каталог отсутствует в сборке или не содержит миграций.
    """
    base = root if root is not None else repository_root() / Path(MIGRATIONS_DIR)
    if not base.is_dir():
        raise SchemaVersionError(
            f'каталог миграций не найден: {base}. Образ должен содержать db/migrations: '
            'readiness сравнивает версию схемы БД со сборкой.'
        )
    try:
        paths = sorted(base.glob('*/*.sql'), key=lambda path: path.relative_to(base).as_posix())
    except OSError as exc:
        raise SchemaVersionError(f'каталог миграций недоступен: {base}') from exc
    if not paths:
        raise SchemaVersionError(f'каталог миграций пуст: {base}')
    return tuple(path.relative_to(base).as_posix() for path in paths)


def expected_schema_head(root: Path | None = None) -> str:
    """Вернуть последнюю по порядку применения миграцию сборки.

    Args:
        root: Каталог миграций; по умолчанию `db/migrations` рядом с проектом.

    Returns:
        Относительный путь последней миграции.

    Raises:
        SchemaVersionError: Файлы миграций недоступны или пусты.
    """
    return migration_files(root)[-1]


def normalize_ledger_path(path: str) -> str:
    """Привести путь из ledger к формату ожидаемой версии.

    Args:
        path: Значение `app.schema_migrations.path` или путь на диске.

    Returns:
        Путь без префикса `db/migrations/` и с прямыми слэшами. Неизвестный
        формат возвращается нормализованным как есть: readiness честно покажет
        расхождение, а не выдаст чужой путь за совпадение.
    """
    normalized = path.strip().replace('\\', '/')
    while normalized.startswith('./'):
        normalized = normalized[2:]
    if normalized.startswith(_LEDGER_PREFIX):
        return normalized[len(_LEDGER_PREFIX) :]
    return normalized
