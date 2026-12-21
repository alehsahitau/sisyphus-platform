"""Read-only чтение трасс Phoenix.

Используется официальный клиент, но только методы чтения. Из спанов выводятся
технические атрибуты: вид, модель, провайдер, тип ошибки, длительность и
корреляционные идентификаторы. Входы/выходы модели, промпты и статус-сообщения
не читаются и не печатаются.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sisyphus_devtools.environment import phoenix_base_url, phoenix_project_name
from sisyphus_devtools.report import Result
from sisyphus_devtools.sanitize import sanitize_text

ALLOWED_ATTRIBUTES = frozenset(
    {
        'openinference.span.kind',
        'llm.model_name',
        'llm.provider',
        'error.type',
        'exception.type',
    }
)
ALLOWED_METADATA = frozenset(
    {'run_id', 'thread_id', 'session_id', 'conversation_id', 'agent', 'subagent', 'subagent_depth'}
)
MAX_LIMIT = 5000


def _client() -> Any:
    from phoenix.client import Client

    return Client(base_url=phoenix_base_url())


def _blocked(operation: str, exc: Exception) -> Result:
    return Result(
        operation=operation,
        status='blocked',
        reason='phoenix_unavailable',
        retryable=True,
        details={'endpoint': phoenix_base_url(), 'error': type(exc).__name__},
    )


def projects() -> Result:
    """Перечислить проекты Phoenix без чтения их содержимого."""
    try:
        client = _client()
        items = client.projects.list()
    except Exception as exc:  # noqa: BLE001 - граница внешнего клиента
        return _blocked('phoenix-projects', exc)
    return Result(
        operation='phoenix-projects',
        status='ok',
        details={
            'endpoint': phoenix_base_url(),
            'projects': [
                {'id': item.get('id', ''), 'name': sanitize_text(str(item.get('name', '')))} for item in items
            ],
        },
    )


def _duration_ms(start: Any, end: Any) -> int | None:
    def parse(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError:
                return None
        return None

    start_at, end_at = parse(start), parse(end)
    if start_at is None or end_at is None:
        return None
    return max(0, int((end_at.astimezone(UTC) - start_at.astimezone(UTC)).total_seconds() * 1000))


def _metadata(attributes: dict[str, Any]) -> dict[str, Any]:
    raw = attributes.get('metadata')
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError, ValueError:
            return {}
    if not isinstance(parsed, dict):
        return {}
    return {key: parsed[key] for key in ALLOWED_METADATA if key in parsed}


def _summary(span: dict[str, Any]) -> dict[str, Any]:
    attributes = span.get('attributes') or {}
    if not isinstance(attributes, dict):
        attributes = {}
    context = span.get('context') or {}
    technical = {key: attributes[key] for key in ALLOWED_ATTRIBUTES if key in attributes}
    metadata = _metadata(attributes)
    if metadata.get('run_id'):
        technical['run_id'] = metadata['run_id']
    return {
        'span_id': str(context.get('span_id') or span.get('id') or ''),
        'parent_id': str(span.get('parent_id') or ''),
        'trace_id': str(context.get('trace_id') or ''),
        'name': sanitize_text(str(span.get('name') or '')),
        'kind': str(span.get('span_kind') or ''),
        'status': str(span.get('status_code') or ''),
        'start_time': str(span.get('start_time') or ''),
        'duration_ms': _duration_ms(span.get('start_time'), span.get('end_time')),
        'attributes': {key: sanitize_text(str(value)) for key, value in technical.items()},
    }


def _matches(span: dict[str, Any], run_id: str) -> bool:
    attributes = span.get('attributes') or {}
    if not isinstance(attributes, dict):
        return False
    if _metadata(attributes).get('run_id') == run_id:
        return True
    return bool(attributes.get('run_id') == run_id)


def trace(run_id: str, project: str | None = None, limit: int = 1000) -> Result:
    """Найти спаны по `run_id` и вернуть плоское дерево без содержимого."""
    if not run_id:
        return Result(operation='phoenix-trace', status='failed', reason='run_id_required')
    bounded = max(1, min(limit, MAX_LIMIT))
    name = project or phoenix_project_name()
    try:
        client = _client()
        spans = client.spans.get_spans(
            project_identifier=name,
            limit=bounded,
            sort='start_time',
            order='desc',
        )
    except Exception as exc:  # noqa: BLE001 - граница внешнего клиента
        return _blocked('phoenix-trace', exc)
    matched = [_summary(span) for span in spans if _matches(span, run_id)]
    if not matched:
        return Result(
            operation='phoenix-trace',
            status='skipped',
            reason='trace_not_found',
            details={
                'project': name,
                'scanned_spans': len(spans),
                'truncated': len(spans) >= bounded,
                'run_id': run_id,
            },
        )
    trace_ids = sorted({item['trace_id'] for item in matched if item['trace_id']})
    roots = [
        item['span_id']
        for item in matched
        if not item['parent_id'] or item['parent_id'] not in {other['span_id'] for other in matched}
    ]
    errors = [
        item['span_id']
        for item in matched
        if item['status'].upper() == 'ERROR'
        or 'error.type' in item['attributes']
        or 'exception.type' in item['attributes']
    ]
    return Result(
        operation='phoenix-trace',
        status='ok',
        details={
            'project': name,
            'run_id': run_id,
            'traces': trace_ids,
            'roots': roots,
            'error_spans': errors,
            'spans': matched,
            'truncated': len(spans) >= bounded,
        },
    )
