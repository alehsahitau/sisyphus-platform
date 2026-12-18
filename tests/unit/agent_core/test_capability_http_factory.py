"""Capability-скаутинг ходит в сеть через общую HTTP-фабрику вне тестового транспорта."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from src.agent_core.models import capabilities as capabilities_module
from src.agent_core.models.capabilities import ReasoningCapabilityService
from src.agent_core.models.settings import LLMConfig, LocalProviderProfile

if TYPE_CHECKING:
    import pytest


class _FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {'capabilities': ['thinking'], 'thinking': {'values': ['low'], 'default': 'low'}}


class _FakeClient:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None

    async def request(self, method: str, url: str, *, json: dict[str, Any] | None = None) -> _FakeResponse:
        self.requests.append((method, url, json or {}))
        return _FakeResponse()


def test_service_without_test_transport_uses_shared_http_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без внедрённого транспорта клиент создаёт `create_async_http_factory`, а не напрямую."""
    fake_client = _FakeClient()
    captured: dict[str, Any] = {}

    def _factory(**kwargs: Any) -> _FakeClient:
        captured.update(kwargs)
        return fake_client

    monkeypatch.setattr(capabilities_module, 'create_async_http_factory', _factory)
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://ollama.test'),
    )
    service = ReasoningCapabilityService(config, timeout_sec=3.0)

    resolved = asyncio.run(service.resolve('ollama', 'qwen3:8b'))

    assert resolved.supported is True
    assert resolved.source == 'live_api'
    assert captured['timeout'] == 3.0
    assert fake_client.requests == [('POST', 'http://ollama.test/api/show', {'model': 'qwen3:8b'})]
