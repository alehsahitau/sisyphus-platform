"""Контракты ядра: продуктовые имена и строковые события моста субагента.

Ядро не должно знать продуктовых инструментов: иначе политика ретраев и
side-effect зашивается в `agent_core` и расходится с `TOOL_CRITICALITY`.
События моста должны быть членами каталога, а не свободными строками.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.agent_core.agents.settings import AgentCapabilities
from src.application.events import EventKind
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY

_ROOT = Path(__file__).resolve().parents[2]
_SETTINGS = _ROOT / 'src/agent_core/agents/settings.py'
_SUBAGENTS = _ROOT / 'src/agent_core/agents/subagents.py'
_TOOL_SCREENING = _ROOT / 'src/agent_core/agents/middlewares/tool_screening.py'


def test_agent_settings_has_no_product_tool_names() -> None:
    """`settings.py` не содержит имён продуктовых инструментов из composition root."""
    text = _SETTINGS.read_text(encoding='utf-8')

    offenders = sorted(name for name in TOOL_CRITICALITY if name in text)

    assert offenders == [], offenders


def test_tool_screening_has_no_product_tool_names() -> None:
    """Набор наблюдаемых инструментов приходит данными, а не именами в ядре."""
    text = _TOOL_SCREENING.read_text(encoding='utf-8')

    offenders = sorted(name for name in TOOL_CRITICALITY if name in text)

    assert offenders == [], offenders


def test_new_write_tool_cannot_be_retryable() -> None:
    """Любой новый side-effect инструмент отвергается в `retryable_tools`."""
    with pytest.raises(ValidationError):
        AgentCapabilities(
            retryable_tools=('brand_new_write',),
            side_effect_tools=('brand_new_write',),
        )


def test_subagent_bridge_events_are_catalogued() -> None:
    """Каждый строковый `kind` в мосте субагента — член `EventKind`."""
    text = _SUBAGENTS.read_text(encoding='utf-8')
    emitted = set(re.findall(r"emit\(\s*'([^']+)'", text))
    catalogued = {kind.value for kind in EventKind}

    assert emitted <= catalogued, sorted(emitted - catalogued)
