"""Probe polling QPS и ожидания пула для триггеров фазы 4.

Это синтетический pre-production сигнал: клиенты берут соединение из общего
`AsyncConnectionPool` и выполняют тот же bounded-запрос `app.run_events`, что и
UI. В production метрика пула закрывается `get_stats()` общего пула приложения;
probe нужен, чтобы проверить пороги до production.

    PHASE4_DATABASE_URL=postgresql://... \
        uv run python scripts/load/phase4_load_probe.py --clients 40 --seconds 5 --target-qps 1200

Коды выхода: 0 — успех, 2 — конфигурация/БД.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402
from scripts.ops.phase4_triggers import POLLING_QPS_LIMIT, POOL_WAIT_P95_LIMIT_MS  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_DSN_ENV = 'PHASE4_DATABASE_URL'
_SQL = (
    'SELECT run_id, seq, event_id, kind, schema_version, payload '
    'FROM app.run_events WHERE run_id = %s AND seq > %s ORDER BY seq LIMIT 200'
)


def _percentile(values: Sequence[float], fraction: float) -> float:
    """Ближайший ранг."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _summary(values: Sequence[float]) -> dict[str, float]:
    """p50/p95/max в миллисекундах."""
    return {
        'p50_ms': round(_percentile(values, 0.5) * 1000, 1),
        'p95_ms': round(_percentile(values, 0.95) * 1000, 1),
        'max_ms': round((max(values) if values else 0.0) * 1000, 1),
    }


async def _client(
    pool: Any,
    *,
    deadline: float,
    interval: float,
    run_id: str,
    waits: list[float],
    queries: list[float],
    counters: dict[str, int],
) -> None:
    """Один клиент: rate-limited polling до общего дедлайна."""
    while time.monotonic() < deadline:
        started = time.perf_counter()
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                waits.append(time.perf_counter() - started)
                query_started = time.perf_counter()
                await cur.execute(_SQL, (run_id, -1))
                await cur.fetchall()
                queries.append(time.perf_counter() - query_started)
                counters['queries'] += 1
        except Exception:  # noqa: BLE001 - probe считает ошибки, а не падает
            counters['errors'] += 1
        await asyncio.sleep(interval)


async def _run(args: argparse.Namespace) -> dict[str, object]:
    """Открыть пул, прогнать клиентов и собрать отчёт."""
    dsn = os.getenv(_DSN_ENV, '').strip()
    if not dsn:
        raise RuntimeError(f'задайте {_DSN_ENV}')
    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        conninfo=dsn,
        min_size=args.pool_size,
        max_size=args.pool_size,
        open=False,
        kwargs={'autocommit': True, 'row_factory': dict_row},
    )
    await pool.open(wait=True)
    deadline = time.monotonic() + args.seconds
    interval = max(0.0, args.clients / max(args.target_qps, 1.0))
    waits: list[float] = []
    queries: list[float] = []
    counters = {'queries': 0, 'errors': 0}
    started = time.monotonic()
    try:
        await asyncio.gather(
            *(
                _client(
                    pool,
                    deadline=deadline,
                    interval=interval,
                    run_id=args.run_id,
                    waits=waits,
                    queries=queries,
                    counters=counters,
                )
                for _ in range(args.clients)
            )
        )
        elapsed = max(time.monotonic() - started, 1e-9)
        stats = pool.get_stats()
    finally:
        await pool.close()
    qps = counters['queries'] / elapsed
    wait_summary = _summary(waits)
    return {
        'synthetic': True,
        'clients': args.clients,
        'seconds': round(elapsed, 2),
        'target_qps': args.target_qps,
        'achieved_qps': round(qps, 1),
        'pool_wait': wait_summary,
        'query': _summary(queries),
        'errors': counters['errors'],
        'thresholds': {'polling_qps': POLLING_QPS_LIMIT, 'pool_wait_p95_ms': POOL_WAIT_P95_LIMIT_MS},
        'pool_stats': stats,
        'generated_at': datetime.now(tz=UTC).isoformat(),
    }


def phase4_metrics(report: Mapping[str, Any]) -> dict[str, float | None]:
    """Подмножество отчёта, которое принимает `phase4_triggers --metrics`.

    Отсутствующее измерение остаётся `null`, а не превращается в ноль.
    """
    pool_wait = report.get('pool_wait') or {}
    qps = report.get('achieved_qps')
    wait_p95 = pool_wait.get('p95_ms')
    return {
        'polling_qps': float(qps) if qps is not None else None,
        'pool_wait_p95_ms': float(wait_p95) if wait_p95 is not None else None,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разобрать параметры probe."""
    parser = argparse.ArgumentParser(description='Probe QPS/pool wait фазы 4')
    parser.add_argument('--clients', type=int, default=40)
    parser.add_argument('--seconds', type=float, default=5.0)
    parser.add_argument('--target-qps', type=float, default=1200.0)
    parser.add_argument('--pool-size', type=int, default=10)
    parser.add_argument('--run-id', default='phase4-probe')
    parser.add_argument('--metrics-out', type=Path, default=None, help='куда записать phase4-совместимые метрики')
    args = parser.parse_args(argv)
    if args.clients <= 0 or args.seconds <= 0 or args.pool_size <= 0 or args.target_qps <= 0:
        parser.error('clients/seconds/pool-size/target-qps должны быть положительными')
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить probe и напечатать JSON."""
    args = _parse_args(argv)
    dsn = os.getenv(_DSN_ENV, '').strip()
    try:
        report = asyncio.run(_run(args), loop_factory=asyncio.SelectorEventLoop)
        if args.metrics_out is not None:
            args.metrics_out.write_text(json.dumps(phase4_metrics(report), ensure_ascii=False), encoding='utf-8')
    except Exception as exc:  # noqa: BLE001 - CLI без секретов
        print(f'phase4_load_probe: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
