"""`AgentRegistry`: смена middleware-зависимостей инвалидирует кэш handle'ов."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from src.agent_core.registry import ASSISTANT_ID, AgentRegistry, register_default_specs


async def test_middleware_deps_rebinding_does_not_cache_stale_handle() -> None:
    """Handle, собранный параллельно со сменой middleware-deps, не остаётся в кэше."""
    # Arrange: привязка меняется прямо во время сборки графа.
    registry = register_default_specs(AgentRegistry())
    registry.bind_middleware_deps(object())
    builds = 0

    async def _fake_build_agent(spec: Any, **kwargs: Any) -> Any:
        nonlocal builds
        del kwargs
        builds += 1
        registry.bind_middleware_deps(object())
        handle = MagicMock()
        handle.name = spec.name
        return handle

    # Act: два последовательных запроса одного и того же handle.
    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        await registry.get_handle(ASSISTANT_ID)
        await registry.get_handle(ASSISTANT_ID)

    # Assert: stale handle не закэширован, второй запрос собрал граф заново.
    assert builds == 2


def test_middleware_deps_property_exposes_bound_object() -> None:
    """Аксессор отдаёт тот же объект зависимостей и текущее поколение привязки."""
    # Arrange: реестр и объект зависимостей.
    registry = AgentRegistry()
    deps = object()

    # Act: привязка зависимостей.
    registry.bind_middleware_deps(deps)

    # Assert: отдан тот же объект без копирования, поколение сдвинуто.
    assert registry.middleware_deps is deps
    assert registry.binding_generation == 1


async def test_same_middleware_deps_keeps_cached_handle() -> None:
    """Повторная привязка того же объекта не сбрасывает кэш и не сдвигает поколение."""
    # Arrange: один и тот же объект зависимостей привязан дважды.
    registry = register_default_specs(AgentRegistry())
    deps = object()
    registry.bind_middleware_deps(deps)
    builds = 0

    async def _fake_build_agent(spec: Any, **kwargs: Any) -> Any:
        nonlocal builds
        del kwargs
        builds += 1
        handle = MagicMock()
        handle.name = spec.name
        return handle

    # Act: второй запрос после повторной привязки того же объекта.
    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        first = await registry.get_handle(ASSISTANT_ID)
        registry.bind_middleware_deps(deps)
        second = await registry.get_handle(ASSISTANT_ID)

    # Assert: кэш не тронут, граф собран один раз.
    assert builds == 1
    assert first is second


def test_clear_cache_bumps_binding_generation_for_derived_caches() -> None:
    """Сброс кэша графов сдвигает поколение: per-user кэш не отдаёт старый профиль."""
    # Arrange
    registry = AgentRegistry()
    before = registry.binding_generation

    # Act
    registry.clear_cache()

    # Assert
    assert registry.binding_generation == before + 1


def test_idempotent_registration_does_not_bump_generation() -> None:
    """Повторная регистрация той же спеки не сбрасывает derived-кэши."""
    # Arrange
    spec = AgentSpec(name='same_agent', system_prompt='Ты агент.')
    registry = AgentRegistry([spec])
    before = registry.binding_generation

    # Act
    registry.register(spec.model_copy())

    # Assert
    assert registry.binding_generation == before


def test_changed_spec_bumps_binding_generation_and_drops_handle() -> None:
    """Замена спеки с новыми capabilities инвалидирует поколение и handle."""
    # Arrange
    spec = AgentSpec(
        name='changing_agent',
        system_prompt='Ты агент.',
        capabilities=AgentCapabilities(todo_list=True),
    )
    registry = AgentRegistry([spec])
    before = registry.binding_generation
    updated = spec.model_copy(
        update={'capabilities': spec.capabilities.model_copy(update={'interrupt_on': {'tool_a': True}})}
    )

    # Act
    registry.register(updated)

    # Assert
    assert registry.binding_generation == before + 1
    assert registry.get_spec('changing_agent') is updated
