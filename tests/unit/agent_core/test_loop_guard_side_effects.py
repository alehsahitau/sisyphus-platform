"""LoopGuardMiddleware должен знать полный набор side-effect инструментов.

`interrupt_on` — только HITL-часть списка. Инструменты с побочными эффектами
без HITL (declarative `side_effect_tools` из composition root) тоже нельзя
блокировать как цикл: это сорвало бы уже разрешённую операцию. Тесты выше
проверяют, что root- и subagent-билдеры передают в guard объединение обоих
наборов, а не только `interrupt_on`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.agent_core.agents import (
    AgentCapabilities,
    AsyncSubAgentSpec,
    PreActionReviewerSpec,
    build_main_middlewares,
    build_middlewares_for_subagent_spec,
    build_reviewer_middlewares,
    build_subagent_middlewares,
)
from src.agent_core.agents.middlewares.loop_guard import LoopGuardMiddleware

if TYPE_CHECKING:
    from collections.abc import Sequence


def _loop_guard(stack: Sequence[Any]) -> LoopGuardMiddleware:
    """Найти LoopGuardMiddleware в собранном стеке."""
    for middleware in stack:
        if isinstance(middleware, LoopGuardMiddleware):
            return middleware
    raise AssertionError('LoopGuardMiddleware отсутствует в стеке')


def _capabilities() -> AgentCapabilities:
    """Способности с HITL- и non-HITL инструментами побочного действия."""
    return AgentCapabilities(
        side_effect_tools=('propose_memory', 'propose_support_issue'),
        interrupt_on={'propose_support_issue': True},
    )


def test_main_builder_passes_full_side_effect_set_to_loop_guard() -> None:
    """Корневой стек объединяет `side_effect_tools` и `interrupt_on`."""
    # Arrange
    capabilities = _capabilities()

    # Act
    guard = _loop_guard(build_main_middlewares(capabilities))

    # Assert
    assert guard.side_effect_tools == frozenset({'propose_memory', 'propose_support_issue'})


def test_subagent_and_reviewer_builders_forward_side_effect_tools() -> None:
    """Оба специализированных билдера прокидывают side-effect список в guard."""
    # Arrange
    side_effects = ('propose_memory', 'propose_procedure')

    # Act
    subagent_guard = _loop_guard(build_subagent_middlewares(think=False, side_effect_tools=side_effects))
    reviewer_guard = _loop_guard(build_reviewer_middlewares(side_effect_tools=side_effects))

    # Assert
    assert subagent_guard.side_effect_tools == frozenset(side_effects)
    assert reviewer_guard.side_effect_tools == frozenset(side_effects)


def test_subagent_spec_builders_pass_declared_side_effects_and_interrupt_tools() -> None:
    """Declarative-сборка субагента и ревьюера видит объединение своих наборов."""
    # Arrange
    capabilities = _capabilities()
    expected = frozenset({'propose_memory', 'propose_support_issue'})
    worker_spec = AsyncSubAgentSpec(
        name='subagent.worker',
        description='Выполняет подзадачу.',
        system_prompt='Ты рабочий субагент.',
        capabilities=AgentCapabilities(
            allow_user_mcp=False,
            side_effect_tools=('propose_memory', 'propose_support_issue'),
        ),
    )
    reviewer_spec = PreActionReviewerSpec(
        name='reviewer',
        description='Проверяет результат.',
        system_prompt='Ты ревьюер.',
        capabilities=capabilities,
    )

    # Act
    worker_guard = _loop_guard(build_middlewares_for_subagent_spec(worker_spec))
    reviewer_guard = _loop_guard(build_middlewares_for_subagent_spec(reviewer_spec))

    # Assert
    assert worker_guard.side_effect_tools == expected
    assert reviewer_guard.side_effect_tools == expected
