"""Дисциплина акцента: сырые ghost/soft-кнопки и бейджи не красят UI кораллом.

Правило закрывает класс дефектов, когда `rx.button(variant='ghost'|'soft')` или
`rx.badge(...)` без явной нейтральной схемы/токенов наследуют глобальный
акцент Radix. Обёртки дизайн-системы (`icon_button`, `link_button`,
`status_badge`) и элементы с явными `color`/`background`/`style` допустимы.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex'
_UI_TAGS = frozenset({'button', 'badge'})
_TOKEN_PROPS = frozenset({'color', 'background', 'style'})
_RESET_VARIANTS = frozenset({'ghost', 'soft'})


def _constant(node: ast.expr | None) -> object:
    return node.value if isinstance(node, ast.Constant) else None


def _violations() -> list[str]:
    found: list[str] = []
    for path in sorted(_ROOT.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not isinstance(node.func.value, ast.Name) or node.func.value.id != 'rx':
                continue
            tag = node.func.attr
            if tag not in _UI_TAGS:
                continue
            keywords = {item.arg: item.value for item in node.keywords if item.arg}
            variant = _constant(keywords.get('variant'))
            has_scheme = 'color_scheme' in keywords
            has_tokens = any(name in keywords for name in _TOKEN_PROPS)
            if has_scheme or has_tokens:
                continue
            if tag == 'button' and variant not in _RESET_VARIANTS:
                continue
            relative = path.relative_to(_ROOT).as_posix()
            found.append(f'{relative}:{node.lineno} rx.{tag}(variant={variant!r}) без color_scheme/токенов')
    return found


def test_raw_buttons_and_badges_do_not_leak_accent() -> None:
    """Вторичные контролы задают нейтральную схему или явные токены."""
    violations = _violations()

    assert not violations, 'Коралловое протекание акцента: ' + '; '.join(violations)
