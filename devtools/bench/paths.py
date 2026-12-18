"""Пути локального benchmark-хранилища и атомарная запись файлов."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ['BenchPaths', 'atomic_write_json', 'atomic_write_text', 'repo_root']

DEFAULT_HOME_NAME = '.bench'


def repo_root() -> Path:
    """Корень репозитория Sisyphus по расположению пакета `devtools/bench`."""
    return Path(__file__).resolve().parents[2]


def _absolute(path: Path) -> Path:
    """Сделать путь абсолютным без требования существования."""
    return path if path.is_absolute() else Path.cwd() / path


@dataclass(frozen=True, slots=True)
class BenchPaths:
    """Корни локального хранилища бенчмарков.

    Attributes:
        home: Каталог `.bench` (или явный `--home`); всё лежит внутри него.
    """

    home: Path

    @classmethod
    def resolve(cls, home: str | Path | None = None) -> BenchPaths:
        """Разрешить home: явный путь относительно cwd либо `.bench` в корне репо."""
        if home is None:
            return cls(_absolute(repo_root() / DEFAULT_HOME_NAME).resolve())
        return cls(_absolute(Path(home).expanduser()).resolve())

    @property
    def datasets(self) -> Path:
        """Каталог скачанных наборов и манифестов."""
        return self.home / 'datasets'

    @property
    def runs(self) -> Path:
        """Каталог импортированных/записанных прогонов."""
        return self.home / 'runs'

    @property
    def reports(self) -> Path:
        """Каталог отчётов, статистики и статического dev-UI."""
        return self.home / 'reports'

    @property
    def catalog_path(self) -> Path:
        """Агрегированный каталог наборов."""
        return self.datasets / 'catalog.json'

    def dataset_dir(self, benchmark_id: str) -> Path:
        """Каталог конкретного набора."""
        return self.datasets / benchmark_id

    def dataset_manifest(self, benchmark_id: str) -> Path:
        """Манифест конкретного набора."""
        return self.dataset_dir(benchmark_id) / 'manifest.json'

    def dataset_payload(self, benchmark_id: str) -> Path:
        """Каталог сырых скачанных файлов набора."""
        return self.dataset_dir(benchmark_id) / 'payload'

    def run_dir(self, run_id: str) -> Path:
        """Каталог конкретного прогона."""
        return self.runs / run_id

    def ensure(self) -> None:
        """Создать корневые каталоги хранилища."""
        for path in (self.home, self.datasets, self.runs, self.reports):
            path.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, content: str) -> None:
    """Атомарно записать UTF-8-текст в тот же каталог."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(content)
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    """Атомарно записать JSON с отступами и UTF-8."""
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\n')


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    """Атомарно записать JSONL."""
    lines = [json.dumps(row, ensure_ascii=False, sort_keys=True) for row in rows]
    atomic_write_text(path, '\n'.join(lines) + ('\n' if lines else ''))
