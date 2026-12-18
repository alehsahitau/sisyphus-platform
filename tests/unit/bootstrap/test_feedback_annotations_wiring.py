"""Composition root подключает аннотации оценок только при opt-in конфиге."""

from __future__ import annotations

from typing import Any

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.bootstrap.factories import assembly
from src.infrastructure.observability import PhoenixFeedbackAnnotator, RepositoryRunTraceLookup
from tests.support.container import build_test_container


def test_feedback_annotations_absent_by_default() -> None:
    """Без флага у use case нет annotator/lookup."""
    container = build_test_container()
    use_case = container.rate_assistant_message_use_case

    assert use_case._annotator is None
    assert use_case._trace_lookup is None


def test_feedback_annotations_wired_when_enabled(monkeypatch: Any) -> None:
    """При `enabled` и `feedback_annotations_enabled` собраны адаптеры и lookup."""
    config = PhoenixTracingConfig(
        enabled=True,
        feedback_annotations_enabled=True,
        collector_endpoint='https://phoenix.example.test:6006',
    )
    monkeypatch.setattr(
        assembly.PhoenixTracingConfig,
        'load',
        classmethod(lambda cls, **kwargs: config),
    )
    container = build_test_container()
    use_case = container.rate_assistant_message_use_case

    assert isinstance(use_case._annotator, PhoenixFeedbackAnnotator)
    assert isinstance(use_case._trace_lookup, RepositoryRunTraceLookup)
