# ty: ignore[unknown-argument]
"""Negative-тесты: прямой вызов handler'а без сессии не должен давать side effect.

Кнопку в браузере можно не показывать, но handler остаётся публичной callable-
поверхностью event-протокола. Проверяем главное: без подтверждённой сессии
обработчик не доходит до контейнера (use case / репозиториев / LLM). Мета-тест
обходит все `@rx.event`-обработчики состояний в `src/ui_reflex` и требует, чтобы
каждый обработчик, касающийся контейнера или principal, был либо покрыт guard-
сценарием, либо явно разрешён как публичный/клиентский.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.workspace.automations_state import AutomationsState
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import reflex as rx

_UI_REFLEX_ROOT = Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex'

#: Обработчики, которым контейнер/principal нужен намеренно без сессии.
_PUBLIC_HANDLERS: dict[tuple[str, str], str] = {
    ('PrincipalState', 'on_load'): 'загрузка auth-карточки проверяет cookie-сессию до её появления',
    ('SharedChatState', 'on_load_share'): 'read-only capability-ссылка открывается без сессии',
    ('DocsState', 'open_doc'): 'публичная справка docs/user без пользовательских данных читается без principal',
}

#: Токены доступа к контейнеру или подтверждённому principal.
_SENSITIVE_TOKENS = re.compile(
    r'\b(?:get_app_container|ensure_principal_and_role|ensure_principal|'
    r'_principal_or_notify|_principal_and_role|_principal|PrincipalState|require_role|'
    r'follow_run|watch_conversation)\b'
)

_CHAT_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('send', ({},)),
    ('decide', ('prop-1', 'approve')),
    ('cancel_run', ()),
    ('deliver_queued_now', ()),
    ('follow_run', ()),
    ('watch_conversation', ()),
    ('rate_message', ('run-1', '1')),
    ('on_load', ()),
    ('create_share_link', ()),
    ('extend_share_link', ('share-1',)),
    ('revoke_share_links', ()),
    ('open_conversation', ('conv-1',)),
    ('open_conversation_force', ('conv-1',)),
    ('delete_conversation', ('conv-1',)),
    ('accept_fork_proposal', ('group-1',)),
    ('dismiss_fork_proposal', ('group-1',)),
    ('open_fork_branch', ('group-1', 'branch-1')),
    ('poll_fork_groups', ()),
    ('open_citation', ('memory', 'memory:MEMORY.md@rev1')),
    ('retry_citation', ()),
    ('submit_rewrite', ()),
    ('cancel_background_task', ('task-1',)),
    ('toggle_background_task_result', ('task-1',)),
    ('refresh_background_tasks', ()),
]

_SUPPORT_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('start_support', ()),
    ('report_problem', ('run-1', 'failed', 'detail')),
    ('open_citation', ('memory', 'memory:MEMORY.md@rev1')),
    ('retry_citation', ()),
]

_COMPOSER_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('refresh_context_options', (True,)),
    ('upload_chat_attachments', ([object()],)),
]

_AUTOMATION_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('open_edit_dialog', ('trigger-1',)),
    ('save_automation', ()),
    ('toggle_automation', ('trigger-1', False)),
    ('delete_automation', ('trigger-1',)),
]

_CLI_TOKENS_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('create_cli_token', ({},)),
    ('revoke_cli_token', ('tok-1',)),
]

_NOTIFICATIONS_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('retry_notifications', ()),
    ('load_more_notifications', ()),
    ('navigate_notification', ('ntf-1',)),
    ('poll_notifications', ()),
    ('on_notify_wake', ()),
    ('mark_all_notifications', ()),
]

_GOALS_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('load_goals', ()),
    ('poll_goals', ()),
    ('on_notify_wake', ()),
    ('create_goal', ()),
    ('start_goal', ('goal-1',)),
    ('accept_goal', ('goal-1',)),
    ('reject_goal', ('goal-1',)),
    ('cancel_goal', ('goal-1',)),
]

_RESEARCH_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('load_research', ()),
    ('refresh_research', ()),
    ('poll_research', ()),
    ('on_notify_wake', ()),
    ('start_research', ()),
    ('cancel_research', ('research-1',)),
    ('open_result', ('research-1',)),
]

_RUNS_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('load_more_runs', ()),
    ('load_more_conversations', ()),
    ('toggle_run_activity', ('run-1',)),
]

_MCP_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('add_mcp_server', ({},)),
    ('save_mcp_token', ({},)),
    ('refresh_mcp_tools', ('srv-1',)),
    ('toggle_mcp_tool', ('srv-1', 'tool-1', 'on')),
    ('set_mcp_server_enabled', ('srv-1', False)),
    ('set_mcp_egress', ('srv-1', True)),
    ('delete_mcp_server', ('srv-1',)),
]

_LLM_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('add_llm_provider', ({},)),
    ('refresh_server_models', ()),
    ('save_llm_key', ({},)),
    ('clear_llm_key', ('prv-1',)),
    ('test_llm_key', ('prv-1',)),
    ('toggle_llm_provider', ('prv-1', False)),
    ('delete_llm_provider', ('prv-1',)),
]

_MEMORY_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('load_memory', ()),
    ('open_memory_tab', ('history',)),
    ('open_memory_file', ('MEMORY.md',)),
    ('save_memory_file', ()),
    ('refresh_memory_file', ()),
    ('delete_memory_file', ('MEMORY.md',)),
    ('select_memory_revision', ('1',)),
    ('restore_memory_revision', ('1',)),
    ('discard_memory_inbox_item', ('00000000-0000-0000-0000-000000000001',)),
    ('save_memory_skill', ()),
    ('delete_memory_skill', ('weekly-review', 'rev-1')),
    ('set_memory_read_paused', (True,)),
    ('set_memory_update_paused', (True,)),
    ('request_memory_curation', ()),
    ('poll_memory_curation', ()),
    ('on_notify_wake', ()),
    ('forget_all_memory', ()),
    ('request_skill_curation', ()),
    ('poll_skill_curation', ()),
    ('select_memory_skill_proposal', ('proposal-1',)),
    ('set_memory_skill_proposal_filter', ('pending',)),
    ('retry_memory_skill_proposals', ()),
    ('approve_memory_skill_proposal', ('proposal-1',)),
    ('reject_memory_skill_proposal', ('proposal-1',)),
    ('rollback_memory_skill_proposal', ('proposal-1',)),
    ('save_memory_skill_proposal_edit', ()),
]

_WORKSPACE_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('on_load', ()),
    ('on_load_route', ()),
    ('decide', ('prop-1', 'approve')),
    ('decide_review', ('prop-1', 'approve')),
    ('submit_approval_reject', ('prop-1',)),
    ('reload_review', ()),
    ('set_locale', ('en',)),
    ('set_palette', ('light',)),
    ('retry_resume', ('run-1',)),
    ('open_section', ('history',)),
    ('refresh', ()),
    ('open_conversation', ('conv-1',)),
    ('open_run', ('conv-1',)),
    ('delete_conversation', ('conv-1',)),
    ('delete_account', ({},)),
]

#: (состояние, список кейсов) — единая карта покрытия для мета-контракта.
_CASE_GROUPS: tuple[tuple[type[rx.State], list[tuple[str, tuple[Any, ...]]]], ...] = (
    (ChatState, _CHAT_CASES),
    (SupportChatState, _SUPPORT_CASES),
    (ChatState, _COMPOSER_CASES),
    (AutomationsState, _AUTOMATION_CASES),
    (CliTokensState, _CLI_TOKENS_CASES),
    (NotificationsState, _NOTIFICATIONS_CASES),
    (GoalsState, _GOALS_CASES),
    (ResearchTasksState, _RESEARCH_CASES),
    (RunsState, _RUNS_CASES),
    (McpState, _MCP_CASES),
    (LlmSettingsState, _LLM_CASES),
    (MemoryState, _MEMORY_CASES),
    (WorkspaceState, _WORKSPACE_CASES),
)

#: Модули, где обработчики импортируют/вызывают `get_app_container`.
_CONTAINER_MODULES: tuple[str, ...] = (
    'src.bootstrap',
    'src.ui_reflex.auth.state',
    'src.ui_reflex.chat.citation_state',
    'src.ui_reflex.chat.attachments_state',
    'src.ui_reflex.chat.composer_actions',
    'src.ui_reflex.chat.conversation',
    'src.ui_reflex.chat.follow',
    'src.ui_reflex.chat.rewrite',
    'src.ui_reflex.chat.share_state',
    'src.ui_reflex.chat.state',
    'src.ui_reflex.chat.support_state',
    'src.ui_reflex.chat.watch',
    'src.ui_reflex.workspace.automations_state',
    'src.ui_reflex.workspace.cli_tokens_state',
    'src.ui_reflex.workspace.goals_state',
    'src.ui_reflex.workspace.llm_state',
    'src.ui_reflex.workspace.mcp_state',
    'src.ui_reflex.workspace.memory_state',
    'src.ui_reflex.workspace.notifications_state',
    'src.ui_reflex.workspace.research_state',
    'src.ui_reflex.workspace.runs_state',
    'src.ui_reflex.workspace.state',
)


class _AnonymousPrincipal:
    """Principal без подтверждённой сессии."""

    locale: str = 'ru'
    role: str = 'user'
    _role: str = ''

    async def ensure_valid(self) -> str:
        """Сессия не подтверждена."""
        return ''


def _state(cls: type[rx.State]) -> Any:
    """Свежее состояние нужного класса без инициализации substate'ов."""
    return cls(_reflex_internal_init=True, init_substates=False)


def _deny_session(monkeypatch: pytest.MonkeyPatch, cls: type[rx.State], *, no_principal: bool) -> None:
    """Лишить состояние сессии: `get_state` отдаёт анонима, `_principal` — `None`."""

    async def _get_state(_self: Any, target: Any) -> Any:
        if target is PrincipalState:
            return _AnonymousPrincipal()
        raise LookupError('нет event-контекста')

    monkeypatch.setattr(cls, 'get_state', _get_state)
    if no_principal and hasattr(cls, '_principal'):

        async def _no_principal(_self: Any) -> None:
            return None

        monkeypatch.setattr(cls, '_principal', _no_principal)


def _forbid_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Любое обращение к контейнеру без сессии — провал теста."""

    def _boom() -> Any:
        raise AssertionError('без сессии handler не должен обращаться к контейнеру')

    for module_name in _CONTAINER_MODULES:
        module = importlib.import_module(module_name)
        if hasattr(module, 'get_app_container'):
            monkeypatch.setattr(module, 'get_app_container', _boom)


async def _drain(result: Any) -> None:
    """Выполнить handler (обычный/async/генератор) до конца."""
    if inspect.isasyncgen(result):
        async for _ in result:
            pass
        return
    if inspect.isawaitable(result):
        await result


async def _call_handler(state: Any, handler: str, args: tuple[Any, ...]) -> None:
    """Вызвать тело обработчика в обход background-обёртки Reflex.

    `@rx.event(background=True)` осознанно запрещает прямой вызов публичной
    обёртки, поэтому для guard-проверки берётся исходная функция обработчика.
    """
    event = getattr(type(state), handler, None)
    fn = getattr(event, 'fn', None)
    result = fn(state, *args) if callable(fn) else getattr(state, handler)(*args)
    await _drain(result)


@pytest.mark.parametrize(('handler', 'args'), _CHAT_CASES)
async def test_chat_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Чат: без сессии нет ни записи, ни чтения через контейнер."""
    state = _state(ChatState)
    _deny_session(monkeypatch, ChatState, no_principal=True)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _SUPPORT_CASES)
async def test_support_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Чат поддержки: без сессии handler не доходит до контейнера."""
    state = _state(SupportChatState)
    _deny_session(monkeypatch, SupportChatState, no_principal=True)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _COMPOSER_CASES)
async def test_composer_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Контекст композера: без сессии список опций не читается."""
    state = _state(ChatState)
    _deny_session(monkeypatch, ChatState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _AUTOMATION_CASES)
async def test_automation_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Ни одно изменение автоматизации не должно читать контейнер без сессии."""
    state = _state(AutomationsState)
    _deny_session(monkeypatch, AutomationsState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _CLI_TOKENS_CASES)
async def test_cli_token_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """CLI-токены: без сессии нельзя выпустить или отозвать credential."""
    state = _state(CliTokensState)
    _deny_session(monkeypatch, CliTokensState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _NOTIFICATIONS_CASES)
async def test_notification_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Уведомления: без сессии колокольчик ничего не читает и не отмечает."""
    state = _state(NotificationsState)
    _deny_session(monkeypatch, NotificationsState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _GOALS_CASES)
async def test_goal_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Цели: без сессии запуск и действия с целью не доходят до контейнера."""
    state = _state(GoalsState)
    _deny_session(monkeypatch, GoalsState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _RESEARCH_CASES)
async def test_research_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Исследования: без сессии задачи и результат не читаются через контейнер."""
    state = _state(ResearchTasksState)
    _deny_session(monkeypatch, ResearchTasksState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _RUNS_CASES)
async def test_runs_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """История и ревью: без сессии окно и след запуска не читаются."""
    state = _state(RunsState)
    _deny_session(monkeypatch, RunsState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _WORKSPACE_CASES)
async def test_workspace_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Workspace: без сессии ни один обработчик не доходит до контейнера."""
    state = _state(WorkspaceState)
    _deny_session(monkeypatch, WorkspaceState, no_principal=True)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _MEMORY_CASES)
async def test_memory_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Память: без подтверждённой сессии handler не доходит до контейнера."""
    state = _state(MemoryState)
    _deny_session(monkeypatch, MemoryState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _MCP_CASES)
async def test_mcp_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """MCP: без подтверждённой сессии handler не доходит до контейнера."""
    state = _state(McpState)
    _deny_session(monkeypatch, McpState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


@pytest.mark.parametrize(('handler', 'args'), _LLM_CASES)
async def test_llm_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """LLM: без подтверждённой сессии handler не доходит до контейнера."""
    state = _state(LlmSettingsState)
    _deny_session(monkeypatch, LlmSettingsState, no_principal=False)
    _forbid_container(monkeypatch)

    await _call_handler(state, handler, args)


def _function_body_source(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Исходник тела метода без сигнатуры и декораторов."""
    module = ast.Module(body=node.body, type_ignores=[])
    return ast.unparse(module)


def _event_handler_nodes(tree: ast.Module) -> dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Найти классы и их методы с декоратором `@rx.event`."""
    classes: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        events: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        for item in node.body:
            if not isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if any(ast.unparse(decorator).startswith('rx.event') for decorator in item.decorator_list):
                events.append(item)
        if events:
            classes[node.name] = events
    return classes


def _discover_sensitive_handlers() -> dict[tuple[str, str], bool]:
    """Вернуть обработчики состояний и признак доступа к контейнеру/principal."""
    discovered: dict[tuple[str, str], bool] = {}
    for path in sorted(_UI_REFLEX_ROOT.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        classes = _event_handler_nodes(tree)
        for class_name, events in classes.items():
            class_node = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
            methods = {
                item.name: item for item in class_node.body if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
            }
            for event in events:
                pending = [event.name]
                visited: set[str] = set()
                sensitive = False
                while pending and not sensitive:
                    method_name = pending.pop()
                    if method_name in visited:
                        continue
                    visited.add(method_name)
                    method = methods.get(method_name)
                    if method is None:
                        continue
                    body = _function_body_source(method)
                    if _SENSITIVE_TOKENS.search(body):
                        sensitive = True
                        break
                    pending.extend(re.findall(r'\bself\.(_?\w+)\s*\(', body))
                discovered[(class_name, event.name)] = sensitive
    return discovered


def _handler_owners(state_cls: type[rx.State], handler: str) -> set[str]:
    """Имена классов MRO, где handler объявлен или скопирован Reflex-обёрткой."""
    return {base.__name__ for base in state_cls.__mro__ if handler in base.__dict__}


def _covered_handler_keys() -> set[tuple[str, str]]:
    """Пары `(класс-владелец, handler)`, покрытые guard-параметризациями."""
    covered: set[tuple[str, str]] = set()
    for state_cls, cases in _CASE_GROUPS:
        for handler, _args in cases:
            for owner in _handler_owners(state_cls, handler):
                covered.add((owner, handler))
    return covered


def test_event_handlers_requiring_session_are_guarded() -> None:
    """Каждый handler с доступом к контейнеру/principal покрыт guard-сценарием или разрешён явно."""
    discovered = _discover_sensitive_handlers()
    covered = _covered_handler_keys()
    missing = sorted(
        key for key, sensitive in discovered.items() if sensitive and key not in covered and key not in _PUBLIC_HANDLERS
    )
    assert not missing, f'обработчики без guard-теста или явного исключения: {missing}'


def test_guard_registry_references_existing_handlers() -> None:
    """Реестр guard-кейсов и allowlist не гниют: каждая запись существует как `@rx.event`."""
    discovered = _discover_sensitive_handlers()
    for state_cls, cases in _CASE_GROUPS:
        for handler, _args in cases:
            assert callable(getattr(state_cls, handler, None)), f'{state_cls.__name__}.{handler} не найден'
            assert _handler_owners(state_cls, handler) & {name for name, _ in discovered}, (
                f'{state_cls.__name__}.{handler} не является @rx.event-обработчиком'
            )
    assert set(_PUBLIC_HANDLERS) <= set(discovered), (
        f'allowlist ссылается на не-обработчики: {sorted(set(_PUBLIC_HANDLERS) - set(discovered))}'
    )
    for key, reason in _PUBLIC_HANDLERS.items():
        assert reason.strip(), f'{key}: публичное исключение без причины'


def test_principal_has_no_authority_setters() -> None:
    """Поля прав не имеют клиентских сеттеров (state_auto_setters выключен)."""
    for name in ('role', 'user_id', 'username', 'authenticated'):
        assert not hasattr(PrincipalState, f'set_{name}')


def test_session_token_is_not_client_state() -> None:
    """Токен сессии не публикуется в состоянии: он живёт в HttpOnly-cookie."""
    # `PrincipalState.vars` агрегирует route-vars приложения, поэтому проверяем
    # собственные объявленные поля состояния, а не общий реестр Reflex.
    names = {str(item) for item in PrincipalState.__annotations__}
    assert 'session_token' not in names
    leaked = sorted(name for name in names if 'token' in name.lower() and not name.startswith('_'))
    assert not leaked, leaked
