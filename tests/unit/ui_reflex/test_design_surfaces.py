"""Рецепты поверхностей и общий скелетон: токены не расходятся по экранам."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.ui_reflex.design.layout import BORDERS, RADII, SPACE
from src.ui_reflex.design.surfaces import (
    SKELETON_WIDTHS,
    SURFACE_CARD,
    SURFACE_FLAT,
    SURFACE_PANEL,
    SURFACE_PLAIN_PANEL,
    radix_card_style,
    skeleton_rows,
    surface_style,
)
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.workspace.components.helpers import _empty_state, _skeleton
from src.ui_reflex.workspace.components.review import _review_scope, _scope_kv
from src.ui_reflex.workspace.components.shell_pages import _boot_page
from src.ui_reflex.workspace.components.today import _zone_card, _zone_empty

if TYPE_CHECKING:
    import reflex as rx


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return '\n'.join(chunks)


def test_surface_recipes_use_tokens() -> None:
    """Рецепты берут фон, рамку, радиус, тень и отступ из токенов."""
    expected_border = f'{BORDERS.hairline} solid {TOKENS.border_default}'
    for recipe in (SURFACE_CARD, SURFACE_PANEL, SURFACE_FLAT, SURFACE_PLAIN_PANEL):
        assert recipe.background == TOKENS.surface_card
        assert recipe.border == expected_border
        assert recipe.radius == RADII.card
        assert recipe.shadow == (None if recipe in (SURFACE_FLAT, SURFACE_PLAIN_PANEL) else ELEVATION.card)
    assert (SURFACE_CARD.padding, SURFACE_PANEL.padding) == (SPACE.gap_md, SPACE.gap_lg)


def test_surface_style_renders_props_and_allows_override() -> None:
    """`surface_style` отдаёт полный набор props, `radix_card_style` — только общий."""
    card = surface_style(SURFACE_CARD)
    assert card == {
        'width': '100%',
        'background': TOKENS.surface_card,
        'border': f'{BORDERS.hairline} solid {TOKENS.border_default}',
        'border_radius': RADII.card,
        'box_shadow': ELEVATION.card,
        'padding': SPACE.gap_md,
    }
    flat = surface_style(SURFACE_FLAT)
    assert 'box_shadow' not in flat
    overridden = surface_style(SURFACE_CARD, width='50%', padding=SPACE.gap_lg)
    assert overridden['width'] == '50%'
    assert overridden['padding'] == SPACE.gap_lg
    radix = radix_card_style(padding=SPACE.gap_lg)
    assert radix == {
        'width': '100%',
        'border_radius': RADII.card,
        'box_shadow': ELEVATION.card,
        'padding': SPACE.gap_lg,
    }


def test_component_cards_render_from_shared_recipe() -> None:
    """Карточки разделов несут токены рецепта, а не локальные значения."""
    scope = _markup(
        _review_scope(
            {
                'kind': 'mcp_tool',
                'kind_label': 'внешний инструмент',
                'tool': 'create_issue',
                'section': 'mcp_tool',
                'base_version': 'v1',
                'issue_title': '',
                'issue_repo': '',
                'issue_labels': '',
                'after_text': '{}',
            }
        )
    )
    empty = _markup(_empty_state('t', 'x'))
    zone = _markup(
        _zone_card(
            section='active',
            icon='activity',
            title='Работа',
            count=1,
            tone='accent',
            body=_zone_empty('activity', 'Пусто', 'Подсказка'),
        )
    )
    assert TOKENS.surface_card in scope
    assert ELEVATION.card in scope
    assert RADII.card in scope
    assert TOKENS.surface_card in empty
    assert ELEVATION.card not in empty
    assert ELEVATION.card in zone
    assert 'k' in _markup(_scope_kv('k', 'v'))


def test_skeleton_is_shared_and_boot_uses_it() -> None:
    """Скелетон один: раздел и стартовый кадр используют общие строки и data-*."""
    skeleton = _markup(_skeleton())
    assert '"data-skeleton":"true"' in skeleton
    assert 'role:"status"' in skeleton
    assert '"aria-busy":"true"' in skeleton
    assert 'common.loading' in skeleton
    assert len(SKELETON_WIDTHS) == 3

    boot = _markup(_boot_page())
    assert '"data-boot":"true"' in boot
    assert '"data-skeleton":"true"' in boot
    assert 'role:"status"' in boot
    assert '"aria-busy":"true"' in boot
    assert 'common.loading' in boot
    assert TOKENS.surface_page in boot
    assert 'RadixThemesSkeleton' in boot


def test_skeleton_rows_can_delegate_announcement_to_wrapper() -> None:
    """Внешний контейнер может держать `role=status`; строки остаются без дубля."""
    markup = _markup(skeleton_rows(2, attrs={'data-skeleton': 'true'}, announce=False))
    assert 'RadixThemesSkeleton' in markup
    assert '"data-skeleton":"true"' in markup
    assert 'role:"status"' not in markup
    assert 'aria-busy' not in markup
