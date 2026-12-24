"""Контракт брендинга: карта разделов, маршрутные метаданные и ассеты.

Тест фиксирует связь трёх источников: `navigation` даёт заголовки и описания,
`app` регистрирует их на маршрутах, `assets/manifest.json` описывает тот же
продукт. Расхождение любого из них — ошибка контракта, а не косметика.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from src.ui_reflex.app import app
from src.ui_reflex.design.layout import BRAND
from src.ui_reflex.i18n.catalog import CATALOGS
from src.ui_reflex.workspace.navigation import (
    SECTION_DESCRIPTIONS,
    SECTION_REGISTRY,
    SECTION_ROUTES,
    SECTION_TITLES,
    SECTIONS,
    section_spec,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

__all__: list[str] = []


def _markup(components: Sequence[Any]) -> str:
    """Отрендерить компоненты и склеить props в текст."""
    return '\n'.join(str(component.render()) for component in components)


_ROOT = Path(__file__).resolve().parents[2]
_ASSETS = _ROOT / 'assets'

#: Статические файлы, на которые ссылается `<head>` и manifest.
_ASSET_FILES = (
    'favicon.svg',
    'favicon.ico',
    'apple-touch-icon.png',
    'icon-192.png',
    'icon-512.png',
    'manifest.json',
    'og-default.png',
)


def _route_key(route: str) -> str:
    """Привести URL раздела к ключу, который хранит `rx.App`."""
    return route.lstrip('/')


def test_title_and_description_maps_cover_every_section() -> None:
    """Новый раздел без заголовка или описания ломает контракт."""
    assert set(SECTION_TITLES) == set(SECTIONS)
    assert set(SECTION_DESCRIPTIONS) == set(SECTIONS)
    for section in SECTIONS:
        spec = section_spec(section)
        assert SECTION_TITLES[section].startswith(spec.label)
        assert SECTION_TITLES[section].endswith(f'— {BRAND.name}')
        assert SECTION_DESCRIPTIONS[section].strip()


def test_every_section_label_comes_from_catalog() -> None:
    """Подпись раздела одна: ключ каталога, а не второй словарь в коде."""
    for spec in SECTION_REGISTRY:
        for locale in ('ru', 'en'):
            assert spec.label_key in CATALOGS[locale], f'{spec.key}: нет {spec.label_key} в {locale}'
            assert CATALOGS[locale][spec.label_key].strip()
        assert spec.label == CATALOGS['ru'][spec.label_key]


def test_every_section_route_carries_its_own_metadata() -> None:
    """Каждый адрес из `SECTION_ROUTES` зарегистрирован с title/description раздела."""
    pages = app._unevaluated_pages
    for section, route in SECTION_ROUTES.items():
        page = pages[_route_key(route)]
        assert page.title == SECTION_TITLES[section]
        assert page.description == SECTION_DESCRIPTIONS[section]


def test_root_uses_today_metadata() -> None:
    """Корень открывает «Сегодня» и носит его заголовок."""
    assert app._unevaluated_pages['index'].title == SECTION_TITLES['today']


def test_dynamic_routes_do_not_expose_identifiers() -> None:
    """Динамические маршруты получают статический заголовок раздела."""
    assert app._unevaluated_pages['review/[proposal_id]'].title == SECTION_TITLES['review']
    assert app._unevaluated_pages['chat/[conversation_id]'].title == SECTION_TITLES['chat']


def test_share_and_catch_all_are_neutral_and_noindex() -> None:
    """Ссылка и catch-all не раскрывают тему и всегда закрыты от индексации."""
    for route in ('share/[token]', '[[...splat]]'):
        page = app._unevaluated_pages[route]
        assert page.title == BRAND.name
        markup = _markup(page.meta)
        assert 'name:"robots"' in markup
        assert 'content:"noindex"' in markup


def test_head_declares_manifest_icons_and_theme_color() -> None:
    """Общий `<head>` содержит иконки, manifest, theme-color и Twitter-картинку."""
    markup = _markup(app.head_components)

    assert 'href:"/favicon.svg"' in markup
    assert 'href:"/favicon.ico"' in markup
    assert 'href:"/apple-touch-icon.png"' in markup
    assert 'href:"/manifest.json"' in markup
    assert 'media:"(prefers-color-scheme: light)"' in markup
    assert 'media:"(prefers-color-scheme: dark)"' in markup
    assert 'name:"twitter:image"' in markup
    assert 'content:"/og-default.png"' in markup


def test_og_image_is_declared_exactly_once_per_page() -> None:
    """`og:image` приходит только из `add_page(image=...)`, без дубля в `<head>`."""
    head_markup = _markup(app.head_components)
    assert 'property:"og:image"' not in head_markup
    for route, page in app._unevaluated_pages.items():
        page_meta_markup = _markup(page.meta)
        occurrences = head_markup.count('property:"og:image"') + page_meta_markup.count('property:"og:image"')
        occurrences += 1 if getattr(page, 'image', '') else 0
        assert occurrences == 1, route


def test_branding_assets_exist_and_manifest_matches_brand() -> None:
    """Все файлы на месте, manifest описывает тот же продукт, что и конфиг."""
    for name in _ASSET_FILES:
        assert (_ASSETS / name).stat().st_size > 0, name

    manifest = json.loads((_ASSETS / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['name'] == BRAND.name
    assert manifest['short_name'] == BRAND.name
    assert manifest['description'] == BRAND.short_description
    assert manifest['theme_color'] == BRAND.theme_color_light
    assert manifest['display'] == 'standalone'
    for icon in manifest['icons']:
        assert (_ASSETS / icon['src'].lstrip('/')).is_file(), icon['src']
