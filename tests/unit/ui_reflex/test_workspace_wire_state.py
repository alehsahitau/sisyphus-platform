# mypy: disable-error-code="call-arg"
"""Wire-состояние workspace: дельта после загрузок не несёт копии списков.

Списки-источники (`pending`, `runs`, `conversations`, `memories`) остаются
единственными массивами в дельте. Производные представления считает сервер
(backend-only переменные) или компонент, поэтому браузер не получает вторую
копию окна после каждого `load_*`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from src.application.approvals.dto import Proposal
from src.application.conversations.dto import ConversationRecord
from src.application.events import RunStatus
from src.application.memory.dto import MemoryView
from src.application.runs.dto import RunRecord
from src.domain.memory import (
    AssertionMode,
    ConfirmationState,
    MemoryKind,
    MemoryOrigin,
    MemoryStatus,
    ScopeType,
)
from src.ui_reflex.workspace.components.history import _conversations_group
from src.ui_reflex.workspace.components.memory import _memory_list
from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.today import _activity_block
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections import memory as memory_section
from src.ui_reflex.workspace.sections.history import load_conversations, load_pending, load_runs
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_wire_state'
_NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)

#: Производные списки истории: живут в `RunsState`, а не в дельте.
_RUNS_DERIVED_LIST_VARS = (
    'active_runs',
    'finished_runs',
    'filtered_conversations',
    'review_items',
)

#: Производные списки памяти живут в собственном состоянии раздела.
_MEMORY_DERIVED_LIST_VARS = (
    'filtered_memories',
    'filtered_candidates',
    'filtered_confirmed',
)


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


def _memory_state() -> MemoryState:
    return MemoryState(_reflex_internal_init=True, init_substates=False)


def _notify(_text: str, _kind: str = 'error') -> None:
    return None


class _Query:
    """Фейковый use case: `execute` возвращает заданный результат."""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.value


class _MemoryService:
    """Фейковый сервис памяти: список записей и пользовательские паузы."""

    def __init__(self, items: list[MemoryView]) -> None:
        self.items = items

    async def list_memories(self, _query: Any) -> list[MemoryView]:
        return self.items

    async def user_state(self, _user_id: str) -> Any:
        return SimpleNamespace(read_paused=False, write_paused=False)


def _proposal(proposal_id: str) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section='summary',
        before_text='Старое.',
        after_text='Новое.',
        rationale='точнее',
        base_version=2,
        proposal_hash=f'hash-{proposal_id}',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _run(run_id: str, status: RunStatus) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _conversation(conversation_id: str, title: str) -> ConversationRecord:
    return ConversationRecord(
        conversation_id=conversation_id,
        user_id=_USER,
        thread_id=conversation_id,
        title=title,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _memory(content: str, *, status: MemoryStatus) -> MemoryView:
    return MemoryView(
        memory_id=uuid4(),
        logical_id=uuid4(),
        revision=1,
        kind=MemoryKind.SEMANTIC,
        content=content,
        status=status,
        confirmation_state=ConfirmationState.CONFIRMED,
        scope_type=ScopeType.GLOBAL,
        scope_id=None,
        origin_type=MemoryOrigin.USER_UI,
        assertion_mode=AssertionMode.EXPLICIT,
        is_pinned=False,
        is_historical=status is MemoryStatus.SUPERSEDED,
        observed_at=_NOW,
    )


def _container() -> Any:
    return SimpleNamespace(
        list_pending_proposals_query=_Query([_proposal('p1'), _proposal('p2')]),
        list_runs_query=_Query([_run('run-active', RunStatus.RUNNING), _run('run-done', RunStatus.COMPLETED)]),
        list_conversations_query=_Query(
            [_conversation('conv-1', 'Разбор задачи'), _conversation('conv-2', 'План развития')]
        ),
        memory_service=_MemoryService(
            [
                _memory('кандидат', status=MemoryStatus.CANDIDATE),
                _memory('подтверждено', status=MemoryStatus.ACTIVE),
                _memory('история', status=MemoryStatus.SUPERSEDED),
            ]
        ),
    )


def _fields(delta: dict[str, dict[str, Any]], state_class: Any) -> dict[str, Any]:
    """Поля состояния из дельты без служебного суффикса Reflex."""
    state_delta = delta[state_class.get_full_name()]
    return {key.removesuffix('_rx_state_'): value for key, value in state_delta.items()}


def _wire(delta: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return _fields(delta, WorkspaceState)


def _markup(component: Any) -> str:
    """Плоское дерево компонента: имена state-переменных и тексты."""
    return json.dumps(component.render(), default=str, ensure_ascii=False)


async def test_load_all_lists_keeps_only_sources_in_delta() -> None:
    """После загрузок в дельте остаются массивы-источники, а не их копии."""
    # Arrange
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.locale = 'ru'
    memory = _memory_state()
    memory.locale = 'ru'
    memory.memory_read_enabled = True
    container = _container()

    # Act
    await load_pending(runs, container, user_id=_USER, limit=10, notify=_notify)
    await load_runs(runs, container, user_id=_USER, notify=_notify)
    await load_conversations(runs, container, user_id=_USER, notify=_notify)
    await memory_section.load_memories(memory, container, user_id=_USER)
    fields = _fields(runs.get_delta(), RunsState)
    memory_fields = _fields(memory.get_delta(), MemoryState)

    # Assert
    for name in _RUNS_DERIVED_LIST_VARS:
        assert name not in fields, f'{name} — производный список, его место не в дельте'
    for name in _MEMORY_DERIVED_LIST_VARS:
        assert name not in memory_fields, f'{name} — производный список, его место не в дельте'
    list_fields = {name for name, value in fields.items() if isinstance(value, list)}
    assert list_fields == {'pending', 'runs', 'conversations'}
    memory_lists = {name for name, value in memory_fields.items() if isinstance(value, list)}
    assert memory_lists == {'memories'}
    # Скаляры, посчитанные через backend-only списки, доезжают до клиента:
    # иначе счётчики и подпись окна отставали бы от источника.
    assert fields['active_runs_count'] == 1
    assert fields['finished_runs_count'] == 1
    assert fields['pending_count'] == 2
    assert memory_fields['has_filtered_memories'] is True
    assert fields['conversations_window_label']


async def test_delta_has_no_second_copy_of_runs() -> None:
    """Два запуска приходят одним массивом: активные и терминальные не дублируются."""
    # Arrange
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.locale = 'ru'
    container = _container()

    # Act
    await load_runs(runs, container, user_id=_USER, notify=_notify)
    fields = _fields(runs.get_delta(), RunsState)

    # Assert
    assert len(fields['runs']) == 2
    assert sum(len(value) for value in fields.values() if isinstance(value, list)) == 2


async def test_conversation_projection_folds_title_for_client_search() -> None:
    """Проекция кладёт свёрнутое название: клиент фильтрует без второй копии окна."""
    # Arrange
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.locale = 'ru'
    container: Any = SimpleNamespace(
        list_conversations_query=_Query([_conversation('conv-1', '  Разбор ЗАДАЧИ '), _conversation('conv-2', '')])
    )

    # Act
    await load_conversations(runs, container, user_id=_USER, notify=_notify)

    # Assert
    rows = runs.conversations
    assert rows[0]['title_folded'] == 'разбор задачи'
    assert rows[1]['title_folded'] == rows[1]['title'].casefold()
    assert rows[1]['title']


def test_components_iterate_only_source_lists() -> None:
    """Компоненты строят строки из источников, а не из backend-only копий."""
    # Act
    today = _markup(_activity_block())
    history = _markup(_conversations_group())
    memory = _markup(_memory_list())
    review = _markup(_review_content())

    # Assert
    assert '.runs_rx_state_' in today
    assert '.active_runs_rx_state_' not in today
    assert '.finished_runs_rx_state_' not in today
    assert '.conversations_rx_state_' in history
    assert '.history_query_folded_rx_state_' in history
    assert '.filtered_conversations_rx_state_' not in history
    assert '.memories_rx_state_' in memory
    assert '.memory_filter_rx_state_' in memory
    assert '.filtered_candidates_rx_state_' not in memory
    assert '.filtered_confirmed_rx_state_' not in memory
    assert '.pending_rx_state_' in review
    assert '.review_items_rx_state_' not in review


def test_derived_lists_stay_available_to_server_code() -> None:
    """Backend-only переменные остаются вычислимыми для Python и счётчиков."""
    # Arrange
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.pending = [{'proposal_id': 'p1'}, {'proposal_id': 'p2'}]
    runs.review_proposal_id = 'p2'
    runs.runs = [{'run_id': 'r1', 'is_active': '1'}, {'run_id': 'r2', 'is_active': '0'}]
    runs.conversations = [{'conversation_id': 'c1', 'title': 'Разбор'}]
    runs.set_history_query('разбор')
    memory = _memory_state()
    memory.memories = [{'memory_id': 'm1', 'is_candidate': '1', 'is_historical': '0'}]

    # Act / Assert
    assert [item['proposal_id'] for item in runs.review_items] == ['p2']
    assert [item['run_id'] for item in runs.active_runs] == ['r1']
    assert [item['run_id'] for item in runs.finished_runs] == ['r2']
    assert [item['conversation_id'] for item in runs.filtered_conversations] == ['c1']
    assert [item['memory_id'] for item in memory.filtered_candidates] == ['m1']
    assert memory.filtered_confirmed == []
    assert memory.has_filtered_candidates is True
    assert runs.has_filtered_conversations is True
