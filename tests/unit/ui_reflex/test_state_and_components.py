# ty: ignore[unknown-argument]
"""Unit-тесты UI-состояний и чистых строителей компонентов.

Reflex-состояния создаются через внутренний флаг, как это делает StateManager.
Сетевые/БД зависимости подменяются минимальными fake-объектами.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
import reflex as rx
from reflex.istate.data import PageData, RouterData
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.memory_support import (
    FakeCurationRequestUseCase,
    FakeCurationStatusQuery,
    FakeMemoryFacade,
    make_container,
)

from src.application.approvals.dto import ApprovalResult, Decision, Proposal
from src.application.conversations.dto import (
    ConversationPage,
    ConversationRecord,
    ConversationState,
    MessageRecord,
    RunRef,
)
from src.application.errors import BusyError, InvalidCommandError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.identity import auth as identity_auth
from src.application.identity.agents import AgentOption, ListAgentOptionsQuery
from src.application.identity.selection import ALLOWED_REASONING_EFFORTS
from src.application.runs.dto import (
    ConversationRunState,
    QueuedRunMessage,
    RunEventRecord,
    RunRecord,
    RunSnapshot,
    TerminalRun,
)
from src.application.shared.dto import AuthenticatedSessionDTO
from src.application.support.docs import UserDocsService
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.retention import RETENTION_DURATION_KEYS, RETENTION_NOTES
from src.infrastructure.logging import clear_log_context
from src.infrastructure.support.user_docs import FileDocsCatalog
from src.ui_reflex.auth import state as auth_state
from src.ui_reflex.auth.state import PrincipalState, reset_session_checks
from src.ui_reflex.blocks.chat import message_bubble as block_message_bubble
from src.ui_reflex.chat import agents as chat_agents, watch as chat_watch
from src.ui_reflex.chat.components import (
    _approval_card,
    _approval_receipt,
    _conversation_item,
    _history_drawer,
    _history_sidebar,
    _message_bubble,
    _panel_header,
    _steps_group,
    _submit_slot,
    _timeline_item,
    chat_view,
)
from src.ui_reflex.chat.components_history import HISTORY_SIDEBAR_BREAKPOINT
from src.ui_reflex.chat.composer import _mode_menu, composer_card
from src.ui_reflex.chat.conversation import FOLLOW_POLICY, merge_history_rows
from src.ui_reflex.chat.follow import _ChatFollowPort
from src.ui_reflex.chat.models import (
    REASONING_LEVELS,
    REASONING_ORDER,
    compact_model_label,
    reasoning_label,
    reasoning_labels,
    reasoning_value_from_label,
)
from src.ui_reflex.chat.state import STARTER_PROMPT_KEYS, ChatState, _last_completed_run_id
from src.ui_reflex.chat.tool_preview import tool_preview_sections
from src.ui_reflex.chat.watch import _ConversationWatchPort
from src.ui_reflex.chat.watcher import ConversationWatcher, WatchOutcome, WatchStep
from src.ui_reflex.chat.welcome import WELCOME_STARTERS, WELCOME_TITLE, _agent_pill, welcome_block
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import CATALOGS, resolve
from src.ui_reflex.projection import ChatView
from src.ui_reflex.workspace.components import (
    _authenticated_shell,
    _content as workspace_content,
    _doc_row,
    _docs_content,
    _empty_state,
    _header,
    _hidden_nav_targets,
    _history_content,
    _kv,
    _login_page,
    _notice,
    _queue_card,
    _run_row,
    _settings_content,
    _sidebar,
    _today_content,
    workspace_page,
)
from src.ui_reflex.workspace.components.inspector import _todo_row
from src.ui_reflex.workspace.components.today import _today_run_row, _zone_empty
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import SECTIONS, SHORTCUT_SECTIONS, Menu, section_spec, sections_in
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections.errors import decision_error
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    from collections.abc import Iterator

_USER = 'usr_1'
_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_SHELL_PATH = Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'shell.py'


def _chat_components_source(root: Path | None = None) -> str:
    """Исходники секций компонентов чата одним текстом для проверок контракта."""
    base = Path(__file__).resolve().parents[3] if root is None else root
    return '\n'.join(
        path.read_text(encoding='utf-8')
        for path in sorted((base / 'src' / 'ui_reflex' / 'chat').glob('components*.py'))
    )


def _settings_components_source(root: Path | None = None) -> str:
    """Исходники секций настроек одним текстом для проверок контракта."""
    base = Path(__file__).resolve().parents[3] if root is None else root
    return '\n'.join(
        path.read_text(encoding='utf-8')
        for path in sorted((base / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('settings*.py'))
    )


def _shell_components_source(root: Path | None = None) -> str:
    """Исходники секций оболочки одним текстом для проверок контракта."""
    base = Path(__file__).resolve().parents[3] if root is None else root
    return '\n'.join(
        path.read_text(encoding='utf-8')
        for path in sorted((base / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('shell*.py'))
    )


def _shell_ast() -> ast.Module:
    """Разобрать исходник shell: проверки привязаны к функциям, а не к тексту файла."""
    return ast.parse(_shell_components_source())


def _function_def(tree: ast.Module, name: str) -> ast.FunctionDef:
    """Найти определение функции верхнего уровня по имени."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f'нет функции {name} в shell.py')


def _call_keyword(call: ast.Call, name: str) -> ast.expr | None:
    """Вернуть значение именованного аргумента вызова."""
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _iter_components(node: Any) -> Iterator[rx.Component]:
    """Обойти реальное дерево Reflex-компонентов (включая детей списков)."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_components(item)


def _find_component(root: rx.Component, attribute: str) -> rx.Component:
    """Найти компонент по имени в `custom_attrs`; отсутствие — ошибка теста."""
    for node in _iter_components(root):
        if attribute in (getattr(node, 'custom_attrs', {}) or {}):
            return node
    raise AssertionError(f'нет компонента с {attribute}')


def _custom_attr(component: rx.Component, name: str) -> str:
    """JS-выражение `custom_attrs` без обёртки Var."""
    value = (getattr(component, 'custom_attrs', {}) or {}).get(name)
    return str(getattr(value, '_js_expr', value))


def _parent_map(root: rx.Component) -> dict[int, rx.Component]:
    """Карта «id ребёнка → родитель» для проверки цепочки flex-высот."""
    parents: dict[int, rx.Component] = {}
    for parent in _iter_components(root):
        for child in getattr(parent, 'children', []) or []:
            if isinstance(child, rx.Component):
                parents[id(child)] = parent
    return parents


def _style_value(component: rx.Component, key: str) -> Any:
    """Сырое значение style-prop: литерал или Var условного выражения."""
    style = cast('dict[str, Any]', getattr(component, 'style', {}) or {})
    return style.get(key)


def _style_literal(component: rx.Component, key: str) -> Any:
    """Достать литеральное значение style-prop (Reflex оборачивает его в Var)."""
    return getattr(_style_value(component, key), '_var_value', _style_value(component, key))


def _text_binding(component: rx.Component) -> str:
    """JS-выражение state-переменной, к которой привязан текст."""
    children = getattr(component, 'children', []) or []
    if not children:
        return ''
    return str(getattr(getattr(children[0], 'contents', None), '_js_expr', ''))


def _display_at(component: rx.Component, width: str) -> str:
    """Значение `display` на конкретном брейкпоинте (`0px`, `62em`)."""
    display = cast('dict[str, Any]', _style_value(component, 'display'))
    return str(getattr(display[width], '_var_value', ''))


def _aria_current_values(tree: ast.Module) -> list[ast.expr]:
    """Собрать все значения ключа `aria-current` из словарей `custom_attrs`."""
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and key.value == 'aria-current':
                values.append(value)
    return values


#: Поля элемента ленты «группа шагов»: совпадают с `ChatView.timeline`.
_STEPS_FIELDS: dict[str, str] = {
    'kind': 'steps',
    'run_id': 'run-1',
    'summary': 'Поиск в памяти',
    'summary_short': 'Поиск в памяти',
    'severity': 'ok',
    'hidden_label': '',
    'active': '1',
    'single': '0',
    'summary_kind': 'memory',
    'has_details': '1',
    'sample_label': '',
    'problems_note': '',
}


def _steps_item() -> rx.Var[Any]:
    """Элемент ленты «группа шагов»: те же поля, что отдаёт `ChatView.timeline`."""
    return rx.Var.create(_STEPS_FIELDS)


def _steps_item_literal() -> dict[str, str]:
    """Тот же элемент ленты обычным словарём: `rx.cond` выбирает ветку на сборке."""
    return dict(_STEPS_FIELDS)


class _Query:
    """Fake application query."""

    def __init__(self, result: Any) -> None:
        self.result = result

    async def execute(self, **_: Any) -> Any:
        return self.result


class _RaisingQuery:
    """Fake query, который падает."""

    async def execute(self, **_: Any) -> Any:
        raise RuntimeError('db down')


def _proposal() -> Proposal:
    return Proposal(
        proposal_id='p1',
        run_id='r1',
        conversation_id='c1',
        user_id=_USER,
        profile_id=_USER,
        section='mcp_tool',
        before_text='',
        after_text='{"query": "e2e"}',
        rationale='r',
        base_version=1,
        proposal_hash='h1',
        batch_id='b1',
        action_index=0,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _run() -> RunRecord:
    return RunRecord(
        run_id='r1',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.COMPLETED,
        created_at=_NOW,
        finished_at=_NOW,
    )


def _container() -> Any:
    return SimpleNamespace(
        list_pending_proposals_query=_Query((_proposal(),)),
        list_steer_proposals_query=_Query(()),
        list_runs_query=_Query((_run(),)),
        get_run_resume_plan_query=_Query(None),
        list_conversations_query=_Query(
            (
                ConversationRecord(
                    conversation_id='c1',
                    user_id=_USER,
                    thread_id='c1',
                    title='Чат',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
            )
        ),
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=SimpleNamespace(
            execute=lambda: _async_value(
                SimpleNamespace(
                    execution_mode='worker',
                    persistence_backend='postgres',
                    storage_backend='postgres',
                    proposals_backend='postgres',
                    mcp_enabled=True,
                    notifications_enabled=False,
                )
            )
        ),
        persistence_handle=SimpleNamespace(backend=SimpleNamespace(value='postgres')),
        proposals=SimpleNamespace(backend='postgres'),
        list_run_queue_query=_Query(()),
    )


async def _async_value(value: Any) -> Any:
    return value


async def _async_none(*_: Any, **__: Any) -> None:
    return None


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


@pytest.fixture(autouse=True)
def _reset_auth_cache() -> None:
    """Кэш подтверждений сессии модульный — изолируем тесты друг от друга."""
    reset_session_checks()


def _session(role: str = 'user') -> AuthenticatedSessionDTO:
    """DTO проверенной сессии для тестов principal."""
    return AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role=role,
        onboarding_status=OnboardingStatus.ONBOARDED,
    )


def _principal_state(*, token: str = 'tok-1', role: str = 'user') -> PrincipalState:  # noqa: S107 - тестовый токен
    """`PrincipalState` с уже применённым principal (без обращения к БД)."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    state._token = token
    state._apply(_session(role))
    return state


def _use_auth(monkeypatch: pytest.MonkeyPatch, resolve: Any) -> None:
    """Подменить контейнер на fake с нужной проверкой сессии."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolve))
    monkeypatch.setattr('src.ui_reflex.auth.state.get_app_container', lambda: container)


def _follow_port(
    state: ChatState,
    *,
    resolve: Any,
    user_id: str = _USER,
    token: str = 'client-token',  # noqa: S107 - тестовый токен, не секрет
    session_token: str = 'live-token',  # noqa: S107 - тестовый токен, не секрет
) -> _ChatFollowPort:
    """Собрать порт follower'а с fake-сервисом сессий."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolve))
    return _ChatFollowPort(
        state,
        container=container,
        run_id='r1',
        token=token,
        user_id=user_id,
        session_token=session_token,
        page_size=200,
    )


def test_principal_apply_and_clear() -> None:
    """Principal публикует и очищает только проверенные поля."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    principal = AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role='admin',
        onboarding_status=OnboardingStatus.ONBOARDED,
    )

    state._apply(principal)
    assert state.authenticated is True
    assert state.user_id == _USER
    assert state.username == 'alice'

    state._clear()
    assert state.authenticated is False
    assert state.user_id == ''
    assert state._token == ''


async def test_principal_resolve_valid_and_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_resolve` принимает валидную сессию и очищает битую."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    principal = AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
    )
    state._token = 'tok-resolve'  # noqa: S105 - тестовый токен
    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=_async_result(principal)),
    )
    await state._resolve(container)
    assert state.authenticated is True

    container.auth_service.resolve = _async_result(None)
    await state._resolve(container)
    assert state.authenticated is False


def _async_result(value: Any) -> Any:
    async def _resolve(_: str) -> Any:
        return value

    return _resolve


async def test_principal_invalid_session_is_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неизвестный/отозванный токен не оставляет principal."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    state._token = 'tok-invalid'  # noqa: S105 - тестовый токен
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_async_result(None)))

    await state._resolve(container)

    assert state.authenticated is False
    assert state._token == ''


async def test_ensure_valid_caches_successful_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторное событие в окне `SESSION_RECHECK_SECONDS` не ходит в БД."""
    state = _principal_state()
    calls = 0

    async def _resolve(_: str) -> AuthenticatedSessionDTO:
        nonlocal calls
        calls += 1
        return _session()

    _use_auth(monkeypatch, _resolve)

    assert await state.ensure_valid() == _USER
    assert await state.ensure_valid() == _USER
    assert calls == 1


async def test_ensure_valid_clears_revoked_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отозванная сессия закрывает доступ и очищает cookie/роль."""
    state = _principal_state(token='tok-revoked')  # noqa: S106 - тестовый токен

    async def _resolve(_: str) -> None:
        return None

    _use_auth(monkeypatch, _resolve)

    assert await state.ensure_valid() == ''
    assert state.authenticated is False
    assert state._token == ''
    assert state._role == ''


async def test_ensure_valid_tolerates_short_db_outage_then_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой БД не логинит сразу, но после stale-limit доступ закрывается."""
    state = _principal_state()
    now = 1000.0

    async def _ok(_: str) -> AuthenticatedSessionDTO:
        return _session()

    _use_auth(monkeypatch, _ok)
    monkeypatch.setattr('src.application.identity.auth._monotonic', lambda: now)
    assert await state.ensure_valid() == _USER

    async def _fail(_: str) -> None:
        raise RuntimeError('db down')

    _use_auth(monkeypatch, _fail)
    now = 1010.0  # за окном кэша, но внутри stale-limit
    assert await state.ensure_valid() == _USER
    assert state.authenticated is True

    now = 1200.0  # подтвердить не удаётся слишком долго
    assert await state.ensure_valid() == ''
    assert state.authenticated is False


async def test_ensure_valid_resets_when_token_belongs_to_another_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кэш не смешивает identity: токен другого пользователя закрывает доступ."""
    state = _principal_state()
    now = 500.0

    async def _ok(_: str) -> AuthenticatedSessionDTO:
        return _session()

    _use_auth(monkeypatch, _ok)
    monkeypatch.setattr('src.application.identity.auth._monotonic', lambda: now)
    assert await state.ensure_valid() == _USER

    # В браузере сменился владелец токена, локальный снимок остался прежним.
    state.user_id = 'usr_other'
    state.authenticated = True

    assert await state.ensure_valid() == ''
    assert state.authenticated is False


async def test_confirm_session_keeps_entry_updated_by_concurrent_check() -> None:
    """Отставший `None` не удаляет запись, которую параллельная проверка обновила."""
    key = identity_auth._token_key('tok-race')

    async def _resolve(_: str) -> None:
        identity_auth._SESSION_CHECKS[key] = (0.0, _session())

    confirmation = await auth_state.confirm_session(SimpleNamespace(resolve=_resolve), 'tok-race')

    assert confirmation.status == 'revoked'
    assert identity_auth._SESSION_CHECKS.get(key) is not None


async def test_require_role_uses_fresh_session_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Публичный `role` не основание для допуска: роль берётся из свежей сессии."""
    state = _principal_state(role='admin')

    async def _downgraded(_: str) -> AuthenticatedSessionDTO:
        return _session('user')

    _use_auth(monkeypatch, _downgraded)

    assert await state.require_role('admin') is None
    assert state.role == 'user'


async def test_require_role_allows_current_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Актуальная роль из сессии даёт доступ только к своим ролям."""
    state = _principal_state(role='admin')

    async def _admin(_: str) -> AuthenticatedSessionDTO:
        return _session('admin')

    _use_auth(monkeypatch, _admin)

    assert await state.require_role('admin') == _USER
    assert await state.require_role('user') is None


async def test_workspace_load_methods_map_dto(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read-модели workspace заполняются из application-запросов."""
    state = _workspace()
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    container = _container()

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    await state._load_pending(container, user_id=_USER)
    await state._load_runs(container, user_id=_USER)
    await state._load_conversations(container, user_id=_USER)

    assert runs.pending[0]['proposal_id'] == 'p1'
    assert runs.runs[0]['run_id'] == 'r1'
    assert runs.conversations[0]['title'] == 'Чат'


async def test_workspace_load_errors_are_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой одного блока не очищает остальные и даёт notice."""
    state = _workspace()
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    container = _container()
    container.list_pending_proposals_query = _RaisingQuery()

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    await state._load_pending(container, user_id=_USER)
    await state._load_runs(container, user_id=_USER)

    assert runs.pending == []
    assert runs.runs[0]['run_id'] == 'r1'
    assert state.notice


def test_workspace_reset_clears_personal_data() -> None:
    """Смена principal не оставляет персональные данные workspace."""
    state = _workspace()
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.deciding = True
    state.notice = 'чужая ошибка'
    state.user_id = _USER

    state._reset_after_auth()
    runs.reset_content()

    assert state.user_id == ''
    assert state.notice == ''
    assert runs.deciding is False


def test_history_windows_have_explicit_bounds() -> None:
    """Окно истории расширяется до политики запросов, а не молча обрезается."""
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.runs_limit = 100
    runs.conversations_limit = 50

    assert runs.has_more_runs is True
    assert runs.has_more_conversations is True

    runs.runs_limit = 200
    runs.conversations_limit = 200

    assert runs.has_more_runs is False
    assert runs.has_more_conversations is False


def test_workspace_decision_error() -> None:
    """Известный код переводится, неизвестное исключение — безопасный fallback."""
    assert decision_error(InvalidCommandError('Нельзя')) == CATALOGS['ru']['errors.invalid_command']
    assert decision_error(InvalidCommandError('Нельзя'), 'en') == CATALOGS['en']['errors.invalid_command']
    assert 'Не удалось' in decision_error(RuntimeError('secret'))


def test_chat_reset_and_conversations() -> None:
    """ChatState сбрасывает проекцию и читает историю через запрос."""
    state = _chat()
    state._messages = [{'role': 'user', 'text': 'x'}]
    state.active_conversation = 'c1'
    state._reset_after_auth()
    assert state._messages == []
    assert state.active_conversation == ''


async def test_chat_loads_conversations() -> None:
    """История чата маппится в строки сайдбара."""
    state = _chat()
    loaded = await state._load_conversations(_container(), user_id=_USER)
    assert loaded is not None
    assert loaded[0]['conversation_id'] == 'c1'


def test_component_builders_return_reflex_components() -> None:
    """Строители компонентов не требуют запущенного app и возвращают Component."""
    item = {'role': 'user', 'text': 'hi'}
    assert isinstance(_message_bubble(item), rx.Component)
    assert isinstance(_todo_row({'status': 'pending', 'content': 'x'}), rx.Component)
    assert isinstance(
        _conversation_item({'conversation_id': 'c1', 'title': 'T', 'updated_at': '', 'updated_at_iso': ''}),
        rx.Component,
    )
    assert isinstance(
        _approval_card(
            {
                'proposal_id': 'p1',
                'kind': 'mcp_tool',
                'tool': 'mcp__demo__lookup',
                'kind_label': 'вызов внешнего инструмента',
                'base_version': 'v1',
                'rationale': 'r',
                'after_text': '{"query": "x"}',
                'origin_subagent': '',
            }
        ),
        rx.Component,
    )
    assert isinstance(_history_sidebar(), rx.Component)
    assert isinstance(_history_drawer(), rx.Component)
    assert isinstance(welcome_block(), rx.Component)
    assert isinstance(chat_view(), rx.Component)
    assert WELCOME_TITLE != ''
    assert len(WELCOME_STARTERS) == 3


def test_primary_navigation_order_matches_product() -> None:
    """Целевой порядок: Today → Chat → Memory → MCP → Goals; история — отдельной группой."""
    assert sections_in(Menu.PRIMARY) == (
        'today',
        'chat',
        'memory',
        'mcp',
        'goals',
        'research',
    )
    assert sections_in(Menu.SECONDARY) == ('history',)
    # Цифры — стабильные идентификаторы раздела, а не позиция в меню.
    assert [key for key, _ in SHORTCUT_SECTIONS] == ['1', '3', '4', '6', '7', '8']
    assert dict(SHORTCUT_SECTIONS)['4'] == 'chat'


def test_messages_are_backend_only_and_timeline_is_the_wire_view() -> None:
    """Текст ленты уходит клиенту один раз: `timeline`, а не ещё и `messages`.

    Дублирующая переменная отправлялась в каждой дельте целиком; при `_`-префиксе
    Reflex держит её только на сервере для оценок и очереди.
    """
    assert 'timeline' in ChatState.vars
    assert 'messages' not in ChatState.vars
    assert '_messages' not in ChatState.vars


def test_chat_welcome_mode_and_starter_chips() -> None:
    """Welcome показывается только для пустого idle-разговора; чип не отправляет ход."""
    state = _chat()
    assert state.is_welcome is True
    assert state.has_messages is False

    state._messages = [{'role': 'user', 'text': 'x'}]
    assert state.has_messages is True
    assert state.is_welcome is False

    state._messages = []
    state.status = RunStatus.RUNNING.value
    assert state.is_welcome is False
    state.status = 'idle'
    state.activity = [{'row_id': 'r1'}]
    assert state.is_welcome is False
    state.activity = []
    state.approvals = [{'proposal_id': 'p1'}]
    assert state.is_welcome is False
    state.approvals = []

    state.use_starter('plan')
    assert state.selected_agent_id == ''
    assert state.draft == CATALOGS['ru'][STARTER_PROMPT_KEYS['plan']]
    assert state.status == 'idle'


@pytest.mark.parametrize(
    ('scenario_id', 'prompt_key'),
    list(STARTER_PROMPT_KEYS.items()),
)
@pytest.mark.parametrize('locale', ['ru', 'en'])
def test_starter_card_fills_scenario_prompt_without_changing_agent(
    scenario_id: str,
    prompt_key: str,
    locale: str,
) -> None:
    """Клик по подсказке заполняет черновик локализованным промптом сценария."""
    # Arrange
    state = _chat()
    state.locale = locale
    state.selected_agent_id = 'support_assistant'

    # Act
    state.use_starter(scenario_id)

    # Assert
    assert state.draft == CATALOGS[locale][prompt_key]
    assert state.selected_agent_id == 'support_assistant'
    assert state.status == 'idle'


def test_use_starter_unknown_scenario_keeps_draft_and_agent() -> None:
    """Неизвестный сценарий не подменяет черновик и не трогает выбор агента."""
    # Arrange
    state = _chat()
    state.draft = 'старый черновик'
    state.selected_agent_id = 'support_assistant'

    # Act
    result = state.use_starter('unknown')

    # Assert
    assert result is None
    assert state.draft == 'старый черновик'
    assert state.selected_agent_id == 'support_assistant'


def _agent_catalog() -> list[dict[str, str]]:
    """Каталог продуктовых агентов платформы в форме состояния (подписи из спеков)."""
    return [
        {
            'agent_id': 'assistant',
            'label': 'Ассистент',
            'starter_label': 'Разобрать задачу и составить план',
            'starter_message': 'Помоги разобраться с задачей: собери контекст, составь план и предложи первые шаги.',
            'is_default': 'true',
        },
        {
            'agent_id': 'support_assistant',
            'label': 'Поддержка',
            'starter_label': 'Разобраться с ошибкой или вопросом по продукту',
            'starter_message': 'Помоги разобраться: опиши, что произошло, и я проверю справку и последний запуск.',
            'is_default': '',
        },
    ]


def _assistant_option() -> dict[str, str]:
    """Единственный продуктовый агент платформы в форме состояния."""
    return _agent_catalog()[0]


def _future_catalog() -> list[dict[str, str]]:
    """Два варианта платформы для проверки переключателя при расширении каталога."""
    return _agent_catalog()


def test_agent_switcher_shows_only_for_multiple_agents() -> None:
    """Один общий агент не рисует переключатель; несколько вариантов — рисует."""
    # Arrange
    state = _chat()

    # Assert: пустой и единственный каталог скрывают выбор.
    assert state.show_agent_switcher is False
    state.agent_options = [_assistant_option()]
    assert state.show_agent_switcher is False

    # Act
    state.agent_options = _agent_catalog()

    # Assert
    assert state.show_agent_switcher is True


def test_starter_card_keeps_selected_agent_and_fills_prompt() -> None:
    """Клик по карточке заполняет черновик, не переключая выбранного агента."""
    # Arrange
    state = _chat()
    state.agent_options = _agent_catalog()
    state.selected_agent_id = 'support_assistant'

    # Act
    state.use_starter('plan')

    # Assert
    assert state.selected_agent_id == 'support_assistant'
    assert state.draft == CATALOGS['ru'][STARTER_PROMPT_KEYS['plan']]


def test_agent_switcher_changes_turn_modes() -> None:
    """Выбор в переключателе уходит в `modes['agent']`; пустой выбор — серверный дефолт."""
    # Arrange
    state = _chat()
    empty_modes = state._turn_modes()

    # Act
    state.select_agent('support_assistant')

    # Assert
    assert 'agent' not in empty_modes
    assert state._turn_modes()['agent'] == 'support_assistant'


def test_effective_agent_defaults_to_catalog_default() -> None:
    """Подсветка переключателя показывает дефолтного агента до явного выбора."""
    # Arrange
    state = _chat()
    state.agent_options = _agent_catalog()

    # Act
    default_agent = state.effective_agent_id
    state.select_agent('support_assistant')

    # Assert
    assert default_agent == 'assistant'
    assert state.effective_agent_id == 'support_assistant'


async def test_agent_catalog_loads_product_agents_with_ui_labels() -> None:
    """Welcome получает платформенных агентов и их `ui_label` через прикладной запрос."""
    # Arrange
    state = _chat()
    query = ListAgentOptionsQuery(
        options=(
            AgentOption(
                'assistant',
                'Ассистент',
                'Разобрать задачу и составить план',
                'Помоги разобраться с задачей.',
                True,
            ),
            AgentOption('support_assistant', 'Поддержка', 'Разобраться с ошибкой', 'Помоги разобраться.'),
        )
    )

    # Act
    await chat_agents.load_agent_options(state, SimpleNamespace(list_agent_options_query=query))

    # Assert
    assert [option['label'] for option in state.agent_options] == ['Ассистент', 'Поддержка']
    assert state.effective_agent_id == 'assistant'
    assert state.show_agent_switcher is True


async def test_agent_catalog_loads_single_assistant_hides_switcher() -> None:
    """Один общий агент скрывает переключатель на стартовом экране."""
    # Arrange
    state = _chat()
    query = ListAgentOptionsQuery(
        options=(AgentOption('assistant', 'Ассистент', 'Справка', 'Помоги разобраться', True),)
    )

    # Act
    await chat_agents.load_agent_options(state, SimpleNamespace(list_agent_options_query=query))

    # Assert
    assert [option['agent_id'] for option in state.agent_options] == ['assistant']
    assert state.effective_agent_id == 'assistant'
    assert state.show_agent_switcher is False


def test_welcome_starter_tiles_carry_scenario_and_prompt() -> None:
    """Карточки стартового экрана привязаны к сценариям и промптам i18n."""
    # Act
    markup = _markup(welcome_block())
    support_markup = _markup(welcome_block(support=True))

    # Assert
    assert 'show_agent_switcher' in markup
    for _, scenario_id, title_key in WELCOME_STARTERS:
        assert scenario_id in markup
        assert title_key in markup
        prompt_key = STARTER_PROMPT_KEYS[scenario_id]
        assert prompt_key in CATALOGS['ru']
        assert prompt_key in CATALOGS['en']
    assert 'data-starter-scenario' in markup
    assert 'data-starter-scenario' not in support_markup
    assert 'show_agent_switcher' not in support_markup


def test_conversation_title_follows_active_conversation() -> None:
    """Тема шапки — заголовок открытого разговора из списка, без отдельного поля.

    Список перечитывается после приёма хода и удаления, поэтому тема не отстаёт
    от хранилища; у нового чата её нет и шапка берёт название раздела.
    """
    # Arrange
    state = _chat()
    state.conversations = [
        {'conversation_id': 'conv-1', 'title': 'Обсуждение плана'},
        {'conversation_id': 'conv-2', 'title': 'Подбор источников'},
    ]

    # Act / Assert: тема совпадает с открытым разговором.
    state.active_conversation = 'conv-2'
    assert state.conversation_title == 'Подбор источников'

    # Assert: новый чат темы не имеет.
    state.active_conversation = ''
    assert state.conversation_title == ''

    # Assert: чужой идентификатор не подставляет первый попавшийся заголовок.
    state.active_conversation = 'conv-404'
    assert state.conversation_title == ''


def test_chat_panel_owns_scroll_and_keeps_dom_contract() -> None:
    """Один скролл-владелец, док композера и прежние data-селекторы."""
    root = Path(__file__).resolve().parents[3]
    chat_source = _chat_components_source(root)
    composer_source = (root / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')
    shell_source = _shell_components_source(root)

    for marker in ('data-chat-panel', 'data-transcript'):
        assert marker in chat_source
    # Поле ввода и док живут в общем композере: дубля textarea в ленте нет.
    for marker in ('data-composer-dock', 'data-chat-input'):
        assert marker in composer_source
    rewrite_source = (root / 'src' / 'ui_reflex' / 'chat' / 'components_rewrite.py').read_text(encoding='utf-8')
    panel_sections = '\n'.join(
        path.read_text(encoding='utf-8')
        for path in sorted((root / 'src' / 'ui_reflex' / 'chat').glob('components*.py'))
        if path.name != 'components_rewrite.py'
    )
    assert 'rx.text_area(' not in panel_sections
    # Модальный диалог rewrite владеет своим полем, но не композером.
    assert 'rx.text_area(' in rewrite_source
    assert 'data-chat-input' not in rewrite_source
    assert 'data-workspace-scroll' in shell_source
    # Высота ленты больше не фиксирована, а дублирующий заголовок убран.
    assert 'messages_height' not in chat_source
    assert "rx.heading('Ассистент'" not in chat_source
    from src.ui_reflex.chat.components import (  # noqa: PLC0415 - проверка реэкспорта
        _submit_slot as components_submit_slot,
    )

    # Контракт e2e, Alt+M и параметры ответа сохранены общим композером.
    assert 'enter_key_submit=True' in composer_source
    assert "['low', 'medium', 'high']" not in chat_source
    assert 'state.reasoning_labels' in composer_source
    assert 'state.select_reasoning_label' in composer_source
    assert 'state.selected_reasoning_label' in composer_source
    assert '_queue_button' not in composer_source
    assert "'queue'" not in composer_source
    assert components_submit_slot is _submit_slot


def test_shell_and_chat_have_single_scroll_owner() -> None:
    """Definite-height кадр → скролл раздела → транскрипт как единственный скроллер чата."""
    shell = _authenticated_shell()
    scroll = _find_component(shell, 'data-workspace-scroll')
    parents = _parent_map(shell)
    frame = parents[id(scroll)]

    # Кадр раздела получает definite height от `100dvh`-колонки и только клипует.
    assert _style_literal(frame, 'height') == '100%'
    assert _style_literal(frame, 'minHeight') == '0'
    assert _style_literal(frame, 'overflow') == 'hidden'
    assert _style_literal(frame, 'display') == 'flex'
    assert _style_literal(frame, 'flexDirection') == 'column'

    # Регион раздела прокручивается везде, кроме чата: там скроллит транскрипт.
    assert _style_literal(scroll, 'flex') == '1'
    assert _style_literal(scroll, 'minHeight') == '0'
    overflow = _style_value(scroll, 'overflowY')
    expression = getattr(overflow, '_js_expr', '')
    assert '"hidden"' in expression
    assert '"auto"' in expression
    assert 'section' in expression

    chat = chat_view()
    panel = _find_component(chat, 'data-chat-panel')
    assert _style_literal(panel, 'height') == '100%'
    assert _style_literal(panel, 'minHeight') == '0'
    assert _style_literal(panel, 'flex') == '1'

    # Транскрипт — `rx.auto_scroll`: контейнер со `overflow: auto` и нативным
    # прижатием; своего `overflowY` у него нет, как и у панели чата.
    transcript = _find_component(panel, 'data-transcript')
    assert type(transcript).__name__ == 'AutoScroll'
    assert _style_literal(transcript, 'overflow') == 'auto'
    assert _style_literal(transcript, 'flex') == '1'
    assert _style_literal(transcript, 'minHeight') == '0'
    assert _style_value(panel, 'overflowY') is None
    # Лента и кнопка «Вниз» делят flex-колонку: кнопка в отдельной полосе под
    # скроллом, а скроллит по-прежнему только лента.
    chat_parents = _parent_map(chat)
    region = chat_parents[id(transcript)]
    assert _style_literal(region, 'display') == 'flex'
    assert _style_literal(region, 'flexDirection') == 'column'
    assert _style_literal(region, 'flex') == '1'
    assert _style_literal(region, 'minHeight') == '0'
    assert _style_literal(region, 'position') is None
    assert _style_value(region, 'overflowY') is None

    # Композер закреплён в доке и не является потомком скроллящейся ленты.
    dock = _find_component(panel, 'data-composer-dock')
    assert all(node is not dock for node in _iter_components(transcript))


def test_reasoning_levels_match_server_allow_list() -> None:
    """Селектор принимает серверный allowlist; реальные уровни приходят из capability модели."""
    assert set(REASONING_LEVELS) == set(ALLOWED_REASONING_EFFORTS)
    assert {'auto', 'low', 'high'}.issubset(REASONING_LEVELS)
    assert {'none', 'minimal', 'medium', 'xhigh', 'max'}.issubset(REASONING_LEVELS)
    assert set(REASONING_ORDER).issubset(REASONING_LEVELS)


def test_review_is_hidden_and_utility_has_docs() -> None:
    """Проверка — скрытый адресуемый экран; справка и настройки — служебные ссылки."""
    assert 'review' in sections_in(Menu.HIDDEN)
    assert 'goals' in sections_in(Menu.PRIMARY)
    assert sections_in(Menu.UTILITY) == ('docs', 'settings')
    assert 'settings' not in sections_in(Menu.SECONDARY)
    assert CATALOGS['ru']['nav.docs'] == 'Документация'


def test_every_section_has_lucide_icon() -> None:
    """Каждый раздел навигации получает иконку; новый раздел без неё ломает тест."""
    assert all(section_spec(section).icon.strip() for section in SECTIONS)


async def test_sidebar_toggle_and_reset() -> None:
    """Сайдбар развёрнут по умолчанию; смена пользователя возвращает это состояние."""
    state = _workspace()

    assert state.sidebar_open is True
    state.toggle_sidebar()
    assert state.sidebar_open is False
    state.mobile_menu_open = True
    await state.toggle_docs()
    assert state.mobile_menu_open is False
    state.mobile_menu_open = True
    state.close_mobile_menu()
    assert state.mobile_menu_open is False
    state._reset_after_auth()
    assert state.sidebar_open is True
    assert state.mobile_menu_open is False


def test_workspace_shell_keeps_accessibility_and_js_hooks() -> None:
    """Оболочка сохраняет skip-link, область контента и хук ошибки выхода."""
    root = Path(__file__).resolve().parents[3]
    source = _shell_components_source(root)

    for marker in (
        'workspace-main',
        "t('nav.to_content')",
        'logout-error',
        'data-sidebar',
        'data-header',
        'data-sidebar-toggle',
        'aria-current',
        'aria-expanded',
        'data-nav-target',
    ):
        assert marker in source
    assert isinstance(_hidden_nav_targets(), rx.Component)


def test_hidden_nav_targets_close_mobile_menu() -> None:
    """Скрытые SPA-якоря сами закрывают drawer: Alt+1…8 не оставляют шторку.

    Проверка привязана к AST функции `_hidden_nav_targets`: одноимённый
    обработчик у мобильных пунктов навигации не может удовлетворить тест.
    """
    function = _function_def(_shell_ast(), '_hidden_nav_targets')
    links = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'link'
    ]

    assert links, 'в _hidden_nav_targets нет rx.link'
    for link in links:
        on_click = _call_keyword(link, 'on_click')
        assert isinstance(on_click, ast.Attribute), 'у скрытого якоря нет on_click'
        assert isinstance(on_click.value, ast.Name)
        assert on_click.value.id == 'WorkspaceState'
        assert on_click.attr == 'close_mobile_menu'


def test_nav_aria_current_absent_for_inactive_item() -> None:
    """Неактивный пункт получает null, а не строку 'false'.

    Проверяются оба места: пункт сайдбара и аватар профиля. Значение обязано
    быть `rx.cond(..., 'page', None)`, иначе React выведет атрибут с неверным
    значением.
    """
    values = _aria_current_values(_shell_ast())

    assert len(values) == 1, 'ожидался aria-current у пункта навигации'
    for value in values:
        assert isinstance(value, ast.Call)
        assert isinstance(value.func, ast.Attribute)
        assert value.func.attr == 'cond'
        assert len(value.args) == 3
        condition, active_value, inactive_value = value.args
        assert isinstance(condition, ast.Compare)
        assert isinstance(condition.left, ast.Attribute)
        assert condition.left.attr == 'section'
        assert isinstance(active_value, ast.Constant)
        assert active_value.value == 'page'
        assert isinstance(inactive_value, ast.Constant)
        assert inactive_value.value is None
        assert not any(isinstance(node, ast.Constant) and node.value == 'false' for node in ast.walk(value)), (
            'неактивный aria-current не должен быть строкой false'
        )


def test_settings_navigation_has_single_entry_and_explicit_hotkeys() -> None:
    """«Настройки» не дублируются в сайдбаре, а секция клавиш собрана из реестра."""
    root = Path(__file__).resolve().parents[3]
    settings_source = _settings_components_source(root)
    shortcuts_source = (root / 'src' / 'ui_reflex' / 'workspace' / 'shortcuts.py').read_text(encoding='utf-8')

    assert [key for key, _ in SHORTCUT_SECTIONS] == ['1', '3', '4', '6', '7', '8']
    assert {section for _, section in SHORTCUT_SECTIONS} <= set(SECTIONS)
    # Экран читает общий реестр действий, а не перечисляет кейкапы литералами.
    assert 'shortcut_rows' in settings_source
    assert 'Alt+' in shortcuts_source
    # Подпись «цифры могут не совпадать с порядком меню» живёт в каталоге:
    # экран не пересказывает правило литералом.
    assert 'settings.shortcuts_description' in settings_source


def test_retention_text_comes_from_catalog_labels() -> None:
    """Сроки в «Настройках» берутся из метаданных каталога и подписей i18n."""
    assert all(note.label_key in CATALOGS['ru'] for note in RETENTION_NOTES)
    assert all(KEY in CATALOGS['ru'] and KEY in CATALOGS['en'] for KEY in RETENTION_DURATION_KEYS.values())
    assert CATALOGS['ru']['settings.retention_6_months'] == '6 месяцев'
    assert CATALOGS['en']['settings.retention_6_months'] == '6 months'
    root = Path(__file__).resolve().parents[3]
    retention_source = (root / 'src' / 'infrastructure' / 'config' / 'retention.py').read_text(encoding='utf-8')
    assert 'retention_6_months' in retention_source
    settings_source = _settings_components_source(root)
    assert '_retention_summary()' in settings_source
    assert 'RETENTION_NOTES' in settings_source
    assert 'import retention_summary' not in settings_source
    assert '6 месяцев' not in settings_source


def test_composer_is_multiline_with_shift_enter_newline() -> None:
    """Композер — text_area: Enter отправляет, Shift+Enter переносит строку."""
    root = Path(__file__).resolve().parents[3]
    composer_source = (root / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')
    chat_source = _chat_components_source(root)

    assert 'rx.text_area(' in composer_source
    assert 'enter_key_submit=True' in composer_source
    assert "name='prompt'" in composer_source
    assert "t('chat.hotkeys')" in composer_source
    assert "t('chat.hotkeys')" not in chat_source


def test_composer_field_grows_with_text_instead_of_manual_resize() -> None:
    """Ручной resize снят: высоту ведёт скрипт, предел — из конфигурации."""
    # Arrange
    from src.ui_reflex.chat.composer import _composer_field  # noqa: PLC0415 - точечный импорт модуля

    script_path = Path(__file__).resolve().parents[3] / 'assets' / 'composer-autosize.js'

    # Act
    field = _composer_field()
    props = {str(prop) for prop in field.render()['props']}
    script = script_path.read_text(encoding='utf-8')

    # Assert
    assert 'resize:"none"' in props
    assert 'rows:"1"' in props
    assert not any(prop.startswith(('maxHeight', 'max_height')) for prop in props)
    assert _custom_attr(field, 'data-composer-max-rows') == str(COMPONENTS.composer_field_max_rows)
    # Предел строк и переключение прокрутки живут в браузере: сервер не знает
    # фактический line-height поля, поэтому rem-высота здесь не задаётся.
    for marker in ('scrollHeight', 'overflowY', 'data-composer-max-rows', 'lineHeight'):
        assert marker in script, marker


def test_activity_group_swaps_summary_by_breakpoint() -> None:
    """Узкий экран получает короткую сводку, широкий — полную: поле не мёртвое."""
    toggle = _find_component(_steps_group(_steps_item()), 'data-activity')
    rendered: dict[str, rx.Component] = {}
    for child in getattr(toggle, 'children', []):
        if not isinstance(child, rx.Component):
            continue
        binding = _text_binding(child)
        if binding.endswith('["summary_short"]'):
            rendered['short'] = child
        elif binding.endswith('["summary"]'):
            rendered['full'] = child

    assert set(rendered) == {'full', 'short'}
    assert _display_at(rendered['full'], '0px') == 'none'
    assert _display_at(rendered['full'], '62em') == 'block'
    assert _display_at(rendered['short'], '0px') == 'block'
    assert _display_at(rendered['short'], '62em') == 'none'


def test_steps_render_inside_transcript_and_stay_out_of_live_region() -> None:
    """Шаги — часть ленты: они внутри `[data-transcript]`, но не в live-регионе."""
    panel = _find_component(chat_view(), 'data-chat-panel')
    transcript = _find_component(panel, 'data-transcript')
    steps = _find_component(transcript, 'data-activity')
    group = _parent_map(transcript)[id(steps)]

    assert (group.custom_attrs or {}).get('aria-live') == 'off'
    # Композер остаётся вне скролл-владельца: шаги переехали, док — нет.
    dock = _find_component(panel, 'data-composer-dock')
    assert all(node is not dock for node in _iter_components(transcript))


def test_activity_rows_are_addressable_steps() -> None:
    """Каждая строка шага несёт `data-step`; у списка нет второго скролла."""
    bar = _steps_group(_steps_item())

    assert _find_component(bar, 'data-step') is not None
    details = next(
        node for node in _iter_components(bar) if str(getattr(node, 'id', '')).startswith('activity-details-')
    )
    assert _style_literal(details, 'maxHeight') is None
    assert _style_literal(details, 'overflowY') is None
    assert _style_literal(details, 'borderTop') is None


def test_steps_groups_expand_independently_via_native_details() -> None:
    """Раскрытие группы — собственный `<details>`, а не общее серверное поле.

    Две группы в ленте не делят `ActivityUiState.expanded`: каждая раскрывается
    браузером независимо, поэтому второй ход не управляет первой группой.
    """
    groups = [
        _steps_group(rx.Var.create({**_STEPS_FIELDS, 'run_id': run_id, 'active': active}))
        for run_id, active in (('run-1', '0'), ('run-2', '1'))
    ]
    details = [
        next(node for node in _iter_components(group) if getattr(node, 'tag', '') == 'details') for group in groups
    ]

    ids = [str(getattr(node, 'id', '')) for node in details]
    assert len(set(ids)) == 2
    assert 'run-1' in ids[0]
    assert 'run-2' in ids[1]
    for group, node in zip(groups, details, strict=True):
        toggle = _find_component(group, 'data-activity')
        assert getattr(toggle, 'tag', '') == 'summary'
        assert toggle is not node
    source = Path(__file__).resolve().parents[3]
    components = _chat_components_source(source)
    assert 'ActivityUiState.expanded' not in components


def test_transcript_renders_one_timeline_instead_of_two_lists() -> None:
    """Сообщения и шаги идут одним списком: второго foreach по сообщениям нет."""
    root = Path(__file__).resolve().parents[3]
    source = _chat_components_source(root)

    assert 'rx.foreach(state.timeline, lambda item: _timeline_item(item, state=state))' in source
    assert 'rx.foreach(ChatState.messages' not in source
    # Отдельного блока действий под лентой больше нет.
    assert 'rx.cond(ChatState.has_activity, _activity_bar())' not in source


def test_timeline_item_renders_message_or_steps_once() -> None:
    """Элемент ленты — либо пузырь сообщения, либо группа шагов, а не оба сразу."""
    message = _timeline_item(
        {
            'kind': 'message',
            'index': '0',
            'run_id': 'run-1',
            'role': 'user',
            'text': 'привет',
            'caveat': '',
            'rating': '0',
        }
    )
    steps = _timeline_item({**_steps_item_literal(), 'index': ''})

    assert [node for node in _iter_components(message) if (node.custom_attrs or {}).get('data-message')]
    assert all('data-activity' not in (node.custom_attrs or {}) for node in _iter_components(message))
    assert _find_component(steps, 'data-activity') is not None
    assert all('data-message' not in (node.custom_attrs or {}) for node in _iter_components(steps))


def test_chat_timeline_reaches_client_state_without_jumping() -> None:
    """`_sync` публикует ленту, а второй проход не переставляет шаги и ответ."""
    state = _chat()
    view = state._view()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.TOOL_START,
        payload={'call_id': 'c1', 'tool': 'demo_tool', 'scope': 'root', 'attempt': 1, 'affects': 'memory'},
    )
    view.apply(seq=1, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Ответ.'})
    state._sync(view)

    assert [item['kind'] for item in state.timeline] == ['message', 'steps', 'message']

    state._sync(state._view())

    assert [item['kind'] for item in state.timeline] == ['message', 'steps', 'message']
    assert state.timeline[1]['run_id'] == 'run-1'
    # Потоковый текст публикуется отдельно от ленты: дельта не шлёт всю историю.
    assert state.timeline[2]['text'] == ''
    assert state.streaming_text == 'Ответ.'

    state._reset_view()
    assert state.timeline == []
    assert state.streaming_text == ''


def test_composer_dock_is_mobile_safe_full_width() -> None:
    """Композер: ширина 100 %, safe-area и таргет 44 px — без обрезания placeholder.

    `env()` даёт нули на десктопе, поэтому отступы выреза не сдвигают макет, а
    на телефоне поле не уезжает под системную полосу. Ширина колонки равна
    панели: placeholder не обрезается многоточием.
    """
    # Arrange: панель чата и её док; слот действия проверяется отдельно.
    panel = _find_component(chat_view(), 'data-chat-panel')

    # Act: снять разметку дока и слота отправки/остановки.
    dock = _markup(_find_component(panel, 'data-composer-dock'))
    actions = {
        (node.custom_attrs or {}).get('data-action') for node in _iter_components(panel) if (node.custom_attrs or {})
    }
    submit = _markup(_submit_slot())

    # Assert: док во всю ширину, safe-area на трёх сторонах, обе ветки по 44 px.
    assert '["width"] : "100%"' in dock
    for inset in ('safe-area-inset-bottom', 'safe-area-inset-left', 'safe-area-inset-right'):
        assert inset in dock, inset
    assert {'send', 'cancel-run'} <= actions
    assert 'queue' not in actions
    # Две взаимоисключающие ветки одной кнопки: отправка и стоп, обе 44 px.
    assert submit.count('["minWidth"] : "44px"') == 2
    assert submit.count('["minHeight"] : "44px"') == 2
    assert '"data-action":"queue"' not in submit


def test_history_sidebar_hidden_below_105em_breakpoint() -> None:
    """Колонка истории скрыта ниже 105em и видна от порога, условие — снаружи.

    Условие «есть разговоры» держит `rx.cond` в `chat_view`, а не media-ветка:
    вложенный объект breakpoints в css невалиден, и на узком экране колонка
    занимала 260 px. Порог 105em (1680 px) — ширина, где помещаются рейл,
    колонка истории, лента и инспектор.
    """
    # Arrange: колонка со своим breakpoints-стилем.
    sidebar = _history_sidebar()

    # Act: снять display-карту и разметку media-условий.
    display = cast('dict[str, Any]', _style_value(sidebar, 'display'))
    markup = _markup(sidebar)

    # Assert: ниже порога скрыто, от 105em — flex; состояние не вшито в media.
    assert HISTORY_SIDEBAR_BREAKPOINT == '105em'
    assert set(display) == {'0px', '105em'}
    assert _display_at(sidebar, '0px') == 'none'
    assert _display_at(sidebar, '105em') == 'flex'
    assert '["@media screen and (min-width: 105em)"]' in markup
    assert '["display"] : "none"' in markup
    assert '["display"] : "flex"' in markup
    assert 'has_conversations' not in str(display)


def test_composer_has_one_action_slot_and_footer_settings() -> None:
    """Композер: одно поле и единственный слот действия; параметры — в footer.

    Модель и глубина больше не живут в шапке панели: чип «Параметры» стоит в
    нижнем ряду композера рядом с «Контекстом», поэтому док не растёт во вторую
    строку ввода на узком экране.
    """
    panel = _find_component(chat_view(), 'data-chat-panel')
    dock = _find_component(panel, 'data-composer-dock')
    nodes = list(_iter_components(dock))

    assert _find_component(dock, 'data-chat-input') is not None
    assert any('data-composer-settings' in (node.custom_attrs or {}) for node in nodes)
    actions = {
        (node.custom_attrs or {}).get('data-action') for node in nodes if (node.custom_attrs or {}).get('data-action')
    }
    # Ветки взаимоисключающие: отправка/стоп одной кнопки; «в очередь» больше
    # не отдельное действие, а `send-now` принадлежит карточке очереди.
    assert actions == {'send', 'cancel-run', 'send-now'}


def test_model_and_reasoning_live_in_composer_footer() -> None:
    """Параметры ответа доступны из композера, а не из шапки панели."""
    composer = composer_card(dock=True)

    assert _find_component(composer, 'data-composer-settings') is not None
    assert _find_component(composer, 'data-model-select') is not None
    assert _find_component(composer, 'data-reasoning-select') is not None
    assert _find_component(composer, 'data-composer-menu') is not None
    header_nodes = list(_iter_components(_panel_header()))
    assert not any('data-composer-settings' in (node.custom_attrs or {}) for node in header_nodes)


def test_composer_popovers_sit_above_composer_card() -> None:
    """Поповеры параметров и контекста — на слое popover, выше карточки композера."""
    markup = _markup(composer_card(dock=True))

    # Оба меню открываются вверх поверх поля ввода; без явного слоя поле и
    # плейсхолдер рисовались поверх подсказки горячих клавиш.
    assert markup.count('["zIndex"] : 100') >= 2


def test_panel_header_uses_icons_and_has_no_cancel() -> None:
    """Шапка: статус-точка, иконки ссылки и нового чата, отмены больше нет."""
    header = _panel_header()
    nodes = list(_iter_components(header))

    actions = [
        (node.custom_attrs or {}).get('data-action') for node in nodes if (node.custom_attrs or {}).get('data-action')
    ]
    assert 'new-chat' in actions
    assert 'cancel-run' not in actions
    assert _find_component(header, 'data-share-action') is not None
    assert _find_component(header, 'data-status-badge') is not None


def test_panel_header_declares_conversation_topic_as_h1() -> None:
    """Тема разговора — первый уровень рабочего экрана, и он виден.

    В приветствии первый уровень держит стартовый блок, поэтому шапка скрывает
    свой заголовок: два `h1` на одном экране ломают структуру документа.
    """
    # Act
    markup = _markup(_panel_header())

    # Assert: один `h1`, тема разговора и запасное название раздела.
    assert markup.count('as:"h1"') == 1
    assert 'conversation_title' in markup
    assert 'chat.role.assistant' in markup
    assert 'is_welcome' in markup
    assert f'["fontSize"] : "{TYPE.lead}"' in markup


def test_welcome_block_keeps_single_first_level() -> None:
    """Приветствие объявляет первый уровень само: шапка в этом режиме молчит.

    Виджет поддержки — вторая лента на экране, поэтому его заголовок второго
    уровня: два `h1` в одном документе ломают структуру.
    """
    # Act
    markup = _markup(welcome_block())
    support_markup = _markup(welcome_block(support=True))

    # Assert
    assert markup.count('as:"h1"') == 1
    assert support_markup.count('as:"h1"') == 0
    assert support_markup.count('as:"h2"') == 1


def test_assistant_message_has_copy_action() -> None:
    """Копирование ответа — рядом с оценкой и без серверного состояния."""
    bubble = _message_bubble({'role': 'assistant', 'text': 'ответ', 'run_id': 'run-1', 'rating': '0'})
    copy = _find_component(bubble, 'data-answer-action')
    rendered = json.dumps(copy.render(), ensure_ascii=False)

    assert (bubble.custom_attrs or {}).get('data-message') == 'assistant'
    assert 'aria-label' in rendered
    assert 'chat.copy' in rendered
    assert _find_component(bubble, 'data-message-text') is not None


def test_answer_is_a_column_and_question_is_a_toned_bubble() -> None:
    """Ответ — колонка 720 без пузыря; вопрос — справа в тоне `message_user_bg`."""
    answer = _message_bubble({'role': 'assistant', 'text': 'ответ'})
    question = _message_bubble({'role': 'user', 'text': 'вопрос'})
    answer_markup = _markup(answer)
    question_markup = _markup(question)

    # Ответ не имеет собственной заливки и ограничен читательской колонкой.
    assert '720px' in answer_markup
    assert 'var(--sis-message-assistant-bg)' not in answer_markup
    assert 'transparent' in answer_markup
    # Вопрос прижат вправо, окрашен и обведён волоском.
    assert 'var(--sis-message-user-bg)' in question_markup
    assert 'var(--sis-border-default)' in question_markup
    assert 'auto' in question_markup  # margin-left: auto


def test_streaming_attribute_is_scoped_to_the_answer_bubble() -> None:
    """`data-streaming` живёт на пузыре ответа, а не на ленте или обёртке."""

    # Arrange
    def item(streaming: str) -> dict[str, str]:
        return {
            'kind': 'message',
            'index': '1',
            'run_id': 'run-1',
            'role': 'assistant',
            'text': 'ответ',
            'caveat': '',
            'rating': '0',
            'streaming': streaming,
        }

    # Act
    streaming = _timeline_item(item('1'))
    settled = _timeline_item(item(''))

    # Assert: значение — тернарник по признаку проекции, а не константа.
    streaming_expr = _custom_attr(_find_component(streaming, 'data-message'), 'data-streaming')
    settled_expr = _custom_attr(_find_component(settled, 'data-message'), 'data-streaming')
    assert streaming_expr.startswith('(true')
    assert settled_expr.startswith('(false')
    marked = [
        node for node in _iter_components(streaming) if 'data-streaming' in (getattr(node, 'custom_attrs', {}) or {})
    ]
    assert len(marked) == 1


def test_reasoning_block_renders_native_details_for_assistant_message() -> None:
    """Блок рассуждений — нативный `<details>` с подписью и левой полосой."""
    item = {
        'kind': 'message',
        'index': '1',
        'run_id': 'run-1',
        'role': 'assistant',
        'text': 'ответ',
        'caveat': '',
        'rating': '0',
        'streaming': '',
        'reasoning': 'думаю о вопросе',
        'reasoning_collapsed': '0',
    }

    tree = _timeline_item(item)

    reasoning = _find_component(tree, 'data-reasoning')
    assert reasoning is not None
    rendered = _markup(tree)
    assert 'думаю о вопросе' in rendered
    assert 'chat.activity.reasoning' in rendered
    assert '"details"' in rendered
    assert 'open:true' in rendered
    assert 'borderLeft' in rendered
    assert '3px' in rendered


def test_read_only_bubble_has_no_streaming_attribute() -> None:
    """Срез по ссылке не сглаживается: пузырь собирается без attrs."""
    shared = block_message_bubble({'role': 'assistant', 'text': 'ответ'})

    assert 'data-streaming' not in (getattr(shared, 'custom_attrs', {}) or {})


def test_transcript_stops_announcing_while_answer_streams() -> None:
    """Поток молчит для скринридера: значимые шаги озвучивает announcer."""
    transcript = _find_component(chat_view(), 'data-transcript')
    props = [str(prop) for prop in transcript.render().get('props', [])]
    live = next(prop for prop in props if prop.startswith('"aria-live"'))

    assert 'is_busy' in live
    assert '"off"' in live
    assert '"polite"' in live


def test_transcript_has_single_hitl_surface_without_answer_artifact() -> None:
    """Решение HITL показывает только док карточек, а не второй артефакт в ленте."""
    root = Path(__file__).resolve().parents[3]
    source = _chat_components_source(root)
    panel = _find_component(chat_view(), 'data-chat-panel')
    transcript = _find_component(panel, 'data-transcript')

    assert '_answer_artifact' not in source
    assert 'state.approvals[0]' not in source
    assert all((node.custom_attrs or {}).get('data-answer-artifact') != 'true' for node in _iter_components(transcript))


def test_approval_card_links_to_review_screen() -> None:
    """Единственная поверхность решения ведёт на адресуемый экран `/review/<id>`."""
    item = {
        'proposal_id': 'p1',
        'kind': 'mcp_tool',
        'tool': 'mcp__demo__lookup',
        'kind_label': 'вызов внешнего инструмента',
        'section': 'mcp_tool',
        'base_version': 'v1',
        'rationale': 'r',
        'before_text': '',
        'after_text': '{"query": "x"}',
        'origin_subagent': '',
    }
    card = _approval_card(item, state=ChatState)
    markup = _markup(card)

    assert '/review/p1' in markup
    assert 'chat.approval.review' in markup


def test_approval_receipt_row_marks_decision_tone() -> None:
    """Журнальная квитанция — компактная строка с тоном исхода решения."""
    row = _approval_receipt({'label': 'Решение: подтверждено (1)', 'tone': 'approved', 'receipt_id': 'r1:p1'})

    assert (row.custom_attrs or {}).get('data-approval-receipt') == 'r1:p1'


def test_tool_preview_has_no_own_scroll() -> None:
    """Аргументы и результат не создают второй скролл: только текст в шаге."""
    rendered = json.dumps(
        tool_preview_sections(
            {
                'args_preview': '{"query": "x"}',
                'result_preview': 'ok',
                'args_truncated': '0',
                'result_truncated': '0',
            }
        ).render(),
        ensure_ascii=False,
    )

    assert '260px' not in rendered
    assert '"overflow": "auto"' not in rendered
    assert 'chat.tool_preview.untrusted' in rendered


def test_avatar_initials_have_placeholder() -> None:
    """Аватар не остаётся пустым кругом, когда имя ещё не пришло."""
    principal = PrincipalState(_reflex_internal_init=True, init_substates=False)

    assert principal.avatar_initials == '?'
    principal.username = 'usr_admin'
    assert principal.avatar_initials == 'US'


async def test_workspace_docs_read_pages_from_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Страницы и текст читаются из каталога справки, путь вне его отклоняется."""
    state = DocsState(_reflex_internal_init=True, init_substates=False)
    docs = tmp_path / 'docs'
    (docs / 'arch').mkdir(parents=True)
    (docs / 'README.md').write_text('# Справка\n\nВводная.\n', encoding='utf-8')
    (docs / 'arch' / '01-core.md').write_text('# Ядро\n\nТекст.\n', encoding='utf-8')
    service = UserDocsService(FileDocsCatalog(root=docs))
    monkeypatch.setattr(
        'src.ui_reflex.workspace.docs_state.get_app_container',
        lambda: SimpleNamespace(user_docs_service=service),
    )

    await state.load_documents()
    assert state.has_docs is True
    assert [entry['path'] for entry in state.docs] == ['README.md', 'arch/01-core.md']
    assert state.docs[1]['group'] == 'arch'

    await state.open_doc('arch/01-core.md')
    assert state.has_docs_document is True
    assert state.docs_title == 'Ядро'
    assert 'Текст.' in state.docs_body
    assert state.docs_notice == ''

    await state.open_doc('../AGENTS.md')
    assert state.has_docs_document is False
    assert 'недоступен' in state.docs_notice

    await state.close_doc()
    assert state.docs_selected == ''
    assert state.docs_notice == ''


async def test_workspace_docs_notice_without_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустая справка объясняется, а не оставляет раздел молча пустым."""
    state = DocsState(_reflex_internal_init=True, init_substates=False)

    class _EmptyDocs:
        def load_documents(self) -> list[dict[str, str]]:
            return []

    monkeypatch.setattr(
        'src.ui_reflex.workspace.docs_state.get_app_container',
        lambda: SimpleNamespace(user_docs_service=_EmptyDocs()),
    )

    await state.load_documents()

    assert state.has_docs is False
    assert state.docs_notice


def test_workspace_reset_clears_docs_state() -> None:
    """Смена пользователя не оставляет открытый документ от прошлой сессии."""
    state = DocsState(_reflex_internal_init=True, init_substates=False)
    state.docs = [{'group': '', 'label': 'x', 'path': 'x.md', 'summary': ''}]
    state.docs_selected = 'x.md'
    state.docs_title = 'X'
    state.docs_body = '# X'
    state.docs_notice = 'n'

    state.reset_content()

    assert state.docs == []
    assert state.docs_selected == ''
    assert state.docs_title == ''
    assert state.docs_body == ''
    assert state.docs_notice == ''


def test_workspace_component_builders_return_components() -> None:
    """Все основные окна workspace собираются без обращения к БД."""
    assert isinstance(_today_content(), rx.Component)
    assert isinstance(_history_content(), rx.Component)
    assert isinstance(_settings_content(), rx.Component)
    assert isinstance(_docs_content(), rx.Component)
    assert isinstance(_doc_row({'group': 'arch', 'label': 'core', 'path': 'arch/core.md'}), rx.Component)
    assert isinstance(_login_page(), rx.Component)
    assert isinstance(_header(), rx.Component)
    assert isinstance(_sidebar(), rx.Component)
    assert isinstance(_notice(), rx.Component)
    assert isinstance(_empty_state('t', 'x'), rx.Component)
    assert isinstance(_kv('k', 'v'), rx.Component)
    assert isinstance(
        _queue_card(
            {
                'proposal_id': 'p1',
                'kind': 'mcp_tool',
                'tool': 'mcp__demo__lookup',
                'kind_label': 'вызов внешнего инструмента',
                'base_version': 'v1',
                'rationale': 'r',
                'after_text': '{"query": "x"}',
                'issue_title': '',
                'issue_repo': '',
                'issue_labels': '',
                'conversation_id': 'c1',
                'run_id': 'r1',
                'created_at': '',
                'created_at_iso': '',
                'origin_subagent': '',
            }
        ),
        rx.Component,
    )
    assert isinstance(
        _run_row(
            {
                'run_id': 'r1',
                'run_id_short': 'r1',
                'conversation_id': 'c1',
                'conversation_title': 'Разбор задачи',
                'agent_id': 'a',
                'status': 'completed',
                'status_label': 'завершён',
                'status_tone': 'success',
                'created_at': '',
                'created_at_iso': '',
                'finished_at': '',
                'finished_at_iso': '',
                'is_active': '0',
                'needs_resume': '0',
                'detail': '',
            }
        ),
        rx.Component,
    )
    assert isinstance(workspace_content(), rx.Component)
    assert isinstance(workspace_page(), rx.Component)


def test_visible_dates_keep_full_title_and_metrics() -> None:
    """Дата на «Сегодня» и в «Истории» — момент с годом и UTC.

    Короткая серверная строка в `title` не отвечала на вопрос «какой это год и
    пояс», а кегль и табличные цифры отличали дату от подписи. Проверка идёт по
    отрендеренным props: видимое значение приходит из момента, а не из строки.
    """
    # Arrange: карточки и строки в том виде, в каком их отдаёт проекция.
    queue_item = {
        'proposal_id': 'p1',
        'kind': 'mcp_tool',
        'tool': 'mcp__demo__lookup',
        'kind_label': 'вызов внешнего инструмента',
        'base_version': 'v1',
        'rationale': 'r',
        'after_text': '{"query": "x"}',
        'issue_title': '',
        'issue_repo': '',
        'issue_labels': '',
        'conversation_id': 'c1',
        'run_id': 'r1',
        'created_at': '15.11 06:30',
        'created_at_iso': '2026-11-15T06:30:00+00:00',
        'origin_subagent': '',
    }

    # Act: отрисовать места, где дата видна пользователю.
    markups = [_markup(component) for component in (_queue_card(queue_item), _today_run_row(_run_item()))]

    # Assert: на каждом экране полный `title` и одинаковые метрики даты.
    for markup in markups:
        assert 'titleFormat:"D MMMM YYYY, HH:mm [UTC]"' in markup
        assert 'fontVariantNumeric' in markup
        assert '"nowrap"' in markup
        assert '15.11 06:30' not in markup


def test_chat_status_and_new_chat() -> None:
    """Статусные vars и новый чат очищают проекцию."""
    state = _chat()
    state.status = RunStatus.RUNNING.value
    # Без живого запуска остаточный статус не блокирует ввод.
    assert state.is_busy is False
    state._run_id = 'r1'
    assert state.is_busy is True
    assert state.status_label
    state._messages = [{'role': 'user', 'text': 'x'}]
    state.status = 'idle'
    state.new_chat()
    assert state._messages == []
    assert state.active_conversation == ''


async def test_chat_guard_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустые/неавторизованные ветки не трогают БД."""
    state = _chat()

    async def _none(_: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _none)
    async for _ in state.send({}):
        pass
    async for _ in state.decide('p1', 'approve'):
        pass
    async for _ in state.open_conversation(''):
        pass
    await state.cancel_run()
    state._ensure_conversation()
    assert state._conversation_id


async def test_chat_principal_and_conversation_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Principal читается из PrincipalState, история маппится в строки."""
    state = _chat()

    async def _ensure_valid() -> str:
        return _USER

    async def _get_state(self: Any, _: Any) -> Any:
        return SimpleNamespace(ensure_valid=_ensure_valid)

    monkeypatch.setattr(ChatState, 'get_state', _get_state)
    assert await state._principal() == _USER
    assert await state._load_conversations(_container(), user_id=_USER) is not None


async def test_workspace_runtime_and_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workspace показывает backend-режимы и проверенный principal."""
    state = _workspace()
    notifications = SimpleNamespace()

    async def _ensure_valid() -> str:
        return _USER

    async def _get_state(self: Any, cls: Any) -> Any:
        if cls is NotificationsState:
            return notifications
        return SimpleNamespace(ensure_valid=_ensure_valid)

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    await state._sync_runtime(_container())
    assert state.execution_mode == 'worker'
    assert state.persistence_backend == 'postgres'


async def test_workspace_navigation_opens_live_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие раздела переключает состояние и не тянет несуществующие экраны."""
    state = _workspace()
    container = _container()

    async def _principal(_: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    await state.open_section('memory')
    assert state.section == 'memory'
    await state.refresh()
    assert state.section == 'memory'
    await state.open_section('nope')
    assert state.section == 'memory'


async def test_workspace_decide_and_retry_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибки решения/resume не покидают UI и дают notice."""
    state = _workspace()
    container = _container()

    async def _principal(_: Any) -> str:
        return _USER

    async def _fail(**_: Any) -> Any:
        raise InvalidCommandError('Нельзя')

    async def _none(**_: Any) -> Any:
        return None

    container.resolve_approval_use_case = SimpleNamespace(execute=_fail)
    container.get_run_resume_plan_query = SimpleNamespace(execute=_none)
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop_async)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    async for _ in state.decide('p1', 'approve'):
        pass
    assert state.notice != ''
    async for _ in state.retry_resume('r1'):
        pass
    assert state.notice != ''


async def _noop_async(*_: Any, **__: Any) -> None:
    return None


async def test_principal_login_calls_http_route_not_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вход уходит в HTTP-роут: токен не появляется в state и не идёт в дельту."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)

    def _container() -> Any:
        raise AssertionError('state не должен сам обращаться к auth_service при входе')

    monkeypatch.setattr('src.ui_reflex.auth.state.get_app_container', _container)

    event = state.login({'username': 'alice', 'password': 'secret-pass'})
    script = str(getattr(event, 'javascript_code', event))

    assert '/auth/login' in script
    assert 'window.location.reload' in script
    assert state.authenticated is False
    assert state._token == ''


async def test_principal_login_validates_empty_input() -> None:
    """Пустые поля не запускают HTTP-запрос."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)

    assert state.login({}) is None
    assert state.login_error


def _route_state(params: dict[str, str]) -> PrincipalState:
    """Состояние с query-параметрами страницы (одна карточка на всех маршрутах)."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    state.router = RouterData(_page=PageData(params=params))
    return state


def test_route_params_open_reset_ticket_and_keep_safe_next() -> None:
    """Ссылка из письма открывает reset, а `?next=` остаётся относительным."""
    state = _route_state({'mode': 'reset', 'token': 'tok-reset', 'next': '/today'})

    state._apply_route_params()

    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is True
    assert state._reset_token == 'tok-reset'  # noqa: S105 - тестовый токен
    assert state.next_url == '/today'


def test_route_params_reject_open_redirect_and_absent_token() -> None:
    """Внешний `next` отбрасывается, режим без токена не включает reset-форму."""
    state = _route_state({'mode': 'reset', 'next': 'https://evil.example/path'})

    state._apply_route_params()

    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is False
    assert state.next_url == ''


def test_open_auth_mode_switches_and_clears_messages() -> None:
    """Переключение режима без смены URL сбрасывает прошлые сообщения."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    state.login_error = 'Пароли не совпадают.'
    state.auth_notice = 'Письмо отправлено'

    state.open_auth_mode('forgot')

    assert state.auth_mode == 'forgot'
    assert state.login_error == ''
    assert state.auth_notice == ''
    state.open_auth_mode('unknown')
    assert state.auth_mode == 'forgot'


async def test_principal_logout_calls_route_without_false_clear() -> None:
    """Выход не объявляет себя завершённым до ответа сервера."""
    state = PrincipalState(_reflex_internal_init=True, init_substates=False)
    state._token = 'tok-logout'  # noqa: S105 - тестовый токен
    state._apply(_session())

    event = state.logout()
    script = str(getattr(event, 'javascript_code', event))

    assert '/auth/logout' in script
    # Состояние очистит reload после успешного ответа; при ошибке пользователь
    # остаётся в системе и видит причину, а не ложный выход.
    assert state.authenticated is True
    assert state._token == 'tok-logout'  # noqa: S105 - тестовый токен


async def test_workspace_decide_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешное решение обновляет notice и не падает без resume."""
    state = _workspace()
    container = _container()

    async def _principal(_: Any) -> str:
        return _USER

    async def _resolve(**_: Any) -> Any:
        return SimpleNamespace(
            status_message='chat.approval.receipt_tool_applied',
            resume_decisions=(),
            proposal=SimpleNamespace(run_id='r1', conversation_id='c1'),
        )

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    container.resolve_approval_use_case = SimpleNamespace(execute=_resolve)
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    async for _ in state.decide('p1', 'approve'):
        pass
    assert state.notice == (
        f'{resolve("chat.approval.receipt_tool_applied", "ru")} {resolve("chat.approval.receipt_pending", "ru")}'
    )


async def test_chat_send_success_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешный ход выставляет run и сообщение; отмена очищает run."""
    state = _chat()
    record = SimpleNamespace(run_id='r1')
    container = _container()
    container.accept_turn_use_case = SimpleNamespace(execute=_async_result(record))
    container.list_conversations_query = _Query(())

    async def _principal(_: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop)
    state.connection_status = 'detached'
    state._detached_notice = True

    events = [event async for event in state.send({'prompt': 'hello'})]
    assert state._run_id == 'r1'
    assert state._messages[0]['text'] == 'hello'
    assert state.connection_status == 'connected'
    assert state._detached_notice is False
    assert events

    container.cancel_run_use_case = SimpleNamespace(execute=_async_result(SimpleNamespace(status=RunStatus.CANCELLED)))
    await state.cancel_run()
    assert state._run_id == ''


async def test_workspace_open_conversation_and_run() -> None:
    """Навигационные события переводят workspace в чат."""
    state = _workspace()
    assert [event async for event in state.open_conversation('c1')]
    assert state.section == 'chat'
    assert [event async for event in state.open_run('c1')]


async def test_chat_open_conversation_hydrates_last_completed_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """После reload шаги последнего завершённого хода восстанавливаются из журнала."""
    # Arrange: история с завершённым ходом и его события в журнале запуска.
    state = _chat()
    conversation = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    page = ConversationPage(
        conversation=conversation,
        messages=(
            MessageRecord(
                conversation_id='c1',
                message_id='m1',
                run_id='r1',
                role='user',
                content='вопрос',
                seq=1,
            ),
            MessageRecord(
                conversation_id='c1',
                message_id='m2',
                run_id='r1',
                role='assistant',
                content='ответ',
                seq=2,
            ),
        ),
    )
    events = (
        RunEventRecord(
            run_id='r1',
            seq=0,
            event_id='e1',
            kind=EventKind.TOOL_START,
            payload={'call_id': 'c1', 'tool': 'search_memory', 'scope': 'root', 'attempt': 1, 'affects': 'memory'},
        ),
        RunEventRecord(
            run_id='r1',
            seq=1,
            event_id='e2',
            kind=EventKind.TOOL_RESULT,
            payload={
                'call_id': 'c1',
                'tool': 'search_memory',
                'scope': 'root',
                'attempt': 1,
                'outcome': 'ok',
                'duration_ms': 400,
                'error_code': '',
                'retry': 'none',
                'affects': 'memory',
            },
        ),
    )
    snapshot = RunSnapshot(
        run=RunRecord(
            run_id='r1',
            conversation_id='c1',
            thread_id='c1',
            user_id=_USER,
            agent_id='agent',
            status=RunStatus.COMPLETED,
            created_at=_NOW,
            finished_at=_NOW,
            last_seq=1,
        ),
        events=events,
        next_seq=1,
    )
    container = _container()
    container.get_conversation_page_query = _Query(page)
    container.get_conversation_run_query = _Query(ConversationRunState())
    container.get_run_snapshot_query = _Query(snapshot)

    async def _principal(_: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop)

    # Act
    events_out = [event async for event in state._open_conversation('c1', force=False)]

    # Assert: группа стоит перед своим ответом и несёт строки завершённого хода.
    timeline = state.timeline
    assert [item['kind'] for item in timeline] == ['message', 'steps', 'message']
    steps = timeline[1]
    assert steps['run_id'] == 'r1'
    assert steps['active'] == '0'
    assert state.activity_groups['r1'][0]['row_id'] == 'c1'
    assert state.activity_groups['r1'][0]['status'] == 'ok'
    assert len(events_out) == 1
    assert 'watch_conversation' in str(events_out[0])


async def test_hydrate_step_group_degrades_when_projection_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой сборки группы не роняет чат: пустая группа и WARNING."""
    # Arrange: журнал читается, но проекционная сборка падает.
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state._conversation_id = 'c1'
    snapshot = RunSnapshot(
        run=RunRecord(
            run_id='r1',
            conversation_id='c1',
            thread_id='c1',
            user_id=_USER,
            agent_id='agent',
            status=RunStatus.COMPLETED,
            last_seq=-1,
        ),
        events=(),
        next_seq=-1,
    )
    container = SimpleNamespace(get_run_snapshot_query=_Query(snapshot))

    def _boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError('projection down')

    monkeypatch.setattr('src.ui_reflex.chat.state.activity_group_from_events', _boom)

    # Act
    group = await state._hydrate_step_group(container, user_id=_USER, run_id='r1')

    # Assert
    assert group is None
    records = [
        item for item in _parse_json_lines(buf) if item['message'] == 'reflex: шаги завершённого хода не восстановлены'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['error_type'] == 'RuntimeError'
    assert records[0]['run_id'] == 'r1'


def test_open_conversation_publishes_activity_groups_before_timeline() -> None:
    """Лента ссылается на `activity_groups[run_id]`: карта публикуется раньше.

    Порядок — контракт публичного состояния: клиент не должен получить группу
    в `timeline`, пока строки ещё не пришли. Проверка по AST устойчива к
    перестановке соседних присваиваний, но падает, если `timeline` вернуть
    раньше карты.
    """
    source = textwrap.dedent(inspect.getsource(ChatState._open_conversation))
    assigned: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == 'self':
            assigned.append((node.lineno, target.attr))
    names = [name for _, name in sorted(assigned)]

    assert names.index('activity_groups') < names.index('timeline')


def test_last_completed_run_id_skips_active_run() -> None:
    """Гидратация берёт ответ прошлого хода, а не активный запуск."""
    messages = [
        SimpleNamespace(run_id='r1', role='user'),
        SimpleNamespace(run_id='r1', role='assistant'),
        SimpleNamespace(run_id='r2', role='user'),
    ]

    assert _last_completed_run_id(messages, active_run_id='r2') == 'r1'
    assert _last_completed_run_id(messages, active_run_id='') == 'r1'


async def test_chat_open_conversation_loads_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие разговора загружает сообщения и не требует активного run."""
    state = _chat()
    conversation = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    page = ConversationPage(
        conversation=conversation,
        messages=(),
    )
    container = _container()
    container.get_conversation_page_query = _Query(page)
    container.get_conversation_run_query = _Query(ConversationRunState())

    async def _principal(_: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop)
    state._conversation_id = 'c1'
    state._thread_id = 'c1'

    events = [event async for event in state._open_conversation('c1', force=False)]
    assert state.active_conversation == 'c1'
    # Разговор без активного запуска всё равно открыт для синхронизации.
    assert len(events) == 1
    assert 'watch_conversation' in str(events[0])


async def test_memory_state_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обработчики памяти вызывают фасад и куратора, обновляя JSON-состояние."""
    state = MemoryState(_reflex_internal_init=True, init_substates=False)
    facade = FakeMemoryFacade()
    request_use_case = FakeCurationRequestUseCase(outcome='queued', status='pending')
    status_query = FakeCurationStatusQuery(status='running')
    container = make_container(facade=facade, request_use_case=request_use_case, status_query=status_query)

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return _USER

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.memory_state.get_app_container', lambda: container)
    state.memory_loaded = True
    state.memory_enabled = True
    state.memory_curator_enabled = True
    state.memory_active_revision = 2

    async for _ in state.open_memory_tab('history'):
        pass
    assert state.memory_tab == 'history'
    assert state.memory_history_loaded is True
    assert [item['revision_id'] for item in state.memory_history] == ['2', '1']

    await state.set_memory_read_paused(True)
    assert state.memory_read_paused is True
    assert state.memory_notice == 'Настройки сохранены.'

    await state.select_memory_revision('2')
    assert state.memory_selected_revision == 2
    assert state.memory_diff_can_restore is False
    assert state.memory_diff

    async for _ in state.request_memory_curation():
        pass
    assert request_use_case.calls == [_USER]
    assert state.memory_curation_status == 'pending'
    assert state.memory_curation_polling is True
    assert 'очередь' in state.memory_notice

    async for _ in state.forget_all_memory():
        pass
    assert 'forget_all' in [name for name, _ in facade.calls]
    assert state.memory_notice == 'Память очищена.'


def test_app_registers_workspace_routes() -> None:
    """Импорт app регистрирует страницы workspace."""
    from src.ui_reflex import app as app_module  # noqa: PLC0415 - проверяем импорт приложения

    assert app_module.app is not None
    assert len(app_module.app._page_routes) >= 6


@pytest.mark.parametrize(
    ('status', 'payload', 'expected_notice', 'expected_kind'),
    [
        pytest.param(
            RunStatus.FAILED,
            {'status': 'failed', 'error': {'code': 'internal', 'message': 'Сбой провайдера.'}},
            CATALOGS['ru']['errors.internal'],
            'error',
            id='failed',
        ),
        pytest.param(
            RunStatus.CANCELLED,
            {'status': 'cancelled'},
            'Остановлено.',
            'info',
            id='cancelled',
        ),
        pytest.param(
            RunStatus.DEGRADED,
            {'status': 'degraded', 'degraded_reason': 'token_budget'},
            'Ответ неполный',
            'info',
            id='degraded',
        ),
    ],
)
async def test_chat_open_conversation_restores_terminal_status(
    monkeypatch: pytest.MonkeyPatch,
    status: RunStatus,
    payload: dict[str, Any],
    expected_notice: str,
    expected_kind: str,
) -> None:
    """Reload терминального запуска показывает фактический статус и причину.

    `GetActiveRunQuery` такие запуски не видит, поэтому до правки экран
    выглядел простаивающим («готов»), а причина исхода терялась.
    """
    # Arrange
    state = _chat()
    conversation = ConversationRecord(
        conversation_id='c1', user_id=_USER, thread_id='c1', title='Чат', created_at=_NOW, updated_at=_NOW
    )
    run = RunRecord(
        run_id='r-failed',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=status,
        error_message=payload.get('error', {}).get('message'),
        created_at=_NOW,
    )
    event = RunEventRecord(run_id='r-failed', seq=0, event_id='e-1', kind=EventKind.RUN_TERMINAL, payload=payload)
    container = _container()
    container.get_conversation_page_query = _Query(ConversationPage(conversation=conversation, messages=()))
    container.get_conversation_run_query = _Query(ConversationRunState(terminal=TerminalRun(run=run, event=event)))

    async def _principal(_: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop)

    # Act
    events = [item async for item in state._open_conversation('c1', force=False)]

    # Assert
    assert state.status == status.value
    assert state.notice_kind == expected_kind
    assert expected_notice in state.notice
    assert 'Сбой провайдера.' not in state.notice
    assert state._run_id == 'r-failed'
    assert state.can_cancel is False
    assert len(events) == 1
    assert 'watch_conversation' in str(events[0])


async def test_chat_open_conversation_with_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Активный run восстанавливает события и запускает follower."""
    state = _chat()
    conversation = ConversationRecord(
        conversation_id='c1', user_id=_USER, thread_id='c1', title='Чат', created_at=_NOW, updated_at=_NOW
    )
    run = RunRecord(
        run_id='r1',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.RUNNING,
        created_at=_NOW,
    )
    factory = EventFactory(run_id='r1', conversation_id='c1')
    event = RunEventRecord.from_envelope(factory.emit(EventKind.MESSAGE_FINAL, {'text': 'Ответ'}))
    snapshot = RunSnapshot(run=run, events=(event,), next_seq=event.seq)
    container = _container()
    container.get_conversation_page_query = _Query(ConversationPage(conversation=conversation, messages=()))
    container.get_conversation_run_query = _Query(ConversationRunState(active=snapshot))
    container.get_proposals_query = _Query(())

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [item async for item in state._open_conversation('c1', force=False)]
    assert state._run_id == 'r1'
    assert state._messages[-1]['text'] == 'Ответ'
    assert events


def test_composer_has_single_submit_action_and_outbox() -> None:
    """Во время запуска главная кнопка единственная, а очередь видна над полем."""
    submit = _markup(_submit_slot())
    card = _markup(composer_card(dock=True))

    assert '"data-action":"send"' in submit
    assert '"data-action":"cancel-run"' in submit
    assert '"data-action":"queue"' not in submit
    assert 'shows_stop_control' in submit
    assert 'can_submit_draft' in submit
    assert 'chat.queue' in submit
    assert '"data-outbox":"true"' in card
    # Доставка одна на всю очередь: несколько кнопок обещали бы адресную отправку.
    assert card.count('"data-action":"send-now"') == 1


def test_compact_composer_keeps_chips_as_icons() -> None:
    """Виджет поддержки узкий: подписи чипов скрыты, имя остаётся в `aria-label`."""
    compact = _find_component(composer_card(dock=True, compact=True), 'data-composer-context')
    normal = _find_component(composer_card(dock=True), 'data-composer-context')

    def _labels(node: Any) -> list[Any]:
        return [item for item in _iter_components(node) if type(item).__name__ == 'Text']

    assert _labels(normal), 'обычный композер показывает подпись чипа'
    assert _labels(compact) == [], 'компактный композер оставляет только иконку'
    assert _custom_attr(compact, 'aria-label') != ''


async def test_on_load_refreshes_catalog_for_live_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """SPA-переход в открытый разговор не мешает перечитать каталог моделей.

    Провайдера могли добавить в настройках, пока лента живая: старый каталог
    оставил бы селектор без новой модели до конца запуска.
    """
    # Arrange
    state = _chat()
    calls: list[str] = []

    async def _principal(self: Any) -> str:
        return 'usr_1'

    async def _load(view: Any, container: Any, *, user_id: str, locale: str = 'ru') -> None:
        del view, container, locale
        calls.append(user_id)

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_keeps_live_view', lambda self, conversation_id: True)
    monkeypatch.setattr(
        ChatState,
        'router',
        property(lambda self: SimpleNamespace(page=SimpleNamespace(params={'conversation_id': 'c-live'}))),
    )
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_models.load_model_options', _load)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', object)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', object)

    # Act
    events = [event async for event in state.on_load()]

    # Assert
    assert len(events) == 1
    assert 'watch_conversation' in str(events[0])
    assert calls == ['usr_1']


async def test_on_load_loads_model_catalog_on_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Сегодня» рендерит тот же композер: каталог моделей грузится и там.

    Каталог читался только на маршруте чата, поэтому селектор моделей в
    композере стартового экрана оставался пустым.
    """
    # Arrange
    state = _chat()
    calls: list[str] = []

    async def _principal(self: Any) -> str:
        return 'usr_1'

    async def _load(view: Any, container: Any, *, user_id: str, locale: str = 'ru') -> None:
        del view, container, locale
        calls.append(user_id)

    async def _load_conversations(self: Any, container: Any, *, user_id: str) -> list[dict[str, str]] | None:
        raise AssertionError('список разговоров остаётся принадлежностью чата')

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(
        ChatState,
        'router',
        property(lambda self: SimpleNamespace(page=SimpleNamespace(path='/today', params={}))),
    )
    monkeypatch.setattr('src.ui_reflex.chat.state.chat_models.load_model_options', _load)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', _container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', _container)
    monkeypatch.setattr(ChatState, '_load_conversations', _load_conversations)

    # Act
    events = [event async for event in state.on_load()]

    # Assert
    assert events == []
    assert calls == ['usr_1']


async def test_send_while_busy_queues_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пока агент работает, отправка ставит сообщение в очередь, а не молчит."""
    state = _chat()
    state.status = RunStatus.RUNNING.value
    state._run_id = 'r1'
    state._conversation_id = 'c1'
    state.draft = 'уточнение'
    container = _container()
    captured: dict[str, Any] = {}

    async def _enqueue(command: Any) -> Any:
        captured['command'] = command
        return SimpleNamespace(kind='queued', queued=SimpleNamespace(message_id='m1', content=command.content))

    async def _unexpected(_: Any) -> Any:
        raise AssertionError('новый запуск при активном не создаётся')

    container.triage_run_message_use_case = SimpleNamespace(execute=_enqueue)
    container.accept_turn_use_case = SimpleNamespace(execute=_unexpected)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    async for _ in state.send({'prompt': 'уточнение'}):
        pass

    assert captured['command'].run_id == 'r1'
    assert captured['command'].content == 'уточнение'
    assert state.outbox == [{'message_id': 'm1', 'text': 'уточнение'}]
    assert state._messages[-1]['text'] == 'уточнение'
    assert state.draft == ''


async def test_deliver_queued_now_requests_steer(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Отправить сейчас» просит worker прервать ход и очищает очередь."""
    state = _chat()
    state.status = RunStatus.RUNNING.value
    state._run_id = 'r1'
    state.outbox = [{'message_id': 'm1', 'text': 'уточнение'}]
    container = _container()
    captured: list[str] = []

    async def _steer(command: Any) -> bool:
        captured.append(command.run_id)
        return True

    container.request_steer_use_case = SimpleNamespace(execute=_steer)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.deliver_queued_now()

    assert captured == ['r1']
    assert state.outbox == []


@pytest.mark.parametrize(
    ('status', 'run_id', 'can_steer', 'can_queue'),
    [
        (RunStatus.RUNNING.value, 'r1', True, True),
        (RunStatus.AWAITING_DECISION.value, 'r1', False, True),
        (RunStatus.ACCEPTED.value, 'r1', False, False),
        ('idle', '', False, False),
    ],
)
def test_steer_and_queue_availability_matches_server(
    status: str, run_id: str, can_steer: bool, can_queue: bool
) -> None:
    """«Отправить сейчас» — только running; очередь — running и awaiting_decision."""
    state = _chat()
    state.status = status
    state._run_id = run_id

    assert state.can_steer is can_steer
    assert state.can_queue is can_queue


async def test_enqueue_on_hitl_pause_puts_message_before_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """На паузе HITL сообщение видно в ленте и стоит перед пузырём ассистента.

    Follower на паузе остановлен: без явной пересборки `timeline` текст остался
    бы только в `_messages`, а живая лента расходилась бы с историей.
    """
    # Arrange
    state = _chat()
    state.status = RunStatus.AWAITING_DECISION.value
    state._run_id = 'r1'
    state._conversation_id = 'c1'
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'черновик', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    state.timeline = [dict(item) for item in ChatView(messages=state._messages).timeline]
    state._assistant_index = -1
    container = _container()

    async def _enqueue(command: Any) -> Any:
        return SimpleNamespace(kind='queued', queued=SimpleNamespace(message_id='m2', content=command.content))

    container.triage_run_message_use_case = SimpleNamespace(execute=_enqueue)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    async for _ in state.send({'prompt': 'уточнение'}):
        pass

    # Assert
    assert [message['role'] for message in state._messages] == ['user', 'user', 'assistant']
    assert [message['text'] for message in state._messages] == ['вопрос', 'уточнение', 'черновик']
    assert [item['role'] for item in state.timeline] == ['user', 'user', 'assistant']
    assert state.outbox == [{'message_id': 'm2', 'text': 'уточнение'}]


async def test_enqueue_while_running_keeps_assistant_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение встаёт перед потоковым пузырём, а индекс указывает на него же."""
    # Arrange
    state = _chat()
    state.status = RunStatus.RUNNING.value
    state._run_id = 'r1'
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'начало', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    state._assistant_index = 1
    container = _container()

    async def _enqueue(command: Any) -> Any:
        return SimpleNamespace(kind='queued', queued=SimpleNamespace(message_id='m2', content=command.content))

    container.triage_run_message_use_case = SimpleNamespace(execute=_enqueue)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    await state._enqueue_message('уточнение', _USER)

    # Assert
    assert [message['role'] for message in state._messages] == ['user', 'user', 'assistant']
    assert state._assistant_index == 2
    assert state._messages[state._assistant_index]['text'] == 'начало'


def test_reset_view_clears_outbox() -> None:
    """Новый разговор не наследует очередь предыдущего."""
    state = _chat()
    state.outbox = [{'message_id': 'm1', 'text': 'чужая очередь'}]

    state._reset_view()

    assert state.outbox == []


async def test_open_conversation_reloads_own_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Смена разговора заменяет очередь на серверную для восстановленного run."""
    # Arrange
    state = _chat()
    state.outbox = [{'message_id': 'old', 'text': 'чужая очередь'}]
    conversation = ConversationRecord(
        conversation_id='c2', user_id=_USER, thread_id='c2', title='Другой чат', created_at=_NOW, updated_at=_NOW
    )
    run = RunRecord(
        run_id='r2',
        conversation_id='c2',
        thread_id='c2',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.RUNNING,
        created_at=_NOW,
    )
    container = _container()
    container.get_conversation_page_query = _Query(ConversationPage(conversation=conversation, messages=()))
    container.get_conversation_run_query = _Query(
        ConversationRunState(active=RunSnapshot(run=run, events=(), next_seq=0))
    )
    container.get_proposals_query = _Query(())
    container.list_run_queue_query = _Query(
        (
            QueuedRunMessage(
                message_id='m2',
                run_id='r2',
                conversation_id='c2',
                user_id=_USER,
                content='своя очередь',
            ),
        )
    )

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    async for _ in state._open_conversation('c2', force=False):
        pass

    # Assert
    assert state.active_conversation == 'c2'
    assert state.outbox == [{'message_id': 'm2', 'text': 'своя очередь'}]


async def test_open_terminal_conversation_reads_server_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Терминальный запуск показывает очередь, которую вернул сервер, а не прежнюю."""
    # Arrange
    state = _chat()
    state.outbox = [{'message_id': 'old', 'text': 'чужая очередь'}]
    conversation = ConversationRecord(
        conversation_id='c3', user_id=_USER, thread_id='c3', title='Прерванный', created_at=_NOW, updated_at=_NOW
    )
    run = RunRecord(
        run_id='r3',
        conversation_id='c3',
        thread_id='c3',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.INTERRUPTED,
        created_at=_NOW,
        finished_at=_NOW,
    )
    container = _container()
    container.get_conversation_page_query = _Query(ConversationPage(conversation=conversation, messages=()))
    container.get_conversation_run_query = _Query(ConversationRunState(terminal=TerminalRun(run=run, event=None)))
    container.list_run_queue_query = _Query(
        (
            QueuedRunMessage(
                message_id='m3',
                run_id='r3',
                conversation_id='c3',
                user_id=_USER,
                content='недоставленное',
            ),
        )
    )

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    async for _ in state._open_conversation('c3', force=False):
        pass

    # Assert
    assert state.outbox == [{'message_id': 'm3', 'text': 'недоставленное'}]
    assert state.can_steer is False


async def test_send_when_accepted_does_not_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    """В «подготовке» сервер очередь не принимает: UI не обещает её и объясняет."""
    # Arrange
    state = _chat()
    state.status = RunStatus.ACCEPTED.value
    state._run_id = 'r1'
    state._conversation_id = 'c1'
    state.draft = 'второе сообщение'
    container = _container()

    async def _unexpected(_: Any) -> Any:
        raise AssertionError('очередь недоступна, пока запуск не исполняется')

    container.triage_run_message_use_case = SimpleNamespace(execute=_unexpected)
    container.accept_turn_use_case = SimpleNamespace(execute=_unexpected)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    async for _ in state.send({'prompt': 'второе сообщение'}):
        pass

    # Assert
    assert state.outbox == []
    assert 'уже принята' in state.notice
    assert state.notice_kind == 'info'


async def test_deliver_queued_now_false_keeps_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ сервера не очищает очередь: иначе текст пропадёт, не дойдя до графа."""
    # Arrange
    state = _chat()
    state.status = RunStatus.RUNNING.value
    state._run_id = 'r1'
    state.outbox = [{'message_id': 'm1', 'text': 'уточнение'}]
    container = _container()

    async def _steer(_: Any) -> bool:
        return False

    container.request_steer_use_case = SimpleNamespace(execute=_steer)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    # Act
    await state.deliver_queued_now()

    # Assert
    assert state.outbox == [{'message_id': 'm1', 'text': 'уточнение'}]
    assert 'Доставить сейчас не удалось' in state.notice


def test_outbox_send_now_is_gated_by_can_steer() -> None:
    """«Отправить сейчас» — ровно одна кнопка на блок и только под `can_steer`."""
    from src.ui_reflex.chat.composer import _outbox  # noqa: PLC0415 - локальный импорт для читаемости

    outbox = _markup(_outbox())

    assert outbox.count('"data-action":"send-now"') == 1
    assert 'can_steer' in outbox


def test_submit_slot_is_single_button_with_queue_hint() -> None:
    """Главная кнопка одна; подсказка «В очередь» включается только под can_queue."""
    submit = _markup(_submit_slot())

    assert submit.count('"data-action":"send"') == 1
    assert submit.count('"data-action":"cancel-run"') == 1
    assert '"data-action":"queue"' not in submit
    assert 'shows_stop_control' in submit
    assert 'can_queue' in submit
    assert 'chat.queue' in submit


async def test_chat_cancel_without_run_explains(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кнопка «Стоп» без активного запуска объясняет причину, а не молчит.

    Состояние могло сброситься между рендером и нажатием: тишина выглядела как
    неработающая кнопка.
    """
    state = _chat()
    state._run_id = ''
    state._conversation_id = ''

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', object)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', object)

    await state.cancel_run()

    assert 'Останавливать нечего' in state.notice


async def test_chat_cancel_recovers_run_after_state_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потерянный `run_id` восстанавливается по активному запуску разговора."""
    state = _chat()
    state._run_id = ''
    state._conversation_id = 'conv-1'
    container = _container()

    async def _active(*, conversation_id: str, actor_user_id: str) -> Any:
        del conversation_id, actor_user_id
        return SimpleNamespace(run=SimpleNamespace(run_id='r-lost'))

    container.get_active_run_query = SimpleNamespace(execute=_active)
    called: list[str] = []

    async def _execute(command: Any) -> Any:
        called.append(command.run_id)
        return SimpleNamespace(status=RunStatus.RUNNING, cancel_requested_at=None)

    container.cancel_run_use_case = SimpleNamespace(execute=_execute)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.cancel_run()

    assert called == ['r-lost']
    assert 'Останавливаю…' in state.notice


async def test_chat_cancel_running_and_follow_without_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кооперативная отмена не очищает run; follow без run — no-op."""
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    container = _container()
    container.cancel_run_use_case = SimpleNamespace(execute=_async_result(SimpleNamespace(status=RunStatus.RUNNING)))

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.cancel_run()
    assert 'Останавливаю…' in state.notice


async def test_chat_decide_success_without_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешное решение убирает карточку и не запускает resume при неполном batch."""

    state = _chat()
    state.approvals = [{'proposal_id': 'p1'}]
    proposal = _proposal()
    decision = Decision(decision_id='d1', proposal_id='p1', actor_id=_USER, decision='approve', created_at=_NOW)
    result = ApprovalResult(
        proposal=proposal,
        decision=decision,
        applied=True,
        status_message='chat.approval.receipt_tool_applied',
        resume_decisions=(),
    )
    container = _container()

    async def _resolve(**_: Any) -> Any:
        return result

    container.resolve_approval_use_case = SimpleNamespace(execute=_resolve)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    async for _ in state.decide('p1', 'approve'):
        pass
    assert state.approvals == []
    assert state.notice == resolve('chat.approval.receipt_tool_applied', 'ru') + ' ' + resolve(
        'chat.approval.receipt_pending', 'ru'
    )


async def test_chat_decide_shows_english_receipt_in_english_locale(monkeypatch: pytest.MonkeyPatch) -> None:
    """В английской локали notice решения — английская квитанция, а не русский текст."""
    state = _chat()
    state.locale = 'en'
    state.approvals = [{'proposal_id': 'p1'}]
    result = ApprovalResult(
        proposal=_proposal(),
        decision=Decision(decision_id='d1', proposal_id='p1', actor_id=_USER, decision='approve', created_at=_NOW),
        applied=True,
        status_message='chat.approval.receipt_tool_applied',
        resume_decisions=(),
    )
    container = _container()

    async def _resolve(**_: Any) -> Any:
        return result

    container.resolve_approval_use_case = SimpleNamespace(execute=_resolve)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    async for _ in state.decide('p1', 'approve'):
        pass

    assert state.notice.startswith('External tool call approved.')
    assert 'Вызов внешнего инструмента' not in state.notice
    assert 'Wait for decisions' in state.notice


async def test_chat_cancel_immediate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мгновенная отмена очищает run и карточки."""
    state = _chat()
    state._run_id = 'r1'
    state.approvals = [{'proposal_id': 'p1'}]
    container = _container()
    container.cancel_run_use_case = SimpleNamespace(execute=_async_result(SimpleNamespace(status=RunStatus.CANCELLED)))

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.cancel_run()
    assert state._run_id == ''
    assert state.approvals == []
    assert state.status == RunStatus.CANCELLED.value


async def test_chat_follow_port_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Порт follower'а проверяет клиента, время, run и обновляет историю."""
    state = _chat()
    state._run_id = 'r1'
    port = _ChatFollowPort(
        state,
        container=_container(),
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )
    assert port.client_alive() is False
    assert isinstance(port.clock(), float)
    await port.sleep(0)
    assert await port.is_current('r1') is True
    await port.notice('text')
    assert state.notice == 'text'
    await port.clear_run_id('r1', reason='stopped')
    assert state._run_id == ''

    async def _load(self: Any, *_: Any, **__: Any) -> list[dict[str, str]]:
        return [{'conversation_id': 'c1', 'title': 'T', 'updated_at': ''}]

    monkeypatch.setattr(ChatState, '_load_conversations', _load)
    await port.refresh_history()
    assert state.conversations[0]['conversation_id'] == 'c1'


async def test_chat_follow_port_skips_history_refresh_while_drawer_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Открытая шторка истории не пересоздаёт строки: нажатая кнопка не отрывается."""
    # Arrange
    state = _chat()
    state._run_id = 'r1'
    state.history_open = True
    state.conversations = [{'conversation_id': 'c1', 'title': 'T', 'updated_at': ''}]
    port = _ChatFollowPort(
        state,
        container=_container(),
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )

    async def _load(_self: Any, *_: Any, **__: Any) -> list[dict[str, str]]:
        return [{'conversation_id': 'c2', 'title': 'U', 'updated_at': ''}]

    monkeypatch.setattr(ChatState, '_load_conversations', _load)

    # Act
    await port.refresh_history()

    # Assert: список не заменён, пока пользователь в шторке.
    assert state.conversations == [{'conversation_id': 'c1', 'title': 'T', 'updated_at': ''}]

    # После закрытия явное обновление снова работает.
    state.history_open = False
    await port.refresh_history()
    assert state.conversations[0]['conversation_id'] == 'c2'


async def test_chat_follow_port_uses_its_own_page_size() -> None:
    """Размер страницы снимка берётся из порта, а не из глобальной политики."""
    limits: list[int] = []

    class _SnapshotQuery:
        async def execute(self, **kwargs: Any) -> Any:
            limits.append(int(kwargs['limit']))
            return SimpleNamespace(run=None, events=())

    state = _chat()
    state._run_id = 'r1'
    container = SimpleNamespace(get_run_snapshot_query=_SnapshotQuery())
    port = _ChatFollowPort(
        state,
        container=container,
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=7,
    )

    await port.snapshot(0)

    assert limits == [7]


async def test_chat_follow_port_applies_running_status_from_snapshot() -> None:
    """Живой экран берёт status=running из `app.runs`, а не ждёт терминала."""
    state = _chat()
    state._run_id = 'r1'
    state._principal_user_id = _USER
    state.status = RunStatus.ACCEPTED.value
    port = _ChatFollowPort(
        state,
        container=SimpleNamespace(),
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )

    step = await port.apply(
        RunSnapshot(run=replace(_run(), status=RunStatus.RUNNING), events=(), next_seq=0),
        {},
    )

    assert step.status == RunStatus.RUNNING.value
    assert state.status == RunStatus.RUNNING.value
    assert state.can_queue is True


async def test_chat_follow_port_keeps_accepted_while_worker_has_not_claimed() -> None:
    """Очередь слотов полна: снимок accepted не выдаёт запуск за исполняемый."""
    state = _chat()
    state._run_id = 'r1'
    state._principal_user_id = _USER
    state.status = RunStatus.ACCEPTED.value
    port = _ChatFollowPort(
        state,
        container=SimpleNamespace(),
        run_id='r1',
        token='',
        user_id=_USER,
        session_token='',
        page_size=200,
    )

    step = await port.apply(
        RunSnapshot(run=replace(_run(), status=RunStatus.ACCEPTED), events=(), next_seq=0),
        {},
    )

    assert step.status == RunStatus.ACCEPTED.value
    assert state.status == RunStatus.ACCEPTED.value
    assert state.can_queue is False


def test_chat_session_token_comes_from_handshake_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Polling читает токен из HttpOnly-cookie handshake, а не из состояния."""
    state = _chat()
    monkeypatch.setattr('src.ui_reflex.chat.conversation.read_session_cookie', lambda header: 'tok-follow')

    assert state._session_token() == 'tok-follow'


async def test_chat_follow_port_rejects_revoked_session() -> None:
    """Polling останавливается, если серверная сессия отозвана."""
    port = _follow_port(_chat(), resolve=_async_result(None))

    assert await port.session_alive() is False


async def test_chat_follow_port_accepts_live_session() -> None:
    """Живая сессия владельца не останавливает журнал; чужая — останавливает."""
    port = _follow_port(_chat(), resolve=_async_result(_session()))
    assert await port.session_alive() is True

    foreign = _follow_port(_chat(), resolve=_async_result(_session()), user_id='usr_other')
    assert await foreign.session_alive() is False


async def test_chat_principal_role_is_passed_from_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """ACL выбора агента получает роль из проверенной сессии, а не литерал."""
    state = _chat()

    async def _get_state(_: Any, __: Any) -> Any:
        return SimpleNamespace(_role='admin')

    monkeypatch.setattr(ChatState, 'get_state', _get_state)
    assert await state._principal_role() == 'admin'

    async def _broken(_: Any, __: Any) -> Any:
        raise RuntimeError('вне event-контекста')

    monkeypatch.setattr(ChatState, 'get_state', _broken)
    assert await state._principal_role() == 'user'


async def test_delete_account_failure_keeps_user_logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка удаления аккаунта не разлогинивает: иначе причина не видна."""
    state = _workspace()

    async def _principal(_: Any) -> str:
        return _USER

    async def _boom(*_: Any, **__: Any) -> None:
        raise RuntimeError('db down')

    container = SimpleNamespace(delete_account_use_case=SimpleNamespace(execute=_boom))
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    events = [event async for event in state.delete_account({'confirm': 'УДАЛИТЬ'})]

    assert events == []
    assert state.notice != ''


async def test_open_conversation_restores_principal_for_follower(monkeypatch: pytest.MonkeyPatch) -> None:
    """После `_reset_view` principal восстанавливается, иначе follower не стартует."""
    state = _chat()

    async def _principal(_self: Any) -> str:
        return _USER

    page = SimpleNamespace(
        conversation=SimpleNamespace(conversation_id='c1', thread_id='t1'),
        messages=[],
    )

    async def _page(**_: Any) -> Any:
        return page

    async def _no_active(**_: Any) -> ConversationRunState:
        return ConversationRunState()

    container = SimpleNamespace(
        get_conversation_page_query=SimpleNamespace(execute=_page),
        get_conversation_run_query=SimpleNamespace(execute=_no_active),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    _ = [event async for event in state.open_conversation('c1')]

    assert state._principal_user_id == _USER
    assert state.active_conversation == 'c1'


async def test_clear_run_id_sets_detached_and_keeps_server_status() -> None:
    """Прекращение наблюдения снимает блокировку ввода, не подменяя статус запуска."""
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    port = _follow_port(state, resolve=_async_result(_session()))

    await port.clear_run_id('r1', reason='timeout')

    assert state._run_id == ''
    # `interrupted` — только серверный `run.terminal`, а не догадка клиента.
    assert state.status == RunStatus.RUNNING.value
    assert state.connection_status == 'detached'
    assert state.is_busy is False


async def test_clear_run_id_stopped_keeps_connection_connected() -> None:
    """Подтверждённый финал не помечает связь потерянной."""
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.COMPLETED.value
    port = _follow_port(state, resolve=_async_result(_session()))

    await port.clear_run_id('r1', reason='stopped')

    assert state._run_id == ''
    assert state.connection_status == 'connected'
    assert state._detached_notice is False


async def test_clear_run_id_logs_reason_without_interrupted() -> None:
    """Код выхода остаётся в логе, но статус запуска клиент не придумывает."""
    # Arrange: busy-запуск без своего текста отказа.
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    state.notice = ''
    port = _follow_port(state, resolve=_async_result(_session()))

    # Act: прекращение наблюдения по таймауту.
    await port.clear_run_id('r1', reason='timeout')

    # Assert: пользователь видит причину, оператор — код выхода.
    assert state.notice != ''
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'reflex: наблюдение прекращено, финал не подтверждён'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['reason'] == 'timeout'
    assert records[0]['run_id'] == 'r1'
    assert records[0]['previous_status'] == RunStatus.RUNNING.value
    assert not any('interrupted' in item['message'] for item in _parse_json_lines(buf))


async def test_clear_run_id_keeps_caller_notice() -> None:
    """Собственный текст выхода (таймаут, отзыв сессии) не перетирается общим."""
    # Arrange: вызов уже объяснил пользователю причину.
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    state.notice = 'Сессия завершена. Войдите заново.'
    state.notice_kind = 'info'
    port = _follow_port(state, resolve=_async_result(_session()))

    # Act: прекращение наблюдения из-за отзыва сессии.
    await port.clear_run_id('r1', reason='session_revoked')

    # Assert: конкретный текст и тон сохранены.
    assert state.notice == 'Сессия завершена. Войдите заново.'
    assert state.notice_kind == 'info'
    assert state.connection_status == 'detached'


async def test_send_regenerates_idempotency_key_after_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ AcceptTurn не закрепляет ключ: следующий ход получает новый.

    Иначе повтор с другим текстом пришёл бы с прежним ключом и сервер ответил
    бы 409 «другой запрос с тем же `idempotency_key`».
    """
    state = _chat()
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    seen: list[str] = []

    async def _principal(_self: Any) -> str:
        return _USER

    async def _role(_self: Any) -> str:
        return 'user'

    async def _accept(command: Any) -> Any:
        seen.append(command.idempotency_key)
        raise InvalidCommandError('сбой транспорта')

    container = SimpleNamespace(
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=SimpleNamespace(
            execute=lambda: _async_value(SimpleNamespace(execution_mode='worker'))
        ),
        accept_turn_use_case=SimpleNamespace(execute=_accept),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _role)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    async for _ in state.send({'prompt': 'привет'}):
        pass
    async for _ in state.send({'prompt': 'другой текст'}):
        pass

    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert seen[0].startswith('c1:')
    assert seen[1].startswith('c1:')


async def test_send_names_postgres_fallback_as_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ вне worker называет потерянную PostgreSQL, а не советует режим."""
    state = _chat()

    async def _principal(_self: Any) -> str:
        return _USER

    container = SimpleNamespace(
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=SimpleNamespace(
            execute=lambda: _async_value(
                SimpleNamespace(
                    execution_mode='inprocess',
                    fallback_reason='postgres_unavailable:OperationalError',
                )
            )
        ),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    async for _ in state.send({'prompt': 'привет'}):
        pass

    assert state.notice == 'PostgreSQL недоступен: чат отключён. Проверьте базу и перезапустите.'


async def test_decide_is_ignored_while_previous_decision_in_flight() -> None:
    """Повторный клик не отправляет второе решение, пока первое применяется."""
    state = _chat()
    state.deciding = True

    events = [event async for event in state.decide('p1', 'approve')]

    assert events == []


def test_projection_ignores_duplicate_events() -> None:
    """Контракт `EventEnvelope`: повторный `seq` не удваивает дельту."""
    view = ChatView()
    first_seq = 1
    view.apply(seq=first_seq, kind=EventKind.MESSAGE_DELTA, payload={'text': 'a'}, proposals={})
    view.apply(seq=first_seq, kind=EventKind.MESSAGE_DELTA, payload={'text': 'a'}, proposals={})

    assert view.messages[-1]['text'] == 'a'


@pytest.mark.parametrize(
    ('path', 'section'),
    [
        ('/today', 'today'),
        ('/profile/settings', 'settings'),
        ('/docs', 'docs'),
        ('/memory', 'memory'),
        ('/mcp', 'mcp'),
        ('/review/p1', 'review'),
        ('/history', 'history'),
        ('/chat/conv-1', 'chat'),
        ('/unknown', 'today'),
    ],
)
def test_section_from_path_maps_deep_links(path: str, section: str) -> None:
    """URL — адресуемый источник раздела; неизвестный путь ведёт на «Сегодня»."""
    from src.ui_reflex.workspace.state import section_from_path  # noqa: PLC0415 - локальный импорт

    assert section_from_path(path) == section


@pytest.mark.parametrize(
    ('path', 'known'),
    [
        ('/', True),
        ('/today', True),
        ('/profile/settings', True),
        ('/chat', True),
        ('/chat/conv-1', True),
        ('/review/p1', True),
        ('/review', True),
        ('/profile/unknown', False),
        ('/chat/a/b', False),
        ('/nope', False),
    ],
)
def test_is_known_route_rejects_catch_all_noise(path: str, known: bool) -> None:
    """Catch-all отличает реальные экраны от мусорных путей."""
    from src.ui_reflex.workspace.state import is_known_route  # noqa: PLC0415 - локальный импорт

    assert is_known_route(path) is known


async def test_workspace_loads_only_current_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переход по навигации не тянет панели других разделов, кроме счётчиков рейла."""
    state = _workspace()
    state.section = 'memory'
    calls: list[str] = []

    def _recorder(name: str) -> Any:
        async def _fake(self: Any, container: Any, *, user_id: str) -> None:
            del self, container, user_id
            calls.append(name)

        return _fake

    for loader in (
        '_load_pending',
        '_load_runs',
        '_load_memories',
        '_load_mcp',
        '_load_conversations',
        '_load_decisions',
        '_load_llm_providers',
    ):
        monkeypatch.setattr(WorkspaceState, loader, _recorder(loader))

    await state._load_section(cast('Any', object()), user_id='usr_1')

    assert calls == ['_load_pending', '_load_runs', '_load_memories']


#: Эскейп строкового литерала в JS-выражении: `\u041e` вместо кириллицы.
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props с `data-*`.

    Строковые литералы Reflex сериализует с `\\uXXXX`, поэтому эскейпы
    раскрываются: тест сравнивает пользовательский текст, а не его запись.
    """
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


def _run_item(**overrides: str) -> dict[str, str]:
    """Строка запуска в том виде, в каком её отдаёт `run_view`."""
    item = {
        'run_id': 'e08f5c96a2f04dc39623e615e2bfab96',
        'run_id_short': 'e08f5c96…',
        'conversation_id': 'conv-1',
        'conversation_title': 'Обсуждение плана',
        'agent_id': 'assistant',
        'status': 'awaiting_decision',
        'status_label': 'ждёт подтверждения',
        'status_tone': 'warning',
        'created_at': '15.11 06:29',
        'created_at_iso': '2026-11-15T06:29:00+00:00',
        'finished_at': '',
        'finished_at_iso': '',
        'is_active': '1',
        'needs_resume': '0',
        'is_hitl': '1',
        'detail': '',
    }
    item.update(overrides)
    return item


def test_today_sections_are_cards_with_counters() -> None:
    """«Сегодня» — три карточки со счётчиком, а не заголовки над списками."""
    markup = _markup(_today_content())

    for section in ('queue', 'active', 'finished'):
        assert f'"data-today":"{section}"' in markup
    # Счётчик — явное поле состояния (`*_count`), а не длина списка в рендере.
    for counter in ('pending_count', 'active_runs_count', 'finished_runs_count'):
        assert counter in markup
    assert '"data-action":"refresh-today"' in markup


def test_today_empty_zone_is_a_single_line_without_frame() -> None:
    """Пустая зона — иконка и короткий текст; пустой рамки на треть экрана нет."""
    markup = _markup(_zone_empty('inbox', 'Очередь пуста', 'Нет предложений, ожидающих подтверждения.'))

    assert 'Очередь пуста' in markup
    assert 'Нет предложений, ожидающих подтверждения.' in markup
    assert 'dashed' not in markup


def test_today_run_row_shortens_id_and_keeps_actions() -> None:
    """Строка результата показывает имя и короткий id, полный id — только в подсказке."""
    markup = _markup(
        _today_run_row(
            _run_item(
                status='completed',
                status_label='завершён',
                status_tone='success',
                finished_at='15.11 06:30',
                finished_at_iso='2026-11-15T06:30:00+00:00',
                is_active='0',
                is_hitl='0',
            )
        )
    )

    assert 'Обсуждение плана' in markup
    assert 'e08f5c96…' in markup
    assert 'title:"e08f5c96a2f04dc39623e615e2bfab96"' in markup
    assert '"data-action":"open-run"' in markup
    assert '"data-run":"e08f5c96a2f04dc39623e615e2bfab96"' in markup
    assert 'завершён' in markup
    # Время — момент с ISO и полным title; короткая строка остаётся только подсказкой id.
    assert '2026-11-15T06:30:00+00:00' in markup
    assert 'withTitle:true' in markup
    assert '15.11 06:30' not in markup


def test_today_run_row_offers_decision_for_hitl() -> None:
    """Запуск, ждущий решения, ведёт к HITL из строки, а не только в «Историю»."""
    markup = _markup(_today_run_row(_run_item()))

    assert '"data-action":"open-hitl"' in markup
    assert 'ждёт подтверждения' in markup


def test_history_run_row_shortens_id_and_uses_icon_actions() -> None:
    """Строка запуска в «Истории»: короткий id, полный — в подсказке, действия иконками."""
    # Arrange: строка в том виде, в каком её отдаёт `run_view`.
    run = _run_item()

    # Act: отрисовать строку «Истории».
    markup = _markup(_run_row(run))

    # Assert: сырого id в тексте нет, техническая ссылка живёт в подсказке.
    assert 'e08f5c96…' in markup
    assert 'title:"e08f5c96a2f04dc39623e615e2bfab96"' in markup
    assert '"data-icon-button":"run-activity"' in markup
    assert '"data-action":"open-run-chat"' in markup
    assert 'workspace.history.open' in markup


def test_history_refresh_and_show_more_are_icon_buttons() -> None:
    """«Обновить» и «Показать ещё» — иконки с подсказкой и доступным именем."""
    # Act: отрисовать раздел целиком.
    markup = _markup(_history_content())

    # Assert: обе подписи берутся из каталога, а не из текста кнопки.
    for action in ('refresh', 'load-more-conversations', 'load-more-runs'):
        assert f'"data-icon-button":"{action}"' in markup, action
    for key in ('workspace.history.refresh', 'workspace.history.show_more'):
        assert key in markup


def test_today_action_keys_exist_in_both_catalogs() -> None:
    """Новые подписи действий есть в обеих локалях: иначе EN-рендер даст пустоту."""
    for key in ('today.open_hitl', 'today.refresh_aria', 'today.refresh_hint', 'today.run_short'):
        assert key in CATALOGS['ru']
        assert key in CATALOGS['en']


def test_support_rail_item_follows_feature_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пункт «Помощь» скрыт при `off`, неактивен при `soon` и работает при `on`."""
    from src.infrastructure.config.features import FeatureState  # noqa: PLC0415 - локальный импорт теста
    from src.ui_reflex.workspace.components import shell, shell_navigation  # noqa: PLC0415 - модуль под monkeypatch

    # Arrange + Act: три состояния продуктового флага.
    monkeypatch.setattr(shell_navigation, 'SUPPORT_FEATURE', FeatureState.OFF)
    hidden = _markup(shell._support_nav_item())
    monkeypatch.setattr(shell_navigation, 'SUPPORT_FEATURE', FeatureState.SOON)
    soon = _markup(shell._support_nav_item())
    monkeypatch.setattr(shell_navigation, 'SUPPORT_FEATURE', FeatureState.ON)
    enabled = _markup(shell._support_nav_item())

    # Assert.
    assert 'support' not in hidden
    assert 'data-nav' in soon
    assert 'support' in soon
    assert 'aria-disabled' in soon
    assert 'aria-disabled' in enabled
    assert 'support' in enabled


# --- Наблюдение за разговором: состояние, поколения и слияние истории --------


def _conversation() -> ConversationRecord:
    return ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _active_snapshot(
    status: RunStatus = RunStatus.RUNNING,
    *,
    run_id: str = 'r2',
    events: tuple[RunEventRecord, ...] = (),
    next_seq: int = -1,
) -> RunSnapshot:
    run = RunRecord(
        run_id=run_id,
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=status,
        created_at=_NOW,
    )
    return RunSnapshot(run=run, events=events, next_seq=next_seq)


def _watch_container(
    *,
    page: ConversationPage | None = None,
    run_state: ConversationRunState | None = None,
    proposals: tuple[Any, ...] = (),
    proposals_error: bool = False,
) -> Any:
    container = _container()
    container.get_conversation_page_query = _Query(page or ConversationPage(conversation=_conversation(), messages=()))
    container.get_conversation_run_query = _Query(run_state or ConversationRunState())
    container.get_proposals_query = _RaisingQuery() if proposals_error else _Query(proposals)
    container.list_message_feedback_query = _Query({})
    return container


def _watch_port(
    state: ChatState,
    *,
    container: Any,
    generation: int = 0,
) -> _ConversationWatchPort:
    return _ConversationWatchPort(
        state,
        container=container,
        conversation_id='c1',
        generation=generation,
        token='watch-token',  # noqa: S106 - тестовый токен
        user_id=_USER,
        session_token='live-token',  # noqa: S106 - тестовый токен
        follower_policy=FOLLOW_POLICY,
    )


async def test_restart_stream_resets_cursor_and_partial_answer() -> None:
    """Чужой запуск начинается с чистого курсора: старый отбросил бы начало."""
    state = _chat()
    state._run_id = 'old'
    state.status = RunStatus.RUNNING.value
    state._cursor = 7
    state._assistant_index = 1
    state._messages = [
        {'role': 'user', 'text': 'старый вопрос', 'caveat': '', 'run_id': 'old', 'rating': '0'},
        {'role': 'assistant', 'text': 'старый ответ', 'caveat': '', 'run_id': 'old', 'rating': '1'},
        {'role': 'assistant', 'text': 'хвост нового', 'caveat': '', 'run_id': 'r2', 'rating': '0'},
    ]
    state._activity_rows = [{'row_id': 'call-1', 'run_id': 'old', 'status': 'running', 'is_problem': '0'}]
    state._activity_calls = {'call-1': {'tool': 'x'}}

    state._restart_stream('r2')

    assert state._run_id == 'r2'
    assert state._cursor == -1
    assert state._assistant_index == -1
    assert state._activity_rows == []
    assert state._activity_calls == {}
    # Старые сообщения — история, а не поток: они остаются на месте.
    assert [item['text'] for item in state._messages] == ['старый вопрос', 'старый ответ']


async def test_restart_stream_keeps_history_and_approvals() -> None:
    """Сброс потока не трогает карточки и чужие ответы."""
    state = _chat()
    state._messages = [
        {'role': 'assistant', 'text': 'ответ прошлого', 'caveat': '', 'run_id': 'old', 'rating': '1'},
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r2', 'rating': '0'},
    ]
    state.approvals = [{'proposal_id': 'p1'}]

    state._restart_stream('r2')

    assert state.approvals == [{'proposal_id': 'p1'}]
    assert state._messages[0]['text'] == 'ответ прошлого'


def test_merge_history_rows_keeps_streaming_tail() -> None:
    """Незавершённый ответ активного запуска остаётся в конце ленты."""
    page_rows = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r2', 'rating': '0'},
    ]
    local = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r2', 'rating': '0'},
        {'role': 'assistant', 'text': 'потоковый хвост', 'caveat': '', 'run_id': 'r2', 'rating': '0'},
    ]

    rows = merge_history_rows(page_rows, local)

    assert rows[-1]['text'] == 'потоковый хвост'
    assert [row['role'] for row in rows] == ['user', 'assistant']


def test_merge_history_rows_keeps_final_after_history_write_failed() -> None:
    """Финал, не сохранённый в истории, не теряется при перечитывании."""
    page_rows = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    local = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'финал', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]

    rows = merge_history_rows(page_rows, local)

    assert rows[-1]['text'] == 'финал'


def test_merge_history_rows_prefers_page_rows_for_same_run() -> None:
    """Ответ того же запуска со страницы заменяет локальную строку без дубля."""
    page_rows = [
        {'role': 'assistant', 'text': 'сохранённый финал', 'caveat': '', 'run_id': 'r1', 'rating': '1'},
    ]
    local = [
        {'role': 'assistant', 'text': 'черновик', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]

    rows = merge_history_rows(page_rows, local)

    assert [row['text'] for row in rows] == ['сохранённый финал']


async def test_watch_attach_run_replays_snapshot_from_fresh_cursor() -> None:
    """Чужой запуск перечитывает историю и переигрывает журнал с нуля."""
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'old'
    state._cursor = 9
    event = RunEventRecord(
        run_id='r2',
        seq=0,
        event_id='e-1',
        kind=EventKind.MESSAGE_DELTA,
        payload={'text': 'Ответ'},
    )
    page = ConversationPage(
        conversation=_conversation(),
        messages=(
            MessageRecord(
                conversation_id='c1',
                message_id='m-new',
                run_id='r2',
                role='user',
                content='Новый вопрос',
                seq=1,
            ),
        ),
    )
    container = _watch_container(
        page=page,
        run_state=ConversationRunState(active=_active_snapshot(events=(event,), next_seq=0)),
    )

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    assert outcome == 'replay'
    assert state._run_id == 'r2'
    assert state._cursor == 0
    assert [item['role'] for item in state._messages] == ['user', 'assistant']


async def test_watch_attach_paused_run_keeps_cursor() -> None:
    """Продолжение после паузы не переигрывает журнал и не теряет текст."""
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.AWAITING_DECISION.value
    state._cursor = 5
    state._assistant_index = 1
    state._messages = [
        {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {'role': 'assistant', 'text': 'частичный ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    container = _watch_container(
        run_state=ConversationRunState(active=_active_snapshot(RunStatus.RUNNING, run_id='r1')),
    )

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r1')

    assert outcome == 'resume'
    assert state._cursor == 5
    assert state.status == RunStatus.RUNNING.value
    assert state._assistant_index == -1
    assert state._messages[1]['text'] == 'частичный ответ'
    assert state.notice == CATALOGS['ru']['chat.watch.continued_elsewhere']


async def test_watch_attach_paused_status_skips_follower() -> None:
    """Снимок на паузе не требует follower'а и не теряет карточки."""
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.AWAITING_DECISION.value
    state._cursor = 4
    state.approvals = [{'proposal_id': 'p1'}]
    container = _watch_container(
        run_state=ConversationRunState(active=_active_snapshot(RunStatus.AWAITING_DECISION, run_id='r1')),
    )

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r1')

    assert outcome == 'skip'
    assert state._cursor == 4
    assert state.approvals == [{'proposal_id': 'p1'}]


async def test_watch_attach_skips_live_follower() -> None:
    """Переход, уже покрытый живым follower'ом, второй раз не применяется."""
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state._following_run_id = 'r1'
    container = _watch_container()

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r1')

    assert outcome == 'skip'
    assert state._run_id == 'r1'


async def test_watch_attach_stale_generation() -> None:
    """Смена разговора во время чтения отменяет подключение."""
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'old'
    state._cursor = 3

    class _SwitchingQuery:
        async def execute(self, **_: Any) -> Any:
            state._conversation_id = 'c2'
            return ConversationRunState(active=_active_snapshot(run_id='r2'))

    container = _watch_container()
    container.get_conversation_run_query = _SwitchingQuery()

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    assert outcome == 'stale'
    assert state._run_id == 'old'


async def test_sync_pending_cards_adds_missing_and_drops_resolved() -> None:
    """Сбой загрузки новой карточки не удаляет текущие; успех заменяет набор."""
    state = _chat()
    state._conversation_id = 'c1'
    state.approvals = [{'proposal_id': 'p1', 'kind': 'mcp_tool'}]
    failing = _watch_container(proposals_error=True)

    await state._sync_pending_cards(failing, user_id=_USER, pending_ids=('p1', 'p2'))

    assert [card['proposal_id'] for card in state.approvals] == ['p1']

    resolved = replace(_proposal(), proposal_id='p2')
    container = _watch_container(proposals=(resolved,))
    await state._sync_pending_cards(container, user_id=_USER, pending_ids=('p2',))

    assert [card['proposal_id'] for card in state.approvals] == ['p2']


async def test_restore_terminal_clears_approvals() -> None:
    """Терминальный запуск не оставляет кликабельную карточку."""
    state = _chat()
    state.approvals = [{'proposal_id': 'p1'}]
    run = RunRecord(
        run_id='r1',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=RunStatus.COMPLETED,
        created_at=_NOW,
        finished_at=_NOW,
    )

    state._restore_terminal(TerminalRun(run=run, event=None))

    assert state.approvals == []
    assert state.status == RunStatus.COMPLETED.value


async def test_watch_generation_ignores_stale_result() -> None:
    """Запоздалый результат старого поколения не пишет состояние."""
    state = _chat()
    state._conversation_id = 'c1'
    state._watch_conversation_id = 'c1'
    state._watch_generation = 2
    state._messages = [{'role': 'user', 'text': 'локальное', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]
    container = _watch_container()
    port = _watch_port(state, container=container, generation=1)

    applied = await port.apply(WatchStep(reload_history=True))

    assert applied is False
    assert state._messages == [{'role': 'user', 'text': 'локальное', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]


async def test_connection_status_never_writes_interrupted() -> None:
    """Потеря наблюдения не превращает статус запуска в `interrupted`."""
    state = _chat()
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    port = _follow_port(state, resolve=_async_result(_session()))

    await port.clear_run_id('r1', reason='fetch_failed')

    assert state.status == RunStatus.RUNNING.value
    assert state.status != RunStatus.INTERRUPTED.value
    assert state.connection_status == 'detached'


async def test_detached_is_sticky_until_attach() -> None:
    """Успешное чтение state-endpoint не снимает `detached`; снимает attach."""
    state = _chat()
    state._conversation_id = 'c1'
    state._watch_conversation_id = 'c1'
    state.connection_status = 'detached'
    state.notice = 'финал неизвестен'
    state._detached_notice = True
    container = _watch_container(
        page=ConversationPage(conversation=_conversation(), messages=()),
        run_state=ConversationRunState(active=_active_snapshot(run_id='r2')),
    )
    port = _watch_port(state, container=container)

    await port.connection('connected')
    assert state.connection_status == 'detached'

    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    assert outcome == 'replay'
    assert state.connection_status == 'connected'
    assert state.notice == ''
    assert state._detached_notice is False


async def test_watcher_restart_allows_one_reattach_after_detach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Новая задача того же разговора очищает эпизод и делает один attach."""
    state = _chat()
    state._conversation_id = 'c1'
    state._principal_user_id = _USER
    state.connection_status = 'detached'
    state._watch_attached = {'r1': 'running'}
    state._watch_generation = 3
    seen: dict[str, Any] = {}

    class _FakeWatcher:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)

        async def run(self) -> WatchOutcome:
            seen['attached'] = dict(state._watch_attached)
            return WatchOutcome('superseded', 1)

    monkeypatch.setattr('src.ui_reflex.chat.watch.ConversationWatcher', _FakeWatcher)
    monkeypatch.setattr('src.ui_reflex.chat.watch.get_app_container', SimpleNamespace)
    monkeypatch.setattr(
        ChatState,
        'router',
        property(
            lambda self: SimpleNamespace(
                session=SimpleNamespace(client_token='token'),  # noqa: S106 - тестовый токен
                headers=SimpleNamespace(cookie=''),
            )
        ),
    )
    policy = SimpleNamespace(poll_interval_seconds=1.0, reconnect_max_interval_seconds=5.0)

    await chat_watch.watch_conversation(state, policy=policy, follower_policy=FOLLOW_POLICY)

    assert seen['attached'] == {}
    assert state._watching_conversation_id == ''
    assert state._watch_generation == 3


async def test_send_after_detach_maps_busy_to_conversation_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """После detach серверный Q1 отвечает «разговор занят», а не общим отказом."""
    state = _chat()
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    state.connection_status = 'detached'
    container = _container()

    async def _raise_busy(*_: Any, **__: Any) -> Any:
        raise BusyError('Разговор занят.')

    container.accept_turn_use_case = SimpleNamespace(execute=_raise_busy)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.send({'prompt': 'новый ход'})]

    assert events == []
    assert state.notice == resolve('chat.notice.conversation_busy', 'ru')
    assert state.notice_kind == 'info'
    assert state._run_id == ''


async def test_watch_attach_logs_info_without_message_text() -> None:
    """Подключение к запуску — INFO с идентификаторами, но без текста диалога."""
    # Arrange: в истории есть пользовательский текст, который не должен попасть в лог.
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'old'
    page = ConversationPage(
        conversation=_conversation(),
        messages=(
            MessageRecord(
                conversation_id='c1',
                message_id='m-secret',
                run_id='r2',
                role='user',
                content='секретный текст хода',
                seq=1,
            ),
        ),
    )
    container = _watch_container(page=page, run_state=ConversationRunState(active=_active_snapshot(run_id='r2')))

    # Act
    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    # Assert
    assert outcome == 'replay'
    record = next(item for item in _parse_json_lines(buf) if item['message'] == 'reflex: подключение к запуску')
    assert record['level'] == 'INFO'
    assert record['conversation_id'] == 'c1'
    assert record['run_id'] == 'r2'
    assert record['user_id'] == _USER
    assert record['source'] == 'watch'
    assert 'секретный текст хода' not in json.dumps(record, ensure_ascii=False)


async def test_watch_conversation_start_and_stop_are_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старт и останов петли — DEBUG; смена поколения не шумит WARNING'ом."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    state = _chat()
    state._conversation_id = 'c1'
    state._principal_user_id = _USER
    state._watch_generation = 2

    class _FakeWatcher:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def run(self) -> WatchOutcome:
            return WatchOutcome('superseded', 3)

    monkeypatch.setattr('src.ui_reflex.chat.watch.ConversationWatcher', _FakeWatcher)
    monkeypatch.setattr('src.ui_reflex.chat.watch.get_app_container', SimpleNamespace)
    monkeypatch.setattr(
        ChatState,
        'router',
        property(
            lambda self: SimpleNamespace(
                session=SimpleNamespace(client_token='token'),  # noqa: S106 - тестовый токен
                headers=SimpleNamespace(cookie=''),
            )
        ),
    )
    policy = SimpleNamespace(poll_interval_seconds=1.0, reconnect_max_interval_seconds=5.0)

    await chat_watch.watch_conversation(state, policy=policy, follower_policy=FOLLOW_POLICY)

    records = _parse_json_lines(buf)
    started = next(item for item in records if item['message'] == 'reflex: наблюдение за разговором запущено')
    stopped = next(item for item in records if item['message'] == 'reflex: наблюдение за разговором остановлено')
    assert started['level'] == 'DEBUG'
    assert started['conversation_id'] == 'c1'
    assert started['generation'] == 2
    assert stopped['level'] == 'DEBUG'
    assert stopped['reason'] == 'superseded'
    assert stopped['ticks'] == 3


async def test_terminal_restore_failure_does_not_advance_watch_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Неудачное восстановление терминала не сдвигает `_watch_latest`.

    Иначе условие `latest_run_id != seed.latest` больше не срабатывает, и
    терминальный исход уже не восстановится: шаг обязан повториться целиком.
    """
    # Arrange: снимок терминального исхода и «гонка» на первом восстановлении.
    state = _chat()
    state._conversation_id = 'c1'
    state._watch_conversation_id = 'c1'
    state._watch_generation = 0
    state._watch_message_seq = 2
    state._watch_latest = 'r-old'

    class _StateSequence:
        def __init__(self, items: list[Any]) -> None:
            self._items = list(items)

        async def execute(self, **_: Any) -> Any:
            return self._items.pop(0)

    terminal = ConversationState(
        conversation_id='c1',
        message_seq=2,
        updated_at=None,
        latest_run=RunRef(run_id='r9', status=RunStatus.COMPLETED),
    )
    deleted = ConversationState(conversation_id='c1', message_seq=2, updated_at=None, deleted=True)
    container = _watch_container()
    container.get_conversation_state_query = _StateSequence([terminal, terminal, deleted])

    observed: list[str] = []
    replies = [False, True]

    async def _restore(_self: Any, _container: Any, *, user_id: str) -> bool:
        del user_id
        observed.append(state._watch_latest)
        return replies.pop(0)

    monkeypatch.setattr(ChatState, '_watch_restore_terminal', _restore)
    # `client_alive` смотрит в `event_namespace` живого приложения: в unit-тесте
    # сокета нет, но петля должна проверяться отдельно от него.
    monkeypatch.setattr('src.ui_reflex.chat.follow._client_alive', lambda _token: True)

    async def _session_alive(_self: Any) -> bool:
        return True

    monkeypatch.setattr('src.ui_reflex.chat.follow._SessionGuardPort.session_alive', _session_alive)
    port = _watch_port(state, container=container, generation=0)
    watcher = ConversationWatcher(
        port=port,
        conversation_id='c1',
        generation=0,
        poll_interval=1.0,
        reconnect_max_interval=5.0,
    )

    # Act
    outcome = await watcher.run()

    # Assert: первый отказ не продвинул память, следующий тик повторил шаг.
    assert outcome.reason == 'conversation_deleted'
    assert observed == ['r-old', 'r-old']
    assert state._watch_latest == 'r9'


async def test_watch_attach_resets_terminal_status_for_new_run() -> None:
    """Attach к активному запуску не наследует терминальный статус прошлого хода.

    Иначе пустая первая страница журнала (worker ещё не записал `run.accepted`)
    выглядит как завершённый запуск: follower отпускает run и не читает дельты.
    """
    # Arrange: локально показан терминал прошлого запуска.
    state = _chat()
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.COMPLETED.value
    state._cursor = 10
    state._messages = [
        {'role': 'assistant', 'text': 'прошлый финал', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
    ]
    container = _watch_container(
        run_state=ConversationRunState(active=_active_snapshot(RunStatus.ACCEPTED, run_id='r2')),
    )

    # Act
    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    # Assert: серверный статус нового запуска заменяет терминал прошлого.
    assert outcome == 'replay'
    assert state._run_id == 'r2'
    assert state.status == RunStatus.ACCEPTED.value
    assert state._cursor == -1
    assert state.is_busy is True
    assert state.can_cancel is True


async def test_watch_attach_mutates_state_under_lock() -> None:
    """Attach из фоновой задачи пишет state только под блокировкой.

    Иначе Reflex бросает `ImmutableStateError` на первом же присваивании: тик
    повторяется, `_watch_attached` не фиксируется, и дельты чужого запуска не
    читаются до его завершения.
    """

    # Arrange: состояние, которое запрещает запись вне `async with`.
    class _GuardedChat(ChatState):
        lock_depth: int = 0
        guard: bool = False

        def __setattr__(self, name: str, value: Any) -> None:
            internal = name.startswith('_reflex') or name in {'guard', 'lock_depth'}
            if self.guard and self.lock_depth == 0 and not internal:
                raise AssertionError(f'запись {name!r} вне блокировки state')
            object.__setattr__(self, name, value)

        async def __aenter__(self) -> Any:
            object.__setattr__(self, 'lock_depth', self.lock_depth + 1)
            return await super().__aenter__()

        async def __aexit__(self, *exc: Any) -> Any:
            try:
                return await super().__aexit__(*exc)
            finally:
                object.__setattr__(self, 'lock_depth', self.lock_depth - 1)

    state = _GuardedChat(_reflex_internal_init=True, init_substates=False)
    state._conversation_id = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.COMPLETED.value
    state._cursor = 10
    state._watch_conversation_id = 'c1'
    state._watch_generation = 0
    state._watch_message_seq = 0
    object.__setattr__(state, 'guard', True)
    container = _watch_container(
        run_state=ConversationRunState(active=_active_snapshot(RunStatus.ACCEPTED, run_id='r2')),
    )

    # Act
    outcome = await state._watch_attach_run(container, user_id=_USER, run_id='r2')

    # Assert: переход применился, а не упал на ImmutableStateError.
    assert outcome == 'replay'
    assert state.status == RunStatus.ACCEPTED.value
    assert state._run_id == 'r2'


def test_compact_model_label_shortens_provider_and_capitalizes_tokens() -> None:
    """Короткая подпись модели отбрасывает провайдера и выравнивает бренды."""
    assert compact_model_label('OpenCode Go · deepseek-v4.1-flash') == 'DeepSeek V4.1 Flash'
    assert compact_model_label('Local · glm-5.3') == 'GLM 5.3'
    assert compact_model_label('OpenAI · gpt-4o-mini') == 'GPT 4o Mini'
    assert compact_model_label('') == ''
    assert compact_model_label('OpenCode Go · ') == 'OpenCode Go ·'
    assert compact_model_label('claude-3.5-sonnet') == 'Claude 3.5 Sonnet'


def test_selected_model_compact_label_uses_selected_model() -> None:
    """Computed var берёт компактную подпись выбранной модели из каталога."""
    state = _chat()
    state.model_options = [
        {'id': 'opencode:deepseek-v4.1-flash', 'label': 'OpenCode Go · deepseek-v4.1-flash'},
        {'id': 'ollama:qwen3', 'label': 'Ollama · qwen3'},
    ]

    state.selected_model = 'opencode:deepseek-v4.1-flash'
    assert state.selected_model_compact_label == 'DeepSeek V4.1 Flash'

    state.selected_model = 'ollama:qwen3'
    assert state.selected_model_compact_label == 'Qwen3'

    state.selected_model = ''
    assert state.selected_model_compact_label == ''


def test_welcome_agent_pill_localizes_names_without_abbreviations() -> None:
    """Пилюля агента показывает локализованное имя, а не серверный `(HITL)`."""
    pill = _agent_pill(
        {
            'agent_id': 'assistant',
            'label': 'Assistant (HITL)',
            'starter_label': 'Ассистент',
        }
    )
    rendered = _markup(pill)

    assert 'agent_labels.assistant' in rendered
    assert '"data-agent-pill":"assistant"' in rendered
    assert CATALOGS['ru']['agent_labels.assistant'] == 'Ассистент'
    assert CATALOGS['ru']['agent_labels.research_assistant'] == 'Исследование'
    assert CATALOGS['ru']['agent_labels.support_assistant'] == 'Поддержка'
    assert CATALOGS['ru']['agent_labels.support'] == 'Поддержка'
    assert CATALOGS['en']['agent_labels.assistant'] == 'Assistant'
    for locale in ('ru', 'en'):
        for key in (
            'agent_labels.assistant',
            'agent_labels.research_assistant',
            'agent_labels.support_assistant',
            'agent_labels.support',
        ):
            assert '(HITL)' not in CATALOGS[locale][key]
            assert '(HOTL)' not in CATALOGS[locale][key]


@pytest.mark.parametrize(
    ('status', 'run_id', 'draft', 'shows_stop', 'can_submit'),
    [
        ('idle', '', '', False, False),
        ('idle', '', '   ', False, False),
        ('idle', '', 'привет', False, True),
        (RunStatus.RUNNING.value, '', '', False, False),
        (RunStatus.RUNNING.value, 'r1', '', True, False),
        (RunStatus.RUNNING.value, 'r1', '  \n\t ', True, False),
        (RunStatus.RUNNING.value, 'r1', 'уточнение', False, True),
        (RunStatus.AWAITING_DECISION.value, 'r1', '', False, False),
        (RunStatus.AWAITING_DECISION.value, 'r1', '  ', False, False),
        (RunStatus.AWAITING_DECISION.value, 'r1', 'после решения', False, True),
        (RunStatus.ACCEPTED.value, 'r1', '', True, False),
        (RunStatus.ACCEPTED.value, 'r1', 'в подготовке', True, False),
        (RunStatus.COMPLETED.value, 'r1', '', False, False),
        (RunStatus.COMPLETED.value, 'r1', 'новый ход', False, True),
        (RunStatus.DEGRADED.value, 'r1', 'новый ход', False, True),
        (RunStatus.CANCELLED.value, 'r1', 'новый ход', False, True),
        (RunStatus.FAILED.value, 'r1', '   ', False, False),
        (RunStatus.INTERRUPTED.value, 'r1', 'ещё попытка', False, True),
    ],
)
def test_submit_control_matrix(
    status: str,
    run_id: str,
    draft: str,
    shows_stop: bool,
    can_submit: bool,
) -> None:
    """Главная кнопка: Stop в running без текста и в accepted, иначе Send по черновику."""
    # Arrange
    state = _chat()
    state.status = status
    state._run_id = run_id
    state.draft = draft

    # Act / Assert
    assert state.has_draft is bool(draft.strip())
    assert state.shows_stop_control is shows_stop
    assert state.can_submit_draft is can_submit


def test_submit_slot_has_single_primary_button_and_disabled_send() -> None:
    """Слот действия — одна кнопка: send и stop взаимоисключающие, без queue."""
    # Arrange
    slot = _submit_slot()
    markup = _markup(slot)
    nodes = list(_iter_components(slot))
    send = next(node for node in nodes if (node.custom_attrs or {}).get('data-action') == 'send')
    stop = next(node for node in nodes if (node.custom_attrs or {}).get('data-action') == 'cancel-run')
    send_props = [str(prop) for prop in send.render().get('props', [])]
    stop_props = [str(prop) for prop in stop.render().get('props', [])]

    # Assert: одна ветка cond, две взаимоисключающие роли, без отдельной очереди.
    assert 'shows_stop_control' in markup
    assert '"data-action":"send"' in markup
    assert '"data-action":"cancel-run"' in markup
    assert '"data-action":"queue"' not in markup
    assert markup.count('["minWidth"] : "44px"') == 2
    assert markup.count('["minHeight"] : "44px"') == 2
    assert markup.count('RadixThemesTooltip') == 2
    assert any(prop.startswith('disabled:') and 'can_submit_draft' in prop for prop in send_props)
    assert not any(prop.startswith('disabled:') for prop in stop_props)
    assert 'type:"submit"' in send_props
    assert 'type:"button"' in stop_props
    assert any('aria-label' in prop and 'chat.queue' in prop and 'chat.send' in prop for prop in send_props)
    assert any('onClick' in prop and 'cancel_run' in prop for prop in stop_props)
    send_css = next(prop for prop in send_props if prop.startswith('css:'))
    for token in (TOKENS.accent_solid, TOKENS.accent_solid_hover, TOKENS.on_accent, TOKENS.surface_muted_bg):
        assert token in send_css, token
    assert 'can_submit_draft' in send_css
    assert [getattr(child, 'tag', type(child).__name__) for child in (send.children or [])] == ['ArrowUp']
    assert [getattr(child, 'tag', type(child).__name__) for child in (stop.children or [])] == ['Square']


def test_stop_control_is_graphite_and_uses_catalog_key() -> None:
    """Stop — нейтральная графитовая кнопка без красного, с тултипом и 44 px."""
    # Arrange
    submit_source = inspect.getsource(_submit_slot)
    slot = _submit_slot()
    markup = _markup(slot)
    stop = next(node for node in _iter_components(slot) if (node.custom_attrs or {}).get('data-action') == 'cancel-run')
    stop_props = [str(prop) for prop in stop.render().get('props', [])]
    stop_css = next(prop for prop in stop_props if prop.startswith('css:'))

    # Assert
    assert "color_scheme='red'" not in submit_source
    assert 'TOKENS.text_primary' in submit_source
    assert 'TOKENS.surface_card' in submit_source
    assert 'TOKENS.text_secondary' in submit_source
    assert 'TOKENS.border_control' in submit_source
    assert TOKENS.text_primary in stop_css
    assert TOKENS.surface_card in stop_css
    assert TOKENS.text_secondary in stop_css
    assert '["minWidth"] : "44px"' in stop_css
    assert '["minHeight"] : "44px"' in stop_css
    assert 'color:"gray"' in stop_props
    assert 'chat.stop' in markup
    assert 'RadixThemesTooltip' in markup


def test_reasoning_labels_are_localized_and_keep_raw_values() -> None:
    """RU/EN подписи глубины обратимо отображаются в raw-значения по умолчанию."""
    # Arrange / Act
    labels_ru = reasoning_labels('ru')
    labels_en = reasoning_labels('en')

    # Assert
    assert labels_ru == ['Авто', 'Низкая', 'Высокая']
    assert labels_en == ['Auto', 'Low', 'High']
    for locale in ('ru', 'en'):
        assert [reasoning_label(value, locale) for value in REASONING_ORDER] == reasoning_labels(locale)
        for value in REASONING_ORDER:
            label = reasoning_label(value, locale)
            assert reasoning_value_from_label(label, locale) == value
            assert reasoning_value_from_label(value, locale) == value
    assert reasoning_label('unknown', 'ru') == 'Авто'
    assert reasoning_value_from_label('неизвестно', 'ru') == 'auto'


def test_reasoning_selection_by_label_keeps_raw_turn_modes() -> None:
    """Выбор локализованной подписи хранит raw auto/low/high и уходит в modes."""
    # Arrange
    state = _chat()
    state.locale = 'ru'

    # Act
    state.select_reasoning_label('Высокая')

    # Assert
    assert state.selected_reasoning == 'high'
    assert state.selected_reasoning_label == 'Высокая'
    assert state.reasoning_labels == ['Авто', 'Низкая', 'Высокая']
    assert state._turn_modes()['reasoning'] == 'high'

    # Act: смена языка меняет только подпись, не сохранённое raw-значение.
    state.locale = 'en'
    state.select_reasoning_label('Low')

    # Assert
    assert state.reasoning_labels == ['Auto', 'Low', 'High']
    assert state.selected_reasoning == 'low'
    assert state._turn_modes()['reasoning'] == 'low'

    # Act: raw-событие и неизвестная подпись сохраняют серверный контракт.
    state.set_selected_reasoning('high')
    assert state.selected_reasoning == 'high'
    state.select_reasoning_label('мусор')
    assert state.selected_reasoning == 'auto'
    assert state._turn_modes()['reasoning'] == 'auto'


def test_mode_menu_trigger_shows_localized_reasoning_without_settings_text() -> None:
    """Триггер параметров: иконка и «модель · глубина», ключ остаётся в aria-label."""
    # Arrange
    menu = _mode_menu(show_label=True)
    trigger = _find_component(menu, 'data-composer-settings')
    trigger_props = [str(prop) for prop in trigger.render().get('props', [])]
    texts = [node for node in _iter_components(trigger) if type(node).__name__ == 'Text']
    labelled = _markup(menu)

    # Assert: видимой подписи «Параметры» нет, но aria-label использует её ключ.
    assert len(texts) == 1
    text_markup = json.dumps(texts[0].render(), ensure_ascii=False)
    assert 'chat.composer.settings' not in text_markup
    assert 'selected_model_compact_label' in text_markup
    assert 'selected_reasoning_label' in text_markup
    assert 'selected_reasoning_rx_state_' not in text_markup
    assert any('aria-label' in prop and 'chat.composer.settings' in prop for prop in trigger_props)
    assert any('title' in prop and 'selected_model_label' in prop for prop in trigger_props)
    assert 'chat.composer.settings' in labelled
    assert 'Параметры' not in labelled

    # Assert: поповер предлагает локализованные подписи, а хранит raw через событие.
    assert 'reasoning_labels_rx_state_' in labelled
    assert 'selected_reasoning_label_rx_state_' in labelled
    assert 'select_reasoning_label' in labelled
    assert 'set_selected_reasoning' not in labelled

    # Assert: компактный триггер без show_label оставляет только иконку.
    compact_trigger = _find_component(_mode_menu(show_label=False), 'data-composer-settings')
    assert [node for node in _iter_components(compact_trigger) if type(node).__name__ == 'Text'] == []


def test_composer_card_has_focus_within_ring_and_preserves_shadow() -> None:
    """Фокус внутри подсвечивает карточку композера, сохраняя её тень."""
    markup = _markup(composer_card(dock=True))

    assert '&:focus-within' in markup
    assert TOKENS.focus_ring in markup
    assert f'0 0 0 {BORDERS.focus} {TOKENS.focus_ring}' in markup
    assert 'var(--sis-shadow-raised)' in markup
