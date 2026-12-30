"""Блок графика ответа ассистента на `rx.plotly` без исполнения разметки.

Фигура приходит уже проверенной `charts.plotly_spec`; блок передаёт её
`data`/`layout` в `rx.plotly.cartesian` с безопасным config, а тему
подбирает сам компонент по цветовому режиму.
"""

from __future__ import annotations

from typing import Any

import reflex as rx
from plotly.graph_objs import Figure

from src.ui_reflex.i18n import t

__all__ = ['plotly_chart']


def plotly_chart(chart: Any) -> rx.Component:
    """Отрисовать sanitized-фигуру из словаря или `Var` ленты.

    Args:
        chart: Словарь `{'data': [...], 'layout': {...}}` либо `Var` элемента
            `rx.foreach` с теми же полями.

    Returns:
        Обёртка `[data-plotly-chart="true"]` с графиком Plotly.
    """
    if isinstance(chart, dict):
        # Figure-объект plotly валидирует trace-поля и падает на лишних ключах;
        # санкционированную фигуру передаём как JSON-выражение нужного типа.
        figure: Any = rx.Var.create({'data': chart.get('data') or [], 'layout': chart.get('layout') or {}})
    else:
        figure = chart
    label = t('chat.chart.aria')
    component: rx.Component = rx.plotly.cartesian(
        data=figure.to(Figure),
        layout=figure.to(dict)['layout'].to(dict),
        config={'displaylogo': False, 'responsive': True},
        use_resize_handler=True,
        style={'width': '100%', 'minHeight': '280px'},
        custom_attrs={'aria-label': label},
    )
    wrapper: rx.Component = rx.box(
        component,
        width='100%',
        custom_attrs={'data-plotly-chart': 'true', 'role': 'group', 'aria-label': label},
    )
    return wrapper
