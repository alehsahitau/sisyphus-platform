# ty: ignore[unknown-argument]
"""Наблюдение за разговором: stale-generation, отсоединение и заметки об ошибках."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.conversations.dto import ConversationPage, ConversationRecord, MessageRecord
from src.application.events import RunStatus
from src.application.runs.dto import ConversationRunState, RunRecord, RunSnapshot
from src.ui_reflex.chat import watch as chat_watch
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.watch import _ConversationWatchPort
from src.ui_reflex.chat.watcher import DETACHED, WatchOutcome, WatchSnapshot, WatchStep

_USER = 'usr_watch'
_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_FOLLOW_POLICY = SimpleNamespace()
_WATCH_POLICY = SimpleNamespace(poll_interval_seconds=1.0, reconnect_max_interval_seconds=5.0)


class _FakeWatchState:
    """Минимальное состояние для адаптера watcher'а без поднятия Reflex."""

    def __init__(self, *, conversation_id: str = 'c1', generation: int = 0) -> None:
        self._conversation_id = conversation_id
        self._watch_conversation_id = conversation_id
        self._watch_generation = generation
        self._watching_conversation_id = ''
        self._principal_user_id = _USER
        self._following_run_id = ''
        self._watch_message_seq = -1
        self._watch_latest = ''
        self._watch_attached: dict[str, str] = {}
        self.approvals: list[dict[str, str]] = []
        self.outbox: list[dict[str, str]] = []
        self.connection_status = 'connected'
        self.status = 'running'
        self.notice = ''
        self.notice_kind = 'info'
        self._detached_notice = False
        self.locale = 'ru'
        self.router = SimpleNamespace(
            session=SimpleNamespace(client_token='client-token'),  # noqa: S106 - тестовый токен
            headers=SimpleNamespace(cookie=''),
        )
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: dict[str, Any] = {}
        self.hooks: dict[str, Any] = {}
        self.lock_entries = 0

    async def __aenter__(self) -> _FakeWatchState:
        self.lock_entries += 1
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        del exc
        return False

    def _session_token(self) -> str:
        return 'session-token'

    async def _run(self, name: str, default: Any) -> Any:
        hook = self.hooks.get(name)
        if hook is not None:
            return await hook()
        return self.results.get(name, default)

    async def _reload_history_messages(self, container: Any, *, user_id: str) -> bool:
        self.calls.append(('reload_history', {'container': container, 'user_id': user_id}))
        return bool(await self._run('reload_history', True))

    async def _sync_pending_cards(self, container: Any, *, user_id: str, pending_ids: Any) -> None:
        self.calls.append(
            (
                'sync_pending_cards',
                {'container': container, 'user_id': user_id, 'pending_ids': tuple(pending_ids)},
            )
        )
        await self._run('sync_pending_cards', None)

    async def _load_outbox(self, user_id: str) -> None:
        self.calls.append(('load_outbox', {'user_id': user_id}))
        await self._run('load_outbox', None)

    async def _watch_restore_terminal(self, container: Any, *, user_id: str) -> bool:
        self.calls.append(('restore_terminal', {'container': container, 'user_id': user_id}))
        return bool(await self._run('restore_terminal', True))

    async def _watch_attach_run(self, container: Any, *, user_id: str, run_id: str) -> str:
        self.calls.append(('attach_run', {'container': container, 'user_id': user_id, 'run_id': run_id}))
        return str(await self._run('attach_run', 'replay'))


class _Query:
    """Фейковый запрос с заранее заданным ответом."""

    def __init__(self, result: Any) -> None:
        self.result = result

    async def execute(self, **_: Any) -> Any:
        return self.result


class _SequenceQuery:
    """Фейковый запрос, отдающий ответы по очереди."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        return self.responses.pop(0)


def _port(
    state: Any,
    *,
    container: Any = None,
    conversation_id: str = 'c1',
    generation: int = 0,
) -> _ConversationWatchPort:
    return _ConversationWatchPort(
        state,
        container=container if container is not None else SimpleNamespace(),
        conversation_id=conversation_id,
        generation=generation,
        token='client-token',  # noqa: S106 - тестовый токен
        user_id=_USER,
        session_token='session-token',  # noqa: S106 - тестовый токен
        follower_policy=_FOLLOW_POLICY,
    )


def _gated_hook(entered: asyncio.Event, release: asyncio.Event, result: Any) -> Any:
    """Хук шага, который висит до явного события и возвращает поздний ответ."""

    async def hook() -> Any:
        entered.set()
        await release.wait()
        return result

    return hook


def _state_response(
    *,
    active: Any = None,
    latest: Any = None,
    deleted: bool = False,
    message_seq: int = 0,
    pending: tuple[str, ...] = (),
    queue_count: int = 0,
) -> Any:
    return SimpleNamespace(
        conversation_id='c1',
        deleted=deleted,
        message_seq=message_seq,
        active_run=active,
        latest_run=latest,
        pending_proposal_ids=pending,
        queue_count=queue_count,
    )


def _conversation() -> ConversationRecord:
    return ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _active_snapshot(*, run_id: str = 'r2') -> RunSnapshot:
    run = RunRecord(
        run_id=run_id,
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.RUNNING,
        created_at=_NOW,
    )
    return RunSnapshot(run=run, events=(), next_seq=-1)


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


async def test_port_reads_following_run_and_checks_current_under_lock() -> None:
    """Адаптер отдаёт живой follower и сверяет поколение под блокировкой."""
    # Arrange
    state = _FakeWatchState(conversation_id='c1', generation=2)
    state._following_run_id = 'r1'
    port = _port(state, generation=2)

    # Act
    following = port.following_run_id()
    current = await port.is_current('c1', 2)
    wrong_generation = await port.is_current('c1', 1)
    state._watch_conversation_id = 'c2'
    wrong_conversation = await port.is_current('c1', 2)
    state._following_run_id = ''

    # Assert
    assert following == 'r1'
    assert current is True
    assert wrong_generation is False
    assert wrong_conversation is False
    assert state.lock_entries == 3
    assert port.following_run_id() == ''


async def test_port_state_builds_snapshot_from_composite_response() -> None:
    """Композитный ответ превращается в снимок тика и запоминается для reload_cards."""
    # Arrange
    state = _FakeWatchState()
    query = _SequenceQuery(
        [
            _state_response(
                active=SimpleNamespace(run_id='r1', status=RunStatus.RUNNING),
                latest=SimpleNamespace(run_id='r2', status=RunStatus.COMPLETED),
                message_seq=7,
                pending=('p2', 'p1'),
                queue_count=3,
            ),
            _state_response(deleted=True),
        ]
    )
    port = _port(state, container=SimpleNamespace(get_conversation_state_query=query))

    # Act
    first = await port.state()
    remembered = port._snapshot
    second = await port.state()

    # Assert
    assert query.calls == [
        {'conversation_id': 'c1', 'actor_user_id': _USER},
        {'conversation_id': 'c1', 'actor_user_id': _USER},
    ]
    assert first == WatchSnapshot(
        conversation_id='c1',
        deleted=False,
        message_seq=7,
        active_run_id='r1',
        active_status='running',
        latest_run_id='r2',
        latest_status='completed',
        pending_ids=('p2', 'p1'),
        queue_count=3,
    )
    assert remembered == first
    assert second == WatchSnapshot(
        conversation_id='c1',
        deleted=True,
        message_seq=0,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
        pending_ids=(),
        queue_count=0,
    )


async def test_port_seed_reads_cards_outbox_and_copies_attached() -> None:
    """Seed собирает ключ карточек, размер очереди и копию эпизодов наблюдения."""
    # Arrange
    state = _FakeWatchState()
    state.approvals = [{'proposal_id': 'p2'}, {'proposal_id': ''}, {}, {'proposal_id': 'p1'}]
    state._watch_message_seq = 5
    state._watch_latest = 'r9'
    state.outbox = [{'message_id': 'm1'}, {'message_id': 'm2'}]
    state._watch_attached = {'r1': 'running'}

    # Act
    seed = await _port(state).seed()

    # Assert
    assert seed.message_seq == 5
    assert seed.latest == 'r9'
    assert seed.cards == 'p1,p2'
    assert seed.outbox_count == 2
    assert seed.attached == {'r1': 'running'}
    seed.attached['r2'] = 'running'
    assert state._watch_attached == {'r1': 'running'}


async def test_port_remember_updates_memory_only_for_current_generation() -> None:
    """Память наблюдения двигается только у актуального поколения и по выполненным шагам."""
    # Arrange
    state = _FakeWatchState(generation=0)
    port = _port(state, generation=0)
    snapshot = WatchSnapshot(
        conversation_id='c1',
        deleted=False,
        message_seq=7,
        active_run_id='r1',
        active_status='running',
        latest_run_id='r9',
        latest_status='completed',
    )

    # Act
    await port.remember(WatchStep(attach_run_id='r1', restore_terminal=True, reload_history=True), snapshot)

    # Assert
    assert state._watch_attached == {'r1': 'running'}
    assert state._watch_latest == 'r9'
    assert state._watch_message_seq == 7

    # Arrange: запоздалое поколение и снимок без активного запуска.
    stale_state = _FakeWatchState(generation=1)
    stale_state._watch_latest = 'old'
    stale_state._watch_message_seq = 2
    empty_snapshot = WatchSnapshot(
        conversation_id='c1',
        deleted=False,
        message_seq=99,
        active_run_id='',
        active_status='',
        latest_run_id='r9',
        latest_status='completed',
    )

    # Act
    await _port(stale_state, generation=0).remember(
        WatchStep(attach_run_id='r1', restore_terminal=True, reload_history=True),
        snapshot,
    )
    await port.remember(WatchStep(attach_run_id='r1'), empty_snapshot)

    # Assert
    assert stale_state._watch_attached == {}
    assert stale_state._watch_latest == 'old'
    assert stale_state._watch_message_seq == 2
    assert state._watch_attached == {'r1': 'running'}
    assert state._watch_latest == 'r9'
    assert state._watch_message_seq == 7


async def test_port_notice_sets_tone_and_only_error_marks_detached_notice() -> None:
    """Ошибка чтения помечает финал неизвестным, информационное сообщение — нет."""
    # Arrange
    state = _FakeWatchState()
    port = _port(state)

    # Act / Assert: info не включает признак отрыва.
    await port.notice('информация', 'info')
    assert state.notice == 'информация'
    assert state.notice_kind == 'info'
    assert state._detached_notice is False

    # Act / Assert: error включает признак и не снимается последующим info.
    await port.notice('сбой чтения', 'error')
    assert state.notice == 'сбой чтения'
    assert state.notice_kind == 'error'
    assert state._detached_notice is True

    await port.notice('', 'info')
    assert state.notice == ''
    assert state.notice_kind == 'info'
    assert state._detached_notice is True


async def test_port_connection_keeps_detached_sticky_and_updates_transport() -> None:
    """Транспортный статус обновляется, но подтверждённый detached не снимается."""
    # Arrange
    state = _FakeWatchState()
    port = _port(state)

    # Act / Assert
    await port.connection('reconnecting', reason='boom')
    assert state.connection_status == 'reconnecting'

    await port.connection('connected')
    assert state.connection_status == 'connected'
    await port.connection('connected')
    assert state.connection_status == 'connected'

    state.connection_status = DETACHED
    await port.connection('connected')
    assert state.connection_status == DETACHED
    await port.connection('reconnecting')
    assert state.connection_status == DETACHED
    await port.connection(DETACHED)
    assert state.connection_status == DETACHED


async def test_port_detached_marks_transport_without_touching_run_status() -> None:
    """Detach не выдумывает терминальный статус запуска."""
    # Arrange
    state = _FakeWatchState()

    # Act
    await _port(state).detached('conversation_deleted')

    # Assert
    assert state.connection_status == DETACHED
    assert state.status == 'running'


async def test_port_apply_rejects_stale_generation_before_steps() -> None:
    """Шаг не запускает побочных эффектов, если поколение уже сменилось."""
    # Arrange
    state = _FakeWatchState(generation=1)
    port = _port(state, generation=0)

    # Act
    applied = await port.apply(WatchStep(reload_history=True, reload_outbox=True))

    # Assert
    assert applied is False
    assert state.calls == []


async def test_port_apply_stops_when_reload_history_fails() -> None:
    """Неудачная перечитка истории не даёт выполнить остальные шаги."""
    # Arrange
    state = _FakeWatchState()
    state.results['reload_history'] = False

    # Act
    applied = await _port(state).apply(WatchStep(reload_history=True, reload_outbox=True))

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['reload_history']


async def test_port_apply_ignores_late_reload_history_after_generation_switch() -> None:
    """Поздний ответ истории старого поколения не выполняет следующий шаг."""
    # Arrange
    state = _FakeWatchState()
    entered = asyncio.Event()
    release = asyncio.Event()
    state.hooks['reload_history'] = _gated_hook(entered, release, True)
    port = _port(state)
    task = asyncio.create_task(port.apply(WatchStep(reload_history=True, reload_outbox=True)))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['reload_history']


async def test_port_apply_uses_snapshot_pending_ids_and_stops_when_stale() -> None:
    """Карточки синхронизируются по снимку тика; смена поколения отменяет шаг."""
    # Arrange
    state = _FakeWatchState()
    query = _SequenceQuery([_state_response(pending=('p2', 'p1'))])
    container = SimpleNamespace(get_conversation_state_query=query)
    entered = asyncio.Event()
    release = asyncio.Event()
    state.hooks['sync_pending_cards'] = _gated_hook(entered, release, None)
    port = _port(state, container=container)
    await port.state()
    task = asyncio.create_task(port.apply(WatchStep(reload_cards=True, reload_outbox=True)))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['sync_pending_cards']
    payload = state.calls[0][1]
    assert payload['pending_ids'] == ('p2', 'p1')
    assert payload['user_id'] == _USER


async def test_port_apply_cards_without_snapshot_passes_empty_pending_ids() -> None:
    """Без предварительного снимка набор pending-карточек пуст, а не угадан."""
    # Arrange
    state = _FakeWatchState()
    port = _port(state)

    # Act
    applied = await port.apply(WatchStep(reload_cards=True))

    # Assert
    assert applied is True
    assert len(state.calls) == 1
    name, payload = state.calls[0]
    assert name == 'sync_pending_cards'
    assert payload['pending_ids'] == ()


async def test_port_apply_stops_when_generation_switches_during_outbox_reload() -> None:
    """Поздняя загрузка outbox старого поколения не запускает восстановление терминала."""
    # Arrange
    state = _FakeWatchState()
    entered = asyncio.Event()
    release = asyncio.Event()
    state.hooks['load_outbox'] = _gated_hook(entered, release, None)
    port = _port(state)
    task = asyncio.create_task(port.apply(WatchStep(reload_outbox=True, restore_terminal=True)))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['load_outbox']
    assert state.calls[0][1] == {'user_id': _USER}


async def test_port_apply_returns_false_when_terminal_restore_failed() -> None:
    """Неудачное восстановление терминала не двигает наблюдение дальше."""
    # Arrange
    state = _FakeWatchState()
    state.results['restore_terminal'] = False

    # Act
    applied = await _port(state).apply(WatchStep(restore_terminal=True, attach_run_id='r2'))

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['restore_terminal']


async def test_port_apply_stops_when_generation_switches_during_terminal_restore() -> None:
    """Позднее восстановление терминала старого поколения отменяет шаг."""
    # Arrange
    state = _FakeWatchState()
    entered = asyncio.Event()
    release = asyncio.Event()
    state.hooks['restore_terminal'] = _gated_hook(entered, release, True)
    port = _port(state)
    task = asyncio.create_task(port.apply(WatchStep(restore_terminal=True, attach_run_id='r2')))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert [name for name, _ in state.calls] == ['restore_terminal']


async def test_port_apply_stops_when_attach_reports_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stale-исход attach не запускает follower."""
    # Arrange
    state = _FakeWatchState()
    state.results['attach_run'] = 'stale'
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)

    # Act
    applied = await _port(state).apply(WatchStep(attach_run_id='r2'))

    # Assert
    assert applied is False
    assert followed == []
    assert [name for name, _ in state.calls] == ['attach_run']


async def test_port_apply_skips_follower_when_attach_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip-исход attach завершает шаг без follower'а."""
    # Arrange
    state = _FakeWatchState()
    state.results['attach_run'] = 'skip'
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)

    # Act
    applied = await _port(state).apply(WatchStep(attach_run_id='r2'))

    # Assert
    assert applied is True
    assert followed == []


async def test_port_apply_stops_when_generation_switches_during_attach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поздний attach старого поколения не запускает follower."""
    # Arrange
    state = _FakeWatchState()
    entered = asyncio.Event()
    release = asyncio.Event()
    state.hooks['attach_run'] = _gated_hook(entered, release, 'replay')
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)
    port = _port(state)
    task = asyncio.create_task(port.apply(WatchStep(attach_run_id='r2')))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert followed == []


async def test_port_apply_stops_when_generation_switches_during_follow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Смена поколения во время follower'а делает шаг устаревшим."""
    # Arrange
    state = _FakeWatchState()
    entered = asyncio.Event()
    release = asyncio.Event()
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))
        entered.set()
        await release.wait()

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)
    port = _port(state)
    task = asyncio.create_task(port.apply(WatchStep(attach_run_id='r2')))

    # Act
    await entered.wait()
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert followed == [(state, _FOLLOW_POLICY)]


@pytest.mark.parametrize('outcome', ['replay', 'resume'])
async def test_port_apply_follows_replay_and_resume_when_current(
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay и resume запускают follower, пока поколение актуально."""
    # Arrange
    state = _FakeWatchState()
    state.results['attach_run'] = outcome
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)

    # Act
    applied = await _port(state).apply(WatchStep(attach_run_id='r2'))

    # Assert
    assert applied is True
    assert followed == [(state, _FOLLOW_POLICY)]
    assert state.calls[0][0] == 'attach_run'
    assert state.calls[0][1]['run_id'] == 'r2'
    assert state.calls[0][1]['user_id'] == _USER


async def test_port_apply_runs_all_steps_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Полный шаг выполняет переходы в протокольном порядке и возвращает успех."""
    # Arrange
    state = _FakeWatchState()
    query = _SequenceQuery([_state_response(pending=('p1',))])
    container = SimpleNamespace(get_conversation_state_query=query)
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)
    port = _port(state, container=container)
    await port.state()
    step = WatchStep(
        attach_run_id='r2',
        reload_history=True,
        reload_cards=True,
        restore_terminal=True,
        reload_outbox=True,
    )

    # Act
    applied = await port.apply(step)

    # Assert
    assert applied is True
    assert [name for name, _ in state.calls] == [
        'reload_history',
        'sync_pending_cards',
        'load_outbox',
        'restore_terminal',
        'attach_run',
    ]
    assert followed == [(state, _FOLLOW_POLICY)]


async def test_stale_history_response_does_not_overwrite_current_messages() -> None:
    """Поздний ответ истории старого разговора не затирает ленту текущего."""
    # Arrange
    state = _chat()
    state._conversation_id = 'c1'
    state._watch_conversation_id = 'c1'
    state._watch_generation = 0
    local = [{'role': 'user', 'text': 'локальное', 'caveat': '', 'run_id': 'r-old', 'rating': '0'}]
    state._messages = [dict(item) for item in local]
    entered = asyncio.Event()
    release = asyncio.Event()
    page = ConversationPage(
        conversation=_conversation(),
        messages=(
            MessageRecord(
                conversation_id='c1',
                message_id='m-1',
                run_id='r2',
                role='user',
                content='чужой ответ',
                seq=1,
            ),
        ),
    )

    class _GatedPageQuery:
        async def execute(self, **_: Any) -> ConversationPage:
            entered.set()
            await release.wait()
            return page

    container = SimpleNamespace(
        get_conversation_page_query=_GatedPageQuery(),
        list_message_feedback_query=_Query({}),
    )
    port = _port(state, container=container, conversation_id='c1', generation=0)
    task = asyncio.create_task(port.apply(WatchStep(reload_history=True)))

    # Act: пока история в пути, пользователь открыл другой разговор.
    await entered.wait()
    state._conversation_id = 'c2'
    state._watch_conversation_id = 'c2'
    state._watch_generation = 1
    release.set()
    applied = await task

    # Assert
    assert applied is False
    assert state._messages == local
    assert state._conversation_id == 'c2'


async def test_error_notice_marks_detached_and_successful_attach_clears_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ошибка привязки помечает финал неизвестным, успешный attach снимает заметку."""
    # Arrange
    state = _chat()
    state._conversation_id = 'c1'
    state._watch_conversation_id = 'c1'
    state._watch_generation = 0
    state._run_id = 'old'
    state.connection_status = DETACHED
    followed: list[Any] = []

    async def _follow(state_arg: Any, *, policy: Any) -> None:
        followed.append((state_arg, policy))

    monkeypatch.setattr(chat_watch.chat_follow, 'follow_run', _follow)
    container = SimpleNamespace(
        get_conversation_page_query=_Query(ConversationPage(conversation=_conversation(), messages=())),
        list_message_feedback_query=_Query({}),
        get_conversation_run_query=_Query(ConversationRunState(active=_active_snapshot(run_id='r2'))),
    )
    port = _port(state, container=container, conversation_id='c1', generation=0)

    # Act: ошибка чтения выставляет detached_notice.
    await port.notice('ошибка чтения', 'error')

    # Assert
    assert state.notice == 'ошибка чтения'
    assert state.notice_kind == 'error'
    assert state._detached_notice is True
    assert state.connection_status == DETACHED

    # Act: успешный attach снимает заметку и возвращает соединение.
    applied = await port.apply(WatchStep(attach_run_id='r2'))

    # Assert
    assert applied is True
    assert state.connection_status == 'connected'
    assert state.notice == ''
    assert state.notice_kind == 'info'
    assert state._detached_notice is False
    assert state._run_id == 'r2'
    assert followed == [(state, _FOLLOW_POLICY)]


async def test_watch_conversation_returns_early_without_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без разговора или пользователя и при уже идущем наблюдении задача не стартует."""

    def _unexpected(*_: Any, **__: Any) -> Any:
        raise AssertionError('watcher не должен собираться')

    monkeypatch.setattr(chat_watch, 'ConversationWatcher', _unexpected)
    monkeypatch.setattr(chat_watch, 'get_app_container', _unexpected)

    # Arrange / Act: пустой разговор.
    state = _FakeWatchState(conversation_id='')
    await chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)

    # Assert
    assert state._watching_conversation_id == ''

    # Arrange / Act: пустой пользователь.
    state = _FakeWatchState()
    state._principal_user_id = ''
    await chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)

    # Assert
    assert state._watching_conversation_id == ''

    # Arrange / Act: наблюдение уже идёт для того же разговора.
    state = _FakeWatchState()
    state._watching_conversation_id = 'c1'
    await chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)

    # Assert
    assert state._watching_conversation_id == 'c1'


async def test_watch_conversation_starts_one_episode_and_keeps_detached_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Новый эпизод после detach сбрасывает только эпизоды attach, но не заметку."""
    # Arrange
    state = _FakeWatchState(generation=2)
    state.connection_status = DETACHED
    state._watch_attached = {'r1': 'running'}
    state._detached_notice = True
    state.notice = 'финал неизвестен'
    container = SimpleNamespace()
    seen: dict[str, Any] = {}
    sync_calls: list[bool] = []

    class _FakeWatcher:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

        async def run(self) -> WatchOutcome:
            seen['attached_during_run'] = dict(state._watch_attached)
            return WatchOutcome('superseded', 2)

    monkeypatch.setattr(chat_watch, 'ConversationWatcher', _FakeWatcher)
    monkeypatch.setattr(chat_watch, 'get_app_container', lambda: container)
    monkeypatch.setattr(
        chat_watch,
        'notify_runtime',
        SimpleNamespace(request_sync=lambda: sync_calls.append(True), active_reconcile_interval=None),
    )

    # Act
    await chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)

    # Assert
    assert seen['conversation_id'] == 'c1'
    assert seen['generation'] == 2
    assert seen['poll_interval'] == 1.0
    assert seen['reconnect_max_interval'] == 5.0
    assert seen['locale'] == 'ru'
    assert seen['reconcile_interval'] is None
    assert seen['attached_during_run'] == {}
    port = seen['port']
    assert port._container is container
    assert port._token == 'client-token'  # noqa: S105 - тестовый токен
    assert port._session_token == 'session-token'  # noqa: S105 - тестовый токен
    assert port._user_id == _USER
    assert state._watch_conversation_id == 'c1'
    assert state._watching_conversation_id == ''
    assert state._watch_generation == 2
    assert state._detached_notice is True
    assert state.notice == 'финал неизвестен'
    assert sync_calls == [True]


async def test_watch_conversation_logs_watcher_failure_and_clears_guard(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Падение цикла наблюдения логируется как ошибка, guard освобождается."""
    # Arrange
    state = _FakeWatchState(generation=1)
    caplog.set_level(logging.ERROR, logger=chat_watch._log.name)

    class _FailingWatcher:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def run(self) -> WatchOutcome:
            raise RuntimeError('watcher boom')

    monkeypatch.setattr(chat_watch, 'ConversationWatcher', _FailingWatcher)
    monkeypatch.setattr(chat_watch, 'get_app_container', SimpleNamespace)
    monkeypatch.setattr(
        chat_watch,
        'notify_runtime',
        SimpleNamespace(request_sync=lambda: None, active_reconcile_interval=None),
    )

    # Act
    with pytest.raises(RuntimeError, match='watcher boom'):
        await chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)

    # Assert
    assert state._watching_conversation_id == ''
    records = [record for record in caplog.records if record.name == chat_watch._log.name]
    assert records
    record = records[-1]
    assert record.levelno == logging.ERROR
    assert record.getMessage() == 'reflex: цикл наблюдения упал'
    assert record.__dict__['conversation_id'] == 'c1'
    assert record.__dict__['error_type'] == 'RuntimeError'


async def test_watch_conversation_old_generation_finish_does_not_clear_new_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Завершение старой задачи не снимает guard нового поколения того же разговора."""
    # Arrange
    state = _FakeWatchState(generation=0)
    old_started = asyncio.Event()
    old_release = asyncio.Event()
    new_started = asyncio.Event()
    new_release = asyncio.Event()
    controls = [(old_started, old_release), (new_started, new_release)]

    class _BlockingWatcher:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs
            self.started, self.release = controls.pop(0)

        async def run(self) -> WatchOutcome:
            self.started.set()
            await self.release.wait()
            return WatchOutcome('superseded', 1)

    monkeypatch.setattr(chat_watch, 'ConversationWatcher', _BlockingWatcher)
    monkeypatch.setattr(chat_watch, 'get_app_container', SimpleNamespace)
    monkeypatch.setattr(
        chat_watch,
        'notify_runtime',
        SimpleNamespace(request_sync=lambda: None, active_reconcile_interval=None),
    )
    old_task = asyncio.create_task(
        chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)
    )
    await old_started.wait()

    # Act: stop_watcher меняет поколение, затем стартует новая задача того же разговора.
    state._watch_generation = 1
    state._watch_conversation_id = ''
    state._watching_conversation_id = ''
    new_task = asyncio.create_task(
        chat_watch.watch_conversation(state, policy=_WATCH_POLICY, follower_policy=_FOLLOW_POLICY)
    )
    await new_started.wait()
    old_release.set()
    await old_task

    # Assert: старая задача не тронула guard новой.
    assert state._watching_conversation_id == 'c1'
    assert state._watch_conversation_id == 'c1'

    # Act: новая задача завершается штатно и снимает свой guard.
    new_release.set()
    await new_task

    # Assert
    assert state._watching_conversation_id == ''
