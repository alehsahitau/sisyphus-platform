"""Общие примитивы quality-скриптов: исключения, находки и матрица слоёв."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from scripts._bootstrap import REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    'COMMON_EXCLUDED_DIRS',
    'EXCLUDED_PREFIXES',
    'LAYER_MATRIX',
    'LOG_METHODS',
    'LOG_OWNERS',
    'REPO_ROOT',
    'Finding',
    'is_excluded_project',
]

#: Базовые каталоги вне исходников; конкретный сканер добавляет свои границы.
COMMON_EXCLUDED_DIRS = frozenset({'.git', '.venv', '.web', '__pycache__', 'node_modules', 'logs'})

#: Методы stdlib/AppLogger с уровнем в имени: общий словарь линтеров.
LOG_METHODS: frozenset[str] = frozenset({'debug', 'info', 'warning', 'error', 'exception', 'critical', 'fatal'})

#: Владельцы логгера, чьи вызовы считаются записью в лог.
LOG_OWNERS: frozenset[str] = frozenset({'_log', 'log', 'logger', 'self._log', 'self.logger'})

#: `devtools/agent` — отдельный проект со своим gate; `devtools/audit` проверяется.
EXCLUDED_PREFIXES = ('devtools/agent/',)

#: Внутренние зависимости по префиксам; совпадает с контрактной матрицей слоёв.
LAYER_MATRIX: dict[str, tuple[str, ...]] = {
    'domain': ('src.domain',),
    'application': ('src.application', 'src.domain'),
    'agent_core': (
        'src.agent_core',
        'src.infrastructure.config',
        'src.infrastructure.http',
        'src.infrastructure.logging',
        'src.infrastructure.masking',
        'src.infrastructure.persistence.postgres_pool',
    ),
    'infrastructure': ('src.infrastructure', 'src.domain', 'src.application', 'src.agent_core'),
    'bootstrap': ('src.bootstrap', 'src.domain', 'src.application', 'src.agent_core', 'src.infrastructure'),
    'ui_reflex': (
        'src.ui_reflex',
        'src.application',
        'src.bootstrap',
        'src.infrastructure.config',
        'src.infrastructure.logging',
        'src.infrastructure.persistence.pg_notify',
        'src.infrastructure.runtime',
    ),
}


@dataclass(frozen=True, slots=True)
class Finding:
    """Одна находка проверки: файл, строка, правило, текст и признак ошибки."""

    path: Path
    line: int
    rule: str
    detail: str
    error: bool = False


def is_excluded_project(path: Path) -> bool:
    """Путь относится к отдельному проекту `devtools/agent` со своим gate."""
    try:
        relative = path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return False
    return relative.startswith(EXCLUDED_PREFIXES)
