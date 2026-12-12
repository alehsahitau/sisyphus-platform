"""Установка git-хука `pre-commit` с быстрым quality gate.

Хук — тонкая обёртка над `scripts/quality/pre_commit.sh`: проверки живут в одном месте,
а хук не дублирует команды. Поддерживаются worktree (`git rev-parse --git-path`).

Использование:
    uv run python scripts/quality/install_hooks.py           # установить
    uv run python scripts/quality/install_hooks.py --check   # проверить, установлен ли
"""

from __future__ import annotations

import argparse
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

_MARKER = '# sisyphus-quality-gate'
_HOOK = f"""#!/bin/sh
{_MARKER}
# Быстрый gate: ruff, format, mypy, semantic noise, observability lint, contract tests.
# Полный гейт — `make check`; обход — `git commit --no-verify`.
exec sh "$(git rev-parse --show-toplevel)/scripts/quality/pre_commit.sh" --staged --quiet
"""


def _hook_path() -> Path:
    """Путь к хуку с учётом worktree."""
    completed = subprocess.run(
        ['git', 'rev-parse', '--git-path', 'hooks/pre-commit'],  # noqa: S607 - git из PATH
        capture_output=True,
        text=True,
        check=True,
    )
    path = Path(completed.stdout.strip())
    return path if path.is_absolute() else Path.cwd() / path


def _is_ours(path: Path) -> bool:
    """Хук установлен этим скриптом."""
    return path.exists() and _MARKER in path.read_text(encoding='utf-8', errors='replace')


def install(*, force: bool) -> int:
    """Записать хук, не затирая чужой без явного разрешения."""
    path = _hook_path()
    if path.exists() and not _is_ours(path) and not force:
        print(f'[ERROR] {path} уже существует и не наш: используйте --force для замены.', file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    # Windows-интерпретатор иначе запишет CRLF, и shebang перестанет работать.
    path.write_text(_HOOK, encoding='utf-8', newline='\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f'Установлен хук: {path}')
    print('Проверить вручную: sh scripts/quality/pre_commit.sh')
    return 0


def check() -> int:
    """Сообщить, установлен ли хук."""
    path = _hook_path()
    if _is_ours(path):
        print(f'OK: {path}')
        return 0
    print(f'Хук не установлен: {path}')
    return 1


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(description='Установка git-хука quality gate.')
    parser.add_argument('--force', action='store_true', help='заменить чужой хук')
    parser.add_argument('--check', action='store_true', help='только проверить установку')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа."""
    args = _parse_args(argv)
    return check() if args.check else install(force=args.force)


if __name__ == '__main__':
    sys.exit(main())
