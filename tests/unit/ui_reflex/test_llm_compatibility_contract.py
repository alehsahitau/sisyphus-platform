"""Контракт протоколов LLM: UI берёт options/default у application-слоя."""

from __future__ import annotations

import json
from pathlib import Path

from src.application.llm.dto import DEFAULT_LLM_COMPATIBILITY, LLM_COMPATIBILITY_OPTIONS
from src.domain.llm_provider import LLMCompatibility
from src.ui_reflex.workspace.components.settings_llm import _provider_form

_ROOT = Path(__file__).resolve().parents[3]


def test_llm_compatibility_constants_derive_from_domain_enum() -> None:
    """Порядок и дефолт совпадают с `LLMCompatibility`, второго списка нет."""
    assert tuple(item.value for item in LLMCompatibility) == LLM_COMPATIBILITY_OPTIONS
    assert LLMCompatibility.OPENAI_CHAT.value == DEFAULT_LLM_COMPATIBILITY
    assert DEFAULT_LLM_COMPATIBILITY in LLM_COMPATIBILITY_OPTIONS


def test_provider_form_uses_application_compatibility_options() -> None:
    """Форма провайдера публикует те же протоколы и дефолт."""
    rendered = json.dumps(_provider_form().render(), default=str, ensure_ascii=False).replace('\\"', '"')

    for option in LLM_COMPATIBILITY_OPTIONS:
        assert option in rendered
    assert f'defaultValue:"{DEFAULT_LLM_COMPATIBILITY}"' in rendered


def test_ui_settings_do_not_redeclare_compatibility_literals() -> None:
    """Список протоколов не дублируется строками в UI-компонентах и секциях."""
    files = [
        _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'settings_llm.py',
        _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'sections' / 'settings.py',
    ]
    for path in files:
        source = path.read_text(encoding='utf-8')
        for literal in ("'openai_chat'", "'openai_responses'", "'anthropic'", "'ollama'"):
            assert literal not in source, f'{path.name}: {literal}'
