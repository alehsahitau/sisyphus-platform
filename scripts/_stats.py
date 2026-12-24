"""Общие статистические примитивы и имена checkpoint-хранилища для ops/load.

Один алгоритм percentile и один словарь таблиц/колонок нужны, чтобы замеры
checkpoint, нагрузочные отчёты и триггеры фазы 4 не расходились в округлении
и не читали разные колонки LangGraph.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['CHECKPOINT_TABLE_COLUMNS', 'latency_summary_ms', 'percentile']

#: Таблица checkpoint-хранилища → payload-колонка, по которой считается размер.
CHECKPOINT_TABLE_COLUMNS: dict[str, str] = {
    'checkpoints': 'checkpoint',
    'checkpoint_blobs': 'blob',
    'checkpoint_writes': 'blob',
}


def percentile[T: (int, float)](values: Sequence[T], fraction: float) -> T:
    """Вернуть значение ближайшего ранга (nearest-rank) без интерполяции.

    Для `p50` из двух значений это меньшее, для `p95` — большее; пустой список
    даёт `0`. Единый алгоритм для `checkpoint_metrics`, `graph_load` и
    `phase4_load_probe`.
    """
    if not values:
        return cast('T', 0)
    ordered = sorted(values)
    rank = math.ceil(fraction * len(ordered)) - 1
    return ordered[min(max(rank, 0), len(ordered) - 1)]


def latency_summary_ms(values: Sequence[float]) -> dict[str, float]:
    """Собрать p50/p95/max в миллисекундах из значений в секундах."""
    return {
        'p50_ms': round(percentile(values, 0.5) * 1000, 1),
        'p95_ms': round(percentile(values, 0.95) * 1000, 1),
        'max_ms': round((max(values) if values else 0.0) * 1000, 1),
    }
