"""Политика размера модулей `src/`: порог, долг с потолками и паттерны распила.

Каждый модуль `src/*.py` длиннее `MAX_LINES` — монолит: новый файл сверх
порога валит проверку, а уже существующий долг живёт в `MONOLITHS` с
паттерном распила и потолком строк. Потолок нельзя превышать; после распила
файла ниже порога запись удаляется, иначе проверка сообщает о закрытом долге.
Паттерны задают единый способ разбиения: фасад/редуктор сохраняет публичные
имена, секции и mixin-модули получают ответственность по контракту.

Запуск:
    uv run python scripts/quality/module_size.py --check
    uv run python scripts/quality/module_size.py --list
    uv run python scripts/quality/module_size.py --root <путь> --check

Код возврата 0 — нарушений нет; 1 — есть находки; 2 — неверный корень или
аргументы.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.quality._common import REPO_ROOT, Finding

MAX_LINES = 1000


@dataclass(frozen=True, slots=True)
class Pattern:
    """Способ распила монолита: название и инвариант результата."""

    title: str
    recipe: str


@dataclass(frozen=True, slots=True)
class MonolithPolicy:
    """Текущий долг: максимальный потолок строк и паттерн разбиения."""

    ceiling: int
    pattern: str


PATTERNS: dict[str, Pattern] = {
    'component-sections': Pattern(
        title='секции компонентов',
        recipe='Публичный фасад сохраняет имена; секции по блокам экрана принимают состояние/данные параметрами, общие примитивы выносятся в общий модуль.',
    ),
    'state-facade': Pattern(
        title='тонкий state-фасад',
        recipe='rx.State хранит поля и точки входа; загрузчики, сбросы и доступ к substates вынесены в helper-mixin, а общие поля и ContextVar живут в одном месте.',
    ),
    'projection-reducer': Pattern(
        title='редуктор + activity/format-секции',
        recipe='Публичный ChatView.apply остаётся в редукторе; трекинг действий и форматирование строк выносятся в отдельные модули без импорта Reflex.',
    ),
    'repository-slices': Pattern(
        title='репозиторий-фасад + mixin-разрезы',
        recipe='Класс-фасад наследует тематические mixin-модули (accept/read/queue/reconcile), SQL-константы живут у владельца, публичный импорт сохраняется.',
    ),
}

MONOLITHS: dict[str, MonolithPolicy] = {}

#: Совместимый с прежним контрактом набор путей текущего долга.
KNOWN_LARGE: frozenset[str] = frozenset(MONOLITHS)


def _line_count(path: Path) -> int:
    """Число строк файла без зависимости от завершающего перевода строки."""
    return len(path.read_text(encoding='utf-8').splitlines())


def scan(
    root: Path,
    *,
    known: Mapping[str, MonolithPolicy] | None = None,
    max_lines: int = MAX_LINES,
) -> list[Finding]:
    """Найти нарушения политики размера модулей под `root/src`."""
    policies = MONOLITHS if known is None else known
    findings: list[Finding] = []
    seen: set[str] = set()
    for raw_path in sorted((root / 'src').rglob('*.py')):
        if '__pycache__' in raw_path.parts:
            continue
        relative = raw_path.relative_to(root).as_posix()
        seen.add(relative)
        lines = _line_count(raw_path)
        policy = policies.get(relative)
        if policy is None:
            if lines > max_lines:
                findings.append(
                    Finding(
                        raw_path,
                        1,
                        'M1',
                        f'{lines} строк > {max_lines}: новый монолит; разбей файл или оформи долг отдельно',
                        True,
                    )
                )
            continue
        if lines <= max_lines:
            findings.append(
                Finding(
                    raw_path,
                    1,
                    'M2',
                    f'{lines} строк <= {max_lines}: долг закрыт, удали путь из MONOLITHS',
                    True,
                )
            )
            continue
        if lines > policy.ceiling:
            findings.append(
                Finding(
                    raw_path,
                    1,
                    'M1',
                    f'{lines} строк > потолка {policy.ceiling}: не расти; распили по паттерну {policy.pattern}',
                    True,
                )
            )
    for relative, policy in sorted(policies.items()):
        if relative not in seen:
            findings.append(
                Finding(
                    root / relative,
                    1,
                    'M3',
                    f'путь из MONOLITHS не найден (паттерн {policy.pattern})',
                    True,
                )
            )
        if policy.pattern not in PATTERNS:
            findings.append(
                Finding(
                    root / relative,
                    1,
                    'M4',
                    f'неизвестный паттерн распила: {policy.pattern}',
                    True,
                )
            )
    return findings


def _configure_streams() -> None:
    """Включить UTF-8 для вывода кириллицы в Windows-консоли."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            reconfigure(encoding='utf-8', errors='replace')


def _print_debt() -> None:
    """Напечатать паттерны распила и текущий долг с потолками."""
    for name, pattern in sorted(PATTERNS.items()):
        print(f'pattern={name} ({pattern.title}): {pattern.recipe}')
    if not MONOLITHS:
        print('текущий долг >1000 строк: нет')
        return
    for relative, policy in sorted(MONOLITHS.items()):
        pattern = PATTERNS[policy.pattern]
        print(f'{relative}: ceiling={policy.ceiling} pattern={policy.pattern} ({pattern.title})')
        print(f'  {pattern.recipe}')


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить проверку или показать список долга; вернуть код выхода."""
    _configure_streams()
    parser = argparse.ArgumentParser(description='Политика размера модулей src/')
    parser.add_argument('--check', action='store_true', help='проверить дерево (режим по умолчанию)')
    parser.add_argument('--list', action='store_true', help='показать MONOLITHS и паттерны распила')
    parser.add_argument('--root', type=Path, default=REPO_ROOT, help='корень репозитория (по умолчанию REPO_ROOT)')
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.list:
        _print_debt()
        return 0
    root = args.root.resolve()
    if not (root / 'src').is_dir():
        print(f'error корень без src/: {root}', file=sys.stderr)
        return 2
    findings = scan(root)
    for item in sorted(findings, key=lambda finding: (str(finding.path), finding.rule)):
        try:
            shown = item.path.relative_to(root).as_posix()
        except ValueError:
            shown = str(item.path)
        print(f'ERROR {shown}:{item.line} [{item.rule}] {item.detail}')
    errors = sum(1 for item in findings if item.error)
    print(f'\nнаходок: {len(findings)}, ошибок: {errors}', file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
