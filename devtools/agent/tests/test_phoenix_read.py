"""Phoenix читается только по техническим атрибутам."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

import pytest

from sisyphus_devtools import phoenix_read


class FakeSpans:
    def __init__(self, spans: list[dict[str, object]]) -> None:
        self._spans = spans
        self.calls: list[dict[str, object]] = []

    def get_spans(self, **kwargs: object) -> list[dict[str, object]]:
        self.calls.append(kwargs)
        return self._spans


class FakeProjects:
    def list(self) -> Sequence[dict[str, str]]:
        return [{'id': 'p1', 'name': 'sisyphus'}]


class FakeClient:
    def __init__(self, spans: list[dict[str, object]]) -> None:
        self.spans = FakeSpans(spans)
        self.projects = FakeProjects()


def _span(run_id: str) -> dict[str, object]:
    return {
        'name': 'llm.invoke',
        'span_kind': 'LLM',
        'status_code': 'ERROR',
        'parent_id': 'root',
        'start_time': '2026-11-01T10:00:00+00:00',
        'end_time': '2026-11-01T10:00:01.500000+00:00',
        'context': {'trace_id': 't1', 'span_id': 's1'},
        'attributes': {
            'metadata': f'{{"run_id": "{run_id}", "user_id": "u1"}}',
            'llm.model_name': 'gpt-4o-mini',
            'input.value': 'секретный текст кандидата',
            'output.value': 'ответ модели',
            'error.type': 'ProviderUnavailable',
        },
    }


def test_projects_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phoenix_read, '_client', lambda: FakeClient([]))
    result = phoenix_read.projects()
    assert result.status == 'ok'
    assert result.details['projects'][0]['name'] == 'sisyphus'


def test_trace_returns_technical_attributes_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phoenix_read, '_client', lambda: FakeClient([_span('r1'), _span('other')]))
    result = phoenix_read.trace('r1')
    assert result.status == 'ok'
    assert len(result.details['spans']) == 1
    span = result.details['spans'][0]
    assert span['duration_ms'] == 1500
    assert span['attributes']['llm.model_name'] == 'gpt-4o-mini'
    assert 'run_id' in span['attributes']
    serialized = str(result.details)
    assert 'секретный текст' not in serialized
    assert 'ответ модели' not in serialized


def test_trace_not_found_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phoenix_read, '_client', lambda: FakeClient([_span('other')]))
    result = phoenix_read.trace('absent')
    assert (result.status, result.reason) == ('skipped', 'trace_not_found')


def test_trace_ignores_run_id_inside_content(monkeypatch: pytest.MonkeyPatch) -> None:
    span = _span('other')
    cast('dict[str, Any]', span['attributes'])['input.value'] = 'run_id=r1 из текста сообщения'
    monkeypatch.setattr(phoenix_read, '_client', lambda: FakeClient([span]))
    result = phoenix_read.trace('r1')
    assert (result.status, result.reason) == ('skipped', 'trace_not_found')


def test_metadata_dict_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    span = _span('other')
    cast('dict[str, Any]', span['attributes'])['metadata'] = {'run_id': 'r1', 'agent': 'assistant'}
    monkeypatch.setattr(phoenix_read, '_client', lambda: FakeClient([span]))
    result = phoenix_read.trace('r1')
    assert result.status == 'ok'
    assert result.details['spans'][0]['attributes']['run_id'] == 'r1'


def test_phoenix_unavailable_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> object:
        raise ConnectionError('refused')

    monkeypatch.setattr(phoenix_read, '_client', boom)
    result = phoenix_read.projects()
    assert (result.status, result.reason) == ('blocked', 'phoenix_unavailable')
    assert result.retryable is True
