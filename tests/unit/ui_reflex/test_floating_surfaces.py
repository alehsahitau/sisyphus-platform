"""Всплывающие поверхности Radix живут в портале — значит вне узла темы.

Тултип, меню, поповер, селект и шторка рендерятся отдельным узлом
`.radix-themes` прямо в `body`. Токены, объявленные в области приложения, до них
не доходят, а глобальный стиль Emotion привязывается к узлу приложения и портал
не находит. Поэтому: токены и тени объявляются на `:root`, а оформление
всплывающих слоёв — отдельным `<style>`-правилом с удвоенным классом.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.infrastructure.config.ui import UiConfig
from src.ui_reflex.design.theme import floating_surfaces_css, page_background_css, portal_token_css
from src.ui_reflex.design.tokens import TOKENS

if TYPE_CHECKING:
    from collections.abc import Mapping

_ROOT = Path(__file__).resolve().parents[3]

_PORTAL_COMPONENTS = (
    *tuple(f'chat/{path.name}' for path in sorted((_ROOT / 'src' / 'ui_reflex' / 'chat').glob('components*.py'))),
    'chat/composer.py',
    'workspace/components/inspector.py',
    *tuple(
        f'workspace/components/{path.name}'
        for path in sorted((_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('shell*.py'))
    ),
)


def _style_text(style: Mapping[Any, Any]) -> str:
    """Сериализовать global style в строку для проверки ключей и значений."""
    return json.dumps(style, ensure_ascii=False, default=str)


def test_portal_tokens_and_shadows_are_on_document_root() -> None:
    """Светлые токены и тени — на `:root`, тёмные — по потомку `.radix-themes.dark`."""
    css = portal_token_css(UiConfig())

    assert css.startswith(':root{')
    assert TOKENS.surface_card.removeprefix('var(').removesuffix(')') in css
    assert '--sis-shadow-raised' in css
    # Токены объявлены и на корне, и на узле темы: портал — тоже такой узел.
    assert '.radix-themes{' in css
    assert ':root:has(.radix-themes.dark){' in css
    assert ':root:has(.radix-themes.dark) .radix-themes{' in css


def test_page_background_is_scoped_to_root_theme_node() -> None:
    """Фон холста не попадает на портал: иначе в тёмной теме он светлый."""
    css = page_background_css(UiConfig())

    assert '[data-is-root-theme="true"]' in css
    assert '.radix-themes.radix-themes{' not in css


def test_floating_surfaces_css_covers_portal_layers() -> None:
    """Правило задаёт фон, текст, рамку и тень для всех всплывающих слоёв."""
    css = floating_surfaces_css(UiConfig())

    for selector in (
        '.rt-TooltipContent',
        '.rt-PopoverContent',
        '.rt-SelectContent',
        '.rt-DropdownMenuContent',
        '.rt-HoverCardContent',
    ):
        assert selector in css, selector

    assert TOKENS.surface_card in css
    assert TOKENS.text_primary in css
    assert 'var(--sis-shadow-raised)' in css


def test_floating_surfaces_win_by_doubled_class() -> None:
    """Класс повторён, чтобы правило перебило собственные значения Radix."""
    css = floating_surfaces_css(UiConfig())

    assert '.rt-TooltipContent.rt-TooltipContent{' in css
    # Текст тултипа — отдельный узел с инверсным цветом Radix.
    assert '.rt-TooltipText.rt-TooltipText{' in css
    assert '.rt-PopoverContent.rt-PopoverContent' in css
    assert '.rt-DropdownMenuContent.rt-DropdownMenuContent' in css


def test_app_registers_portal_rules_as_stylesheets() -> None:
    """Правила подключены в `<head>`: Emotion-словарь портал бы не нашёл."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    assert 'portal_token_css(UI)' in source
    assert 'floating_surfaces_css(UI)' in source
    assert 'floating_surfaces_style' not in source


def test_portal_overlays_do_not_declare_local_tokens() -> None:
    """Портал не объявляет светлые токены локально — иначе тёмная тема не работает."""
    offenders = [
        name
        for name in _PORTAL_COMPONENTS
        if 'token_style(UI)' in (_ROOT / 'src' / 'ui_reflex' / name).read_text(encoding='utf-8')
    ]

    assert offenders == []


def test_workspace_scroll_establishes_containing_block() -> None:
    """Скроллер — containing block для absolute-потомков: иначе растёт корень."""
    source = '\n'.join(
        path.read_text(encoding='utf-8')
        for path in sorted((_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('shell*.py'))
    )

    marker = source.index("'data-workspace-scroll': 'true'")
    window = source[max(0, marker - 400) : marker]
    assert "position='relative'" in window


def test_long_select_scrolls_and_dialog_uses_our_text_token() -> None:
    """Список моделей не уходит за вьюпорт, текст диалога — из токена."""
    ui = UiConfig()
    css = floating_surfaces_css(ui)

    assert '.rt-SelectContent.rt-SelectContent{max-height:min(' in css
    assert '[role=dialog]{color:var(--sis-text-primary)}' in css
    # Фокус графитовый независимо от шкалы, из которой Radix его берёт.
    ring = f'.radix-themes.radix-themes :focus-visible{{outline:{ui.borders.focus} solid var(--sis-focus-ring)'
    assert ring in css
    assert f'outline-offset:{ui.borders.focus}}}' in css
    assert '.radix-themes :focus-visible{outline:none}' not in css
    assert '.radix-themes.radix-themes :focus-visible{outline:none}' not in css
