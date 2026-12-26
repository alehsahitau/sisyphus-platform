"""Generic-выбор feedback-аннотатора по возможностям выбранного backend'а."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from src.infrastructure.observability.phoenix_annotations import RepositoryRunTraceLookup
from src.infrastructure.observability.registry import get_backend

if TYPE_CHECKING:
    from src.application.conversations.ports import FeedbackAnnotationPort, RunTraceLookupPort
    from src.application.runs.ports import RunRepositoryPort
    from src.infrastructure.config.observability import ObservabilityConfig


def build_feedback_annotation_binding(
    config: ObservabilityConfig,
    *,
    runs: RunRepositoryPort,
) -> tuple[FeedbackAnnotationPort | None, RunTraceLookupPort | None]:
    """Вернуть пару annotator+lookup для активного backend'а либо `(None, None)`.

    Аннотация включается только при `enabled` и capability `feedback=True`
    выбранного адаптера; `feedback_sink()` дополнительно проверяет opt-in
    флаги и секреты конкретного backend'а. MLflow/Opik capability не заявляют
    и никогда не включаются здесь по ошибке.
    """
    if not config.enabled:
        return None, None
    backend = get_backend(config.backend, config=config)
    if not backend.capabilities.feedback:
        return None, None
    sink = backend.feedback_sink()
    if sink is None:
        return None, None
    return cast('FeedbackAnnotationPort', sink), RepositoryRunTraceLookup(runs=runs)


__all__ = ['build_feedback_annotation_binding']
