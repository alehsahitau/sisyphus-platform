"""Оркестратор рабочей области: маршрут, HITL-переходы и общий notice.

Данные разделов живут в соседних substates (`GoalsState`, `NotificationsState`,
`MemoryState`, `McpState`, `LlmSettingsState`, `RunsState`); здесь остаются
навигация, загрузка текущего раздела, решения HITL и общие для экрана сообщения.
Слой только читает application-запросы и вызывает существующие use cases. Он не
исполняет граф и не пишет в БД напрямую: решения HITL остаются durable, а
продолжение запуска передаётся в `ChatState` (единственный владелец follower'а).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable  # noqa: TC003 - Reflex резолвит аннотации обработчиков в рантайме
from typing import TYPE_CHECKING, Any, TypeVar

import reflex as rx

from src.application.errors import ApplicationError, BusyError
from src.application.identity.user_locale import DEFAULT_LOCALE, SUPPORTED_LOCALES, normalize_locale
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import (
    SECTION_ROUTES,
    SECTIONS,
    is_known_route,
    section_from_path,
)
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections import (
    approvals as approvals_section,
    lifecycle as lifecycle_section,
)

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)


#: Разделы, чьё локальное сообщение живёт в собственном substate.
_NOTICE_SUBSTATES: dict[str, type[rx.State]] = {
    'docs': DocsState,
    'goals': GoalsState,
    'memory': MemoryState,
    'mcp': McpState,
    'settings': LlmSettingsState,
    'research': ResearchTasksState,
}

_StateT = TypeVar('_StateT', bound=rx.State)


class WorkspaceState(rx.State):
    """Навигация и read-модели рабочей области."""

    section: str = 'today'
    #: Язык интерфейса из подтверждённой сессии. Зеркало `I18nState` для рендера;
    #: нужен и слоям read-моделей, чтобы даты форматировались по локали аккаунта.
    locale: str = DEFAULT_LOCALE

    notice: str = ''
    #: Тон сообщения: `error`, `success` или `info`. Заливку выбирает компонент.
    notice_kind: str = 'info'
    #: Идёт первичная загрузка раздела: раздел показывает скелетон, а не «пусто».
    loading: bool = False
    user_id: str = ''
    execution_mode: str = ''
    persistence_backend: str = ''
    proposals_backend: str = ''
    auth_mode: str = 'HttpOnly session (local)'
    sidebar_open: bool = True
    mobile_menu_open: bool = False

    @rx.event
    async def on_load(self) -> AsyncIterator[None]:
        """Инициализировать рантайм и загрузить read-модели workspace."""
        self.section = 'today'
        async for _ in self._primary_load():
            yield

    @rx.event
    async def on_load_route(self) -> AsyncIterator[Any]:
        """Загрузить workspace и восстановить раздел из URL."""
        path = str(self.router.page.path or '')
        if not is_known_route(path):
            self._notify(resolve('nav.section_not_found', self.locale), 'error')
            yield rx.redirect('/today')
            return
        previous = self.section
        self.section = section_from_path(path)
        if previous != self.section:
            await self._clear_departed_section_notice(previous)
        self.mobile_menu_open = False
        # Адрес проверки — часть URL, а не выбора в списке: смена раздела
        # сбрасывает прошлый идентификатор, иначе Back показал бы чужое.
        runs = await self._runs_state()
        if runs is not None:
            runs.review_proposal_id = self._route_proposal_id() if self.section == 'review' else ''
            runs.review_conflict = ''
        if self.section == 'review':
            # Статус прошлого экрана не относится к проверке: экран сам сообщает
            # результат решения или отказ.
            self._notify('', 'info')
        async for _ in self._primary_load():
            yield
        if self.section == 'docs':
            docs = await self._docs_state()
            if docs is not None:
                docs.clear_document()
            await self._refresh_docs()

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

    async def _on_load_impl(self) -> None:
        """Общая загрузка principal и read-моделей."""
        user_id = await self._principal()
        if user_id is None:
            self._reset_after_auth()
            await self._reset_goals_state()
            await self._reset_research_state()
            await self._reset_notifications_state()
            await self._reset_memory_state()
            await self._reset_mcp_state()
            await self._reset_llm_state()
            await self._reset_cli_tokens_state()
            await self._reset_runs_state()
            await self._reset_docs_state()
            return
        try:
            container = get_app_container()
            await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        except Exception as exc:  # noqa: BLE001 - UI показывает причину, а не падает
            _log.debug('workspace: рантайм не инициализирован', extra={'error_type': type(exc).__name__})
            self._notify(resolve('workspace.init_failed', self.locale), 'error')
            await self._reset_notifications_state()
            return
        self.user_id = user_id
        await self._sync_runtime(container)
        await self._load_notifications_state(container, user_id=user_id)
        await self._load_section(container, user_id=user_id)

    @rx.event
    async def open_section(self, section: str) -> Any:
        """Переключить раздел, загрузить данные и обновить URL."""
        if section not in SECTIONS:
            return None
        route = SECTION_ROUTES.get(section)
        user_id = await self._principal()
        if user_id is None:
            return None
        previous = self.section
        self.section = section
        if previous != section:
            await self._clear_departed_section_notice(previous)
        self._notify('', 'info')
        self.mobile_menu_open = False
        if section == 'docs':
            await self._refresh_docs()
        await self._load_section(get_app_container(), user_id=user_id)
        await self._load_notifications_state(get_app_container(), user_id=user_id)
        if route is not None and str(self.router.page.path or '') != route:
            return rx.redirect(route)
        return None

    @rx.event
    def toggle_sidebar(self) -> None:
        """Свернуть или развернуть боковую панель разделов."""
        self.sidebar_open = not self.sidebar_open

    @rx.event
    def set_mobile_menu_open(self, is_open: bool) -> None:
        """Открыть или закрыть мобильное меню-шторку."""
        self.mobile_menu_open = is_open

    @rx.event
    def close_mobile_menu(self) -> None:
        """Закрыть мобильное меню-шторку после выбора пункта."""
        self.mobile_menu_open = False

    @rx.event
    async def open_support(self) -> Any:
        """Закрыть мобильную шторку и открыть чат поддержки в виджете.

        Пункт рейла — не раздел: состояние шторки живёт здесь, а сам диалог
        поддержки — в `SupportChatState`, поэтому основной чат не сбрасывается.
        """
        self.mobile_menu_open = False
        yield SupportChatState.start_support()

    @rx.event
    async def toggle_docs(self) -> None:
        """Повторный клик по «Документация» возвращает к оглавлению."""
        self.mobile_menu_open = False
        docs = await self._docs_state()
        if self.section == 'docs' and docs is not None and docs.docs_selected:
            docs.clear_document()

    async def _refresh_docs(self) -> None:
        """Перечитать навигацию по справке в `DocsState`."""
        docs = await self._docs_state()
        if docs is None:
            return
        docs.locale = self.locale
        await docs.load_documents()

    @rx.event
    async def refresh(self) -> None:
        """Перечитать только текущий раздел и колокольчик.

        «Обновить» на экране не тянет панели других разделов: их данные здесь
        не видны, а на удалённой БД это заметная задержка.
        """
        user_id = await self._principal()
        if user_id is None:
            return
        self._notify('', 'info')
        container = get_app_container()
        await self._load_section(container, user_id=user_id)
        await self._load_notifications_state(container, user_id=user_id)

    @rx.event
    async def set_locale(self, locale: str | list[str]) -> None:
        """Сохранить язык интерфейса владельца сессии и переключить зеркало.

        Владелец берётся только из проверенной сессии: клиент передаёт язык, но
        не идентификатор пользователя. Пока запись в профиль не подтверждена,
        зеркало не меняется — иначе после reload интерфейс вернулся бы к RU и
        выглядел сломанным. `segmented_control` присылает `str | list[str]`,
        поэтому список нормализуется до одного кода.
        """
        candidate = str((locale[0] if isinstance(locale, list) and locale else locale) or '').strip().lower()
        if candidate not in SUPPORTED_LOCALES:
            self._notify(resolve('settings.language_failed', self.locale), 'error')
            return
        principal: Any = await self.get_state(PrincipalState)
        user_id = str(await principal.ensure_valid() or '')
        if not user_id:
            self._notify(resolve('auth.required', self.locale), 'error')
            return
        try:
            await get_app_container().set_locale_use_case.execute(user_id=user_id, locale=candidate)
        except ApplicationError as exc:
            self._notify(translate_error(exc.code, candidate, message=exc.message), 'error')
            _log.warning(
                'workspace: язык интерфейса отклонён',
                extra={'user_id': user_id, 'code': exc.code, 'error_type': type(exc).__name__},
            )
            return
        except Exception as exc:  # noqa: BLE001 - UI показывает причину, а не падает
            self._notify(resolve('settings.language_failed', self.locale), 'error')
            _log.error(
                'workspace: язык интерфейса не сохранён',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return
        principal.locale = candidate
        self.locale = candidate
        i18n = await self.get_state(I18nState)
        i18n.apply_locale(candidate)
        for state_cls in (
            GoalsState,
            ResearchTasksState,
            NotificationsState,
            MemoryState,
            McpState,
            LlmSettingsState,
            RunsState,
            DocsState,
        ):
            try:
                mirror = await self.get_state(state_cls)
            except Exception:  # noqa: BLE001, S112 - вне event-контекста зеркала нет
                continue
            mirror.locale = candidate
        self._notify(resolve('settings.language_saved', candidate), 'success')

    @rx.event
    async def set_palette(self, palette: str | list[str]) -> None:
        """Сохранить схему оформления в профиль и применить к интерфейсу.

        Владелец берётся из проверенной сессии; пока запись не подтверждена,
        `PrincipalState` не меняется — иначе после reload интерфейс вернулся бы
        к схеме поставки. Список сегментов нормализуется до одного имени.
        """
        candidate = str((palette[0] if isinstance(palette, list) and palette else palette) or '').strip().lower()
        principal: Any = await self.get_state(PrincipalState)
        user_id = str(await principal.ensure_valid() or '')
        if not user_id:
            self._notify(resolve('auth.required', self.locale), 'error')
            return
        try:
            await get_app_container().set_palette_use_case.execute(user_id=user_id, palette=candidate)
        except ApplicationError as exc:
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            _log.warning(
                'workspace: схема оформления отклонена',
                extra={'user_id': user_id, 'code': exc.code, 'palette': candidate},
            )
            return
        except Exception as exc:  # noqa: BLE001 - UI показывает причину, а не падает
            self._notify(resolve('settings.palette_failed', self.locale), 'error')
            _log.error(
                'workspace: схема оформления не сохранена',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return
        principal.palette = candidate
        self._notify(resolve('settings.palette_saved', self.locale), 'success')

    @rx.event
    async def open_conversation(self, conversation_id: str) -> Any:
        """Открыть разговор в чате (навигация не отменяет активный run)."""
        if not conversation_id:
            return
        self.section = 'chat'
        yield ChatState.open_conversation_force(conversation_id)

    @rx.event
    async def delete_conversation(self, conversation_id: str) -> Any:
        """Удалить разговор из «Истории» и перечитать связанные списки.

        Удаление снимает и запуски чата, поэтому перечитываются оба окна:
        строка «Запуски» этого разговора больше не существует. Открытая лента
        гасится через `ChatState`: `on_load` раздела её не сбрасывает.
        """
        target = str(conversation_id or '').strip()
        if not target:
            return
        user_id = await self._principal()
        if user_id is None:
            return
        container = get_app_container()
        try:
            await container.delete_conversation_use_case.execute(user_id=user_id, conversation_id=target)
        except BusyError as exc:
            _log.warning(
                'workspace: удаление разговора отклонено',
                extra={'user_id': user_id, 'conversation_id': target, 'code': exc.code},
            )
            self._notify(resolve('workspace.history.notice_conversation_busy', self.locale), 'info')
            return
        except ApplicationError as exc:
            _log.warning(
                'workspace: разговор не удалён',
                extra={
                    'user_id': user_id,
                    'conversation_id': target,
                    'code': exc.code,
                    'error_type': type(exc).__name__,
                },
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        except Exception as exc:  # noqa: BLE001 - граница адаптера: раздел не должен падать
            _log.error(
                'workspace: разговор не удалён',
                extra={'user_id': user_id, 'conversation_id': target, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            self._notify(resolve('workspace.history.notice_conversation_delete_failed', self.locale), 'error')
            return
        self._notify(resolve('workspace.history.notice_conversation_deleted', self.locale), 'success')
        await self._load_conversations(container, user_id=user_id)
        await self._load_runs(container, user_id=user_id)
        yield ChatState.forget_conversation(target)

    @rx.event
    async def open_run(self, conversation_id: str) -> Any:
        """Открыть разговор, к которому относится запуск."""
        if not conversation_id:
            return
        self.section = 'chat'
        yield ChatState.open_conversation_force(conversation_id)

    @rx.event
    async def decide(self, proposal_id: str, decision: str) -> Any:
        """Решить HITL из очереди и продолжить запуск через чат."""
        runs = await self._runs_state()
        if runs is not None and runs.deciding:
            return
        if runs is not None:
            runs.deciding = True
        try:
            async for event in self._decide_impl(proposal_id, decision, runs):
                yield event
        finally:
            if runs is not None:
                runs.deciding = False

    async def _decide_impl(self, proposal_id: str, decision: str, runs: RunsState | None) -> Any:
        """Тело решения: вынесено, чтобы флаг `deciding` снимался всегда."""
        user_id = await self._principal_or_notify()
        if user_id is None:
            return
        container = get_app_container()
        conversation_id = await approvals_section.decide(
            self,
            container,
            user_id=user_id,
            proposal_id=proposal_id,
            decision=decision,
            after=lambda: self._load_after_decision(container, user_id=user_id),
            on_error=lambda exc: self._note_review_error(runs, proposal_id, exc),
        )
        if conversation_id:
            self.section = 'chat'
            yield ChatState.open_conversation_force(conversation_id)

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

    @rx.event
    async def decide_review(self, proposal_id: str, decision: str) -> None:
        """Решить HITL, оставаясь на проверке: статус и следующий шаг видны здесь.

        Решение применяет тот же `approvals_section.decide`, что и очередь
        «Сегодня»: durable-запись, resume через worker и защита от повторного
        клика не дублируются. Отличается только навигация — экран проверки не
        уводит в чат, а перечитывает себя и показывает статус из истории
        решений; «В диалог» остаётся отдельным, не блокируемым решением путём.
        """
        runs = await self._runs_state()
        if runs is not None and runs.deciding:
            return
        if runs is not None:
            runs.deciding = True
        try:
            user_id = await self._principal_or_notify()
            if user_id is None:
                return
            container = get_app_container()
            await approvals_section.decide(
                self,
                container,
                user_id=user_id,
                proposal_id=proposal_id,
                decision=decision,
                after=lambda: self._load_after_decision(container, user_id=user_id),
                on_error=lambda exc: self._note_review_error(runs, proposal_id, exc),
            )
            # Общий сценарий оставляет пользователя в чате; на проверке раздел
            # возвращается, иначе при том же URL рендерился бы чат.
            self.section = 'review'
        finally:
            if runs is not None:
                runs.deciding = False

    @rx.event
    async def reload_review(self) -> None:
        """Перечитать проверку после отказа: очередь, историю решений и запуски."""
        user_id = await self._principal()
        if user_id is None:
            return
        runs = await self._runs_state()
        if runs is not None:
            runs.review_conflict = ''
        self._notify('', 'info')
        await self._load_section(get_app_container(), user_id=user_id)

    @rx.event
    async def retry_resume(self, run_id: str) -> Any:
        """Повторить безопасное продолжение после сбоя resume.

        План строится только если все решения последнего batch'а уже durable;
        повторное применение правок не выполняется.
        """
        user_id = await self._principal_or_notify()
        if user_id is None:
            return
        container = get_app_container()
        conversation_id = await approvals_section.retry_resume(
            self,
            container,
            user_id=user_id,
            run_id=run_id,
            reload_pending=lambda: self._load_pending(container, user_id=user_id),
            reload_runs=lambda: self._load_runs(container, user_id=user_id),
        )
        if conversation_id:
            yield ChatState.open_conversation_force(conversation_id)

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

    async def _run_secrets(self, container: AppContainer, *, user_id: str) -> dict[str, str] | None:
        """Ключи сессии для HITL-resume: только нужное текущему запуску.

        LLM-ключ — выбранного провайдера, MCP-токены — включённых серверов,
        у которых есть разрешённые инструменты. Чужие ключи в worker не уходят.
        """
        merged: dict[str, str] = {}
        mcp = await self._mcp_state()
        if mcp is not None:
            merged.update(await mcp._enabled_secrets_for_run(container, user_id=user_id))
        llm = await self._llm_state()
        if llm is not None:
            secret = await llm._selected_secret()
            if secret:
                merged.update(secret)
        return merged or None

    @rx.event
    async def reset_after_auth(self) -> None:
        """Очистить read-модели при смене пользователя."""
        self._reset_after_auth()
        await self._reset_goals_state()
        await self._reset_research_state()
        await self._reset_notifications_state()
        await self._reset_memory_state()
        await self._reset_mcp_state()
        await self._reset_llm_state()
        await self._reset_cli_tokens_state()
        await self._reset_runs_state()
        await self._reset_docs_state()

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
            # У настроек два локальных сообщения — модели и CLI-токены. Уход из
            # раздела гасит и одноразовый показ токена: credential не должен
            # оставаться в состоянии вкладки.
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
        memory = await self._memory_state()
        if memory is not None:
            memory.memory_read_enabled = status.memory_read_enabled
            memory.memory_write_enabled = status.memory_write_enabled
            memory.memory_procedural_enabled = status.memory_procedural_enabled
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
            'today': (self._load_pending, self._load_runs),
            'memory': (self._load_memories,),
            'mcp': (self._load_mcp,),
            # Проверка показывает предложение и область изменения, а после
            # решения — статус из журнала и возможность продолжить запуск.
            'review': (self._load_pending, self._load_decisions, self._load_runs),
            'history': (
                self._load_conversations,
                self._load_runs,
                self._load_decisions,
            ),
            # Шторка истории живёт в `ChatState.conversations`, «История» — отдельный
            # экран; второй запрос списка на `/chat` был дублем.
            'settings': (self._load_llm_providers, self._load_cli_tokens),
        }
        for loader in loaders.get(self.section, ()):
            await loader(container, user_id=user_id)
        if self.section == 'goals':
            goals = await self.get_state(GoalsState)
            await goals.load_section_data(container, user_id=user_id)
        if self.section == 'research':
            research = await self._research_state()
            if research is not None:
                research.locale = self.locale
                await research.load_section_data(container, user_id=user_id)

    def _route_proposal_id(self) -> str:
        """Предложение из текущего URL; пусто — экран показывает всю очередь."""
        return str(dict(self.router.page.params or {}).get('proposal_id') or '')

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
        """Прочитать память через `MemoryState`: список не зависит от read-флага."""
        memory = await self._memory_state()
        if memory is None:
            return
        memory.locale = self.locale
        await memory.load_section_data(container, user_id=user_id, keep_notice=keep_notice)

    @rx.event
    async def delete_account(self, form_data: dict[str, str] | None = None) -> Any:
        """Удалить аккаунт и все данные после явного подтверждения."""
        user_id = await self._principal()
        if user_id is None:
            return
        removed = await lifecycle_section.delete_account(
            self,
            get_app_container(),
            user_id=user_id,
            form_data=form_data,
        )
        if removed:
            yield PrincipalState.logout  # EventHandler Reflex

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

    def _notify(self, text: str, kind: str = 'info') -> None:
        """Показать служебное сообщение с тоном.

        Тон отделён от текста: одна и та же строка каталога может быть отказом и
        подтверждением, а заливка — единственный визуальный признак разницы.
        Пустой текст сбрасывает сообщение, тон при этом не важен.
        """
        self.notice = text
        if text:
            self.notice_kind = kind

    def _set_notice(self, text: str, kind: str = 'error') -> None:
        """Не перезаписывать более конкретное сообщение (например, результат решения)."""
        if not self.notice:
            self._notify(text, kind)
