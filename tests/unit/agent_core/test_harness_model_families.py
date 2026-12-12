"""Harness: новые семейства моделей и passback reasoning_content."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from src.agent_core.harness.middleware import _install_reasoning_passback
from src.agent_core.harness.profiles import infer_model_family, resolve_harness_section
from src.agent_core.harness.settings import ModelFamily, ReasoningMode


def test_new_model_families_resolve_to_dedicated_sections() -> None:
    """DeepSeek V4, Kimi K3 и GLM-5.3 получают свой reasoning-режим."""
    assert infer_model_family('opencode', 'deepseek-v4.1-flash') is ModelFamily.DEEPSEEK_V4
    assert infer_model_family('opencode', 'kimi-k3') is ModelFamily.KIMI_K3
    assert infer_model_family('opencode', 'glm-5.3') is ModelFamily.GLM_53
    assert resolve_harness_section('opencode', 'deepseek-v4.1-flash').reasoning_mode is ReasoningMode.REASONING_CONTENT
    assert resolve_harness_section('opencode', 'kimi-k3').think_enabled is False
    assert resolve_harness_section('opencode', 'glm-5.3').family is ModelFamily.GLM_53


def test_claude_keeps_think_tool() -> None:
    """Claude получает think-инструмент для сложных цепочек."""
    section = resolve_harness_section('opencode', 'claude-haiku-5.5')
    assert section.family is ModelFamily.CLAUDE
    assert section.think_enabled is True
    assert section.reasoning_mode is ReasoningMode.EXTENDED_THINKING


class _FakeInput:
    """Минимальный вход с одним AIMessage, несущим reasoning_content."""

    def to_messages(self) -> list[AIMessage]:
        return [AIMessage(content='', additional_kwargs={'reasoning_content': 'проверка гипотезы'})]


class _FakeModel:
    """Модель с тем же контрактом payload, что у ChatOpenAI."""

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {'messages': [{'role': 'assistant', 'content': ''}]}

    def _convert_input(self, input_: Any) -> _FakeInput:
        return _FakeInput()


def test_reasoning_content_passback_is_injected_once() -> None:
    """reasoning_content попадает в тело запроса и патч не дублируется."""
    model = _FakeModel()
    _install_reasoning_passback(model)
    first = model._get_request_payload(None)
    assert first['messages'][0]['reasoning_content'] == 'проверка гипотезы'
    marker = model._get_request_payload
    _install_reasoning_passback(model)
    assert model._get_request_payload is marker
