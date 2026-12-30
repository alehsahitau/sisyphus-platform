"""UI карточек ForkAdvisor / SpeculativeFork: проекция, рендер, действия и опрос.

Backend остаётся владельцем прав и переходов: UI показывает безопасные строки,
не запускает run сам, не выбирает ветку автоматически и шлёт решения только по
явному действию владельца.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import reflex as rx
from reflex.istate.data import RouterData
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.conversations.dto import ConversationPage, ConversationRecord
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.dto import ConversationRunState
from src.application.speculative_fork.dto import (
    AdoptSpeculativeBranchCommand,
    ForkGroupBranchView,
    ForkGroupView,
    ResolveForkProposalCommand,
)
from src.domain.speculative_fork import (
    BranchStrategy,
    ForkAdvice,
    ForkGroupKind,
    ForkGroupStatus,
)
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.chat import follow as chat_follow, fork_groups as chat_fork_groups, watch_state as chat_watch_state
from src.ui_reflex.chat.components import (
    _approvals_dock,
    _fork_group_card,
    _fork_groups_dock,
    _fork_groups_poll_trigger,
    _steer_proposals_dock,
    background_tasks_dock,
)
from src.ui_reflex.chat.components_fork_groups import _fork_groups_waiting_row
from src.ui_reflex.chat.components_panel import _composer_docks, _working_stage
from src.ui_reflex.chat.components_support import support_widget
from src.ui_reflex.chat.conversation import FOLLOW_POLICY
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import CATALOGS, plural, resolve
from src.ui_reflex.workspace.navigation import conversation_route

if TYPE_CHECKING:
    import pytest

_USER = 'usr_owner'
_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоский текст дерева рендера компонента."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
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


def _redirect_args(event: Any) -> tuple[str | None, bool | None]:
    """Путь и `replace` SPA-редиректа; `(None, None)` для обычного события."""
    fn = getattr(getattr(event, 'handler', None), 'fn', None)
    if not getattr(fn, '__qualname__', '').endswith('_redirect'):
        return None, None
    path: str | None = None
    replace: bool | None = None
    for name, literal in getattr(event, 'args', ()):
        key = str(getattr(name, '_js_expr', ''))
        value = getattr(literal, '_var_value', None)
        if key == 'path' and isinstance(value, str):
            path = value
        elif key == 'replace' and isinstance(value, bool):
            replace = value
    return path, replace


def _router(path: str, params: dict[str, str] | None = None) -> RouterData:
    return RouterData.from_router_data({'pathname': path, 'asPath': path, 'query': dict(params or {})})


def _branch(
    index: int = 0,
    *,
    adopted: bool = False,
    excerpt: str | None = None,
    run_status: str | None = 'completed',
) -> ForkGroupBranchView:
    return ForkGroupBranchView(
        branch_id=f'b{index}',
        branch_index=index,
        strategy=BranchStrategy.DIRECT if index == 0 else BranchStrategy.ALTERNATIVE,
        conversation_id=f'conv-b{index}',
        run_status=run_status,
        excerpt=f'Ответ ветки {index}' if excerpt is None else excerpt,
        adopted=adopted,
    )


def _group(
    group_id: str = 'g1',
    *,
    kind: ForkGroupKind = ForkGroupKind.PROPOSAL,
    status: ForkGroupStatus = ForkGroupStatus.PROPOSED,
    branches: tuple[ForkGroupBranchView, ...] = (),
    winner_branch_id: str | None = None,
    source_excerpt: str = 'Выдержка исходного ответа',
) -> ForkGroupView:
    return ForkGroupView(
        group_id=group_id,
        kind=kind,
        status=status,
        suggestion=(ForkAdvice.PROPOSE_FORK if kind is ForkGroupKind.PROPOSAL else ForkAdvice.SPECULATIVE_AUTO_FORK),
        source_conversation_id='c1',
        source_run_id='r1',
        source_title='Исходный разговор',
        source_excerpt=source_excerpt,
        winner_branch_id=winner_branch_id,
        winner_conversation_id=f'conv-{winner_branch_id}' if winner_branch_id else None,
        adjudication_reason='judge_reason_secret',
        error_code='error_code_secret',
        created_at=_NOW,
        branches=branches,
    )


def _row(view: ForkGroupView, *, locale: str = 'ru') -> dict[str, Any]:
    row = chat_fork_groups.fork_group_row(view, locale=locale)
    assert row is not None
    return row


def _chat() -> ChatState:
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._conversation_id = 'c1'
    state.active_conversation = 'c1'
    return state


def _assert_json_primitives(value: Any, path: str = 'root') -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert isinstance(key, str), f'{path}: ключ не строка'
            _assert_json_primitives(item, f'{path}.{key}')
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _assert_json_primitives(item, f'{path}[{index}]')
        return
    assert isinstance(value, (str, int, float, bool)) or value is None, f'{path}: {type(value).__name__}'


class _Query:
    """Двойник запроса групп ветвления."""

    def __init__(self, result: Any = (), error: Exception | None = None, *, enabled: bool = True) -> None:
        self._result = result
        self._error = error
        self.enabled = enabled
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


class _UseCase:
    """Двойник use case с записью команд."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[Any] = []

    async def execute(self, command: Any) -> Any:
        self.calls.append(command)
        if self._error is not None:
            raise self._error
        return self._result


async def _principal(_: Any) -> str:
    return _USER


# --- Проекция и загрузка -------------------------------------------------


def test_fork_group_projection_filters_hidden_and_limits_latest_visible() -> None:
    """Скрытые предложения не показываются; порядок backend сохранён, видимых не больше трёх."""
    # Arrange
    views = [
        _group('g1', status=ForkGroupStatus.PROPOSED),
        _group('g2', status=ForkGroupStatus.DISMISSED),
        _group('g3', status=ForkGroupStatus.ACCEPTED),
        _group(
            'g4',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.DECIDED,
            branches=(_branch(0),),
            winner_branch_id='b0',
        ),
        _group('g5', kind=ForkGroupKind.SPECULATIVE, status=ForkGroupStatus.TIED, branches=(_branch(0), _branch(1))),
        _group('g6', kind=ForkGroupKind.SPECULATIVE, status=ForkGroupStatus.FAILED),
    ]

    # Act
    rows = chat_fork_groups.fork_group_rows(views, locale='ru')

    # Assert
    assert [row['group_id'] for row in rows] == ['g1', 'g4', 'g5']
    assert chat_fork_groups.fork_group_rows(views, locale='ru')[0]['group_id'] == 'g1'


async def test_load_fork_groups_builds_json_primitives_for_owner() -> None:
    """Загрузка передаёт владельца/разговор и строит только JSON-примитивы для UI."""
    # Arrange
    state = _chat()
    spec = _group(
        'g-spec',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.DECIDED,
        branches=(_branch(0, adopted=True), _branch(1)),
        winner_branch_id='b0',
        source_excerpt='Исходная выдержка',
    )
    query = _Query(result=(spec,))
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.load_fork_groups(state, container, _USER)

    # Assert
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'c1'}]
    assert state.fork_groups_loaded is True
    assert state.has_fork_groups is True
    assert state.has_active_fork_groups is False
    assert len(state.fork_groups) == 1
    row = state.fork_groups[0]
    _assert_json_primitives(row)
    assert json.loads(json.dumps(row, ensure_ascii=False)) == row
    assert row['status'] == 'decided'
    assert row['kind'] == 'speculative'
    assert row['title'] == resolve('chat.fork_group.decided_title', 'ru')
    assert row['status_label'] == resolve('chat.fork_group.status_decided', 'ru')
    assert row['status_tone'] == 'success'
    assert row['created_at_iso'] == _NOW.isoformat()
    assert row['created_label']
    assert row['winner_branch_id'] == 'b0'
    assert row['winner_conversation_id'] == 'conv-b0'
    assert row['winner_excerpt'] == 'Ответ ветки 0'
    assert row['winner_adopted'] == '1'
    assert row['has_branches'] == '1'
    assert row['branches_label'] == plural(2, 'chat.fork_group.branches', 'ru')
    branches = row['branches']
    assert isinstance(branches, list)
    assert [branch['branch_id'] for branch in branches] == ['b0', 'b1']
    assert branches[0]['branch_index'] == '0'
    assert branches[0]['strategy'] == 'direct'
    assert branches[0]['strategy_label'] == resolve('chat.fork_group.branch_strategy_direct', 'ru')
    assert branches[0]['run_status_label'] == resolve('chat.status_completed', 'ru')
    assert branches[0]['adopted'] == '1'
    assert branches[1]['adopted'] == '0'
    assert row['branches_label'].startswith('2 ')


def test_fork_group_projection_localizes_en_without_winner_source_fallback() -> None:
    """EN-подписи приходят из каталога; пустая выдержка победителя не подменяется исходной."""
    # Arrange
    view = _group(
        'g-decided',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.DECIDED,
        branches=(_branch(0, excerpt=''), _branch(1)),
        winner_branch_id='b0',
        source_excerpt='Исходная выдержка',
    )

    # Act
    row = _row(view, locale='en')

    # Assert
    assert row['title'] == resolve('chat.fork_group.decided_title', 'en')
    assert row['status_label'] == resolve('chat.fork_group.status_decided', 'en')
    assert row['winner_excerpt'] == ''
    assert row['source_excerpt'] == 'Исходная выдержка'
    assert row['branches_label'] == '2 branches'
    assert CATALOGS['en']['chat.fork_group.accept'] == CATALOGS['en']['chat.fork.action']


def test_fork_group_plural_forms_cover_ru_and_en() -> None:
    """Число веток склоняется по правилам каталога в обеих локалях."""
    assert plural(1, 'chat.fork_group.branches', 'ru') == '1 ветка'
    assert plural(2, 'chat.fork_group.branches', 'ru') == '2 ветки'
    assert plural(5, 'chat.fork_group.branches', 'ru') == '5 веток'
    assert plural(1, 'chat.fork_group.branches', 'en') == '1 branch'
    assert plural(2, 'chat.fork_group.branches', 'en') == '2 branches'
    for locale in ('ru', 'en'):
        for suffix in ('one', 'few', 'many'):
            assert f'chat.fork_group.branches.{suffix}' in CATALOGS[locale]


async def test_load_fork_groups_error_clears_cards_without_false_notice_or_content() -> None:
    """Сбой чтения — WARNING без контента, карточки очищены, чат и notice не тронуты."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state.fork_groups = [_row(_group())]
    state.fork_groups_busy_id = 'g1'
    state.notice = ''
    state._messages = [{'role': 'user', 'text': 'вопрос', 'run_id': 'r1', 'rating': '0'}]
    query = _Query(error=RuntimeError('секретный текст ответа'))
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.load_fork_groups(state, container, _USER)

    # Assert
    assert state.fork_groups == []
    assert state.fork_groups_loaded is False
    assert state.notice == ''
    assert state._messages
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: чтение групп ветвления сорвалось']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['error_type'] == 'RuntimeError'
    assert records[0]['conversation_id'] == 'c1'
    assert 'секретный текст' not in buf.getvalue()


async def test_load_fork_groups_application_error_logs_code_and_clears_cards() -> None:
    """Прикладной отказ чтения логирует код и очищает карточки без серверного текста."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state.fork_groups = [_row(_group())]
    query = _Query(error=InvalidCommandError('секретный текст'))
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.load_fork_groups(state, container, _USER)

    # Assert
    assert state.fork_groups == []
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: группы ветвления не прочитаны']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'invalid_command'
    assert 'секретный текст' not in buf.getvalue()


async def test_load_fork_groups_clears_without_query_when_anonymous_or_no_conversation() -> None:
    """Без principal/разговора запрос не уходит, карточки и busy очищаются."""
    # Arrange
    state = _chat()
    state.fork_groups = [_row(_group())]
    state.fork_groups_busy_id = 'g1'
    query = _Query(result=(_group(),))
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.load_fork_groups(state, container, '')
    # Assert
    assert query.calls == []
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.fork_groups_loaded is False

    # Arrange/Act: нет разговора
    state._conversation_id = ''
    await chat_fork_groups.load_fork_groups(state, container, _USER)
    assert query.calls == []
    assert state.fork_groups == []


async def test_support_widget_does_not_load_or_show_fork_groups() -> None:
    """Виджет поддержки не грузит и не показывает карточки ветвления."""
    # Arrange
    state = SupportChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    state._conversation_id = 'support-conv'
    state.fork_groups = [_row(_group())]
    query = _Query(result=(_group(),))
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.load_fork_groups(state, container, _USER)
    markup = _markup(support_widget())

    # Assert
    assert SupportChatState.supports_fork() is False
    assert query.calls == []
    assert state.fork_groups == []
    assert 'data-fork-groups' not in markup
    assert '"data-visible-poll":"fork-groups"' not in markup


def test_share_view_has_no_fork_groups_surface() -> None:
    """Read-only просмотр по ссылке не содержит полей и разметки ветвления."""
    # Assert
    assert 'fork_groups' not in SharedChatState.__annotations__
    assert not hasattr(SharedChatState, 'fork_groups')
    markup = _markup(shared_page())
    assert 'data-fork-groups' not in markup
    assert '"data-visible-poll":"fork-groups"' not in markup


async def test_reset_view_and_principal_change_clear_groups_and_busy() -> None:
    """Сброс разговора и смена principal очищают карточки, busy, ожидание и метку загрузки."""
    # Arrange
    state = _chat()
    state.fork_groups = [_row(_group())]
    state.fork_groups_busy_id = 'g1'
    state.fork_groups_busy_branch_id = 'b0'
    state.fork_groups_loaded = True
    state.fork_groups_watching = True
    state.fork_groups_watch_attempts = 3

    # Act
    state._reset_view()

    # Assert
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.fork_groups_busy_branch_id == ''
    assert state.fork_groups_loaded is False
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0

    # Arrange/Act: смена/утрата principal идёт через тот же сброс.
    state.fork_groups = [_row(_group())]
    state.fork_groups_busy_id = 'g1'
    state.fork_groups_watching = True
    state.fork_groups_watch_attempts = 2
    state._reset_after_auth()
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.fork_groups_loaded is False
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0

    # Arrange/Act: новый запуск останавливает только ожидание, не трогая карточки.
    state.fork_groups = [_row(_group())]
    state.fork_groups_watching = True
    state.fork_groups_watch_attempts = 4
    chat_fork_groups.stop_fork_groups_watch(state)
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0
    assert state.fork_groups


async def test_open_conversation_loads_fork_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие/восстановление разговора подгружает карточки ветвления."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    record = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Разговор',
        created_at=_NOW,
        updated_at=_NOW,
    )
    page = ConversationPage(conversation=record, messages=())
    query = _Query(result=(_group(),))
    container = SimpleNamespace(
        get_conversation_page_query=_Query(result=page),
        get_conversation_run_query=_Query(result=ConversationRunState()),
        list_fork_groups_query=query,
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)

    # Act
    _ = [event async for event in state._open_conversation('c1', force=True)]

    # Assert
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'c1'}]
    assert [item['group_id'] for item in state.fork_groups] == ['g1']


# --- Рендер состояний -----------------------------------------------------


def test_proposal_card_shows_explicit_actions_and_busy_frame() -> None:
    """Предложение ветвления: выдержка, дата, две кнопки, aria и перенос длинных строк."""
    # Arrange
    row = _row(_group(source_excerpt='Очень длинная выдержка ' * 30))

    class _Busy:
        locale = 'ru'
        fork_groups_busy_id = 'g1'
        fork_groups_busy_branch_id = ''

        @staticmethod
        def accept_fork_proposal(group_id: str) -> Any:
            del group_id
            return rx.redirect('/chat')

        @staticmethod
        def dismiss_fork_proposal(group_id: str) -> Any:
            del group_id
            return rx.redirect('/chat')

    # Act
    idle_markup = _markup(_fork_group_card(row))
    busy_markup = _markup(_fork_group_card(row, state=_Busy()))

    # Assert
    assert '"data-fork-group":"g1"' in idle_markup
    assert '"data-fork-kind":"proposal"' in idle_markup
    assert '"data-fork-status":"proposed"' in idle_markup
    assert '"data-fork-action":"accept"' in idle_markup
    assert '"data-fork-action":"dismiss"' in idle_markup
    assert 'chat.fork_group.accept' in idle_markup
    assert 'chat.fork_group.dismiss' in idle_markup
    assert resolve('chat.fork_group.proposal_title', 'ru') in idle_markup
    assert resolve('chat.fork_group.proposal_hint', 'ru') in idle_markup
    assert 'Очень длинная выдержка' in idle_markup
    assert _NOW.isoformat() in idle_markup
    assert 'overflowWrap' in idle_markup
    assert 'role:"group"' in idle_markup or '"role":"group"' in idle_markup
    assert 'chat.fork_group.card_aria' in idle_markup
    assert 'chat.fork_group.source_label' in idle_markup
    assert 'disabled' in busy_markup
    assert 'aria-busy' in busy_markup or 'ariaBusy' in busy_markup


def test_running_and_adjudicating_cards_have_no_actions_and_aria_busy() -> None:
    """Фоновые карточки показывают статусы веток, но не обещают готовность и не дают кнопок."""
    # Arrange
    running = _row(
        _group(
            'g-run',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.RUNNING,
            branches=(_branch(0, run_status='running', excerpt=''), _branch(1, run_status='running', excerpt='')),
        )
    )
    adjudicating = _row(
        _group(
            'g-adj',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.ADJUDICATING,
            branches=(_branch(0), _branch(1)),
        )
    )

    # Act
    running_markup = _markup(_fork_group_card(running))
    adjudicating_markup = _markup(_fork_group_card(adjudicating))

    # Assert
    assert resolve('chat.fork_group.running_title', 'ru') in running_markup
    assert resolve('chat.fork_group.running_hint', 'ru') in running_markup
    assert '"data-fork-status":"running"' in running_markup
    assert 'data-fork-action' not in running_markup
    assert 'chat.fork_group.accept' not in running_markup
    assert 'chat.fork_group.open_branch' not in running_markup
    assert 'aria-busy' in running_markup or 'ariaBusy' in running_markup
    assert resolve('chat.status_running', 'ru') in running_markup
    assert '2 ветки' in running_markup

    assert resolve('chat.fork_group.adjudicating_title', 'ru') in adjudicating_markup
    assert resolve('chat.fork_group.adjudicating_hint', 'ru') in adjudicating_markup
    assert '"data-fork-status":"adjudicating"' in adjudicating_markup
    assert 'data-fork-action' not in adjudicating_markup
    assert 'aria-busy' in adjudicating_markup or 'ariaBusy' in adjudicating_markup


def test_decided_card_shows_winner_excerpt_and_open_action() -> None:
    """Решённая группа показывает выдержку победителя и одно действие «Открыть ветку»."""
    # Arrange
    row = _row(
        _group(
            'g-dec',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.DECIDED,
            branches=(_branch(0, adopted=True, excerpt='Лучший ответ'), _branch(1, excerpt='Второй ответ')),
            winner_branch_id='b0',
        )
    )

    # Act
    markup = _markup(_fork_group_card(row, state=ChatState))

    # Assert
    assert resolve('chat.fork_group.decided_title', 'ru') in markup
    assert resolve('chat.fork_group.winner_label', 'ru') in markup
    assert 'Лучший ответ' in markup
    assert '"data-fork-action":"open-winner"' in markup
    assert 'chat.fork_group.open_branch' in markup
    assert 'open_fork_branch' in markup
    assert '"data-fork-action":"accept"' not in markup
    assert '"data-fork-action":"dismiss"' not in markup
    assert 'chat.fork_group.branch_adopted' in markup


def test_tied_card_shows_both_branches_without_auto_choice() -> None:
    """Ничья показывает обе ветки с выдержками и отдельными кнопками, без автовыбора."""
    # Arrange
    row = _row(
        _group(
            'g-tie',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.TIED,
            branches=(
                _branch(0, adopted=True, excerpt='Первый вариант'),
                _branch(1, excerpt='Второй вариант'),
            ),
        )
    )

    # Act
    markup = _markup(_fork_group_card(row, state=ChatState))

    # Assert
    assert resolve('chat.fork_group.tied_title', 'ru') in markup
    assert resolve('chat.fork_group.tied_hint', 'ru') in markup
    assert 'Первый вариант' in markup
    assert 'Второй вариант' in markup
    assert resolve('chat.fork_group.branch_strategy_direct', 'ru') in markup
    assert resolve('chat.fork_group.branch_strategy_alternative', 'ru') in markup
    assert markup.count('"data-fork-action":"open-branch"') == 2
    assert 'open_fork_branch' in markup
    assert 'chat.fork_group.branch_adopted' in markup
    assert '"data-fork-action":"open-winner"' not in markup


def test_decided_card_empty_winner_excerpt_does_not_show_source_excerpt() -> None:
    """Пустая выдержка победителя даёт нейтральную подпись, а не текст исходного ответа."""
    # Arrange
    row = _row(
        _group(
            'g-empty',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.DECIDED,
            branches=(_branch(0, excerpt=''), _branch(1)),
            winner_branch_id='b0',
            source_excerpt='Исходный ответ не должен попасть под метку победителя',
        )
    )

    # Act
    markup = _markup(_fork_group_card(row, state=ChatState))

    # Assert
    assert 'chat.fork_group.winner_label' in markup
    assert 'chat.fork_group.winner_excerpt_missing' in markup
    assert 'Исходный ответ не должен попасть' not in markup


def test_failed_card_is_compact_without_actions_or_raw_codes() -> None:
    """Отказ показывает безопасное пояснение без кнопок и сырых error_code/reason."""
    # Arrange
    row = _row(_group('g-fail', kind=ForkGroupKind.SPECULATIVE, status=ForkGroupStatus.FAILED))

    # Act
    markup = _markup(_fork_group_card(row))

    # Assert
    assert resolve('chat.fork_group.failed_title', 'ru') in markup
    assert resolve('chat.fork_group.failed_hint', 'ru') in markup
    assert 'data-fork-action' not in markup
    assert 'error_code_secret' not in markup
    assert 'judge_reason_secret' not in markup
    assert '"data-fork-status":"failed"' in markup


# --- Опрос и док ----------------------------------------------------------


def test_poll_trigger_is_gated_by_active_or_watching_groups() -> None:
    """Скрытый триггер опроса работает для активных групп и ограниченного ожидания."""
    # Arrange
    inactive = _chat()
    inactive.fork_groups = [_row(_group())]
    active = _chat()
    active.fork_groups = [
        _row(_group('g-run', kind=ForkGroupKind.SPECULATIVE, status=ForkGroupStatus.RUNNING, branches=(_branch(0),)))
    ]
    watching = _chat()
    watching.fork_groups_watching = True

    class _InactiveState:
        fork_groups_polling = False
        poll_fork_groups = ChatState.poll_fork_groups

    class _ActiveState:
        fork_groups_polling = True
        poll_fork_groups = ChatState.poll_fork_groups

    # Assert: computed vars различают активные, завершённые и ожидаемые группы.
    assert inactive.has_active_fork_groups is False
    assert inactive.fork_groups_polling is False
    assert inactive.shows_fork_groups_waiting is False
    assert active.has_active_fork_groups is True
    assert active.fork_groups_polling is True
    assert watching.fork_groups_polling is True
    assert watching.shows_fork_groups_waiting is True
    assert watching.shows_fork_groups_dock is True

    # Act
    inactive_markup = _markup(_fork_groups_poll_trigger(_InactiveState()))
    active_markup = _markup(_fork_groups_poll_trigger(_ActiveState()))
    class_markup = _markup(_fork_groups_poll_trigger(ChatState))

    # Assert
    assert '"data-visible-poll":"fork-groups"' not in inactive_markup
    assert '"data-visible-poll":"fork-groups"' in active_markup
    assert '"data-poll-interval":"3000"' in active_markup
    assert 'poll_fork_groups' in active_markup
    assert '"data-visible-poll":"fork-groups"' in class_markup
    assert 'fork_groups_polling' in class_markup


def test_dock_and_working_stage_render_fork_groups() -> None:
    """Док и рабочий экран включают карточки/ожидание под явным флагом."""
    # Act
    dock = _markup(_fork_groups_dock())
    stage = _markup(_working_stage())

    # Assert
    assert 'chat.fork_group.section' in dock
    assert 'data-fork-groups' in dock
    assert 'data-visible-poll":"fork-groups' in dock
    assert 'has_fork_groups' in stage
    assert 'fork_groups_watching' in stage
    assert 'data-fork-groups' in stage
    assert 'data-composer-docks' in stage
    assert 'fork-groups' in stage


def test_waiting_row_shows_label_and_aria_busy() -> None:
    """Ожидание post-terminal группы — компактная status-строка с aria-busy."""
    # Act
    markup = _markup(_fork_groups_waiting_row())

    # Assert
    assert 'chat.fork_group.checking' in markup
    assert '"data-fork-waiting":"true"' in markup
    assert 'role:"status"' in markup or '"role":"status"' in markup
    assert 'aria-busy' in markup or 'ariaBusy' in markup


def test_busy_action_shows_shared_caption_and_aria_on_all_cards() -> None:
    """При busy одной карточки все кнопки disabled, aria-busy на всех и общая подпись в доке."""
    # Arrange
    first = _row(_group('g1'))
    second = _row(_group('g2'))

    class _BusyDockState:
        locale = 'ru'
        fork_groups_busy_id = 'g1'
        fork_groups_busy_branch_id = ''
        fork_groups_polling = False
        shows_fork_groups_waiting = False
        poll_fork_groups = ChatState.poll_fork_groups

        def __init__(self) -> None:
            self.fork_groups = [first, second]

        @staticmethod
        def accept_fork_proposal(group_id: str) -> Any:
            del group_id
            return rx.redirect('/chat')

        @staticmethod
        def dismiss_fork_proposal(group_id: str) -> Any:
            del group_id
            return rx.redirect('/chat')

        @staticmethod
        def open_fork_branch(group_id: str, branch_id: str) -> Any:
            del group_id, branch_id
            return rx.redirect('/chat')

    # Act
    busy_state = _BusyDockState()
    dock_markup = _markup(_fork_groups_dock(busy_state))
    cards = (_markup(_fork_group_card(first, state=busy_state)), _markup(_fork_group_card(second, state=busy_state)))

    # Assert
    assert 'chat.fork_group.deciding' in dock_markup
    assert '"data-fork-busy":"true"' in dock_markup
    for card in cards:
        assert card.lower().count('"aria-busy":true') == 1
        assert 'disabled' in card
    assert 'chat.fork_group.deciding' not in cards[0]


def test_composer_docks_share_single_height_limit() -> None:
    """HITL/steer/fork-доки ограничены одним общим скроллом, без тройного лимита."""
    # Act
    common = _markup(_composer_docks())
    approvals = _markup(_approvals_dock())
    steer = _markup(_steer_proposals_dock())
    fork = _markup(_fork_groups_dock())
    tasks = _markup(background_tasks_dock())

    # Assert
    assert '"data-composer-docks":"true"' in common
    assert common.count('["maxHeight"] : "40vh"') == 1
    assert common.count('["overflowY"] : "auto"') == 1
    assert 'chat.approval.title' in common
    assert 'chat.steer.section' in common
    assert 'chat.fork_group.section' in common
    assert '"data-background-tasks":"true"' in common
    assert '18rem' not in common
    assert '["maxHeight"] : "40vh"' in approvals
    assert '["maxHeight"] : "40vh"' in steer
    assert '["maxHeight"] : "40vh"' in fork
    assert '["maxHeight"] : "40vh"' in tasks
    assert '["overflowY"] : "auto"' in tasks
    assert '18rem' not in tasks
    assert '["maxHeight"] : "40vh"' not in _markup(_approvals_dock(embedded=True))
    assert '["maxHeight"] : "40vh"' not in _markup(_steer_proposals_dock(embedded=True))
    assert '["maxHeight"] : "40vh"' not in _markup(_fork_groups_dock(embedded=True))
    assert '["maxHeight"] : "40vh"' not in _markup(background_tasks_dock(embedded=True))


async def test_poll_fork_groups_rereads_only_active_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Опрос перечитывает активную группу и не шлёт запрос без активности/principal."""
    # Arrange
    state = _chat()
    running = _group(
        'g-run',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        branches=(_branch(0, run_status='running', excerpt=''), _branch(1, run_status='running', excerpt='')),
    )
    state.fork_groups = [_row(running)]
    decided = _group(
        'g-run',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.DECIDED,
        branches=(_branch(0), _branch(1)),
        winner_branch_id='b0',
    )
    query = _Query(result=(decided,))
    container = SimpleNamespace(list_fork_groups_query=query)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    await state.poll_fork_groups()

    # Assert
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'c1'}]
    assert state.fork_groups[0]['status'] == 'decided'
    assert state.has_active_fork_groups is False

    # Arrange/Act: без активных групп запроса нет.
    state.fork_groups = [_row(_group())]
    await state.poll_fork_groups()
    assert len(query.calls) == 1

    # Arrange/Act: аноним не читает контейнер.
    state.fork_groups = [_row(running)]

    async def _no_principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _no_principal)

    def _boom() -> Any:
        raise AssertionError('аноним не должен обращаться к контейнеру')

    monkeypatch.setattr(chat_fork_groups, 'get_container', _boom)
    await state.poll_fork_groups()
    assert len(query.calls) == 1


async def test_post_terminal_watch_waits_then_poll_shows_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой первый refresh включает ограниченное ожидание; следующий poll даёт карточку."""
    # Arrange
    state = _chat()
    query = _Query(result=())
    container = SimpleNamespace(list_fork_groups_query=query, fork_advisor_service=object())
    proposal = _group('g-prop')

    # Act: первый refresh после терминала пуст.
    await chat_fork_groups.watch_fork_groups_after_terminal(state, container, _USER)

    # Assert: ожидание включено, триггер и строка ожидания видны.
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'c1'}]
    assert state.fork_groups == []
    assert state.fork_groups_loaded is True
    assert state.fork_groups_watching is True
    assert state.fork_groups_watch_attempts == 0
    assert state.shows_fork_groups_waiting is True
    assert state.fork_groups_polling is True
    waiting_markup = _markup(_fork_groups_dock(state))
    assert 'chat.fork_group.checking' in waiting_markup
    assert '"data-fork-waiting":"true"' in waiting_markup
    assert '"data-visible-poll":"fork-groups"' in waiting_markup
    assert 'chat.fork_group.checking' in _markup(_fork_groups_waiting_row())

    # Act: следующий poll возвращает видимую группу.
    query._result = (proposal,)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)
    await state.poll_fork_groups()

    # Assert: карточка появилась, ожидание снято.
    assert len(query.calls) == 2
    assert [item['group_id'] for item in state.fork_groups] == ['g-prop']
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0
    assert state.shows_fork_groups_waiting is False
    assert state.fork_groups_polling is False


async def test_post_terminal_watch_keeps_existing_groups_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """При уже существующих группах post-terminal refresh не включает ожидание."""
    # Arrange
    state = _chat()
    state.fork_groups_watching = True
    state.fork_groups_watch_attempts = 2
    query = _Query(result=(_group('g0'),))
    container = SimpleNamespace(list_fork_groups_query=query, fork_advisor_service=object())

    # Act
    await chat_fork_groups.watch_fork_groups_after_terminal(state, container, _USER)

    # Assert
    assert [item['group_id'] for item in state.fork_groups] == ['g0']
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0


async def test_post_terminal_watch_times_out_after_bounded_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустые poll'ы ограничены лимитом попыток и выключают ожидание."""
    # Arrange
    state = _chat()
    state.fork_groups_watching = True
    state.fork_groups_watch_attempts = 0
    query = _Query(result=())
    container = SimpleNamespace(list_fork_groups_query=query)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act/Assert: до последней попытки ждём, на лимите ожидание выключается.
    for attempt in range(1, chat_fork_groups.FORK_GROUPS_WATCH_MAX_ATTEMPTS + 1):
        await state.poll_fork_groups()
        assert state.fork_groups_watch_attempts == attempt
        if attempt < chat_fork_groups.FORK_GROUPS_WATCH_MAX_ATTEMPTS:
            assert state.fork_groups_watching is True
        else:
            assert state.fork_groups_watching is False
            assert state.fork_groups_polling is False
    assert len(query.calls) == chat_fork_groups.FORK_GROUPS_WATCH_MAX_ATTEMPTS


async def test_post_terminal_watch_does_not_start_when_advisor_disabled() -> None:
    """При выключенном ForkAdvisor нет видимого ожидания и poll-триггера."""
    # Arrange
    state = _chat()
    query = _Query(result=(), enabled=False)
    container = SimpleNamespace(list_fork_groups_query=query)

    # Act
    await chat_fork_groups.watch_fork_groups_after_terminal(state, container, _USER)

    # Assert
    assert query.calls == [{'user_id': _USER, 'conversation_id': 'c1'}]
    assert state.fork_groups_watching is False
    assert state.fork_groups_watch_attempts == 0
    assert state.shows_fork_groups_waiting is False
    assert state.fork_groups_polling is False
    assert 'chat.fork_group.checking' not in _markup(_fork_groups_dock(state))


async def test_watcher_terminal_restore_enters_watch_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Watcher после терминала completed запускает ограниченное ожидание группы."""
    # Arrange
    state = _chat()
    calls: list[str] = []

    async def _watch(_state: Any, _container: Any, _user_id: str) -> None:
        del _state, _container, _user_id
        calls.append('watch')

    async def _refresh(_state: Any, _container: Any, _user_id: str) -> None:
        del _state, _container, _user_id
        calls.append('refresh')

    terminal = SimpleNamespace(
        active=None,
        terminal=SimpleNamespace(run=SimpleNamespace(status=RunStatus.COMPLETED)),
    )
    container = SimpleNamespace(get_conversation_run_query=_Query(result=terminal))
    monkeypatch.setattr(chat_watch_state, 'restore_terminal_view', lambda _state, _terminal: None)
    monkeypatch.setattr(chat_watch_state.chat_fork_groups, 'watch_fork_groups_after_terminal', _watch)
    monkeypatch.setattr(chat_watch_state.chat_fork_groups, 'refresh_fork_groups', _refresh)

    # Act
    restored = await chat_watch_state.restore_terminal(state, container, user_id=_USER)

    # Assert
    assert restored is True
    assert calls == ['watch']


async def test_follow_terminal_completed_enters_watch_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Follower после терминала completed запускает watch-режим групп."""
    # Arrange
    state = _chat()
    state._run_id = 'r1'
    state._principal_user_id = _USER
    state._following_run_id = ''
    state._cursor = -1
    state.status = RunStatus.COMPLETED.value
    calls: list[str] = []

    async def _watch(_state: Any, _container: Any, _user_id: str) -> None:
        del _state, _container, _user_id
        calls.append('watch')

    async def _refresh(_state: Any, _container: Any, _user_id: str) -> None:
        del _state, _container, _user_id
        calls.append('refresh')

    class _Follower:
        def __init__(self, **_: Any) -> None:
            pass

        async def run(self) -> Any:
            return SimpleNamespace(reason='stopped', cursor=-1, failures=0)

    monkeypatch.setattr(
        ChatState,
        'router',
        property(
            lambda self: SimpleNamespace(
                session=SimpleNamespace(client_token='tok-follow'),  # noqa: S106 - тестовый токен
                headers=SimpleNamespace(cookie=''),
            )
        ),
    )
    monkeypatch.setattr('src.ui_reflex.chat.conversation.read_session_cookie', lambda header: 'tok-follow')
    monkeypatch.setattr(chat_follow, 'RunFollower', _Follower)
    monkeypatch.setattr(chat_follow, 'get_app_container', SimpleNamespace)
    monkeypatch.setattr(chat_follow.notify_runtime, 'request_sync', lambda: None)
    monkeypatch.setattr(chat_fork_groups, 'watch_fork_groups_after_terminal', _watch)
    monkeypatch.setattr(chat_fork_groups, 'refresh_fork_groups', _refresh)

    # Act
    await chat_follow.follow_run(state, policy=FOLLOW_POLICY)

    # Assert
    assert calls == ['watch']


# --- Действия владельца ---------------------------------------------------


def _proposal_state() -> ChatState:
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state.conversations = [{'conversation_id': 'c1', 'title': 'Исходный разговор'}]
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'Подробный ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    state.fork_groups = [_row(_group('g-prop'))]
    return state


async def test_accept_fork_proposal_resolves_and_opens_draft_without_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Ответвить» вызывает resolve, открывает черновик ветки и не запускает run."""
    # Arrange
    state = _proposal_state()
    view = _group('g-prop', status=ForkGroupStatus.ACCEPTED)
    resolve_uc = _UseCase(result=view)
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.accept_fork_proposal('g-prop') if event is not None]

    # Assert
    assert len(resolve_uc.calls) == 1
    command = resolve_uc.calls[0]
    assert command == ResolveForkProposalCommand(user_id=_USER, group_id='g-prop', action='accept')
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.has_fork_draft is True
    assert state.source_conversation_id == 'c1'
    assert state.source_run_id == 'r1'
    assert state.source_excerpt == 'Подробный ответ'
    assert state.status == 'idle'
    assert state._run_id == ''
    assert any(_redirect_args(event) == ('/chat', True) for event in events)


async def test_accept_fork_proposal_yields_busy_frame_and_guards_repeat_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый кадр показывает busy до await; повторный клик не шлёт вторую команду."""
    # Arrange
    state = _proposal_state()
    resolve_uc = _UseCase(result=_group('g-prop', status=ForkGroupStatus.ACCEPTED))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    stream = state.accept_fork_proposal('g-prop')
    busy_frame = await anext(stream)

    # Assert: busy-кадр отдан до вызова сценария, карточка ещё видна
    assert busy_frame is None
    assert state.fork_groups_busy_id == 'g-prop'
    assert resolve_uc.calls == []
    assert state.fork_groups

    # Act: повторный клик в busy-фазе и завершение исходного решения
    repeated = [event async for event in state.accept_fork_proposal('g-prop') if event is not None]
    rest = [event async for event in stream if event is not None]

    # Assert
    assert repeated == []
    assert len(resolve_uc.calls) == 1
    assert state.fork_groups_busy_id == ''
    assert state.has_fork_draft is True
    assert any(_redirect_args(event) == ('/chat', True) for event in rest)


async def test_accept_fork_proposal_blocks_during_active_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Во время активного запуска предложение не принимается: черновик не создаётся."""
    # Arrange
    state = _proposal_state()
    state.status = RunStatus.RUNNING.value
    state._run_id = 'r1'
    resolve_uc = _UseCase(result=_group('g-prop', status=ForkGroupStatus.ACCEPTED))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.accept_fork_proposal('g-prop')]

    # Assert
    assert events == []
    assert resolve_uc.calls == []
    assert state.fork_groups
    assert state.has_fork_draft is False
    assert state.notice == CATALOGS['ru']['chat.notice.conversation_busy']
    assert state.notice_kind == 'info'


async def test_dismiss_fork_proposal_yields_busy_frame_and_removes_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Не сейчас» вызывает dismiss, показывает busy-кадр и убирает карточку без запуска."""
    # Arrange
    state = _proposal_state()
    resolve_uc = _UseCase(result=_group('g-prop', status=ForkGroupStatus.DISMISSED))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    stream = state.dismiss_fork_proposal('g-prop')
    busy_frame = await anext(stream)
    assert busy_frame is None
    assert state.fork_groups_busy_id == 'g-prop'
    assert resolve_uc.calls == []
    repeated = [event async for event in state.dismiss_fork_proposal('g-prop')]
    rest = [event async for event in stream if event is not None]

    # Assert
    assert repeated == []
    assert len(resolve_uc.calls) == 1
    assert resolve_uc.calls[0].action == 'dismiss'
    assert resolve_uc.calls[0].user_id == _USER
    assert rest == []
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.has_fork_draft is False
    assert state._run_id == ''
    assert state.notice == CATALOGS['ru']['chat.notice.fork_proposal_dismissed']
    assert state.notice_kind == 'info'


async def test_accept_fork_proposal_errors_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказы use case дают безопасные notice, не показывают серверный текст и снимают busy."""
    # Arrange: чужое/неизвестное предложение убирает карточку.
    state = _proposal_state()
    resolve_uc = _UseCase(error=NotFoundError('секретный текст'))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    _ = [event async for event in state.accept_fork_proposal('g-prop')]

    # Assert
    assert state.fork_groups == []
    assert state.fork_groups_busy_id == ''
    assert state.notice == CATALOGS['ru']['chat.notice.fork_group_unavailable']
    assert state.notice_kind == 'info'
    assert 'секретный текст' not in state.notice

    # Arrange: уже обработанное предложение тоже убирает карточку.
    state = _proposal_state()
    resolve_uc = _UseCase(error=InvalidCommandError('секретный текст', details={'reason': 'fork_proposal_resolved'}))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)
    _ = [event async for event in state.accept_fork_proposal('g-prop')]
    assert state.fork_groups == []
    assert state.notice == CATALOGS['ru']['chat.notice.fork_group_resolved']

    # Arrange: прочий прикладной отказ оставляет карточку и переводит код.
    state = _proposal_state()
    resolve_uc = _UseCase(error=ForbiddenError('секретный текст'))
    container = SimpleNamespace(resolve_fork_proposal_use_case=resolve_uc)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)
    _ = [event async for event in state.accept_fork_proposal('g-prop')]
    assert state.fork_groups
    assert state.fork_groups_busy_id == ''
    assert state.notice == CATALOGS['ru']['errors.forbidden']
    assert state.notice_kind == 'error'
    assert 'секретный текст' not in state.notice


async def test_fork_proposal_anonymous_and_busy_guards_do_not_call_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без сессии и во время чужого busy-действия команды не уходят в контейнер."""
    # Arrange
    state = _proposal_state()

    async def _no_principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _no_principal)

    def _boom() -> Any:
        raise AssertionError('guard не должен обращаться к контейнеру')

    monkeypatch.setattr(chat_fork_groups, 'get_container', _boom)

    # Act
    events = [event async for event in state.accept_fork_proposal('g-prop')]

    # Assert
    assert events == []
    assert state.fork_groups
    assert state.notice == CATALOGS['ru']['chat.notice.auth_required']
    assert state.notice_kind == 'error'

    # Arrange/Act: busy-флаг блокирует повторный вызов до principal/контейнера.
    state.fork_groups_busy_id = 'g-other'
    state.notice = ''
    monkeypatch.setattr(ChatState, '_principal', _principal)
    events = [event async for event in state.dismiss_fork_proposal('g-prop')]
    assert events == []
    assert state.notice == ''


async def test_open_fork_branch_adopts_and_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Открыть ветку» вызывает adopt, обновляет adopted и уводит в разговор ветки."""
    # Arrange
    state = _chat()
    tied = _group(
        'g-spec',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.TIED,
        branches=(_branch(0), _branch(1)),
    )
    state.fork_groups = [_row(tied)]
    adopted = _group(
        'g-spec',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.TIED,
        branches=(_branch(0, adopted=True), _branch(1)),
    )
    adopt_uc = _UseCase(result=adopted)
    container = SimpleNamespace(adopt_speculative_branch_use_case=adopt_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    stream = state.open_fork_branch('g-spec', 'b0')
    busy_frame = await anext(stream)

    # Assert: busy-кадр с веткой до вызова adopt
    assert busy_frame is None
    assert state.fork_groups_busy_id == 'g-spec'
    assert state.fork_groups_busy_branch_id == 'b0'
    assert adopt_uc.calls == []

    # Act: повторный клик в busy-фазе и завершение исходного действия
    repeated = [event async for event in state.open_fork_branch('g-spec', 'b1')]
    rest = [event async for event in stream if event is not None]

    # Assert
    assert repeated == []
    assert adopt_uc.calls == [AdoptSpeculativeBranchCommand(user_id=_USER, group_id='g-spec', branch_id='b0')]
    assert state.fork_groups_busy_id == ''
    assert state.fork_groups_busy_branch_id == ''
    branches = state.fork_groups[0]['branches']
    assert branches[0]['adopted'] == '1'
    assert branches[1]['adopted'] == '0'
    assert state.notice == CATALOGS['ru']['chat.notice.fork_branch_opened']
    assert state.notice_kind == 'info'
    assert any(_redirect_args(event) == (conversation_route('conv-b0'), True) for event in rest)


async def test_open_fork_branch_keeps_card_on_error_and_clears_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка adopt показывает безопасный notice, карточка остаётся, busy снят."""
    # Arrange
    state = _chat()
    decided = _group(
        'g-dec',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.DECIDED,
        branches=(_branch(0), _branch(1)),
        winner_branch_id='b0',
    )
    state.fork_groups = [_row(decided)]
    adopt_uc = _UseCase(error=ForbiddenError('секретный текст'))
    container = SimpleNamespace(adopt_speculative_branch_use_case=adopt_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.open_fork_branch('g-dec', 'b0') if event is not None]

    # Assert
    assert events == []
    assert len(adopt_uc.calls) == 1
    assert state.fork_groups
    assert state.fork_groups[0]['group_id'] == 'g-dec'
    assert state.fork_groups_busy_id == ''
    assert state.fork_groups_busy_branch_id == ''
    assert state.notice == CATALOGS['ru']['errors.forbidden']
    assert state.notice_kind == 'error'
    assert 'секретный текст' not in state.notice

    # Arrange/Act: неизвестная ветка/группа не вызывает use case.
    adopt_uc = _UseCase(result=decided)
    container = SimpleNamespace(adopt_speculative_branch_use_case=adopt_uc)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)
    events = [event async for event in state.open_fork_branch('g-dec', 'missing')]
    assert events == []
    assert adopt_uc.calls == []
    assert state.fork_groups
    assert state.notice == CATALOGS['ru']['chat.notice.fork_group_unavailable']


async def test_open_fork_branch_works_for_adopted_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Уже выбранную ветку можно открыть снова: adopt идемпотентен на backend."""
    # Arrange
    state = _chat()
    decided = _group(
        'g-dec',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.DECIDED,
        branches=(_branch(0, adopted=True), _branch(1)),
        winner_branch_id='b0',
    )
    state.fork_groups = [_row(decided)]
    adopt_uc = _UseCase(result=decided)
    container = SimpleNamespace(adopt_speculative_branch_use_case=adopt_uc)
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(chat_fork_groups, 'get_container', lambda: container)

    # Act
    events = [event async for event in state.open_fork_branch('g-dec', 'b0') if event is not None]

    # Assert
    assert len(adopt_uc.calls) == 1
    assert any(_redirect_args(event) == (conversation_route('conv-b0'), True) for event in events)
