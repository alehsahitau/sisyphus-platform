"""Отзыв пользовательского LLM-провайдера: кэш графов не переживает выключение.

Инвариант: кэшированная возможность не переживает отзыва. Инвалидация в
`UserLLMProviderService` действует только в процессе, где вызван сценарий, а
run-worker держит свой кэш графов. Поэтому перед выдачей кэшированного графа
состояние провайдера (владение, `enabled`, глобальная политика) перечитывается
по первичному ключу, а выключенный провайдер даёт типизированный отказ без
молчаливой подмены модели.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast

import pytest

from src.agent_core.registry import AgentRegistry
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.application.errors import InvalidCommandError
from src.application.llm.dto import (
    AddUserLLMProviderCommand,
    DeleteUserLLMProviderCommand,
    SetUserLLMProviderEnabledCommand,
)
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.service import UserMCPPolicy
from src.application.secrets.run_context import set_run_secret_access
from src.application.shared.dto import SelectionRequest
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories import assembly as assembly_module
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secrets_vault import SecretScope
from tests.support.container import build_test_container
from tests.support.secrets import bind_test_run_secrets, build_test_secrets_service, save_test_secret
from tests.support.storage import InMemoryUserLLMProviderRepository

if TYPE_CHECKING:
    from src.application.secrets.service import UserSecretsService

_NOW = datetime(2026, 11, 8, tzinfo=UTC)
_USER = 'usr_revoke'
_AGENT = ASSISTANT_SPEC.name
_PROVIDER = 'opencode'
_MODEL = 'glm-5.3'
_KEY = 'sk-test-secret-key'


class _MCPCatalog:
    """MCP-каталог выключен: сценарий проверяет LLM-провайдера, а не инструменты."""

    policy = UserMCPPolicy(enabled=False)

    async def exposed_tools(self, user_id: str) -> list[Any]:
        return []

    def revision_for(self, exposed: list[Any]) -> str:
        return ''

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        return False


class _CountingRepository:
    """Обёртка каталога: считает чтения по PK, остальное делегирует."""

    def __init__(self, inner: InMemoryUserLLMProviderRepository) -> None:
        self._inner = inner
        self.reads = 0

    async def get(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        self.reads += 1
        return await self._inner.get(user_id=user_id, provider_id=provider_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _entity(*, enabled: bool) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id=_PROVIDER,
        user_id=_USER,
        label='OpenCode Zen',
        base_url='https://opencode.ai/zen/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model=_MODEL,
        models=(_MODEL,),
        enabled=enabled,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _command() -> AddUserLLMProviderCommand:
    return AddUserLLMProviderCommand(
        user_id=_USER,
        label='OpenCode Zen',
        base_url='https://opencode.ai/zen/v1',
        compatibility='openai_chat',
        default_model=_MODEL,
        models=(_MODEL,),
    )


def _llm_service(
    repo: Any,
    *,
    policy_enabled: bool = True,
    invalidate: Any = None,
) -> UserLLMProviderService:
    return UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=policy_enabled),
        clock=lambda: _NOW,
        id_factory=lambda: _PROVIDER,
        builtin_models={'ollama': 'qwen3:8b'},
        invalidate=invalidate,
    )


def _agent_provider(llm: UserLLMProviderService, secrets: UserSecretsService | None = None) -> UserAgentProvider:
    return UserAgentProvider(
        registry=AgentRegistry([ASSISTANT_SPEC]),
        service=cast('Any', _MCPCatalog()),
        secrets=secrets,
        user_llm=llm,
        builtin_providers=frozenset({'ollama'}),
    )


async def _keyed_provider(llm: UserLLMProviderService) -> UserAgentProvider:
    """Собрать провайдер с сохранённым в тестовом Vault ключом пользователя."""
    secrets = build_test_secrets_service()
    await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key(_PROVIDER),
        value=_KEY,
        allowed_hosts=('opencode.ai',),
    )
    return _agent_provider(llm, secrets)


class _PeerCache:
    """Кэш «второго процесса»: инвалидация из UI не чистит кэш worker'а."""

    def __init__(self) -> None:
        self.provider: UserAgentProvider | None = None

    def invalidate(self, user_id: str) -> None:
        if self.provider is not None:
            self.provider.invalidate(user_id)


def _patch_build(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Подменить компиляцию графа и сборку клиента: тест про кэш, а не про LLM."""
    built: list[Any] = []

    async def _fake_build(spec: Any, **kwargs: Any) -> Any:
        built.append(spec)
        return ('graph', spec)

    def _fake_model(entity: UserLLMProvider, *, model: str, api_key: str) -> Any:
        return ('model', entity.provider_id, model)

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    monkeypatch.setattr('src.infrastructure.llm.build_user_chat_model', _fake_model)
    return built


async def test_cached_graph_does_not_survive_disable_in_other_process(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Выключение через UI-процесс отзывает граф, закэшированный worker'ом."""
    built = _patch_build(monkeypatch)
    peers = _PeerCache()
    llm = _llm_service(
        _CountingRepository(InMemoryUserLLMProviderRepository()),
        invalidate=peers.invalidate,
    )
    executor = await _keyed_provider(llm)
    peers.provider = await _keyed_provider(llm)
    await llm.add(_command())

    first = await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert len(built) == 1

    await llm.set_enabled(SetUserLLMProviderEnabledCommand(user_id=_USER, provider_id=_PROVIDER, enabled=False))
    assert peers.provider._entries == {}, 'инвалидация должна была очистить кэш второго процесса'
    assert executor._entries, 'кэш worker-процесса не получает межпроцессной инвалидации'

    with caplog.at_level(logging.WARNING), pytest.raises(InvalidCommandError, match='выключен'):
        await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)

    assert len(built) == 1, 'отказ не должен превращаться в молчаливую пересборку'
    assert any(
        record.getMessage() == 'отозванный провайдер не допущен к исполнению'
        and getattr(record, 'stage', '') == 'cache_hit'
        for record in caplog.records
    )
    assert first is not None


async def test_deleted_provider_does_not_serve_cached_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """Удаление провайдера тоже отзывает уже собранный граф."""
    built = _patch_build(monkeypatch)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    executor = await _keyed_provider(llm)
    await llm.add(_command())
    await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)

    await llm.delete(DeleteUserLLMProviderCommand(user_id=_USER, provider_id=_PROVIDER))

    with pytest.raises(InvalidCommandError, match='не найден'):
        await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert len(built) == 1


async def test_revocation_during_build_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отзыв во время сборки не публикует и не отдаёт устаревший граф."""
    built: list[Any] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_build(spec: Any, **kwargs: Any) -> Any:
        built.append(spec)
        started.set()
        await release.wait()
        return ('graph', spec)

    def _fake_model(entity: UserLLMProvider, *, model: str, api_key: str) -> Any:
        return ('model', entity.provider_id, model)

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _slow_build)
    monkeypatch.setattr('src.infrastructure.llm.build_user_chat_model', _fake_model)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    executor = await _keyed_provider(llm)
    await llm.add(_command())

    pending = asyncio.create_task(executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL))
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        await llm.set_enabled(SetUserLLMProviderEnabledCommand(user_id=_USER, provider_id=_PROVIDER, enabled=False))
    finally:
        release.set()

    with pytest.raises(InvalidCommandError, match='выключен'):
        await pending
    assert executor._entries == {}, 'устаревший граф не должен попасть в кэш'
    assert len(built) == 1


async def test_disabled_global_policy_blocks_saved_enabled_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Конфигурационный запрет сильнее сохранённой записи и читается до владения."""
    _patch_build(monkeypatch)
    repo = _CountingRepository(InMemoryUserLLMProviderRepository())
    await repo.create(_entity(enabled=True))
    executor = _agent_provider(_llm_service(repo, policy_enabled=False))

    with pytest.raises(InvalidCommandError, match='выключены'):
        await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert repo.reads == 0, 'глобальный флаг проверяется до чтения провайдера'


async def test_catalog_hides_user_models_when_policy_disabled() -> None:
    """Выключенный глобальный флаг убирает пользовательские модели из селектора."""
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_entity(enabled=True))
    builtin = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        builtin_models={'ollama': 'qwen3:8b'},
    )
    disabled = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=False),
        builtin_models={'ollama': 'qwen3:8b'},
    )

    assert [option.id for option in await builtin.catalog(user_id=_USER)] == [
        'ollama:qwen3:8b',
        f'{_PROVIDER}:{_MODEL}',
    ]
    assert [option.id for option in await disabled.catalog(user_id=_USER)] == ['ollama:qwen3:8b']


async def test_enabled_provider_cache_hit_and_rebuild_stay_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Горячий путь не сломан: включённый провайдер отдаётся из кэша и пересобирается."""
    built = _patch_build(monkeypatch)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    executor = await _keyed_provider(llm)
    await llm.add(_command())

    first = await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    second = await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert first is second
    assert len(built) == 1

    executor.invalidate(_USER)
    third = await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert third is not first
    assert len(built) == 2


async def test_cached_provider_is_not_served_to_another_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужой провайдер не исполним даже при совпадении идентификатора модели."""
    built = _patch_build(monkeypatch)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    executor = await _keyed_provider(llm)
    await llm.add(_command())
    await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)

    with pytest.raises(InvalidCommandError, match='не найден'):
        await executor.resolve(_AGENT, 'usr_other', provider=_PROVIDER, model=_MODEL)
    assert len(built) == 1


async def test_builtin_provider_cache_hit_needs_no_catalog_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Встроенный провайдер не имеет записи в каталоге: лишних чтений нет."""
    _patch_build(monkeypatch)
    repo = _CountingRepository(InMemoryUserLLMProviderRepository())
    executor = _agent_provider(_llm_service(repo))

    first = await executor.resolve(_AGENT, _USER, provider='ollama', model='qwen3:8b')
    second = await executor.resolve(_AGENT, _USER, provider='ollama', model='qwen3:8b')

    assert first is second
    assert repo.reads == 0


class _StubLLMConfig:
    """Минимальный `LLMConfig` для проверки проводки composition root."""

    default_provider = 'ollama'
    custom: ClassVar[dict[str, Any]] = {}
    user_providers = SimpleNamespace(enabled=False, max_per_user=10)
    server_provider = SimpleNamespace(
        enabled=False,
        label='Server provider',
        base_url='',
        model='',
        api_key_value='',
        models_timeout_sec=5.0,
        models_ttl_sec=300.0,
    )

    def provider_names(self) -> tuple[str, ...]:
        return ('ollama',)

    def profile(self, name: str) -> Any:
        return SimpleNamespace(model='qwen3:8b')

    @classmethod
    def load(cls) -> _StubLLMConfig:
        return cls()


def test_composition_root_passes_user_provider_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Селектор получает глобальный флаг, а не дефолт `True`."""
    monkeypatch.setattr(assembly_module, 'LLMConfig', _StubLLMConfig)
    container = build_test_container(registry=AgentRegistry([]))

    with pytest.raises(ValueError, match='Недопустимый профиль'):
        container.selection_use_case.execute(SelectionRequest(modes={'model': f'{_PROVIDER}:{_MODEL}'}))


async def test_user_provider_egress_violation_blocks_before_model_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Хост base_url вне allowed_hosts секрета отклоняется до сборки модели."""
    built = _patch_build(monkeypatch)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    await llm.add(_command())
    secrets = build_test_secrets_service()
    await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key(_PROVIDER),
        value=_KEY,
        allowed_hosts=('other-provider.example',),
    )
    executor = _agent_provider(llm, secrets)

    with pytest.raises(InvalidCommandError, match='не разрешён'):
        await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
    assert built == []


async def test_user_provider_revoked_ref_fails_typed_without_model_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отозванный секрет из снимка запуска даёт типизированный отказ до сети."""
    built = _patch_build(monkeypatch)
    llm = _llm_service(_CountingRepository(InMemoryUserLLMProviderRepository()))
    await llm.add(_command())
    secrets = build_test_secrets_service()
    metadata, ref = await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key(_PROVIDER),
        value=_KEY,
        allowed_hosts=('opencode.ai',),
    )
    await secrets.revoke_secret(_USER, metadata.secret_id)
    executor = _agent_provider(llm, secrets)

    with bind_test_run_secrets(user_id=_USER, service=secrets, refs=[ref]):
        try:
            with pytest.raises(InvalidCommandError, match='Не удалось собрать модель'):
                await executor.resolve(_AGENT, _USER, provider=_PROVIDER, model=_MODEL)
        finally:
            set_run_secret_access(None)
    assert built == []
