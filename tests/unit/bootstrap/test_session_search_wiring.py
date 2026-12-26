"""Контракт регистрации `session_search` в bundles, критичности и retryable-каталоге."""

from __future__ import annotations

import tomllib
from pathlib import Path

from src.agent_core.registry import (
    ASSISTANT_ID,
    RESEARCH_ASSISTANT_ID,
    AgentRegistry,
)
from src.application.support.constants import SUPPORT_AGENT_ID
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY
from tests.support.container import build_test_container

_CONFIG_PATH = Path(__file__).resolve().parents[3] / 'config' / 'agents.toml'


def test_session_search_bundle_membership_and_criticality() -> None:
    """Инструмент есть у общего и research агентов, отсутствует у support, критичность optional."""
    assert 'session_search' in BUNDLES[ASSISTANT_ID]
    assert 'session_search' in BUNDLES[RESEARCH_ASSISTANT_ID]
    assert 'session_search' not in BUNDLES[SUPPORT_AGENT_ID]
    assert TOOL_CRITICALITY['session_search'] == 'optional'


def test_session_search_is_mounted_into_product_and_research_specs() -> None:
    """Composition root кладёт `session_search` в спеки общего и research агентов."""
    container = build_test_container(registry=AgentRegistry())

    assistant_tools = {tool.name for tool in container.registry.get_spec(ASSISTANT_ID).tools}
    research_tools = {tool.name for tool in container.registry.get_spec(RESEARCH_ASSISTANT_ID).tools}

    assert 'session_search' in assistant_tools
    assert 'session_search' in research_tools


def test_session_search_is_retryable_in_agent_config() -> None:
    """Идемпотентный read-only поиск по названию входит в allow-list ретраев."""
    data = tomllib.loads(_CONFIG_PATH.read_text(encoding='utf-8'))

    assert 'session_search' in data['capabilities']['retryable_tools']
