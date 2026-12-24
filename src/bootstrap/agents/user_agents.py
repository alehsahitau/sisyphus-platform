"""Per-user скомпилированные агенты с MCP-инструментами пользователя.

Почему не в `AgentRegistry`: реестр кэширует граф по имени спека и общий для
процесса, а набор инструментов здесь зависит от пользователя и версии его
каталога. Кэш ключуется `(agent_id, user_id, provider, model, revision, hash)`
плюс поколение привязки зависимостей реестра — граф захватывает middleware
навсегда — и ограничен LRU, чтобы память не росла с числом пользователей.

Отдельный граф на пользователя выбран вместо динамического middleware:
плата — пересборка при изменении каталога; выигрыш — штатный `ToolNode`,
статический `interrupt_on` и отсутствие состояния графа.

Кэш не является разрешением: инвалидация каталога провайдеров живёт только в
процессе, где вызван сценарий, поэтому провайдер перепроверяется и перед
выдачей из кэша, и перед публикацией собранного графа.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from deepagents.middleware.skills import SkillsMiddleware

from src.agent_core.agents.factory import build_agent
from src.agent_core.mcp.policy import tool_alias
from src.agent_core.mcp.settings import MCPConfig
from src.agent_core.models.capabilities import ReasoningCapability
from src.agent_core.models.errors import ProviderConfigError
from src.application.errors import InvalidCommandError
from src.bootstrap.agents.user_skills import with_user_skills_backend
from src.bootstrap.tools.mcp_tool_search import with_mcp_tool_search
from src.bootstrap.tools.skill_tool_disclosure import DeferredToolGateMiddleware, with_deferred_skill_tools
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools, user_server_alias
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.settings import AgentSpec
    from src.agent_core.registry import AgentRegistry
    from src.agent_core.registry.registry import AgentHandle
    from src.application.llm.service import UserLLMProviderService
    from src.application.mcp.dto import ExposedMCPTool
    from src.application.mcp.ports import MCPAuditPort
    from src.application.mcp.service import UserMCPService
    from src.domain.llm_provider import UserLLMProvider
    from src.infrastructure.mcp.credentials import InMemoryMCPCredentialStore

__all__ = ['UserAgentProvider']

_log = get_logger(__name__)

#: Сколько пользовательских графов держать в памяти процесса.
_MAX_CACHED_AGENTS = 16

#: Ключ кэша: спека, владелец, провайдер, модель, ревизия каталога, хэш ключа,
#: поколение DI-привязки и отпечаток метаданных модели (смена окна/reasoning пересобирает стек).
type _CacheKey = tuple[str, str, str, str, str, str, int, str]


@dataclass(slots=True)
class _Entry:
    """Готовый граф и версия каталога, из которой он собран."""

    handle: AgentHandle
    revision: str


class UserAgentProvider:
    """Разрешает `AgentHandle` с учётом MCP-инструментов конкретного пользователя."""

    def __init__(  # noqa: PLR0913 - явный DI каталога, модели и MCP-конфига
        self,
        *,
        registry: AgentRegistry,
        service: UserMCPService,
        credentials: InMemoryMCPCredentialStore,
        audit: MCPAuditPort | None = None,
        model_builder: Callable[[str, str, str], BaseChatModel] | None = None,
        user_llm: UserLLMProviderService | None = None,
        builtin_providers: frozenset[str] = frozenset(),
        mcp_config: MCPConfig | None = None,
        max_entries: int = _MAX_CACHED_AGENTS,
        file_memory_active: bool = False,
        user_memory_backend_factory: Callable[[str], Any] | None = None,
        user_skills_active: bool = False,
        user_skills_backend_factory: Callable[[str], Any] | None = None,
    ) -> None:
        """Собрать провайдер.

        Args:
            registry: Реестр базовых спеков процесса.
            service: Каталог пользовательских MCP-серверов.
            credentials: Сессионные ключи MCP (только память).
            audit: Durable-аудит вызовов MCP (best-effort).
            model_builder: Сборка чат-модели по `(provider, model, api_key)`;
                по умолчанию используется `LLMConfig` процесса.
            user_llm: Каталог пользовательских LLM-провайдеров.
            builtin_providers: Имена провайдеров из `LLMConfig`.
            mcp_config: Конфигурация MCP процесса; при `None` загружается
                `MCPConfig.load()` на сборке графа. Единый владелец
                `user_timeout_sec` и флагов tool-search.
            max_entries: Предел кэша пользовательских графов.
            file_memory_active: Включена ли файловая память (`FileMemoryConfig.enabled`).
            user_memory_backend_factory: Фабрика per-user `BackendProtocol` с
                `/memory/`; обязательна для агентов с `capabilities.user_memory`
                при активной файловой памяти.
            user_skills_active: Активны ли пользовательские скиллы политикой.
            user_skills_backend_factory: Фабрика per-user `BackendProtocol` с
                `/skills/user/` для агентов с `capabilities.user_skills`; при
                отсутствии используется `user_memory_backend_factory`.
        """
        self._registry = registry
        self._service = service
        self._credentials = credentials
        self._audit = audit
        self._model_builder = model_builder or _default_model_builder
        self._user_llm = user_llm
        self._builtin_providers = frozenset(builtin_providers)
        self._mcp_config = mcp_config
        self._max_entries = max(1, max_entries)
        self._entries: OrderedDict[_CacheKey, _Entry] = OrderedDict()
        self._locks: dict[_CacheKey, asyncio.Lock] = {}
        self._file_memory_active = file_memory_active
        self._user_memory_backend_factory = user_memory_backend_factory
        self._user_skills_active = user_skills_active
        self._user_skills_backend_factory = user_skills_backend_factory

    async def resolve(
        self,
        agent_id: str,
        user_id: str,
        *,
        provider: str = '',
        model: str = '',
        api_key: str = '',
    ) -> AgentHandle:
        """Вернуть граф пользователя: с MCP-инструментами и выбранной моделью.

        Сбой сборки MCP не должен отменять ход: пользователь получает базового
        агента без внешних инструментов, причина остаётся в логе.
        """
        exposed: list[ExposedMCPTool] = []
        revision = ''
        base_spec = self._registry.get_spec(agent_id)
        if base_spec.capabilities.allow_user_mcp and self._service.policy.enabled and user_id:
            try:
                exposed = await self._service.exposed_tools(user_id)
                revision = self._service.revision_for(exposed) if exposed else ''
            except Exception as exc:  # noqa: BLE001 - каталог не должен блокировать чат
                _log.warning(
                    'каталог MCP пользователя недоступен',
                    extra={'agent': agent_id, 'error_type': type(exc).__name__},
                )
                exposed = []
        selected = bool(provider or model or api_key)
        requires_user_scope = self._needs_user_memory(base_spec, user_id) or self._needs_user_skills(base_spec, user_id)
        if not exposed and not selected and not requires_user_scope:
            return await self._registry.get_handle(agent_id)
        capability = await self._model_capability(base_spec=base_spec, provider=provider, model=model)
        key_hash = hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:16] if api_key else ''
        generation = self._registry.binding_generation
        capability_key = _capability_fingerprint(capability)
        key = (agent_id, user_id, provider, model, revision, key_hash, generation, capability_key)
        cached = self._entries.get(key)
        if cached is not None:
            await self._revalidate(
                key=key,
                agent_id=agent_id,
                user_id=user_id,
                provider=provider,
                stage='cache_hit',
            )
            self._entries.move_to_end(key)
            return cached.handle
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._entries.get(key)
            if cached is not None:
                await self._revalidate(
                    key=key,
                    agent_id=agent_id,
                    user_id=user_id,
                    provider=provider,
                    stage='cache_hit',
                )
                return cached.handle
            handle = await self._build(
                agent_id=agent_id,
                user_id=user_id,
                exposed=exposed,
                provider=provider,
                model=model,
                api_key=api_key,
                capability=capability,
            )
            await self._revalidate(
                key=key,
                agent_id=agent_id,
                user_id=user_id,
                provider=provider,
                stage='publish',
            )
            # Граф захватывает middleware навсегда: если deps перепривязали во
            # время сборки, handle отдаётся вызывающему, но не публикуется в кэш.
            if self._registry.binding_generation == generation:
                self._entries[key] = _Entry(handle=handle, revision=revision)
                self._entries.move_to_end(key)
                while len(self._entries) > self._max_entries:
                    evicted, _ = self._entries.popitem(last=False)
                    self._locks.pop(evicted, None)
            _log.info(
                'собран пользовательский агент',
                extra={
                    'agent': agent_id,
                    'count': len(exposed),
                    'revision': revision,
                    'provider': provider,
                    'model': model,
                    'has_user_key': bool(api_key),
                },
            )
            return handle

    def invalidate(self, user_id: str) -> None:
        """Сбросить все графы пользователя (после смены ключа/удаления сервера)."""
        for key in [key for key in self._entries if key[1] == user_id]:
            self._entries.pop(key, None)
            self._locks.pop(key, None)
        invalidate_catalog = getattr(self._service, 'invalidate', None)
        if callable(invalidate_catalog):
            invalidate_catalog(user_id)

    def clear(self) -> None:
        """Очистить кэш (тесты/закрытие контейнера)."""
        self._entries.clear()
        self._locks.clear()
        clear_catalog = getattr(self._service, 'clear_cache', None)
        if callable(clear_catalog):
            clear_catalog()

    def _needs_user_memory(self, spec: Any, user_id: str) -> bool:
        """Нужен ли per-user backend с `/memory/` для этой спеки и владельца."""
        return self._file_memory_active and bool(user_id) and bool(spec.capabilities.user_memory)

    def _needs_user_skills(self, spec: Any, user_id: str) -> bool:
        """Нужен ли per-user backend с `/skills/user/` для этой спеки и владельца."""
        return self._user_skills_active and bool(user_id) and bool(spec.capabilities.user_skills)

    def _is_user_provider(self, provider: str) -> bool:
        """Отличить пользовательский провайдер от встроенного профиля процесса."""
        return bool(provider) and provider not in self._builtin_providers

    async def _revalidate(
        self,
        *,
        key: _CacheKey,
        agent_id: str,
        user_id: str,
        provider: str,
        stage: str,
    ) -> None:
        """Перепроверить право исполнения перед выдачей и публикацией графа.

        Инвалидация каталога действует только в процессе, где вызван сценарий,
        поэтому ни попадание в кэш, ни завершённая сборка не доказывают, что
        провайдер ещё разрешён. Отозванный провайдер не выдаётся и не
        публикуется: типизированный отказ без молчаливой подмены модели. Окно
        между проверкой и записью остаётся узким; его закрывает поколение на
        ключ, а не ещё одно чтение.

        Args:
            key: Ключ кэша, под которым граф выдаётся или публикуется.
            agent_id: Агент для журнала.
            user_id: Владелец провайдера.
            provider: Выбранный провайдер.
            stage: `cache_hit` или `publish` для журнала.

        Raises:
            InvalidCommandError: Провайдер выключен, удалён, чужой или каталог выключен.
        """
        if not self._is_user_provider(provider):
            return
        try:
            await self._usable_user_provider(user_id=user_id, provider=provider)
        except InvalidCommandError as exc:
            self._entries.pop(key, None)
            _log.warning(
                'отозванный провайдер не допущен к исполнению',
                extra={
                    'agent': agent_id,
                    'user_id': user_id,
                    'provider': provider,
                    'stage': stage,
                    'error_type': type(exc).__name__,
                },
            )
            raise

    async def _usable_user_provider(self, *, user_id: str, provider: str) -> UserLLMProvider:
        """Вернуть пользовательского провайдера, разрешённого к исполнению.

        Проверка идёт по первичному ключу: глобальный флаг каталога, владение и
        `enabled` записи. Дешёвое чтение на каждом обращении — цена того, что
        отзыв в другом процессе вступает в силу до следующего рестарта.

        Raises:
            InvalidCommandError: Каталог выключен, запись чужая/удалена или провайдер выключен.
        """
        if self._user_llm is None or not self._user_llm.policy.enabled:
            raise InvalidCommandError('Пользовательские провайдеры выключены.')
        entity = await self._user_llm.get_owned(user_id=user_id, provider_id=provider)
        if entity is None:
            raise InvalidCommandError('Провайдер не найден.')
        if not entity.enabled:
            raise InvalidCommandError('Провайдер выключен.')
        return entity

    async def _model_capability(
        self,
        *,
        base_spec: AgentSpec,
        provider: str,
        model: str,
    ) -> ReasoningCapability | None:
        """Разрешить capability выбранной модели для runtime-порогов и reasoning."""
        if self._user_llm is None:
            return None
        effective_provider = (provider or base_spec.provider or '').strip()
        if not effective_provider:
            return None
        try:
            capability = await self._user_llm.resolve_capability(provider=effective_provider, model=model)
        except Exception as exc:  # noqa: BLE001 - каталог метаданных не блокирует запуск
            _log.warning(
                'capability модели не разрешена: граф собирается по profile/статике',
                extra={
                    'agent': base_spec.name,
                    'provider': effective_provider,
                    'model': model,
                    'error_type': type(exc).__name__,
                },
            )
            return None
        supported = capability.reasoning_supported
        if supported is None:
            # Неизвестный reasoning не подменяем ложным отказом; контекстное окно
            # всё ещё полезно для суммаризации и ContextEditing.
            if capability.context_window is None:
                return None
            return ReasoningCapability(
                supported=False,
                reasoning_known=False,
                context_window=capability.context_window,
                vision=capability.vision,
                tools=capability.tools,
                source='unknown',
                source_ref='catalog',
            )
        return ReasoningCapability(
            supported=supported,
            levels=tuple(capability.reasoning_levels) if supported else (),
            default=capability.reasoning_default if supported else None,
            toggle=bool(capability.reasoning_toggle) if supported else False,
            budget=capability.reasoning_budget if supported else None,
            source='manual',
            source_ref='catalog',
            context_window=capability.context_window,
            vision=capability.vision,
            tools=capability.tools,
            reasoning_known=True,
        )

    async def _build(
        self,
        *,
        agent_id: str,
        user_id: str,
        exposed: list[ExposedMCPTool],
        provider: str,
        model: str,
        api_key: str,
        capability: ReasoningCapability | None = None,
    ) -> AgentHandle:
        """Собрать граф: базовая спека + инструменты пользователя + выбранная модель."""
        base = self._registry.get_spec(agent_id)
        mcp_config = self._mcp_config or MCPConfig.load()
        tools = (
            build_user_mcp_tools(
                exposed=exposed,
                credentials=self._credentials,
                audit=self._audit,
                grant_check=self._service.tool_allowed,
                timeout_sec=mcp_config.user_timeout_sec,
            )
            if exposed
            else ()
        )
        interrupt_on = dict(base.capabilities.interrupt_on)
        for item in exposed:
            if bool(getattr(item.tool, 'requires_approval', True)):
                name = tool_alias(user_server_alias(item.server_name), str(item.tool.name))
                interrupt_on[name] = True
        final_tools = (*base.tools, *tools)
        needs_memory = self._needs_user_memory(base, user_id)
        needs_skills = self._needs_user_skills(base, user_id)
        updates: dict[str, Any] = {
            'tools': final_tools,
            'capabilities': base.capabilities.model_copy(update={'interrupt_on': interrupt_on}),
        }
        backend_updated = False
        if needs_memory or needs_skills:
            factory = (
                self._user_skills_backend_factory
                if needs_skills and self._user_skills_backend_factory is not None
                else self._user_memory_backend_factory
            )
            if factory is None:
                message = (
                    'per-user backend памяти не настроен: граф собран без /memory/'
                    if needs_memory
                    else 'per-user backend пользовательских скиллов не настроен: граф собран без /skills/user/'
                )
                _log.error(message, extra={'agent': agent_id, 'user_id': user_id})
            else:
                updates['backend'] = factory(user_id)
                backend_updated = True
        if provider:
            updates['provider'] = provider
        if model:
            updates['model_params'] = {**base.model_params, 'model': model}
        spec = base.model_copy(update=updates)
        if backend_updated:
            if needs_skills:
                spec = with_user_skills_backend(spec, updates['backend'])
            spec = _rebind_custom_skill_middleware(spec, bundle=base.tools)
        spec = with_mcp_tool_search(
            spec,
            final_tools,
            tool_search_enabled=mcp_config.tool_search_enabled,
            tool_search_native_enabled=mcp_config.tool_search_native_enabled,
            fallback_providers=base.capabilities.fallback_providers,
        )
        chat_model = await self._chat_model(
            user_id=user_id,
            provider=provider,
            model=model,
            api_key=api_key,
        )
        return await build_agent(
            spec,
            model=chat_model,
            checkpointer=self._registry.default_checkpointer,
            store=self._registry.default_store,
            deps=self._registry.middleware_deps,
            context_window=capability.context_window if capability is not None else None,
            reasoning_capability=capability,
        )

    async def _chat_model(
        self,
        *,
        user_id: str,
        provider: str,
        model: str,
        api_key: str,
    ) -> BaseChatModel | None:
        """Собрать модель: встроенный провайдер или пользовательский протокол."""
        if not (provider or model or api_key):
            return None
        if self._is_user_provider(provider):
            entity = await self._usable_user_provider(user_id=user_id, provider=provider)
            from src.infrastructure.llm import build_user_chat_model  # noqa: PLC0415 - разрыв цикла импортов

            try:
                return build_user_chat_model(entity, model=model, api_key=api_key)
            except ProviderConfigError as exc:
                raise InvalidCommandError(
                    'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                    details={'provider': provider},
                ) from exc
        try:
            return self._model_builder(provider, model, api_key)
        except ProviderConfigError as exc:
            raise InvalidCommandError(
                'Не удалось собрать модель. Проверьте ключ и модель в настройках.',
                details={'provider': provider},
            ) from exc


def _rebind_custom_skill_middleware(spec: AgentSpec, *, bundle: Sequence[Any]) -> AgentSpec:
    """Перепривязать кастомный `SkillsMiddleware` к per-user backend.

    `with_deferred_skill_tools` создаёт middleware с backend спеки на момент
    регистрации; per-user граф получает другой `CompositeBackend`, поэтому
    резолвер и гейт пересобираются с тем же набором инструментов.
    """
    extras = tuple(spec.capabilities.extra_middleware)
    if not any(isinstance(item, SkillsMiddleware) for item in extras):
        return spec
    if not spec.capabilities.skills or spec.backend is None:
        return spec
    gate = next((item for item in extras if isinstance(item, DeferredToolGateMiddleware)), None)
    return cast(
        'AgentSpec',
        with_deferred_skill_tools(
            spec,
            bundle=bundle,
            native_tool_search_enabled=bool(gate.native_tool_search_enabled) if gate is not None else False,
        ),
    )


def _capability_fingerprint(capability: ReasoningCapability | None) -> str:
    """Вернуть стабильный отпечаток метаданных модели для ключа кэша графа."""
    if capability is None:
        return ''
    payload = (
        capability.context_window,
        capability.vision,
        capability.tools,
        capability.supported,
        capability.reasoning_known,
        capability.levels,
        capability.default,
        capability.toggle,
        capability.budget,
    )
    return hashlib.sha256(repr(payload).encode('utf-8')).hexdigest()[:16]


def _default_model_builder(provider: str, model: str, api_key: str) -> BaseChatModel:
    """Собрать модель из `LLMConfig`; пользовательский ключ отключает общий кэш."""
    from src.agent_core.models import get_chat_model  # noqa: PLC0415 - разрыв цикла импортов bootstrap/agent_core

    overrides: dict[str, Any] = {}
    if model:
        overrides['model'] = model
    if api_key:
        overrides['api_key'] = api_key
    return get_chat_model(provider or None, cache=not api_key, **overrides)
