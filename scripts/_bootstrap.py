"""Корень репозитория и проверка маркера проекта для CLI-скриптов."""

from __future__ import annotations

from pathlib import Path

__all__ = ['REPO_ROOT']


def _find_repo_root() -> Path:
    """Вычислить корень от каталога `scripts` и убедиться, что это репозиторий."""
    root = Path(__file__).resolve().parents[1]
    if not (root / 'pyproject.toml').is_file():
        raise SystemExit(f'не найден корень репозитория: {root}')
    return root


REPO_ROOT = _find_repo_root()
