"""Сборка памяти: включённый LLM-extractor валит старт, baseline — только при выключенном флаге."""

from __future__ import annotations

import pytest

from src.agent_core.models.errors import ProviderConfigError
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.bootstrap.factories import assembly
from src.infrastructure.config import MemoryConfig
from tests.support.container import build_test_container


def _broken_model(**_kwargs: object) -> None:
    """Сымитировать несобираемую чат-модель."""
    raise ProviderConfigError('профиль default_provider сломан')


def test_disabled_llm_extractor_uses_deterministic_baseline() -> None:
    """Выключенный флаг — штатный детерминированный режим без обращения к LLM."""
    extractor = assembly._memory_extractor(MemoryConfig())

    assert isinstance(extractor, DeterministicMemoryExtractor)


def test_enabled_llm_extractor_fails_with_actionable_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка сборки модели не подменяется baseline и называет тип и что проверить."""
    monkeypatch.setattr(assembly, 'get_chat_model', _broken_model)
    config = MemoryConfig(llm_extractor_enabled=True, write_enabled=True)

    with pytest.raises(RuntimeError) as exc_info:
        assembly._memory_extractor(config)

    message = str(exc_info.value)
    assert 'llm_extractor_enabled' in message
    assert 'ProviderConfigError' in message
    assert 'config/llm.toml' in message
    assert isinstance(exc_info.value.__cause__, ProviderConfigError)


def test_container_start_fails_when_llm_extractor_cannot_be_built(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старт контейнера падает, а не уходит в тихий baseline памяти."""
    enabled = MemoryConfig(llm_extractor_enabled=True, write_enabled=True)
    monkeypatch.setattr(assembly.MemoryConfig, 'load', lambda: enabled)
    monkeypatch.setattr(assembly, 'get_chat_model', _broken_model)

    with pytest.raises(RuntimeError, match='чат-модель не собрана'):
        build_test_container()
