"""Слоты памяти берутся из доменного реестра, а не из ручных копий."""

from __future__ import annotations

import re
from types import SimpleNamespace

from src.domain.memory import DEFAULT_SLOT_REGISTRY
from src.infrastructure.llm.memory_extraction import LLMMemoryExtractor


class _RecordingStructured:
    """Fake structured-output runnable, запоминающий переданные сообщения."""

    def __init__(self, result: object, captured: list[object]) -> None:
        self._result = result
        self._captured = captured

    async def ainvoke(self, messages: object) -> object:
        self._captured.append(messages)
        return self._result


class _RecordingModel:
    """Fake-модель, отдающая заранее собранный результат и сохраняющая промпт."""

    def __init__(self, result: object, captured: list[object]) -> None:
        self._result = result
        self._captured = captured

    def with_structured_output(self, schema: object) -> _RecordingStructured:
        del schema
        return _RecordingStructured(self._result, self._captured)


async def test_llm_extractor_slots_and_prompt_match_domain_registry() -> None:
    """`LLMMemoryExtractor` принимает и описывает ровно слоты доменного реестра."""
    items = [
        SimpleNamespace(
            slot_key=key,
            value='' if spec.update_mode != 'replace' else 'x',
            values=[] if spec.update_mode == 'replace' else ['a'],
            content='',
        )
        for key, spec in DEFAULT_SLOT_REGISTRY.items()
    ]
    captured: list[object] = []
    extractor = LLMMemoryExtractor(model=_RecordingModel(SimpleNamespace(items=items), captured))  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseChatModel

    extracted = await extractor.aextract('Запомни: мои предпочтения')

    assert [item.slot_key for item in extracted] == list(DEFAULT_SLOT_REGISTRY)
    assert extractor._slots == frozenset(DEFAULT_SLOT_REGISTRY)
    messages = captured[0]
    assert isinstance(messages, list)
    system_prompt = messages[0][1]
    assert isinstance(system_prompt, str)
    prompt_keys = re.findall(r'^- ([a-z_.]+):', system_prompt, flags=re.MULTILINE)
    assert prompt_keys == list(DEFAULT_SLOT_REGISTRY)
    for spec in DEFAULT_SLOT_REGISTRY.values():
        assert spec.description in system_prompt
