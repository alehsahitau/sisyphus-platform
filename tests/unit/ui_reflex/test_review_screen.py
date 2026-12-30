# ty: ignore[unknown-argument]
"""Экран проверки изменений: адресуемость, отбор предложения и состав карточки.

Проверки не поднимают Reflex-рантайм: состояние создаётся внутренним флагом,
роутер выставляется явно, прикладные зависимости подменяются фейками. Отдельно
фиксируется, что решение остаётся durable-путём `resolve_approval_use_case`, а
не локальной мутацией.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from reflex.istate.data import RouterData

from src.application.errors import VersionConflictError
from src.ui_reflex.workspace.components import review as review_module
from src.ui_reflex.workspace.components.review import (
    _approve_label,
    _egress_label,
    _object_label,
    _review_card,
    _review_conflict,
    _review_content,
    _review_hint,
    _review_resolved,
    _review_scope,
    _section_label,
    _visible_review_item,
)
from src.ui_reflex.workspace.navigation import (
    SECTION_ROUTES,
    Menu,
    is_known_route,
    section_from_path,
    section_spec,
    sections_of_group,
)
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import reflex as rx

_USER = 'usr_review'
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


def _runs_state() -> RunsState:
    return RunsState(_reflex_internal_init=True, init_substates=False)


def _wire_runs(monkeypatch: pytest.MonkeyPatch) -> tuple[WorkspaceState, RunsState]:
    """Workspace и его соседний RunsState: маршрут и HITL пишут в него."""
    state = _workspace()
    runs = _runs_state()

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    return state, runs


def _router(path: str, params: dict[str, str] | None = None) -> RouterData:
    """RouterData как у backend: шаблон в `pathname`, URL в `asPath`."""
    pattern = path
    if path.startswith('/review/') and '[' not in path:
        pattern = '/review/[proposal_id]'
    return RouterData.from_router_data({'pathname': pattern, 'asPath': path, 'query': dict(params or {})})


def _item(proposal_id: str = 'p1', **overrides: str) -> dict[str, str]:
    """Строка очереди в том виде, в каком её отдаёт `proposal_queue_view`."""
    item = {
        'proposal_id': proposal_id,
        'kind': 'mcp_tool',
        'kind_label': 'вызов внешнего инструмента',
        'tool': 'mcp__demo__lookup',
        'section': 'mcp__demo__lookup',
        'rationale': 'нужен свежий контекст',
        'after_text': '{"query": "статус задачи"}',
        'base_version': 'v7',
        'origin_subagent': '',
        'issue_title': '',
        'issue_repo': '',
        'issue_labels': '',
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'created_at': '15.11 06:00',
        'created_at_iso': '2026-11-15T06:00:00+00:00',
    }
    item.update(overrides)
    return item


def _container() -> Any:
    """Пустой контейнер: перечитывание подменено, доступ к сервисам не нужен."""
    return SimpleNamespace()


def _query(value: Any) -> Any:
    """Фейковый use case: `execute` возвращает заданный результат."""

    async def _execute(**_: Any) -> Any:
        return value

    return SimpleNamespace(execute=_execute)


def _raise(error: Exception) -> Any:
    """Фейковый use case, который отказывает заданной прикладной ошибкой."""

    async def _execute(**_: Any) -> Any:
        raise error

    return _execute


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props с `data-*`."""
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


# --- Маршрут -----------------------------------------------------------------


def test_review_is_hidden_addressable_deep_link() -> None:
    """Раздел скрыт из рейла, но адресуем и разбирает `/<route>/<id>`."""
    spec = section_spec('review')

    assert spec.menu is Menu.HIDDEN
    assert spec.deep_link is True
    assert spec.route == '/review'
    assert 'review' not in sections_of_group(spec.group)
    assert section_from_path('/review') == 'review'
    assert section_from_path('/review/p1') == 'review'
    assert is_known_route('/review/p1')


def test_review_deep_link_route_is_registered() -> None:
    """Динамический адрес зарегистрирован как страница, а не отдан catch-all."""
    from src.ui_reflex import app as app_module  # noqa: PLC0415 - проверяем сборку приложения

    assert SECTION_ROUTES['review'].lstrip('/') in app_module.app._unevaluated_pages
    assert 'review/[proposal_id]' in app_module.app._unevaluated_pages


async def test_on_load_route_takes_proposal_id_from_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прямой `/review/<id>` после reload открывает то же предложение."""
    state, runs = _wire_runs(monkeypatch)
    state.router = _router('/review/p1', {'proposal_id': 'p1'})

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert state.section == 'review'
    assert runs.review_proposal_id == 'p1'


async def test_other_section_clears_review_proposal_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переход в другой раздел не оставляет чужой `proposal_id` в состоянии."""
    state, runs = _wire_runs(monkeypatch)
    runs.review_proposal_id = 'p1'
    state.router = _router('/today')

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert state.section == 'today'
    assert runs.review_proposal_id == ''


async def test_review_entry_resets_previous_screen_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Статус прошлого экрана не выдаётся за результат проверки."""
    state = _workspace()
    state.notice = 'Разговор удалён.'
    state.notice_kind = 'success'
    state.router = _router('/review')

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert state.notice == ''


# --- Отбор предложения -------------------------------------------------------


def test_visible_review_item_has_stable_key_on_cond_root() -> None:
    """Карточка проверки с confirm-диалогом получает ключ по `proposal_id`."""
    rendered = _visible_review_item(_item('p-stable')).render()

    assert 'key:"p-stable"' in rendered['props']


def test_review_items_show_only_addressed_proposal() -> None:
    """Адрес сужает очередь до одного предложения."""
    state = _runs_state()
    state.pending = [_item('p1'), _item('p2')]
    state.review_proposal_id = 'p2'

    assert [item['proposal_id'] for item in state.review_items] == ['p2']


def test_review_items_show_whole_queue_without_id() -> None:
    """`/review` без идентификатора показывает всю очередь владельца."""
    state = _runs_state()
    state.pending = [_item('p1'), _item('p2')]
    state.review_proposal_id = ''

    assert [item['proposal_id'] for item in state.review_items] == ['p1', 'p2']


def test_foreign_proposal_id_is_not_present_in_queue() -> None:
    """Чужой идентификатор не появляется из очереди: `pending` уже отфильтрован."""

    state = _runs_state()
    state.pending = [_item('p1')]
    state.review_proposal_id = 'p-other'

    assert state.review_items == []
    assert state.has_review_items is False


def test_review_decision_comes_from_decision_history() -> None:
    """Статус «уже решено» берётся из журнала решений, а не из догадки."""
    state = _runs_state()
    state.review_proposal_id = 'p1'
    state.decisions = [
        {
            'proposal_id': 'p1',
            'kind': 'mcp_tool',
            'kind_label': 'вызов внешнего инструмента',
            'section': 'mcp__demo__lookup',
            'status': 'approved',
            'status_label': 'подтверждено',
            'rationale': '',
            'run_id': 'run-1',
            'conversation_id': 'conv-1',
            'created_at': '15.11 06:00',
            'created_at_iso': '2026-11-15T06:00:00+00:00',
            'decided_at': '15.11 06:05',
            'decided_at_iso': '2026-11-15T06:05:00+00:00',
            'is_pending': '0',
        }
    ]

    assert state.has_review_decision is True
    assert state.review_decision['status_label'] == 'подтверждено'
    assert state.review_resume_available is False


def test_resume_is_offered_only_when_plan_exists() -> None:
    """Продолжение предлагается только при незапущенном resume из истории запусков."""
    state = _runs_state()
    state.review_proposal_id = 'p1'
    state.decisions = [{'proposal_id': 'p1', 'run_id': 'run-1', 'status_label': 'подтверждено'}]
    state.runs = [{'run_id': 'run-1', 'needs_resume': '1'}]

    assert state.review_resume_available is True


# --- Конфликт и перечитывание -----------------------------------------------


async def test_version_conflict_blocks_actions_on_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """Реальный отказ `version_conflict` гасит действия до перечитывания."""
    state, runs = _wire_runs(monkeypatch)
    state.section = 'review'
    state.router = _router('/review/p1', {'proposal_id': 'p1'})
    state.notice = ''
    runs.deciding = False
    container = SimpleNamespace(
        resolve_approval_use_case=SimpleNamespace(execute=_raise(VersionConflictError('изменилось', details={}))),
    )

    async def _principal(_self: Any) -> str:
        return _USER

    async def _after(_self: Any, _container: Any, *, user_id: str) -> None:
        del _self, _container, user_id

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_after_decision', _after)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    events = [event async for event in state.decide('p1', 'approve')]

    assert events == []
    assert runs.review_conflict == 'p1'
    assert state.notice != ''


async def test_version_conflict_in_chat_does_not_mark_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тот же отказ в чате не включает режим конфликта на экране проверки."""
    state, runs = _wire_runs(monkeypatch)
    state.section = 'chat'
    state.notice = ''

    async def _principal(_self: Any) -> str:
        return _USER

    async def _after(_self: Any, _container: Any, *, user_id: str) -> None:
        del _self, _container, user_id

    container = SimpleNamespace(
        resolve_approval_use_case=SimpleNamespace(execute=_raise(VersionConflictError('изменилось', details={}))),
    )
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_after_decision', _after)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    [event async for event in state.decide('p1', 'approve')]

    assert runs.review_conflict == ''


async def test_decide_review_keeps_screen_and_shows_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """Решение на проверке остаётся на экране и показывает статус из истории."""
    state, runs = _wire_runs(monkeypatch)
    state.section = 'review'
    runs.review_proposal_id = 'p1'
    runs.pending = [_item('p1')]
    runs.deciding = False
    result = SimpleNamespace(
        status_message='Вызов инструмента «mcp__demo__lookup» подтверждён.',
        resume_decisions=(),
        proposal=SimpleNamespace(run_id='run-1', conversation_id='conv-1'),
    )
    container = SimpleNamespace(resolve_approval_use_case=_query(result))

    async def _principal(_self: Any) -> str:
        return _USER

    async def _after(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        runs.pending = []
        runs.decisions = [
            {
                'proposal_id': 'p1',
                'kind_label': 'вызов внешнего инструмента',
                'status': 'approved',
                'status_label': 'подтверждено',
                'run_id': 'run-1',
                'conversation_id': 'conv-1',
                'decided_at': '15.11 06:05',
                'is_pending': '0',
            }
        ]

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_after_decision', _after)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    await state.decide_review('p1', 'approve')

    # Раздел не переключился на чат: адрес остаётся адресом проверки.
    assert state.section == 'review'
    assert state.notice.startswith('Вызов инструмента')
    assert runs.review_items == []
    assert runs.has_review_decision is True
    assert runs.deciding is False


async def test_decide_review_ignores_repeat_click(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный клик не отправляет второе решение, пока первое применяется."""
    state, runs = _wire_runs(monkeypatch)
    state.section = 'review'
    runs.deciding = True
    calls: list[str] = []

    async def _principal(_self: Any) -> str:
        calls.append('principal')
        return _USER

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)

    await state.decide_review('p1', 'approve')

    assert calls == []


async def test_reload_review_clears_conflict_and_rereads_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Перечитать» снимает блокировку и заново читает данные раздела."""
    state, runs = _wire_runs(monkeypatch)
    state.section = 'review'
    runs.review_conflict = 'p1'
    state.notice = 'Содержимое секции изменилось.'
    calls: list[str] = []

    async def _principal(_self: Any) -> str:
        return _USER

    async def _load_section(_self: Any, _container: Any, *, user_id: str) -> None:
        calls.append(user_id)

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _load_section)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', _container)

    await state.reload_review()

    assert runs.review_conflict == ''
    assert state.notice == ''
    assert calls == [_USER]


# --- Состав экрана -----------------------------------------------------------


def test_review_card_marks_proposal_and_actions() -> None:
    """Карточка адресуема `data-review` и несёт принять, отклонить и возврат в чат."""
    markup = _markup(_review_card(_item()))

    assert '"data-review":"p1"' in markup
    assert '"data-proposal":"p1"' in markup
    assert '"data-review-action":"approve"' in markup
    assert '"data-review-action":"reject"' in markup
    # Отклонение раскрывает inline-подтверждение с причиной, а не решает одним кликом.
    assert '"data-review-action":"reject-confirm"' in markup
    assert '"data-approval-reject":"true"' in markup
    # Возврат в переписку не блокируется решением.
    assert '"data-review-action":"back-to-chat"' in markup


def test_review_card_without_section_does_not_show_placeholder_label() -> None:
    """У side-effect proposal без section шапка не показывает бессмысленный «Раздел»."""
    markup = _markup(_review_card(_item(section='')))
    assert 'workspace.placeholder.unknown_title' not in markup
    assert 'Раздел' not in markup


def test_review_callouts_announce_state() -> None:
    """Подсказка и конфликт несут роль, live-режим и общий маркер `data-notice`."""
    card = _markup(_review_card(_item()))
    conflict = _markup(_review_conflict(_item()))

    assert 'role:"status"' in card
    assert '"aria-live":"polite"' in card
    assert '"data-notice":"hint"' in card
    assert 'role:"alert"' in conflict
    assert '"aria-live":"assertive"' in conflict
    assert '"data-notice":"error"' in conflict


def test_review_screen_has_scope_and_empty_states() -> None:
    """Экран несёт область изменения и оба честных пустых состояния."""
    markup = _markup(_review_content())

    assert 'workspace.review.scope_title' in markup
    assert 'workspace.review.empty_title' in markup
    assert 'workspace.review.queue_empty_title' in markup
    assert 'workspace.review.conflict_title' in markup
    # Пока раздел грузится, показывается скелетон, а не «уже решено».
    assert 'loading' in markup
    assert '"data-skeleton":"true"' in markup


def test_resolved_review_shows_status_and_ways_out() -> None:
    """«Уже решено» — статус из истории, разговор, resume и история решений."""
    markup = _markup(_review_resolved())

    assert 'workspace.review.decided_title' in markup
    assert 'workspace.review.decided_kind' in markup
    assert 'workspace.review.open_history' in markup
    assert 'workspace.review.resume_again' in markup
    assert 'workspace.review.open_conversation' in markup


def test_review_scope_shows_server_write_after_confirmation() -> None:
    """Запись на сервер описана как будущее действие, а не как факт."""
    markup = _markup(_review_scope(_item()))

    assert 'workspace.review.scope_write_after_confirm' in markup
    assert 'workspace.review.scope_egress' in markup
    assert 'workspace.review.scope_object' in markup


def _switch_branch(js_expr: str, case_key: str | None) -> str:
    """Извлечь тело конкретной ветки `case` или `default` из `rx.match`-выражения."""
    marker = 'default:' if case_key is None else f'case JSON.stringify("{case_key}"):'
    assert marker in js_expr, (marker, js_expr)
    tail = js_expr.split(marker, maxsplit=1)[1]
    return tail.split('break;', maxsplit=1)[0]


def _active_markup(component: rx.Component) -> str:
    """Собрать только активные ветки render-дерева, разворачивая константные `Cond`."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            cond_state = node.get('cond_state')
            if cond_state == 'true':
                walk(node.get('true_value'))
                return
            if cond_state == 'false' or (isinstance(cond_state, str) and cond_state.startswith('pyAnd(false,')):
                walk(node.get('false_value'))
                return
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
    return '\n'.join(chunks)


def test_review_support_issue_labels_object_egress_button_and_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обращение в поддержку показывает объект, репозиторий, заголовок тела и скрывает `base_version`."""
    item = _item(
        kind='support_issue',
        kind_label='обращение в поддержку',
        section='support_issue',
        base_version='v0',
        issue_title='[failed] agent: timeout',
        issue_repo='owner/repo',
    )

    obj_branch = _switch_branch(str(_object_label(item)._js_expr), 'support_issue')
    egress_branch = _switch_branch(str(_egress_label(item)._js_expr), 'support_issue')
    section_branch = _switch_branch(str(_section_label(item)._js_expr), 'support_issue')
    approve_branch = _switch_branch(str(_approve_label(item)._js_expr), 'support_issue')
    hint_branch = _switch_branch(str(_review_hint(item)._js_expr), 'support_issue')

    assert '[failed] agent: timeout' in obj_branch
    assert 'workspace.review.object_unknown' not in obj_branch
    assert 'workspace.review.scope_egress_required' in egress_branch
    assert 'workspace.review.scope_egress_none' not in egress_branch
    assert 'workspace.decision.kind.support_issue' in section_branch
    assert 'workspace.review.approve_support' in approve_branch
    assert 'workspace.review.approve_call' not in approve_branch
    assert 'workspace.review.hint_support' in hint_branch
    assert 'workspace.review.hint_action' not in hint_branch

    scope_markup = _markup(_review_scope(item))
    support_active = _active_markup(_review_card(item))
    mcp_active = _active_markup(_review_card(_item(kind='mcp_tool', base_version='v0', tool='github.create_issue')))

    assert 'workspace.review.scope_egress_required' in scope_markup
    assert 'workspace.review.approve_support' in support_active
    assert 'workspace.review.hint_support' in support_active
    # `base_version` не показывается для внешних видов предложений.
    assert 'v0' not in support_active
    # Репозиторий назначения показан отдельным бейджем независимо от `_object_label`.
    monkeypatch.setattr(review_module, '_object_label', lambda _item: 'OBJECT_PLACEHOLDER')
    badge_only_active = _active_markup(_review_card(item))
    assert 'OBJECT_PLACEHOLDER' in badge_only_active
    assert 'owner/repo' in badge_only_active
    # Над телом обращения — «Текст обращения», а не «Аргументы вызова» (которые остаются у `mcp_tool`).
    assert 'chat.approval.issue_body' in support_active
    assert 'workspace.review.call_args' not in support_active
    assert 'workspace.review.call_args' in mcp_active


def test_review_unknown_kind_does_not_claim_no_egress() -> None:
    """Неизвестный вид не получает «Не требуется» для внешней передачи."""
    item = _item(kind='unknown_future_kind', section='summary')

    obj_default = _switch_branch(str(_object_label(item)._js_expr), None)
    egress_default = _switch_branch(str(_egress_label(item)._js_expr), None)

    assert 'workspace.review.object_unknown' in obj_default
    assert 'workspace.review.scope_egress_none' not in egress_default
    assert 'workspace.review.scope_egress_unknown' in egress_default


@pytest.mark.parametrize(
    ('kind', 'expected_egress', 'overrides'),
    [
        ('mcp_tool', 'workspace.review.scope_egress_required', {'tool': 'github.create_issue'}),
        (
            'support_issue',
            'workspace.review.scope_egress_required',
            {'issue_title': 'Bug report', 'issue_repo': 'owner/repo'},
        ),
    ],
)
def test_review_scope_egress_for_all_projected_kinds(
    kind: str,
    expected_egress: str,
    overrides: dict[str, str],
) -> None:
    """Каждый фактический вид из проекции получает точную метку внешней передачи."""
    branch = _switch_branch(str(_egress_label(_item(kind=kind, **overrides))._js_expr), kind)

    assert expected_egress in branch
