"""Каталог сервиса: app-модели разрешаются конкурентно, но в порядке каталога."""

from __future__ import annotations

import asyncio

from tests.support.storage import InMemoryUserLLMProviderRepository

from src.application.llm.catalog import ProviderCatalog
from src.application.llm.dto import ModelCapability
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.llm_resolution import ProviderConnection, ProviderSource


def _app_connection(*, provider_id: str, models: tuple[str, ...]) -> ProviderConnection:
    return ProviderConnection(
        provider_id=provider_id,
        source=ProviderSource.APP,
        label=provider_id.title(),
        base_url='https://example.test/v1',
        protocol=LLMCompatibility.OPENAI_CHAT,
        default_model=models[0],
        models=models,
        requires_api_key=False,
    )


def _user_provider() -> UserLLMProvider:
    return UserLLMProvider(
        provider_id='mine',
        user_id='u1',
        label='Mine',
        base_url='https://mine.example/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model='user-model',
        models=('user-model',),
    )


class _RecordingResolver:
    """Фейковый capability-резолвер: считает вызовы и умеет ждать одновременности."""

    def __init__(
        self,
        *,
        concurrency: int | None = None,
        windows: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self._barrier = asyncio.Barrier(concurrency) if concurrency is not None else None
        self._windows = windows or {}
        self.online_calls: list[tuple[str, str]] = []
        self.offline_calls: list[tuple[str, str]] = []

    def resolve_offline(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
    ) -> ModelCapability:
        del live
        self.offline_calls.append((provider, model))
        return ModelCapability(context_window=1, reasoning_source='manual')

    async def resolve(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
        refresh: bool = False,
    ) -> ModelCapability:
        del live, refresh
        self.online_calls.append((provider, model))
        if self._barrier is not None:
            await self._barrier.wait()
        return ModelCapability(
            context_window=self._windows.get((provider, model), 0),
            reasoning_source='live_api',
        )

    def resolve_cached(self, *, provider: str, model: str) -> ModelCapability | None:
        del provider, model
        return None


class _DuplicateModelsCatalog(ProviderCatalog):
    """Каталог, отдающий каждую модель соединения дважды."""

    async def models_for(self, connection: ProviderConnection) -> tuple[str, ...]:
        models = await super().models_for(connection)
        return (*models, *models)


async def test_service_catalog_resolves_app_models_concurrently_in_order() -> None:
    """Три app-модели ждут друг друга на барьере и сохраняют порядок каталога."""
    resolver = _RecordingResolver(
        concurrency=3,
        windows={('alpha', 'm1'): 1001, ('alpha', 'm2'): 2002, ('beta', 'm3'): 3003},
    )
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_user_provider())
    catalog = ProviderCatalog(
        app_connections=(
            _app_connection(provider_id='alpha', models=('m1', 'm2')),
            _app_connection(provider_id='beta', models=('m3',)),
            _app_connection(provider_id='server', models=('s1',)),
        ),
        user_repository=repo,
        user_providers_enabled=True,
    )
    service = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        catalog=catalog,
        capability_resolver=resolver,
    )

    # Act
    options = await asyncio.wait_for(service.catalog(user_id='u1'), timeout=1.0)

    # Assert
    assert [item.id for item in options] == [
        'alpha:m1',
        'alpha:m2',
        'beta:m3',
        'mine:user-model',
        'server:s1',
    ]
    assert [item.context_window for item in options[:3]] == [1001, 2002, 3003]
    assert set(resolver.online_calls) == {('alpha', 'm1'), ('alpha', 'm2'), ('beta', 'm3')}
    assert len(resolver.online_calls) == 3
    # Серверный профиль идёт отдельной offline-веткой, а не через онлайн-резолвер.
    assert ('server', 's1') in resolver.offline_calls


async def test_service_catalog_skips_duplicate_app_models() -> None:
    """Дубликаты моделей соединения не дают повторных вызовов и опций."""
    resolver = _RecordingResolver(windows={('alpha', 'm1'): 1001, ('alpha', 'm2'): 2002})
    catalog = _DuplicateModelsCatalog(
        app_connections=(_app_connection(provider_id='alpha', models=('m1', 'm2')),),
    )
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True),
        catalog=catalog,
        capability_resolver=resolver,
    )

    # Act
    options = await service.catalog(user_id='u1')

    # Assert
    assert [item.id for item in options] == ['alpha:m1', 'alpha:m2']
    assert len(resolver.online_calls) == 2
    assert set(resolver.online_calls) == {('alpha', 'm1'), ('alpha', 'm2')}
