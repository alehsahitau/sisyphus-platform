"""SmartSteerTriage UI: загрузка карточек, решения владельца и безопасные отказы."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.runs.dto import QueuedRunMessage
from src.application.runs.steer_triage import (
    ResolveSteerProposalAction,
    ResolveSteerProposalResult,
    SteerBranchProposalView,
)
from src.ui_reflex.chat import outbox as chat_outbox, steer_triage as chat_steer_triage
from src.ui_reflex.chat.components import _steer_proposal_card, _steer_proposals_dock
from src.ui_reflex.chat.components_panel import _working_stage
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import resolve

if TYPE_CHECKING:
    import pytest

    from src.application.runs.queue import EnqueueRunMessageCommand

_USER = 'usr_owner'
_OTHER = 'usr_other'
_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _chat() -> ChatState:
    """Свежее состояние чата без инициализации substate'ов."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._run_id = 'run-1'
    state._conversation_id = 'conv-1'
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
    ]
    state._assistant_index = 1
    return state


def _markup(component: Any) -> str:
    """Плоский текст дерева рендера компонента."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return re.sub(r'\\u([0-9a-fA-F]{4})', lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _redirect_path(event: Any) -> str | None:
    """Путь SPA-редиректа `rx.redirect` либо `None` для обычного события."""
    fn = getattr(getattr(event, 'handler', None), 'fn', None)
    if not getattr(fn, '__qualname__', '').endswith('_redirect'):
        return None
    for name, literal in getattr(event, 'args', ()):
        if getattr(name, '_js_expr', '') == 'path':
            value = getattr(literal, '_var_value', None)
            if isinstance(value, str):
                return value
    return None


class _ResolveUseCase:
    """Двойник `ResolveSteerProposalUseCase` с записью команд."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[Any] = []

    async def execute(self, command: Any) -> Any:
        """Записать команду и вернуть результат либо поднять ошибку."""
        self.calls.append(command)
        if self._error is not None:
            raise self._error
        return self._result


class _Query:
    """Двойник запроса карточек предложений."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result if result is not None else ()
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        """Записать аргументы и вернуть результат либо поднять ошибку."""
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


async def test_load_proposals_builds_json_primitives_for_active_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pending-предложения активного запуска дают JSON-примитивы для карточек."""
    # Arrange
    state = _chat()
    view = SteerBranchProposalView(proposal_id='p1', preview='Отдельная тема', created_at=_NOW)
    query = _Query(result=(view,))
    container = SimpleNamespace(list_steer_proposals_query=query)

    # Act
    await chat_steer_triage.load_steer_proposals(state, container, user_id=_USER)

    # Assert
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'conv-1', 'run_id': 'run-1'}]
    assert state.steer_proposals
    assert state.steer_proposals[0]['proposal_id'] == 'p1'
    assert state.steer_proposals[0]['preview'] == 'Отдельная тема'
    assert state.steer_proposals[0]['created_at_iso'] == _NOW.isoformat()
    assert state.steer_proposals[0]['created_label']
    for key, value in state.steer_proposals[0].items():
        assert isinstance(value, str), key


async def test_load_proposals_failure_clears_cards_without_breaking_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой чтения предложений очищает карточки и не роняет чат."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'old', 'preview': 'x', 'created_label': ''}]
    query = _Query(error=InvalidCommandError('нет'))
    container = SimpleNamespace(list_steer_proposals_query=query)

    # Act
    await chat_steer_triage.load_steer_proposals(state, container, user_id=_USER)

    # Assert
    assert state.steer_proposals == []


async def test_load_outbox_without_run_clears_proposals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без активного запуска карточки предложений очищаются без запроса."""
    # Arrange
    state = _chat()
    state._run_id = ''
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'x', 'created_label': ''}]
    query = _Query(result=())
    container = SimpleNamespace(list_run_queue_query=query, list_steer_proposals_query=query)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    await state._load_outbox(_USER)

    # Assert
    assert state.steer_proposals == []
    assert state.outbox == []


async def test_outbox_enqueue_side_branch_adds_card_without_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Триаж side_branch: черновик очищен, карточка добавлена, лента и outbox не тронуты."""
    # Arrange
    state = _chat()
    state.draft = 'Отдельная тема'
    result = SimpleNamespace(
        kind='side_branch_proposed',
        proposal=SteerBranchProposalView(proposal_id='p1', preview='Отдельная тема', created_at=_NOW),
    )

    class _Triage:
        async def execute(self, command: EnqueueRunMessageCommand) -> Any:
            assert command.user_id == _USER
            assert command.run_id == 'run-1'
            assert command.content == 'Отдельная тема'
            return result

    container = SimpleNamespace(triage_run_message_use_case=_Triage())

    # Act
    await chat_outbox.enqueue(state, 'Отдельная тема', _USER, lambda: container)

    # Assert
    assert state.steer_proposals == [chat_steer_triage.proposal_fields(result.proposal)]
    assert state.draft == ''
    assert state.outbox == []
    assert [message['role'] for message in state._messages] == ['user', 'assistant']
    assert state.notice


async def test_outbox_enqueue_queued_keeps_previous_behavior(monkeypatch: pytest.MonkeyPatch) -> None:
    """Триаж queued ведёт себя как прежняя очередь: outbox, лента, черновик."""
    # Arrange
    state = _chat()
    state.draft = 'Уточнение'
    message = QueuedRunMessage(
        message_id='m1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        content='Уточнение',
        created_at=_NOW,
    )
    result = SimpleNamespace(kind='queued', queued=message, proposal=None)

    class _Triage:
        async def execute(self, command: EnqueueRunMessageCommand) -> Any:
            del command
            return result

    container = SimpleNamespace(triage_run_message_use_case=_Triage())

    # Act
    await chat_outbox.enqueue(state, 'Уточнение', _USER, lambda: container)

    # Assert
    assert state.outbox == [{'message_id': 'm1', 'text': 'Уточнение'}]
    assert [item['role'] for item in state._messages] == ['user', 'user', 'assistant']
    assert state._messages[1]['text'] == 'Уточнение'
    assert state.draft == ''
    assert state.steer_proposals == []


async def test_accept_branch_calls_resolve_and_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Открыть ветку» передаёт владельца и действие, убирает карточку и уводит в ветку."""
    # Arrange
    state = _chat()
    state.active_conversation = 'conv-1'
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(
        result=ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.ACCEPT_BRANCH,
            proposal_id='p1',
            conversation_id='new-conv',
            run_id='new-run',
        )
    )
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.accept_steer_branch('p1') if event is not None]

    # Assert
    assert use_case.calls[0].user_id == _USER
    assert use_case.calls[0].proposal_id == 'p1'
    assert use_case.calls[0].action is ResolveSteerProposalAction.ACCEPT_BRANCH
    assert use_case.calls[0].user_role == 'user'
    assert state.steer_proposals == []
    assert state.steer_deciding is False
    assert any(_redirect_path(event) == '/chat/new-conv' for event in events)


async def test_enqueue_proposal_adds_queued_message_and_removes_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Добавить в текущий запуск» ставит сообщение в outbox/ленту и убирает карточку."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    message = QueuedRunMessage(
        message_id='m1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        content='Тема',
        created_at=_NOW,
    )
    use_case = _ResolveUseCase(
        result=ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.ENQUEUE_NOW,
            proposal_id='p1',
            conversation_id='conv-1',
            run_id='run-1',
            queued=message,
        )
    )
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.enqueue_steer_proposal('p1') if event is not None]

    # Assert
    assert events == []
    assert use_case.calls[0].action is ResolveSteerProposalAction.ENQUEUE_NOW
    assert state.steer_proposals == []
    assert state.outbox == [{'message_id': 'm1', 'text': 'Тема'}]
    assert [message_row['text'] for message_row in state._messages] == ['вопрос', 'Тема', 'ответ']


async def test_dismiss_proposal_removes_card_without_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Отклонить» убирает карточку и не добавляет сообщение в очередь."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(
        result=ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.DISMISS,
            proposal_id='p1',
        )
    )
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.dismiss_steer_proposal('p1') if event is not None]

    # Assert
    assert events == []
    assert use_case.calls[0].action is ResolveSteerProposalAction.DISMISS
    assert state.steer_proposals == []
    assert state.outbox == []
    assert state._messages[0]['text'] == 'вопрос'


async def test_foreign_or_missing_proposal_shows_uniform_notice_and_removes_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Чужое или неизвестное предложение даёт единый отказ и убирает карточку."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'foreign', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(error=NotFoundError('Не найдено.'))
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.dismiss_steer_proposal('foreign') if event is not None]

    # Assert
    assert events == []
    assert use_case.calls[0].user_id == _USER
    assert state.steer_proposals == []
    assert state.notice
    assert state.notice_kind == 'info'


async def test_resolved_proposal_removes_card_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Уже обработанное предложение убирает карточку и сообщает без серверного текста."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(
        error=InvalidCommandError('серверный текст', details={'reason': 'steer_proposal_resolved'})
    )
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    _ = [event async for event in state.enqueue_steer_proposal('p1')]

    # Assert
    assert state.steer_proposals == []
    assert 'серверный текст' not in state.notice


async def test_anonymous_resolve_requires_auth_without_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Анонимный клиент не вызывает сценарий решения по предложению."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(result=None)
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.dismiss_steer_proposal('p1')]

    # Assert
    assert events == []
    assert use_case.calls == []
    assert state.steer_proposals
    assert 'вход' in state.notice.lower()


async def test_busy_decision_guard_ignores_repeat_click(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пока решение выполняется, повторный клик не отправляет вторую команду."""
    # Arrange
    state = _chat()
    state.steer_deciding = True
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(result=None)
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.accept_steer_branch('p1')]

    # Assert
    assert events == []
    assert use_case.calls == []


async def test_owner_mismatch_never_passes_other_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Владелец в команде — проверенный principal, а не id из карточки."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(error=NotFoundError('Не найдено.'))
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _OTHER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    _ = [event async for event in state.dismiss_steer_proposal('p1')]

    # Assert
    assert use_case.calls[0].user_id == _OTHER
    assert state.steer_proposals == []


async def test_accept_branch_yields_busy_frame_and_guards_repeat_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый кадр показывает busy до await; повторный клик не шлёт вторую команду."""
    # Arrange
    state = _chat()
    state.active_conversation = 'conv-1'
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'Тема', 'created_label': ''}]
    use_case = _ResolveUseCase(
        result=ResolveSteerProposalResult(
            action=ResolveSteerProposalAction.ACCEPT_BRANCH,
            proposal_id='p1',
            conversation_id='new-conv',
            run_id='new-run',
        )
    )
    container = SimpleNamespace(resolve_steer_proposal_use_case=use_case)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr(chat_steer_triage, 'get_container', lambda: container)

    # Act
    stream = state.accept_steer_branch('p1')
    busy_frame = await anext(stream)

    # Assert: busy-кадр отдан до вызова сценария, карточка ещё видна
    assert busy_frame is None
    assert state.steer_deciding is True
    assert use_case.calls == []
    assert state.steer_proposals

    # Act: повторный клик в busy-фазе и завершение исходного решения
    repeated = [event async for event in state.accept_steer_branch('p1') if event is not None]
    rest = [event async for event in stream if event is not None]

    # Assert
    assert repeated == []
    assert len(use_case.calls) == 1
    assert state.steer_deciding is False
    assert state.steer_proposals == []
    assert any(_redirect_path(event) == '/chat/new-conv' for event in rest)


def test_consequence_text_names_all_actions_and_no_send() -> None:
    """Строка-последствие в обеих локалях говорит, что текст ещё не отправлен."""
    ru = resolve('chat.steer.consequence', 'ru')
    en = resolve('chat.steer.consequence', 'en')

    assert 'не отправлено' in ru
    assert 'Открыть ветку' in ru
    assert 'Добавить в текущий запуск' in ru
    assert 'Отклонить' in ru
    assert 'not been sent' in en
    assert 'Open branch' in en
    assert 'Add to current run' in en
    assert 'Dismiss' in en


def test_card_busy_frame_shows_deciding_and_disables_actions() -> None:
    """В busy-кадре карточка показывает подпись решения и блокирует действия."""

    # Arrange
    class _State:
        locale = 'ru'
        steer_deciding = True

        @staticmethod
        def accept_steer_branch(proposal_id: str) -> Any:
            del proposal_id
            return rx.redirect('/chat')

        @staticmethod
        def enqueue_steer_proposal(proposal_id: str) -> Any:
            del proposal_id
            return rx.redirect('/chat')

        @staticmethod
        def dismiss_steer_proposal(proposal_id: str) -> Any:
            del proposal_id
            return rx.redirect('/chat')

    item = {
        'proposal_id': 'p1',
        'preview': 'Тема',
        'created_label': '',
        'created_at_iso': '',
    }

    # Act
    markup = _markup(_steer_proposal_card(item, state=_State()))

    # Assert
    assert 'chat.steer.deciding' in markup
    assert 'disabled' in markup
    assert 'aria-busy' in markup


def test_card_markup_has_actions_preview_and_accessible_attrs() -> None:
    """Карточка рендерит preview, последствие, дату, три действия и aria/data."""
    # Arrange
    item = {
        'proposal_id': 'p1',
        'preview': 'Очень длинный текст ' * 40,
        'created_label': '20 дек.',
        'created_at_iso': _NOW.isoformat(),
    }

    # Act
    markup = _markup(_steer_proposal_card(item))

    # Assert
    assert '"data-steer-proposal":"p1"' in markup
    assert '"data-steer-action":"accept"' in markup
    assert '"data-steer-action":"enqueue"' in markup
    assert '"data-steer-action":"dismiss"' in markup
    assert 'chat.steer.accept' in markup
    assert 'chat.steer.enqueue' in markup
    assert 'chat.steer.dismiss' in markup
    assert 'chat.steer.card_aria' in markup
    assert 'chat.steer.title' in markup
    assert 'chat.steer.consequence' in markup
    assert 'overflowWrap' in markup or 'anywhere' in markup
    assert 'steer_deciding' in markup
    assert 'Очень длинный текст' in markup
    assert '2026-12-20T12:00:00+00:00' in markup


def test_dock_and_working_stage_gate_on_proposals_flag() -> None:
    """Док карточек не рендерится пустым и включён в рабочий экран под флагом."""
    markup = _markup(_steer_proposals_dock())
    stage = _markup(_working_stage())
    payload = json.dumps(markup + stage, ensure_ascii=False)

    assert 'chat.steer.section' in payload
    assert 'data-steer-proposals' in payload
    assert 'has_steer_proposals' in payload
    assert 'data-steer-proposal' in payload


async def test_reset_view_clears_proposals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сброс разговора очищает карточки и флаг решения."""
    # Arrange
    state = _chat()
    state.steer_proposals = [{'proposal_id': 'p1', 'preview': 'x', 'created_label': ''}]
    state.steer_deciding = True
    monkeypatch.setattr(ChatState, '_stop_watcher', lambda _self: None)

    # Act
    state._reset_view()

    # Assert
    assert state.steer_proposals == []
    assert state.steer_deciding is False
