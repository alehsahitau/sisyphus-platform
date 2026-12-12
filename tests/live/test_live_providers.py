"""Опциональные live-проверки: запускаются только с SISYPHUS_LIVE_PROVIDERS=1.

Обычный `make check` их пропускает: тесты требуют реальный Ollama/API/Phoenix
и не должны быть источником флаки в детерминированном контуре.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.live

if os.getenv('SISYPHUS_LIVE_PROVIDERS') != '1':
    pytest.skip('live-провайдеры отключены (SISYPHUS_LIVE_PROVIDERS != 1)', allow_module_level=True)


async def test_default_provider_is_available() -> None:
    """Провайдер по умолчанию отвечает на health-check."""
    from src.agent_core.models.factory import check_provider  # noqa: PLC0415 - после skip

    health = await check_provider()

    assert health.available is True, health.detail
    assert health.model_available is not False, health.detail


async def test_named_provider_is_available() -> None:
    """Дополнительный провайдер из SISYPHUS_LIVE_PROVIDER отвечает."""
    provider = os.getenv('SISYPHUS_LIVE_PROVIDER', '').strip()
    if not provider:
        pytest.skip('SISYPHUS_LIVE_PROVIDER не задан')
    from src.agent_core.models.factory import check_provider  # noqa: PLC0415 - после skip

    health = await check_provider(provider)

    assert health.available is True, health.detail


async def test_phoenix_collector_is_healthy() -> None:
    """Phoenix `/healthz` доступен, если задан collector endpoint."""
    endpoint = os.getenv('PHOENIX_COLLECTOR_ENDPOINT', '').strip()
    if not endpoint:
        pytest.skip('PHOENIX_COLLECTOR_ENDPOINT не задан')
    import httpx  # noqa: PLC0415 - после skip

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(f'{endpoint.rstrip("/")}/healthz')

    assert response.status_code == 200
