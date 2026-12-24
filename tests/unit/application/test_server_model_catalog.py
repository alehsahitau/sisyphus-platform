"""Каталог моделей серверного провайдера: кэш, TTL и отказ провайдера."""

from __future__ import annotations

import pytest
from tests.support.storage import InMemoryUserLLMProviderRepository

from src.application.errors import SourceUnavailableError
from src.application.llm.dto import AddUserLLMProviderCommand, ModelCapability, ModelDescriptor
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


class _DescriptorPort(_Port):
    """Порт с дескрипторами: отдаёт id и capability-метаданные."""

    def __init__(self, descriptors: tuple[ModelDescriptor, ...]) -> None:
        super().__init__(models=tuple(item.id for item in descriptors))
        self.descriptors = descriptors

    async def list_descriptors(self, *, base_url: str, api_key: str) -> tuple[ModelDescriptor, ...]:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return self.descriptors


class _Resolver:
    """Фейковый offline-резолвер capability для каталога."""

    def __init__(self, capabilities: dict[tuple[str, str], ModelCapability], *, fail: bool = False) -> None:
        self.capabilities = capabilities
        self.fail = fail
        self.calls: list[tuple[str, str, ModelCapability | None]] = []

    def resolve_offline(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
    ) -> ModelCapability:
        self.calls.append((provider, model, live))
        if self.fail:
            raise RuntimeError('resolver failed')
        return self.capabilities.get((provider, model), ModelCapability())

    async def resolve(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
        refresh: bool = False,
    ) -> ModelCapability:
        del refresh
        return self.resolve_offline(provider=provider, model=model, live=live)

    def resolve_cached(self, *, provider: str, model: str) -> ModelCapability | None:
        del provider, model
        return None


def _capability(**overrides: object) -> ModelCapability:
    data: dict[str, object] = {
        'context_window': 65_536,
        'vision': True,
        'tools': True,
        'reasoning_supported': True,
        'reasoning_levels': ('low', 'medium', 'high'),
        'reasoning_default': 'medium',
        'reasoning_toggle': True,
        'reasoning_budget': (1024, 8192),
        'reasoning_source': 'live_api',
    }
    data.update(overrides)
    return ModelCapability(**data)  # type: ignore[arg-type]


async def test_catalog_caches_descriptors_and_exposes_by_id() -> None:
    """Дескрипторы кэшируются вместе с моделями и доступны по id."""
    clock = {'now': 0.0}
    descriptor = ModelDescriptor(id='m1', capability=_capability())
    port = _DescriptorPort((descriptor, ModelDescriptor(id='m2')))
    catalog = _catalog(port, clock=clock, ttl=60.0)

    models = await catalog.models()
    cached = catalog.descriptor('m1')
    missing = catalog.descriptor('unknown')
    default = catalog.descriptor('m1')

    assert models == ('m1', 'm2')
    assert cached == descriptor
    assert missing is None
    assert default == descriptor
    assert catalog.cached_descriptors() == (descriptor, ModelDescriptor(id='m2'))


async def test_catalog_default_descriptor_before_refresh_is_unknown() -> None:
    """До загрузки `/models` дескриптор модели по умолчанию не выдумывает поля."""
    catalog = _catalog(_Port(models=('m1',)))

    descriptor = catalog.descriptor('m1')

    assert descriptor is not None
    assert descriptor.capability.context_window is None
    assert descriptor.capability.reasoning_supported is None


async def test_service_catalog_enriches_server_models_from_descriptor_cache() -> None:
    """Серверные модели в селекторе несут метаданные из кэша `/models`."""
    descriptor = ModelDescriptor(id='qwen3-vl', capability=_capability())
    port = _DescriptorPort((descriptor,))
    catalog = _catalog(port)
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        server_catalog=catalog,
    )

    options = await service.catalog(user_id='u1')

    assert [item.id for item in options] == ['server:qwen3-vl']
    option = options[0]
    assert option.brand == 'qwen'
    assert option.context_window == 65_536
    assert option.vision is True
    assert option.tools is True
    assert option.reasoning_supported is True
    assert option.reasoning_levels == ('low', 'medium', 'high')
    assert option.reasoning_default == 'medium'
    assert option.reasoning_toggle is True
    assert option.reasoning_budget == (1024, 8192)
    assert option.reasoning_source == 'live_api'
    assert port.calls == 1


async def test_service_catalog_enriches_builtin_and_user_with_resolver() -> None:
    """Offline-резолвер обогащает встроенные модели; пользовательские без данных пусты."""
    manual = _capability(
        context_window=32_768,
        vision=None,
        tools=None,
        reasoning_levels=('low', 'high'),
        reasoning_default='high',
        reasoning_source='manual',
    )
    resolver = _Resolver({('ollama', 'qwen3:8b'): manual})
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        builtin_models={'ollama': 'qwen3:8b'},
        capability_resolver=resolver,
    )
    await service.add(
        AddUserLLMProviderCommand(
            user_id='u1',
            label='Mine',
            base_url='https://example.test/v1',
            compatibility='openai_chat',
            default_model='glm-5.3',
            models=('deepseek-v4.1-flash',),
        )
    )

    options = await service.catalog(user_id='u1')
    by_id = {item.id: item for item in options}

    builtin = by_id['ollama:qwen3:8b']
    assert builtin.brand == 'qwen'
    assert builtin.context_window == 32_768
    assert builtin.vision is None
    assert builtin.reasoning_levels == ('low', 'high')
    assert builtin.reasoning_source == 'manual'

    user = (
        by_id['opencode:glm-5.3']
        if 'opencode:glm-5.3' in by_id
        else next(item for item in options if item.id.endswith(':glm-5.3'))
    )
    assert user.preferred is True
    assert user.brand == 'zhipu'
    assert user.context_window is None
    assert user.vision is None
    assert user.tools is None
    assert user.reasoning_supported is None
    assert user.reasoning_levels == ()
    assert user.reasoning_default is None
    assert user.reasoning_source == ''
    assert any(provider == 'ollama' and live is None for provider, _, live in resolver.calls)


async def test_service_catalog_passes_live_descriptor_to_resolver() -> None:
    """Для серверных моделей live-метаданные из кэша передаются резолверу."""
    live = _capability(reasoning_source='live_api')
    descriptor = ModelDescriptor(id='m1', capability=live)
    resolver = _Resolver({('server', 'm1'): _capability(reasoning_levels=('high',), reasoning_source='manual')})
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        server_catalog=_catalog(_DescriptorPort((descriptor,))),
        capability_resolver=resolver,
    )

    options = await service.catalog(user_id='u1')

    assert options[0].id == 'server:m1'
    assert options[0].reasoning_source == 'manual'
    assert options[0].reasoning_levels == ('high',)
    assert resolver.calls == [('server', 'm1', live)]


async def test_service_catalog_falls_back_when_resolver_fails() -> None:
    """Сбой резолвера не роняет селектор: опция остаётся с неизвестными полями."""
    resolver = _Resolver({}, fail=True)
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        builtin_models={'ollama': 'qwen3:8b'},
        capability_resolver=resolver,
    )

    options = await service.catalog(user_id='u1')

    assert [item.id for item in options] == ['ollama:qwen3:8b']
    assert options[0].brand == 'qwen'
    assert options[0].reasoning_supported is None
    assert options[0].reasoning_source == ''


async def test_service_resolve_capability_uses_resolver_and_falls_back() -> None:
    """Фасад приёма хода использует единый резолвер и не роняет ход при сбое."""
    capability = ModelCapability(
        context_window=8192,
        reasoning_supported=True,
        reasoning_levels=('low', 'high'),
        reasoning_source='manual',
    )

    class _AsyncResolver(_Resolver):
        async def resolve(
            self,
            *,
            provider: str,
            model: str,
            live: ModelCapability | None = None,
            refresh: bool = False,
        ) -> ModelCapability:
            del refresh
            return self.resolve_offline(provider=provider, model=model, live=live)

    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        capability_resolver=_AsyncResolver({('ollama', 'qwen3:8b'): capability}),
    )
    failing = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        capability_resolver=_Resolver({}, fail=True),
    )

    resolved = await service.resolve_capability(provider='ollama', model='qwen3:8b')
    offline = service.resolve_capability_offline(provider='ollama', model='qwen3:8b')
    fallback = await failing.resolve_capability(provider='ollama', model='qwen3:8b')

    assert resolved == offline == capability
    assert fallback.reasoning_supported is None
    assert fallback.reasoning_source == ''


async def test_service_resolve_capability_passes_cached_server_descriptor() -> None:
    """`resolve_capability` серверной модели передаёт live-дескриптор каталога без сети."""
    live = _capability()
    catalog = _catalog(_DescriptorPort((ModelDescriptor(id='m1', capability=live),)))
    await catalog.models()
    resolver = _Resolver({('server', 'm1'): live})
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        server_catalog=catalog,
        capability_resolver=resolver,
    )

    resolved = await service.resolve_capability(provider='server', model='m1')
    offline = service.resolve_capability_offline(provider='server', model='m1')

    assert resolved == offline == live
    assert resolver.calls == [('server', 'm1', live), ('server', 'm1', live)]


async def test_service_catalog_uses_live_resolver_for_builtin_models() -> None:
    """Каталог встроенной модели берёт live `/models`/`/api/show` через resolve."""
    live = _capability(reasoning_levels=('low', 'medium'), reasoning_source='live_api')
    offline = _capability(reasoning_levels=('high',), reasoning_source='manual')

    class _SplitResolver(_Resolver):
        async def resolve(
            self,
            *,
            provider: str,
            model: str,
            live: ModelCapability | None = None,
            refresh: bool = False,
        ) -> ModelCapability:
            del provider, model, live, refresh
            return live_cap

        def resolve_offline(
            self,
            *,
            provider: str,
            model: str,
            live: ModelCapability | None = None,
        ) -> ModelCapability:
            del provider, model, live
            return offline

    live_cap = live
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        builtin_models={'ollama': 'qwen3:8b'},
        capability_resolver=_SplitResolver({}),
    )

    options = await service.catalog(user_id='u1')

    assert [option.id for option in options] == ['ollama:qwen3:8b']
    assert options[0].reasoning_levels == ('low', 'medium')
    assert options[0].reasoning_source == 'live_api'
