"""Тесты домена (часть старого монолита)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.agent_core.agents.settings import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    PreActionReviewerSpec,
)
from src.domain.exceptions import (
    InvalidOnboardingTransitionError,
)
from src.domain.value_objects import (
    OnboardingStatus,
)


def test_agent_capabilities_and_reviewer_spec_pure_value_objects() -> None:
    """Спеки `AgentCapabilities` и `PreActionReviewerSpec` не вызывают `AgentRuntimeConfig.load()` при создании."""
    with patch.object(AgentRuntimeConfig, 'load', side_effect=AssertionError('load() called on spec init')):
        caps = AgentCapabilities(todo_list=False)
        reviewer = PreActionReviewerSpec(
            name='pure_reviewer',
            description='Pure value object reviewer',
            system_prompt='You are a pure reviewer.',
        )
        spec = AgentSpec(
            name='pure_main',
            system_prompt='You are a pure main agent.',
            capabilities=caps.model_copy(update={'pre_action_reviewers': (reviewer,)}),
        )

    assert spec.capabilities.todo_list is False
    assert reviewer.inherit_tools is False
    assert spec.capabilities.pre_action_reviewers == (reviewer,)

    runtime = AgentRuntimeConfig.load(
        capabilities=CapabilityDefaults(model_call_limit=33, todo_list=True),
    )
    resolved_caps = caps.resolve_with_runtime(runtime)
    assert resolved_caps.todo_list is False
    assert resolved_caps.model_call_limit == 33


def test_onboarding_status_state_machine() -> None:
    """Проверить допустимые и запрещённые переходы `OnboardingStatus`."""
    status = OnboardingStatus.REGISTERED.transition_to(OnboardingStatus.SKIPPED)
    status = status.transition_to(OnboardingStatus.ONBOARDED)
    assert status == OnboardingStatus.ONBOARDED

    with pytest.raises(InvalidOnboardingTransitionError):
        OnboardingStatus.REGISTERED.transition_to(OnboardingStatus.REGISTERED)
    with pytest.raises(InvalidOnboardingTransitionError):
        OnboardingStatus.ONBOARDED.transition_to(OnboardingStatus.SKIPPED)
