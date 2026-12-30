# ty: ignore[unknown-argument]
"""Честный тон ошибок HITL/resume и подписи, скрывающие текст без title.

Дефект J2: ветки отказа писали только `notice`, поэтому плашка наследует тон
прошлого успеха; фиксированный `live='polite'` делал `role='status'` даже у
ошибки. Здесь фиксируется и присвоение тона состоянием, и роль, которую отдаёт
рендер.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.application.errors import ForbiddenError
from src.ui_reflex.chat import feedback as chat_feedback, hitl as chat_hitl
from src.ui_reflex.chat.components import _activity_row, _approval_card, _panel_header, _panel_notice
from src.ui_reflex.chat.composer import _mode_menu
from src.ui_reflex.chat.follow import _ChatFollowPort
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import CATALOGS

if TYPE_CHECKING:
    import pytest

_USER = 'usr_tone'


def _props(component: Any) -> str:
    """Все props дерева рендера в виде строк вида `role:"alert"`.

    `true_value`/`false_value` условного контейнера тоже обходятся: ветки
    `rx.cond` живут в них, и без этого роль ошибки не видна.
    """
    node = component.render()
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            chunks.extend(str(prop) for prop in value.get('props', []) or [])
            for key, nested in value.items():
                if key != 'props':
                    walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)

    walk(node)
    return '\n'.join(chunks)


def _rendered(component: Any) -> str:
    """Полное дерево рендера строкой: props и содержимое узлов вместе."""
    return str(component.render())


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


async def _app_error(**_: Any) -> Any:
    raise ForbiddenError('нет доступа')


async def _generic_error(**_: Any) -> Any:
    raise RuntimeError('db down')


async def test_apply_decision_failure_sets_error_tone_after_success() -> None:
    """Отказ решения не наследует зелёный тон прошлой успешной плашки."""
    # Arrange
    state = _chat()
    state._notify('Правка применена', 'success')
    container = SimpleNamespace(resolve_approval_use_case=SimpleNamespace(execute=_app_error))

    # Act
    result = await chat_hitl.apply_decision(
        state,
        container,
        user_id=_USER,
        proposal_id='p1',
        decision='approve',
    )

    # Assert
    assert result is None
    assert state.notice_kind == 'error'
    assert state.notice


async def test_apply_decision_unexpected_failure_sets_error_tone() -> None:
    """Широкий перехват на границе тоже пишет тон: иначе отказ выглядит успехом."""
    # Arrange
    state = _chat()
    state._notify('Готово', 'success')
    container = SimpleNamespace(resolve_approval_use_case=SimpleNamespace(execute=_generic_error))

    # Act
    result = await chat_hitl.apply_decision(
        state,
        container,
        user_id=_USER,
        proposal_id='p1',
        decision='approve',
        locale='en',
    )

    # Assert
    assert result is None
    assert state.notice_kind == 'error'
    assert state.notice == CATALOGS['en']['workspace.approvals.error_decision']


async def test_resume_failure_sets_error_tone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой продолжения запуска объявляется ошибкой, а не подтверждением."""
    # Arrange
    state = _chat()
    state._notify('Решение сохранено', 'success')
    proposal = cast('Any', SimpleNamespace(run_id='r1', conversation_id='c1'))

    async def _fail(*_: Any, **__: Any) -> None:
        raise ForbiddenError('resume запрещён')

    monkeypatch.setattr(chat_hitl, 'resume_run', _fail)

    # Act
    resumed = await chat_hitl.resume_after_decision(
        state,
        SimpleNamespace(),
        user_id=_USER,
        proposal=proposal,
        decisions=({'proposal_id': 'p1', 'decision': 'approve'},),
        reply='Ответ',
    )

    # Assert
    assert resumed is False
    assert state.notice_kind == 'error'


async def test_rate_message_failure_sets_error_tone_after_success() -> None:
    """Сбой сохранения оценки объявляется ошибкой, а не наследует зелёный тон."""
    # Arrange
    state = _chat()
    state._notify('Правка применена', 'success')
    state._messages = [{'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]
    container = SimpleNamespace(rate_assistant_message_use_case=SimpleNamespace(execute=_app_error))

    # Act
    await chat_feedback.rate_message(
        state,
        container,
        user_id=_USER,
        conversation_id='c1',
        run_id='r1',
        rating='1',
    )

    # Assert
    assert state.notice_kind == 'error'
    assert state.notice


async def test_rate_message_unexpected_failure_sets_error_tone() -> None:
    """Широкий перехват на границе тоже пишет тон отказа."""
    # Arrange
    state = _chat()
    state._notify('Готово', 'success')
    state._messages = [{'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]
    container = SimpleNamespace(rate_assistant_message_use_case=SimpleNamespace(execute=_generic_error))

    # Act
    await chat_feedback.rate_message(
        state,
        container,
        user_id=_USER,
        conversation_id='c1',
        run_id='r1',
        rating='1',
    )

    # Assert
    assert state.notice_kind == 'error'


async def test_follow_port_notice_writes_tone_with_text() -> None:
    """Сообщение наблюдения не оставляет прежний тон: он пишется вместе с текстом."""
    # Arrange
    state = _chat()
    state._notify('Правка применена', 'success')
    port = _ChatFollowPort(
        state,
        container=SimpleNamespace(),
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )

    # Act
    await port.notice('Наблюдение остановлено')
    info_kind = state.notice_kind
    await port.notice('Сессия завершена', 'error')

    # Assert
    assert info_kind == 'info'
    assert state.notice_kind == 'error'


def test_panel_notice_uses_tone_for_role() -> None:
    """Панель не форсирует вежливость: ошибка получает `role='alert'`."""
    # Act
    rendered = _props(_panel_notice())

    # Assert: обе ветки кондишена на месте, роль выводится из тона.
    assert 'role:"alert"' in rendered
    assert 'role:"status"' in rendered
    assert '"aria-live":"assertive"' in rendered
    assert '"aria-live":"polite"' in rendered


def test_approval_card_explains_deciding_and_marks_busy() -> None:
    """Пока решение пишется, карточка несёт `aria-busy` и подпись причины паузы."""
    # Arrange
    item = {
        'proposal_id': 'p1',
        'kind': 'mcp_tool',
        'kind_label': 'внешний инструмент',
        'section': 'mcp_tool',
        'before_text': '',
        'after_text': '{"query": "x"}',
        'rationale': 'r',
        'base_version': '1',
        'tool': 'mcp__demo__lookup',
        'issue_title': '',
        'issue_repo': '',
        'issue_labels': '',
        'origin_subagent': '',
    }

    # Act
    rendered = _rendered(_approval_card(item, state=ChatState))

    # Assert
    assert 'aria-busy' in rendered
    assert 'chat.approval.deciding' in rendered


def test_panel_header_titles_cover_truncated_texts() -> None:
    """Обрезанные тема и предупреждение о модели раскрываются в `title`."""
    # Act
    rendered = _rendered(_panel_header())

    # Assert: заголовок разговора и `model_notice` несут полный текст в title.
    assert rendered.count('title:') >= 2


def test_activity_row_exposes_full_failure_reason() -> None:
    """Причина отказа видна целиком без раскрытия и без служебных полей."""
    # Arrange
    reason = 'source unavailable XYZ without truncation'
    item = {
        'row_id': 'call-1',
        'run_id': 'run-1',
        'label': 'search_memory',
        'kind': 'memory',
        'status': 'error',
        'status_label': 'ошибка',
        'detail': reason,
        'duration': '1.2 с',
        'attempts': '2',
        'attempts_label': 'попыток: 2',
        'scope': 'root',
        'affects': '',
        'args_preview': '{"snapshot_id":"s1"}',
        'result_preview': '',
        'args_truncated': '0',
        'result_truncated': '0',
        'preview_kind': 'none',
        'preview_quote': '',
        'preview_line': '',
        'has_details': '0',
        'show_affects': '0',
        'is_subagent': '0',
    }

    # Act
    rendered = _rendered(_activity_row(item))

    # Assert: причина показана один раз и целиком, служебные поля скрыты.
    assert rendered.count(reason) == 1
    assert 'truncate' not in rendered
    assert '{"snapshot_id":"s1"}' not in rendered
    assert '1.2 с' not in rendered
    assert 'попыток: 2' not in rendered


def test_mode_menu_is_neutral_and_shows_live_values() -> None:
    """Пилюля «Параметры» нейтральна и показывает выбор; в compact — без подписи."""
    # Act
    labelled = _rendered(_mode_menu(show_label=True, state=ChatState))
    compact = _rendered(_mode_menu(show_label=False, state=ChatState))

    # Assert: компактная подпись модели — в триггере, полный label — в `title`.
    assert 'color:"gray"' in labelled
    assert 'selected_model_compact_label_rx_state_+' in labelled
    assert 'selected_model_compact_label_rx_state_+' not in compact
    assert 'selected_model_label_rx_state_' in labelled
    assert 'chat.hotkeys' in labelled


async def test_full_batch_decision_clears_top_notice_for_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Полный batch не дублирует квитанцию верхним баннером и не красит отказ в успех."""
    # Arrange
    state = _chat()
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    state.active_conversation = 'c1'
    state.approvals = [{'proposal_id': 'p1'}]
    result = SimpleNamespace(
        status_message='chat.approval.receipt_tool_rejected',
        resume_decisions=({'type': 'reject'},),
        proposal=SimpleNamespace(run_id='r1', conversation_id='c1'),
    )

    async def _apply(*_: Any, **__: Any) -> Any:
        return result

    async def _resume(*_: Any, **__: Any) -> bool:
        return True

    async def _principal(_self: Any) -> str:
        return _USER

    monkeypatch.setattr('src.ui_reflex.chat.hitl.apply_decision', _apply)
    monkeypatch.setattr('src.ui_reflex.chat.hitl.resume_after_decision', _resume)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_post_turn_redirect', lambda self, conversation_id: None)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', SimpleNamespace)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', SimpleNamespace)

    # Act
    async for _ in state.decide('p1', 'reject'):
        pass

    # Assert
    assert state.approvals == []
    assert state.notice == ''
    assert state.notice_kind == 'info'
