"""HTTP-адаптер каталога `/models`: контракт OpenAI и классы отказа."""

from __future__ import annotations

import httpx
import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.llm.model_catalog import OpenAIModelCatalog


async def test_list_models_parses_openai_contract() -> None:
    """Ответ `{"data": [{"id": ...}]}` превращается в список без дублей."""
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen['url'] = str(request.url)
        seen['auth'] = request.headers.get('authorization', '')
        return httpx.Response(
            200,
            json={'data': [{'id': 'm2'}, {'id': 'm1'}, {'id': 'm2'}, {'object': 'model'}]},
        )

    catalog = OpenAIModelCatalog(transport=httpx.MockTransport(handler))

    models = await catalog.list_models(base_url='https://api.example.com/v1', api_key='secret')

    assert seen['url'] == 'https://api.example.com/v1/models'
    assert seen['auth'] == 'Bearer secret'
    assert models == ('m2', 'm1')


async def test_denied_key_is_critical() -> None:
    """401 означает неверный ключ: повтор бессмысленен."""
    catalog = OpenAIModelCatalog(transport=httpx.MockTransport(lambda request: httpx.Response(401, json={})))

    with pytest.raises(SourceUnavailableError) as caught:
        await catalog.list_models(base_url='https://api.example.com/v1', api_key='bad')

    assert caught.value.details['critical'] is True


async def test_server_error_is_transient() -> None:
    """5xx — временный отказ, повтор допустим."""
    catalog = OpenAIModelCatalog(transport=httpx.MockTransport(lambda request: httpx.Response(503, json={})))

    with pytest.raises(SourceUnavailableError) as caught:
        await catalog.list_models(base_url='https://api.example.com/v1', api_key='secret')

    assert caught.value.details['critical'] is False


async def test_unexpected_payload_is_reported() -> None:
    """Не тот формат ответа — честная ошибка, а не пустой список моделей."""
    catalog = OpenAIModelCatalog(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'models': []}))
    )

    with pytest.raises(SourceUnavailableError, match='каталог'):
        await catalog.list_models(base_url='https://api.example.com/v1', api_key='secret')


async def test_custom_headers_are_sent_to_catalog() -> None:
    """Каталог идёт с теми же заголовками, что и чат: шлюз требует id сессии."""
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen['session'] = request.headers.get('x-opencode-session', '')
        seen['agent'] = request.headers.get('user-agent', '')
        return httpx.Response(200, json={'data': [{'id': 'm1'}]})

    catalog = OpenAIModelCatalog(
        headers={'x-opencode-session': 'sisyphus', 'User-Agent': 'sisyphus'},
        transport=httpx.MockTransport(handler),
    )

    await catalog.list_models(base_url='https://api.example.com/v1', api_key='secret')

    assert seen == {'session': 'sisyphus', 'agent': 'sisyphus'}
