"""Хелперы `WorkspaceState`: principal, загрузка разделов, сбросы substates и sync.

Вынесены из `workspace/state.py`, чтобы state-фасад оставался тонким; методы
работают с полями и `rx.State` API экземпляра через `_WorkspaceStateHelpersMixin`.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence  # noqa: TC003 - Reflex резолвит аннотации обработчиков в рантайме
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, TypeVar

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE, normalize_locale
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.i18n import resolve
from src.ui_reflex.workspace.automations_state import AutomationsState
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import router_param
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections.research import today_research

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer


_NOTICE_SUBSTATES: dict[str, type[rx.State]] = {
    'docs': DocsState,
    'goals': GoalsState,
    'memory': MemoryState,
    'mcp': McpState,
    'research': ResearchTasksState,
    'settings': LlmSettingsState,
}

_StateT = TypeVar('_StateT', bound=rx.State)

#: Notice параллельного загрузчика: применяется после gather в исходном порядке.
_NOTICE_COLLECTOR: ContextVar[list[tuple[str, str]] | None] = ContextVar(
    'workspace_notice_collector',
    default=None,
)


class _WorkspaceStateHelpersMixin:
    """Делегируемые хелперы и загрузчики `WorkspaceState`."""

    if TYPE_CHECKING:
        section: str
        locale: str
        loading: bool
        user_id: str
        sidebar_open: bool
        mobile_menu_open: bool
        notice: str
        notice_kind: str
        router: Any

        async def get_state(self, state_cls: type[_StateT]) -> _StateT: ...
        async def _on_load_impl(self) -> None: ...
        def _notify(self, text: str, kind: str = 'info') -> None: ...
        def _set_notice(self, text: str, kind: str = 'error') -> None: ...

    async def _primary_load(self) -> AsyncIterator[None]:
        """Первичная загрузка раздела: сначала кадр «загружаем», затем чтение БД.

        Без промежуточного `yield` дельты уходят клиенту только в конце события, и
        скелетон мигнул бы один раз вместо того, чтобы показать ожидание.
        """
        self.loading = True
        # Колокольчик получает собственный кадр «загружаем» до чтения БД: иначе
        # скелетон панели не успевает появиться при медленном ответе.
        try:
            notifications = await self.get_state(NotificationsState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            notifications = None
        if notifications is not None:
            notifications.loading_frame(self.locale)
        yield
        try:
            await self._on_load_impl()
        finally:
            self.loading = False

    async def _refresh_docs(self) -> None:
        """Перечитать навигацию по справке в `DocsState`."""
        docs = await self._docs_state()
        if docs is None:
            return
        docs.locale = self.locale
        await docs.load_documents()

    def _note_review_error(self, runs: RunsState | None, proposal_id: str, exc: Exception) -> None:
        """Запомнить отказ, после которого действия проверки гаснут.

        Конфликт версий — единственный отказ, при котором предложение остаётся
        в очереди, но применить его нельзя: текст секции уже другой. Остальные
        отказы либо снимают предложение из очереди, либо дают объяснение в
        сообщении, поэтому карточка конфликта не рисуется.
        """
        if runs is None:
            return
        if str(getattr(exc, 'code', '') or '') != 'version_conflict':
            return
        if self.section != 'review':
            return
        runs.review_conflict = proposal_id

    async def _principal(self) -> str | None:
        """Вернуть user_id только для сессии, подтверждённой на сервере."""
        principal: Any = await self.get_state(PrincipalState)
        user_id = str(await principal.ensure_valid() or '')
        # Журнал `ensure_valid` мог только что применить свежий DTO: язык берём
        # из него, а не из прошлого значения состояния.
        self.locale = normalize_locale(str(getattr(principal, 'locale', '') or DEFAULT_LOCALE))
        return user_id or None

    async def _principal_or_notify(self) -> str | None:
        """Вернуть principal или показать единый отказ авторизации.

        Общая часть — сообщение и его тон; ветвление после отказа остаётся на
        месте вызова, потому что обработчики возвращают разное (`None`, `False`,
        первый кадр генератора).
        """
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('auth.required', self.locale), 'error')
        return user_id

    async def _principal_and_role(self) -> tuple[str | None, str]:
        """Вернуть подтверждённый principal и его роль для серверной ACL-проверки."""
        principal: Any = await self.get_state(PrincipalState)
        user_id = str(await principal.ensure_valid() or '')
        self.locale = normalize_locale(str(getattr(principal, 'locale', '') or DEFAULT_LOCALE))
        return (user_id or None), str(getattr(principal, 'role', 'user') or 'user')

    async def reset_goals_state(self) -> None:
        """Публичный сброс `GoalsState` для lifecycle удаления аккаунта."""
        await self._reset_goals_state()

    async def reset_research_state(self) -> None:
        """Публичный сброс `ResearchTasksState` для lifecycle удаления аккаунта."""
        await self._reset_research_state()

    async def reset_notifications_state(self) -> None:
        """Публичный сброс `NotificationsState` для lifecycle удаления аккаунта."""
        await self._reset_notifications_state()

    async def _reset_goals_state(self) -> None:
        """Сбросить соседний `GoalsState` при утрате/смене principal."""
        try:
            goals = await self.get_state(GoalsState)
        except Exception:  # noqa: BLE001 - вне event-контекста дерева нет
            return
        goals.reset_content()

    async def _reset_research_state(self) -> None:
        """Сбросить соседний `ResearchTasksState` при утрате/смене principal."""
        research = await self._research_state()
        if research is not None:
            research.reset_content()

    async def _reset_notifications_state(self) -> None:
        """Сбросить соседний `NotificationsState` при утрате/смене principal."""
        try:
            notifications = await self.get_state(NotificationsState)
        except Exception:  # noqa: BLE001 - вне event-контекста дерева нет
            return
        notifications.reset_content()

    async def _load_notifications_state(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать колокольчик в его substate; ошибка не блокирует разделы."""
        try:
            notifications = await self.get_state(NotificationsState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            return
        notifications.locale = self.locale
        await notifications.load_section_data(container, user_id=user_id)

    def _reset_after_auth(self) -> None:
        """Сбросить workspace без обращения к серверу."""
        self.section = 'today'
        self.locale = DEFAULT_LOCALE
        self._notify('', 'info')
        self.user_id = ''
        self.sidebar_open = True
        self.mobile_menu_open = False

    async def _clear_departed_section_notice(self, previous: str) -> None:
        """Сбросить сообщение раздела, из которого ушли.

        Локальное сообщение — исход действия в своём разделе: при возврате оно
        не должно выглядеть состоянием текущего экрана.
        """
        if previous == 'history':
            # Раскрытый след запуска принадлежит ушедшему экрану истории.
            runs = await self._runs_state()
            if runs is not None:
                runs._clear_run_activity()
        elif previous == 'settings':
            # Закрыть редактор и убрать одноразовый показ токена при уходе.
            automations = await self._neighbour_state(AutomationsState)
            if automations is not None:
                automations.clear_notice()
            llm = await self._llm_state()
            if llm is not None:
                llm.clear_notice()
            tokens = await self._cli_tokens_state()
            if tokens is not None:
                tokens.clear_notice()
        elif (substate := _NOTICE_SUBSTATES.get(previous)) is not None:
            neighbour: Any = await self._neighbour_state(substate)
            if neighbour is not None:
                neighbour.clear_notice()

    async def _sync_runtime(self, container: AppContainer) -> None:
        """Показать фактический режим исполнения и флаги подсистем.

        Снимок приходит прикладным запросом: UI не читает репозитории,
        `PersistenceHandle` и политики напрямую.
        """
        status = await container.get_runtime_status_query.execute()
        self.execution_mode = status.execution_mode
        self.persistence_backend = status.persistence_backend
        self.proposals_backend = status.proposals_backend
        mcp = await self._mcp_state()
        if mcp is not None:
            mcp.mcp_enabled = status.mcp_enabled
        try:
            notifications = await self.get_state(NotificationsState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            notifications = None
        if notifications is not None:
            notifications.notifications_enabled = status.notifications_enabled

    async def _load_section(self, container: AppContainer, *, user_id: str) -> None:
        """Загрузить read-модели только текущего раздела.

        Переход по навигации не должен тянуть все панели: на удалённой БД это
        заметная задержка, а часть данных (MCP, память) не нужна открытому
        экрану.
        """
        loaders: dict[str, tuple[Any, ...]] = {
            'memory': (self._load_memories,),
            'mcp': (self._load_mcp,),
            # Проверка показывает предложение и область изменения, а после
            # решения — статус из журнала и возможность продолжить запуск.
            'review': (self._load_decisions,),
            'history': (
                self._load_conversations,
                self._load_decisions,
            ),
            'settings': (self._load_llm_providers, self._load_cli_tokens, self._load_automations),
        }
        # Очередь решений и активные запуски читает оболочка (счётчики рейла),
        # поэтому они обновляются на каждом разделе, а не только на «Сегодня».
        common_loaders: list[Callable[..., Awaitable[None]]] = [self._load_pending, self._load_runs]
        if self.section == 'today':
            common_loaders.append(self._load_today_research)
        await self._run_loaders(common_loaders, container, user_id=user_id)
        section_loaders: list[Callable[..., Awaitable[None]]] = list(loaders.get(self.section, ()))
        if self.section == 'goals':
            section_loaders.append(self._load_goals_section)
        elif self.section == 'research':
            section_loaders.append(self._load_research_section)
        if section_loaders:
            await self._run_loaders(tuple(section_loaders), container, user_id=user_id)

    async def _run_loaders(
        self,
        loaders: Sequence[Callable[..., Awaitable[None]]],
        container: AppContainer,
        *,
        user_id: str,
    ) -> None:
        """Выполнить независимые загрузчики панелей параллельно.

        Notice каждого загрузчика собирается отдельно и применяется после
        завершения в исходном порядке — первое сообщение не зависит от того,
        какой запрос ответил раньше. Исключение первого по порядку загрузчика
        поднимается после завершения остальных.
        """
        if not loaders:
            return
        if len(loaders) == 1:
            await loaders[0](container, user_id=user_id)
            return

        async def _one(loader: Callable[..., Awaitable[None]]) -> tuple[list[tuple[str, str]], Exception | None]:
            sink: list[tuple[str, str]] = []
            token = _NOTICE_COLLECTOR.set(sink)
            try:
                await loader(container, user_id=user_id)
            except Exception as exc:  # noqa: BLE001 - соседние панели не отменяются из-за одной
                return sink, exc
            finally:
                _NOTICE_COLLECTOR.reset(token)
            return sink, None

        results = await asyncio.gather(*(_one(loader) for loader in loaders))
        first_error: Exception | None = None
        for sink, error in results:
            for text, kind in sink:
                self._set_notice(text, kind)
            if error is not None and first_error is None:
                first_error = error
        if first_error is not None:
            raise first_error

    async def _load_today_research(self, container: AppContainer, *, user_id: str) -> None:
        """Для стартового экрана не загружать тексты вопросов в публичное состояние."""
        runs = await self._runs_state()
        if runs is None:
            return
        rows = await today_research(container, user_id=user_id, locale=self.locale)
        if self.section == 'today' and self.user_id in {'', user_id}:
            runs.research_overview = rows or []
            runs.research_overview_failed = rows is None

    async def _load_goals_section(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать цели раздела в `GoalsState`."""
        goals = await self.get_state(GoalsState)
        await goals.load_section_data(container, user_id=user_id)

    async def _load_research_section(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать исследовательские задачи раздела в `ResearchTasksState`."""
        research = await self._research_state()
        if research is not None:
            research.locale = self.locale
            await research.load_section_data(container, user_id=user_id)

    def _route_proposal_id(self) -> str:
        """Предложение из текущего URL; пусто — экран показывает всю очередь."""
        return router_param(self.router, 'proposal_id')

    async def _load_after_decision(self, container: AppContainer, *, user_id: str) -> None:
        """Обновить панели, на которые влияет решение HITL."""
        await self._load_pending(container, user_id=user_id)
        await self._load_runs(container, user_id=user_id)
        await self._load_decisions(container, user_id=user_id)

    async def _load_mcp(self, container: AppContainer, *, user_id: str, keep_notice: bool = False) -> None:
        """Прочитать MCP-каталог в `McpState`: токены остаются в его private-state."""
        mcp = await self._mcp_state()
        if mcp is None:
            return
        mcp.locale = self.locale
        await mcp.load_section_data(container, user_id=user_id, keep_notice=keep_notice)

    def _reload_after_action(
        self,
        loader: Callable[..., Awaitable[None]],
        container: AppContainer,
        user_id: str,
    ) -> Callable[[], Awaitable[None]]:
        """Перечитать раздел, сохранив сообщение о действии.

        Результат операции относится к тому, что пользователь только что сделал:
        обычная загрузка раздела (`_load_section`, «Обновить») его сбрасывает.
        """
        return lambda: loader(container, user_id=user_id, keep_notice=True)

    async def _load_llm_providers(self, container: AppContainer, *, user_id: str, keep_notice: bool = False) -> None:
        """Прочитать LLM-провайдеров в `LlmSettingsState`: ключи не публикуются."""
        llm = await self._llm_state()
        if llm is None:
            return
        llm.locale = self.locale
        await llm.load_section_data(container, user_id=user_id, keep_notice=keep_notice)

    async def _load_automations(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать автоматизации только при открытии настроек владельца."""
        automations = await self._neighbour_state(AutomationsState)
        if automations is not None:
            automations.locale = self.locale
            await automations.load_section_data(container, user_id=user_id)

    async def reset_automations_state(self) -> None:
        """Снять черновик расписания и данные предыдущего пользователя."""
        automations = await self._neighbour_state(AutomationsState)
        if automations is not None:
            automations.reset_content()

    async def _load_cli_tokens(self, container: AppContainer, *, user_id: str, keep_notice: bool = False) -> None:
        """Прочитать токены CLI в `CliTokensState`: сырое значение здесь не выдаётся."""
        tokens = await self._cli_tokens_state()
        if tokens is None:
            return
        tokens.locale = self.locale
        await tokens.load_section_data(container, user_id=user_id, keep_notice=keep_notice)

    async def _docs_state(self) -> DocsState | None:
        """Соседний `DocsState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(DocsState)

    async def reset_docs_state(self) -> None:
        """Публичный сброс `DocsState` для lifecycle удаления аккаунта."""
        docs = await self._docs_state()
        if docs is not None:
            docs.reset_content()

    async def _reset_docs_state(self) -> None:
        """Сбросить соседний `DocsState` при утрате/смене principal."""
        docs = await self._docs_state()
        if docs is not None:
            docs.reset_content()

    async def _research_state(self) -> ResearchTasksState | None:
        """Соседний `ResearchTasksState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(ResearchTasksState)

    async def _runs_state(self) -> RunsState | None:
        """Соседний `RunsState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(RunsState)

    async def reset_runs_state(self) -> None:
        """Публичный сброс `RunsState` для lifecycle удаления аккаунта."""
        runs = await self._runs_state()
        if runs is not None:
            runs.reset_content()

    async def _reset_runs_state(self) -> None:
        """Сбросить соседний `RunsState` при утрате/смене principal."""
        runs = await self._runs_state()
        if runs is not None:
            runs.reset_content()

    async def _mcp_state(self) -> McpState | None:
        """Соседний `McpState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(McpState)

    async def _llm_state(self) -> LlmSettingsState | None:
        """Соседний `LlmSettingsState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(LlmSettingsState)

    async def _cli_tokens_state(self) -> CliTokensState | None:
        """Соседний `CliTokensState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(CliTokensState)

    async def reset_mcp_state(self) -> None:
        """Публичный сброс `McpState` для lifecycle удаления аккаунта."""
        mcp = await self._mcp_state()
        if mcp is not None:
            mcp.reset_content()

    async def reset_llm_state(self) -> None:
        """Публичный сброс `LlmSettingsState` для lifecycle удаления аккаунта."""
        llm = await self._llm_state()
        if llm is not None:
            llm.reset_content()

    async def reset_cli_tokens_state(self) -> None:
        """Публичный сброс `CliTokensState` для lifecycle удаления аккаунта."""
        tokens = await self._cli_tokens_state()
        if tokens is not None:
            tokens.reset_content()

    async def _reset_cli_tokens_state(self) -> None:
        """Сбросить соседний `CliTokensState` при утрате/смене principal."""
        tokens = await self._cli_tokens_state()
        if tokens is not None:
            tokens.reset_content()

    async def _reset_mcp_state(self) -> None:
        """Сбросить соседний `McpState` при утрате/смене principal."""
        mcp = await self._mcp_state()
        if mcp is not None:
            mcp.reset_content()

    async def _reset_llm_state(self) -> None:
        """Сбросить соседний `LlmSettingsState` при утрате/смене principal."""
        llm = await self._llm_state()
        if llm is not None:
            llm.reset_content()

    async def _load_decisions(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать историю решений в `RunsState`."""
        runs = await self._runs_state()
        if runs is None:
            return
        runs.locale = self.locale
        await runs._load_decisions_data(container, user_id=user_id)

    async def _neighbour_state(self, state_class: type[_StateT]) -> _StateT | None:
        """Соседний substate; вне event-контекста дерева нет."""
        try:
            return await self.get_state(state_class)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            return None

    async def _memory_state(self) -> MemoryState | None:
        """Соседний `MemoryState`; вне event-контекста дерева нет."""
        return await self._neighbour_state(MemoryState)

    async def reset_memory_state(self) -> None:
        """Публичный сброс `MemoryState` для lifecycle удаления аккаунта."""
        await self._reset_memory_state()

    async def _reset_memory_state(self) -> None:
        """Сбросить соседний `MemoryState` при утрате/смене principal."""
        memory = await self._memory_state()
        if memory is not None:
            memory.reset_content()

    async def _load_memories(self, container: AppContainer, *, user_id: str, keep_notice: bool = False) -> None:
        """Прочитать память через `MemoryState`: обзор, куратор и текущая вкладка."""
        memory = await self._memory_state()
        if memory is None:
            return
        memory.locale = self.locale
        await memory.load_section_data(container, user_id=user_id, keep_notice=keep_notice)

    async def _apply_memory_route_query(self, container: AppContainer, *, user_id: str) -> None:
        """Применить query уведомления (`?tab=history&revision=N&proposal=...`) к памяти."""
        memory = await self._memory_state()
        if memory is None:
            return
        memory.locale = self.locale
        tab = router_param(self.router, 'tab')
        revision = router_param(self.router, 'revision')
        proposal = router_param(self.router, 'proposal')
        if not tab and not revision and not proposal:
            return
        await memory.apply_route_query(
            container,
            user_id=user_id,
            tab=tab,
            revision=revision,
            proposal=proposal,
        )

    async def _load_pending(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать очередь решений в `RunsState`."""
        runs = await self._runs_state()
        if runs is None:
            return
        runs.locale = self.locale
        await runs._load_pending_data(container, user_id=user_id, notify=self._set_notice)

    async def _load_runs(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать историю запусков в `RunsState`."""
        runs = await self._runs_state()
        if runs is None:
            return
        runs.locale = self.locale
        await runs._load_runs_data(container, user_id=user_id, notify=self._set_notice)

    async def _load_conversations(self, container: AppContainer, *, user_id: str) -> None:
        """Прочитать список разговоров в `RunsState`."""
        runs = await self._runs_state()
        if runs is None:
            return
        runs.locale = self.locale
        await runs._load_conversations_data(container, user_id=user_id, notify=self._set_notice)
