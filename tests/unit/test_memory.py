"""Memory v1: state machine, confirm/conflict, scope, deletion и pinned-проекция."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ForgetAllMemoryCommand,
    ListMemoriesQuery,
    ProposeMemoryCommand,
    RejectMemoryCommand,
    ReviseMemoryCommand,
    SearchMemoryQuery,
    SetPinnedCommand,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.bootstrap.tools.memory_tools import build_memory_tools
from src.domain.memory import (
    AssertionMode,
    MemoryOrigin,
    MemoryRecord,
    MemoryStatus,
    ScopeType,
    SlotRegistry,
)
from tests.support.storage import InMemoryMemoryRepository

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_memory'


def _service(*, policy: MemoryPolicy | None = None) -> tuple[MemoryService, InMemoryMemoryRepository]:
    """Собрать сервис с включёнными флагами и фиксированными часами."""
    repository = InMemoryMemoryRepository()
    effective = policy or MemoryPolicy(
        read_enabled=True,
        write_enabled=True,
        pinned_enabled=True,
        episodic_enabled=True,
        semantic_candidates_enabled=True,
    )
    return MemoryService(repository=repository, slots=SlotRegistry(), policy=effective, clock=lambda: _NOW), repository


async def _propose(
    service: MemoryService,
    slot: str,
    value: object,
    *,
    source_segment_id: str = 'seg-1',
    scope_type: ScopeType = ScopeType.GLOBAL,
    scope_id: str | None = None,
    assertion_mode: AssertionMode = AssertionMode.EXPLICIT,
) -> MemoryRecord:
    """Создать семантического кандидата."""
    return await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key=slot,
            value=value,
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=assertion_mode,
            scope_type=scope_type,
            scope_id=scope_id,
            source_segment_id=source_segment_id,
        )
    )


async def _pin(service: MemoryService, record: MemoryRecord) -> None:
    """Закрепить подтверждённую запись для pinned-проекции."""
    await service.set_pinned(SetPinnedCommand(user_id=_USER, memory_id=record.memory_id, pinned=True))


async def test_semantic_is_candidate_until_confirmed() -> None:
    """Semantic не становится current без явного подтверждения."""
    service, _ = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')

    assert candidate.status is MemoryStatus.CANDIDATE
    items, _, status = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert status == 'ok'
    assert items == []

    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    assert active.status is MemoryStatus.ACTIVE
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert [item.content for item in items] == ['task.output_format: remote']


async def test_inferred_candidate_does_not_override_confirmed() -> None:
    """Inferred-кандидат не меняет confirmed current, пока его не подтвердят."""
    service, _ = _service()
    first = await _propose(service, 'communication.language', 'ru')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=first.memory_id))
    inferred = await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key='communication.language',
            value='en',
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.INFERRED,
            source_segment_id='seg-2',
        )
    )

    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='communication.language'))
    assert [item.content for item in items] == ['communication.language: ru']
    assert inferred.status is MemoryStatus.CANDIDATE


async def test_confirm_supersedes_same_slot_and_is_visible_historically() -> None:
    """Новое подтверждённое значение вытесняет старое; старое видно только в historical."""
    service, _ = _service()
    first = await _propose(service, 'task.constraints', ['ML Engineer'], source_segment_id='seg-1')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=first.memory_id))
    second = await _propose(service, 'task.constraints', ['AI Engineer'], source_segment_id='seg-2')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=second.memory_id))

    current, _, _ = await service.search(
        SearchMemoryQuery(user_id=_USER, query='task.constraints', time_intent='current')
    )
    historical, _, _ = await service.search(
        SearchMemoryQuery(user_id=_USER, query='task.constraints', time_intent='historical')
    )

    assert len(current) == 1
    assert 'AI Engineer' in current[0].content
    assert any('ML Engineer' in item.content for item in historical)


async def test_set_slot_adds_instead_of_replacing() -> None:
    """«Добавь роль» дополняет набор, а не заменяет его."""
    service, _ = _service()
    first = await _propose(service, 'task.constraints', ['ML Engineer'], source_segment_id='seg-1')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=first.memory_id))
    second = await _propose(service, 'task.constraints', ['AI Engineer'], source_segment_id='seg-2')

    assert second.value == ['ML Engineer', 'AI Engineer']


async def test_revise_creates_new_active_revision() -> None:
    """Исправление создаёт новую ревизию и вытесняет старую."""
    service, _ = _service()
    candidate = await _propose(service, 'communication.language', 'ru')
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))

    revised = await service.revise(
        ReviseMemoryCommand(
            user_id=_USER,
            memory_id=active.memory_id,
            expected_revision=active.revision,
            value='en',
        )
    )

    assert revised.revision == active.revision + 1
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='communication.language'))
    assert [item.content for item in items] == ['communication.language: en']


async def test_stale_revision_returns_conflict() -> None:
    """Параллельная правка той же ревизии не перезаписывается молча."""
    service, _ = _service()
    candidate = await _propose(service, 'communication.language', 'ru')

    with pytest.raises(VersionConflictError):
        await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id, expected_revision=999))


async def test_repository_activate_rejects_stale_revision() -> None:
    """Repository-level optimistic locking отвергает устаревшую ревизию до активации."""
    service, repository = _service()
    candidate = await _propose(service, 'communication.language', 'ru')

    with pytest.raises(VersionConflictError):
        await repository.activate(
            user_id=_USER,
            memory_id=candidate.memory_id,
            expected_revision=candidate.revision + 1,
            now=_NOW,
        )

    stored = await repository.get(user_id=_USER, memory_id=candidate.memory_id)
    assert stored is not None
    assert stored.status is MemoryStatus.CANDIDATE


async def test_concurrent_activate_of_same_revision_has_one_winner() -> None:
    """Две конкурентные активации одной ревизии: один успех, один конфликт."""
    service, repository = _service()
    candidate = await _propose(service, 'communication.language', 'ru')
    barrier = asyncio.Barrier(2)

    async def _activate() -> str:
        await barrier.wait()
        try:
            await repository.activate(
                user_id=_USER,
                memory_id=candidate.memory_id,
                expected_revision=candidate.revision,
                now=_NOW,
            )
        except VersionConflictError:
            return 'conflict'
        return 'ok'

    outcomes = await asyncio.gather(_activate(), _activate())

    assert sorted(outcomes) == ['conflict', 'ok']
    records = await repository.list_records(user_id=_USER, include_history=True)
    assert [record.status for record in records].count(MemoryStatus.ACTIVE) == 1


async def test_reject_keeps_current_untouched() -> None:
    """Отклонение кандидата не меняет active."""
    service, _ = _service()
    active = await _propose(service, 'task.output_format', 'remote')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=active.memory_id))
    candidate = await _propose(service, 'task.output_format', 'office', source_segment_id='seg-2')

    await service.reject(RejectMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='task.output_format'))
    assert [item.content for item in items] == ['task.output_format: remote']


async def test_scope_applies_only_to_matching_task() -> None:
    """Task-scope не меняет global и не доставляется вне своей задачи."""
    service, _ = _service()
    global_candidate = await _propose(service, 'task.output_format', 'remote', source_segment_id='g')
    global_active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=global_candidate.memory_id))
    await _pin(service, global_active)
    task_candidate = await _propose(
        service,
        'task.output_format',
        'hybrid',
        source_segment_id='t',
        scope_type=ScopeType.TASK,
        scope_id='task-1',
    )
    task_active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=task_candidate.memory_id))
    await _pin(service, task_active)

    global_context = await service.build_context(user_id=_USER)
    task_context = await service.build_context(user_id=_USER, scope_type=ScopeType.TASK, scope_id='task-1')

    assert global_context.confirmed['task.output_format'] == 'remote'
    assert task_context.confirmed['task.output_format'] == 'hybrid'


async def test_pinned_context_has_limits_and_deterministic_order() -> None:
    """Pinned соблюдает лимит элементов и фиксированный порядок ключей."""
    service, _ = _service(
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            semantic_candidates_enabled=True,
            max_context_items=2,
        )
    )
    for index, slot in enumerate(('task.constraints', 'task.output_format', 'communication.language')):
        candidate = await _propose(
            service, slot, ['x'] if slot == 'task.constraints' else 'ru', source_segment_id=f's{index}'
        )
        active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
        await _pin(service, active)

    context = await service.build_context(user_id=_USER)

    assert list(context.confirmed) == ['task.constraints', 'task.output_format']
    assert context.excluded == {'communication.language': 'max_items'}
    assert context.manifest['memory_revision'] >= 3
    assert len(context.manifest['records']) == 2
    assert context.manifest['excluded'] == {'communication.language': 'max_items'}


async def test_unpin_removes_from_context() -> None:
    """Открепление убирает запись из pinned, но оставляет в поиске."""
    service, _ = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    await _pin(service, active)
    assert (await service.build_context(user_id=_USER)).confirmed

    await service.set_pinned(SetPinnedCommand(user_id=_USER, memory_id=active.memory_id, pinned=False))

    assert (await service.build_context(user_id=_USER)).confirmed == {}
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert len(items) == 1


async def test_delete_removes_from_context_and_search() -> None:
    """Удалённая запись не возвращается ни в pinned, ни в current search."""
    service, _ = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))

    await service.delete(DeleteMemoryCommand(user_id=_USER, memory_id=active.memory_id))

    context = await service.build_context(user_id=_USER)
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert context.confirmed == {}
    assert items == []


async def test_list_memories_is_bounded_by_limit() -> None:
    """UI не читает всю память: выборка ограничивается на стороне хранилища."""
    service, _ = _service()
    await _propose(service, 'task.output_format', 'remote', source_segment_id='seg-1')
    await _propose(service, 'communication.language', 'ru', source_segment_id='seg-2')

    items = await service.list_memories(ListMemoriesQuery(user_id=_USER, limit=1))

    assert len(items) == 1


async def test_forget_all_increments_epoch_and_removes_everything() -> None:
    """Forget All очищает записи и увеличивает эпоху."""
    service, repository = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))

    await service.forget_all(ForgetAllMemoryCommand(user_id=_USER))

    state = await repository.state(user_id=_USER)
    items = await service.list_memories(ListMemoriesQuery(user_id=_USER, include_history=True))
    assert state.memory_epoch == 1
    assert items == []


async def test_expire_retention_marks_candidates_expired() -> None:
    """Retention переводит просроченных кандидатов в expired."""
    service, repository = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')

    expired = await repository.expire(now=_NOW + timedelta(days=31))

    assert expired == 1
    stored = await repository.get(user_id=_USER, memory_id=candidate.memory_id)
    assert stored is not None
    assert stored.status is MemoryStatus.EXPIRED


async def test_replay_of_segment_does_not_create_duplicate() -> None:
    """Повторная доставка события не создаёт второй кандидат."""
    service, _ = _service()
    first = await _propose(service, 'task.output_format', 'remote', source_segment_id='same')
    second = await _propose(service, 'task.output_format', 'remote', source_segment_id='same')

    assert first.memory_id == second.memory_id


async def test_acl_blocks_other_user() -> None:
    """Чужие записи недоступны по memory_id."""
    service, _ = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')

    with pytest.raises(NotFoundError, match='не найден'):
        await service.confirm(ConfirmMemoryCommand(user_id='other', memory_id=candidate.memory_id))


async def test_disabled_write_is_rejected() -> None:
    """При выключенной записи use case не создаёт кандидата."""
    service, _ = _service(policy=MemoryPolicy())

    with pytest.raises(InvalidCommandError):
        await _propose(service, 'task.output_format', 'remote')


async def test_disabled_read_reports_degradation_not_empty() -> None:
    """Выключенное чтение — явная деградация, а не «ничего не найдено»."""
    service, _ = _service(policy=MemoryPolicy(write_enabled=True, semantic_candidates_enabled=True))

    items, _, status = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert items == []
    assert status == 'read_disabled'


async def test_propose_memory_tool_creates_candidate_only() -> None:
    """Агент предлагает кандидата; current не меняется до подтверждения."""
    service, _ = _service()
    tools = {tool.name: tool for tool in build_memory_tools(service=service)}
    tool = tools['propose_memory']

    envelope = await tool.ainvoke(
        {'slot_key': 'task.output_format', 'value': 'remote'},
        config={'configurable': {'user_id': _USER, 'run_id': 'run-42'}},
    )

    assert envelope['status'] == 'ok'
    assert envelope['data']['status'] == 'candidate'
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert items == []
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=UUID(str(envelope['data']['memory_id']))))
    items, _, _ = await service.search(SearchMemoryQuery(user_id=_USER, query='remote'))
    assert [item.content for item in items] == ['task.output_format: remote']


async def test_search_memory_tool_uses_principal_and_envelope() -> None:
    """Инструмент берёт identity из configurable и возвращает envelope."""
    service, _ = _service()
    candidate = await _propose(service, 'task.output_format', 'remote')
    await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    tool = {item.name: item for item in build_memory_tools(service=service)}['search_memory']

    envelope = await tool.ainvoke(
        {'query': 'remote'},
        config={'configurable': {'user_id': _USER}},
    )

    assert envelope['status'] == 'ok'
    assert envelope['data']['items'][0]['content'] == 'task.output_format: remote'
    assert envelope['provenance']['trust_level'] == 'untrusted_data'


async def test_search_memory_tool_rejects_missing_principal() -> None:
    """Без principal инструмент не раскрывает память."""
    service, _ = _service()
    tool = {item.name: item for item in build_memory_tools(service=service)}['search_memory']

    envelope = await tool.ainvoke({'query': ''}, config={'configurable': {}})

    assert envelope['status'] == 'denied'
    assert envelope['error_code'] == 'unauthenticated'


class _UnavailableRepository(InMemoryMemoryRepository):
    """Репозиторий, падающий на чтении (недоступный backend)."""

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        time_intent: Any,
        limit: int,
        now: datetime,
    ) -> list[MemoryRecord]:
        """Смоделировать сбой хранилища."""
        del user_id, query, time_intent, limit, now
        raise ConnectionError('backend down')


async def test_search_memory_tool_reports_unavailable_backend() -> None:
    """Сбой хранилища — честный error-envelope, а не пустой успешный ответ."""
    repository = _UnavailableRepository()
    service = MemoryService(
        repository=repository,
        slots=SlotRegistry(),
        policy=MemoryPolicy(read_enabled=True),
        clock=lambda: _NOW,
    )
    tool = {item.name: item for item in build_memory_tools(service=service)}['search_memory']

    envelope = await tool.ainvoke({'query': 'remote'}, config={'configurable': {'user_id': _USER}})

    assert envelope['status'] == 'error'
    assert envelope['error_code'] == 'unavailable'
    assert envelope['retryable'] is False
    assert envelope['data'] is None


async def test_episodic_is_active_and_expires() -> None:
    """Эпизод активен сразу и имеет expiry."""
    service, _ = _service()
    record = await service.record_episodic(
        user_id=_USER,
        content='Обсуждали переход в ML.',
        source_refs=({'type': 'run', 'id': 'run-1'},),
        run_id='run-1',
        source_segment_id='run-1',
    )

    assert record is not None
    assert record.status is MemoryStatus.ACTIVE
    assert record.expires_at == _NOW + timedelta(days=90)


async def test_revise_parses_raw_value_by_slot_schema() -> None:
    """Тип значения определяется схемой слота: список — по запятой, скаляр — как есть."""
    service, _ = _service()
    roles = await _propose(service, 'task.constraints', ['ML Engineer'])
    language = await _propose(service, 'communication.language', 'ru')

    roles_view = await service.revise(
        ReviseMemoryCommand(
            user_id=_USER,
            memory_id=roles.memory_id,
            expected_revision=roles.revision,
            raw_value='AI Engineer, MLOps',
        )
    )
    language_view = await service.revise(
        ReviseMemoryCommand(
            user_id=_USER,
            memory_id=language.memory_id,
            expected_revision=language.revision,
            raw_value='en',
        )
    )

    assert roles_view.value == ['AI Engineer', 'MLOps']
    assert language_view.value == 'en'
