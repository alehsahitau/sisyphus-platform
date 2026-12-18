"""Диагностика запуска и сбор санитизированного bundle.

Читаются только технические поля: статусы, lease, seq, метрики и счётчики
предложений. Текст сообщений, пользовательские данные, аргументы инструментов и секреты не попадают
ни в ответ, ни в архив.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sisyphus_devtools import __version__, db
from sisyphus_devtools.environment import detect_environment, display_path, phoenix_health, port_state
from sisyphus_devtools.report import Result
from sisyphus_devtools.sanitize import sanitize

if TYPE_CHECKING:
    import psycopg

TOOLKIT_VERSION = __version__
SAFE_RUN_ID = re.compile(r'[^A-Za-z0-9_-]')


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return '' if value is None else str(value)


def collect_run(connection: psycopg.Connection[Any], run_id: str) -> dict[str, Any] | None:
    """Собрать технический срез запуска; `None`, если запуск не найден."""
    snapshot = db.run_snapshot(connection, run_id)
    if snapshot is None:
        return None
    metrics = db.run_metrics(connection, run_id) or {}
    return {
        'run_id': run_id,
        'status': snapshot.get('status'),
        'attempt': snapshot.get('attempt'),
        'last_seq': snapshot.get('last_seq'),
        'error_code': snapshot.get('error_code'),
        'leased': snapshot.get('leased'),
        'lease_expires_at': _iso(snapshot.get('lease_expires_at')),
        'cancel_requested_at': _iso(snapshot.get('cancel_requested_at')),
        'created_at': _iso(snapshot.get('created_at')),
        'updated_at': _iso(snapshot.get('updated_at')),
        'started_at': _iso(snapshot.get('started_at')),
        'finished_at': _iso(snapshot.get('finished_at')),
        'events': db.event_stats(connection, run_id),
        'proposals': db.proposal_stats(connection, run_id),
        'metrics': {
            'agent_id': metrics.get('agent_id'),
            'provider': metrics.get('provider'),
            'model': metrics.get('model'),
            'input_tokens': metrics.get('input_tokens'),
            'output_tokens': metrics.get('output_tokens'),
            'total_tokens': metrics.get('total_tokens'),
            'cost_usd': str(metrics.get('cost_usd')) if metrics.get('cost_usd') is not None else None,
            'degraded_reason': metrics.get('degraded_reason'),
            'wall_clock_ms': metrics.get('wall_clock_ms'),
        },
    }


def diagnose(run_id: str) -> Result:
    """Показать статус, lease и журнал запуска без текста сообщений."""
    if not run_id:
        return Result(operation='run-diagnose', status='failed', reason='run_id_required')
    try:
        with db.open_connection() as connection:
            payload = collect_run(connection, run_id)
    except db.DatabaseUnavailableError as exc:
        return Result(
            operation='run-diagnose',
            status='blocked',
            reason='db_unavailable',
            retryable=True,
            details={'error': str(exc)},
        )
    if payload is None:
        return Result(operation='run-diagnose', status='skipped', reason='run_not_found', details={'run_id': run_id})
    return Result(operation='run-diagnose', status='ok', details=sanitize(payload))


def ui_preflight() -> tuple[Result | None, dict[str, Any]]:
    """Проверить, можно ли запускать UI/e2e: порт свободен, worker не держит запуск."""
    details: dict[str, Any] = {'port_8913': port_state(8913)}
    if details['port_8913'] == 'busy':
        return Result(operation='ui-check', status='blocked', reason='port_in_use', details=details), details
    try:
        with db.open_connection() as connection:
            details['active_runs'] = db.active_runs(connection)
            details['queued_runs'] = db.queued_runs(connection)
    except db.DatabaseUnavailableError as exc:
        details['active_runs'] = None
        return Result(
            operation='ui-check',
            status='blocked',
            reason='db_unavailable',
            retryable=True,
            details={**details, 'error': str(exc)},
        ), details
    if details['active_runs']:
        return Result(operation='ui-check', status='blocked', reason='worker_active', details=details), details
    return None, details


def _bundle_payload(run_id: str) -> dict[str, Any]:
    environment = detect_environment()
    with db.open_connection() as connection:
        run = collect_run(connection, run_id)
    return {
        'generated_at': datetime.now(tz=UTC).isoformat(),
        'toolkit_version': TOOLKIT_VERSION,
        'run': run,
        'environment': environment.as_dict(),
        'phoenix': phoenix_health(),
    }


def _safe_name(run_id: str) -> str:
    cleaned = SAFE_RUN_ID.sub('_', run_id)[:80]
    return cleaned or 'run'


def bundle(run_id: str, output_dir: Path | None = None) -> Result:
    """Собрать zip с санитизированным срезом запуска и окружения."""
    if not run_id:
        return Result(operation='run-bundle', status='failed', reason='run_id_required')
    try:
        payload = sanitize(_bundle_payload(run_id))
    except db.DatabaseUnavailableError as exc:
        return Result(
            operation='run-bundle',
            status='blocked',
            reason='db_unavailable',
            retryable=True,
            details={'error': str(exc)},
        )
    if payload['run'] is None:
        return Result(operation='run-bundle', status='skipped', reason='run_not_found', details={'run_id': run_id})
    destination = output_dir or (environment_bundles_dir())
    destination.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')
    archive = destination / f'{_safe_name(run_id)}-{stamp}.zip'
    body = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    manifest = {
        'run_id': run_id,
        'sha256': hashlib.sha256(body).hexdigest(),
        'files': ['bundle.json', 'manifest.json'],
        'toolkit_version': TOOLKIT_VERSION,
        'contains': ['status', 'lease', 'seq', 'metrics', 'counters', 'environment'],
        'excludes': ['messages', 'user_data', 'tool_arguments', 'secrets', 'cookies'],
    }
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as bundle_file:
        bundle_file.writestr('bundle.json', body)
        bundle_file.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    return Result(
        operation='run-bundle',
        status='ok',
        artifacts=[display_path(archive)],
        details={'manifest': manifest},
    )


def environment_bundles_dir() -> Path:
    """Каталог артефактов toolkit; он исключён из git."""
    return Path(__file__).resolve().parents[4] / 'logs' / 'devtools' / 'bundles'
