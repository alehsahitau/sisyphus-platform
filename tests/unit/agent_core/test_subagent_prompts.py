"""Промпты субагентов: реестр переопределяет дефолт спеки и валидирует ключи."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from src.agent_core import AgentRegistry, AgentRuntimeConfig, SubAgentSpec
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.settings import CapabilityDefaults
from src.agent_core.agents.subagents import _resolve_subagent_spec, build_declarative_subagents
from src.agent_core.prompts import (
    PromptRegistry,
    default_prompt_registry,
    load_configured_subagent_prompts,
)
from src.agent_core.registry import register_default_specs
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


@pytest.fixture(autouse=True)
def _clean_registry() -> object:
    """Изолировать глобальные переопределения между тестами."""
    registry = default_prompt_registry()
    registry.clear_subagent_prompts()
    yield
    registry.clear_subagent_prompts()


def _spec() -> SubAgentSpec:
    """Спека субагента с дефолтным промптом из кода."""
    return SubAgentSpec(
        name='worker',
        description='Выполняет узкую проверку.',
        system_prompt='Код: дефолтный промпт субагента.',
    )


def test_registry_prompt_overrides_spec_default() -> None:
    """Промпт из реестра побеждает `SubAgentSpec.system_prompt`."""
    default_prompt_registry().register_subagent_prompt('parent/worker', 'Реестр: строгий промпт.')

    [entry] = build_declarative_subagents([_spec()], parent_name='parent')

    assert entry['system_prompt'] == 'Реестр: строгий промпт.'


def test_without_override_spec_prompt_is_used() -> None:
    """Без записи в реестре поведение не меняется."""
    [entry] = build_declarative_subagents([_spec()], parent_name='parent')

    assert entry['system_prompt'] == 'Код: дефолтный промпт субагента.'


def test_configuration_source_registers_override() -> None:
    """Источник переопределения — `AgentRuntimeConfig.subagent_prompts`."""
    config = AgentRuntimeConfig(subagent_prompts={'parent/worker': 'Конфиг: промпт.'})

    registry = load_configured_subagent_prompts(config, registry=PromptRegistry())

    assert registry.subagent_prompt('parent', 'worker', default='fallback') == 'Конфиг: промпт.'


def test_unknown_key_fails_build() -> None:
    """Ключ на несуществующего субагента — ошибка сборки, а не тихий фолбэк."""
    registry = PromptRegistry()
    registry.register_subagent_prompt('ghost/worker', 'Промпт.')

    with pytest.raises(ValueError, match='неизвестные пары'):
        registry.validate_subagent_prompt_keys({'parent/worker'})


def test_register_default_specs_rejects_unknown_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сборка продуктового реестра отвергает неизвестный ключ промпта."""
    config = AgentRuntimeConfig(subagent_prompts={'ghost/worker': 'Промпт.'})
    monkeypatch.setattr(AgentRuntimeConfig, 'load', classmethod(lambda cls, **_kwargs: config))

    with pytest.raises(ValueError, match='неизвестные пары'):
        register_default_specs(AgentRegistry())


def test_reload_replaces_snapshot_and_removes_old_override() -> None:
    """Повторная загрузка конфигурации удаляет override, исчезнувший из `[subagent_prompts]`."""
    # Arrange
    with_override = AgentRuntimeConfig(subagent_prompts={'parent/worker': 'Первый override.'})
    without_override = AgentRuntimeConfig(subagent_prompts={})
    load_configured_subagent_prompts(with_override)

    # Act
    load_configured_subagent_prompts(without_override)

    # Assert
    assert default_prompt_registry().subagent_prompt('parent', 'worker', default='default') == 'default'
    assert default_prompt_registry().subagent_prompt_spec('parent', 'worker') is None


def test_reload_is_atomic_on_invalid_override() -> None:
    """Ошибка в новой записи не затирает прежний валидный снимок override'ов."""
    # Arrange
    load_configured_subagent_prompts(AgentRuntimeConfig(subagent_prompts={'parent/worker': 'Валидный.'}))
    broken = AgentRuntimeConfig(subagent_prompts={'parent/worker': 'Новый валидный.', 'bad-key': 'Текст.'})

    # Act + Assert
    with pytest.raises(ValueError, match='<agent>/<subagent>'):
        load_configured_subagent_prompts(broken)
    assert default_prompt_registry().subagent_prompt('parent', 'worker', default='default') == 'Валидный.'


def test_empty_template_is_rejected() -> None:
    """Пустой промпт отвергается на регистрации."""
    registry = PromptRegistry()

    with pytest.raises(ValueError, match='пуст'):
        registry.register_subagent_prompt('parent/worker', '   ')


async def test_runtime_override_carries_prompt_name_and_version_to_handle() -> None:
    """Override из runtime-конфига даёт реальные `prompt.name`/`prompt.version` в metadata."""
    # Arrange
    runtime = AgentRuntimeConfig(
        subagent_prompts={'custom_parent/worker': 'Runtime: переопределённый промпт.'},
        capabilities=CapabilityDefaults(todo_list=False, summarization=False, filesystem_mode='none'),
        subagent_capabilities=CapabilityDefaults(
            todo_list=False,
            summarization=False,
            filesystem_mode='none',
            model_call_limit=15,
            tool_call_limit=10,
        ),
    )
    load_configured_subagent_prompts(runtime)
    spec = _spec()
    effective = _resolve_subagent_spec(
        spec,
        config=runtime,
        parent_tools=(),
        parent_name='custom_parent',
    )
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    # Act
    handle = await build_agent(effective, model=model, config=runtime, tracing=False)

    # Assert
    assert effective.system_prompt == 'Runtime: переопределённый промпт.'
    assert handle.prompt_template is not None
    assert handle.prompt_template.name == 'custom_parent/worker'
    assert handle.prompt_template.version == '1.0.0'
    assert handle.base_metadata['prompt_name'] == 'custom_parent/worker'
    assert handle.base_metadata['prompt_version'] == '1.0.0'
