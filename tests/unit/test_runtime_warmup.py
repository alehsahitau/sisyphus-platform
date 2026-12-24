"""Тесты прогрева runtime worker'а: изоляция ошибок и необязательность прогрева."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.models.errors import UnknownProviderError
from src.agent_core.models.providers import preload_integrations
from src.agent_core.models.settings import ProviderKind
from src.bootstrap.entrypoints import runtime_warmup

if TYPE_CHECKING:
    import pytest


class _Registry:
    """Реестр с управляемым сбоем сборки одного агента."""

    def __init__(self, *, failing: str | None = None) -> None:
        self.failing = failing
        self.calls: list[str] = []

    def names(self) -> tuple[str, ...]:
        """Вернуть двух агентов в порядке прогрева."""
        return ('first', 'second')

    def warmup_names(self) -> tuple[str, ...]:
        """Вернуть имена, которые прогреваются общим checkpointer'ом."""
        return self.names()

    async def get_handle(self, name: str) -> Any:
        """Собрать агента либо упасть на выбранном имени."""
        self.calls.append(name)
        if name == self.failing:
            raise RuntimeError('provider is not configured')
        return object()


async def test_warm_runtime_continues_after_agent_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Несобранная спека не отменяет прогрев остальных агентов."""
    monkeypatch.setattr(runtime_warmup, 'preload_integrations', lambda: ('langchain_openai',))
    registry = _Registry(failing='first')

    with caplog.at_level(logging.ERROR):
        await runtime_warmup.warm_runtime(cast('Any', SimpleNamespace(registry=registry)))

    assert registry.calls == ['first', 'second']
    failed = [record for record in caplog.records if record.getMessage() == 'runtime: агент не прогрет']
    assert len(failed) == 1
    assert failed[0].levelno == logging.ERROR


async def test_warm_runtime_survives_preload_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой импорта SDK не мешает собрать графы и не роняет старт worker'а."""
    monkeypatch.setattr(
        runtime_warmup,
        'preload_integrations',
        lambda: (_ for _ in ()).throw(ImportError('boom')),
    )
    registry = _Registry()

    await runtime_warmup.warm_runtime(cast('Any', SimpleNamespace(registry=registry)))

    assert registry.calls == ['first', 'second']


def test_preload_integrations_imports_only_configured_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Модули берутся из профилей конфига; один битый профиль не отменяет остальные."""
    imported: list[str] = []

    def _fake_import(name: str) -> Any:
        imported.append(name)
        return SimpleNamespace()

    def _profile(name: str) -> Any:
        if name == 'broken':
            raise UnknownProviderError(name, ('ollama', 'gateway'))
        return SimpleNamespace(
            provider_kind={'ollama': ProviderKind.OLLAMA, 'gateway': ProviderKind.OPENAI_COMPATIBLE}[name]
        )

    config = SimpleNamespace(
        provider_names=lambda: ('ollama', 'broken', 'gateway'),
        profile=_profile,
    )
    monkeypatch.setattr('importlib.import_module', _fake_import)

    assert preload_integrations(cast('Any', config)) == ('langchain_ollama', 'langchain_openai')
    assert imported == ['langchain_ollama', 'langchain_openai']
