"""Сборка decision models слоя: классификатор, рантайм и middleware.

Фабрика — граница composition root: она выбирает backend, создаёт рантайм с
kill switch и бюджетом и отдаёт bundle с helper'ом для сборки middleware.
Ошибка конфигурации на старте не роняет приложение: слой выключается с
`WARNING`, как screening. Middleware router не строится без готовых моделей
маршрутов; auto mode получает только allowlist инструментов, очищенный от
HITL и побочных эффектов.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ModelChoice
from pydantic import ValidationError

from src.agent_core.agents.middlewares.decision_models import (
    DEFAULT_ROUTER_INSTRUCTIONS,
    DecisionModelAutoModeMiddleware,
    DecisionModelGuard,
    DecisionModelRouterMiddleware,
    wrap_auto_mode_middleware,
    wrap_model_router_middleware,
)
from src.agent_core.models.errors import ProviderConfigError
from src.infrastructure.config.decision_models import DecisionModelsConfig, DecisionRouteSection
from src.infrastructure.decision_models import (
    DecisionModelConfigError,
    DecisionModelRuntime,
    DecisionModelRuntimePolicy,
    build_decision_classifier,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.decisions import BaseDecisionModel, NoulCriteria
    from langchain_core.language_models import BaseChatModel

    type RouteModelFactory = Callable[[str, DecisionRouteSection], BaseChatModel]

__all__ = [
    'DecisionModelsBundle',
    'build_decision_model_middlewares',
    'build_decision_models',
]

_log = get_logger(__name__)

#: Код лога: слой выключен из-за ошибки конфигурации на старте.
_EVENT_MISCONFIGURED = 'decision_models_disabled_misconfigured'


@dataclass(frozen=True, slots=True)
class DecisionModelsBundle:
    """Собранный слой decision models для контейнера и middleware."""

    config: DecisionModelsConfig
    policy: DecisionModelRuntimePolicy
    runtime: DecisionModelRuntime
    classifier: BaseDecisionModel

    @property
    def helper(self) -> Callable[..., tuple[AgentMiddleware[Any, Any, Any], ...]]:
        """Вернуть helper сборки middleware с конфигом и рантаймом bundle."""
        return self.build_middlewares

    def build_middlewares(
        self,
        *,
        monitored_tool_names: Iterable[str] = (),
        route_models: Mapping[str, BaseChatModel] | None = None,
        route_model_factory: RouteModelFactory | None = None,
        router_instructions: str = DEFAULT_ROUTER_INSTRUCTIONS,
        auto_mode_instructions: str | None = None,
        auto_mode_criteria: NoulCriteria | None = None,
        interrupt_on_tools: Iterable[str] = (),
        side_effect_tools: Iterable[str] = (),
    ) -> tuple[AgentMiddleware[Any, Any, Any], ...]:
        """Собрать middleware слоя с явными списками инструментов и моделей."""
        return build_decision_model_middlewares(
            config=self.config,
            classifier=self.classifier,
            guard=self.runtime,
            monitored_tool_names=monitored_tool_names,
            route_models=route_models,
            route_model_factory=route_model_factory,
            router_instructions=router_instructions,
            auto_mode_instructions=auto_mode_instructions,
            auto_mode_criteria=auto_mode_criteria,
            interrupt_on_tools=interrupt_on_tools,
            side_effect_tools=side_effect_tools,
        )


def build_decision_models(config: DecisionModelsConfig | None = None) -> DecisionModelsBundle | None:
    """Собрать слой decision models; ошибка конфигурации выключает слой.

    Args:
        config: Готовая конфигурация либо `None`, чтобы загрузить `DECISION_MODELS_*`.

    Returns:
        Bundle при `enabled=true` либо `None` для выключенного или
        некорректно настроенного слоя.
    """
    try:
        resolved = config if config is not None else DecisionModelsConfig.load()
        if not resolved.enabled:
            return None
        resolved.check_invariants()
        classifier = build_decision_classifier(resolved)
        if classifier is None:
            return None
        policy = DecisionModelRuntimePolicy(resolved)
        runtime = DecisionModelRuntime(classifier=classifier, policy=policy)
    except ProviderConfigError as exc:
        reason = exc.reason if isinstance(exc, DecisionModelConfigError) else 'provider_config_error'
        _log.warning(
            'decision models выключены: ошибка конфигурации',
            extra={
                'code': _EVENT_MISCONFIGURED,
                'error_type': type(exc).__name__,
                'reason': reason,
            },
        )
        return None
    except ValidationError as exc:
        _log.warning(
            'decision models выключены: ошибка конфигурации',
            extra={
                'code': _EVENT_MISCONFIGURED,
                'error_type': type(exc).__name__,
                'reason': _validation_reason(exc),
            },
        )
        return None
    except ValueError as exc:
        _log.warning(
            'decision models выключены: ошибка конфигурации',
            extra={
                'code': _EVENT_MISCONFIGURED,
                'error_type': type(exc).__name__,
                'reason': str(exc),
            },
        )
        return None
    return DecisionModelsBundle(config=resolved, policy=policy, runtime=runtime, classifier=classifier)


def build_decision_model_middlewares(  # noqa: PLR0913 - явный набор параметров сборки middleware
    config: DecisionModelsConfig,
    classifier: BaseDecisionModel,
    guard: DecisionModelGuard,
    *,
    monitored_tool_names: Iterable[str] = (),
    route_models: Mapping[str, BaseChatModel] | None = None,
    route_model_factory: RouteModelFactory | None = None,
    router_instructions: str = DEFAULT_ROUTER_INSTRUCTIONS,
    auto_mode_instructions: str | None = None,
    auto_mode_criteria: NoulCriteria | None = None,
    interrupt_on_tools: Iterable[str] = (),
    side_effect_tools: Iterable[str] = (),
) -> tuple[AgentMiddleware[Any, Any, Any], ...]:
    """Собрать включённые middleware слоя в детерминированном порядке.

    Router добавляется только при `router_enabled` и наличии моделей всех
    маршрутов (через `route_models` или `route_model_factory`). Auto mode
    добавляется при `auto_mode_enabled` и непустом allowlist после исключения
    `interrupt_on_tools ∪ side_effect_tools`.

    Returns:
        Кортеж `(router?, auto_mode?)`; пустой кортеж, если слой выключен или
        для включённых флагов нет данных сборки.
    """
    if not config.enabled:
        return ()
    middlewares: list[AgentMiddleware[Any, Any, Any]] = []
    if config.router_enabled:
        router = _build_router(
            config=config,
            classifier=classifier,
            guard=guard,
            route_models=route_models,
            route_model_factory=route_model_factory,
            instructions=router_instructions,
        )
        if router is not None:
            middlewares.append(router)
    if config.auto_mode_enabled:
        auto_mode = _build_auto_mode(
            classifier=classifier,
            guard=guard,
            monitored_tool_names=monitored_tool_names,
            interrupt_on_tools=interrupt_on_tools,
            side_effect_tools=side_effect_tools,
            instructions=auto_mode_instructions,
            criteria=auto_mode_criteria,
        )
        if auto_mode is not None:
            middlewares.append(auto_mode)
    return tuple(middlewares)


def _build_router(
    *,
    config: DecisionModelsConfig,
    classifier: BaseDecisionModel,
    guard: DecisionModelGuard,
    route_models: Mapping[str, BaseChatModel] | None,
    route_model_factory: RouteModelFactory | None,
    instructions: str,
) -> DecisionModelRouterMiddleware | None:
    """Собрать router, если для каждого маршрута есть готовая модель."""
    if not config.routes:
        _log.warning(
            'decision models: router не собран, routes пуст',
            extra={'code': 'decision_model_router_skipped', 'reason': 'routes_empty'},
        )
        return None
    choices: dict[str, ModelChoice] = {}
    missing: list[str] = []
    for route_id, section in config.routes.items():
        model = _resolve_route_model(route_id, section, route_models, route_model_factory)
        if model is None:
            missing.append(route_id)
            continue
        choices[route_id] = ModelChoice(
            model=model,
            criteria=section.criteria.strip() or route_id,
        )
    if missing:
        _log.warning(
            'decision models: часть маршрутов пропущена, нет моделей',
            extra={'code': 'decision_model_router_routes_missing', 'routes': sorted(missing)},
        )
    if not choices:
        _log.warning(
            'decision models: router не собран, нет моделей маршрутов',
            extra={'code': 'decision_model_router_skipped', 'reason': 'no_route_models'},
        )
        return None
    try:
        return wrap_model_router_middleware(
            choices=choices,
            instructions=instructions,
            classifier=classifier,
            guard=guard,
        )
    except (ValidationError, ValueError) as exc:
        _log.warning(
            'decision models: router не собран из-за ошибки конфигурации',
            extra={'code': 'decision_model_router_skipped', 'error_type': type(exc).__name__},
        )
        return None


def _resolve_route_model(
    route_id: str,
    section: DecisionRouteSection,
    route_models: Mapping[str, BaseChatModel] | None,
    route_model_factory: RouteModelFactory | None,
) -> BaseChatModel | None:
    """Получить модель маршрута из карты или фабрики без падения сборки."""
    if route_models is not None and route_id in route_models:
        return route_models[route_id]
    if route_model_factory is None:
        return None
    try:
        return route_model_factory(route_id, section)
    except Exception as exc:  # noqa: BLE001 - отсутствие модели маршрута не роняет старт
        _log.warning(
            'decision models: не удалось построить модель маршрута',
            extra={
                'code': 'decision_model_router_route_failed',
                'route': route_id,
                'error_type': type(exc).__name__,
            },
        )
        return None


def _build_auto_mode(
    *,
    classifier: BaseDecisionModel,
    guard: DecisionModelGuard,
    monitored_tool_names: Iterable[str],
    interrupt_on_tools: Iterable[str],
    side_effect_tools: Iterable[str],
    instructions: str | None,
    criteria: NoulCriteria | None,
) -> DecisionModelAutoModeMiddleware | None:
    """Собрать auto mode только по allowlist без HITL и побочных эффектов."""
    monitored = _normalized_tool_names(monitored_tool_names)
    forbidden = _normalized_tool_names((*interrupt_on_tools, *side_effect_tools))
    excluded = sorted(monitored & forbidden)
    allowed = sorted(monitored - forbidden)
    if excluded:
        _log.warning(
            'decision models: HITL и side-effect инструменты исключены из auto mode',
            extra={'code': 'decision_model_auto_mode_tools_excluded', 'tools': excluded},
        )
    if not allowed:
        _log.warning(
            'decision models: auto mode не собран, allowlist пуст',
            extra={'code': 'decision_model_auto_mode_skipped', 'reason': 'empty_allowlist'},
        )
        return None
    try:
        return wrap_auto_mode_middleware(
            tools=allowed,
            classifier=classifier,
            guard=guard,
            instructions=instructions,
            criteria=criteria,
        )
    except (ValidationError, ValueError) as exc:
        _log.warning(
            'decision models: auto mode не собран из-за ошибки конфигурации',
            extra={'code': 'decision_model_auto_mode_skipped', 'error_type': type(exc).__name__},
        )
        return None


def _normalized_tool_names(names: Iterable[str]) -> frozenset[str]:
    """Привести имена инструментов к непустому множеству без краевых пробелов."""
    return frozenset(name.strip() for name in names if name and name.strip())


def _validation_reason(exc: ValidationError) -> str:
    """Сжать ошибку pydantic до сообщений без значений полей и секретов."""
    return '; '.join(str(item['msg']) for item in exc.errors())
