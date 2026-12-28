# ty: ignore[unknown-argument]
"""W1: Decision Inbox, Support entry, черновики и подписи очереди."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from reflex.istate.data import RouterData

from src.application.approvals.dto import Proposal
from src.application.conversations.dto import ConversationPage, ConversationRecord
from src.application.events import RunStatus
from src.application.runs.dto import ConversationRunState
from src.ui_reflex.chat import drafts as chat_drafts
from src.ui_reflex.chat.components import _submit_slot
from src.ui_reflex.chat.components_activity import _steps_group, _terminal_status_row
from src.ui_reflex.chat.composer import _outbox
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import CATALOGS, resolve
from src.ui_reflex.projection.workspace import proposal_queue_view
from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.today import _continue_block, _pending_row, _today_content
from src.ui_reflex.workspace.runs_state import QUEUE_LIMIT, RunsState
from src.ui_reflex.workspace.sections.history import load_pending

if TYPE_CHECKING:
    import reflex as rx

_USER = 'usr_w1'
_OTHER = 'usr_other'
_NOW = datetime(2026, 12, 26, 10, 30, tzinfo=UTC)
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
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
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _router(path: str) -> RouterData:
    """RouterData как его присылает backend: шаблон в `pathname`, путь в `asPath`."""
    query: dict[str, str] = {}
    if path.startswith('/chat/') and path != '/chat':
        query['conversation_id'] = path.rsplit('/', 1)[-1]
    template = '/chat/[conversation_id]' if query else path
    return RouterData.from_router_data({'pathname': template, 'asPath': path, 'query': query})


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


def _support() -> SupportChatState:
    return SupportChatState(_reflex_internal_init=True, init_substates=False)


def _proposal(
    proposal_id: str,
    *,
    user_id: str = _USER,
    conversation_id: str = 'conv-1',
    kind: str = 'mcp_tool',
    evidence: dict[str, Any] | None = None,
) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id='run-1',
        conversation_id=conversation_id,
        user_id=user_id,
        profile_id=user_id,
        section=kind,
        before_text='Старое.',
        after_text='Новое.',
        rationale='Уточняет формулировку.',
        base_version=2,
        proposal_hash=f'hash-{proposal_id}',
        origin_subagent='researcher' if kind == 'mcp_tool' else '',
        created_at=_NOW,
        updated_at=_NOW,
        evidence={'kind': kind, **(evidence or {})},
    )


def _queue_item(proposal_id: str = 'p1', **overrides: Any) -> dict[str, Any]:
    item = proposal_queue_view(
        _proposal(
            proposal_id,
            kind='mcp_tool',
            evidence={'kind': 'mcp_tool', 'tool': 'github_create_issue'},
        )
    )
    item.update(overrides)
    return item


class _PendingQuery:
    """Очередь предложений с проверкой владельца, как в application-запросе."""

    def __init__(self, proposals: tuple[Proposal, ...]) -> None:
        self._proposals = proposals
        self.calls: list[tuple[str, int]] = []

    async def execute(self, *, user_id: str, limit: int = 100) -> tuple[Proposal, ...]:
        self.calls.append((user_id, limit))
        owned = [item for item in self._proposals if item.user_id == user_id]
        return tuple(owned[:limit])


def _notify(*_: Any) -> None:
    return None


def test_pending_row_shows_kind_object_rationale_time_and_review_link() -> None:
    """Строка очереди называет вид, объект, основание, время и ведёт на проверку."""
    item = _queue_item('p1')

    markup = _markup(_pending_row(item))

    assert '"data-continue":"proposal"' in markup
    assert '"data-proposal":"p1"' in markup
    assert '"data-pending-kind":"mcp_tool"' in markup
    assert '/review/p1' in markup
    assert '/chat/conv-1' in markup
    assert resolve('workspace.decision.kind.mcp_tool', 'ru') in markup
    assert 'github_create_issue' in markup
    assert 'Уточняет формулировку.' in markup
    assert 'today.subagent_badge' in markup
    assert 'today.open_chat' in markup
    assert 'data-pending-conversation' in markup
    # Время показывается общим компонентом с ISO-полем, а не сырой строкой.
    assert '2026-12-26T10:30:00+00:00' in markup
    assert 'titleFormat:"D MMMM YYYY, HH:mm [UTC]"' in markup


@pytest.mark.parametrize(
    ('kind', 'evidence', 'expected_value'),
    [
        ('mcp_tool', {'tool': 'github_create_issue'}, 'github_create_issue'),
        ('support_issue', {'title': 'Broken button'}, 'Broken button'),
    ],
)
def test_pending_row_object_comes_from_kind(
    kind: str,
    evidence: dict[str, Any],
    expected_value: str,
) -> None:
    """Объект строки берётся из данных предложения, а не из одного заголовка."""
    item = proposal_queue_view(_proposal('p-kind', kind=kind, evidence={'kind': kind, **evidence}))

    markup = _markup(_pending_row(item))

    assert resolve(f'workspace.decision.kind.{kind}', 'ru') in markup
    assert expected_value in markup


def test_pending_queue_limit_is_honest_and_counter_matches_owner_queue() -> None:
    """Очередь ограничена окном: при упоре в предел это видно, а не тихо срезано."""
    state = RunsState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    state.pending = [{'proposal_id': f'p{i}'} for i in range(QUEUE_LIMIT - 1)]

    assert state.pending_truncated is False
    assert state.pending_limit_label == ''
    assert state.pending_count == QUEUE_LIMIT - 1

    state.pending = [{'proposal_id': f'p{i}'} for i in range(QUEUE_LIMIT)]

    assert state.pending_count == QUEUE_LIMIT
    assert state.pending_truncated is True
    assert state.pending_limit_label == resolve('today.queue_limit', 'ru', count=QUEUE_LIMIT)
    assert 'today.queue_limit' not in _markup(_continue_block())  # подпись приходит из state-переменной
    assert 'pending_limit_label' in _markup(_continue_block())
    assert 'pending_limit_label' in _markup(_review_content())


async def test_load_pending_maps_owner_proposals_and_excludes_foreign() -> None:
    """Очередь принадлежит владельцу: чужое предложение не попадает в строки и счётчик."""
    query = _PendingQuery(
        (
            _proposal('own', user_id=_USER),
            _proposal('foreign', user_id=_OTHER, conversation_id='conv-other'),
        )
    )
    container = SimpleNamespace(list_pending_proposals_query=query)
    own = RunsState(_reflex_internal_init=True, init_substates=False)
    own.locale = 'ru'
    foreign = RunsState(_reflex_internal_init=True, init_substates=False)
    foreign.locale = 'ru'

    await load_pending(own, cast('Any', container), user_id=_USER, limit=10, notify=_notify)
    await load_pending(foreign, cast('Any', container), user_id=_OTHER, limit=10, notify=_notify)

    assert query.calls == [(_USER, 10), (_OTHER, 10)]
    assert [item['proposal_id'] for item in own.pending] == ['own']
    assert [item['proposal_id'] for item in foreign.pending] == ['foreign']
    assert own.pending[0]['conversation_id'] == 'conv-1'
    assert own.pending[0]['created_at_iso'] == _NOW.isoformat()
    assert own.pending_count == 1
    assert own.review_items == own.pending
    assert all(item['proposal_id'] != 'foreign' for item in own.pending)


def test_today_content_keeps_pending_markers_and_queue_limit_region() -> None:
    """Новые поля строки не ломают прежние `data-*`-маркеры «Сегодня»."""
    markup = _markup(_today_content())

    assert '"data-today":"queue"' in markup
    assert '"data-continue":"proposal"' in markup
    assert 'pending_limit_label' in markup
    assert 'today.queue_limit' not in markup


async def test_report_problem_prefills_support_draft_without_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Сообщить о проблеме» открывает поддержку с безопасным черновиком и не шлёт ход."""
    support = _support()
    support.locale = 'ru'

    async def _none(_: Any) -> None:
        return None

    monkeypatch.setattr(SupportChatState, '_principal', _none)
    support.router = _router('/chat/conv-42')

    event = await support.report_problem('run-42', RunStatus.FAILED.value, 'Провайдер недоступен.')

    assert support.support_widget_open is True
    assert support.selected_agent_id == 'support_assistant'
    assert support.status == 'idle'
    assert support._messages == []
    assert support.timeline == []
    assert support._run_id == ''
    assert support.notice == ''
    draft = support.draft
    assert 'run-42' in draft
    assert resolve('chat.status_failed', 'ru') in draft
    assert 'Провайдер недоступен.' in draft
    assert '/chat/conv-42' in draft
    assert event is not None
    assert 'data-support-widget' in str(event.args)


async def test_report_problem_busy_guard_keeps_support_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Занятый support-запуск не сбрасывается и не получает новый черновик."""
    support = _support()
    support.locale = 'ru'
    support.status = RunStatus.RUNNING.value
    support.draft = 'уже набрано'

    event = await support.report_problem('run-42', RunStatus.FAILED.value, 'Провайдер недоступен.')

    assert event is None
    assert support.support_widget_open is False
    assert support.draft == 'уже набрано'
    assert support.notice == resolve('chat.notice.support_busy', 'ru')
    assert support._messages == []


async def test_report_problem_leaves_main_chat_draft_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Контекстный вход в поддержку не трогает основной чат и его черновик."""
    chat = _chat()
    chat.locale = 'ru'
    chat.draft = 'основной черновик'
    chat._conversation_id = 'conv-main'
    chat.active_conversation = 'conv-main'
    chat._messages = [{'role': 'user', 'text': 'вопрос', 'run_id': 'r1'}]
    support = _support()
    support.locale = 'ru'

    async def _none(_: Any) -> None:
        return None

    monkeypatch.setattr(SupportChatState, '_principal', _none)

    await support.report_problem('run-7', RunStatus.DEGRADED.value, 'Ответ неполный: исчерпан бюджет.')

    assert chat.draft == 'основной черновик'
    assert chat._conversation_id == 'conv-main'
    assert chat.active_conversation == 'conv-main'
    assert chat._messages == [{'role': 'user', 'text': 'вопрос', 'run_id': 'r1'}]
    assert support.draft != chat.draft
    assert 'run-7' in support.draft


def test_failed_terminal_row_offers_report_problem_and_cancelled_does_not() -> None:
    """Действие «Сообщить о проблеме» есть у failed-исхода и отсутствует у cancelled."""
    failed = _markup(
        _terminal_status_row(
            {
                'kind': 'status',
                'status': 'failed',
                'label': 'Выполнение завершилось ошибкой',
                'detail': 'Провайдер недоступен.',
                'run_id': 'run-f',
                'index': '1',
                'receipt_id': '',
            }
        )
    )
    cancelled = _markup(
        _terminal_status_row(
            {
                'kind': 'status',
                'status': 'cancelled',
                'label': 'Запуск отменён',
                'detail': '',
                'run_id': 'run-c',
                'index': '1',
                'receipt_id': '',
            }
        )
    )

    assert '"data-action":"report-problem"' in failed
    assert '"data-run-id":"run-f"' in failed
    assert 'chat.support.report_action' in failed
    assert 'report_problem' in failed
    assert '"data-action":"report-problem"' not in cancelled


def test_degraded_activity_group_offers_report_problem() -> None:
    """Деградация в блоке действий даёт контекстный вход в поддержку."""
    markup = _markup(
        _steps_group(
            {
                'kind': 'steps',
                'run_id': 'run-d',
                'summary': 'Завершено с ограничениями',
                'summary_short': 'С ограничениями',
                'severity': 'warn',
                'hidden_label': '',
                'active': '0',
                'reasoning': '',
            }
        )
    )

    assert '"data-action":"report-problem"' in markup
    assert '"data-run-id":"run-d"' in markup
    assert 'chat.support.report_action' in markup


def test_degraded_banner_offers_report_problem_only_without_activity() -> None:
    """Без блока шагов действие деградации живёт рядом с баннером, а не теряется."""
    from src.ui_reflex.chat.components_panel import _chat_panel  # noqa: PLC0415 - тяжёлый импорт

    markup = _markup(_chat_panel())

    assert 'outcome_run_id' in markup
    assert 'chat.support.report_action' in markup
    assert 'data-action":"report-problem' in markup.replace(' ', '')
    assert 'has_activity' in markup


def _page(conversation_id: str) -> ConversationPage:
    conversation = ConversationRecord(
        conversation_id=conversation_id,
        user_id=_USER,
        thread_id=conversation_id,
        title=f'Чат {conversation_id}',
        created_at=_NOW,
        updated_at=_NOW,
    )
    return ConversationPage(conversation=conversation, messages=())


class _PageQuery:
    def __init__(self, pages: dict[str, ConversationPage]) -> None:
        self._pages = pages

    async def execute(self, *, user_id: str, conversation_id: str) -> ConversationPage:
        del user_id
        return self._pages[conversation_id]


class _EmptyQuery:
    async def execute(self, **_: Any) -> Any:
        return ()


def _conversation_container(pages: dict[str, ConversationPage]) -> Any:
    return SimpleNamespace(
        get_conversation_page_query=_PageQuery(pages),
        get_conversation_run_query=SimpleNamespace(execute=lambda **_: _result(ConversationRunState())),
        get_run_snapshot_query=_EmptyQuery(),
        get_proposals_query=_EmptyQuery(),
        list_message_feedback_query=SimpleNamespace(execute=lambda **_: _result({})),
        list_conversation_shares_query=_EmptyQuery(),
        list_fork_groups_query=_EmptyQuery(),
        list_pending_proposals_query=SimpleNamespace(execute=lambda **_: _result(())),
        list_runs_query=SimpleNamespace(execute=lambda **_: _result(())),
    )


async def _result(value: Any) -> Any:
    return value


async def _open(state: ChatState, conversation_id: str) -> None:
    async for _ in state._open_conversation(conversation_id, force=True):
        pass


async def test_drafts_are_kept_per_conversation_and_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A→B→A: черновик одного разговора не переезжает в другой и возвращается."""
    pages = {'c1': _page('c1'), 'c2': _page('c2')}
    container = _conversation_container(pages)
    state = _chat()
    state.locale = 'ru'

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await _open(state, 'c1')
    state.set_draft('черновик A')
    await _open(state, 'c2')
    assert state.draft == ''
    state.set_draft('черновик B')
    await _open(state, 'c1')
    assert state.draft == 'черновик A'
    await _open(state, 'c2')
    assert state.draft == 'черновик B'


async def test_new_chat_clears_new_slot_but_keeps_other_conversation_draft() -> None:
    """«Новый чат» начинает с чистого поля, а черновик прежнего разговора остаётся."""
    state = _chat()
    state.locale = 'ru'
    state._conversation_id = 'c1'
    state.active_conversation = 'c1'
    state.set_draft('черновик A')
    state._drafts = {**state._drafts, chat_drafts.DRAFT_NEW_KEY: 'старый новый чат'}

    state.new_chat()

    assert state.draft == ''
    assert chat_drafts.DRAFT_NEW_KEY not in state._drafts
    assert state._drafts.get('c1') == 'черновик A'


async def test_send_and_delete_clear_matching_draft() -> None:
    """Отправка и удаление убирают черновик своего разговора, не чужой."""
    state = _chat()
    state.locale = 'ru'
    state._conversation_id = 'c1'
    state._drafts = {'c1': 'A', 'c2': 'B'}
    state.draft = 'A'
    state.forget_conversation('c2')
    assert 'c2' not in state._drafts
    assert state.draft == 'A'

    state.forget_conversation('c1')
    assert 'c1' not in state._drafts
    assert state.draft == ''


async def test_send_clears_current_draft_and_keeps_other_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отправка очищает черновик своего разговора, не задевая черновики соседних."""
    state = _chat()
    state.locale = 'ru'
    state._conversation_id = 'c1'
    state.active_conversation = 'c1'
    state.set_draft('текст хода')
    state._drafts = {**state._drafts, 'c2': 'чужой черновик'}
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _result(None),
        get_runtime_status_query=SimpleNamespace(execute=lambda: _result(SimpleNamespace(execution_mode='worker'))),
        accept_turn_use_case=SimpleNamespace(execute=lambda *_a, **_k: _result(SimpleNamespace(run_id='r2'))),
        list_conversations_query=SimpleNamespace(execute=lambda **_: _result(())),
    )

    async def _principal(_: Any) -> str:
        return _USER

    async def _load_conversations(*_: Any, **__: Any) -> list[dict[str, str]]:
        return []

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_load_conversations', _load_conversations)

    events = [event async for event in state.send({'prompt': 'текст хода'})]

    assert events
    assert state.draft == ''
    assert 'c1' not in state._drafts
    assert state._drafts.get('c2') == 'чужой черновик'


async def test_draft_map_is_cleared_on_auth_change() -> None:
    """Черновики прошлого пользователя не переживают смену principal."""
    state = _chat()
    state._drafts = {'c1': 'чужой черновик', chat_drafts.DRAFT_NEW_KEY: 'ещё'}
    state.draft = 'чужой черновик'

    state._reset_after_auth()

    assert state._drafts == {}
    assert state.draft == ''


def test_queue_stop_labels_and_hints_match_contract() -> None:
    """Подписи и подсказки очереди/steer/stop совпадают с фактическим контрактом."""
    assert CATALOGS['ru']['chat.queue'] == 'В очередь'
    assert CATALOGS['ru']['chat.send'] == 'Отправить'
    assert CATALOGS['ru']['chat.stop'] == 'Остановить'
    assert CATALOGS['ru']['chat.outbox.send_now'] == 'Отправить сейчас'
    assert CATALOGS['en']['chat.queue'] == 'Queue'
    assert CATALOGS['en']['chat.outbox.send_now'] == 'Send now'
    for key in ('chat.queue_hint', 'chat.stop_hint', 'chat.outbox.send_now_hint'):
        assert key in CATALOGS['ru']
        assert key in CATALOGS['en']

    submit = _markup(_submit_slot())
    outbox = _markup(_outbox())

    assert '"data-action":"send"' in submit
    assert '"data-action":"cancel-run"' in submit
    assert '"data-action":"queue"' not in submit
    assert 'chat.queue' in submit
    assert 'chat.queue_hint' in submit
    assert 'chat.stop' in submit
    assert 'chat.stop_hint' in submit
    assert 'chat.outbox.send_now' in outbox
    assert 'chat.outbox.send_now_hint' in outbox
    assert outbox.count('"data-action":"send-now"') == 1


def test_stop_is_hidden_on_awaiting_decision_and_steer_only_when_running() -> None:
    """Stop скрыт на паузе HITL, а «Отправить сейчас» доступно только в running."""
    state = _chat()
    state.status = RunStatus.AWAITING_DECISION.value
    state._run_id = 'r1'
    state.draft = 'после решения'

    assert state.shows_stop_control is False
    assert state.can_steer is False
    assert state.can_queue is True
    assert state.can_submit_draft is True

    state.status = RunStatus.RUNNING.value
    state.draft = ''

    assert state.shows_stop_control is True
    assert state.can_steer is True


def test_live_view_is_kept_only_for_running_flow_not_paused_prompt() -> None:
    """Пауза HITL не считается живым потоком: возврат из `/review` перечитает журнал."""
    state = _chat()
    state.active_conversation = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.AWAITING_DECISION.value

    assert state._keeps_live_view('c1') is False

    state.status = RunStatus.RUNNING.value
    assert state._keeps_live_view('c1') is True
    state.status = RunStatus.ACCEPTED.value
    assert state._keeps_live_view('c1') is True
    assert state._keeps_live_view('c2') is False


async def test_on_load_reloads_paused_conversation_after_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """on_load на паузе после `/review` идёт в `_open_conversation`, а не в live-ветку."""
    state = _chat()
    state.locale = 'ru'
    state.active_conversation = 'c1'
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.AWAITING_DECISION.value
    calls: list[tuple[str, bool]] = []

    async def _principal(_: Any) -> str:
        return _USER

    async def _load_model(*_: Any, **__: Any) -> None:
        return None

    async def _load_agents(*_: Any, **__: Any) -> None:
        return None

    async def _load_conversations(*_: Any, **__: Any) -> list[dict[str, str]]:
        return []

    async def _open_conv(self: Any, conversation_id: str, *, force: bool) -> Any:
        del self
        calls.append((conversation_id, force))
        return
        yield None  # pragma: no cover - делает функцию async-генератором

    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _result(None),
        get_runtime_status_query=SimpleNamespace(execute=lambda: _result(SimpleNamespace(execution_mode='worker'))),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_models.load_model_options', _load_model)
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_agents.load_agent_options', _load_agents)
    monkeypatch.setattr(ChatState, '_load_conversations', _load_conversations)
    monkeypatch.setattr(ChatState, '_open_conversation', _open_conv)
    state.router = _router('/chat/c1')

    events = [event async for event in state.on_load()]

    assert calls == [('c1', True)]
    assert events == []
