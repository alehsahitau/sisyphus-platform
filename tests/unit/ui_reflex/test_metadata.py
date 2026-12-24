"""Контракт метаданных документа: иконки, manifest, theme-color, OG и robots.

Проверки идут на отрендеренном дереве компонентов: именно этот набор тегов
попадёт в `<head>` маршрута. Сервер и браузер для этого не нужны.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from src.infrastructure.config.ui import BrandSection, UiConfig
from src.ui_reflex.design.metadata import absolute_url, document_head, og_image_url, page_meta

if TYPE_CHECKING:
    import reflex as rx

__all__: list[str] = []


def _props(components: list[rx.Component]) -> list[dict[str, Any]]:
    """Разобрать props компонентов; значения Reflex экранирует как в JSON."""
    parsed: list[dict[str, Any]] = []
    for component in components:
        props: dict[str, Any] = {}
        for token in component.render()['props']:
            name, _, raw = token.partition(':')
            props[name] = json.loads(raw)
        parsed.append(props)
    return parsed


def _with(props: list[dict[str, Any]], **expected: str) -> list[dict[str, Any]]:
    """Отфильтровать теги, у которых совпали все ожидаемые props."""
    return [item for item in props if all(item.get(key) == value for key, value in expected.items())]


def test_document_head_links_icons_and_manifest() -> None:
    """Head подключает SVG/ICO/apple-touch и manifest статикой из `assets/`."""
    head = _props(document_head(UiConfig()))

    assert _with(head, rel='icon', href='/favicon.svg', type='image/svg+xml')
    assert _with(head, rel='alternate icon', href='/favicon.ico')
    assert _with(head, rel='apple-touch-icon', href='/apple-touch-icon.png')
    assert _with(head, rel='manifest', href='/manifest.json')


def test_document_head_has_theme_color_for_both_schemes() -> None:
    """`theme-color` задан двумя тегами с media, а не одним значением."""
    head = _props(document_head(UiConfig()))

    assert _with(head, name='theme-color', content='#F7F8FA')
    assert _with(head, name='theme-color', content='#14171B')
    assert _with(head, media='(prefers-color-scheme: light)')
    assert _with(head, media='(prefers-color-scheme: dark)')


def test_document_head_has_og_and_twitter_card() -> None:
    """OG-шапка и Twitter-карточка описывают продукт; `og:image` даёт страница."""
    head = _props(document_head(UiConfig()))

    assert _with(head, property='og:type', content='website')
    assert _with(head, property='og:site_name', content='Sisyphus')
    # `og:image` выводит `add_page(image=...)`; второй тег в общем `<head>`
    # дублировал бы карточку, поэтому здесь остаётся только Twitter-картинка.
    assert _with(head, property='og:image') == []
    assert _with(head, name='twitter:card', content='summary_large_image')
    assert _with(head, name='twitter:image', content='/og-default.png')
    # Заголовок и описание Twitter идут по маршруту, а не из общего head.
    assert _with(head, name='twitter:title') == []
    assert _with(head, name='twitter:description') == []


def test_page_meta_adds_noindex_only_when_requested() -> None:
    """`robots=noindex` появляется по флагу, а не всегда."""
    noindex = _props(page_meta(UiConfig(), title='Сегодня', description='Сводка.', section='today', robots=True))
    indexable = _props(page_meta(UiConfig(), title='Сегодня', description='Сводка.', section='today', robots=False))

    assert _with(noindex, name='robots', content='noindex')
    assert _with(indexable, name='robots') == []


def test_page_meta_renders_route_title_and_description() -> None:
    """OG-заголовок и описание берутся из карты раздела, а не из данных."""
    meta = _props(
        page_meta(UiConfig(), title='Чат — Sisyphus', description='Чат с ассистентом.', section='chat', robots=True)
    )

    assert _with(meta, property='og:title', content='Чат — Sisyphus')
    assert _with(meta, property='og:description', content='Чат с ассистентом.')
    assert _with(meta, name='twitter:title', content='Чат — Sisyphus')
    assert _with(meta, name='twitter:description', content='Чат с ассистентом.')


def test_page_meta_falls_back_to_product_for_missing_title() -> None:
    """Без собственного заголовка Twitter/OG берут название и описание продукта."""
    meta = _props(page_meta(UiConfig(), section=None, robots=True))

    assert _with(meta, property='og:title', content='Sisyphus')
    assert _with(meta, name='twitter:title', content='Sisyphus')
    assert _with(meta, name='twitter:description', content=UiConfig().brand.short_description)


def test_page_meta_renders_canonical_when_base_url_is_set() -> None:
    """Canonical и `og:url` появляются только при заданном публичном адресе."""
    ui = UiConfig(brand=BrandSection(public_base_url='https://example.com'))
    meta = _props(page_meta(ui, title='Сегодня', description='Сводка.', section='today', robots=False))

    assert _with(meta, rel='canonical', href='https://example.com/today')
    assert _with(meta, property='og:url', content='https://example.com/today')


def test_page_meta_skips_canonical_without_base_url() -> None:
    """Пустой base URL оставляет только относительные ссылки."""
    meta = _props(page_meta(UiConfig(), title='Сегодня', description='Сводка.', section='today', robots=False))

    assert _with(meta, rel='canonical') == []
    assert _with(meta, property='og:url') == []


def test_page_meta_skips_canonical_for_dynamic_route() -> None:
    """Без раздела canonical не ставится: адрес документа не подменяется списком."""
    ui = UiConfig(brand=BrandSection(public_base_url='https://example.com'))
    meta = _props(page_meta(ui, title='Обзор — Sisyphus', description='Кратко.', section=None, robots=False))

    assert _with(meta, rel='canonical') == []


def test_absolute_url_keeps_absolute_and_external_values() -> None:
    """Публичный адрес добавляется только к относительному пути."""
    ui = UiConfig(brand=BrandSection(public_base_url='https://example.com'))

    assert absolute_url(ui, '/today') == 'https://example.com/today'
    assert absolute_url(ui, 'https://cdn.example.com/og.png') == 'https://cdn.example.com/og.png'
    assert absolute_url(UiConfig(), '/today') == '/today'
    assert og_image_url(ui) == 'https://example.com/og-default.png'
