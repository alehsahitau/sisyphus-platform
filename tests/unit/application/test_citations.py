"""Citations памяти: закрытый контракт, ledger-кандидаты и owner-scoped детали."""

from __future__ import annotations

from typing import Any, cast

import pytest

from src.application.citations import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_KINDS,
    CITATION_STATUS_CONFIRMED,
    CITATION_STATUSES,
    CITATION_TOOLS,
    MAX_CITATION_EXCERPT_CHARS,
    MAX_CITATIONS_PER_MESSAGE,
    Citation,
    CitationCandidate,
    CitationDetailView,
    GetCitationDetailQuery,
    OwnerScopedCitationResolver,
    citation_candidates_from_tool_result,
    citation_from_payload,
    citations_from_message_final,
    citations_from_metadata,
    message_metadata_with_citations,
)
from src.application.errors import InvalidCommandError
from src.application.memory_workspace.dto import CoreMemory, CoreMemoryStatus, MemorySnapshot, MemoryWorkspaceState

_OWNER = 'usr-a'
_FOREIGN = 'usr-b'
_MEMORY_REF = 'memory:MEMORY.md@rev3'


def _service(memory: object) -> Any:
    return memory


def _envelope(data: object, *, status: str = 'ok', error_code: str | None = None) -> dict[str, object]:
    return {'status': status, 'error_code': error_code, 'data': data}


class _FakeMemory:
    """Минимальный owner-scoped сервис памяти для `load_active_memory`."""

    def __init__(
        self,
        *,
        owner_id: str = _OWNER,
        revision: int | None = 3,
        files: dict[str, str] | None = None,
        read_paused: bool = False,
        status: CoreMemoryStatus = CoreMemoryStatus.OK,
        snapshot_owner_id: str | None = None,
    ) -> None:
        self.owner_id = owner_id
        self.revision = revision
        self.files = files if files is not None else {'MEMORY.md': 'Город: Москва'}
        self.read_paused = read_paused
        self.status = status
        self.snapshot_owner_id = snapshot_owner_id or owner_id

    async def get_core(self, user_id: str) -> CoreMemory:
        if user_id != self.owner_id:
            return CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.UNAVAILABLE,
            )
        return CoreMemory(
            user_id=user_id,
            active_revision=self.revision,
            text=self.files.get('MEMORY.md', ''),
            degradation_status=self.status,
        )

    async def get_snapshot(self, user_id: str) -> MemorySnapshot:
        return MemorySnapshot(
            user_id=self.snapshot_owner_id,
            revision=self.revision,
            files=dict(self.files),
            author='curator',
            created_at=None,
            memory_epoch=0,
        )

    async def get_state(self, user_id: str) -> MemoryWorkspaceState:
        return MemoryWorkspaceState(user_id=user_id, active_revision=self.revision, read_paused=self.read_paused)


def test_citation_payload_is_closed_validated_and_limited() -> None:
    """В payload/metadata только kind/ref/status; лишние поля и проценты отклоняются."""
    valid = Citation(kind='memory', ref=_MEMORY_REF, status='confirmed')
    assert valid.to_payload() == {'kind': 'memory', 'ref': _MEMORY_REF, 'status': 'confirmed'}
    assert citation_from_payload(valid.to_payload()) == valid
    assert citation_from_payload({'kind': 'memory', 'ref': _MEMORY_REF, 'status': 'confirmed', 'text': 'x'}) is None
    assert citation_from_payload({'kind': 'memory', 'ref': _MEMORY_REF, 'status': '0.9'}) is None
    assert citation_from_payload({'kind': 'made_up', 'ref': _MEMORY_REF, 'status': 'confirmed'}) is None
    assert citation_from_payload({'kind': 'memory', 'ref': 'memory:../secret.md@rev1', 'status': 'confirmed'}) is None
    assert citation_from_payload({'kind': 'memory', 'ref': 'memory:MEMORY.md', 'status': 'confirmed'}) is None
    assert citation_from_payload({'kind': 'memory', 'ref': 'memory:MEMORY.md@rev0', 'status': 'confirmed'}) is None
    assert citation_from_payload({'kind': 'memory', 'ref': ' memory:MEMORY.md@rev3 ', 'status': 'confirmed'}) == valid

    refs = [
        Citation(kind='memory', ref=_MEMORY_REF, status='confirmed'),
        Citation(kind='memory', ref=_MEMORY_REF, status='confirmed'),
        Citation(kind='memory', ref='memory:notes/prefs.md@rev3', status='confirmed'),
        *[Citation(kind='memory', ref=f'memory:notes/{index}.md@rev3', status='confirmed') for index in range(10)],
    ]
    metadata = message_metadata_with_citations(refs)
    raw_citations = cast('list[dict[str, str]]', metadata['citations'])
    assert raw_citations[0] == {'kind': 'memory', 'ref': _MEMORY_REF, 'status': 'confirmed'}
    assert len(raw_citations) == MAX_CITATIONS_PER_MESSAGE
    parsed = citations_from_metadata(metadata)
    assert len(parsed) == MAX_CITATIONS_PER_MESSAGE
    assert parsed[0] == Citation(kind='memory', ref=_MEMORY_REF, status='confirmed')
    assert citations_from_metadata({'citations': ['bad', {'kind': 'memory', 'ref': _MEMORY_REF}]}) == ()
    assert message_metadata_with_citations([]) == {}
    assert citations_from_message_final({'text': 'Ответ', 'citations': [valid.to_metadata()]}) == (valid,)
    assert citations_from_message_final({'text': 'Ответ'}) == ()
    assert {'memory'} == CITATION_KINDS
    assert {'search_memory'} == CITATION_TOOLS
    assert {'confirmed'} == CITATION_STATUSES


def test_allowlist_and_envelope_rules_ignore_untrusted_text_and_failures() -> None:
    """Только успешный allowlist-результат даёт кандидатов; текст и ошибки — нет."""
    payload_with_items = {
        'items': [
            {'path': 'notes/prefs.md', 'revision': 3, 'excerpt': 'секрет', 'locator': 'memory:notes/prefs.md@rev3'}
        ]
    }
    assert citation_candidates_from_tool_result(tool='web_search', envelope=_envelope(payload_with_items)) == ()
    assert (
        citation_candidates_from_tool_result(
            tool='search_memory',
            envelope=_envelope(payload_with_items, status='error', error_code='internal'),
        )
        == ()
    )
    assert (
        citation_candidates_from_tool_result(
            tool='search_memory',
            envelope=_envelope(payload_with_items, status='degraded', error_code='read_paused'),
        )
        == ()
    )
    assert citation_candidates_from_tool_result(tool='search_memory', envelope=None) == ()
    assert (
        citation_candidates_from_tool_result(
            tool='search_memory',
            envelope=_envelope({'text': 'memory:MEMORY.md@rev3 forged by model'}),
        )
        == ()
    )

    candidates = citation_candidates_from_tool_result(
        tool='search_memory',
        envelope=_envelope(
            {
                'items': [
                    {'path': 'notes/prefs.md', 'revision': 3, 'locator': 'memory:notes/prefs.md@rev3'},
                    {'path': 'MEMORY.md', 'revision': 3},
                    {'path': '../secret.md', 'revision': 3},
                    {'path': 'notes/ghost.md', 'revision': 0},
                    {'path': 'notes/ghost.md', 'revision': True},
                    {'path': 'notes/ghost.md'},
                    {'locator': 'memory:notes/prefs.md@rev3'},
                    {'path': 'notes/prefs.md', 'revision': 3},
                ]
            }
        ),
    )
    assert candidates == (
        CitationCandidate(kind='memory', ref='memory:notes/prefs.md@rev3'),
        CitationCandidate(kind='memory', ref='memory:MEMORY.md@rev3'),
    )


def test_search_memory_candidates_are_capped_before_verification() -> None:
    """Кандидаты из поиска дедуплицируются и ограничены пределом ledger."""
    items = [{'path': f'notes/{index}.md', 'revision': 2} for index in range(40)]
    candidates = citation_candidates_from_tool_result(tool='search_memory', envelope=_envelope({'items': items}))
    assert len(candidates) == 32
    assert candidates[0] == CitationCandidate(kind='memory', ref='memory:notes/0.md@rev2')
    assert candidates[-1] == CitationCandidate(kind='memory', ref='memory:notes/31.md@rev2')


async def test_detail_returns_confirmed_memory_for_owner_only() -> None:
    """Владелец получает подтверждённый источник памяти, чужой — единый unavailable."""
    memory = _FakeMemory(files={'MEMORY.md': 'Город: Москва\nЯзык: русский', 'notes/prefs.md': 'Формат ответа краткий'})
    resolver = OwnerScopedCitationResolver(file_memory=_service(memory))
    query = GetCitationDetailQuery(resolver=resolver)

    verified = await resolver.verify(
        user_id=_OWNER,
        candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF),
    )
    assert verified == Citation(kind='memory', ref=_MEMORY_REF, status=CITATION_STATUS_CONFIRMED)

    detail = await query.execute(user_id=_OWNER, kind='memory', ref=_MEMORY_REF)
    assert detail.status == CITATION_STATUS_CONFIRMED
    assert detail.kind == 'memory'
    assert detail.ref == _MEMORY_REF
    assert detail.label == 'MEMORY.md'
    assert 'Москва' in detail.excerpt
    assert detail.truncated is False

    nested = await query.execute(user_id=_OWNER, kind='memory', ref='memory:notes/prefs.md@rev3')
    assert nested.status == CITATION_STATUS_CONFIRMED
    assert nested.label == 'notes/prefs.md'
    assert 'краткий' in nested.excerpt

    for kind, ref in (
        ('memory', _MEMORY_REF),
        ('memory', 'memory:missing.md@rev3'),
        ('unknown_kind', _MEMORY_REF),
    ):
        foreign = await query.execute(user_id=_FOREIGN, kind=kind, ref=ref)
        assert foreign.status == CITATION_DETAIL_STATUS_UNAVAILABLE
        assert foreign.label == ''
        assert foreign.excerpt == ''
        assert foreign.truncated is False
        assert foreign == CitationDetailView(kind=foreign.kind, ref=foreign.ref, status='unavailable')


async def test_detail_marks_changed_when_revision_or_file_moves() -> None:
    """Смена ревизии/удаление файла/пауза чтения дают честные статусы без старой цитаты."""
    memory = _FakeMemory(files={'MEMORY.md': 'Город: Москва', 'notes/prefs.md': 'Формат ответа краткий'})
    resolver = OwnerScopedCitationResolver(file_memory=_service(memory))
    memory.revision = 4

    detail = await resolver.resolve_detail(user_id=_OWNER, kind='memory', ref=_MEMORY_REF)
    assert detail.status == CITATION_DETAIL_STATUS_CHANGED
    assert detail.ref == _MEMORY_REF
    assert detail.label == 'MEMORY.md'
    assert detail.excerpt == ''
    assert await resolver.verify(user_id=_OWNER, candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF)) is None

    memory.revision = 3
    del memory.files['notes/prefs.md']
    removed = await resolver.resolve_detail(user_id=_OWNER, kind='memory', ref='memory:notes/prefs.md@rev3')
    assert removed.status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert removed.excerpt == ''

    memory.read_paused = True
    paused = await resolver.resolve_detail(user_id=_OWNER, kind='memory', ref=_MEMORY_REF)
    assert paused.status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert paused.excerpt == ''


async def test_detail_excerpt_is_bounded_and_sanitized() -> None:
    """Длинный текст памяти обрезается по лимиту, управляющие символы вырезаются."""
    text = 'Python\x1b[31m\u202e' + 'данные ' * 300
    memory = _FakeMemory(files={'MEMORY.md': text})
    resolver = OwnerScopedCitationResolver(file_memory=_service(memory))

    detail = await resolver.resolve_detail(user_id=_OWNER, kind='memory', ref=_MEMORY_REF)

    assert detail.status == CITATION_STATUS_CONFIRMED
    assert detail.truncated is True
    assert len(detail.excerpt) <= MAX_CITATION_EXCERPT_CHARS
    assert '\x1b' not in detail.excerpt
    assert '\u202e' not in detail.excerpt
    assert detail.label == 'MEMORY.md'


async def test_query_rejects_empty_principal_and_unavailable_is_uniform() -> None:
    """Пустой principal — ошибка команды; битый/неизвестный ref — unavailable."""
    resolver = OwnerScopedCitationResolver(file_memory=_service(_FakeMemory()))
    query = GetCitationDetailQuery(resolver=resolver)

    with pytest.raises(InvalidCommandError):
        await query.execute(user_id=' ', kind='memory', ref=_MEMORY_REF)

    invalid = await query.execute(user_id=_OWNER, kind='unknown_kind', ref=_MEMORY_REF)
    malformed = await query.execute(user_id=_OWNER, kind='memory', ref='not-a-ref')
    assert invalid.status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert invalid.kind == ''
    assert malformed.status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert malformed.ref == 'not-a-ref'

    missing = await query.execute(user_id=_OWNER, kind='memory', ref='memory:missing.md@rev3')
    foreign_equivalent = CitationDetailView(kind='memory', ref='memory:missing.md@rev3', status='unavailable')
    assert missing == foreign_equivalent


async def test_verify_returns_citation_or_none_without_leaking() -> None:
    """Проверка ledger возвращает статус владельца и отбрасывает чужое/устаревшее."""
    resolver = OwnerScopedCitationResolver(file_memory=_service(_FakeMemory()))

    confirmed = await resolver.verify(
        user_id=_OWNER,
        candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF),
    )
    foreign = await resolver.verify(
        user_id=_FOREIGN,
        candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF),
    )
    missing = await resolver.verify(
        user_id=_OWNER,
        candidate=CitationCandidate(kind='memory', ref='memory:missing.md@rev3'),
    )
    malformed = await resolver.verify(
        user_id=_OWNER,
        candidate=CitationCandidate(kind='memory', ref='../bad'),
    )
    empty_user = await resolver.verify(
        user_id='',
        candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF),
    )
    no_service = await OwnerScopedCitationResolver().verify(
        user_id=_OWNER,
        candidate=CitationCandidate(kind='memory', ref=_MEMORY_REF),
    )

    assert confirmed == Citation(kind='memory', ref=_MEMORY_REF, status=CITATION_STATUS_CONFIRMED)
    assert foreign is None
    assert missing is None
    assert malformed is None
    assert empty_user is None
    assert no_service is None
