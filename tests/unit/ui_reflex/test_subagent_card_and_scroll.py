"""Markdown-ответ карточки субагента и плавающая кнопка «Вниз».

Оба пункта — остаток J3b: разметка карточки раньше показывала `##`/`**` сырым
`pre-wrap`, а откреплённый скролл не давал вернуться к низу. Здесь фиксируется
связка «ответ — общий markdown», «кнопка — вне потока ленты» и контракт
`data-transcript-action` с CSS-видимостью по `data-unpinned`.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.ui_reflex.chat.components import chat_view, subagent_card
from src.ui_reflex.chat.components_panel import _working_stage
from src.ui_reflex.design.layout import SIZES, SPACE
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP

if TYPE_CHECKING:
    from collections.abc import Iterator

_ROOT = Path(__file__).resolve().parents[3]
_COMPONENTS = _ROOT / 'src' / 'ui_reflex' / 'chat' / 'components_messages.py'
_MOTION_CSS = _ROOT / 'assets' / 'motion.css'

#: Строка действия с `is_subagent='1'`: те же поля, что отдаёт проекция.
_SUBAGENT_ITEM: dict[str, str] = {
    'row_id': 'call-1',
    'subagent': 'researcher',
    'card_status': 'complete',
    'card_status_label': 'готово',
    'duration': '1.2 с',
    'content': '## Итог\n\n**важно**',
    'reasoning': 'шаг 1',
    'reasoning_collapsed': '1',
    'is_subagent': '1',
    'scope': 'root',
    'label': 'task',
    'status': 'ok',
    'status_label': 'ok',
    'detail': '',
    'attempts': '1',
    'attempts_label': '1',
    'args_preview': '',
    'result_preview': '',
    'args_truncated': '0',
    'result_truncated': '0',
}


def _iter_components(node: Any) -> Iterator[rx.Component]:
    """Обойти реальное дерево Reflex-компонентов."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_components(item)


def _find_custom(root: rx.Component, attribute: str) -> rx.Component:
    """Найти компонент по имени в `custom_attrs`; отсутствие — ошибка теста."""
    for node in _iter_components(root):
        if attribute in (getattr(node, 'custom_attrs', {}) or {}):
            return node
    raise AssertionError(f'нет компонента с {attribute}')


def _parent_map(root: rx.Component) -> dict[int, rx.Component]:
    """Карта «id ребёнка → родитель» для проверки общего контейнера ленты."""
    parents: dict[int, rx.Component] = {}
    for parent in _iter_components(root):
        for child in getattr(parent, 'children', []) or []:
            if isinstance(child, rx.Component):
                parents[id(child)] = parent
    return parents


def _style_literal(component: rx.Component, key: str) -> Any:
    """Литеральное значение style-prop без обёртки Var."""
    value = (getattr(component, 'style', {}) or {}).get(key)
    return getattr(value, '_var_value', value)


def _card_markdown_call() -> ast.Call:
    """Вызов `rx.markdown(...)` внутри `_card_markdown`."""
    tree = ast.parse(_COMPONENTS.read_text(encoding='utf-8'))
    function = next(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == '_card_markdown'
    )
    return next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'markdown'
    )


def test_shared_markdown_map_covers_card_elements() -> None:
    """Компонент-карта ответа заменяет абзацы, списки, inline-код и код-блок."""
    assert {'p', 'ul', 'ol', 'li', 'code', 'pre'} <= set(MARKDOWN_COMPONENT_MAP)


def test_card_markdown_uses_the_shared_component_map() -> None:
    """Карточка рендерит ответ общим `rx.markdown`, а не сырым текстом."""
    keywords = {keyword.arg: keyword.value for keyword in _card_markdown_call().keywords if keyword.arg}

    component_map = keywords['component_map']
    assert isinstance(component_map, ast.Name)
    assert component_map.id == 'MARKDOWN_COMPONENT_MAP'
    use_raw = keywords['use_raw']
    assert isinstance(use_raw, ast.Constant)
    assert use_raw.value is False
    style = keywords['style']
    assert isinstance(style, ast.Dict)
    assert any(key is None for key in style.keys)


def test_subagent_card_renders_markdown_answer() -> None:
    """Ответ и reasoning карточки — markdown-узлы без сырого HTML."""
    rendered = subagent_card(_SUBAGENT_ITEM).render()

    assert 'ReactMarkdown' in str(rendered)
    # `use_raw=False`: произвольный HTML не исполняется через rehypeRaw.
    assert 'rehypeRaw' not in str(rendered)
    # Сырой `pre-wrap` больше не показывает `##`/`**` как текст.
    assert 'pre-wrap' not in str(rendered)


def test_chat_panel_has_floating_scroll_to_bottom_button() -> None:
    """Кнопка «Вниз» живёт в контейнере ленты и подписана i18n-ключом."""
    assert _find_custom(chat_view(), 'data-transcript-action') is not None
    stage = _working_stage()
    button = _find_custom(stage, 'data-transcript-action')
    transcript = _find_custom(stage, 'data-transcript')
    stage_parents = _parent_map(stage)
    region = stage_parents[id(transcript)]

    props = str(button.render().get('props', []))
    assert 'chat.activity.scroll_to_bottom' in props
    assert '36px' in props
    # Кнопка и лента — соседи в одном relative-контейнере: кнопка не часть скролла.
    assert stage_parents[id(button)] is region
    assert region is not transcript
    assert _style_literal(region, 'position') == 'relative'
    assert _style_literal(region, 'display') == 'flex'
    assert _style_literal(region, 'flexDirection') == 'column'
    assert _style_literal(region, 'flex') == '1'
    assert _style_literal(region, 'minHeight') == '0'
    assert _style_literal(region, 'width') == '100%'
    assert all(node is not button for node in _iter_components(transcript))
    # Нижний резерв позволяет проскроллить последний контент выше кнопки.
    assert _style_literal(transcript, 'paddingBottom') == f'calc({SIZES.touch_min} + {SPACE.gap_sm})'


def test_scroll_button_visibility_is_css_only() -> None:
    """Видимость включает атрибут ленты через CSS-соседа, без рендер-состояния."""
    css = _MOTION_CSS.read_text(encoding='utf-8')

    assert '[data-transcript][data-unpinned="true"] ~ [data-transcript-action="bottom"]' in css
    assert 'bottom: var(--sis-space-sm);' in css
    # Кнопка больше не отсчитывается от высоты дока и композера.
    assert '--sis-composer-offset' not in css
