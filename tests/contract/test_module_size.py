"""Контракт размера модулей: новые god-файлы не появляются.

Порог не является архитектурным идеалом: он фиксирует текущий долг и не даёт
ему расти. Каждый файл из allowlist уже превышает лимит; при разбиении файл
удаляется из списка, а не заменяется новым большим модулем.
"""

from __future__ import annotations

from pathlib import Path

MAX_LINES = 1000

#: Текущий долг: файлы, которые будут разбиты отдельными срезами.
KNOWN_LARGE = frozenset(
    {
        'src/infrastructure/persistence/runs/run_repository_postgres.py',
        'src/ui_reflex/chat/components.py',
        'src/ui_reflex/chat/state.py',
        'src/ui_reflex/projection/chat.py',
        'src/ui_reflex/workspace/components/settings.py',
        'src/ui_reflex/workspace/components/shell.py',
        'src/ui_reflex/workspace/state.py',
    }
)


def test_no_new_module_exceeds_line_limit() -> None:
    """Модуль вне allowlist не должен превышать `MAX_LINES` строк."""
    violations: list[str] = []
    for path in Path('src').rglob('*.py'):
        if '__pycache__' in path.parts or path.as_posix() in KNOWN_LARGE:
            continue
        lines = path.read_text(encoding='utf-8').count('\n') + 1
        if lines > MAX_LINES:
            violations.append(f'{path.as_posix()}: {lines}')

    assert not violations, 'Разбей модуль или обнови allowlist отдельным срезом: ' + ', '.join(violations)
