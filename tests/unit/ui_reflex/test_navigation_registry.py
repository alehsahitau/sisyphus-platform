"""Контракт реестра разделов и разбора URL.

Проверки не поднимают Reflex-рантайм: реестр — обычные данные, производные
карты строятся из него, а `app` импортируется только для проверки регистрации
маршрутов.
"""

from __future__ import annotations

from collections import Counter

import pytest

from src.ui_reflex.i18n.catalog import CATALOGS
from src.ui_reflex.workspace.navigation import (
    SECTION_DESCRIPTIONS,
    SECTION_GROUPS,
    SECTION_REGISTRY,
    SECTION_ROUTES,
    SECTION_TITLES,
    SECTIONS,
    SHORTCUT_SECTIONS,
    SPA_ANCHORS,
    Menu,
    Section,
    SectionGroup,
    is_known_route,
    section_from_path,
    section_spec,
    sections_in,
    sections_of_group,
)


def test_registry_fields_are_complete_and_unique() -> None:
    """Ключи, маршруты и иконки не повторяются, обязательные поля не пусты."""
    keys = [spec.key for spec in SECTION_REGISTRY]
    routes = [spec.route for spec in SECTION_REGISTRY]

    assert len(keys) == len(set(keys))
    assert len(routes) == len(set(routes))
    for spec in SECTION_REGISTRY:
        assert spec.key
        assert spec.route.startswith('/')
        assert spec.icon
        assert spec.description.strip()


def test_every_section_has_label_in_every_locale() -> None:
    """Подпись — ключ каталога: новый раздел без пары RU/EN падает здесь."""
    for spec in SECTION_REGISTRY:
        for locale in ('ru', 'en'):
            assert spec.label_key in CATALOGS[locale]
            assert CATALOGS[locale][spec.label_key].strip()
        assert spec.label == CATALOGS['ru'][spec.label_key]


def test_derived_maps_match_registry() -> None:
    """Публичные карты — проекция реестра, а не второй источник значений."""
    assert tuple(spec.key for spec in SECTION_REGISTRY) == SECTIONS
    assert {spec.key: spec.route for spec in SECTION_REGISTRY} == SECTION_ROUTES
    assert {spec.key: spec.title for spec in SECTION_REGISTRY} == SECTION_TITLES
    assert {spec.key: spec.description for spec in SECTION_REGISTRY} == SECTION_DESCRIPTIONS


def test_menu_groups_partition_registry() -> None:
    """Каждый раздел ровно в одной группе; скрыта только проверка."""
    groups = Counter(spec.menu for spec in SECTION_REGISTRY)
    assert set(groups) <= {Menu.PRIMARY, Menu.SECONDARY, Menu.UTILITY, Menu.HIDDEN}
    assert sum(groups.values()) == len(SECTION_REGISTRY)
    assert sections_in(Menu.PRIMARY) == ('today', 'chat', 'memory', 'mcp', 'goals', 'research')
    assert sections_in(Menu.SECONDARY) == ('history',)
    assert sections_in(Menu.UTILITY) == ('docs', 'settings')
    assert sections_in(Menu.HIDDEN) == ('review',)


def test_rail_groups_cover_primary_sections_once() -> None:
    """Группы рейла делят основные пункты по одному и в порядке макета."""
    assert [group for group, _ in SECTION_GROUPS] == [
        SectionGroup.MAIN,
        SectionGroup.CONTEXT,
        SectionGroup.FUTURE,
    ]
    assert sections_of_group(SectionGroup.MAIN) == ('today', 'chat')
    assert sections_of_group(SectionGroup.CONTEXT) == ('memory', 'mcp')
    assert sections_of_group(SectionGroup.FUTURE) == ('goals', 'research')
    # Скрытые и служебные разделы в группы рабочего рейла не попадают.
    assert 'docs' not in sections_of_group(SectionGroup.MAIN)
    assert 'goals' not in sections_of_group(SectionGroup.MAIN)


def test_research_section_is_primary_without_shortcut() -> None:
    """«Исследования» — рабочий раздел в FUTURE, без горячей клавиши."""
    spec = section_spec('research')

    assert spec.route == '/research'
    assert spec.icon == 'search'
    assert spec.menu is Menu.PRIMARY
    assert spec.group is SectionGroup.FUTURE
    assert spec.shortcut is None
    assert spec.description.strip()


def test_shortcuts_are_digits_and_sorted() -> None:
    """Цифры — стабильные идентификаторы разделов, а не порядок меню."""
    assert [key for key, _ in SHORTCUT_SECTIONS] == ['1', '3', '4', '6', '7', '8']
    assert dict(SHORTCUT_SECTIONS)['4'] == 'chat'
    assert dict(SHORTCUT_SECTIONS)['8'] == 'settings'


def test_spa_anchors_cover_shortcut_only_sections() -> None:
    """Скрытый якорь нужен только разделу без видимой ссылки, у которого есть хоткей."""
    assert SPA_ANCHORS == ()
    assert 'settings' not in SPA_ANCHORS
    assert 'docs' not in SPA_ANCHORS


@pytest.mark.parametrize('spec', SECTION_REGISTRY, ids=[spec.key for spec in SECTION_REGISTRY])
def test_section_from_path_roundtrip(spec: Section) -> None:
    """Каждый маршрут возвращает свой раздел, deep-link — по `/<route>/<id>`."""
    section = section_spec(spec.key)
    assert section_from_path(section.route) == section.key
    assert is_known_route(section.route)
    if section.deep_link:
        deep = f'{section.route}/entity-1'
        assert section_from_path(deep) == section.key
        assert is_known_route(deep)
    else:
        assert not is_known_route(f'{section.route}/entity-1')


def test_unknown_paths_fall_back_to_today() -> None:
    """Catch-all и лишние сегменты не открывают чужой раздел."""
    assert is_known_route('/')
    assert section_from_path('/') == 'today'
    assert section_from_path('/nope') == 'today'
    assert not is_known_route('/nope')
    assert not is_known_route('/chat/entity-1/extra')
    assert not is_known_route('/profile/entity-1')
    assert section_from_path('/profile/settingsX') == 'today'


def test_content_dispatcher_covers_every_section() -> None:
    """Новый раздел без ветки молча уходил бы в заглушку «нет раздела»."""
    from src.ui_reflex.workspace.components.shell import _content  # noqa: PLC0415 - проверяем сборку

    markup = str(_content().render())
    for spec in SECTION_REGISTRY:
        assert f'"{spec.key}"' in markup


def test_app_registers_every_registry_route() -> None:
    """Каждый адрес реестра зарегистрирован как страница, а не отдан catch-all."""
    from src.ui_reflex import app as app_module  # noqa: PLC0415 - проверяем сборку приложения

    pages = app_module.app._unevaluated_pages
    for route in SECTION_ROUTES.values():
        assert route.lstrip('/') in pages
