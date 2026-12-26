"""Composition root подключает аннотации оценок через выбранный backend."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from src.bootstrap.factories import assembly
from src.infrastructure.config.observability import (
    LangfuseSection,
    MLflowSection,
    ObservabilityConfig,
    OpikSection,
    PhoenixSection,
)
from src.infrastructure.observability import (
    LangfuseFeedbackSink,
    PhoenixFeedbackAnnotator,
    RepositoryRunTraceLookup,
)
from tests.support.container import build_test_container


def _wire(monkeypatch: pytest.MonkeyPatch, config: ObservabilityConfig) -> Any:
    """Собрать тестовый контейнер с заданной neutral-конфигурацией."""
    monkeypatch.setattr(assembly, 'resolve_observability_config', lambda: config)
    return build_test_container().rate_assistant_message_use_case


def test_feedback_annotations_absent_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без opt-in флага у use case нет annotator/lookup."""
    use_case = _wire(monkeypatch, ObservabilityConfig())

    assert use_case._annotator is None
    assert use_case._trace_lookup is None


def test_feedback_annotations_wired_for_phoenix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phoenix с `feedback_annotations_enabled` даёт существующий annotator и lookup."""
    config = ObservabilityConfig(
        enabled=True,
        backend='phoenix',
        phoenix=PhoenixSection(
            collector_endpoint='https://phoenix.example.test:6006',
            feedback_annotations_enabled=True,
        ),
    )

    use_case = _wire(monkeypatch, config)

    assert isinstance(use_case._annotator, PhoenixFeedbackAnnotator)
    assert isinstance(use_case._trace_lookup, RepositoryRunTraceLookup)


def test_feedback_annotations_wired_for_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Langfuse с секретом и включённым feedback даёт Scores API sink и lookup."""
    config = ObservabilityConfig(
        enabled=True,
        backend='langfuse',
        langfuse=LangfuseSection(
            base_url='https://langfuse.example.test',
            project_id='project-1',
            secret_key=SecretStr('sk-lf-secret'),
            feedback_enabled=True,
        ),
    )

    use_case = _wire(monkeypatch, config)

    assert isinstance(use_case._annotator, LangfuseFeedbackSink)
    assert isinstance(use_case._trace_lookup, RepositoryRunTraceLookup)


def test_feedback_annotations_absent_without_langfuse_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Langfuse без секрета не включает feedback даже при `feedback_enabled=true`."""
    config = ObservabilityConfig(
        enabled=True,
        backend='langfuse',
        langfuse=LangfuseSection(
            base_url='https://langfuse.example.test',
            project_id='project-1',
            feedback_enabled=True,
        ),
    )

    use_case = _wire(monkeypatch, config)

    assert use_case._annotator is None
    assert use_case._trace_lookup is None


def test_feedback_annotations_absent_when_langfuse_feedback_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явное отключение feedback Langfuse скрывает annotator при наличии секрета."""
    config = ObservabilityConfig(
        enabled=True,
        backend='langfuse',
        langfuse=LangfuseSection(
            base_url='https://langfuse.example.test',
            project_id='project-1',
            secret_key=SecretStr('sk-lf-secret'),
            feedback_enabled=False,
        ),
    )

    use_case = _wire(monkeypatch, config)

    assert use_case._annotator is None
    assert use_case._trace_lookup is None


@pytest.mark.parametrize(
    'config',
    [
        ObservabilityConfig(
            enabled=True,
            backend='mlflow',
            mlflow=MLflowSection(base_url='https://mlflow.example.test', experiment_id='42'),
        ),
        ObservabilityConfig(
            enabled=True,
            backend='opik',
            opik=OpikSection(
                base_url='https://opik.example.test',
                api_key=SecretStr('opik-key'),
                project_name='project-1',
                workspace='workspace-1',
            ),
        ),
    ],
    ids=['mlflow', 'opik'],
)
def test_feedback_annotations_not_falsely_enabled_for_mlflow_and_opik(
    monkeypatch: pytest.MonkeyPatch,
    config: ObservabilityConfig,
) -> None:
    """Backend'ы без feedback capability не получают annotator/lookup."""
    use_case = _wire(monkeypatch, config)

    assert use_case._annotator is None
    assert use_case._trace_lookup is None


def test_feedback_annotations_absent_when_observability_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенная наблюдаемость не подключает annotator даже с флагом Phoenix."""
    config = ObservabilityConfig(
        enabled=False,
        backend='phoenix',
        phoenix=PhoenixSection(feedback_annotations_enabled=True),
    )

    use_case = _wire(monkeypatch, config)

    assert use_case._annotator is None
    assert use_case._trace_lookup is None
