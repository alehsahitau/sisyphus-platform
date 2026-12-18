"""Сборка памяти: ошибка LLM-extractor деградирует на baseline с ERROR-логом."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.agent_core.models.errors import ProviderConfigError
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.bootstrap.factories import assembly
from src.infrastructure.config import MemoryConfig
from tests.support.container import build_test_container

if TYPE_CHECKING:
    import pytest


def _broken_model(**_kwargs: object) -> None:
    """Сымитировать несобираемую чат-модель."""
    raise ProviderConfigError('профиль default_provider сломан')


def test_disabled_llm_extractor_uses_deterministic_baseline() -> None:
    """Выключенный флаг — штатный детерминированный режим без обращения к LLM."""
    extractor = assembly._memory_extractor(MemoryConfig())

    assert isinstance(extractor, DeterministicMemoryExtractor)


def test_enabled_llm_extractor_falls_back_to_baseline_with_error_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка сборки модели не останавливает старт, а логируется ERROR и уходит в baseline."""
    monkeypatch.setattr(assembly, 'get_chat_model', _broken_model)
    config = MemoryConfig(llm_extractor_enabled=True, write_enabled=True)

    with caplog.at_level(logging.ERROR, logger=assembly._log.name):
        extractor = assembly._memory_extractor(config)

    assert isinstance(extractor, DeterministicMemoryExtractor)
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].__dict__['error_type'] == 'ProviderConfigError'
    assert 'baseline' in errors[0].getMessage()


def test_container_starts_with_baseline_when_llm_extractor_cannot_be_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Старт контейнера продолжается с детерминированным extractor'ом вместо падения."""
    enabled = MemoryConfig(llm_extractor_enabled=True, write_enabled=True)
    monkeypatch.setattr(assembly.MemoryConfig, 'load', lambda: enabled)
    monkeypatch.setattr(assembly, 'get_chat_model', _broken_model)

    container = build_test_container()

    assert isinstance(container.memory_job_service.extractor, DeterministicMemoryExtractor)
