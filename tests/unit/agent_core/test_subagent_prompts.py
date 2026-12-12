"""Промпты субагентов: реестр переопределяет дефолт спеки и валидирует ключи."""

from __future__ import annotations

import pytest

from src.agent_core import AgentRegistry, AgentRuntimeConfig, SubAgentSpec
from src.agent_core.agents.subagents import build_declarative_subagents
from src.agent_core.prompts import (
    PromptRegistry,
    default_prompt_registry,
    load_configured_subagent_prompts,
)
from src.agent_core.registry import register_default_specs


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


def test_register_default_specs_rejects_unknown_override() -> None:
    """Сборка продуктового реестра отвергает неизвестный ключ промпта."""
    default_prompt_registry().register_subagent_prompt('ghost/worker', 'Промпт.')

    with pytest.raises(ValueError, match='неизвестные пары'):
        register_default_specs(AgentRegistry())


def test_empty_template_is_rejected() -> None:
    """Пустой промпт отвергается на регистрации."""
    registry = PromptRegistry()

    with pytest.raises(ValueError, match='пуст'):
        registry.register_subagent_prompt('parent/worker', '   ')
