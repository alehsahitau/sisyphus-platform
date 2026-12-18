"""Явный Phoenix OTLP-sink для импортированных benchmark-прогонов.

Спаны отправляются только по команде `phoenix-sync` и только через штатный
`setup_tracing()` Sisyphus (endpoint/TLS/auth/маскирование из `PHOENIX_*`).
В production-профиле в спаны попадают только метрики и идентификаторы; в
локальном dev-профиле (`capture_content=true`) добавляются error/prompt/output
и metadata trial — это нужно для отладки в Phoenix. Локальные отчёт и dev-UI
Phoenix не используют и ничего не отправляют.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from devtools.bench.paths import BenchPaths, atomic_write_json
from devtools.bench.runs import load_selected_runs, summarize_run

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

__all__ = ['PhoenixSyncResult', 'sync_runs_to_phoenix']


@dataclass(frozen=True, slots=True)
class PhoenixSyncResult:
    """Итог попытки отправки локальных прогонов в Phoenix."""

    status: str
    run_ids: tuple[str, ...] = ()
    run_count: int = 0
    trial_count: int = 0
    span_count: int = 0
    project: str = ''
    reason: str = ''
    synced_at: str = ''

    def as_dict(self) -> dict[str, Any]:
        """Сериализуемое представление для локального файла."""
        return {
            'status': self.status,
            'run_ids': list(self.run_ids),
            'run_count': self.run_count,
            'trial_count': self.trial_count,
            'span_count': self.span_count,
            'project': self.project,
            'reason': self.reason,
            'synced_at': self.synced_at,
        }


def _iso_now(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _set_attrs(span: Any, attributes: dict[str, Any]) -> None:
    for key, value in attributes.items():
        if value is None or value == '':
            continue
        if isinstance(value, (str, bool, int, float)):
            span.set_attribute(key, value)


def _write_result(paths: BenchPaths, result: PhoenixSyncResult) -> None:
    paths.ensure()
    atomic_write_json(paths.reports / 'phoenix-sync.json', {'schema_version': 1, 'last': result.as_dict()})


def _capture_content_enabled(value: bool | None) -> bool:
    if value is not None:
        return value
    try:
        from src.agent_core.agent_tracing.settings import PhoenixTracingConfig  # noqa: PLC0415 - локальный профиль читается только при синхронизации

        return bool(PhoenixTracingConfig.load().capture_content)
    except Exception:  # noqa: BLE001 - без конфига безопаснее не писать контент
        return False


def _emit_spans(tracer: Any, records: Sequence[Any], *, capture_content: bool = False) -> tuple[int, int, int]:
    spans = 0
    run_count = 0
    trial_count = 0
    for record in records:
        summary = summarize_run(record)
        metrics = summary['metrics']
        run_count += 1
        with tracer.start_as_current_span('bench.run') as run_span:
            spans += 1
            _set_attrs(
                run_span,
                {
                    'openinference.span.kind': 'CHAIN',
                    'sisyphus.bench.kind': 'run',
                    'sisyphus.bench.run_id': summary['run_id'],
                    'sisyphus.bench.benchmark_id': summary['benchmark_id'],
                    'sisyphus.bench.benchmark_version': summary['benchmark_version'],
                    'sisyphus.bench.agent': summary['agent'],
                    'sisyphus.bench.model': summary['model'],
                    'sisyphus.bench.harness': summary['harness'],
                    'sisyphus.bench.status': summary['status'],
                    'sisyphus.bench.trials': metrics['total'],
                    'sisyphus.bench.passed': metrics['passed'],
                    'sisyphus.bench.failed': metrics['failed'],
                    'sisyphus.bench.errors': metrics['errors'],
                    'sisyphus.bench.skipped': metrics['skipped'],
                    'sisyphus.bench.pass_rate': metrics['pass_rate'],
                    'sisyphus.bench.mean_score': metrics['mean_score'],
                    'sisyphus.bench.cost_total_usd': metrics['cost_total_usd'],
                    'sisyphus.bench.cost_per_success_usd': metrics['cost_per_success_usd'],
                    'sisyphus.bench.latency_p50_ms': metrics['latency_ms']['p50'],
                    'sisyphus.bench.latency_p95_ms': metrics['latency_ms']['p95'],
                },
            )
            for trial in record.trials:
                trial_count += 1
                spans += 1
                with tracer.start_as_current_span('bench.trial') as trial_span:
                    attributes: dict[str, Any] = {
                        'openinference.span.kind': 'CHAIN',
                        'sisyphus.bench.kind': 'trial',
                        'sisyphus.bench.run_id': summary['run_id'],
                        'sisyphus.bench.task_id': str(trial.get('task_id') or ''),
                        'sisyphus.bench.category': str(trial.get('category') or ''),
                        'sisyphus.bench.status': str(trial.get('status') or ''),
                        'sisyphus.bench.score': trial.get('score'),
                        'sisyphus.bench.passed': trial.get('passed'),
                        'sisyphus.bench.latency_ms': trial.get('latency_ms'),
                        'sisyphus.bench.cost_usd': trial.get('cost_usd'),
                        'sisyphus.bench.has_error': bool(trial.get('error')),
                        'sisyphus.bench.source_trace_id': trial.get('trace_id'),
                    }
                    if capture_content:
                        metadata = trial.get('metadata') if isinstance(trial.get('metadata'), dict) else {}
                        attributes.update(
                            {
                                'sisyphus.bench.error': str(trial.get('error') or ''),
                                'sisyphus.bench.prompt': str(metadata.get('prompt') or ''),
                                'sisyphus.bench.output': str(metadata.get('output') or ''),
                                'sisyphus.bench.metadata': json.dumps(metadata, ensure_ascii=False, default=str),
                                'sisyphus.bench.trial': json.dumps(trial, ensure_ascii=False, default=str),
                            }
                        )
                    _set_attrs(trial_span, attributes)
    return run_count, trial_count, spans


async def sync_runs_to_phoenix(
    paths: BenchPaths,
    *,
    run_ids: Sequence[str] | None = None,
    setup: Callable[[], Awaitable[Any]] | None = None,
    shutdown: Callable[[], Awaitable[None]] | None = None,
    tracer: Any | None = None,
    capture_content: bool | None = None,
    now: datetime | None = None,
) -> PhoenixSyncResult:
    """Отправить выбранные (по умолчанию все) локальные прогоны в Phoenix.

    При недоступном коллекторе возвращается `skipped` с причиной, локальные
    данные не меняются. Ошибка экспорта фиксируется как `failed` и не удаляет
    прогоны. Для тестов можно передать готовый OTel `tracer` и обойти
    глобальный `setup_tracing`.
    """
    paths.ensure()
    records = load_selected_runs(paths, run_ids)
    synced_at = _iso_now(now)
    if not records:
        result = PhoenixSyncResult(status='skipped', reason='no_runs', synced_at=synced_at)
        _write_result(paths, result)
        return result
    project = ''
    shutdown_fn: Callable[[], Awaitable[None]] | None = None
    try:
        if tracer is None:
            if setup is None or shutdown is None:
                from src.agent_core.agent_tracing import setup_tracing, shutdown_tracing  # noqa: PLC0415 - OTLP-экспорт активен только при явной синхронизации

                setup = setup or setup_tracing
                shutdown = shutdown or shutdown_tracing
            handle = await setup()
            if not getattr(handle, 'enabled', False):
                reason = str(getattr(handle, 'reason', '') or 'tracing_disabled')
                result = PhoenixSyncResult(
                    status='skipped',
                    run_ids=tuple(item.run_id for item in records),
                    run_count=len(records),
                    project=str(getattr(handle, 'project_name', '') or ''),
                    reason=reason,
                    synced_at=synced_at,
                )
                _write_result(paths, result)
                return result
            project = str(getattr(handle, 'project_name', '') or '')
            shutdown_fn = shutdown
            from opentelemetry import trace as otel_trace  # noqa: PLC0415 - нужен только после успешного setup

            tracer = otel_trace.get_tracer('sisyphus.bench')
        run_count, trial_count, span_count = _emit_spans(
            tracer,
            records,
            capture_content=_capture_content_enabled(capture_content),
        )
        result = PhoenixSyncResult(
            status='exported',
            run_ids=tuple(item.run_id for item in records),
            run_count=run_count,
            trial_count=trial_count,
            span_count=span_count,
            project=project,
            synced_at=synced_at,
        )
    except Exception as exc:  # noqa: BLE001 - сбой sink не должен терять локальные прогоны
        result = PhoenixSyncResult(
            status='failed',
            run_ids=tuple(item.run_id for item in records),
            run_count=len(records),
            project=project,
            reason=f'{type(exc).__name__}: {exc}'[:300],
            synced_at=synced_at,
        )
    if shutdown_fn is not None:
        try:
            await shutdown_fn()
        except Exception as exc:  # noqa: BLE001 - shutdown после экспорта не отменяет локальные данные
            if result.status == 'exported':
                result = PhoenixSyncResult(
                    status='failed',
                    run_ids=result.run_ids,
                    run_count=result.run_count,
                    trial_count=result.trial_count,
                    span_count=result.span_count,
                    project=result.project,
                    reason=f'shutdown_failed: {type(exc).__name__}',
                    synced_at=synced_at,
                )
    _write_result(paths, result)
    return result
