"""Wiring screening: флаг, HITL-граница, parity, прогрев и per-user граф.

Сборка контейнера проверяется с подменённым `ScreeningConfig.load`: env стенда
не должен влиять на unit-контур. Parity сравнивает tool-сообщения и финал
выключенного и включённого слоя на одном сценарии.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool

from src.agent_core.agents import AgentCapabilities, AgentSpec, MiddlewareDependencies, build_agent
from src.agent_core.agents.builders import build_main_middlewares, build_reviewer_middlewares, middleware_names
from src.agent_core.agents.middlewares.tool_screening import ScreeningBinding
from src.agent_core.registry import ASSISTANT_ID, AgentRegistry
from src.application.screening.contracts import BinaryQuestion, ScreeningTaskPolicy
from src.application.screening.service import ScreeningService
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories import screening as screening_factory
from src.infrastructure.config.screening import ScreeningConfig, ScreeningTaskSection
from src.infrastructure.screening.fake import FakeScreeningModel
from src.infrastructure.screening.gateway import ScreeningTaskDefinition, ToolScreeningGateway
from src.infrastructure.screening.observer import ScreeningObserver
from src.infrastructure.screening.policy import ScreeningRuntimePolicy
from tests.support.container import build_test_container
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from collections.abc import Iterable

_TOOL = 'screenable_lookup'
_TASK_ID = 'reviewer_gate'


@pytest.fixture(autouse=True)
def _synthetic_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зарегистрировать тестовую задачу слоя: встроенных задач у платформы нет."""
    question = BinaryQuestion(
        id=_TASK_ID,
        instructions='Нужен ли вызов?',
        version='reviewer-gate.v1',
    )
    monkeypatch.setitem(screening_factory._TASK_TOOL_NAMES, _TASK_ID, frozenset({_TOOL}))
    monkeypatch.setitem(screening_factory._TASK_QUESTIONS, _TASK_ID, (question,))


def _enabled_config() -> ScreeningConfig:
    """Слой включён с задачей ревьюера и порогом из секции."""
    return ScreeningConfig(
        enabled=True,
        tasks={
            _TASK_ID: ScreeningTaskSection(
                enabled=True,
                accept_threshold=0.8,
                calibration_id='reviewer-gate-cal-1',
            )
        },
    )


def _patch_config(monkeypatch: pytest.MonkeyPatch, config: ScreeningConfig) -> None:
    """Подменить загрузку конфига слоя без env и файлов."""
    monkeypatch.setattr(ScreeningConfig, 'load', classmethod(lambda cls, **kwargs: config))


def _reviewer_tool() -> StructuredTool:
    """Инструмент, который наблюдает задача `reviewer_gate`."""

    async def _run(description: str) -> str:
        del description
        return 'ok'

    return StructuredTool.from_function(coroutine=_run, name=_TOOL, description='Проверить новый результат.')


def _tool_call_message(call_id: str) -> AIMessage:
    return AIMessage(
        content='',
        tool_calls=[{'name': _TOOL, 'args': {'description': 'проверь'}, 'id': call_id, 'type': 'tool_call'}],
    )


def _spec() -> AgentSpec:
    return AgentSpec(
        name='screening_parity',
        system_prompt='Ты тестовый ассистент.',
        tools=(_reviewer_tool(),),
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )


async def _run_agent(*, screening: ScreeningBinding | None, messages: Iterable[AIMessage]) -> dict[str, Any]:
    """Собрать агента с заданным screening-binding и прогнать сообщения."""
    model = ToolSupportingFakeModel(messages=iter(messages))
    handle = await build_agent(
        _spec(),
        model=model,
        deps=MiddlewareDependencies(screening=screening),
        tracing=False,
    )
    return await handle.ainvoke('Проверь секцию', run_id='run-parity', thread_id='thread-parity')


def _tool_messages(state: dict[str, Any]) -> list[ToolMessage]:
    return [message for message in state['messages'] if isinstance(message, ToolMessage)]


def _binding() -> tuple[ScreeningBinding, ScreeningRuntimePolicy, FakeScreeningModel]:
    """Собрать настоящий шлюз поверх fake-модели для прогрева графа."""
    task = ScreeningTaskDefinition(
        task_id=_TASK_ID,
        tool_names=frozenset({_TOOL}),
        questions=(BinaryQuestion(id=_TASK_ID, instructions='Нужен ли ревьюер?', version='reviewer-gate.v1'),),
        policy=ScreeningTaskPolicy(task_id=_TASK_ID, accept_threshold=0.8, calibration_id='cal-1'),
    )
    runtime = ScreeningRuntimePolicy(_enabled_config())
    model = FakeScreeningModel()
    gateway = ToolScreeningGateway(
        model=model,
        service=ScreeningService(deadline_s=0.5, max_questions=8, max_context_chars=4000),
        telemetry=ScreeningObserver(),
        runtime=runtime,
        tasks={_TASK_ID: task},
        backend='fake',
    )
    return ScreeningBinding(port=gateway, monitored_tools=frozenset({_TOOL})), runtime, model


def test_disabled_config_keeps_stack_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный слой не добавляет middleware и не создаёт рантайм."""
    # Arrange
    _patch_config(monkeypatch, ScreeningConfig())
    container = build_test_container()

    # Act
    deps = container.registry.middleware_deps
    spec = container.registry.get_spec(ASSISTANT_ID)
    names = middleware_names(build_main_middlewares(spec.capabilities, deps=deps))

    # Assert
    assert deps.screening is None
    assert container.screening_runtime is None
    assert 'ToolScreeningMiddleware' not in names


def test_enabled_config_adds_one_middleware_to_main_stack_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Включённый слой даёт ровно один middleware в основном стеке и ни одного в субагентах."""
    # Arrange
    _patch_config(monkeypatch, _enabled_config())
    container = build_test_container()

    # Act
    deps = container.registry.middleware_deps
    spec = container.registry.get_spec(ASSISTANT_ID)
    main_names = middleware_names(build_main_middlewares(spec.capabilities, deps=deps))
    reviewer_names = middleware_names(build_reviewer_middlewares(deps=deps))

    # Assert
    assert deps.screening is not None
    assert deps.screening.monitored_tools == frozenset({_TOOL})
    assert container.screening_runtime is not None
    assert main_names.count('ToolScreeningMiddleware') == 1
    assert 'ToolScreeningMiddleware' not in reviewer_names


def test_monitored_tool_cannot_be_side_effect_or_hitl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фабрика отвергает наблюдаемый инструмент с побочным эффектом или HITL."""
    # Arrange: задача начинает наблюдать побочный инструмент.
    monkeypatch.setitem(
        screening_factory._TASK_TOOL_NAMES,
        _TASK_ID,
        frozenset({'propose_support_issue'}),
    )

    # Act + Assert
    with pytest.raises(screening_factory.ScreeningSafetyConflict, match='побочный эффект'):
        screening_factory.build_screening(
            _enabled_config(),
            side_effect_tools=('propose_support_issue',),
            specs=(),
        )


def test_unknown_task_key_rejected_by_factory() -> None:
    """Неизвестный ключ задачи отвергается фабрикой как ошибка конфигурации."""
    # Arrange
    config = ScreeningConfig(
        enabled=True,
        tasks={'unknown_task': ScreeningTaskSection(enabled=True)},
    )

    # Act + Assert
    with pytest.raises(screening_factory.ScreeningConfigurationError, match='неизвестные задачи'):
        screening_factory.build_screening(config, side_effect_tools=(), specs=())


def test_misconfigured_mode_degrades_to_disabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Некорректный режим не роняет старт: слой выключен, причина в WARNING."""
    # Arrange
    monkeypatch.setattr(
        ScreeningConfig,
        'load',
        classmethod(lambda cls, **kwargs: ScreeningConfig(enabled=True, mode='enforce')),
    )
    caplog.set_level(logging.WARNING)

    # Act
    container = build_test_container()

    # Assert
    assert container.registry.middleware_deps.screening is None
    assert container.screening_runtime is None
    events = [record for record in caplog.records if vars(record).get('event') == 'screening_disabled_misconfigured']
    assert len(events) == 1
    assert events[0].levelno == logging.WARNING
    assert vars(events[0])['error_type'] == 'ValidationError'
    assert 'enforce не поддержан' in vars(events[0])['reason']


def test_toml_key_typo_degrades_to_disabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Опечатка ключа в screening.toml не роняет старт: слой выключен, WARNING с причиной."""

    # Arrange
    def _broken_load(cls: type[ScreeningConfig], **kwargs: object) -> ScreeningConfig:
        raise ValueError("неизвестный ключ 'typoo' в config/screening.toml")

    monkeypatch.setattr(ScreeningConfig, 'load', classmethod(_broken_load))
    caplog.set_level(logging.WARNING)

    # Act
    container = build_test_container()

    # Assert
    assert container.registry.middleware_deps.screening is None
    assert container.screening_runtime is None
    events = [record for record in caplog.records if vars(record).get('event') == 'screening_disabled_misconfigured']
    assert len(events) == 1
    assert events[0].levelno == logging.WARNING
    assert vars(events[0])['error_type'] == 'ValueError'
    assert 'typoo' in vars(events[0])['reason']


def test_safety_conflict_degrades_to_disabled_with_error_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Конфликт с HITL выключает слой с ERROR-логом, но приложение собирается."""
    # Arrange: задача начинает наблюдать side-effect инструмент.
    _patch_config(monkeypatch, _enabled_config())
    monkeypatch.setitem(
        screening_factory._TASK_TOOL_NAMES,
        _TASK_ID,
        frozenset({'propose_support_issue'}),
    )
    caplog.set_level(logging.WARNING)

    # Act
    container = build_test_container()

    # Assert
    assert container.registry.middleware_deps.screening is None
    assert container.screening_runtime is None
    spec = container.registry.get_spec(ASSISTANT_ID)
    main_names = middleware_names(
        build_main_middlewares(spec.capabilities, deps=container.registry.middleware_deps),
    )
    assert 'ToolScreeningMiddleware' not in main_names
    events = [record for record in caplog.records if vars(record).get('event') == 'screening_disabled_safety_conflict']
    assert len(events) == 1
    assert events[0].levelno == logging.ERROR
    assert vars(events[0])['error_type'] == 'ScreeningSafetyConflict'


def test_unknown_task_key_degrades_to_disabled(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Операционная ошибка конфигурации выключает слой с WARNING и не роняет старт."""
    # Arrange
    config = ScreeningConfig(
        enabled=True,
        tasks={'unknown_task': ScreeningTaskSection(enabled=True)},
    )
    _patch_config(monkeypatch, config)
    caplog.set_level(logging.WARNING)

    # Act
    container = build_test_container()

    # Assert
    assert container.registry.middleware_deps.screening is None
    assert container.screening_runtime is None
    events = [record for record in caplog.records if vars(record).get('event') == 'screening_disabled_misconfigured']
    assert len(events) == 1
    assert events[0].levelno == logging.WARNING
    assert vars(events[0])['error_type'] == 'ScreeningConfigurationError'
    assert 'неизвестные задачи' in vars(events[0])['reason']


async def test_enabled_fake_matches_disabled_tool_messages() -> None:
    """Fake-бэкенд не меняет tool-сообщения и финал относительно выключенного слоя."""
    # Arrange
    bundle = screening_factory.build_screening(
        _enabled_config(),
        side_effect_tools=(),
        specs=(),
    )
    assert bundle is not None
    messages = [_tool_call_message('call-1'), AIMessage(content='готово')]

    # Act
    disabled = await _run_agent(screening=None, messages=list(messages))
    enabled = await _run_agent(screening=bundle.binding, messages=list(messages))

    # Assert
    disabled_tools = _tool_messages(disabled)
    enabled_tools = _tool_messages(enabled)
    assert [(item.content, item.tool_call_id, item.status) for item in enabled_tools] == [
        (item.content, item.tool_call_id, item.status) for item in disabled_tools
    ]
    assert enabled['messages'][-1].content == disabled['messages'][-1].content == 'готово'


async def test_kill_switch_applies_to_warm_graph() -> None:
    """Kill на прогретом графе переводит следующий вызов в baseline без инференции."""
    # Arrange
    binding, runtime, model = _binding()
    messages = [
        _tool_call_message('call-1'),
        AIMessage(content='первый'),
        _tool_call_message('call-2'),
        AIMessage(content='второй'),
    ]
    fake_model = ToolSupportingFakeModel(messages=iter(messages))
    handle = await build_agent(
        _spec(),
        model=fake_model,
        deps=MiddlewareDependencies(screening=binding),
        tracing=False,
    )

    # Act
    first = await handle.ainvoke('Проверь секцию', run_id='run-warm', thread_id='thread-warm')
    runtime.kill('operator')
    second = await handle.ainvoke('Проверь секцию', run_id='run-warm', thread_id='thread-warm')

    # Assert
    assert [item.content for item in _tool_messages(first)] == ['ok']
    assert [item.content for item in _tool_messages(second)] == ['ok']
    assert model.calls == 1


class _Policy:
    """Политика пользовательского MCP-каталога в тесте."""

    enabled = True


class _EmptyService:
    """Пользовательский MCP-каталог без инструментов."""

    policy = _Policy()

    async def exposed_tools(self, user_id: str) -> list[Any]:
        del user_id
        return []

    def revision_for(self, exposed: list[Any]) -> str:
        del exposed
        return ''

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        del user_id, server_id, tool_name
        return True


async def test_per_user_graph_inherits_screening_binding() -> None:
    """Per-user граф получает screening через deps реестра, как и реестровый handle."""
    # Arrange
    bundle = screening_factory.build_screening(_enabled_config(), side_effect_tools=(), specs=())
    assert bundle is not None

    def _provider(deps: MiddlewareDependencies) -> UserAgentProvider:
        spec = AgentSpec(
            name='peruser_screening',
            system_prompt='Ты тестовый ассистент.',
            capabilities=AgentCapabilities(todo_list=False),
        )
        registry = AgentRegistry([spec])
        registry.bind_middleware_deps(deps)
        return UserAgentProvider(
            registry=registry,
            service=cast('Any', _EmptyService()),
            secrets=None,
            builtin_providers=frozenset({'ollama'}),
            model_builder=lambda *_: ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')])),
        )

    # Act
    with_binding = await _provider(MiddlewareDependencies(screening=bundle.binding)).resolve(
        'peruser_screening',
        'usr-1',
        provider='ollama',
    )
    without_binding = await _provider(MiddlewareDependencies()).resolve(
        'peruser_screening',
        'usr-1',
        provider='ollama',
    )

    # Assert
    assert 'ToolScreeningMiddleware' in with_binding.middleware
    assert 'ToolScreeningMiddleware' not in without_binding.middleware
