"""Generic feedback-wiring: выбор sink по возможностям backend'а и порт."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from src.application.conversations.ports import FeedbackAnnotationPort, RunTraceLookupPort
from src.infrastructure.config.observability import (
    LangfuseSection,
    MLflowSection,
    ObservabilityConfig,
    OpikSection,
    PhoenixSection,
)
from src.infrastructure.observability import (
    LangfuseBackend,
    LangfuseFeedbackSink,
    PhoenixFeedbackAnnotator,
    RepositoryRunTraceLookup,
    build_feedback_annotation_binding,
)
from tests.support.storage import InMemoryRunRepository


def test_langfuse_capabilities_require_secret_and_feedback_flag() -> None:
    """Capability feedback активна только с секретом и включённой опцией."""
    without_secret = LangfuseBackend(
        ObservabilityConfig(
            backend='langfuse',
            langfuse=LangfuseSection(base_url='https://langfuse.example.test', project_id='project-1'),
        )
    )
    disabled = LangfuseBackend(
        ObservabilityConfig(
            backend='langfuse',
            langfuse=LangfuseSection(
                base_url='https://langfuse.example.test',
                project_id='project-1',
                secret_key=SecretStr('sk-lf-secret'),
                feedback_enabled=False,
            ),
        )
    )
    enabled = LangfuseBackend(
        ObservabilityConfig(
            backend='langfuse',
            langfuse=LangfuseSection(
                base_url='https://langfuse.example.test',
                project_id='project-1',
                secret_key=SecretStr('sk-lf-secret'),
                feedback_enabled=True,
            ),
        )
    )

    assert without_secret.capabilities.feedback is False
    assert without_secret.capabilities.feedback_reason == 'missing_secret'
    assert disabled.capabilities.feedback is False
    assert disabled.capabilities.feedback_reason == 'feedback_disabled'
    assert enabled.capabilities.feedback is True


def test_feedback_sinks_conform_to_application_ports() -> None:
    """Phoenix и Langfuse sinks структурно соответствуют feedback-порту."""
    phoenix = PhoenixFeedbackAnnotator(
        config=ObservabilityConfig(
            backend='phoenix',
            phoenix=PhoenixSection(
                collector_endpoint='https://phoenix.example.test:6006',
                feedback_annotations_enabled=True,
            ),
        ).phoenix_compat()
    )
    langfuse = LangfuseFeedbackSink(
        base_url='https://langfuse.example.test',
        secret_key=SecretStr('sk-lf-secret'),
    )

    assert isinstance(phoenix, FeedbackAnnotationPort)
    assert isinstance(langfuse, FeedbackAnnotationPort)
    assert isinstance(RepositoryRunTraceLookup(runs=InMemoryRunRepository()), RunTraceLookupPort)


def test_feedback_binding_selects_phoenix_when_opt_in() -> None:
    """Phoenix с флагом даёт существующий annotator и lookup."""
    config = ObservabilityConfig(
        backend='phoenix',
        phoenix=PhoenixSection(
            collector_endpoint='https://phoenix.example.test:6006',
            feedback_annotations_enabled=True,
        ),
    )
    runs = InMemoryRunRepository()

    sink, lookup = build_feedback_annotation_binding(config, runs=runs)

    assert isinstance(sink, PhoenixFeedbackAnnotator)
    assert isinstance(lookup, RepositoryRunTraceLookup)


def test_feedback_binding_selects_langfuse_when_enabled() -> None:
    """Langfuse с секретом и feedback даёт Scores API sink."""
    config = ObservabilityConfig(
        backend='langfuse',
        langfuse=LangfuseSection(
            base_url='https://langfuse.example.test',
            project_id='project-1',
            secret_key=SecretStr('sk-lf-secret'),
            feedback_enabled=True,
        ),
    )

    sink, lookup = build_feedback_annotation_binding(config, runs=InMemoryRunRepository())

    assert isinstance(sink, LangfuseFeedbackSink)
    assert isinstance(lookup, RepositoryRunTraceLookup)


@pytest.mark.parametrize(
    'config',
    [
        ObservabilityConfig(backend='phoenix'),
        ObservabilityConfig(
            backend='langfuse',
            langfuse=LangfuseSection(base_url='https://langfuse.example.test', project_id='project-1'),
        ),
        ObservabilityConfig(
            backend='langfuse',
            langfuse=LangfuseSection(
                base_url='https://langfuse.example.test',
                project_id='project-1',
                secret_key=SecretStr('sk-lf-secret'),
                feedback_enabled=False,
            ),
        ),
        ObservabilityConfig(
            backend='mlflow',
            mlflow=MLflowSection(base_url='https://mlflow.example.test', experiment_id='42'),
        ),
        ObservabilityConfig(
            backend='opik',
            opik=OpikSection(
                base_url='https://opik.example.test',
                api_key=SecretStr('opik-key'),
                project_name='project-1',
                workspace='workspace-1',
            ),
        ),
        ObservabilityConfig(
            enabled=False,
            backend='phoenix',
            phoenix=PhoenixSection(feedback_annotations_enabled=True),
        ),
    ],
    ids=['phoenix-no-flag', 'langfuse-no-secret', 'langfuse-disabled', 'mlflow', 'opik', 'disabled'],
)
def test_feedback_binding_returns_none_without_active_capability(config: ObservabilityConfig) -> None:
    """Без активной feedback-capability/opt-in возвращается `(None, None)`."""
    result: tuple[Any, Any] = build_feedback_annotation_binding(config, runs=InMemoryRunRepository())

    assert result == (None, None)
