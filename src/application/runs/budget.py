"""Накопленный бюджет паузы HITL для следующего сегмента запуска."""

from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger(__name__)

__all__ = ['resume_budget']


def resume_budget(
    payload: dict[str, Any] | None,
    *,
    run_id: str = '',
) -> tuple[dict[str, int | float] | None, float]:
    """Достать usage и длительность предыдущих сегментов из `resume_payload`.

    Args:
        payload: `app.runs.resume_payload` (решения и/или бюджет).
        run_id: Запуск, к которому относится бюджет (для корреляции лога).

    Returns:
        Пару `(prior_usage, elapsed_sec)`; `(None, 0.0)`, если бюджета нет.
        Повреждённая длительность не обнуляется молча: бюджет сегмента
        завысился бы, поэтому причина остаётся в логе.
    """
    budget = (payload or {}).get('budget')
    if not isinstance(budget, dict):
        return None, 0.0
    usage = budget.get('usage')
    prior: dict[str, int | float] | None = None
    if isinstance(usage, dict):
        prior = {str(key): value for key, value in usage.items() if isinstance(value, int | float)}
    try:
        elapsed = float(budget.get('elapsed_sec') or 0.0)
    except (TypeError, ValueError) as exc:
        _log.warning(
            'resume_payload: длительность сегмента не прочитана, бюджет считается без неё',
            extra={'run_id': run_id, 'error_type': type(exc).__name__, 'code': 'resume_budget_corrupt'},
        )
        elapsed = 0.0
    return prior, max(0.0, elapsed)
