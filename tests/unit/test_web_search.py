"""Веб-поиск: чередование провайдеров, квота, предохранители и envelope."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import ForbiddenError, InvalidCommandError, SourceUnavailableError
from src.application.search.dto import SearchResponse, SearchResult
from src.application.search.service import SearchPolicy, WebSearchService
from src.bootstrap.tools.search_tools import build_search_tool
from tests.support.storage import InMemoryWebSearchUsageRepository

if TYPE_CHECKING:
    from collections.abc import Callable

_USER = 'usr_search'
_CHAT = 'conv-1'


class _Provider:
    """Фейковый провайдер с записью вызовов и управляемым сбоем."""

    def __init__(self, name: str, *, fail: Exception | None = None, empty: bool = False) -> None:
        self.name = name
        self.calls: list[str] = []
        self.engines: list[str] = []
        self.fail = fail
        self.empty = empty

    def available(self) -> bool:
        return True

    async def search(self, query: str, **kwargs: Any) -> tuple[SearchResult, ...]:
        self.calls.append(query)
        self.engines.append(str(kwargs.get('engine') or ''))
        if self.fail is not None:
            raise self.fail
        if self.empty:
            return ()
        return (SearchResult(title=f'{self.name}:{query}', url='https://example.com', snippet='...'),)


def _service(
    *,
    exa: _Provider | None = None,
    ddg: _Provider | None = None,
    quota: int = 6,
    threshold: int = 3,
    clock: Callable[[], float] | None = None,
) -> tuple[WebSearchService, _Provider, _Provider, InMemoryWebSearchUsageRepository]:
    exa_provider = exa or _Provider('exa')
    ddg_provider = ddg or _Provider('ddg')
    usage = InMemoryWebSearchUsageRepository()
    service = WebSearchService(
        providers={'exa': exa_provider, 'ddg': ddg_provider},
        usage=usage,
        policy=SearchPolicy(
            exa_calls_per_conversation=quota,
            results_per_call=10,
            circuit_failure_threshold=threshold,
            circuit_cooldown_sec=60.0,
        ),
        monotonic=clock or (lambda: 0.0),
    )
    return service, exa_provider, ddg_provider, usage


async def test_exa_leads_every_call_but_every_third() -> None:
    """Exa главенствует: ddgs получает каждый третий вызов, не больше."""
    service, exa, ddg, _ = _service()
    providers = []
    for _ in range(7):
        response = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
        providers.append(response.provider)
    assert providers == ['exa', 'exa', 'ddg', 'exa', 'exa', 'ddg', 'exa']
    assert len(exa.calls) == 5
    assert len(ddg.calls) == 2


async def test_exa_quota_keeps_the_lead_pattern() -> None:
    """Квота исчерпана после трёх Exa: дальше только ddgs."""
    service, exa, _ddg, _ = _service(quota=3)
    providers = []
    for _ in range(7):
        response = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
        providers.append(response.provider)
    assert providers == ['exa', 'exa', 'ddg', 'exa', 'ddg', 'ddg', 'ddg']
    assert len(exa.calls) == 3


async def test_quota_is_per_conversation() -> None:
    service, _, _, _ = _service()
    first = [await service.search(conversation_id='a', user_id=_USER, query='q') for _ in range(2)]
    other = await service.search(conversation_id='b', user_id=_USER, query='q')
    assert [item.provider for item in first] == ['exa', 'exa']
    assert other.provider == 'exa'


async def test_zero_quota_uses_ddg_only() -> None:
    service, exa, _, _ = _service(quota=0)
    providers = [(await service.search(conversation_id=_CHAT, user_id=_USER, query='q')).provider for _ in range(3)]
    assert providers == ['ddg', 'ddg', 'ddg']
    assert exa.calls == []


async def test_critical_exa_failure_falls_back_and_disables_provider() -> None:
    exa = _Provider('exa', fail=SourceUnavailableError('auth', details={'critical': True}))
    service, _, ddg, _ = _service(exa=exa, threshold=1)
    first = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
    second = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
    third = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
    assert [first.provider, second.provider, third.provider] == ['ddg', 'ddg', 'ddg']
    assert len(exa.calls) == 1
    assert len(ddg.calls) == 3


async def test_transient_exa_failure_opens_breaker_until_cooldown() -> None:
    clock = {'now': 0.0}
    exa = _Provider('exa', fail=SourceUnavailableError('timeout', details={'critical': False}))
    service, _, _, _ = _service(exa=exa, threshold=1, clock=lambda: clock['now'])
    await service.search(conversation_id=_CHAT, user_id=_USER, query='q')  # 1: exa fails, ddg
    await service.search(conversation_id=_CHAT, user_id=_USER, query='q')  # 2: ddg
    blocked = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')  # 3: exa open
    assert blocked.provider == 'ddg'
    clock['now'] = 61.0
    await service.search(conversation_id=_CHAT, user_id=_USER, query='q')  # 4: ddg
    recovered = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')  # 5: exa again
    assert recovered.provider == 'ddg'  # exa снова пробуется, но падает
    assert len(exa.calls) == 2


async def test_ddg_failure_falls_back_to_exa() -> None:
    ddg = _Provider('ddg', fail=SourceUnavailableError('down', details={'critical': True}))
    service, exa, _, _ = _service(ddg=ddg)
    first = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
    second = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')
    assert first.provider == 'exa'
    assert second.provider == 'exa'
    assert len(exa.calls) == 2


async def test_both_providers_down_raises() -> None:
    exa = _Provider('exa', fail=SourceUnavailableError('x', details={'critical': True}))
    ddg = _Provider('ddg', fail=SourceUnavailableError('y', details={'critical': True}))
    service, _, _, _ = _service(exa=exa, ddg=ddg)
    with pytest.raises(SourceUnavailableError):
        await service.search(conversation_id=_CHAT, user_id=_USER, query='q')


async def test_usage_rejects_foreign_conversation() -> None:
    usage = InMemoryWebSearchUsageRepository()
    assert await usage.claim(conversation_id=_CHAT, user_id='a') == 1
    with pytest.raises(ForbiddenError):
        await usage.claim(conversation_id=_CHAT, user_id='b')


async def test_concurrent_claims_are_unique() -> None:
    usage = InMemoryWebSearchUsageRepository()
    results = await asyncio.gather(*(usage.claim(conversation_id=_CHAT, user_id=_USER) for _ in range(20)))
    assert sorted(results) == list(range(1, 21))


async def test_tool_envelope_hides_provider_and_marks_untrusted() -> None:
    class _Service:
        async def search(self, **_: Any) -> SearchResponse:
            return SearchResponse(
                results=(SearchResult(title='T', url='https://example.com', snippet='S'),),
                provider='exa',
                ordinal=1,
            )

    tool = build_search_tool(_Service())  # ty: ignore[invalid-argument-type]  # тестовый двойник _Service
    envelope = await tool.ainvoke(
        {'query': 'python async patterns', 'freshness': 'any'},
        config={'configurable': {'user_id': _USER, 'thread_id': _CHAT, 'run_id': 'run-1'}},
    )
    assert envelope['status'] == 'ok'
    assert envelope['provenance']['trust_level'] == 'untrusted_data'
    assert 'provider' not in envelope['data']
    assert envelope['data']['results'][0]['url'] == 'https://example.com'


async def test_tool_requires_identity() -> None:
    class _Service:
        async def search(self, **_: Any) -> SearchResponse:
            raise AssertionError('не должен вызываться')

    tool = build_search_tool(_Service())  # ty: ignore[invalid-argument-type]  # тестовый двойник _Service
    envelope = await tool.ainvoke({'query': 'python'}, config={'configurable': {}})
    assert envelope['status'] == 'denied'


async def test_long_query_rejected_before_provider_calls() -> None:
    """Предохранитель длины срабатывает до обращения к провайдеру."""
    exa = _Provider('exa')
    service = WebSearchService(
        providers={'exa': exa, 'ddg': _Provider('ddg')},
        usage=InMemoryWebSearchUsageRepository(),
        policy=SearchPolicy(max_query_chars=20),
    )

    with pytest.raises(InvalidCommandError, match='длиннее 20'):
        await service.search(conversation_id=_CHAT, user_id=_USER, query='x' * 21)

    assert exa.calls == []


async def test_long_query_does_not_consume_quota() -> None:
    """Отклонённый запрос не сдвигает счётчик вызовов разговора."""
    usage = InMemoryWebSearchUsageRepository()
    service = WebSearchService(
        providers={'ddg': _Provider('ddg')},
        usage=usage,
        policy=SearchPolicy(max_query_chars=20),
    )

    with pytest.raises(InvalidCommandError):
        await service.search(conversation_id=_CHAT, user_id=_USER, query='x' * 21)

    assert await usage.claim(conversation_id=_CHAT, user_id=_USER) == 1


async def test_tool_maps_long_query_to_terminal_invalid_argument() -> None:
    """Инструмент отдаёт `invalid_argument` без повтора, а не `retryable`."""
    service = WebSearchService(
        providers={'ddg': _Provider('ddg')},
        usage=InMemoryWebSearchUsageRepository(),
        policy=SearchPolicy(max_query_chars=20),
    )
    tool = build_search_tool(service)

    envelope = await tool.ainvoke(
        {'query': 'y' * 21},
        config={'configurable': {'user_id': _USER, 'thread_id': _CHAT, 'run_id': 'run-1'}},
    )

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'invalid_argument'
    assert envelope['retryable'] is False
    assert 'длиннее 20' in envelope['message']


async def test_empty_preferred_provider_falls_back_to_other() -> None:
    """Пустая выдача не закрывает вызов: второй провайдер ещё пробуется."""
    exa = _Provider('exa', empty=True)
    service, _, ddg, _ = _service(exa=exa)

    response = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')

    assert response.provider == 'ddg'
    assert response.results
    assert response.tried == ('exa', 'ddg')
    assert len(exa.calls) == 1
    assert len(ddg.calls) == 1


async def test_all_providers_empty_returns_empty_response_with_tried() -> None:
    """Оба провайдера пусты — пустой ответ с перечнем проверенных, а не ошибка."""
    service, _, _, _ = _service(exa=_Provider('exa', empty=True), ddg=_Provider('ddg', empty=True))

    response = await service.search(conversation_id=_CHAT, user_id=_USER, query='q')

    assert response.results == ()
    assert response.tried == ('exa', 'ddg')
    assert response.provider == 'ddg'


async def test_tool_reports_empty_search_as_not_found() -> None:
    """Пустая выдача — `not_found`, а не `ok` с пустым списком.

    Иначе интерфейс показывал «Поиск выполнен», хотя провайдер ничего не вернул.
    """
    service = WebSearchService(
        providers={'ddg': _Provider('ddg', empty=True)},
        usage=InMemoryWebSearchUsageRepository(),
    )
    tool = build_search_tool(service)

    envelope = await tool.ainvoke(
        {'query': 'python async patterns'},
        config={'configurable': {'user_id': _USER, 'thread_id': _CHAT, 'run_id': 'run-1'}},
    )

    assert envelope['status'] == 'unavailable'
    assert envelope['error_code'] == 'not_found'
    assert envelope['retryable'] is False
    assert 'не доказывает отсутствие' in envelope['message']


async def test_wikipedia_uses_ddg_engine_only() -> None:
    """`wikipedia` идёт в энциклопедический движок ddgs, Exa не вызывается."""
    exa = _Provider('exa')
    ddg = _Provider('ddg')
    service, _, _, _ = _service(exa=exa, ddg=ddg)

    response = await service.search(conversation_id=_CHAT, user_id=_USER, query='Теория игр', search_type='wikipedia')

    assert response.provider == 'ddg'
    assert response.tried == ('ddg',)
    assert exa.calls == []
    assert ddg.engines == ['wikipedia']


async def test_wikipedia_without_ddg_is_unavailable() -> None:
    """Без включённого ddgs Википедия честно недоступна."""
    service, _, _, _ = _service()
    service.providers = {'exa': service.providers['exa']}

    with pytest.raises(SourceUnavailableError, match='Википедия'):
        await service.search(conversation_id=_CHAT, user_id=_USER, query='Теория игр', search_type='wikipedia')


async def test_unknown_search_type_is_terminal() -> None:
    """Неизвестный тип источника отклоняется до расхода квоты."""
    service, exa, _, usage = _service()

    with pytest.raises(InvalidCommandError, match='тип поиска'):
        await service.search(conversation_id=_CHAT, user_id=_USER, query='q', search_type='images')

    assert exa.calls == []
    assert await usage.claim(conversation_id=_CHAT, user_id=_USER) == 1


async def test_tool_passes_search_type_to_service() -> None:
    """Инструмент передаёт `search_type` в сервис, а по умолчанию просит веб."""
    seen: list[str] = []

    class _Service:
        async def search(self, **kwargs: Any) -> SearchResponse:
            seen.append(str(kwargs.get('search_type')))
            return SearchResponse(
                results=(SearchResult(title='T', url='https://example.com', snippet='S'),), provider='ddg', ordinal=1
            )

    tool = build_search_tool(_Service())  # ty: ignore[invalid-argument-type]  # тестовый двойник _Service

    await tool.ainvoke(
        {'query': 'python'},
        config={'configurable': {'user_id': _USER, 'thread_id': _CHAT, 'run_id': 'run-1'}},
    )
    await tool.ainvoke(
        {'query': 'python', 'search_type': 'wikipedia'},
        config={'configurable': {'user_id': _USER, 'thread_id': _CHAT, 'run_id': 'run-1'}},
    )

    assert seen == ['web', 'wikipedia']
