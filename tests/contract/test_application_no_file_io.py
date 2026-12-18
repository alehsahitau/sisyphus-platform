"""Контракт: application-слой не читает файловую систему напрямую."""

from __future__ import annotations

import ast
from pathlib import Path

#: Методы `Path`/файловых объектов, которые означают доступ к диску.
_FILE_IO_METHODS: frozenset[str] = frozenset(
    {
        'read_text',
        'read_bytes',
        'write_text',
        'write_bytes',
        'open',
        'rglob',
        'glob',
        'iterdir',
        'stat',
        'lstat',
    }
)

#: Модули разбора файлов, которые не должны импортироваться в ядро напрямую.
_FILE_IO_MODULES: frozenset[str] = frozenset({'tomllib'})

#: Явные исключения с причиной: миграция на порт вне этого среза.
_FILE_IO_ALLOWLIST: dict[str, str] = {
    'src/application/i18n.py': (
        'каталог подписей поставки читается лениво до установки серверного каталога; перенос на порт — отдельный срез'
    ),
}


def _import_offense(node: ast.Import | ast.ImportFrom) -> str | None:
    """Вернуть нарушение для импорта файлового модуля."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.split('.')[0] in _FILE_IO_MODULES:
                return f'import {alias.name} (строка {node.lineno})'
    elif node.module and node.module.split('.')[0] in _FILE_IO_MODULES:
        return f'from {node.module} import ... (строка {node.lineno})'
    return None


def _call_offense(node: ast.Call) -> str | None:
    """Вернуть нарушение для вызова файлового I/O."""
    func = node.func
    if isinstance(func, ast.Name) and func.id == 'open':
        return f'open(...) (строка {node.lineno})'
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in _FILE_IO_METHODS:
        return f'.{func.attr}(...) (строка {node.lineno})'
    if isinstance(func.value, ast.Name) and func.value.id in _FILE_IO_MODULES:
        return f'{func.value.id}.{func.attr}(...) (строка {node.lineno})'
    return None


def _file_io_offenses(source: str) -> list[str]:
    """Найти импорт/вызовы файлового I/O в исходнике модуля."""
    offenses: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            offense = _import_offense(node)
        elif isinstance(node, ast.Call):
            offense = _call_offense(node)
        else:
            continue
        if offense is not None:
            offenses.append(offense)
    return offenses


def test_application_has_no_direct_file_io_outside_allowlist() -> None:
    """Файловый I/O живёт в infrastructure-адаптерах, а не в `src/application`."""
    offenders: list[str] = []
    for py_file in Path('src/application').rglob('*.py'):
        if '__pycache__' in py_file.parts:
            continue
        path = py_file.as_posix()
        if path in _FILE_IO_ALLOWLIST:
            continue
        for offense in _file_io_offenses(py_file.read_text(encoding='utf-8')):
            offenders.append(f'{path}: {offense}')

    assert not offenders, f'application читает файлы напрямую: {sorted(offenders)}'


def test_file_io_detector_catches_path_and_toml_access() -> None:
    """Детектор ловит `read_text`/`open`/`rglob`/`stat` и `tomllib`, а не только пустой проход."""
    source = """
import tomllib
from pathlib import Path


def load(root: Path) -> str:
    tomllib.loads('')
    for path in root.rglob('*.md'):
        path.stat()
        with path.open('r', encoding='utf-8') as handle:
            return path.read_text() + handle.read()
    return ''
"""

    assert _file_io_offenses(source) == [
        'import tomllib (строка 2)',
        'tomllib.loads(...) (строка 7)',
        '.rglob(...) (строка 8)',
        '.stat(...) (строка 9)',
        '.open(...) (строка 10)',
        '.read_text(...) (строка 11)',
    ]


def test_allowlist_points_to_existing_application_modules() -> None:
    """Исключения не устаревают: файл существует и сам попадает под сканер."""
    for path in _FILE_IO_ALLOWLIST:
        assert Path(path).is_file(), f'allowlist ссылается на отсутствующий файл: {path}'
