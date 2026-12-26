"""Тесты фабрики decision models: safe-старт, bundle и сборка middleware."""

from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain_core.decisions import BaseDecisionModel, ClassifierResponse, Noul
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import SecretStr

from src.agent_core.agents.middlewares.decision_models import (
    DecisionModelAutoModeMiddleware,
    DecisionModelCallResult,
    DecisionModelCallStatus,
    DecisionModelRouterMiddleware,
)
from src.agent_core.agents.middlewares.gearshift import GearshiftMiddleware
from src.application.secrets.dto import SecretValue
from src.bootstrap.factories import agent_stack as agent_stack_module, decision_models as factory
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import DecisionModelsConfig, DecisionRouteSection
from src.infrastructure.decision_models import DecisionModelConfigError
from src.infrastructure.decision_models.gearshift import GearshiftAdvisor

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_FACTORY_LOGGER = 'sisyphus.bootstrap.factories.decision_models'
_SECRET = 'sk-decision-secret-42'  # noqa: S105 - тестовый секрет


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env и кэш конфигов от стенда."""
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


class _StubClassifier(BaseDecisionModel):
    """Минимальный классификатор для проверки wiring без сети."""

    model: str = 'stub'
    calls: int = 0

    @property
    def _provider(self) -> str:
        return 'stub'

    def _classify(self, state: Any, questions: Any) -> ClassifierResponse:
        raise RuntimeError('sync path is not used')

    async def _aclassify(self, state: Any, questions: Any) -> ClassifierResponse:
        self.calls += 1
        return ClassifierResponse.model_validate(
            {
                'model': 'stub',
                'answers': {'is_risky': {'type': 'noul', 'noul': 0.1}},
            }
        )


def _enabled_config(**overrides: Any) -> DecisionModelsConfig:
    base: dict[str, Any] = {
        'enabled': True,
        'backend': 'typesafe',
        'base_url': 'http://127.0.0.1:8080',
        'timeout_ms': 3000,
        'max_calls_per_run': 20,
    }
    base.update(overrides)
    return DecisionModelsConfig(**base)


def _fake_model() -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=iter([AIMessage(content='ok')]))


def test_disabled_config_returns_none_without_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный слой не создаёт классификатор и рантайм."""

    def _boom(_config: DecisionModelsConfig) -> BaseDecisionModel:
        raise AssertionError('classifier must not be built when disabled')

    monkeypatch.setattr(factory, 'build_decision_classifier', _boom)

    assert factory.build_decision_models(DecisionModelsConfig()) is None


async def test_enabled_bundle_contains_policy_runtime_classifier_and_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bundle несёт политику, рантайм, классификатор и helper middleware."""
    stub = _StubClassifier()
    seen: list[DecisionModelsConfig] = []
    monkeypatch.setattr(factory, 'build_decision_classifier', lambda config: seen.append(config) or stub)
    config = _enabled_config(auto_mode_enabled=True)

    bundle = factory.build_decision_models(config)

    assert bundle is not None
    assert seen == [config]
    assert bundle.classifier is stub
    assert bundle.policy.enabled is True
    assert bundle.runtime.is_active() is True
    assert callable(bundle.helper)
    result = await bundle.runtime.classify(
        {'state': 'x', 'questions': {'is_risky': Noul(instructions='Risky?')}},
        run_id='bundle-run',
    )
    assert result.status is DecisionModelCallStatus.OK
    bundle.policy.kill('operator')
    assert bundle.runtime.is_active() is False


def test_misconfigured_constructed_config_returns_none_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Обход валидации конфига выключает слой, а не роняет старт."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    invalid = DecisionModelsConfig.model_construct(
        enabled=True,
        backend='openai',
        model='',
        api_key=SecretStr(_SECRET),
        base_url='',
        timeout_ms=3000,
        max_calls_per_run=20,
        router_enabled=False,
        auto_mode_enabled=False,
        routes={},
    )

    assert factory.build_decision_models(invalid) is None
    records = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_models_disabled_misconfigured'
    ]
    assert len(records) == 1
    assert records[0].__dict__['error_type'] == 'ValueError'
    assert _SECRET not in caplog.text


def test_config_load_error_degrades_to_none(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка загрузки конфига на старте даёт WARNING и `None`."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)

    def _fail(cls: type[DecisionModelsConfig], **kwargs: Any) -> DecisionModelsConfig:
        del cls, kwargs
        raise ValueError('DECISION_MODELS_*: опечатка ключа')

    monkeypatch.setattr(DecisionModelsConfig, 'load', classmethod(_fail))

    assert factory.build_decision_models() is None
    assert any(record.__dict__.get('code') == 'decision_models_disabled_misconfigured' for record in caplog.records)


def test_classifier_error_degrades_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка импорта/конфигурации классификатора не пробрасывается наружу."""

    def _fail(_config: DecisionModelsConfig) -> BaseDecisionModel:
        raise DecisionModelConfigError('decision models: backend=google недоступен: не установлен пакет интеграции')

    monkeypatch.setattr(factory, 'build_decision_classifier', _fail)

    assert factory.build_decision_models(_enabled_config(backend='google', model='m', api_key=SecretStr('k'))) is None


async def test_build_middlewares_respects_flags_and_filters_hitl(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Auto mode получает allowlist без HITL/side-effect, router — готовые модели."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    stub = _StubClassifier()
    monkeypatch.setattr(factory, 'build_decision_classifier', lambda config: stub)
    config = _enabled_config(
        router_enabled=True,
        auto_mode_enabled=True,
        routes={
            'fast': DecisionRouteSection(provider='ollama', criteria='простые задачи'),
            'main': DecisionRouteSection(provider='openai', model='gpt-5'),
        },
    )
    bundle = factory.build_decision_models(config)
    assert bundle is not None
    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=bundle.classifier,
        guard=bundle.runtime,
        monitored_tool_names=['read_memory', 'execute', 'propose_memory'],
        route_models={'fast': _fake_model(), 'main': _fake_model()},
        interrupt_on_tools=['propose_memory'],
        side_effect_tools=['execute'],
    )

    assert [type(item) for item in middlewares] == [
        DecisionModelRouterMiddleware,
        DecisionModelAutoModeMiddleware,
    ]
    router = middlewares[0]
    auto_mode = middlewares[1]
    assert isinstance(router, DecisionModelRouterMiddleware)
    assert isinstance(auto_mode, DecisionModelAutoModeMiddleware)
    assert set(router.models) == {'fast', 'main'}
    assert auto_mode._tool_names == frozenset({'read_memory'})
    excluded = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_model_auto_mode_tools_excluded'
    ]
    assert len(excluded) == 1
    assert excluded[0].__dict__['tools'] == ['execute', 'propose_memory']


def test_router_not_built_without_route_models(caplog: pytest.LogCaptureFixture) -> None:
    """Router без моделей не добавляется в стек."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    config = _enabled_config(
        router_enabled=True,
        routes={'fast': DecisionRouteSection(provider='ollama')},
    )
    guard = _StubGuard()

    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=_StubClassifier(),
        guard=guard,
    )

    assert middlewares == ()
    assert any(record.__dict__.get('code') == 'decision_model_router_skipped' for record in caplog.records)


def test_route_model_factory_builds_router_and_criteria_fallback() -> None:
    """Фабрика маршрутов строит модель; пустые criteria заменяются route_id."""
    config = _enabled_config(
        router_enabled=True,
        routes={'fast': DecisionRouteSection(provider='ollama', model='qwen3')},
    )
    models: list[tuple[str, str, str]] = []

    def _make(route_id: str, section: DecisionRouteSection) -> Any:
        models.append((route_id, section.provider, section.model))
        return _fake_model()

    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=_StubClassifier(),
        guard=_StubGuard(),
        route_model_factory=_make,
    )

    assert len(middlewares) == 1
    router = middlewares[0]
    assert isinstance(router, DecisionModelRouterMiddleware)
    assert models == [('fast', 'ollama', 'qwen3')]
    assert router.config.choices['fast'].criteria == 'fast'


def test_auto_mode_skipped_when_allowlist_empty_after_filtering(caplog: pytest.LogCaptureFixture) -> None:
    """Если все наблюдаемые инструменты — HITL, auto mode не строится."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    config = _enabled_config(auto_mode_enabled=True)

    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=_StubClassifier(),
        guard=_StubGuard(),
        monitored_tool_names=['propose_memory'],
        interrupt_on_tools=['propose_memory'],
    )

    assert middlewares == ()
    codes = {record.__dict__.get('code') for record in caplog.records}
    assert 'decision_model_auto_mode_tools_excluded' in codes
    assert 'decision_model_auto_mode_skipped' in codes


def test_disabled_bundle_does_not_build_middlewares() -> None:
    """Выключенный флаг не отдаёт middleware."""
    config = DecisionModelsConfig.model_construct(
        enabled=False,
        backend='typesafe',
        model='',
        api_key=SecretStr(''),
        base_url='',
        timeout_ms=3000,
        max_calls_per_run=20,
        router_enabled=False,
        auto_mode_enabled=False,
        routes={},
    )

    assert (
        factory.build_decision_model_middlewares(
            config=config,
            classifier=_StubClassifier(),
            guard=_StubGuard(),
        )
        == ()
    )


async def test_built_middleware_uses_bundle_runtime_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Middleware из bundle связан с тем же рантаймом и слушает kill switch."""
    stub = _StubClassifier()
    monkeypatch.setattr(factory, 'build_decision_classifier', lambda config: stub)
    config = _enabled_config(auto_mode_enabled=True)
    bundle = factory.build_decision_models(config)
    assert bundle is not None
    middlewares = bundle.helper(monitored_tool_names=['read_memory'])
    auto_mode = middlewares[0]
    assert isinstance(auto_mode, DecisionModelAutoModeMiddleware)
    bundle.policy.kill('stop')

    class _Request:
        def __init__(self) -> None:
            self.tool_call = {'name': 'read_memory', 'args': {'content': 'secret'}, 'id': 'call-1'}
            self.state = {'messages': [HumanMessage(content='secret')]}
            self.tool = None
            self.runtime = None

    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'])

    result = await auto_mode.awrap_tool_call(cast('Any', _Request()), _handler)

    assert result.content == 'выполнено'
    assert calls
    assert stub.calls == 0


class _StubGuard:
    """Guard для проверки сборки middleware без рантайма."""

    def is_active(self) -> bool:
        return True

    async def classify(self, request: Any, *, run_id: str | None = None) -> DecisionModelCallResult:
        del request, run_id
        return DecisionModelCallResult(status=DecisionModelCallStatus.OK)


def test_gearshift_middleware_is_built_with_route_models(caplog: pytest.LogCaptureFixture) -> None:
    """Включённый gearshift добавляет middleware с моделями маршрутов по ступеням."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    config = _enabled_config(
        gearshift_enabled=True,
        gearshift_route_low='fast',
        gearshift_route_high='smart',
        routes={
            'fast': DecisionRouteSection(provider='ollama', model='tiny'),
            'smart': DecisionRouteSection(provider='openai', model='big'),
        },
    )
    models: dict[str, Any] = {}

    def _factory(route_id: str, section: DecisionRouteSection) -> Any:
        del section
        model = _fake_model()
        models[route_id] = model
        return model

    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=_StubClassifier(),
        guard=_StubGuard(),
        route_model_factory=_factory,
    )

    assert len(middlewares) == 1
    middleware = middlewares[0]
    assert isinstance(middleware, GearshiftMiddleware)
    assert middleware._models == {'low': models['fast'], 'high': models['smart']}


def test_gearshift_route_failure_skips_only_that_gear(caplog: pytest.LogCaptureFixture) -> None:
    """Ошибка сборки маршрута передачи даёт WARNING и не роняет старт."""
    caplog.set_level(logging.WARNING, logger=_FACTORY_LOGGER)
    config = _enabled_config(
        gearshift_enabled=True,
        gearshift_route_low='fast',
        gearshift_route_high='broken',
        routes={
            'fast': DecisionRouteSection(provider='ollama', model='tiny'),
            'broken': DecisionRouteSection(provider='missing', model='x'),
        },
    )

    def _factory(route_id: str, section: DecisionRouteSection) -> Any:
        del section
        if route_id == 'broken':
            raise RuntimeError('provider unavailable')
        return _fake_model()

    middlewares = factory.build_decision_model_middlewares(
        config=config,
        classifier=_StubClassifier(),
        guard=_StubGuard(),
        route_model_factory=_factory,
    )

    assert len(middlewares) == 1
    middleware = middlewares[0]
    assert isinstance(middleware, GearshiftMiddleware)
    assert set(middleware._models) == {'low'}
    skipped = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_model_gearshift_route_skipped'
    ]
    assert len(skipped) == 1
    assert skipped[0].__dict__['gear'] == 'high'
    assert skipped[0].__dict__['route'] == 'broken'


def test_gearshift_middleware_builds_without_routes_for_effort_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без маршрутов middleware всё равно собирается: передачи могут менять effort."""
    stub = _StubClassifier()
    monkeypatch.setattr(factory, 'build_decision_classifier', lambda config: stub)
    config = _enabled_config(gearshift_enabled=True)
    bundle = factory.build_decision_models(config)
    assert bundle is not None

    middlewares = bundle.build_middlewares(route_model_factory=lambda *_args: _fake_model())

    assert len(middlewares) == 1
    assert isinstance(middlewares[0], GearshiftMiddleware)
    assert middlewares[0]._models == {}


def test_build_gearshift_advisor_respects_flags_and_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Резолвер передач создаётся только при включённых флагах и готовом bundle."""
    stub = _StubClassifier()
    monkeypatch.setattr(factory, 'build_decision_classifier', lambda config: stub)
    disabled_bundle = factory.build_decision_models(_enabled_config(gearshift_enabled=False))
    enabled_bundle = factory.build_decision_models(_enabled_config(gearshift_enabled=True))

    assert factory.build_gearshift_advisor(None) is None
    assert disabled_bundle is not None
    assert enabled_bundle is not None
    assert factory.build_gearshift_advisor(disabled_bundle) is None
    advisor = factory.build_gearshift_advisor(enabled_bundle)
    assert isinstance(advisor, GearshiftAdvisor)


def test_decision_route_models_resolve_through_model_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Маршрут middleware получает модель через resolver/catalog, а не в обход."""
    captured_route: dict[str, Any] = {}

    class _Bundle:
        def build_middlewares(self, **kwargs: Any) -> tuple[Any, ...]:
            captured_route.update(kwargs)
            return ()

    class _Registry:
        def list_specs(self) -> list[Any]:
            return []

    class _Resolver:
        def __init__(self) -> None:
            self.resolved_calls: list[tuple[str, str]] = []

        def resolve_internal(self, *, provider: str, model: str) -> SimpleNamespace:
            self.resolved_calls.append((provider, model))
            return SimpleNamespace(provider_id=provider, model=model or 'default-model')

        def resolve_credential_sync(self, resolved: SimpleNamespace) -> SecretValue:
            del resolved
            return SecretValue('sk-route-secret')

    built_calls: list[dict[str, Any]] = []

    def _fake_build(**kwargs: Any) -> object:
        built_calls.append(kwargs)
        return object()

    monkeypatch.setattr(agent_stack_module, 'build_app_chat_model', _fake_build)
    resolver = _Resolver()
    section = SimpleNamespace(provider='alpha', model='m1')
    llm_config = SimpleNamespace(default_provider='ollama')

    middlewares = agent_stack_module._decision_middlewares_for_stack(
        cast('Any', _Bundle()),
        registry=cast('Any', _Registry()),
        llm_config=cast('Any', llm_config),
        resolver=cast('Any', resolver),
    )
    route_factory = captured_route['route_model_factory']
    model = route_factory('fast', section)

    assert middlewares == ()
    assert model is not None
    assert resolver.resolved_calls == [('alpha', 'm1')]
    assert built_calls == [
        {
            'provider_id': 'alpha',
            'model': 'm1',
            'api_key': 'sk-route-secret',
            'config': llm_config,
        }
    ]
