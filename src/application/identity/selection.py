"""Разрешение выбранного агента и серверная ACL-валидация выбора модели."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import ForbiddenError
from src.application.llm.capabilities import ALLOWED_REASONING_EFFORTS, normalize_reasoning_level
from src.application.llm.catalog import ProviderCatalog
from src.application.shared.dto import SelectionRequest, SelectionResult, SelectionSource
from src.domain.llm_provider import PROVIDER_ID_PATTERN, LLMCompatibility, is_reserved_app_provider_id
from src.domain.llm_resolution import (
    MODEL_ID_PATTERN,
    ModelForbiddenError,
    ModelNotAllowedError,
    ProviderConnection,
    ProviderSource,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from src.application.identity.ports import AgentRegistryPort, AgentSpecView

#: Префикс команды выбора агента (`agent.select.<agent_id>`).
STARTER_AGENT_COMMAND_PREFIX = 'agent.select.'

#: Префикс внутреннего id фонового воркера (`subagent.<name>`); клиент не выбирает его как обычного агента.
INTERNAL_AGENT_ID_PREFIX = 'subagent.'

#: Допустимый идентификатор модели: буквы, цифры, точка, дефис, слэш, двоеточие.
_MODEL_ID = MODEL_ID_PATTERN

#: Исторический алиас профиля Qwen3, нормализуемый в локальный Ollama.
_PROVIDER_ALIASES: dict[str, str] = {'qwen3': 'ollama'}


class ResolveAgentSelectionUseCase:
    """Сценарий разрешения выбранного агента и серверной ACL-валидации (`SelectionResolver`).

    Приоритет источников (выбор агента):
        `command -> modes -> session -> profile -> default`.
    """

    def __init__(
        self,
        *,
        registry: AgentRegistryPort,
        allowed_providers: tuple[str, ...] = ('ollama', 'mistral', 'openai', 'deepseek'),
        default_provider: str = 'ollama',
        default_models: Mapping[str, str] | None = None,
        allow_user_providers: bool = True,
        legacy_agent_aliases: Mapping[str, str] | None = None,
        catalog: ProviderCatalog | None = None,
    ) -> None:
        """Инициализировать `ResolveAgentSelectionUseCase`.

        Args:
            registry: Реестр спек агентов.
            allowed_providers: Разрешённые профили моделей (legacy-путь без каталога).
            default_provider: Профиль провайдера по умолчанию.
            default_models: Модель по умолчанию для провайдера.
            allow_user_providers: Разрешать ли пользовательские провайдеры.
            legacy_agent_aliases: Карта старых `agent_id` → актуальный агент;
                применяется к выбору любого источника до ACL-проверки.
            catalog: Единый runtime-каталог app/user соединений; при `None`
                строится из legacy-параметров.
        """
        self._registry = registry
        self._default_provider: str = default_provider
        self._default_models: dict[str, str] = dict(default_models or {})
        self._legacy_agent_aliases: dict[str, str] = dict(legacy_agent_aliases or {})
        self._catalog = catalog or _legacy_catalog(
            allowed_providers=allowed_providers,
            default_models=self._default_models,
            allow_user_providers=allow_user_providers,
        )

    def execute(self, request: SelectionRequest) -> SelectionResult:
        """Разрешить и провалидировать выбор агента, провайдера и уровня reasoning.

        Args:
            request: Входной `SelectionRequest` из UI.

        Returns:
            Провалидированный `SelectionResult`.

        Raises:
            UnknownAgentError / AgentAccessDeniedError: Если клиент передал несуществующий
                или запрещённый по роли идентификатор агента.
            ForbiddenError: Если клиент пытается выбрать внутренний id фонового воркера.
            ValueError: Если передан недопустимый провайдер или режим reasoning.
        """
        candidate_agent, source = self._pick_agent_candidate(request)
        if candidate_agent:
            self._reject_internal_agent_id(candidate_agent)
            candidate_agent = self._legacy_agent_aliases.get(candidate_agent, candidate_agent)
            self._reject_internal_agent_id(candidate_agent)
        spec = self._registry.check_access(candidate_agent, user_role=request.user_role)
        resolved_agent_id = spec.name

        modes = request.modes or {}
        model_mode = (modes.get('model') or '').strip().lower()
        if model_mode in {'auto', 'best'}:
            provider, model = self._baseline_model(spec)
            requested_model = 'auto'
        else:
            provider, model = self._resolve_model(modes, spec)
            requested_model = model
        reasoning = normalize_reasoning_level(modes.get('reasoning'))
        if reasoning not in ALLOWED_REASONING_EFFORTS:
            raise ValueError(f'Недопустимый режим reasoning в modes: {reasoning!r}')

        return SelectionResult(
            agent_id=resolved_agent_id,
            provider=provider,
            model=model,
            reasoning_effort=reasoning,
            source=source,
            requested_model=requested_model,
            requested_reasoning=reasoning,
        )

    @staticmethod
    def _reject_internal_agent_id(agent_id: str) -> None:
        """Запретить выбор внутреннего id фонового воркера клиентским потоком.

        Серверный приём фоновой задачи выбирает воркера отдельным путём
        (`subagent_run_agent_id`), поэтому здесь id `subagent.*` запрещён из
        любого источника (`command`, `modes`, session, profile) и для любой роли.
        """
        if agent_id.strip().startswith(INTERNAL_AGENT_ID_PREFIX):
            raise ForbiddenError(
                'Внутренний воркер недоступен для обычного выбора агента.',
                details={'agent_id': agent_id.strip()},
            )

    def _baseline_model(self, spec: AgentSpecView) -> tuple[str, str]:
        """Вернуть baseline-провайдера и модель профиля для режима auto/best."""
        provider = self._normalize_provider((spec.provider or self._default_provider).strip().lower())
        app = self._catalog.app_connection(provider)
        if app is not None:
            if not app.user_selectable:
                raise ModelForbiddenError(
                    f'Недопустимый профиль модели в modes: {provider!r}',
                    provider=provider,
                )
            model = app.default_model.strip() or self._default_models.get(provider, '')
            return provider, model
        self._require_user_provider_allowed(provider)
        return provider, self._default_models.get(provider, '')

    def _resolve_model(self, modes: dict[str, str], spec: AgentSpecView) -> tuple[str, str]:
        """Разобрать `modes.model` как `provider` или `provider:model`.

        Raises:
            ValueError: Провайдер запрещён, идентификатор невалиден или для
                пользовательского провайдера не выбрана модель.
        """
        raw = (modes.get('model') or '').strip()
        provider, model = raw, ''
        if ':' in raw:
            provider_part, _, model_part = raw.partition(':')
            provider, model = provider_part.strip(), model_part.strip()
        if not provider:
            provider = (spec.provider or self._default_provider).strip().lower()
        provider = self._normalize_provider(provider)
        model = model.strip()
        app = self._catalog.app_connection(provider)
        if app is not None:
            if not app.user_selectable:
                raise ModelForbiddenError(
                    f'Недопустимый профиль модели в modes: {provider!r}',
                    provider=provider,
                    model=model,
                )
            if not model:
                model = app.default_model.strip()
            if app.allowed_models and (not model or model not in app.allowed_models):
                raise ModelNotAllowedError(
                    f'Модель {model!r} не разрешена для провайдера {provider!r}.',
                    provider=provider,
                    model=model,
                )
            if model and not _MODEL_ID.match(model):
                raise ModelNotAllowedError(
                    f'Недопустимый идентификатор модели: {model!r}',
                    provider=provider,
                    model=model,
                )
            return provider, model
        self._require_user_provider_allowed(provider)
        if not model:
            raise ModelNotAllowedError(
                'Для пользовательского провайдера выберите модель.',
                provider=provider,
            )
        if not _MODEL_ID.match(model):
            raise ModelNotAllowedError(
                f'Недопустимый идентификатор модели: {model!r}',
                provider=provider,
                model=model,
            )
        return provider, model

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        """Нормализовать исторический алиас профиля."""
        normalized = provider.strip().lower()
        return _PROVIDER_ALIASES.get(normalized, normalized)

    def _require_user_provider_allowed(self, provider: str) -> None:
        """Проверить, что пользовательский провайдер разрешён политикой каталога."""
        if not self._catalog.user_providers_enabled:
            raise ModelForbiddenError(
                f'Недопустимый профиль модели в modes: {provider!r}',
                provider=provider,
            )
        if is_reserved_app_provider_id(provider) or not PROVIDER_ID_PATTERN.match(provider):
            raise ModelForbiddenError(
                f'Недопустимый профиль модели в modes: {provider!r}',
                provider=provider,
            )

    def _pick_agent_candidate(self, request: SelectionRequest) -> tuple[str | None, SelectionSource]:
        """Определить кандидата `agent_id` и его `SelectionSource` по цепочке приоритетов."""
        if request.command:
            cmd = request.command.strip()
            if cmd.startswith(STARTER_AGENT_COMMAND_PREFIX):
                target = cmd.removeprefix(STARTER_AGENT_COMMAND_PREFIX).strip()
                if target:
                    return target, SelectionSource.COMMAND
            elif cmd in self._registry.names():
                return cmd, SelectionSource.COMMAND

        modes = request.modes or {}
        mode_agent = (modes.get('agent') or '').strip()
        if mode_agent:
            return mode_agent, SelectionSource.MODES

        if request.session_agent_id and request.session_agent_id.strip():
            return request.session_agent_id.strip(), SelectionSource.SESSION

        if request.chat_profile and request.chat_profile.strip():
            return request.chat_profile.strip(), SelectionSource.PROFILE

        return self._registry.default_agent, SelectionSource.DEFAULT


def _legacy_catalog(
    *,
    allowed_providers: Iterable[str],
    default_models: Mapping[str, str],
    allow_user_providers: bool,
) -> ProviderCatalog:
    """Построить минимальный каталог из legacy-параметров селектора."""
    connections: list[ProviderConnection] = []
    for raw_name in allowed_providers:
        provider_id = str(raw_name).strip().lower()
        if not provider_id:
            continue
        protocol = LLMCompatibility.OLLAMA if provider_id == 'ollama' else LLMCompatibility.OPENAI_CHAT
        model = default_models.get(provider_id, '').strip()
        connections.append(
            ProviderConnection(
                provider_id=provider_id,
                source=ProviderSource.APP,
                label=provider_id,
                base_url='',
                protocol=protocol,
                default_model=model,
                models=(model,) if model else (),
                requires_api_key=protocol is not LLMCompatibility.OLLAMA,
                no_auth=protocol is LLMCompatibility.OLLAMA,
            )
        )
    return ProviderCatalog(
        app_connections=tuple(connections),
        user_providers_enabled=allow_user_providers,
    )


__all__ = [
    'ALLOWED_REASONING_EFFORTS',
    'INTERNAL_AGENT_ID_PREFIX',
    'STARTER_AGENT_COMMAND_PREFIX',
    'ResolveAgentSelectionUseCase',
]
