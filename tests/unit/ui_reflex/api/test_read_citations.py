"""`GET /api/v1/citations/detail`: owner-scoped детали источника citation.

Маршрут отдаёт закрытый DTO Evidence Drawer только владельцу из проверенного
principal; `user_id` и лишние query-параметры не читаются, неизвестный/чужой/
отсутствующий источник приходит как `200 unavailable` без label/excerpt/ids.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.citations import MAX_CITATION_REF_CHARS, CitationDetailView
from src.ui_reflex.api.dto import serialize_citation_detail
from src.ui_reflex.api.limits import MAX_CITATION_KIND_CHARS

_KIND = 'memory'
_REF = 'memory:MEMORY.md@rev2'
_ANONYMOUS_HEADERS = {'origin': 'https://app.example', 'x-sisyphus-csrf': '1'}


class _DetailQuery:
    """Fake owner-scoped запроса деталей: запоминает аргументы и отдаёт ответ."""

    def __init__(self, detail: CitationDetailView | None = None, *, error: Exception | None = None) -> None:
        self._detail = detail or CitationDetailView(kind=_KIND, ref=_REF, status='unavailable')
        self._error = error
        self.calls: list[dict[str, str]] = []

    async def execute(self, *, user_id: str, kind: str, ref: str) -> CitationDetailView:
        self.calls.append({'user_id': user_id, 'kind': kind, 'ref': ref})
        if self._error is not None:
            raise self._error
        return self._detail


def _container(principal: Any, query: _DetailQuery | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_citation_detail_query=query or _DetailQuery(),
    )


def _confirmed_detail(**overrides: object) -> CitationDetailView:
    base: dict[str, object] = {
        'kind': _KIND,
        'ref': _REF,
        'status': 'confirmed',
        'label': 'MEMORY.md',
        'excerpt': 'Память',
        'truncated': False,
    }
    base.update(overrides)
    return CitationDetailView(**base)


async def test_citation_detail_anonymous_is_401_before_handler(make_client) -> None:
    """Без сессии маршрут закрыт cookie-барьером до обработчика и не кэшируется."""
    # Arrange
    query = _DetailQuery()
    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(None)),
        get_citation_detail_query=query,
    )

    # Act
    async with make_client(container) as client:
        response = await client.get(
            '/citations/detail',
            params={'kind': _KIND, 'ref': _REF},
            headers=_ANONYMOUS_HEADERS,
        )

    # Assert
    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'
    assert response.headers['cache-control'] == 'no-store'
    assert query.calls == []


@pytest.mark.parametrize(
    ('params', 'field', 'reason', 'limit'),
    [
        ({}, 'kind', 'missing_parameter', None),
        ({'kind': _KIND}, 'ref', 'missing_parameter', None),
        ({'kind': '', 'ref': _REF}, 'kind', 'empty_parameter', None),
        ({'kind': _KIND, 'ref': '   '}, 'ref', 'empty_parameter', None),
        (
            {'kind': 'kind-marker-' + 'k' * MAX_CITATION_KIND_CHARS, 'ref': _REF},
            'kind',
            'parameter_too_long',
            MAX_CITATION_KIND_CHARS,
        ),
        (
            {'kind': _KIND, 'ref': 'ref-marker-' + 'r' * MAX_CITATION_REF_CHARS},
            'ref',
            'parameter_too_long',
            MAX_CITATION_REF_CHARS,
        ),
    ],
)
async def test_citation_detail_rejects_bad_parameters(
    make_client,
    principal,
    auth_headers,
    params: dict[str, str],
    field: str,
    reason: str,
    limit: int | None,
) -> None:
    """Отсутствие/пустота/длина `kind`/`ref` — 422 без вызова запроса и эха значения."""
    # Arrange
    query = _DetailQuery()

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params=params, headers=auth_headers)

    # Assert
    assert response.status_code == 422
    body = response.json()
    assert body['ok'] is False
    assert body['code'] == 'invalid_command'
    assert body['params']['reason'] == reason
    assert body['params']['field'] == field
    if limit is not None:
        assert body['params']['limit'] == limit
    assert response.headers['cache-control'] == 'no-store'
    assert query.calls == []
    assert 'marker' not in response.text


async def test_citation_detail_rejects_duplicate_parameter(make_client, principal, auth_headers) -> None:
    """Повтор `kind`/`ref` в query неоднозначен и отклоняется до сценария."""
    # Arrange
    query = _DetailQuery()
    params = [('kind', _KIND), ('kind', 'memory:MEMORY.md@rev1'), ('ref', _REF)]

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params=params, headers=auth_headers)

    # Assert
    assert response.status_code == 422
    assert response.json()['params'] == {'reason': 'duplicate_parameter', 'field': 'kind'}
    assert response.headers['cache-control'] == 'no-store'
    assert query.calls == []


async def test_citation_detail_uses_principal_and_ignores_query_user_id(make_client, principal, auth_headers) -> None:
    """Владелец детали — только проверенный principal; `user_id` из query игнорируется."""
    # Arrange
    query = _DetailQuery(_confirmed_detail())

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get(
            '/citations/detail',
            params={'kind': _KIND, 'ref': _REF, 'user_id': 'u-other', 'locale': 'en', 'extra': 'x'},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    assert query.calls == [{'user_id': 'u-1', 'kind': _KIND, 'ref': _REF}]
    body = response.json()
    assert body['citation']['kind'] == _KIND
    assert 'user_id' not in body
    assert 'user_id' not in body['citation']


async def test_citation_detail_trims_surrounding_whitespace(make_client, principal, auth_headers) -> None:
    """Пробелы вокруг параметров не становятся частью kind/ref."""
    # Arrange
    query = _DetailQuery(_confirmed_detail())

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get(
            '/citations/detail',
            params={'kind': f' {_KIND} ', 'ref': f' {_REF} '},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    assert query.calls == [{'user_id': 'u-1', 'kind': _KIND, 'ref': _REF}]


async def test_citation_detail_confirmed_returns_closed_dto(make_client, principal, auth_headers) -> None:
    """Подтверждённая карточка отдаёт только базовые поля закрытого DTO."""
    # Arrange
    query = _DetailQuery(_confirmed_detail())

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params={'kind': _KIND, 'ref': _REF}, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {
        'ok': True,
        'citation': {
            'kind': _KIND,
            'ref': _REF,
            'status': 'confirmed',
            'label': 'MEMORY.md',
            'excerpt': 'Память',
            'truncated': False,
        },
    }


async def test_citation_detail_truncated_excerpt_returns_flag(make_client, principal, auth_headers) -> None:
    """Карточка памяти с длинной выдержкой честно отдаёт `truncated` и не раскрывает ids."""
    # Arrange
    detail = CitationDetailView(
        kind='memory',
        ref='memory:notes/projects.md@rev4',
        status='confirmed',
        label='notes/projects.md',
        excerpt='фрагмент',
        truncated=True,
    )
    query = _DetailQuery(detail)

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get(
            '/citations/detail',
            params={'kind': 'memory', 'ref': detail.ref},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    citation = response.json()['citation']
    assert citation == {
        'kind': 'memory',
        'ref': 'memory:notes/projects.md@rev4',
        'status': 'confirmed',
        'label': 'notes/projects.md',
        'excerpt': 'фрагмент',
        'truncated': True,
    }
    assert query.calls[0]['kind'] == 'memory'


async def test_citation_detail_changed_has_empty_excerpt_and_no_object_refs(
    make_client, principal, auth_headers
) -> None:
    """Устаревшая ревизия памяти остаётся `changed` с пустой выдержкой и без ids."""
    # Arrange
    detail = CitationDetailView(
        kind='memory',
        ref='memory:MEMORY.md@rev1',
        status='changed',
        label='MEMORY.md',
    )
    query = _DetailQuery(detail)

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get(
            '/citations/detail',
            params={'kind': 'memory', 'ref': detail.ref},
            headers=auth_headers,
        )

    # Assert
    assert response.status_code == 200
    citation = response.json()['citation']
    assert citation == {
        'kind': 'memory',
        'ref': 'memory:MEMORY.md@rev1',
        'status': 'changed',
        'label': 'MEMORY.md',
        'excerpt': '',
        'truncated': False,
    }


@pytest.mark.parametrize(
    ('kind', 'ref', 'returned_kind'),
    [
        ('memory', 'memory:missing.md@rev3', 'memory'),
        ('memory', 'memory:bad ref@rev1', ''),
        ('unknown_kind', 'whatever', ''),
    ],
)
async def test_citation_detail_unavailable_is_200_without_details(
    make_client,
    principal,
    auth_headers,
    kind: str,
    ref: str,
    returned_kind: str,
) -> None:
    """Чужой, отсутствующий и неизвестный источник — единый 200 `unavailable` без деталей."""
    # Arrange
    query = _DetailQuery(CitationDetailView(kind=returned_kind, ref=ref, status='unavailable'))

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params={'kind': kind, 'ref': ref}, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {
        'ok': True,
        'citation': {
            'kind': returned_kind,
            'ref': ref,
            'status': 'unavailable',
            'label': '',
            'excerpt': '',
            'truncated': False,
        },
    }
    assert query.calls == [{'user_id': 'u-1', 'kind': kind, 'ref': ref}]


def test_serialize_citation_detail_returns_memory_card_fields() -> None:
    """Карточка памяти отдаёт только закрытый набор полей."""
    payload = serialize_citation_detail(
        CitationDetailView(kind='memory', ref='memory:MEMORY.md@rev1', status='changed', label='MEMORY.md')
    )

    assert payload == {
        'kind': 'memory',
        'ref': 'memory:MEMORY.md@rev1',
        'status': 'changed',
        'label': 'MEMORY.md',
        'excerpt': '',
        'truncated': False,
    }


def test_serialize_citation_detail_keeps_only_closed_allowlist() -> None:
    """DTO содержит только разрешённые поля карточки памяти и не отдаёт владельца."""
    payload = serialize_citation_detail(
        CitationDetailView(
            kind='memory',
            ref='memory:notes/projects.md@rev2',
            status='confirmed',
            label='notes/projects.md',
            excerpt='use',
            truncated=True,
        )
    )

    assert set(payload) == {'kind', 'ref', 'status', 'label', 'excerpt', 'truncated'}
    assert payload['truncated'] is True
    assert 'user_id' not in payload


async def test_citation_detail_logs_do_not_include_ref_excerpt_or_query(make_client, principal, auth_headers) -> None:
    """Успешный запрос логируется DEBUG без ref, label, excerpt и query."""
    # Arrange
    buf, _ = _capture_json_logs()
    detail = _confirmed_detail(
        kind='memory',
        ref='memory:ref-marker-1.md@rev1',
        label='label-marker-2',
        excerpt='excerpt-marker-3',
    )
    query = _DetailQuery(detail)
    params = {
        'kind': 'memory',
        'ref': 'memory:ref-marker-1.md@rev1',
        'q': 'query-marker-4',
    }

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params=params, headers=auth_headers)

    # Assert
    assert response.status_code == 200
    assert 'ref-marker-1' in response.text
    log_text = buf.getvalue()
    for marker in ('ref-marker-1', 'label-marker-2', 'excerpt-marker-3', 'query-marker-4'):
        assert marker not in log_text
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос обработан']
    assert records
    assert records[0]['level'] == 'DEBUG'
    assert records[0]['path_template'] == '/citations/detail'
    assert records[0]['user_id'] == 'u-1'


async def test_citation_detail_refusal_logs_only_code_and_user(make_client, principal, auth_headers) -> None:
    """Отказ валидации пишется WARNING без переданного ref и query."""
    # Arrange
    buf, _ = _capture_json_logs()
    query = _DetailQuery()
    params = {'kind': _KIND, 'ref': 'ref-marker-1' + 'r' * MAX_CITATION_REF_CHARS, 'q': 'query-marker-2'}

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params=params, headers=auth_headers)

    # Assert
    assert response.status_code == 422
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']
    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'invalid_command'
    assert records[0]['http_status'] == 422
    assert records[0]['user_id'] == 'u-1'
    log_text = buf.getvalue()
    assert 'ref-marker-1' not in log_text
    assert 'query-marker-2' not in log_text


async def test_citation_detail_unexpected_failure_is_internal_without_details(
    make_client, principal, auth_headers
) -> None:
    """Непредвиденный сбой — 500 `internal` без деталей и без ref/query в логах."""
    # Arrange
    buf, _ = _capture_json_logs()
    query = _DetailQuery(error=RuntimeError('failure'))
    params = {'kind': _KIND, 'ref': 'ref-marker-1', 'q': 'query-marker-2'}

    # Act
    async with make_client(_container(principal, query)) as client:
        response = await client.get('/citations/detail', params=params, headers=auth_headers)

    # Assert
    assert response.status_code == 500
    assert response.json()['code'] == 'internal'
    assert response.headers['cache-control'] == 'no-store'
    assert 'failure' not in response.text
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: непредвиденный сбой']
    assert records
    assert records[0]['level'] == 'ERROR'
    assert records[0]['error_type'] == 'RuntimeError'
    assert records[0]['user_id'] == 'u-1'
    log_text = buf.getvalue()
    assert 'ref-marker-1' not in log_text
    assert 'query-marker-2' not in log_text


async def test_citation_detail_method_not_allowed_and_unknown_path_are_not_cached(
    make_client, principal, auth_headers
) -> None:
    """Чужой метод и соседний путь не вызывают запрос и отдают `no-store`."""
    # Arrange
    query = _DetailQuery(_confirmed_detail())

    # Act
    async with make_client(_container(principal, query)) as client:
        not_allowed = await client.post('/citations/detail', headers=auth_headers, content=b'')
        unknown = await client.get('/citations/missing', headers=auth_headers)

    # Assert
    assert not_allowed.status_code == 405
    assert not_allowed.headers['cache-control'] == 'no-store'
    assert unknown.status_code == 404
    assert unknown.headers['cache-control'] == 'no-store'
    assert query.calls == []
