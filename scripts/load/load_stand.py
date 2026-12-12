"""Нагрузочный профиль prod-like стенда: очередь + PgBouncer + два worker'а.

Создаёт N пользователей по M запусков напрямую в `app.runs`/`app.run_inputs`
(как это делает UI после accept), ждёт терминальных статусов и печатает
queue wait, execution, throughput и максимальное перекрытие.

Запускается только против load-стенда: строки помечены префиксом и удаляются
после прогона (в том числе при ошибке).
"""

# ruff: noqa: E402 - sys.path расширяется до импорта src.*

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from psycopg import AsyncConnection, Error as PsycopgError

from src.infrastructure.config.env import load_env_file
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

__all__ = ['main', 'run_profile']

_AGENT = 'assistant'
_TERMINAL = ('completed', 'degraded', 'failed', 'cancelled', 'interrupted')


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _summary(values: Sequence[float]) -> dict[str, float]:
    return {
        'p50_ms': round(_percentile(values, 0.5) * 1000, 1),
        'p95_ms': round(_percentile(values, 0.95) * 1000, 1),
        'max_ms': round((max(values) if values else 0.0) * 1000, 1),
    }


def _max_overlap(intervals: Sequence[tuple[float, float]]) -> int:
    # На равном timestamp начало (+1) идёт раньше конца (-1): касающиеся
    # интервалы считаются перекрытием.
    points = sorted(
        [(start, 1) for start, _ in intervals] + [(end, -1) for _, end in intervals],
        key=lambda point: (point[0], -point[1]),
    )
    active = peak = 0
    for _, delta in points:
        active += delta
        peak = max(peak, active)
    return peak


async def _cleanup(conn: AsyncConnection[object], run_ids: Sequence[str], conversation_ids: Sequence[str]) -> None:
    """Удалить синтетические runs и связанную историю."""
    async with conn.cursor() as cur:
        await cur.execute(
            'DELETE FROM app.messages WHERE conversation_id = ANY(%s)',
            (list(conversation_ids),),
        )
        await cur.execute(
            'DELETE FROM app.conversations WHERE conversation_id = ANY(%s)',
            (list(conversation_ids),),
        )
        await cur.execute('DELETE FROM app.runs WHERE run_id = ANY(%s)', (list(run_ids),))


async def run_profile(  # noqa: C901, PLR0912, PLR0915 - линейный сценарий вставки/поллинга/метрик
    *,
    users: int,
    tasks: int,
    timeout_sec: float,
    prefix: str,
    keep: bool,
) -> dict[str, object]:
    """Создать запуски, дождаться финала и вернуть метрики."""
    dsn = os.getenv('DATABASE_URL', '').strip()
    if not dsn:
        raise RuntimeError('DATABASE_URL не задан')
    if users <= 0 or tasks <= 0:
        raise ValueError('users и tasks должны быть положительными')
    total = users * tasks
    now = datetime.now(tz=UTC)
    run_ids: list[str] = []
    conversation_ids: list[str] = []
    input_rows: list[tuple[str, str, str, str, str, datetime, datetime]] = []
    for user_index in range(users):
        for task_index in range(tasks):
            run_id = f'{prefix}-{user_index}-{task_index}'
            conversation_id = f'conv-{run_id}'
            run_ids.append(run_id)
            conversation_ids.append(conversation_id)
            input_rows.append(
                (run_id, conversation_id, f'thread-{run_id}', f'load-user-{user_index}', _AGENT, now, now)
            )

    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.executemany(
                    """
                    INSERT INTO app.runs (
                        run_id, conversation_id, thread_id, user_id, agent_id,
                        status, attempt, last_seq, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, 'accepted', 0, -1, %s, %s)
                    """,
                    input_rows,
                )
                await cur.executemany(
                    'INSERT INTO app.run_inputs (run_id, prompt, created_at) VALUES (%s, %s, %s)',
                    [(run_id, f'load-{run_id}', now) for run_id in run_ids],
                )

            started = time.monotonic()
            statuses: dict[str, int] = {}
            rows: list[tuple[Any, ...]] = []
            while True:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT run_id, status, created_at, started_at, finished_at
                          FROM app.runs
                         WHERE run_id = ANY(%s)
                        """,
                        (run_ids,),
                    )
                    rows = list(await cur.fetchall())
                statuses = {}
                for row in rows:
                    statuses[str(row[1])] = statuses.get(str(row[1]), 0) + 1
                if len(rows) == total and all(str(row[1]) in _TERMINAL for row in rows):
                    break
                if time.monotonic() - started > timeout_sec:
                    raise TimeoutError(f'не все запуски завершились за {timeout_sec}с: {statuses}')
                await asyncio.sleep(0.1)
            wall = time.monotonic() - started

            queue_wait: list[float] = []
            execution: list[float] = []
            intervals: list[tuple[float, float]] = []
            for row in rows:
                if row[3] is not None:
                    queue_wait.append(max(0.0, (row[3] - row[2]).total_seconds()))
                if row[3] is not None and row[4] is not None:
                    execution.append(max(0.0, (row[4] - row[3]).total_seconds()))
                    intervals.append((row[3].timestamp(), row[4].timestamp()))

            return {
                'input': {'users': users, 'runs': total},
                'output': {
                    'wall_sec': round(wall, 3),
                    'throughput_per_sec': round(total / max(wall, 1e-9), 2),
                    'statuses': statuses,
                    'max_overlap': _max_overlap(intervals),
                    'queue_wait': _summary(queue_wait),
                    'execution': _summary(execution),
                },
            }
        finally:
            if not keep:
                try:
                    await _cleanup(conn, run_ids, conversation_ids)
                except Exception as exc:  # noqa: BLE001 - не затирать исходную ошибку профиля
                    print(f'load cleanup failed: {type(exc).__name__}', file=sys.stderr)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Нагрузочный профиль очереди Sisyphus')
    parser.add_argument('--users', type=int, default=20)
    parser.add_argument('--tasks', type=int, default=5)
    parser.add_argument('--timeout', type=float, default=300.0)
    parser.add_argument('--prefix', default=f'load-{uuid4().hex[:8]}')
    parser.add_argument('--keep', action='store_true', help='не удалять созданные runs')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить профиль и напечатать JSON."""
    load_env_file()
    args = _parse_args(argv)
    print(
        f'[INFO] load: users={args.users} tasks={args.tasks} prefix={args.prefix} keep={args.keep}',
        file=sys.stderr,
    )
    try:
        result = run_compatible(
            run_profile(
                users=args.users,
                tasks=args.tasks,
                timeout_sec=args.timeout,
                prefix=args.prefix,
                keep=args.keep,
            )
        )
    except (TimeoutError, RuntimeError, ValueError, PsycopgError) as exc:
        print(f'[ERROR] load profile failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    statuses = result['output']['statuses']  # type: ignore[index]
    if not (isinstance(statuses, dict) and set(statuses) <= {'completed'}):
        print(f'[ERROR] не все запуски completed: {json.dumps(statuses, ensure_ascii=False)}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
