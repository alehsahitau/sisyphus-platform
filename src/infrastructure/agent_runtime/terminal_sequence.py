"""Сборка финального `message.final` и `run.terminal` для исполнителя.

Вынесено из `executor.py`, чтобы протокол исполнения оставался компактным:
здесь только честный финальный статус, оговорка, usage-поля и citations
непустого ответа.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.agents.middlewares.compaction_control import consume_compaction_result
from src.agent_core.agents.middlewares.degraded import consume_degraded_reason
from src.application.events import CitationPayload, EventKind, MessageFinalPayload, RunStatus, RuntimeEvent
from src.infrastructure.agent_runtime.stream_helpers import _set_span_metrics

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Any

    from src.application.citations import Citation
    from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator

__all__ = ['terminal_sequence']


def _build_usage_payload(
    accumulator: _ProjectionAccumulator,
    usage: dict[str, float | int] | None,
    *,
    provider: str,
    model_name: str,
    extra_caveat: str,
    extra_payload: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Собрать поля телеметрии и служебные метаданные `run.terminal`."""
    usage_payload: dict[str, Any] = {'usage': usage} if usage else {}
    run_metrics: dict[str, int] = {
        'tool_calls': accumulator.tool_call_count,
        'tool_failures': accumulator.tool_failure_count,
    }
    if accumulator.first_token_sec is not None:
        run_metrics['first_token_ms'] = int(accumulator.first_token_sec * 1000)
    usage_payload['metrics'] = run_metrics
    caveats = [text for text in (extra_caveat, accumulator.caveat_text()) if text]
    if caveats:
        usage_payload['answer_caveat'] = ' '.join(caveats)
    if provider:
        usage_payload['provider'] = provider
    if model_name:
        usage_payload['model'] = model_name
    if extra_payload:
        usage_payload.update(extra_payload)
    compaction_outcome = consume_compaction_result()
    context_payload = accumulator.context_snapshot_payload(compaction=compaction_outcome)
    if context_payload is not None:
        usage_payload['context'] = context_payload
    return usage_payload, run_metrics


def terminal_sequence(
    accumulator: _ProjectionAccumulator,
    usage: dict[str, float | int] | None,
    *,
    provider: str = '',
    model_name: str = '',
    extra_caveat: str = '',
    extra_payload: Mapping[str, Any] | None = None,
    forced_degraded_reason: str | None = None,
    citations: Sequence[Citation] = (),
) -> list[RuntimeEvent]:
    """Собрать финальный текст и терминальный статус (включая честный `degraded`).

    Оба источника — только текст модели: `streamed_text` собирается из
    AI-сообщений, поэтому вывод инструмента не может стать ответом при
    деградации без финального AI-сообщения. Citations — статус источника, а не
    полнота ответа: они прикрепляются к непустому (в том числе `degraded`)
    `message.final`; пустой/пробельный текст, ошибка и HITL-пауза citations не
    получают.
    """
    events: list[RuntimeEvent] = []
    final_text = accumulator.last_text or accumulator.streamed_text
    if final_text.strip():
        final: MessageFinalPayload = {'text': final_text}
        if citations:
            final['citations'] = [
                CitationPayload(kind=citation.kind, ref=citation.ref, status=citation.status) for citation in citations
            ]
        events.append(RuntimeEvent(EventKind.MESSAGE_FINAL, dict(final)))
    usage_payload, run_metrics = _build_usage_payload(
        accumulator,
        usage,
        provider=provider,
        model_name=model_name,
        extra_caveat=extra_caveat,
        extra_payload=extra_payload,
    )
    degraded = consume_degraded_reason()
    if forced_degraded_reason is not None:
        # Срыв предохранителя шагов конкретнее ранее записанной причины:
        # терминальный статус должен назвать именно её.
        degraded = forced_degraded_reason
    terminal_status = RunStatus.DEGRADED.value if degraded is not None else RunStatus.COMPLETED.value
    _set_span_metrics(
        usage,
        provider=provider,
        model_name=model_name,
        degraded_reason=degraded,
        run_metrics=run_metrics,
        run_status=terminal_status,
    )
    if degraded is not None:
        events.append(
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.DEGRADED.value, 'degraded_reason': degraded, **usage_payload},
            )
        )
    else:
        events.append(
            RuntimeEvent(
                EventKind.RUN_TERMINAL,
                {'status': RunStatus.COMPLETED.value, **usage_payload},
            )
        )
    return events
