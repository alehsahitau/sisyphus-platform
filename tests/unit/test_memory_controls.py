"""Пользовательские переключатели памяти, правка эпизодов и источники."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.errors import InvalidCommandError
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ListMemoriesQuery,
    ProposeMemoryCommand,
    ReviseMemoryCommand,
    SearchMemoryQuery,
    SetMemoryControlsCommand,
    SetPinnedCommand,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.domain.memory import AssertionMode, MemoryOrigin, MemoryRecord, SlotRegistry
from tests.support.storage import InMemoryMemoryRepository

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_controls'
_SLOT = 'task.output_format'


def _service() -> MemoryService:
    """Сервис с включёнными флагами памяти."""
    return MemoryService(
        repository=InMemoryMemoryRepository(),
        slots=SlotRegistry(),
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            episodic_enabled=True,
            semantic_candidates_enabled=True,
        ),
        clock=lambda: _NOW,
    )


async def _confirmed(service: MemoryService) -> MemoryRecord:
    """Создать и подтвердить semantic-запись."""
    candidate = await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key=_SLOT,
            value='remote',
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.EXPLICIT,
            source_segment_id='seg-1',
            source_refs=({'type': 'run', 'id': 'run-1'}, {'type': 'message', 'id': 'msg-1'}),
        )
    )
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    await service.set_pinned(SetPinnedCommand(user_id=_USER, memory_id=active.memory_id, pinned=True))
    return active


async def test_read_pause_hides_context_and_search_but_keeps_management() -> None:
    """«Не использовать» убирает память из контекста и поиска, но список остаётся."""
    service = _service()
    await _confirmed(service)
    before = await service.user_state(_USER)

    await service.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=True, write_paused=False))
    after = await service.user_state(_USER)
    assert after.memory_revision > before.memory_revision

    context = await service.build_context(user_id=_USER)
    assert context.degradation_status == 'read_paused'
    assert context.is_empty
    items, _state, status = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert items == []
    assert status == 'read_paused'
    assert len(await service.list_memories(ListMemoriesQuery(user_id=_USER))) == 1


async def test_read_pause_applies_from_next_turn_and_keeps_already_issued_context() -> None:
    """Пауза чтения действует со следующего хода; уже выданный объект не мутируется.

    `build_context`/`search` соблюдают паузу сразу. Сам ранее собранный объект
    остаётся значением до завершения run; HITL-resume пересобирает контекст и
    аннулирует старый блок отдельно, в исполнителе.
    """
    service = _service()
    await _confirmed(service)
    issued = await service.build_context(user_id=_USER)
    assert issued.confirmed

    await service.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=True, write_paused=False))

    next_turn = await service.build_context(user_id=_USER)
    assert next_turn.is_empty
    assert next_turn.degradation_status == 'read_paused'
    items, _state, status = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert items == []
    assert status == 'read_paused'

    assert issued.confirmed == {'task.output_format': 'remote'}


async def test_write_pause_blocks_new_memory_but_allows_delete() -> None:
    """«Не записывать» блокирует propose/confirm/revise, но не управление."""
    service = _service()
    candidate = await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key=_SLOT,
            value='hybrid',
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.EXPLICIT,
            source_segment_id='seg-2',
        )
    )
    await service.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=True))

    with pytest.raises(InvalidCommandError):
        await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    with pytest.raises(InvalidCommandError):
        await service.propose(
            ProposeMemoryCommand(
                user_id=_USER,
                slot_key=_SLOT,
                value='office',
                origin_type=MemoryOrigin.USER_MESSAGE,
                assertion_mode=AssertionMode.EXPLICIT,
                source_segment_id='seg-3',
            )
        )
    assert (
        await service.record_episodic(
            user_id=_USER,
            content='Отправили отклик.',
            source_refs=({'type': 'run', 'id': 'run-2'},),
        )
        is None
    )

    await service.delete(DeleteMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    assert await service.list_memories(ListMemoriesQuery(user_id=_USER)) == []


async def test_episodic_content_can_be_revised() -> None:
    """Эпизод редактируется как текст, без слота."""
    service = _service()
    episode = await service.record_episodic(
        user_id=_USER,
        content='Отправили отклик в компанию A.',
        source_refs=({'type': 'run', 'id': 'run-3'},),
    )
    assert episode is not None

    revised = await service.revise(
        ReviseMemoryCommand(
            user_id=_USER,
            memory_id=episode.memory_id,
            expected_revision=episode.revision,
            value=None,
            content='Отправили отклик в компанию B.',
        )
    )

    assert revised.content == 'Отправили отклик в компанию B.'
    assert revised.kind is episode.kind
    assert revised.expires_at == episode.expires_at
    assert revised.source_segment_id is None


async def test_all_source_refs_are_visible() -> None:
    """UI видит все источники записи, включая run."""
    service = _service()
    await _confirmed(service)

    [item] = await service.list_memories(ListMemoriesQuery(user_id=_USER))

    assert item.source_refs == ('run-1', 'msg-1')
    assert item.source_ref == 'run-1'
