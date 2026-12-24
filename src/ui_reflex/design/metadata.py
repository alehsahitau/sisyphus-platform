"""Метаданные документа: иконки, manifest, theme-color и OG/Twitter.

Чистые функции без состояния Reflex. `document_head` собирает статическую
часть `<head>`, одинаковую для всех маршрутов: иконки, manifest, два
`theme-color` под светлую и тёмную схему, `og:type`/`og:site_name` и
Twitter-карточку. `og:image` выводит `add_page(image=...)` — ровно один тег на
страницу; здесь он не дублируется. `page_meta` возвращает теги конкретной
страницы для `add_page(meta=...)`: заголовок и описание маршрута, заголовки
OG/Twitter, `robots` и canonical при заданном публичном адресе.

Картинка OG одна на продукт: per-route изображения не рендерятся, но
`og:title`/`og:description` и Twitter-пара идут по маршруту. Заголовок и
описание страницы берутся из статической карты разделов, а не из данных: тема
разговора и идентификатор варианта не должны попадать в `<title>`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import reflex as rx

from src.ui_reflex.workspace.navigation import SECTION_ROUTES

if TYPE_CHECKING:
    from src.infrastructure.config.ui import UiConfig

__all__ = ['absolute_url', 'document_head', 'og_image_url', 'page_meta']

#: Безопасный адрес картинки: путь от корня сайта либо абсолютный URL.
_OG_IMAGE_DEFAULT = '/og-default.png'


def absolute_url(ui: UiConfig, path: str) -> str:
    """Сделать путь абсолютным, если задан публичный адрес стенда.

    Args:
        ui: Конфигурация оформления с `brand.public_base_url`.
        path: Путь от корня сайта или уже абсолютный URL.

    Returns:
        Абсолютный URL при заданном base URL; иначе исходный путь.
    """
    base = ui.brand.public_base_url
    if not base or path.startswith(('http://', 'https://')):
        return path
    return f'{base}{path}'


def og_image_url(ui: UiConfig) -> str:
    """URL одной OG-карточки продукта для `add_page(image=...)`.

    Args:
        ui: Конфигурация оформления.

    Returns:
        Абсолютный адрес при заданном base URL, иначе путь от корня сайта.
    """
    return absolute_url(ui, ui.brand.og_image or _OG_IMAGE_DEFAULT)


def document_head(ui: UiConfig) -> list[rx.Component]:
    """Собрать общие для всех страниц теги `<head>`.

    Порядок иконок повторяет приоритет браузера: SVG — основной источник,
    ICO и apple-touch-icon — совместимость, manifest — установка и имя.
    `theme-color` задан двумя тегами с media-query: браузер применяет только
    подходящий под текущую схему.

    Args:
        ui: Конфигурация оформления.

    Returns:
        Компоненты для `rx.App(head_components=...)`.
    """
    brand = ui.brand
    image = og_image_url(ui)
    return [
        rx.el.Link.create(rel='icon', type='image/svg+xml', href='/favicon.svg'),
        rx.el.Link.create(rel='alternate icon', type='image/x-icon', href='/favicon.ico'),
        rx.el.Link.create(rel='apple-touch-icon', href='/apple-touch-icon.png'),
        rx.el.Link.create(rel='manifest', href='/manifest.json'),
        rx.el.Meta.create(
            name='theme-color',
            content=brand.theme_color_light,
            custom_attrs={'media': '(prefers-color-scheme: light)'},
        ),
        rx.el.Meta.create(
            name='theme-color',
            content=brand.theme_color_dark,
            custom_attrs={'media': '(prefers-color-scheme: dark)'},
        ),
        rx.el.Meta.create(property='og:type', content='website'),
        rx.el.Meta.create(property='og:site_name', content=brand.name),
        # `og:image` приходит из `add_page(image=...)` одним тегом на страницу:
        # второй такой же тег в общем `<head>` дублировал бы карточку.
        rx.el.Meta.create(name='twitter:card', content='summary_large_image'),
        rx.el.Meta.create(name='twitter:image', content=image),
    ]


def page_meta(
    ui: UiConfig,
    *,
    title: str | None = None,
    description: str | None = None,
    section: str | None,
    robots: bool,
) -> list[rx.Component]:
    """Собрать per-route метаданные для `add_page(meta=...)`.

    Заголовок и описание идут и в OG, и в Twitter: маршрутное название важнее
    продуктового, а общая картинка остаётся одна. Без собственного заголовка
    действует продуктовый fallback из `brand`. Canonical и `og:url`
    рендерятся только при заданном публичном адресе; для динамических
    маршрутов (`section=None`) они не выводятся, иначе адрес указывал бы на
    корень раздела вместо конкретного документа.

    Args:
        ui: Конфигурация оформления.
        title: Заголовок страницы без бренда-суффикса; `None` — имя продукта.
        description: Описание страницы в одну строку; `None` — описание продукта.
        section: Раздел навигации для canonical; `None` для динамики.
        robots: Добавить `robots=noindex` (dev-стенд, ссылка, catch-all).

    Returns:
        Компоненты для `add_page(meta=...)`.
    """
    page_title = title or ui.brand.name
    page_description = description or ui.brand.short_description
    meta: list[rx.Component] = [
        rx.el.Meta.create(property='og:title', content=page_title),
        rx.el.Meta.create(property='og:description', content=page_description),
        rx.el.Meta.create(name='twitter:title', content=page_title),
        rx.el.Meta.create(name='twitter:description', content=page_description),
    ]
    if robots:
        meta.append(rx.el.Meta.create(name='robots', content='noindex'))
    route = SECTION_ROUTES.get(section) if section is not None else None
    if route is not None and ui.brand.public_base_url:
        canonical = absolute_url(ui, route)
        meta.append(rx.el.Link.create(rel='canonical', href=canonical))
        meta.append(rx.el.Meta.create(property='og:url', content=canonical))
    return meta
