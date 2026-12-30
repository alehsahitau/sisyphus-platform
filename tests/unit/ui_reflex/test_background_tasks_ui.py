"""Фоновые задачи в чате: проекция, загрузка, отмена, результат и polling."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from tests.unit.ui_reflex.test_chat_watch_stale import _FakeWatchState, _port

from src.application.conversations.dto import MessageRecord
from src.application.errors import NotFoundError
from src.application.subagent_tasks.common import background_tasks_revision
from src.application.subagent_tasks.dto import (
    CancelSubagentTaskResult,
    SubagentTaskView,
)
from src.domain.subagent_task import SubagentCancelSource, SubagentTask, SubagentTaskStatus, SubagentWorkspaceAccess
from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat import background_tasks as chat_tasks
from src.ui_reflex.chat.components import _background_task_card
from src.ui_reflex.chat.components_background_tasks import background_tasks_dock
from src.ui_reflex.chat.history_rows import history_message_row
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.watcher import WatchSeed, WatchSnapshot, WatchStep, _decide
from src.ui_reflex.projection import ChatView, background_task_row
from src.ui_reflex.workspace.sections.notifications import _artifact_path

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _task(
    *,
    task_id: str = 'task-1',
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE,
    current_run_id: str | None = 'run-active',
    delivered_generation: int = 0,
    cancel_requested: bool = False,
    error_code: str | None = None,
    generation: int = 1,
) -> SubagentTask:
    return SubagentTask(
        task_id=task_id,
        user_id='user-a',
        parent_conversation_id='conv-1',
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id='hidden-conv',
        agent_name='data_analyst',
        title='Сводка по рынку',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        deadline_at=_NOW + timedelta(minutes=15),
        status=status,
        generation=generation,
        settled_generation=0 if status is SubagentTaskStatus.ACTIVE else generation,
        delivered_generation=delivered_generation,
        current_run_id=current_run_id,
        result_run_id='run-result' if status is SubagentTaskStatus.SUCCEEDED else None,
        error_code=error_code,
        cancel_requested_at=_NOW if cancel_requested else None,
        cancel_source=SubagentCancelSource.USER if cancel_requested else None,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=_NOW + timedelta(seconds=5) if status is not SubagentTaskStatus.ACTIVE else None,
    )


def _view(  # noqa: PLR0913 - тестовая фабрика DTO
    *,
    task_id: str = 'task-1',
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE,
    public_status: str = '',
    current_run_status: str | None = None,
    delivered_generation: int = 0,
    cancel_requested: bool = False,
    error_code: str | None = None,
    generation: int = 1,
    result: str = '',
    caveat: str = '',
) -> SubagentTaskView:
    task = _task(
        task_id=task_id,
        status=status,
        delivered_generation=delivered_generation,
        cancel_requested=cancel_requested,
        error_code=error_code,
        generation=generation,
    )
    view = SubagentTaskView.from_task(
        task,
        current_run_status=current_run_status,
        result_excerpt=result,
        caveat=caveat,
    )
    if public_status:
        view = replace(view, public_status=public_status)
    return view


class _ListQuery:
    def __init__(self, views: tuple[SubagentTaskView, ...] = ()) -> None:
        self.views = views
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> tuple[SubagentTaskView, ...]:
        self.calls.append(kwargs)
        return self.views


class _GetQuery:
    def __init__(self, views: dict[str, SubagentTaskView] | Exception) -> None:
        self._views = views
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> SubagentTaskView:
        self.calls.append(kwargs)
        if isinstance(self._views, Exception):
            raise self._views
        return self._views[str(kwargs['task_id'])]


class _Cancel:
    def __init__(self, result: CancelSubagentTaskResult) -> None:
        self.result = result
        self.calls: list[Any] = []

    async def execute(self, command: Any) -> CancelSubagentTaskResult:
        self.calls.append(command)
        return self.result


def _state() -> SimpleNamespace:
    state = SimpleNamespace(
        locale='ru',
        background_tasks=[],
        background_tasks_error=False,
        background_task_focus_id='',
        background_task_action_id='',
        _conversation_id='conv-1',
        notices=[],
    )

    def notify(text: str, kind: str = 'info') -> None:
        state.notices.append((text, kind))

    state._notify = notify
    return state


def test_background_task_row_covers_statuses_agent_and_result_fields() -> None:
    """Все семь публичных статусов имеют подписи и тона; результат — флаги и файлы."""
    expected = {
        'pending': ('В очереди', 'neutral'),
        'running': ('Выполняется', 'accent'),
        'cancelling': ('Останавливается', 'warning'),
        'success': ('Готово', 'success'),
        'error': ('Не удалось', 'danger'),
        'cancelled': ('Отменено', 'neutral'),
        'timeout': ('Превышено время', 'warning'),
    }
    view = _view(status=SubagentTaskStatus.SUCCEEDED, delivered_generation=0, error_code='empty_result')
    # try-подобный словарь не нужен: строка принимает и DTO, и плоский dict.
    for status, (label, tone) in expected.items():
        row = background_task_row(
            {
                'task_id': f'task-{status}',
                'title': 'Задача',
                'agent_name': 'code_worker',
                'public_status': status,
                'result_undelivered': status == 'success',
                'has_result': status == 'success',
                'generation': 1,
                'created_at': _NOW,
                'finished_at': _NOW + timedelta(seconds=4),
            },
            locale='ru',
            now=_NOW + timedelta(seconds=4),
        )
        assert row['status_label'] == label
        assert row['status_tone'] == tone
    success = background_task_row(view, locale='ru', now=_NOW + timedelta(seconds=5))
    assert success['agent_label'] == 'Аналитик данных'
    assert success['status'] == 'success'
    assert success['result_available'] == 'true'
    assert success['result_undelivered'] == 'true'
    assert success['duration_label'] == '5,0 с'
    assert success['error_label'] == 'Задача завершилась без результата.'
    assert success['can_cancel'] == 'false'
    assert success['result_loaded'] == '0'
    assert success['files'] == []
    unknown = background_task_row({'public_status': 'future', 'agent_name': 'future_worker'}, locale='en')
    assert unknown['status_label'] == 'Unknown status'
    assert unknown['agent_label'] == 'Worker'
    failed = background_task_row(
        {
            'public_status': 'error',
            'error_code': 'subagent_failed',
            'result_undelivered': True,
        },
        locale='ru',
    )
    assert failed['result_available'] == 'false'
    assert failed['result_hint'] == 'Исход задачи ждёт доставки в чат.'


def test_background_task_files_ignore_untrusted_input() -> None:
    """Проекция не переносит внешние ссылки на файлы и не раскрывает их id."""
    row = background_task_row(
        {
            'task_id': 'task-1',
            'result_files': [
                {'kind': 'unexpected_kind', 'artifact_id': 'secret-id', 'version': 2},
            ],
        },
        locale='en',
    )
    serialized = json.dumps(row, ensure_ascii=False)

    assert row['files'] == []
    assert 'secret-id' not in serialized
    assert 'result_files' not in serialized


async def test_load_background_tasks_merges_loaded_result_only_for_same_generation() -> None:
    """Повторный poll сохраняет раскрытый результат, пока поколение не изменилось."""
    # Arrange
    state = _state()
    first = _view(status=SubagentTaskStatus.SUCCEEDED, delivered_generation=0, result='Готово')
    query = _ListQuery((first,))
    container: Any = SimpleNamespace(list_subagent_tasks_query=query)
    await chat_tasks.load_background_tasks(state, container, user_id='user-a', conversation_id='conv-1')
    assert query.calls[-1] == {'user_id': 'user-a', 'parent_conversation_id': 'conv-1', 'limit': 20}
    state.background_tasks[0].update(
        {'result_loaded': '1', 'result_open': '1', 'result_text': 'Готово', 'result_error': ''}
    )

    # Act: тот же generation — раскрытый результат переносится.
    await chat_tasks.load_background_tasks(state, container, user_id='user-a', conversation_id='conv-1')
    preserved = state.background_tasks[0]

    # Assert
    assert preserved['result_loaded'] == '1'
    assert preserved['result_text'] == 'Готово'

    # Act: новое поколение сбрасывает старый раскрытый результат.
    query.views = (_view(status=SubagentTaskStatus.ACTIVE, generation=2),)
    await chat_tasks.load_background_tasks(state, container, user_id='user-a', conversation_id='conv-1')

    assert state.background_tasks[0]['result_loaded'] == '0'
    assert state.background_tasks[0]['result_text'] == ''


async def test_load_background_tasks_quiet_failure_keeps_existing_cards() -> None:
    """Фоновый опрос не стирает показанные карточки при временном сбое."""
    # Arrange
    state = _state()
    state.background_tasks = [background_task_row(_view(), locale='ru')]

    class _Broken:
        async def execute(self, **_kwargs: object) -> tuple[SubagentTaskView, ...]:
            raise RuntimeError('db down')

    # Act
    container: Any = SimpleNamespace(list_subagent_tasks_query=_Broken())
    ok = await chat_tasks.load_background_tasks(
        state,
        container,
        user_id='user-a',
        conversation_id='conv-1',
        quiet=True,
    )

    # Assert
    assert ok is False
    assert len(state.background_tasks) == 1
    assert state.background_tasks_error is False


async def test_cancel_background_task_forwards_conversation_and_updates_card() -> None:
    """Отмена идёт через use case владельца и обновляет карточку фактическим статусом."""
    # Arrange
    state = _state()
    state.background_tasks = [background_task_row(_view(), locale='ru')]
    cancelled_view = _view(status=SubagentTaskStatus.ACTIVE, cancel_requested=True, public_status='cancelling')
    cancel = _Cancel(CancelSubagentTaskResult(task=cancelled_view, cancelling=True))
    container: Any = SimpleNamespace(
        cancel_subagent_task_use_case=cancel,
        list_subagent_tasks_query=_ListQuery((cancelled_view,)),
    )

    # Act
    ok = await chat_tasks.cancel_background_task(
        state,
        container,
        user_id='user-a',
        task_id='task-1',
        conversation_id='conv-1',
    )

    # Assert
    assert ok is True
    assert len(cancel.calls) == 1
    command = cancel.calls[0]
    assert command.actor_user_id == 'user-a'
    assert command.task_id == 'task-1'
    assert command.source is SubagentCancelSource.USER
    assert command.parent_conversation_id == 'conv-1'
    assert state.background_tasks[0]['status'] == 'cancelling'
    assert state.background_tasks[0]['cancel_requested'] == 'true'
    assert state.notices[-1] == ('Отмена запрошена.', 'info')


async def test_open_background_task_result_loads_text_caveat_files_and_toggles() -> None:
    """Раскрытие результата читает owner-scoped карточку, файлы и оговорку."""
    # Arrange
    state = _state()
    row = background_task_row(_view(status=SubagentTaskStatus.SUCCEEDED), locale='ru')
    state.background_tasks = [row]
    view = _view(status=SubagentTaskStatus.SUCCEEDED, result='Итог', caveat='Оговорка')
    get_query = _GetQuery({'task-1': view})
    container: Any = SimpleNamespace(get_subagent_task_query=get_query)

    # Act
    ok = await chat_tasks.open_background_task_result(state, container, user_id='user-a', task_id='task-1')
    loaded = state.background_tasks[0]

    # Assert
    assert ok is True
    assert get_query.calls == [{'user_id': 'user-a', 'task_id': 'task-1'}]
    assert loaded['result_open'] == '1'
    assert loaded['result_loaded'] == '1'
    assert loaded['result_text'] == 'Итог'
    assert loaded['result_caveat'] == 'Оговорка'
    assert loaded['files'] == []

    # Act: повторный клик сворачивает без нового запроса.
    ok = await chat_tasks.open_background_task_result(state, container, user_id='user-a', task_id='task-1')

    assert ok is True
    assert state.background_tasks[0]['result_open'] == '0'
    assert len(get_query.calls) == 1


async def test_open_background_task_result_reports_owner_refusal() -> None:
    """Чужая задача не раскрывает текст: ошибка остаётся в карточке."""
    # Arrange

    state = _state()
    state.background_tasks = [background_task_row(_view(status=SubagentTaskStatus.SUCCEEDED), locale='ru')]
    container: Any = SimpleNamespace(get_subagent_task_query=_GetQuery(NotFoundError('не найдено')))

    # Act
    ok = await chat_tasks.open_background_task_result(state, container, user_id='user-b', task_id='task-1')

    # Assert
    assert ok is False
    assert state.background_tasks[0]['result_loaded'] == '0'
    assert state.background_tasks[0]['result_error']


async def test_load_focused_background_task_opens_card_for_notification_link() -> None:
    """Ссылка уведомления открывает карточку задачи по id, без скрытых разговоров."""
    # Arrange
    state = _state()
    state._conversation_id = ''
    get_query = _GetQuery({'task-1': _view(status=SubagentTaskStatus.ACTIVE)})
    container: Any = SimpleNamespace(get_subagent_task_query=get_query)

    # Act
    ok = await chat_tasks.load_focused_background_task(state, container, user_id='user-a', task_id='task-1')

    # Assert
    assert ok is True
    assert state.background_task_focus_id == 'task-1'
    assert state.background_tasks[0]['task_id'] == 'task-1'
    assert _artifact_path('subagent_task', 'task 1') == '/chat?task=task%201'


def test_watcher_reloads_background_tasks_only_when_summary_key_changes() -> None:
    """Polling задач запускается по смене ключа и прекращается, когда ключ тот же."""
    # Arrange
    snapshot = WatchSnapshot(
        conversation_id='c1',
        deleted=False,
        message_seq=1,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
        background_tasks_active=1,
        background_tasks_undelivered=0,
        background_tasks_revision='rev-1',
    )
    seed = WatchSeed(message_seq=1, latest='', cards='', outbox_count=0)

    # Act
    first = _decide(snapshot, seed)
    stopped = _decide(
        snapshot, WatchSeed(message_seq=1, latest='', cards='', outbox_count=0, background_tasks='1:0:rev-1')
    )
    empty = WatchStep()

    # Assert
    assert first.reload_background_tasks is True
    assert first.empty is False
    assert stopped.reload_background_tasks is False
    assert stopped.empty is True
    assert empty.empty is True
    idle = WatchSnapshot(
        conversation_id='c1',
        deleted=False,
        message_seq=1,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
    )
    assert idle.background_tasks_key == ''


async def test_initial_load_seeds_summary_key_for_watcher() -> None:
    """Открытие разговора выставляет ключ в формате снимка watcher'а без лишнего чтения."""
    # Arrange
    state: Any = _state()
    initial_key: str = ''
    state._background_tasks_key = initial_key
    view = _view(status=SubagentTaskStatus.ACTIVE)
    query = _ListQuery((view,))
    container: Any = SimpleNamespace(list_subagent_tasks_query=query)

    # Act
    await chat_tasks.load_background_tasks(state, container, user_id='user-a', conversation_id='conv-1')
    snapshot = WatchSnapshot(
        conversation_id='conv-1',
        deleted=False,
        message_seq=0,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
        background_tasks_active=1,
        background_tasks_undelivered=0,
        background_tasks_revision=background_tasks_revision(
            count=1,
            active=1,
            undelivered=0,
            updated_at=view.updated_at,
        ),
    )
    key = str(vars(state)['_background_tasks_key'])
    seed = WatchSeed(
        message_seq=0,
        latest='',
        cards='',
        outbox_count=0,
        background_tasks=key,
    )

    # Assert
    assert key
    assert key == snapshot.background_tasks_key
    assert _decide(snapshot, seed).reload_background_tasks is False
    assert len(query.calls) == 1


async def test_empty_background_tasks_seed_empty_summary_key() -> None:
    """Пустой список задач даёт пустой ключ, совпадающий с первым тиком watcher'а."""
    # Arrange
    state: Any = _state()
    stale_key: str = 'stale:key'
    state._background_tasks_key = stale_key
    query = _ListQuery(())
    container: Any = SimpleNamespace(list_subagent_tasks_query=query)

    # Act
    await chat_tasks.load_background_tasks(state, container, user_id='user-a', conversation_id='conv-1')
    snapshot = WatchSnapshot(
        conversation_id='conv-1',
        deleted=False,
        message_seq=0,
        active_run_id='',
        active_status='',
        latest_run_id='',
        latest_status='',
    )
    key = str(vars(state)['_background_tasks_key'])
    seed = WatchSeed(
        message_seq=0,
        latest='',
        cards='',
        outbox_count=0,
        background_tasks=key,
    )

    # Assert
    assert key == ''
    assert snapshot.background_tasks_key == ''
    assert _decide(snapshot, seed).reload_background_tasks is False
    assert len(query.calls) == 1


def test_summary_key_normalizes_mixed_naive_and_aware_timestamps() -> None:
    """Смешанные naive/aware `updated_at` не ломают начальный ключ watcher'а."""
    # Arrange
    aware = _view(task_id='aware')
    updated_at = aware.updated_at
    assert updated_at is not None
    naive = replace(_view(task_id='naive'), updated_at=updated_at.replace(tzinfo=None))

    # Act
    key = chat_tasks._summary_key_from_views((aware, naive))

    # Assert
    assert key.startswith('2:0:2:2:0:')
    assert key.endswith('+00:00')


async def test_conversation_watch_port_reloads_cards_and_remembers_key() -> None:
    """Адаптер watcher'а перечитывает карточки и фиксирует ключ после успеха."""
    state = _FakeWatchState(conversation_id='c1', generation=0)
    state._background_tasks_key = ''  # ty: ignore[missing-attribute]
    calls: list[tuple[str, Any]] = []

    async def reload_tasks(container: Any, *, user_id: str, summary_key: str = '') -> bool:
        calls.append((user_id, summary_key))
        return True

    state._reload_background_tasks = reload_tasks  # ty: ignore[missing-attribute]
    container: Any = SimpleNamespace(
        get_conversation_state_query=SimpleNamespace(
            execute=lambda **_kwargs: _async_state(active=1, undelivered=0, revision='rev-1')
        )
    )
    port = _port(state, container=container, conversation_id='c1', generation=0)
    snapshot = await port.state()
    step = WatchStep(reload_background_tasks=True)

    applied = await port.apply(step)
    await port.remember(step, snapshot)

    assert applied is True
    assert calls == [('usr_watch', snapshot.background_tasks_key)]
    assert state._background_tasks_key == snapshot.background_tasks_key  # ty: ignore[missing-attribute]


async def _async_state(*, active: int, undelivered: int, revision: str) -> Any:
    return SimpleNamespace(
        conversation_id='c1',
        deleted=False,
        message_seq=1,
        active_run=None,
        latest_run=None,
        pending_proposal_ids=(),
        queue_count=0,
        background_tasks_active=active,
        background_tasks_undelivered=undelivered,
        background_tasks_revision=revision,
    )


def test_background_task_card_and_dock_markup_contains_accessible_actions() -> None:
    """Карточка рисует статус, отмену и раскрытие результата по data-* контракту."""
    # Arrange
    row = background_task_row(_view(status=SubagentTaskStatus.ACTIVE, public_status='running'), locale='ru')
    row.update({'result_available': 'true', 'result_loaded': '1', 'result_open': '1', 'result_text': 'Готовый итог'})
    # Act
    card_markup = json.dumps(_background_task_card(row, state=ChatState).render(), ensure_ascii=False, default=str)
    dock_markup = json.dumps(background_tasks_dock(ChatState).render(), ensure_ascii=False, default=str)

    # Assert
    assert 'data-background-task' in card_markup
    assert card_markup.count('data-background-task-status') == 1
    assert 'data-background-task-cancel' in card_markup
    assert 'data-background-task-result-toggle' in card_markup
    assert 'data-background-task-result' in card_markup
    flat = card_markup.replace('\\"', '"')
    assert '"aria-controls":"background-task-result-task-1"' in flat
    assert '"aria-expanded"' in flat
    assert 'id:"background-task-result-task-1"' in flat
    assert 'data-background-tasks' in dock_markup
    assert 'chat.background_tasks.title' in dock_markup
    assert 'chat.background_tasks.cancel' in card_markup
    assert 'chat.background_tasks.open_result' in card_markup
    assert 'chat.background_tasks.hide_result' in card_markup


def test_continuation_message_marker_is_visible_and_system_input_is_not_history_row() -> None:
    """Ответ continuation получает подпись, а служебный вход остаётся вне ленты."""
    # Arrange
    assistant = MessageRecord(
        conversation_id='c-1',
        message_id='m-assistant',
        run_id='r-followup',
        role='assistant',
        content='Продолжение готово',
        seq=2,
        created_at=_NOW,
        metadata={'origin': 'subagent_followup'},
    )
    system_user = MessageRecord(
        conversation_id='c-1',
        message_id='m-user',
        run_id='r-followup',
        role='user',
        content='Продолжи работу по результатам фоновых задач.',
        seq=1,
        created_at=_NOW,
        metadata={'origin': 'subagent_followup'},
    )
    assert system_user.is_system_origin is True
    row = history_message_row(assistant)
    view = ChatView(messages=[row], locale='ru')
    item = view.timeline[0]

    # Act
    markup = json.dumps(message_bubble(item).render(), ensure_ascii=False, default=str)

    # Assert
    assert item['continuation'] == '1'
    assert 'chat.continuation.label' in markup
    assert 'data-continuation-label' in markup


def test_chat_background_tasks_polling_var_and_reset() -> None:
    """Computed var опрашивает только активные/недоставленные задачи; reset чистит поля."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    active = background_task_row(_view(status=SubagentTaskStatus.ACTIVE, public_status='running'), locale='ru')
    state.background_tasks = [active]

    # Assert
    assert state.has_background_tasks is True
    assert state.background_tasks_polling is True

    terminal = background_task_row(
        _view(status=SubagentTaskStatus.SUCCEEDED, delivered_generation=1),
        locale='ru',
    )
    state.background_tasks = [terminal]
    assert state.background_tasks_polling is False

    state.background_tasks_error = True
    state.background_task_action_id = 'task-1'
    state._background_tasks_key = '1:0:rev'
    state.reset_background_tasks()

    assert state.background_tasks == []
    assert state.background_tasks_error is False
    assert state.background_task_action_id == ''
    assert state._background_tasks_key == ''


async def test_on_load_opens_focused_task_from_notification_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/chat?task=<id>` открывает карточку задачи владельца через запрос по id."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    view = _view(status=SubagentTaskStatus.ACTIVE)
    get_query = _GetQuery({'task-1': view})
    container: Any = SimpleNamespace(
        get_subagent_task_query=get_query,
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=_RuntimeStatus(),
    )

    async def _principal(self: Any) -> str:
        return 'user-a'

    async def _load_options(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _load_conversations(*_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        return []

    router = SimpleNamespace(
        page=SimpleNamespace(path='/chat', params={'task': 'task-1'}),
        url=SimpleNamespace(path='/chat', query_parameters={'task': 'task-1'}),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, 'router', property(lambda self: router))
    monkeypatch.setattr(ChatState, '_load_conversations', _load_conversations)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_models.load_model_options', _load_options)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_agents.load_agent_options', _load_options)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    _events = [event async for event in state.on_load()]

    # Assert
    assert get_query.calls == [{'user_id': 'user-a', 'task_id': 'task-1'}]
    assert state.background_tasks[0]['task_id'] == 'task-1'
    assert state.background_task_focus_id == 'task-1'


async def test_on_load_focused_task_resets_stale_conversation_before_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ссылка `/chat?task=` сбрасывает прежний разговор и отменяет без чужого `parent_conversation_id`."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._conversation_id = 'stale-conv'
    state.active_conversation = 'stale-conv'
    task_view = _view(status=SubagentTaskStatus.ACTIVE)
    cancelled_view = _view(status=SubagentTaskStatus.ACTIVE, cancel_requested=True, public_status='cancelling')
    get_query = _GetQuery({'task-1': task_view})
    cancel = _Cancel(CancelSubagentTaskResult(task=cancelled_view, cancelling=True))
    container: Any = SimpleNamespace(
        get_subagent_task_query=get_query,
        cancel_subagent_task_use_case=cancel,
        list_subagent_tasks_query=_ListQuery((cancelled_view,)),
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=_RuntimeStatus(),
    )

    async def _principal(self: Any) -> str:
        return 'user-a'

    async def _load_options(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _load_conversations(*_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        return []

    router = SimpleNamespace(
        page=SimpleNamespace(path='/chat', params={'task': 'task-1'}),
        url=SimpleNamespace(path='/chat', query_parameters={'task': 'task-1'}),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, 'router', property(lambda self: router))
    monkeypatch.setattr(ChatState, '_load_conversations', _load_conversations)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_models.load_model_options', _load_options)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_agents.load_agent_options', _load_options)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    _ = [event async for event in state.on_load()]
    _ = [event async for event in state.cancel_background_task('task-1')]

    # Assert
    assert state._conversation_id == ''
    assert state.active_conversation == ''
    assert state.background_tasks[0]['status'] == 'cancelling'
    assert cancel.calls[0].parent_conversation_id == ''


async def _async_none(*_args: Any, **_kwargs: Any) -> None:
    return None


class _RuntimeStatus:
    async def execute(self) -> Any:
        return SimpleNamespace(execution_mode='worker', fallback_reason=None)


async def test_chat_events_cancel_and_toggle_result_through_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """События чата вызывают use case/запрос контейнера и снимают busy-флаг."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._conversation_id = 'conv-1'
    state.background_tasks = [background_task_row(_view(status=SubagentTaskStatus.ACTIVE), locale='ru')]
    cancelled_view = _view(status=SubagentTaskStatus.ACTIVE, cancel_requested=True, public_status='cancelling')
    cancel = _Cancel(CancelSubagentTaskResult(task=cancelled_view, cancelling=True))
    get_query = _GetQuery({'task-1': _view(status=SubagentTaskStatus.SUCCEEDED, result='Итог')})
    container: Any = SimpleNamespace(
        cancel_subagent_task_use_case=cancel,
        get_subagent_task_query=get_query,
        list_subagent_tasks_query=_ListQuery((cancelled_view,)),
    )

    async def _principal(self: Any) -> str:
        return 'user-a'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act: отмена.
    _ = [event async for event in state.cancel_background_task('task-1')]
    # Подменяем строку на готовую задачу для раскрытия результата.
    state.background_tasks = [background_task_row(_view(status=SubagentTaskStatus.SUCCEEDED), locale='ru')]
    events = [event async for event in state.toggle_background_task_result('task-1')]

    # Assert
    assert len(cancel.calls) == 1
    assert state.background_task_action_id == ''
    assert get_query.calls == [{'user_id': 'user-a', 'task_id': 'task-1'}]
    assert len(events) == 1
    assert state.background_tasks[0]['result_open'] == '1'
    assert state.background_tasks[0]['result_text'] == 'Итог'
