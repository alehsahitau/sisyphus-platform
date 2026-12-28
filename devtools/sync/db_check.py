"""Сверка SQL-ссылок источника с каталогом и схемой платформы.

Ловит ссылки на таблицы, индексы, maintenance-функции и retention-зоны,
которых нет в платформе; такие места нужно исключить или адаптировать до
переноса, а не выяснять это вручную на ревью.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from devtools.sync.errors import GitError, SyncConfigError
from devtools.sync.gitutil import git_output, object_exists, rev_parse
from devtools.sync.models import Finding

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

__all__ = [
    'DbCheckReport',
    'GitTextSource',
    'PlatformSchema',
    'TextSource',
    'check_source',
    'check_sources',
    'collect_platform_schema',
    'resolve_git_source',
    'scan_platform',
]

_APP_REF = re.compile(r'\bapp\.([a-z_][a-z0-9_]*)', re.IGNORECASE)
_CREATE_TABLE = re.compile(r'\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?([a-z_][\w.]*)', re.IGNORECASE)
_CREATE_INDEX = re.compile(
    r'\bcreate\s+(?:unique\s+)?index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?([a-z_][\w.]*)',
    re.IGNORECASE,
)
_DROP_INDEX = re.compile(r'\bdrop\s+index\s+(?:concurrently\s+)?(?:if\s+exists\s+)?([a-z_][\w.]*)', re.IGNORECASE)
_CREATE_FUNCTION = re.compile(r'\bcreate\s+(?:or\s+replace\s+)?function\s+([a-z_][\w.]*)', re.IGNORECASE)
_CREATE_VIEW = re.compile(
    r'\bcreate\s+(?:or\s+replace\s+)?(?:materialized\s+)?view\s+(?:if\s+not\s+exists\s+)?([a-z_][\w.]*)',
    re.IGNORECASE,
)
_DROP_VIEW = re.compile(r'\bdrop\s+view\s+(?:if\s+exists\s+)?([a-z_][\w.]*)', re.IGNORECASE)
_MAINT_REF = re.compile(r'\bmaintenance\.([a-z_][a-z0-9_]*)', re.IGNORECASE)
_ZONE_REF = re.compile(r"'([a-z][a-z0-9_]*)'::text\b", re.IGNORECASE)


class TextSource(Protocol):
    """Источник SQL-файлов (каталог снимка или git ref)."""

    label: str

    def paths(self) -> tuple[str, ...]:
        """Относительные POSIX-пути файлов БД."""
        ...

    def read(self, path: str) -> str:
        """Прочитать файл как UTF-8 текст."""
        ...


class DirTextSource:
    """SQL-источник из каталога снимка."""

    def __init__(self, root: Path, *, label: str = 'snapshot') -> None:
        """Привязать к корню снимка."""
        self.root = root.resolve()
        self.label = label

    def paths(self) -> tuple[str, ...]:
        """Файлы `db/**/*.sql` и `scripts/db/db_manager.sh` в снимке."""
        found: list[str] = []
        db_root = self.root / 'db'
        if db_root.is_dir():
            found.extend(path.relative_to(self.root).as_posix() for path in db_root.rglob('*.sql'))
        manager = self.root / 'scripts' / 'db' / 'db_manager.sh'
        if manager.is_file():
            found.append('scripts/db/db_manager.sh')
        return tuple(sorted(found))

    def read(self, path: str) -> str:
        """Прочитать файл снимка."""
        return (self.root / path).read_text(encoding='utf-8', errors='replace')


class GitTextSource:
    """SQL-источник из git-коммита без изменения рабочего дерева."""

    def __init__(self, repo: Path, ref: str) -> None:
        """Привязать к репозиторию и ref."""
        self.repo = repo.resolve()
        self.ref = ref
        self.label = f'{repo.name}@{rev_parse(repo, ref)[:12]}'

    def paths(self) -> tuple[str, ...]:
        """Пути БД в дереве ref."""
        raw = git_output(self.repo, ['ls-tree', '-r', '--name-only', '-z', self.ref])
        return tuple(
            path
            for path in sorted(raw.split('\0'))
            if path and ((path.startswith('db/') and path.endswith('.sql')) or path == 'scripts/db/db_manager.sh')
        )

    def read(self, path: str) -> str:
        """Прочитать blob из ref."""
        return git_output(self.repo, ['show', f'{self.ref}:{path}'])


@dataclass(frozen=True, slots=True)
class PlatformSchema:
    """Известные платформе таблицы, индексы, функции и retention-зоны."""

    tables: frozenset[str]
    views: frozenset[str]
    indexes: frozenset[str]
    functions: frozenset[str]
    zones: frozenset[str]
    files_scanned: int


@dataclass(frozen=True, slots=True)
class DbCheckReport:
    """Результат db-check по источникам."""

    source_labels: tuple[str, ...]
    findings: tuple[Finding, ...]
    platform_only_zones: tuple[str, ...]
    stats: dict[str, int]

    @property
    def errors(self) -> tuple[Finding, ...]:
        """Только блокирующие находки."""
        return tuple(item for item in self.findings if item.is_error)

    def as_dict(self) -> dict[str, object]:
        """JSON-представление отчёта."""
        return {
            'source_labels': list(self.source_labels),
            'findings': [item.as_dict() for item in self.findings],
            'platform_only_zones': list(self.platform_only_zones),
            'stats': dict(self.stats),
        }


def _norm(name: str) -> str:
    return name.strip().strip('"\'').lower()


def _index_name(name: str) -> str:
    return _norm(name).rsplit('.', 1)[-1]


def _line_of(text: str, offset: int) -> int:
    return text.count('\n', 0, offset) + 1


def _read_platform_db_files(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    db_root = root / 'db'
    if db_root.is_dir():
        for path in sorted(db_root.rglob('*.sql')):
            files[path.relative_to(root).as_posix()] = path.read_text(encoding='utf-8', errors='replace')
    manager = root / 'scripts' / 'db' / 'db_manager.sh'
    if manager.is_file():
        files['scripts/db/db_manager.sh'] = manager.read_text(encoding='utf-8', errors='replace')
    return files


def zone_names(text: str) -> frozenset[str]:
    """Извлечь имена retention-зон из SQL-файла `060_retention_lag.sql`."""
    return frozenset(match.group(1).lower() for match in _ZONE_REF.finditer(text))


def collect_platform_schema(root: Path) -> PlatformSchema:  # noqa: C901, PLR0912 - линейный разбор каталога и SQL
    """Собрать известные сущности платформы из каталога и SQL/скриптов."""
    catalog_path = root / 'db' / 'catalog.toml'
    tables: set[str] = set()
    if catalog_path.is_file():
        try:
            catalog = tomllib.loads(catalog_path.read_text(encoding='utf-8'))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise SyncConfigError(f'Не удалось прочитать {catalog_path}: {type(exc).__name__}') from exc
        raw_tables = catalog.get('tables')
        if isinstance(raw_tables, list):
            for item in raw_tables:
                if isinstance(item, dict) and isinstance(item.get('name'), str):
                    tables.add(_norm(item['name']))
    files = _read_platform_db_files(root)
    views: set[str] = set()
    indexes: set[str] = set()
    functions: set[str] = set()
    zones: set[str] = set()
    for name, text in files.items():
        for match in _CREATE_TABLE.finditer(text):
            tables.add(_norm(match.group(1)))
        for match in _CREATE_VIEW.finditer(text):
            views.add(_norm(match.group(1)))
        for match in _DROP_VIEW.finditer(text):
            views.add(_norm(match.group(1)))
        for match in _CREATE_INDEX.finditer(text):
            indexes.add(_index_name(match.group(1)))
        for match in _DROP_INDEX.finditer(text):
            indexes.add(_index_name(match.group(1)))
        for match in _CREATE_FUNCTION.finditer(text):
            functions.add(_norm(match.group(1)))
        if name.endswith('060_retention_lag.sql'):
            zones.update(zone_names(text))
    return PlatformSchema(
        tables=frozenset(tables),
        views=frozenset(views),
        indexes=frozenset(indexes),
        functions=frozenset(functions),
        zones=frozenset(zones),
        files_scanned=len(files),
    )


def scan_platform(root: Path) -> PlatformSchema:
    """Публичная обёртка сбора схемы платформы."""
    return collect_platform_schema(root)


def _scan_source_file(  # noqa: C901 - набор независимых SQL-правил
    path: str, text: str, schema: PlatformSchema, *, label_ref: str
) -> list[Finding]:
    findings: list[Finding] = []
    prefix = f'{label_ref}: ' if label_ref else ''
    for match in _APP_REF.finditer(text):
        name = match.group(1).lower()
        table = f'app.{name}'
        known = table in schema.tables or table in schema.views or table in schema.functions or name in schema.indexes
        if not known:
            findings.append(
                Finding(
                    rule='source-only-table',
                    path=path,
                    line=_line_of(text, match.start()),
                    message=f'{prefix}ссылка на отсутствующую таблицу {table}',
                )
            )
    for regex in (_CREATE_INDEX, _DROP_INDEX):
        for match in regex.finditer(text):
            index_name = _index_name(match.group(1))
            if index_name and index_name not in schema.indexes:
                findings.append(
                    Finding(
                        rule='source-only-index',
                        path=path,
                        line=_line_of(text, match.start()),
                        message=f'{prefix}ссылка на отсутствующий индекс {index_name}',
                    )
                )
    for match in _MAINT_REF.finditer(text):
        function = f'maintenance.{match.group(1).lower()}'
        if function not in schema.functions:
            findings.append(
                Finding(
                    rule='source-only-function',
                    path=path,
                    line=_line_of(text, match.start()),
                    message=f'{prefix}ссылка на отсутствующую функцию {function}',
                )
            )
    if path.endswith('060_retention_lag.sql'):
        for match in _ZONE_REF.finditer(text):
            zone = match.group(1).lower()
            if zone not in schema.zones:
                findings.append(
                    Finding(
                        rule='source-only-retention-zone',
                        path=path,
                        line=_line_of(text, match.start()),
                        message=f'{prefix}retention-зона {zone} отсутствует в платформе',
                    )
                )
    return findings


def check_source(
    source: TextSource,
    schema: PlatformSchema,
    *,
    is_excluded: Callable[[str], object] | None = None,
) -> list[Finding]:
    """Проверить один источник SQL на отсутствующие сущности платформы."""
    findings: list[Finding] = []
    label_ref = '' if source.label == 'snapshot' else source.label
    for path in source.paths():
        if is_excluded is not None and is_excluded(path) is not None:
            continue
        try:
            text = source.read(path)
        except OSError, GitError:
            continue
        findings.extend(_scan_source_file(path, text, schema, label_ref=label_ref))
    return findings


def _dedup(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    seen: set[tuple[str, str, int | None, str]] = set()
    result: list[Finding] = []
    for item in findings:
        key = (item.rule, item.path, item.line, item.message)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return tuple(result)


def check_sources(
    *,
    platform_root: Path,
    sources: Sequence[TextSource],
    is_excluded: Callable[[str], object] | None = None,
) -> DbCheckReport:
    """Собрать отчёт db-check по одному или нескольким источникам.

    `is_excluded` отсекает пути, исключённые из синка (`sync_rules.toml`):
    иначе `db-check --check` по сырому source-ref краснеет на продуктовых
    таблицах, которых в платформе нет по плану.
    """
    schema = collect_platform_schema(platform_root)
    all_findings: list[Finding] = []
    source_zones: set[str] = set()
    excluded_files = 0
    for source in sources:
        all_findings.extend(check_source(source, schema, is_excluded=is_excluded))
        for path in source.paths():
            if is_excluded is not None and is_excluded(path) is not None:
                excluded_files += 1
                continue
            if not path.endswith('060_retention_lag.sql'):
                continue
            try:
                source_zones.update(zone_names(source.read(path)))
            except OSError, GitError:
                continue
    return DbCheckReport(
        source_labels=tuple(source.label for source in sources),
        findings=_dedup(all_findings),
        platform_only_zones=tuple(sorted(schema.zones - source_zones)),
        stats={
            'platform_tables': len(schema.tables),
            'platform_views': len(schema.views),
            'platform_indexes': len(schema.indexes),
            'platform_functions': len(schema.functions),
            'platform_zones': len(schema.zones),
            'platform_files': schema.files_scanned,
            'excluded_files': excluded_files,
            'findings': len(all_findings),
        },
    )


def resolve_git_source(repo: Path, ref: str) -> GitTextSource:
    """Проверить объект ref в репозитории и вернуть GitTextSource."""
    if not object_exists(repo, ref):
        raise SyncConfigError(f'В источнике {repo} нет объекта {ref}; обновите локальные refs или передайте снимок')
    return GitTextSource(repo, ref)
