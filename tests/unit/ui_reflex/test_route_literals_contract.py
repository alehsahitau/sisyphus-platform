"""Контракт маршрутов: литералы живут в реестре, UI использует builders.

Проверка читает исходники UI и не поднимает Reflex-рантайм; `RouterData`
строится так же, как его присылает backend 0.12.1: шаблон в `pathname`,
браузерный URL в `asPath`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from reflex.istate.data import PageData, RouterData

from src.ui_reflex.chat.state import CHAT_ROUTE, conversation_route
from src.ui_reflex.workspace.navigation import (
    SECTION_REGISTRY,
    SECTION_ROUTES,
    conversation_route as nav_conversation_route,
    review_route,
    router_param,
    router_path,
    router_route_id,
    section_route,
)

_ROOT = Path(__file__).resolve().parents[3]


def _routes() -> set[str]:
    return set(SECTION_ROUTES.values()) | {'/share'}


def test_route_builders_keep_single_source() -> None:
    """Builders собирают адреса из реестра разделов и не дублируют строки."""
    for spec in SECTION_REGISTRY:
        assert section_route(spec.key) == spec.route
    assert section_route('chat') == CHAT_ROUTE
    assert conversation_route() == nav_conversation_route() == '/chat'
    assert conversation_route('c1') == '/chat/c1'
    assert review_route() == '/review'
    assert review_route('p1') == '/review/p1'


def test_router_helpers_distinguish_pattern_from_browser_path() -> None:
    """`route_id` — шаблон, `url.path` — конкретный адрес, параметры читаются без `.page`."""
    router = RouterData.from_router_data(
        {
            'pathname': '/chat/[conversation_id]',
            'asPath': '/chat/c1',
            'query': {'conversation_id': 'c1'},
        }
    )

    assert router_route_id(router) == '/chat/[conversation_id]'
    assert router_path(router) == '/chat/c1'
    assert router_param(router, 'conversation_id') == 'c1'
    assert router_param(RouterData(_page=PageData(params={'token': 'raw'})), 'token') == 'raw'


def test_route_builders_accept_reactive_item_vars() -> None:
    """Item-выражение `Var` (в том числе объединённый тип) даёт JS-адрес, а не TypeError."""
    import reflex as rx  # noqa: PLC0415 - нужен только этой проверке

    item = rx.Var.create({'proposal_id': 'p1', 'items': [1]})
    built = review_route(item['proposal_id'])

    assert isinstance(built, rx.Var)
    assert isinstance(review_route('p1'), str)
    assert built._js_expr.startswith('("/review/"+')


def test_no_ui_python_literals_for_registered_routes_outside_navigation() -> None:
    """Фиксированные адреса разделов не разбросаны по компонентам и состояниям."""
    routes = _routes()
    offenders: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex').rglob('*.py')):
        relative = path.relative_to(_ROOT).as_posix()
        if relative == 'src/ui_reflex/workspace/navigation.py':
            continue
        if relative.startswith('src/ui_reflex/runtime/'):
            # runtime/static_cache.py владеет HTTP-путями `/share` и `/_upload`
            # как политикой кэша, а не UI-навигацией.
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            value = node.value
            if value in routes or any(value.startswith(f'{route}/') for route in routes):
                offenders.append(f'{relative}:{node.lineno}: {value!r}')
    assert offenders == [], offenders


def test_js_assets_do_not_hardcode_section_routes() -> None:
    """Статические скрипты не дублируют маршруты разделов: их держит разметка."""
    pattern = re.compile(r"""['"]/(?:chat|review|today|history|memory|mcp|goals|docs|research)(?:/[^'"]*)?['"]""")
    offenders: list[str] = []
    for path in sorted((_ROOT / 'assets').glob('*.js')):
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if pattern.search(line):
                offenders.append(f'{path.name}:{number}')
    assert offenders == [], offenders
