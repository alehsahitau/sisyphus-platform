"""Guard `next`: один фильтр относительного пути на application и UI.

Тесты фиксируют отказ от абсолютных адресов и отсутствие второй копии в
UI-маршрутах: ослабление одной копии открывает redirect на чужой домен.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.application.identity.password_reset import MAX_NEXT_LENGTH, safe_next_path

_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    'value',
    ['/today', '/chat/c1?tab=1', '/review/p-1', '/chat?q=%2Ffoo%20bar'],
)
def test_relative_path_is_kept(value: str) -> None:
    """Путь от корня своего origin остаётся как есть."""
    assert safe_next_path(value) == value


@pytest.mark.parametrize(
    'value',
    [
        '',
        '   ',
        'https://evil.example',
        '//evil.example',
        '/\\\\evil.example',
        'today',
        '/' + 'a' * MAX_NEXT_LENGTH,
        '/\\t/evil.example',
        '/\\n/evil.example',
        '/%09/evil.example',
        '/%0a/evil.example',
        '/%0d/evil.example',
        '/%5c/evil.example',
        '/%5C%5Cevil.example',
        '/%2f%2fevil.example',
        'javascript:alert(1)',
        '/today\\x00',
    ],
)
def test_foreign_or_oversized_target_is_dropped(value: str) -> None:
    """Абсолютный URL, схемы, control-символы и перебор длины отбрасываются."""
    assert safe_next_path(value) == ''


def test_ui_does_not_keep_its_own_copy_of_the_guard() -> None:
    """UI импортирует guard, а не повторяет его третьей копией."""
    offenders: list[str] = []
    for relative in (('ui_reflex', 'auth', 'routes.py'), ('ui_reflex', 'auth', 'state.py')):
        path = _ROOT / 'src' / Path(*relative)
        source = path.read_text(encoding='utf-8')
        if 'def _safe_next' in source or '_MAX_NEXT_LENGTH' in source:
            offenders.append(str(path.relative_to(_ROOT)))

    assert offenders == [], offenders
