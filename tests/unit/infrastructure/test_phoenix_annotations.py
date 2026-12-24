"""Адаптер аннотаций оценок Phoenix: allowlist payload, TLS/auth и fail-open."""

from __future__ import annotations

import json
import logging
import ssl
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import SecretStr

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.application.runs.dto import RunRecord
from src.infrastructure.observability import phoenix_annotations
from src.infrastructure.observability.phoenix_annotations import (
    ANNOTATION_TIMEOUT_SEC,
    PhoenixFeedbackAnnotator,
    RepositoryRunTraceLookup,
    build_feedback_annotation_adapters,
)
from tests.support.storage import InMemoryRunRepository

if TYPE_CHECKING:
    from collections.abc import Callable

_TRACE = 'a' * 32
_RUN = 'run-1'


def _config(**overrides: Any) -> PhoenixTracingConfig:
    payload: dict[str, Any] = {
        'enabled': True,
        'collector_endpoint': 'https://phoenix.example.test:6006',
        'feedback_annotations_enabled': True,
    }
    payload.update(overrides)
    return PhoenixTracingConfig(**payload)


def _capture_json_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ('rating', 'label', 'score'),
    [(1, 'like', 1), (-1, 'dislike', -1), (0, 'cleared', 0)],
    ids=['like', 'dislike', 'cleared'],
)
def test_build_payload_uses_explicit_allowlist(rating: int, label: str, score: int) -> None:
    """Payload содержит только разрешённые поля и маппит оценку в label/score."""
    payload = PhoenixFeedbackAnnotator.build_payload(trace_id=_TRACE, run_id=_RUN, rating=rating)

    assert payload == {
        'data': [
            {
                'trace_id': _TRACE,
                'name': 'user_feedback',
                'annotator_kind': 'HUMAN',
                'result': {'label': label, 'score': score},
                'metadata': {'run_id': _RUN},
                'identifier': f'sisyphus-feedback:{_RUN}',
            }
        ]
    }
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ('user_id', 'text', 'message', 'prompt', 'email', 'document', 'explanation'):
        assert forbidden not in serialized


async def test_annotate_posts_exact_url_payload_auth_and_ca(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP-запрос идёт на `/v1/trace_annotations` с allowlist payload, Bearer и CA."""
    captured: dict[str, Any] = {}
    ca_context = ssl.create_default_context()
    seen_ca: list[str | None] = []
    real_single_shot = phoenix_annotations.create_single_shot_async_client

    def _client_factory(**kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return real_single_shot(**kwargs)

    def _create_ca(*, cafile: str | None = None) -> ssl.SSLContext:
        seen_ca.append(cafile)
        return ca_context

    def _handler(request: httpx.Request) -> httpx.Response:
        captured['method'] = request.method
        captured['url'] = str(request.url)
        captured['headers'] = dict(request.headers)
        captured['json'] = json.loads(request.content.decode('utf-8'))
        return httpx.Response(200, json={'status': 'ok'})

    monkeypatch.setattr(phoenix_annotations, 'create_single_shot_async_client', _client_factory)
    monkeypatch.setattr(phoenix_annotations.ssl, 'create_default_context', _create_ca)
    config = _config(api_key=SecretStr('phoenix-secret'), ca_certificate='/certs/phoenix-ca.pem')
    annotator = PhoenixFeedbackAnnotator(
        config=config,
        transport=httpx.MockTransport(_handler),
        timeout_sec=ANNOTATION_TIMEOUT_SEC,
    )

    await annotator.annotate(trace_id=_TRACE, run_id=_RUN, rating=-1)

    assert captured['method'] == 'POST'
    assert captured['url'] == 'https://phoenix.example.test:6006/v1/trace_annotations'
    assert captured['headers']['authorization'] == 'Bearer phoenix-secret'
    assert captured['headers']['content-type'] == 'application/json'
    assert captured['json'] == {
        'data': [
            {
                'trace_id': _TRACE,
                'name': 'user_feedback',
                'annotator_kind': 'HUMAN',
                'result': {'label': 'dislike', 'score': -1},
                'metadata': {'run_id': _RUN},
                'identifier': f'sisyphus-feedback:{_RUN}',
            }
        ]
    }
    assert captured['timeout'] == ANNOTATION_TIMEOUT_SEC
    assert captured['verify'] is ca_context
    assert captured['trust_env'] is False
    assert captured['follow_redirects'] is False
    assert isinstance(captured['transport'], httpx.MockTransport)
    assert seen_ca == ['/certs/phoenix-ca.pem']


async def test_annotate_without_api_key_omits_authorization() -> None:
    """Без API-ключа Authorization не отправляется, URL остаётся тем же."""
    seen: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen['url'] = str(request.url)
        seen['headers'] = dict(request.headers)
        return httpx.Response(201)

    annotator = PhoenixFeedbackAnnotator(
        config=_config(),
        transport=httpx.MockTransport(_handler),
    )

    await annotator.annotate(trace_id=_TRACE, run_id=_RUN, rating=1)

    assert seen['url'] == 'https://phoenix.example.test:6006/v1/trace_annotations'
    assert 'authorization' not in seen['headers']


@pytest.mark.parametrize(
    ('status', 'handler_error', 'expected_reason'),
    [
        (404, None, 'http_status'),
        (500, None, 'http_status'),
        (None, httpx.ReadTimeout('slow phoenix'), 'timeout'),
        (None, httpx.ConnectError('refused'), 'request_error'),
    ],
    ids=['404', '500', 'timeout', 'network'],
)
async def test_annotate_fails_open_with_warning_without_payload(
    caplog: pytest.LogCaptureFixture,
    status: int | None,
    handler_error: Exception | None,
    expected_reason: str,
) -> None:
    """404/5xx/таймаут/сеть не поднимают ошибку и пишут WARNING без payload."""

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        if handler_error is not None:
            raise handler_error
        assert status is not None
        return httpx.Response(status)

    annotator = PhoenixFeedbackAnnotator(
        config=_config(),
        transport=httpx.MockTransport(_handler),
    )

    with caplog.at_level(logging.WARNING):
        await annotator.annotate(trace_id=_TRACE, run_id=_RUN, rating=1)

    warnings = _capture_json_logs(caplog)
    assert len(warnings) == 1
    assert warnings[0].__dict__.get('reason') == expected_reason
    if status is not None:
        assert warnings[0].__dict__.get('status_code') == status
    assert 'user_id' not in warnings[0].getMessage()
    assert 'Текст' not in warnings[0].getMessage()


async def test_annotate_single_shot_does_not_retry() -> None:
    """Сбой аннотации не повторяется: фабрика single-shot делает ровно один запрос."""
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return httpx.Response(500)

    annotator = PhoenixFeedbackAnnotator(
        config=_config(),
        transport=httpx.MockTransport(_handler),
    )

    await annotator.annotate(trace_id=_TRACE, run_id=_RUN, rating=1)

    assert calls == 1


async def test_repository_trace_lookup_reads_saved_trace_id() -> None:
    """Lookup возвращает сохранённый trace_id и `None` для отсутствующего запуска."""
    runs = InMemoryRunRepository()
    await runs.create(
        RunRecord(
            run_id='run-with-trace',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr-1',
            agent_id='agent',
            created_at=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
            trace_id=_TRACE,
        )
    )
    lookup = RepositoryRunTraceLookup(runs=runs)

    assert await lookup.get_trace_id('run-with-trace') == _TRACE
    assert await lookup.get_trace_id('run-missing') is None


def test_feedback_annotation_adapters_are_opt_in() -> None:
    """Адаптеры создаются только при `enabled` и `feedback_annotations_enabled`."""
    runs = InMemoryRunRepository()
    builder: Callable[..., tuple[Any, Any] | None] = build_feedback_annotation_adapters

    assert builder(_config(feedback_annotations_enabled=False), runs=runs) is None
    assert builder(_config(enabled=False), runs=runs) is None
    enabled = builder(_config(), runs=runs)

    assert enabled is not None
    assert isinstance(enabled[0], PhoenixFeedbackAnnotator)
    assert isinstance(enabled[1], RepositoryRunTraceLookup)


def test_feedback_annotations_config_flag_is_opt_in_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаг читается из `PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED`, дефолт выключен."""
    monkeypatch.delenv('PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED', raising=False)
    assert PhoenixTracingConfig().feedback_annotations_enabled is False

    monkeypatch.setenv('PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED', 'true')
    assert PhoenixTracingConfig().feedback_annotations_enabled is True
