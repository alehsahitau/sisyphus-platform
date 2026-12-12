"""Каталог моделей серверного провайдера: кэш, TTL и отказ провайдера."""

from __future__ import annotations

import pytest
from tests.support.storage import InMemoryUserLLMProviderRepository

from src.application.errors import SourceUnavailableError
from src.application.llm.server_catalog import ServerProviderCatalog
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService


class _Port:
    """Порт каталога: считает вызовы и отдаёт заданный список или ошибку."""

    def __init__(self, models: tuple[str, ...] = ('m1', 'm2'), *, fail: Exception | None = None) -> None:
        self.models = models
        self.fail = fail
        self.calls = 0

    async def list_models(self, *, base_url: str, api_key: str) -> tuple[str, ...]:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return self.models


def _catalog(port: _Port, *, clock: dict[str, float] | None = None, ttl: float = 60.0) -> ServerProviderCatalog:
    state = clock if clock is not None else {'now': 0.0}
    return ServerProviderCatalog(
        port=port,
        base_url='https://api.example.com/v1',
        api_key='secret',
        label='Zen',
        provider_id='server',
        default_model='m1',
        ttl_sec=ttl,
        clock=lambda: state['now'],
    )


async def test_models_are_cached_within_ttl() -> None:
    """Селектор не ходит в провайдера на каждое открытие: кэш живёт ttl."""
    clock = {'now': 0.0}
    port = _Port()
    catalog = _catalog(port, clock=clock, ttl=60.0)

    first = await catalog.models()
    clock['now'] = 30.0
    second = await catalog.models()

    assert first == ('m1', 'm2')
    assert second == first
    assert port.calls == 1


async def test_cache_is_refreshed_after_ttl() -> None:
    """После ttl список запрашивается снова."""
    clock = {'now': 0.0}
    port = _Port()
    catalog = _catalog(port, clock=clock, ttl=60.0)

    await catalog.models()
    clock['now'] = 61.0
    port.models = ('m3',)
    refreshed = await catalog.models()

    assert refreshed == ('m3',)
    assert port.calls == 2


async def test_provider_failure_falls_back_to_cached_or_default() -> None:
    """Недоступный каталог не ломает селектор: остаётся модель по умолчанию."""
    port = _Port(fail=SourceUnavailableError('down', details={'critical': False}))
    catalog = _catalog(port)

    models = await catalog.models()

    assert models == ('m1',)


async def test_explicit_refresh_propagates_failure() -> None:
    """Явная кнопка «Загрузить модели» сообщает причину, а не молчит."""
    port = _Port(fail=SourceUnavailableError('denied', details={'critical': True}))
    catalog = _catalog(port)

    with pytest.raises(SourceUnavailableError):
        await catalog.refresh()


async def test_service_catalog_includes_server_models() -> None:
    """Серверные модели попадают в общий селектор с префиксом провайдера."""
    catalog = _catalog(_Port(models=('m1', 'm2')))
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        server_catalog=catalog,
    )

    options = await service.catalog(user_id='u1')

    server = [item for item in options if item.id.startswith('server:')]
    assert [item.id for item in server] == ['server:m1', 'server:m2']
    assert server[0].preferred is True
    assert server[0].label == 'Zen · m1'


async def test_empty_catalog_is_not_requested_every_time() -> None:
    """Пустой `/models` тоже кэшируется: TTL считается от факта запроса."""
    clock = {'now': 0.0}
    port = _Port(models=())
    catalog = _catalog(port, clock=clock, ttl=60.0)

    first = await catalog.models()
    clock['now'] = 30.0
    second = await catalog.models()

    assert first == ('m1',)  # модель по умолчанию
    assert second == first
    assert port.calls == 1


async def test_service_does_not_duplicate_builtin_server_entry() -> None:
    """Серверная модель не дублируется, если пришла ещё и как встроенная."""
    catalog = _catalog(_Port(models=('m1', 'm2')))
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        builtin_models={'server': 'm1'},
        server_catalog=catalog,
    )

    options = await service.catalog(user_id='u1')

    assert [item.id for item in options if item.id == 'server:m1'] == ['server:m1']


def test_repr_does_not_expose_api_key() -> None:
    """Ключ провайдера не попадает в отладочный вывод каталога."""
    catalog = _catalog(_Port())

    assert 'secret' not in repr(catalog)
