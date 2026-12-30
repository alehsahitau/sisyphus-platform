"""Графики ответа ассистента: безопасный разбор plotly-блоков."""

from src.ui_reflex.charts.plotly_spec import (
    MAX_CHART_SPEC_CHARS,
    MAX_CHARTS_PER_MESSAGE,
    PLOTLY_FENCE_LANGUAGE,
    extract_plotly_charts,
    sanitize_plotly_chart,
    strip_plotly_blocks_streaming,
)

__all__ = [
    'MAX_CHARTS_PER_MESSAGE',
    'MAX_CHART_SPEC_CHARS',
    'PLOTLY_FENCE_LANGUAGE',
    'extract_plotly_charts',
    'sanitize_plotly_chart',
    'strip_plotly_blocks_streaming',
]
