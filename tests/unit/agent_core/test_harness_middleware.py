"""Тесты harness/agents (часть старого монолита)."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.types import Command

from src.agent_core import (
    ThinkMiddleware,
)
from src.agent_core.harness import (
    THINK_TOOL_NAME,
    HarnessCompatibilityError,
    ReasoningProtocolMiddleware,
    ToolSchemaSanitizerMiddleware,
    count_turn_think_calls,
    enforce_strict_draft07_schema,
    extract_think_tags,
    sanitize_tool_schema,
)
from tests.unit.agent_core._harness_helpers import (
    _SampleQueryArgs,
    _StubToolCallRequest,
    _ToolSupportingFakeModel,
)


def test_strict_json_schema_sanitizer_and_codestral_guard() -> None:
    """Проверить нормализацию JSON Schema Draft-07 для Mistral и защиту Codestral."""
    raw_tool = StructuredTool.from_function(
        func=lambda query, filters=None: f'{query}:{filters}',
        name='list_tools',
        description='Поиск задач.',
        args_schema=_SampleQueryArgs,
    )
    sanitized = sanitize_tool_schema(raw_tool)
    assert isinstance(sanitized, StructuredTool)
    assert sanitized is not raw_tool

    openai_schema = convert_to_openai_tool(sanitized)['function']['parameters']
    assert openai_schema['additionalProperties'] is False
    assert openai_schema['properties']['filters']['additionalProperties'] is False

    # Проверяем прямую очистку словаря со `$schema` и `anyOf`:
    raw_dict_schema = {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        'type': 'object',
        'properties': {'item': {'anyOf': [{'type': 'object', 'properties': {'id': {'type': 'integer'}}}]}},
    }
    strict_dict = enforce_strict_draft07_schema(raw_dict_schema)
    assert '$schema' not in strict_dict
    assert strict_dict['additionalProperties'] is False
    assert strict_dict['properties']['item']['anyOf'][0]['additionalProperties'] is False

    # Проверяем ToolSchemaSanitizerMiddleware для Qwen3 (удаление ReAct стоп-слов) и Codestral:
    fake_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    qwen_mw = ToolSchemaSanitizerMiddleware(
        supports_tool_calling=True,
        strict_json_schema=False,
        forbid_react_stopwords=True,
    )
    req_with_stop = ModelRequest(
        model=fake_model,
        messages=[HumanMessage(content='hi')],
        tools=[raw_tool],
        model_settings={'stop': ['Observation:', 'CUSTOM_STOP']},
    )
    captured_req: list[ModelRequest[Any]] = []

    def _handler(r: ModelRequest[Any]) -> ModelResponse[Any]:
        captured_req.append(r)
        return ModelResponse(result=[AIMessage(content='done')])

    qwen_mw.wrap_model_call(req_with_stop, _handler)
    assert captured_req[0].model_settings['stop'] == ['CUSTOM_STOP']

    # Codestral в мягком режиме вырезает все инструменты:
    codestral_soft = ToolSchemaSanitizerMiddleware(supports_tool_calling=False, strict_rejection=False)
    captured_req.clear()
    codestral_soft.wrap_model_call(req_with_stop, _handler)
    assert captured_req[0].tools == []

    # Codestral в строгом режиме бросает HarnessCompatibilityError на прикладной инструмент:
    codestral_strict = ToolSchemaSanitizerMiddleware(supports_tool_calling=False, strict_rejection=True)
    with pytest.raises(HarnessCompatibilityError, match='list_tools'):
        codestral_strict.wrap_model_call(req_with_stop, _handler)


def test_reasoning_protocol_middleware_strips_think_tags_and_masks_pii() -> None:
    """Проверить извлечение `<think>`/`<thinking>` и маскирование секретов в рассуждениях."""
    raw_text = '<think>Секретный ключ sk-1234567890abcdef1234567890abcdef</think>\nИтоговый ответ консультанта.'
    clean, reasoning = extract_think_tags(raw_text)
    assert clean == 'Итоговый ответ консультанта.'
    assert 'sk-1234567890abcdef1234567890abcdef' in reasoning

    mw = ReasoningProtocolMiddleware(strip_think_tags=True, preserve_reasoning_content=True)
    fake_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    req = ModelRequest(model=fake_model, messages=[HumanMessage(content='hi')])

    resp = mw.wrap_model_call(
        req,
        lambda _: ModelResponse(result=[AIMessage(content=raw_text)]),
    )
    assert isinstance(resp, ModelResponse)
    msg = resp.result[0]
    assert isinstance(msg, AIMessage)
    assert msg.content == 'Итоговый ответ консультанта.'
    assert '<think>' not in msg.content
    assert msg.additional_kwargs['reasoning_content'] == 'Секретный ключ <API_KEY>'


async def test_think_middleware_budget_and_turn_reset() -> None:
    """Проверить работу `ThinkMiddleware`: бюджет на ход, сброс на новый `HumanMessage` и `Command`."""
    mw = ThinkMiddleware(enabled=True, max_calls_per_turn=2, max_thought_chars=50)
    assert len(mw.tools) == 1
    think_tool = mw.tools[0]
    assert think_tool.name == THINK_TOOL_NAME

    history: list[Any] = [
        HumanMessage(content='Ход 1'),
        AIMessage(content='', tool_calls=[{'name': 'think', 'args': {'thought': 'a'}, 'id': 'c1'}]),
        ToolMessage(content='ok', tool_call_id='c1', name='think'),
        AIMessage(content='', tool_calls=[{'name': 'think', 'args': {'thought': 'b'}, 'id': 'c2'}]),
        ToolMessage(content='ok', tool_call_id='c2', name='think'),
    ]
    assert count_turn_think_calls(history) == 2

    # При исчерпанном бюджете (2 из 2) инструмент `think` скрывается из ModelRequest:
    fake_model = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    req_exhausted = ModelRequest(
        model=fake_model,
        messages=history,
        tools=[think_tool],
        state={'messages': history},
    )
    seen_tools: list[list[Any]] = []

    async def _async_handler(r: ModelRequest[Any]) -> ModelResponse[Any]:
        seen_tools.append(list(r.tools))
        return ModelResponse(result=[AIMessage(content='ok')])

    await mw.awrap_model_call(req_exhausted, _async_handler)
    assert seen_tools[0] == []

    # Новый ход пользователя сбрасывает счётчик — `think` снова доступен:
    history_new_turn = [*history, HumanMessage(content='Ход 2')]
    assert count_turn_think_calls(history_new_turn) == 0
    req_fresh = ModelRequest(
        model=fake_model,
        messages=history_new_turn,
        tools=[think_tool],
        state={'messages': history_new_turn},
    )
    seen_tools.clear()
    await mw.awrap_model_call(req_fresh, _async_handler)
    assert len(seen_tools[0]) == 1

    # Проверяем перехват tool-call и возврат Command с редьюсерами:
    stub_req = _StubToolCallRequest(
        tool_call={
            'name': 'think',
            'args': {'thought': 'Проверка ключа sk-1234567890abcdef1234567890abcdef и длинного текста'},
            'id': 'call-think-1',
        }
    )

    cmd = await mw.awrap_tool_call(
        stub_req,  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
        lambda _: ToolMessage(content='fallback', tool_call_id='call-think-1'),  # ty: ignore[invalid-argument-type]  # синхронный двойник callback в тесте
    )
    assert isinstance(cmd, Command)
    assert cmd.update is not None
    assert cmd.update['think_total_call_count'] == 1
    assert cmd.update['think_character_count'] <= 50
    tool_msg = cmd.update['messages'][0]
    assert isinstance(tool_msg, ToolMessage)
    assert tool_msg.tool_call_id == 'call-think-1'
