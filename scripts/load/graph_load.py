"""Нагрузка реального Deep Agents графа с fake-LLM для метрик checkpoint.

Скрипт не ходит в LLM и не пишет пользовательские данные: он собирает
production middleware-стек через `AgentRegistry`, подменяет модель
детерминированной fake-моделью и пишет checkpoints в указанную тестовую БД.

Запуск:
    GRAPH_LOAD_DATABASE_URL=postgresql://... \
        uv run python scripts/load/graph_load.py --threads 3 --turns 60

DSN обязателен и не берётся из `DATABASE_URL`: скрипт пишет в `langgraph.*` и
удаляет только свои thread_id. Код выхода: 0 — успех, 2 — конфигурация/БД.
"""

# ruff: noqa: E402 - sys.path расширяется до импорта src.*

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error
from src.agent_core.persistence import PersistenceConfig, create_postgres_persistence
from src.agent_core.registry import default_registry, register_default_specs
from src.agent_core.registry.specs import ASSISTANT_SPEC
from src.infrastructure.config import Environment
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

_DSN_ENV = 'GRAPH_LOAD_DATABASE_URL'
_PAYLOAD_UNIT = 'Ответ ассистента на пользовательский вопрос. ' * 40
_CHECKPOINT_COLUMNS = {
    'checkpoints': 'checkpoint',
    'checkpoint_blobs': 'blob',
    'checkpoint_writes': 'blob',
}


class _ToolSupportingFakeModel(GenericFakeChatModel):
    """Fake-модель, совместимая с обязательным bind_tools у deepagents."""

    model_name: str = 'fake-graph-load'
    provider_label: str = 'ollama'

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """Запомнить tools и вернуть себя, как реальный ChatModel."""
        del kwargs
        object.__setattr__(self, '_bound_tools', list(tools))
        return self

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        del stop, kwargs
        return {
            'ls_provider': self.provider_label,
            'ls_model_name': self.model_name,
            'ls_model_type': 'chat',
        }


def _fresh_messages() -> Iterator[AIMessage]:
    """Бесконечный поток свежих сообщений: cycle/один объект ломает append."""
    for index in count():
        # langchain-core 1.9 выдаёт сообщению автоматический id; для замера
        # checkpoint полезной нагрузки он не нужен и только раздувает payload.
        yield AIMessage(content=f'{_PAYLOAD_UNIT} #{index}', id=None)


def _percentile(values: Sequence[float], fraction: float) -> float:
    """Ближайший ранг, как в checkpoint_metrics."""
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


async def _checkpoint_sizes(pool: Any, prefix: str) -> dict[str, int]:
    """Размеры payload-колонок checkpoint по thread_id, как в checkpoint_metrics."""
    totals: dict[str, int] = {}
    for table, column in _CHECKPOINT_COLUMNS.items():
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT thread_id, coalesce(sum(pg_column_size({column})), 0)::bigint AS bytes '  # noqa: S608 - таблица и колонка из статического словаря
                f'FROM langgraph.{table} WHERE thread_id LIKE %s GROUP BY thread_id',
                (f'{prefix}%',),
            )
            rows = await cur.fetchall()
        for row in rows:
            thread = str(row['thread_id'])
            totals[thread] = totals.get(thread, 0) + int(row['bytes'] or 0)
    return totals


async def _row_count(pool: Any, prefix: str) -> int:
    """Число своих checkpoint-строк; после cleanup должно быть нулём."""
    total = 0
    for table in _CHECKPOINT_COLUMNS:
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT count(*) AS rows FROM langgraph.{table} WHERE thread_id LIKE %s',  # noqa: S608 - таблица из статического словаря
                (f'{prefix}%',),
            )
            row = await cur.fetchone()
        total += int(row['rows']) if row is not None else 0
    return total


async def _store_rows(pool: Any) -> int:
    """Число строк Store: fake-граф не должен писать память."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute('SELECT count(*) AS rows FROM langgraph.store')
        row = await cur.fetchone()
    return int(row['rows']) if row is not None else 0


async def _cleanup(pool: Any, prefix: str) -> None:
    """Удалить только checkpoint-строки своих thread_id."""
    for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'DELETE FROM langgraph.{table} WHERE thread_id LIKE %s',  # noqa: S608 - таблица из статического кортежа
                (f'{prefix}%',),
            )


def phase4_metrics(report: Mapping[str, Any]) -> dict[str, float | int | None]:
    """Подмножество отчёта, которое принимает `phase4_triggers --metrics`."""
    checkpoint = report.get('checkpoint') or {}
    aget_state = report.get('aget_state') or {}
    return {
        'checkpoint_max_thread_bytes': checkpoint.get('max_thread_bytes'),
        'aget_state_p95_ms': aget_state.get('p95_ms'),
    }


async def _build_agent(*, checkpointer: Any, store: Any) -> Any:
    """Собрать реальный продуктовый агент с fake-моделью."""
    registry = default_registry()
    register_default_specs(registry)
    model = _ToolSupportingFakeModel(messages=_fresh_messages())
    spec = registry.get_spec(ASSISTANT_SPEC.name)
    handle = await registry.get_handle(
        spec.name,
        model=model,
        checkpointer=checkpointer,
        store=store,
        tracing=False,
    )
    return handle.graph


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    """Прогнать N тредов по M ходов и вернуть метрики."""
    dsn = os.getenv(_DSN_ENV, '').strip()
    if not dsn:
        raise RuntimeError(f'задайте {_DSN_ENV}')
    prefix = f'graph-load-{uuid4().hex[:10]}'
    config = PersistenceConfig(
        dsn=SecretStr(dsn),
        app_env=Environment.LOCAL,
        auto_setup=True,
        allow_in_memory_fallback=False,
    )
    invoke: list[float] = []
    state_reads: list[float] = []
    sizes: dict[str, int] = {}
    remaining_rows = -1
    store_before = -1
    store_after = -1
    async with create_postgres_persistence(config) as runtime:
        graph = await _build_agent(checkpointer=runtime.checkpointer, store=runtime.store)
        store_before = await _store_rows(runtime.pool)
        try:
            for thread_index in range(args.threads):
                thread_id = f'{prefix}-{thread_index}'
                config_dict = {'configurable': {'thread_id': thread_id}}
                for turn in range(args.turns):
                    started = time.perf_counter()
                    await graph.ainvoke(
                        {'messages': [HumanMessage(content=f'Вопрос {turn}')]},
                        config=config_dict,
                    )
                    invoke.append(time.perf_counter() - started)
                    read_started = time.perf_counter()
                    await graph.aget_state(config_dict)
                    state_reads.append(time.perf_counter() - read_started)
            sizes = await _checkpoint_sizes(runtime.pool, prefix)
        finally:
            await _cleanup(runtime.pool, prefix)
            remaining_rows = await _row_count(runtime.pool, prefix)
            store_after = await _store_rows(runtime.pool)
        pool_stats = runtime.pool.get_stats()
    checkpoint = {
        'thread_count': len(sizes),
        'max_thread_bytes': max(sizes.values()) if sizes else None,
        'total_bytes': sum(sizes.values()),
    }
    aget_state = _summary(state_reads)
    return {
        'synthetic': True,
        'model': 'fake-graph-load',
        'concurrency': 'sequential',
        'threads': args.threads,
        'turns': args.turns,
        'invoke': _summary(invoke),
        'aget_state': aget_state,
        'checkpoint': checkpoint,
        'checkpoint_max_thread_bytes': checkpoint['max_thread_bytes'],
        'aget_state_p95_ms': aget_state['p95_ms'],
        'cleanup': {
            'remaining_rows': remaining_rows,
            'store_rows_before': store_before,
            'store_rows_after': store_after,
        },
        'pool': {
            key: pool_stats[key]
            for key in ('pool_min', 'pool_max', 'pool_size', 'pool_available', 'connections_num')
            if key in pool_stats
        },
        'generated_at': datetime.now(tz=UTC).isoformat(),
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Разобрать параметры нагрузки."""
    parser = argparse.ArgumentParser(description='Нагрузка реального графа с fake-LLM')
    parser.add_argument('--threads', type=int, default=3)
    parser.add_argument('--turns', type=int, default=60)
    parser.add_argument('--metrics-out', type=Path, default=None, help='куда записать phase4-совместимые метрики')
    args = parser.parse_args(argv)
    if args.threads <= 0 or args.turns <= 0:
        parser.error('threads и turns должны быть положительными')
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Собрать метрики и напечатать JSON."""
    args = _parse_args(argv)
    dsn = os.getenv(_DSN_ENV, '').strip()
    try:
        report = run_compatible(_run(args))
        if args.metrics_out is not None:
            args.metrics_out.write_text(json.dumps(phase4_metrics(report), ensure_ascii=False), encoding='utf-8')
    except Exception as exc:  # noqa: BLE001 - CLI сообщает тип без секретов
        print(f'graph_load: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
