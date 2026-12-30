"""Безопасный разбор fenced plotly-блоков ответа ассистента.

Формат: fenced code block с info-string `plotly` и JSON-объектом
`{"data": [...], "layout": {...}}`. Пропускаются только JSON-примитивы:
конечные числа, строки без разметки и внешних ссылок, списки и объекты без
запрещённых ключей. Невалидный, слишком большой или лишний блок остаётся
в markdown как обычный код, чтобы интерфейс не рисовал непроверенную фигуру.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

__all__ = [
    'MAX_CHARTS_PER_MESSAGE',
    'MAX_CHART_SPEC_CHARS',
    'PLOTLY_FENCE_LANGUAGE',
    'extract_plotly_charts',
    'sanitize_plotly_chart',
    'strip_plotly_blocks_streaming',
]

PLOTLY_FENCE_LANGUAGE = 'plotly'
MAX_CHART_SPEC_CHARS = 48_000
MAX_CHARTS_PER_MESSAGE = 4

#: Пределы одной фигуры: трейсы, вложенность JSON и длина строки подписи.
MAX_TRACES_PER_CHART = 12
MAX_CHART_DEPTH = 6
MAX_STRING_LENGTH = 2_000

_MIN_HEIGHT = 200
_MAX_HEIGHT = 800

_TRACE_TYPES: frozenset[str] = frozenset({'scatter', 'bar', 'pie', 'histogram', 'box', 'heatmap', 'violin'})
_TRACE_ALIASES: dict[str, str] = {'line': 'scatter', 'area': 'scatter'}

#: Ключи, которые могут подгрузить внешний ресурс или подменить тему/карту.
_DENIED_KEYS: frozenset[str] = frozenset(
    {
        'images',
        'image',
        'backgroundimage',
        'mapbox',
        'map',
        'geo',
        'template',
        'geojson',
        'topojsonurl',
        'source',
        'src',
        'sourcetype',
        'href',
        'url',
        'link',
    }
)

#: Подстроки, недопустимые в любой строке фигуры (разметка и внешние ссылки).
_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = ('<', '>', '//', 'javascript:', 'data:', 'vbscript:')

#: Известные ключи layout: остальные отбрасываются, а опасные уже в denylist.
_LAYOUT_KEYS: frozenset[str] = frozenset(
    {
        'title',
        'xaxis',
        'yaxis',
        'xaxis2',
        'yaxis2',
        'xaxis3',
        'yaxis3',
        'showlegend',
        'legend',
        'margin',
        'height',
        'autosize',
        'barmode',
        'bargap',
        'bargroupgap',
        'barnorm',
        'font',
        'paper_bgcolor',
        'plot_bgcolor',
        'hovermode',
        'dragmode',
        'annotations',
        'shapes',
        'coloraxis',
        'uniformtext',
        'separators',
        'polar',
    }
)

_FENCE_RE = re.compile(
    r'^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[ \t]*plotly[ \t]*\r?\n'
    r'(?P<body>.*?)'
    r'^[ \t]{0,3}(?P=fence)[ \t]*\r?(?:\n|\Z)',
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_UNCLOSED_OPEN_RE = re.compile(
    r'^[ \t]{0,3}(?:`{3,}|~{3,})[ \t]*plotly\b',
    re.IGNORECASE | re.MULTILINE,
)


class _InvalidChartError(Exception):
    """Фигура нарушает структуру или правила безопасности."""


def _validate_string(value: str) -> str:
    """Отклонить строку длиннее лимита или с разметкой/внешней ссылкой."""
    if len(value) > MAX_STRING_LENGTH:
        raise _InvalidChartError
    lowered = value.lower()
    if any(token in lowered for token in _FORBIDDEN_SUBSTRINGS):
        raise _InvalidChartError
    return value


def _sanitize_number(value: int | float) -> int | float:
    """Пропустить только конечное число."""
    if isinstance(value, float) and not math.isfinite(value):
        raise _InvalidChartError
    return value


def _sanitize_mapping(value: dict[Any, Any], depth: int) -> dict[str, Any]:
    """Скопировать объект, отклонив denylist-ключи и нестроковые имена."""
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise _InvalidChartError
        if key.lower() in _DENIED_KEYS:
            raise _InvalidChartError
        cleaned[_validate_string(key)] = _sanitize_value(item, depth + 1)
    return cleaned


def _sanitize_value(value: object, depth: int) -> Any:
    """Рекурсивно скопировать JSON-примитивы, отбросив всё остальное."""
    if depth > MAX_CHART_DEPTH:
        raise _InvalidChartError
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _sanitize_number(value)
    if isinstance(value, str):
        return _validate_string(value)
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return _sanitize_mapping(value, depth)
    raise _InvalidChartError


def _clamp_height(value: object) -> int | float | None:
    """Ограничить высоту графика диапазоном 200..800; bool числом не считается."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return max(_MIN_HEIGHT, min(_MAX_HEIGHT, value))


def _sanitize_traces(raw: object) -> list[dict[str, Any]] | None:
    """Проверить тип и количество трейсов, раскрыть алиасы line/area."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_TRACES_PER_CHART:
        return None
    traces: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        raw_type = entry.get('type')
        if not isinstance(raw_type, str):
            return None
        trace_type = raw_type.strip().lower()
        if trace_type not in _TRACE_TYPES and trace_type not in _TRACE_ALIASES:
            return None
        trace = dict(entry)
        if trace_type in _TRACE_ALIASES:
            trace['type'] = _TRACE_ALIASES[trace_type]
            trace['mode'] = 'lines'
            if trace_type == 'area':
                trace['fill'] = 'tozeroy'
        else:
            trace['type'] = trace_type
        traces.append(trace)
    return traces


def _sanitize_layout(raw: object) -> dict[str, Any] | None:
    """Оставить только известные ключи layout и ограничить размеры."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    layout: dict[str, Any] = {}
    for key, value in raw.items():
        if key == 'width':
            continue
        if key not in _LAYOUT_KEYS:
            continue
        if key == 'height':
            height = _clamp_height(value)
            if height is None:
                return None
            layout['height'] = height
            continue
        layout[key] = value
    return layout


def sanitize_plotly_chart(raw: object) -> dict[str, Any] | None:
    """Проверить и нормализовать JSON-фигуру графика.

    Args:
        raw: Распарсенный JSON-объект с `data` (1..12 трейсов) и
            необязательным `layout`.

    Returns:
        Новая фигура `{'data': [...], 'layout': {...}}` только с безопасными
        JSON-примитивами или `None`, если фигура отклонена целиком.
    """
    try:
        cleaned = _sanitize_value(raw, 0)
    except _InvalidChartError:
        return None
    if not isinstance(cleaned, dict):
        return None
    traces = _sanitize_traces(cleaned.get('data'))
    if traces is None:
        return None
    layout = _sanitize_layout(cleaned.get('layout'))
    if layout is None:
        return None
    return {'data': traces, 'layout': layout}


def _reject_constant(value: str) -> Any:
    """Запретить NaN/Infinity на этапе разбора JSON."""
    raise ValueError(f'недопустимая JSON-константа: {value}')


def _parse_chart(payload: str) -> dict[str, Any] | None:
    """Разобрать JSON-фигуру с отказом на NaN/Infinity."""
    try:
        parsed = json.loads(payload, parse_constant=_reject_constant)
    except TypeError, ValueError, RecursionError:
        return None
    return sanitize_plotly_chart(parsed)


def _clean_removed(text: str) -> str:
    """Убрать пустые хвосты после вырезанного блока."""
    return re.sub(r'(?:\r?\n){3,}', '\n\n', text).strip()


def extract_plotly_charts(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Вырезать валидные fenced plotly-блоки из markdown ответа.

    Невалидный, слишком большой или лишний блок (сверх лимита) остаётся
    в тексте как обычный fenced code block, чтобы содержимое ответа не
    терялось.
    """
    charts: list[dict[str, Any]] = []
    removed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal removed
        body = match.group('body').strip()
        if len(body) > MAX_CHART_SPEC_CHARS or len(charts) >= MAX_CHARTS_PER_MESSAGE:
            return match.group(0)
        chart = _parse_chart(body)
        if chart is None:
            return match.group(0)
        charts.append(chart)
        removed = True
        return ''

    result = _FENCE_RE.sub(_replace, text)
    if not removed:
        return text, []
    return _clean_removed(result), charts


def strip_plotly_blocks_streaming(text: str) -> str:
    """Убрать plotly-блоки из потокового текста: готовые и незавершённый хвост."""
    result, count = _FENCE_RE.subn('', text)
    cutoff = _UNCLOSED_OPEN_RE.search(result)
    if cutoff is not None:
        result = result[: cutoff.start()]
        count += 1
    if count == 0:
        return text
    return _clean_removed(result)
