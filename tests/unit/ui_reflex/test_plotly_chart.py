"""Plotly-графики в ответе ассистента: разбор, санитайзинг и рендер.

Контракт: fenced-блок ```plotly с JSON figure вырезается из markdown только
после проверки; невалидный или опасный блок остаётся кодом, валидный
показывается через `rx.plotly.cartesian` с безопасным config.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import reflex as rx

from src.ui_reflex.blocks.charts import plotly_chart
from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.charts.plotly_spec import (
    MAX_CHART_SPEC_CHARS,
    MAX_CHARTS_PER_MESSAGE,
    extract_plotly_charts,
    sanitize_plotly_chart,
    strip_plotly_blocks_streaming,
)
from src.ui_reflex.chat.share_state import normalize_share_messages
from src.ui_reflex.chat.wire import normalize_timeline_citations, split_streaming_timeline

if TYPE_CHECKING:
    from collections.abc import Iterator

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')

_CHART: dict[str, Any] = {
    'data': [
        {'type': 'bar', 'x': ['A', 'B'], 'y': [3, 5]},
        {'type': 'scatter', 'x': [1, 2], 'y': [4, 6]},
    ],
    'layout': {'title': {'text': 'Заголовок'}},
}


def _block(payload: object) -> str:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f'```plotly\n{body}\n```'


def _iter_components(node: Any) -> Iterator[rx.Component]:
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for child in node:
            yield from _iter_components(child)


def _find_custom_attr(root: rx.Component, name: str, value: str) -> rx.Component | None:
    for node in _iter_components(root):
        attrs = getattr(node, 'custom_attrs', {}) or {}
        raw = attrs.get(name)
        if raw is not None and str(raw) == value:
            return node
    return None


def _find_plotly(root: rx.Component) -> Any:
    for node in _iter_components(root):
        if type(node).__name__ == 'PlotlyCartesian':
            return node
    return None


def _unescape(text: str) -> str:
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), text)


def _markup(component: rx.Component) -> str:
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
    return _unescape('\n'.join(chunks))


def test_extract_plotly_charts_valid_bar_and_scatter() -> None:
    """Валидный bar/scatter-график вырезается из markdown, текст остаётся."""
    # Arrange
    text = f'Сравнение навыков:\n\n{_block(_CHART)}\n\nГотово.'

    # Act
    stripped, charts = extract_plotly_charts(text)

    # Assert
    assert stripped == 'Сравнение навыков:\n\nГотово.'
    assert len(charts) == 1
    chart = charts[0]
    assert [trace['type'] for trace in chart['data']] == ['bar', 'scatter']
    assert chart['data'][0]['x'] == ['A', 'B']
    assert chart['data'][0]['y'] == [3, 5]
    assert chart['layout'] == {'title': {'text': 'Заголовок'}}


@pytest.mark.parametrize(
    'payload',
    [
        '{"data": [',
        '[1, 2, 3]',
        '{"data": [{"type": "scatter", "x": [NaN], "y": [1]}]}',
        json.dumps({'data': [{'type': 'candlestick', 'x': [1]}]}),
        json.dumps({'data': []}),
        json.dumps({'data': [{'type': 'bar', 'x': ['A'], 'y': [1]}], 'layout': {'title': {'text': 'x' * 5000}}}),
    ],
    ids=['invalid-json', 'not-object', 'nan', 'unknown-type', 'empty-data', 'too-large-string'],
)
def test_extract_plotly_charts_keeps_invalid_block_as_code(payload: str) -> None:
    """Невалидный блок не теряется: остаётся в markdown как fenced code."""
    block = _block(payload)
    text = f'До\n\n{block}\n\nПосле'

    stripped, charts = extract_plotly_charts(text)

    assert charts == []
    assert stripped == text
    assert block in stripped


def test_extract_plotly_charts_keeps_too_large_block() -> None:
    """Слишком длинный блок не парсится и остаётся обычным кодом."""
    payload = json.dumps(
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1]}], 'layout': {'title': 'x' * MAX_CHART_SPEC_CHARS}}
    )
    block = _block(payload)

    stripped, charts = extract_plotly_charts(block)

    assert len(payload) > MAX_CHART_SPEC_CHARS
    assert charts == []
    assert stripped == block


def test_sanitize_plotly_chart_rejects_non_objects_and_unknown_traces() -> None:
    assert sanitize_plotly_chart('not-an-object') is None
    assert sanitize_plotly_chart([1, 2]) is None
    assert sanitize_plotly_chart({'data': 'нет'}) is None
    assert sanitize_plotly_chart({'data': [{'type': 'bar'}], 'layout': ['нет']}) is None


def test_sanitize_converts_line_and_area_aliases() -> None:
    """Алиасы line/area превращаются в scatter с mode/fill."""
    chart = sanitize_plotly_chart(
        {
            'data': [
                {'type': 'line', 'x': [1, 2], 'y': [2, 3]},
                {'type': 'area', 'x': [1, 2], 'y': [2, 3]},
            ]
        }
    )

    assert chart is not None
    line, area = chart['data']
    assert line['type'] == 'scatter'
    assert line['mode'] == 'lines'
    assert 'fill' not in line
    assert area['type'] == 'scatter'
    assert area['mode'] == 'lines'
    assert area['fill'] == 'tozeroy'


@pytest.mark.parametrize(
    'payload',
    [
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': '<script>alert(1)</script>'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': '<b>жирный</b>'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': 'http://example.com'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': 'https://example.com'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': '//cdn.example.com/x'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': 'JavaScript:alert(1)'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'text': 'DATA:text/html;base64,AAAA'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'source': 'abc'}]},
        {'data': [{'type': 'bar', 'x': ['A'], 'y': [1], 'url': 'https://evil'}]},
        {'data': [{'type': 'scatter', 'marker': {'href': 'x'}}]},
        {'data': [{'type': 'bar', 'y': [1]}], 'layout': {'images': [{'source': 'x'}]}},
        {'data': [{'type': 'bar', 'y': [1]}], 'layout': {'mapbox': {'style': 'dark'}}},
        {'data': [{'type': 'bar', 'y': [1]}], 'layout': {'geo': {}}},
        {'data': [{'type': 'bar', 'y': [1]}], 'layout': {'template': {}}},
        {'data': [{'type': 'scatter', 'x': [float('nan')], 'y': [1]}]},
        {'data': [{'type': 'scatter', 'x': [float('inf')], 'y': [1]}]},
    ],
    ids=[
        'script',
        'html-tag',
        'http',
        'https',
        'protocol-relative',
        'javascript',
        'data-uri',
        'trace-source',
        'trace-url',
        'nested-href',
        'layout-images',
        'layout-mapbox',
        'layout-geo',
        'layout-template',
        'nan',
        'infinity',
    ],
)
def test_sanitize_rejects_unsafe_strings_and_denied_keys(payload: dict[str, Any]) -> None:
    """Разметка, внешние ссылки, denylist-ключи и NaN отклоняют весь график."""
    assert sanitize_plotly_chart(payload) is None


def test_sanitize_filters_layout_width_unknowns_and_clamps_height() -> None:
    """width и неизвестные ключи отбрасываются, height клампится 200..800."""
    chart = sanitize_plotly_chart(
        {
            'data': [{'type': 'bar', 'x': ['A'], 'y': [1]}],
            'layout': {
                'width': 1200,
                'height': 5000,
                'unknown': {'nested': 'x'},
                'title': {'text': 'ok'},
            },
            'config': {'displaylogo': True},
        }
    )

    assert chart is not None
    assert set(chart) == {'data', 'layout'}
    assert 'width' not in chart['layout']
    assert 'unknown' not in chart['layout']
    assert chart['layout']['height'] == 800
    assert chart['layout']['title'] == {'text': 'ok'}

    low = sanitize_plotly_chart({'data': [{'type': 'bar', 'y': [1]}], 'layout': {'height': 50}})
    mid = sanitize_plotly_chart({'data': [{'type': 'bar', 'y': [1]}], 'layout': {'height': 400}})
    boolean = sanitize_plotly_chart({'data': [{'type': 'bar', 'y': [1]}], 'layout': {'height': True}})

    assert low is not None
    assert low['layout']['height'] == 200
    assert mid is not None
    assert mid['layout']['height'] == 400
    assert boolean is None


def test_extract_limits_charts_per_message_and_keeps_extra_as_code() -> None:
    """Сверх лимита блок остаётся в markdown кодом, а не рендерится."""
    blocks = [_block({'data': [{'type': 'bar', 'x': [str(index)], 'y': [index]}], 'layout': {}}) for index in range(5)]
    text = '\n\n'.join(blocks)

    stripped, charts = extract_plotly_charts(text)

    assert len(charts) == MAX_CHARTS_PER_MESSAGE == 4
    assert charts[0]['data'][0]['x'] == ['0']
    assert charts[3]['data'][0]['x'] == ['3']
    assert stripped == blocks[4]


def test_strip_plotly_blocks_streaming_removes_completed_and_tail() -> None:
    """Потоковый текст скрывает готовый блок и незавершённый хвост."""
    block = _block(_CHART)

    assert strip_plotly_blocks_streaming(f'До\n\n{block}\n\nПосле') == 'До\n\nПосле'
    assert strip_plotly_blocks_streaming('До\n\n```plotly\n{"data": [') == 'До'
    assert strip_plotly_blocks_streaming('```plotly') == ''
    assert strip_plotly_blocks_streaming('обычный текст') == 'обычный текст'


def test_split_streaming_timeline_strips_plotly_blocks_from_scalar() -> None:
    """Потоковый скаляр не показывает plotly-JSON, а исходная строка цела."""
    block = _block(_CHART)
    timeline = [
        {
            'kind': 'message',
            'role': 'assistant',
            'text': f'До\n\n{block}\n\nПосле',
            'streaming': '1',
            'index': '1',
        }
    ]

    items, streaming_text, reasoning = split_streaming_timeline(timeline)

    assert streaming_text == 'До\n\nПосле'
    assert reasoning == ''
    assert items[0]['text'] == ''
    assert '```plotly' in timeline[0]['text']


def test_normalize_timeline_citations_extracts_charts_and_keeps_other_items() -> None:
    """Лента получает charts у сообщений, а служебные элементы не меняются."""
    block = _block(_CHART)
    citation = {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev2', 'status': 'confirmed'}
    timeline = [
        {'kind': 'message', 'role': 'user', 'text': 'вопрос', 'index': '0'},
        {
            'kind': 'message',
            'role': 'assistant',
            'text': f'Ответ\n\n{block}',
            'index': '1',
            'citations': [citation],
        },
        {
            'kind': 'message',
            'role': 'assistant',
            'text': f'Поток\n\n{block}',
            'streaming': '1',
            'index': '2',
        },
        {'kind': 'steps', 'run_id': 'r1', 'index': ''},
        {'kind': 'receipt', 'receipt_id': 'r1:p1', 'index': ''},
    ]

    normalized = normalize_timeline_citations(timeline)

    user, answer, stream = normalized[:3]
    assert user['text'] == 'вопрос'
    assert user['charts'] == []
    assert answer['text'] == 'Ответ'
    assert answer['charts'] == [_CHART]
    assert answer['citations'] == [citation]
    assert stream['text'] == ''
    assert stream['charts'] == []
    assert normalized[3] is timeline[3]
    assert normalized[4] is timeline[4]
    assert '```plotly' in timeline[1]['text']


def test_message_bubble_static_dict_renders_chart_and_strips_plotly_code() -> None:
    """Статический dict с блоком рисует график, а не JSON как код."""
    block = _block(_CHART)
    component = message_bubble({'role': 'assistant', 'text': f'Итог\n\n{block}'})

    chart_wrapper = _find_custom_attr(component, 'data-plotly-chart', 'true')
    charts_wrapper = _find_custom_attr(component, 'data-message-charts', 'true')

    assert chart_wrapper is not None
    assert charts_wrapper is not None
    assert _find_plotly(component) is not None
    markup = _markup(component)
    assert '```plotly' not in markup
    assert 'Итог' in markup


def test_message_bubble_user_message_never_renders_chart() -> None:
    """У вопроса plotly-блок остаётся кодом и не превращается в график."""
    component = message_bubble({'role': 'user', 'text': f'Вопрос\n\n{_block(_CHART)}'})

    assert _find_custom_attr(component, 'data-plotly-chart', 'true') is None
    assert _find_custom_attr(component, 'data-message-charts', 'true') is None
    assert _find_plotly(component) is None


def test_message_bubble_static_streaming_hides_plotly_block() -> None:
    """Потоковый статический пузырь не рисует график и не показывает JSON."""
    component = message_bubble({'role': 'assistant', 'text': f'До\n\n{_block(_CHART)}', 'streaming': '1'})

    assert _find_custom_attr(component, 'data-plotly-chart', 'true') is None
    assert _find_custom_attr(component, 'data-message-charts', 'true') is None
    assert '```plotly' not in _markup(component)


def test_message_bubble_var_item_renders_charts_from_foreach() -> None:
    """Ветка `Var` из `rx.foreach` строит график из поля `charts`."""
    item = rx.Var.create(
        {
            'kind': 'message',
            'role': 'assistant',
            'text': 'Ответ',
            'charts': [_CHART],
            'streaming': '',
            'caveat': '',
            'index': '1',
            'run_id': 'r1',
            'rating': '0',
        }
    )

    component = message_bubble(item)

    assert _find_custom_attr(component, 'data-message-charts', 'true') is not None
    assert _find_plotly(component) is not None


def test_normalize_share_messages_extracts_assistant_chart() -> None:
    """Read-only ссылка получает тот же stripped-текст и charts."""
    block = _block(_CHART)
    messages = [
        SimpleNamespace(role='user', content='Вопрос', caveat=''),
        SimpleNamespace(role='assistant', content=f'Ответ\n\n{block}', caveat=''),
        SimpleNamespace(role='assistant', content='Без графика', caveat='оговорка'),
    ]

    rows = normalize_share_messages(messages)

    assert rows[0] == {'role': 'user', 'text': 'Вопрос', 'caveat': ''}
    assert rows[1] == {'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'charts': [_CHART]}
    assert rows[2] == {'role': 'assistant', 'text': 'Без графика', 'caveat': 'оговорка'}
    json.dumps(rows)


def test_plotly_chart_uses_safe_plotly_component_without_html_or_iframe() -> None:
    """График рисует `rx.plotly.cartesian` с безопасным config и без HTML."""
    source = (Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex' / 'blocks' / 'charts.py').read_text(
        encoding='utf-8'
    )
    assert 'rx.html' not in source
    assert 'iframe' not in source
    assert 'rx.el.script' not in source
    assert 'rx.script' not in source

    component = plotly_chart(_CHART)
    plotly_node = _find_plotly(component)

    assert plotly_node is not None
    assert _find_custom_attr(component, 'data-plotly-chart', 'true') is not None
    assert 'bar' in str(plotly_node.data)
    assert 'Заголовок' in _unescape(str(plotly_node.layout))
    rendered = str(plotly_node.render())
    assert 'displaylogo' in rendered
    assert 'responsive' in rendered
    assert 'useResizeHandler:true' in rendered
    assert 'minHeight' in rendered
    assert '280px' in rendered
    assert 'aria-label' in (getattr(plotly_node, 'custom_attrs', {}) or {})
    assert not any(type(node).__name__ in {'Html', 'Iframe', 'Script'} for node in _iter_components(component))


def test_plotly_chart_accepts_var_and_foreach() -> None:
    """`plotly_chart` работает с `Var` элемента `rx.foreach`."""
    chart_var = rx.Var.create(_CHART)

    component = plotly_chart(chart_var)
    foreach_component = rx.foreach(rx.Var.create([_CHART]), plotly_chart)

    assert _find_plotly(component) is not None
    assert _find_custom_attr(component, 'data-plotly-chart', 'true') is not None
    assert foreach_component is not None
