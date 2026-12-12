"""CSS схем оформления: все палитры попадают в документ, выбор — атрибутом.

Проверяется генератор, а не браузер: правила должны быть специфичнее базовой
схемы, покрывать тёмную половину и порталы, а при единственной палитре — не
добавлять ничего.
"""

from __future__ import annotations

import pytest

from src.infrastructure.config.ui import TokenName, UiConfig
from src.ui_reflex.design.theme import palette_override_css

_SHIPPED = UiConfig.load()
_GRAPHITE = 'html[data-sis-palette="graphite"]'


@pytest.fixture(scope='module')
def css() -> str:
    """Правила переопределения для поставки (коралл + графит)."""
    return palette_override_css(_SHIPPED)


def test_default_palette_is_not_attribute_scoped(css: str) -> None:
    """Схема поставки остаётся безусловной: первый кадр не зависит от JS."""
    assert 'html[data-sis-palette="coral"]' not in css


def test_second_palette_declares_tokens(css: str) -> None:
    """Токены второй схемы присутствуют со своими значениями."""
    primary = _SHIPPED.palettes['graphite'].tokens[TokenName.TEXT_PRIMARY]
    assert primary.light is not None
    assert primary.dark is not None
    assert _GRAPHITE in css
    assert primary.light in css
    assert primary.dark in css


def test_dark_half_covers_root_and_portals(css: str) -> None:
    """Портал не получает класс `dark`: тёмные значения нужны и на корне."""
    assert f'{_GRAPHITE}:has(.radix-themes.dark)' in css
    assert f'{_GRAPHITE} .radix-themes.dark' in css


def test_page_canvas_and_accent_follow_the_palette(css: str) -> None:
    """Холст и заливка Radix-акцента — часть схемы, а не общей темы."""
    page = _SHIPPED.palettes['graphite'].tokens[TokenName.SURFACE_PAGE]
    accent = _SHIPPED.palettes['graphite'].tokens[TokenName.ACCENT_SOLID]
    assert page.light is not None
    assert accent.light is not None
    assert f'background-color:{page.light}' in css
    assert f'--accent-9:{accent.light}' in css


def test_single_palette_emits_nothing() -> None:
    """Одна схема — нечего переопределять, документ не растёт."""
    single = _SHIPPED.model_copy(update={'palettes': {'coral': _SHIPPED.palettes['coral']}})

    assert palette_override_css(single) == ''


def test_palette_rules_are_more_specific_than_base_tokens(css: str) -> None:
    """Атрибут на `html` плюс узел темы перебивают `body`/`:root`/`.radix-themes`."""
    assert f'{_GRAPHITE} body' in css
    assert f'{_GRAPHITE} .radix-themes' in css
    assert f'{_GRAPHITE}:has(.radix-themes.dark) .radix-themes' in css
