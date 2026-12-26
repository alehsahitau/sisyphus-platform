"""Оркестратор рабочей области: маршрут, HITL-переходы и общий notice.

Данные разделов живут в соседних substates (`GoalsState`, `NotificationsState`,
`MemoryState`, `McpState`, `LlmSettingsState`, `RunsState`); здесь остаются
навигация, загрузка текущего раздела, решения HITL и общие для экрана сообщения.
Слой только читает application-запросы и вызывает существующие use cases. Он не
исполняет граф и не пишет в БД напрямую: решения HITL остаются durable, а
продолжение запуска передаётся в `ChatState` (единственный владелец follower'а).
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации обработчиков в рантайме
from typing import Any

import reflex as rx

from src.application.errors import ApplicationError, BusyError
from src.application.identity.user_locale import DEFAULT_LOCALE, SUPPORTED_LOCALES
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import (
    SECTIONS,
    is_known_route,
    router_path,
    section_from_path,
    section_route,
)
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections import (
    approvals as approvals_section,
    lifecycle as lifecycle_section,
)
from src.ui_reflex.workspace.state_helpers import _NOTICE_COLLECTOR, _WorkspaceStateHelpersMixin

_log = get_logger(__name__)


class WorkspaceState(_WorkspaceStateHelpersMixin, rx.State):
    """Навигация и read-модели рабочей области."""

    section: str = 'today'
    #: Язык интерфейса из подтверждённой сессии. Зеркало `I18nState` для рендера;
    #: нужен и слоям read-моделей, чтобы даты форматировались по локали аккаунта.
    locale: str = DEFAULT_LOCALE

    notice: str = ''
    #: Тон сообщения: `error`, `success` или `info`. Заливку выбирает компонент.
    notice_kind: str = 'info'
    #: Notice адресован целевому экрану редиректа и переживает один сменный route.
    _notice_survives_route: bool = False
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
        path = router_path(self.router)
        if not is_known_route(path):
            self._notify(resolve('nav.section_not_found', self.locale), 'error')
            yield rx.redirect(section_route('today'), replace=True)
            return
        previous = self.section
        self.section = section_from_path(path)
        if previous != self.section:
            await self._clear_departed_section_notice(previous)
            # Сообщение прошлого раздела — исход его действия, а не состояние
            # нового экрана: глобальная плашка не должна переживать переход.
            if not self._notice_survives_route:
                self._notify('', 'info')
                self.notice_kind = 'info'
        self._notice_survives_route = False
        self.mobile_menu_open = False
        # Адрес проверки — часть URL, а не выбора в списке: смена раздела
        # сбрасывает прошлый идентификатор, иначе Back показал бы чужое.
        runs = await self._runs_state()
        if runs is not None:
            runs.review_proposal_id = self._route_proposal_id() if self.section == 'review' else ''
            runs.review_conflict = ''
        async for _ in self._primary_load():
            yield
        # Повторный клик по «Документация» уже на этом разделе обрабатывает
        # toggle_docs (возврат к оглавлению); не открываем первый документ заново.
        if self.section == 'docs' and previous != 'docs':
            docs = await self._docs_state()
            if docs is not None:
                docs.clear_document()
            await self._refresh_docs()
            if docs is not None and docs.docs and not docs.docs_selected:
                await docs.open_doc(docs.docs[0]['path'])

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
        if self.section == 'memory':
            await self._apply_memory_route_query(container, user_id=user_id)

    @rx.event
    async def open_section(self, section: str) -> Any:
        """Переключить раздел, загрузить данные и обновить URL."""
        if section not in SECTIONS:
            return None
        route = section_route(section)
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
            docs = await self._docs_state()
            if docs is not None and docs.docs and not docs.docs_selected:
                await docs.open_doc(docs.docs[0]['path'])
        await self._load_section(get_app_container(), user_id=user_id)
        await self._load_notifications_state(get_app_container(), user_id=user_id)
        if router_path(self.router) != route:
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

    def show_route_notice(self, message: str, kind: str = 'error') -> None:
        """Показать сообщение на экране, куда ведёт SPA-переход.

        Обычная смена раздела гасит общую плашку; здесь сообщение адресовано
        целевому маршруту и переживает ровно один переход.
        """
        self._notify(message, kind)
        self._notice_survives_route = bool(message)

    @rx.event
    def dismiss_notice(self) -> None:
        """Закрыть общее сообщение раздела кнопкой пользователя."""
        self._notify('', 'info')
        self.notice_kind = 'info'
        self._notice_survives_route = False

    def _notify(self, text: str, kind: str = 'info') -> None:
        """Показать служебное сообщение с тоном.

        Тон отделён от текста: одна и та же строка каталога может быть отказом и
        подтверждением, а заливка — единственный визуальный признак разницы.
        Пустой текст сбрасывает сообщение, тон при этом не важен.
        """
        self.notice = text
        if text:
            self.notice_kind = kind
        else:
            self._notice_survives_route = False

    def _set_notice(self, text: str, kind: str = 'error') -> None:
        """Не перезаписывать более конкретное сообщение (например, результат решения)."""
        collector = _NOTICE_COLLECTOR.get()
        if collector is not None:
            collector.append((text, kind))
            return
        if not self.notice:
            self._notify(text, kind)
