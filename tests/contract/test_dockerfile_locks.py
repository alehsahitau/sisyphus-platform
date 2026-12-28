"""Контракт Docker-сборки UI: `reflex compile` видит закреплённый `reflex.lock`.

Без `reflex.lock/package.json` и `bun.lock` образ собирает фронтенд из шаблона
Reflex и обходит `overrides` (например `katex` и `ws`), поэтому копия lock-файлов
обязана стоять в стадии `ui` до компиляции, а локальный `node_modules` не должен
попадать в контекст сборки.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = _ROOT / 'Dockerfile'
_DOCKERIGNORE = _ROOT / '.dockerignore'
_REFLEX_LOCK = _ROOT / 'reflex.lock'


def _stage_lines(dockerfile: str, stage: str) -> list[str]:
    """Вернуть строки стадии Dockerfile (без перехода в следующие стадии)."""
    lines = dockerfile.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        match = re.match(r'\s*FROM\s+\S+\s+AS\s+(\w+)\s*$', line, re.IGNORECASE)
        if not match:
            continue
        if start is not None:
            return lines[start:index]
        if match.group(1).lower() == stage:
            start = index
    return lines[start:] if start is not None else []


def _ignore_patterns() -> set[str]:
    return {
        line.strip()
        for line in _DOCKERIGNORE.read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    }


def test_reflex_lock_files_are_tracked_in_repository() -> None:
    """Канонические lock-файлы фронтенда лежат в `reflex.lock/`."""
    assert (_REFLEX_LOCK / 'package.json').is_file()
    assert (_REFLEX_LOCK / 'bun.lock').is_file()


def test_ui_stage_copies_reflex_lock_before_reflex_compile() -> None:
    """Стадия `ui` копирует `reflex.lock` до `reflex compile`."""
    stage = _stage_lines(_DOCKERFILE.read_text(encoding='utf-8'), 'ui')
    assert stage, 'В Dockerfile нет стадии `ui`'

    copy_index = next(
        (index for index, line in enumerate(stage) if re.search(r'\bCOPY\b.*\breflex\.lock\b', line)),
        None,
    )
    compile_index = next(
        (index for index, line in enumerate(stage) if re.search(r'\bRUN\b.*\breflex compile\b', line)),
        None,
    )
    assert copy_index is not None, 'В стадии `ui` нет COPY reflex.lock'
    assert compile_index is not None, 'В стадии `ui` нет RUN reflex compile'
    assert copy_index < compile_index, 'COPY reflex.lock должен идти до reflex compile'


def test_dockerignore_excludes_local_node_modules_but_not_reflex_lock() -> None:
    """Контекст сборки не тащит `reflex.lock/node_modules` и не теряет lock-файлы."""
    patterns = _ignore_patterns()
    assert 'reflex.lock/node_modules' in patterns or '**/node_modules' in patterns
    assert 'reflex.lock' not in patterns
    assert 'reflex.lock/' not in patterns
