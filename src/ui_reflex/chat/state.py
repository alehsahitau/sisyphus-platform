"""Состояние основного чата: маршрут, история, ссылки и проекция ленты.

Общая механика диалога (приём хода, журнал запуска, HITL, очередь и отмена)
живёт в `ConversationCore`; здесь — то, что принадлежит только разделу «Чат»:
список разговоров и шторка истории, ссылки на разговор, маршрутизация и
загрузка каталога моделей для композера.

Reuse-слой: `src.application` use cases и `src.bootstrap` container. UI не трогает
БД и не исполняет агента — в worker-режиме он только принимает запуск
(`AcceptTurnUseCase`) и читает `app.run_events` по курсору.

Границы:
    * auth — HttpOnly-сессия через `PrincipalState`: opaque-токен выдаёт HTTP-роут,
      JS его не видит, а состояние читает cookie из handshake. `user_id` и роль
      берутся только из проверенной сессии;
    * `conversation_id` — сгенерированный сервером идентификатор разговора;
      список чатов и их сообщения читаются из `app.conversations`/`app.messages`
      поэтому история переживает перезагрузку страницы;
    * polling останавливается, если клиент отключился.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import reflex as rx

from src.application.errors import ApplicationError, BusyError
from src.application.events import RunStatus
from src.application.identity.user_locale import DEFAULT_LOCALE
from src.application.shared.query_limits import MAX_WORKSPACE_PAGE
from src.bootstrap import get_app_container
from src.infrastructure.config.reflex import ReflexSettings
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import (
    agents as chat_agents,
    background_tasks as chat_background_tasks,
    branch as chat_branch,
    drafts as chat_drafts,
    feedback as chat_feedback,
    fork_groups as chat_fork_groups,
    models as chat_models,
    wire as chat_wire,
)
from src.ui_reflex.chat.activity_state import ActivityUiState
from src.ui_reflex.chat.approval_forms import decision_note
from src.ui_reflex.chat.conversation import BUSY_STATUSES, FOLLOW_POLICY, ConversationCore
from src.ui_reflex.chat.history_rows import history_message_row
from src.ui_reflex.chat.sharing_flag import _sharing_enabled
from src.ui_reflex.chat.watch_state import run_activity_events as _run_activity_events
from src.ui_reflex.i18n import format_short_datetime, resolve, translate_error
from src.ui_reflex.projection import (
    STOP_STATUSES,
    ChatView,
    activity_group_from_events,
    share_link_view,
    terminal_restore_notice,
)
from src.ui_reflex.projection.chat import approval_receipts_from_events
from src.ui_reflex.workspace.navigation import (
    ROOT_ROUTE,
    SHARE_ROUTE,
    conversation_route,
    router_param,
    router_path,
    router_route_id,
    section_route,
)
from src.ui_reflex.workspace.sections.errors import execution_unavailable_notice

if TYPE_CHECKING:
    from collections.abc import Sequence

_log = get_logger(__name__)

__all__ = [
    'BUSY_STATUSES',
    'CHAT_ROUTE',
    'FOLLOW_POLICY',
    'STARTER_PROMPT_KEYS',
    'ActivityUiState',
    'ChatState',
    'conversation_route',
]

#: Промпты стартовых сценариев платформы: id сценария → ключ каталога i18n.
STARTER_PROMPT_KEYS: dict[str, str] = {
    'plan': 'chat.welcome.starter_1_prompt',
    'memory': 'chat.welcome.starter_2_prompt',
    'web': 'chat.welcome.starter_3_prompt',
}

#: Снимок политики UI-адаптера (`ReflexSettings`: env и дефолты класса): читается
#: один раз, чтобы все параметры одного запуска брались из одного источника.
_SETTINGS = ReflexSettings.load()

#: Размер страницы списка разговоров.
HISTORY_PAGE_SIZE = _SETTINGS.history.page_size

#: Канонический адрес списка чатов; разговор адресуется `/chat/<id>`.
CHAT_ROUTE = section_route('chat')


def _share_expiry_label(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись срока действия ссылки."""
    return format_short_datetime(value, locale) if value is not None else '—'


def _last_completed_run_id(messages: Sequence[Any], *, active_run_id: str) -> str:
    """Запуск последнего завершённого хода: ответ, не принадлежащий активному run.

    Активный запуск переигрывается из журнала целиком, поэтому его группа шагов
    восстанавливается отдельно; восстановление последнего завершённого хода не
    должно перехватить его `run_id`.
    """
    for message in reversed(messages):
        run_id = str(getattr(message, 'run_id', '') or '')
        if getattr(message, 'role', '') == 'assistant' and run_id and run_id != active_run_id:
            return run_id
    return ''


class ChatState(ConversationCore, rx.State):
    """Основной чат: проекция, история разговоров и ссылки на них."""

    @classmethod
    def supports_fork(cls) -> bool:
        """Основной чат умеет ответвлять диалог."""
        return True

    @classmethod
    def supports_rewrite(cls) -> bool:
        """Основной чат умеет переписывать последнюю реплику в новой ветке."""
        return True

    @classmethod
    def supports_composer_context(cls) -> bool:
        """Основной чат умеет прикреплять объект через меню «Контекст»."""
        return True

    @classmethod
    def supports_file_attachments(cls) -> bool:
        """Основной чат умеет прикреплять ограниченные текстовые файлы к черновику."""
        return True

    conversations: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Каталог продуктовых агентов для переключателя welcome: метаданные из application.
    agent_options: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    active_conversation: str = ''
    #: Ссылка на read-only просмотр создаётся только владельцем разговора.
    share_enabled: bool = True
    share_url: str = ''
    share_notice: str = ''
    #: Тон сообщения в панели «Поделиться»: успех и отказ не одного цвета.
    share_notice_kind: str = 'info'
    share_links: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Мобильная шторка истории разговоров (на десктопе история постоянная).
    history_open: bool = False

    @rx.var
    def has_conversations(self) -> bool:
        """Есть ли сохранённые разговоры в истории."""
        return bool(self.conversations)

    @rx.var
    def show_agent_switcher(self) -> bool:
        """Показывать ли выбор агента: один общий агент не требует переключателя."""
        return len(self.agent_options) > 1

    @rx.var
    def notice_visible(self) -> bool:
        """Показывать ли верхнюю плашку notice: inline-исход и HITL её заменяют.

        Пустой текст скрыт. Терминальный сбой/отмена/прерывание уже показаны
        строкой под репликой пользователя, а пауза HITL с карточками —
        информационным дублем, поэтому верхний баннер им не нужен.
        """
        if not self.notice:
            return False
        outcome_statuses = {
            RunStatus.FAILED.value,
            RunStatus.CANCELLED.value,
            RunStatus.INTERRUPTED.value,
        }
        if self.status in outcome_statuses and any(item.get('kind') == 'status' for item in self.timeline):
            return False
        awaiting_with_cards = (
            self.status == RunStatus.AWAITING_DECISION.value and bool(self.approvals) and self.notice_kind == 'info'
        )
        return not awaiting_with_cards

    @rx.var
    def effective_agent_id(self) -> str:
        """Агент, который уйдёт в ход: явный выбор либо серверный дефолт.

        Пустой `selected_agent_id` не заменяется здесь на имя агента в
        `modes`: серверный fallback остаётся источником истины, а подсветка
        переключателя показывает дефолтного агента каталога.
        """
        if self.selected_agent_id:
            return self.selected_agent_id
        return next(
            (item['agent_id'] for item in self.agent_options if item.get('is_default') == 'true'),
            '',
        )

    @rx.var
    def conversation_title(self) -> str:
        """Тема открытого разговора: заголовок из списка чатов, иначе пусто.

        Заголовок приходит вместе со списком (`_load_conversations`), который
        перечитывается на загрузке, приёме хода и удалении, поэтому отдельного
        поля не нужно: тема не отстаёт от хранилища.
        """
        return next(
            (item['title'] for item in self.conversations if item['conversation_id'] == self.active_conversation),
            '',
        )

    @rx.var
    def can_share(self) -> bool:
        """Можно ли создать ссылку: разговор выбран и шаринг включён."""
        return bool(self.active_conversation) and self.share_enabled

    @rx.var
    def has_share_link(self) -> bool:
        """Есть ли только что созданная ссылка для показа и копирования."""
        return self.share_url != ''

    @rx.var
    def has_share_links(self) -> bool:
        """Есть ли у разговора неотозванные ссылки."""
        return bool(self.share_links)

    @rx.var
    def show_share_panel(self) -> bool:
        """Показывать ли панель ссылок (свежая ссылка или список)."""
        return self.share_notice != '' or bool(self.share_links)

    @rx.event
    def use_starter(self, scenario_id: str) -> Any:
        """Заполнить черновик промптом стартового сценария, не меняя агента.

        Сценарий — подсказка черновика, а не выбор агента: текст берётся из
        каталога i18n, а отредактировать и отправить его решает пользователь.
        Фокус переводится в поле ввода; неизвестный сценарий ничего не меняет.
        """
        prompt_key = STARTER_PROMPT_KEYS.get(scenario_id)
        if prompt_key is None:
            return None
        self.draft = resolve(prompt_key, self.locale)
        return rx.call_script(
            'document.querySelector(\'[data-chat-surface="main"] [data-chat-input], [data-chat-input]\')?.focus()'
        )

    @rx.event
    def select_agent(self, agent_id: str) -> None:
        """Выбрать агента для следующих ходов, не трогая черновик и ленту."""
        self.selected_agent_id = agent_id

    @rx.event
    async def start_fork(self, run_id: str) -> Any:
        """Начать черновик ответвления от финального ответа без записи на сервер.

        Логика и проверка сессии вынесены в `chat.branch`, как и у остальных
        событий-делегатов; модель, reasoning и агент переживают переход в новый
        черновик, а серверный разговор создаётся только первым `send`.
        """
        return await chat_branch.start_fork(self, run_id)

    @rx.event
    def set_history_open(self, value: bool) -> None:
        """Открыть или закрыть шторку истории на узком экране."""
        self.history_open = value

    @rx.event
    def close_history(self) -> None:
        """Закрыть шторку истории после выбора разговора."""
        self.history_open = False

    @rx.event
    async def on_load(self) -> Any:  # noqa: C901, PLR0912 - ветки маршрута, разговора и каталога
        """Подготовить рантайм, восстановить разговор из URL и начать чтение журнала."""
        self.share_enabled = _sharing_enabled()
        user_id = await self._principal()
        if user_id is None:
            self._reset_after_auth()
            return
        self._principal_user_id = user_id
        conversation_id = router_param(self.router, 'conversation_id')
        task_id = router_param(self.router, 'task') if self._on_chat_route() else ''
        route_is_chat = self._on_chat_route()
        if not route_is_chat:
            # Уход с маршрута чата останавливает наблюдение: открытого разговора
            # на экране больше нет, а фоновая петля продолжила бы читать БД.
            self._stop_watcher()
        # Композер живёт и на стартовом экране: без каталога его селектор
        # моделей пуст, хотя это тот же компонент, что в чате.
        route_has_composer = route_is_chat or self._on_today_route()
        if route_is_chat and conversation_id and self._keeps_live_view(conversation_id):
            # SPA-переход в уже открытый разговор (редирект после хода или HITL)
            # не перечитывает ленту: follower продолжает с текущего курсора.
            # Каталог моделей — исключение: провайдера могли добавить в настройках.
            await chat_models.load_model_options(self, get_app_container(), user_id=user_id, locale=self.locale)
            await chat_agents.load_agent_options(self, get_app_container())
            yield type(self).watch_conversation
            return
        try:
            container = get_app_container()
            await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        except Exception as exc:  # noqa: BLE001 - UI должен показать причину, а не упасть
            _log.debug('reflex: рантайм не инициализирован', extra={'error_type': type(exc).__name__})
            self._notify(resolve('chat.notice.runtime_init_failed', self.locale), 'error')
            return
        status = await container.get_runtime_status_query.execute()
        if status.execution_mode != 'worker':
            self._notify(execution_unavailable_notice(status.fallback_reason, self.locale), 'error')
        # Каталог моделей и разговоры нужны только композеру и шторке истории:
        # на `/docs`, `/history` это лишние чтения провайдеров и таблицы чатов.
        if route_has_composer:
            await chat_models.load_model_options(self, container, user_id=user_id, locale=self.locale)
            await chat_agents.load_agent_options(self, container)
        if route_is_chat:
            loaded = await self._load_conversations(container, user_id=user_id)
            if loaded is not None:
                self.conversations = loaded
        if route_is_chat and conversation_id:
            # Deep link: открываем разговор и, если есть активный run, читаем журнал.
            async for event in self._open_conversation(conversation_id, force=True):
                yield event
            if self.active_conversation != conversation_id:
                # Чужой или удалённый разговор не подтверждаем: общий ответ и уход.
                self._notify(resolve('chat.notice.conversation_unavailable', self.locale), 'error')
                await self._set_workspace_notice(resolve('chat.notice.conversation_unavailable', self.locale))
                yield rx.redirect(section_route('history'), replace=True)
                return
        if route_is_chat and task_id and not conversation_id:
            # Ссылка уведомления сбрасывает прежний разговор: иначе отмена уйдёт
            # с чужим `parent_conversation_id` и получит «не найдено».
            if self._conversation_id or self.active_conversation or self._watching_conversation_id:
                self._reset_view()
                self._principal_user_id = user_id
                self.active_conversation = ''
            await chat_background_tasks.load_focused_background_task(
                self,
                container,
                user_id=user_id,
                task_id=task_id,
            )

    def _set_share_notice(self, text: str, kind: str = 'error') -> None:
        """Записать сообщение панели ссылок вместе с тоном."""
        self.share_notice = text
        self.share_notice_kind = kind

    @rx.event
    async def create_share_link(self) -> Any:
        """Создать read-only ссылку на текущий разговор и скопировать её."""
        if not self.share_enabled:
            self._set_share_notice(resolve('chat.notice.share_disabled', self.locale))
            return
        user_id = await self._principal()
        if user_id is None:
            self._set_share_notice(resolve('chat.notice.auth_required', self.locale))
            return
        if not self._conversation_id:
            self._set_share_notice(resolve('chat.notice.start_conversation', self.locale))
            return
        try:
            share, token = await get_app_container().create_conversation_share_use_case.execute(
                user_id=user_id,
                conversation_id=self._conversation_id,
            )
        except ApplicationError as exc:
            self._set_share_notice(translate_error(exc.code, self.locale, message=exc.message))
            return
        except Exception as exc:  # noqa: BLE001 - граница адаптера
            _log.warning('reflex: ссылка на разговор не создана', extra={'error_type': type(exc).__name__})
            self._set_share_notice(resolve('chat.notice.share_create_failed', self.locale))
            return
        origin = str(self.router.url.origin or '').rstrip('/')
        self.share_url = f'{origin}{SHARE_ROUTE}/{token}'
        self._set_share_notice(
            resolve(
                'chat.share.created',
                self.locale,
                expires=_share_expiry_label(share.expires_at, self.locale),
            ),
            'success',
        )
        await self._load_share_links()
        yield rx.set_clipboard(self.share_url)

    @rx.event
    async def extend_share_link(self, share_id: str) -> None:
        """Продлить ссылку ещё на 24 часа от текущего момента."""
        if not self.share_enabled:
            self._set_share_notice(resolve('chat.notice.share_disabled', self.locale))
            return
        user_id = await self._principal()
        if user_id is None:
            self._set_share_notice(resolve('chat.notice.auth_required', self.locale))
            return
        if not self._conversation_id:
            self._set_share_notice(resolve('chat.notice.start_conversation', self.locale))
            return
        try:
            record = await get_app_container().extend_conversation_share_use_case.execute(
                user_id=user_id,
                conversation_id=self._conversation_id,
                share_id=share_id,
            )
        except ApplicationError as exc:
            self._set_share_notice(translate_error(exc.code, self.locale, message=exc.message))
            return
        except Exception as exc:  # noqa: BLE001 - граница адаптера
            _log.warning('reflex: ссылка не продлена', extra={'error_type': type(exc).__name__})
            self._set_share_notice(resolve('chat.notice.share_extend_failed', self.locale))
            return
        self._set_share_notice(
            resolve(
                'chat.share.extended',
                self.locale,
                expires=_share_expiry_label(record.expires_at, self.locale),
            ),
            'success',
        )
        await self._load_share_links()

    async def _load_share_links(self) -> None:
        """Обновить состояние ссылок текущего разговора для панели."""
        if not self._conversation_id or not self.share_enabled:
            self.share_links = []
            return
        user_id = self._principal_user_id or await self._principal()
        if user_id is None:
            self.share_links = []
            return
        try:
            records = await get_app_container().list_conversation_shares_query.execute(
                user_id=user_id,
                conversation_id=self._conversation_id,
            )
        except Exception as exc:  # noqa: BLE001 - панель не должна ломать чат
            _log.warning('reflex: ссылки не прочитаны', extra={'error_type': type(exc).__name__})
            self.share_links = []
            return
        now = datetime.now(tz=UTC)
        self.share_links = [share_link_view(record, now=now, locale=self.locale) for record in records]

    @rx.event
    async def revoke_share_links(self) -> None:
        """Отозвать все активные ссылки текущего разговора."""
        if not self.share_enabled:
            self._set_share_notice(resolve('chat.notice.share_disabled', self.locale))
            return
        user_id = await self._principal()
        if user_id is None:
            self._set_share_notice(resolve('chat.notice.auth_required', self.locale))
            return
        if not self._conversation_id:
            self._set_share_notice(resolve('chat.notice.start_conversation', self.locale))
            return
        try:
            revoked = await get_app_container().revoke_conversation_shares_use_case.execute(
                user_id=user_id,
                conversation_id=self._conversation_id,
            )
        except ApplicationError as exc:
            self._set_share_notice(translate_error(exc.code, self.locale, message=exc.message))
            return
        except Exception as exc:  # noqa: BLE001 - граница адаптера
            _log.warning('reflex: ссылки не отозваны', extra={'error_type': type(exc).__name__})
            self._set_share_notice(resolve('chat.notice.share_revoke_failed', self.locale))
            return
        self.share_url = ''
        self._set_share_notice(
            resolve('chat.share.revoked', self.locale, count=revoked)
            if revoked
            else resolve('chat.share.none_active', self.locale),
            'success',
        )
        await self._load_share_links()

    @rx.event
    def new_chat(self) -> Any:
        """Начать новый разговор и вернуть адрес списка чатов."""
        if self.status in BUSY_STATUSES:
            return None
        self._reset_view()
        self.active_conversation = ''
        # Новый чат начинается с чистого поля: черновик слота `new` сбрасывается.
        chat_drafts.clear_key(self, chat_drafts.DRAFT_NEW_KEY)
        self.draft = ''
        if router_path(self.router) == CHAT_ROUTE:
            return None
        return rx.redirect(CHAT_ROUTE)

    @rx.event
    async def delete_conversation(self, conversation_id: str) -> Any:
        """Удалить разговор владельца; удаление открытого чата уводит на новый.

        Отказ по активному запуску не гасит ленту: пользователь должен увидеть
        причину и решить, остановить ответ или принять решение, а не потерять
        текущий экран.
        """
        target = str(conversation_id or '').strip()
        if not target:
            return
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        container = get_app_container()
        try:
            await container.delete_conversation_use_case.execute(user_id=user_id, conversation_id=target)
        except BusyError as exc:
            _log.warning(
                'reflex: удаление разговора отклонено',
                extra={'user_id': user_id, 'conversation_id': target, 'code': exc.code},
            )
            self._notify(resolve('chat.notice.conversation_busy', self.locale), 'info')
            return
        except ApplicationError as exc:
            _log.warning(
                'reflex: разговор не удалён',
                extra={
                    'user_id': user_id,
                    'conversation_id': target,
                    'code': exc.code,
                    'error_type': type(exc).__name__,
                },
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        except Exception as exc:  # noqa: BLE001 - граница адаптера: UI показывает причину
            _log.error(
                'reflex: разговор не удалён',
                extra={'user_id': user_id, 'conversation_id': target, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            self._notify(resolve('chat.notice.conversation_delete_failed', self.locale), 'error')
            return
        loaded = await self._load_conversations(container, user_id=user_id)
        if loaded is not None:
            self.conversations = loaded
        if target in {self._conversation_id, self.active_conversation}:
            self._reset_view()
            self.active_conversation = ''
            chat_drafts.clear_key(self, target)
            chat_drafts.restore(self, '')
            self._notify(resolve('chat.notice.conversation_deleted', self.locale), 'success')
            yield rx.redirect(CHAT_ROUTE, replace=True)
            return
        chat_drafts.clear_key(self, target)
        self._notify(resolve('chat.notice.conversation_deleted', self.locale), 'success')

    @rx.event
    def forget_conversation(self, conversation_id: str) -> None:
        """Сбросить ленту удалённого разговора, не трогая другой открытый чат.

        Нужен удалению из раздела «История»: `on_load` там открытый чат не
        сбрасывает, и без этого в `/chat` осталась бы лента уже удалённого
        разговора.
        """
        target = str(conversation_id or '').strip()
        if not target:
            return
        if target not in {self._conversation_id, self.active_conversation}:
            chat_drafts.clear_key(self, target)
            return
        self._reset_view()
        self.active_conversation = ''
        chat_drafts.clear_key(self, target)
        chat_drafts.restore(self, '')

    @rx.event
    async def open_conversation(self, conversation_id: str) -> Any:
        """Загрузить выбранный разговор из истории (без обхода активного run)."""
        async for event in self._open_conversation(conversation_id, force=False):
            yield event
        redirect = self._route_to_conversation(conversation_id)
        if redirect is not None:
            yield redirect

    @rx.event
    async def open_conversation_force(self, conversation_id: str) -> Any:
        """Открыть разговор даже во время активного run и закрепить его в URL.

        Навигация не отменяет run: новый follower подхватит активный запуск
        выбранного разговора, а старый остановится по смене `_run_id`.
        """
        async for event in self._open_conversation(conversation_id, force=True):
            yield event
        redirect = self._route_to_conversation(conversation_id)
        if redirect is not None:
            yield redirect

    async def _hydrate_message_outcomes(self, container: Any, *, user_id: str, conversation_id: str) -> None:  # noqa: C901
        """Привязать исходы отмены и ошибок к репликам пользователя после reload.

        История сообщений хранит только текст и `run_id`; статус читается из
        истории запусков, чтобы под репликой оставалась причина, а не подряд
        идущие вопросы без ответа.
        """
        query = getattr(container, 'list_runs_query', None)
        if query is None:
            return
        try:
            runs = await query.execute(user_id=user_id, limit=MAX_WORKSPACE_PAGE)
        except Exception as exc:  # noqa: BLE001 - подсказка хода не должна ломать открытие чата
            _log.warning(
                'reflex: исходы запусков для ленты не прочитаны',
                extra={'conversation_id': conversation_id, 'error_type': type(exc).__name__},
            )
            return
        outcomes: dict[str, tuple[str, str]] = {}
        for run in runs:
            if run.conversation_id != conversation_id:
                continue
            status = run.status.value
            if status not in {'cancelled', 'failed', 'interrupted'}:
                continue
            detail = ''
            if status != 'cancelled':
                detail, _ = terminal_restore_notice(
                    status, {}, run.error_code or '', run.error_message or '', self.locale
                )
            outcomes[run.run_id] = (status, detail)
        if not outcomes:
            return
        last_user_by_run: dict[str, int] = {}
        for index, message in enumerate(self._messages):
            if message.get('role') == 'user' and message.get('run_id') in outcomes:
                last_user_by_run[str(message['run_id'])] = index
        for run_id, index in last_user_by_run.items():
            status, detail = outcomes[run_id]
            self._messages[index]['terminal_status'] = status
            self._messages[index]['terminal_detail'] = detail

    async def _hydrate_last_turn(
        self, container: Any, *, user_id: str, run_id: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
        """Восстановить группу шагов и журнальные квитанции HITL последнего хода.

        Читается только журнал указанного запуска: полная история шагов после
        reload не нужна, старые ходы остаются за ленивой «Историей».
        """
        query = getattr(container, 'get_run_snapshot_query', None)
        if query is None or not run_id:
            return None, []
        try:
            events = await _run_activity_events(query, run_id=run_id, user_id=user_id)
            group = activity_group_from_events(events, run_id=run_id, locale=self.locale, logger=_log)
            receipts = approval_receipts_from_events(events, run_id=run_id, locale=self.locale, logger=_log)
            return group, receipts
        except ApplicationError as exc:
            _log.warning(
                'reflex: шаги завершённого хода не прочитаны',
                extra={'conversation_id': self._conversation_id, 'run_id': run_id, 'code': exc.code},
            )
            return None, []
        except Exception as exc:  # noqa: BLE001 - восстановление шагов не ломает открытие чата
            # Сбой проекционной сборки деградирует до пустой группы, а не роняет чат.
            _log.warning(
                'reflex: шаги завершённого хода не восстановлены',
                extra={'conversation_id': self._conversation_id, 'run_id': run_id, 'error_type': type(exc).__name__},
            )
            return None, []

    async def _hydrate_step_group(self, container: Any, *, user_id: str, run_id: str) -> dict[str, Any] | None:
        """Восстановить только группу шагов завершённого хода (обёртка для совместимости)."""
        group, _receipts = await self._hydrate_last_turn(container, user_id=user_id, run_id=run_id)
        return group

    async def _load_decision_notes(
        self,
        container: Any,
        *,
        user_id: str,
        receipts: list[dict[str, str]],
    ) -> dict[str, dict[str, str]]:
        """Дочитать owner-scoped решения для квитанций последнего хода.

        Запрос идёт только по `proposal_id` из журнальных квитанций и проверяет
        владельца; причина отказа остаётся в решении, а не в событии
        `approval.resolved`.
        """
        query = getattr(container, 'get_proposal_decisions_query', None)
        if query is None or not receipts:
            return {}
        proposal_ids: list[str] = []
        for receipt in receipts:
            raw = str(receipt.get('proposal_ids') or '')
            if not raw:
                receipt_id = str(receipt.get('receipt_id') or '')
                raw = receipt_id.split(':', 1)[1] if ':' in receipt_id else ''
            proposal_ids.extend(part.strip() for part in raw.split(',') if part.strip())
        unique_ids = tuple(dict.fromkeys(proposal_ids))
        if not unique_ids:
            return {}
        try:
            decisions = await query.execute(proposal_ids=unique_ids, actor_user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - квитанция не должна ломать открытие чата
            _log.warning(
                'reflex: решения для квитанций не прочитаны',
                extra={'conversation_id': self._conversation_id, 'error_type': type(exc).__name__},
            )
            return {}
        notes: dict[str, dict[str, str]] = {}
        for proposal_id, decision in decisions.items():
            note = decision_note(decision)
            if note is not None:
                notes[str(proposal_id)] = note
        return notes

    async def _open_conversation(self, conversation_id: str, *, force: bool) -> Any:  # noqa: PLR0911, PLR0915 - линейные отказы
        """Загрузить разговор и, если есть активный run, начать его чтение."""
        if (self.status in BUSY_STATUSES and not force) or not conversation_id:
            return
        user_id = await self._principal()
        if user_id is None:
            self._notify(resolve('chat.notice.auth_required', self.locale), 'error')
            return
        try:
            container = get_app_container()
            page = await container.get_conversation_page_query.execute(
                user_id=user_id,
                conversation_id=str(conversation_id),
            )
        except ApplicationError as exc:
            _log.warning(
                'reflex: разговор не открыт',
                extra={
                    'user_id': user_id,
                    'conversation_id': str(conversation_id),
                    'code': exc.code,
                    'error_type': type(exc).__name__,
                },
            )
            self._notify(translate_error(exc.code, self.locale, message=exc.message), 'error')
            return
        except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
            _log.error(
                'reflex: история не прочитана',
                extra={'conversation_id': str(conversation_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            self._notify(resolve('chat.notice.load_failed', self.locale), 'error')
            return
        self._reset_view()
        # `_reset_view` чистит principal: восстанавливаем его после очистки,
        # иначе `follow_run` выйдет по guard'у и журнал не будет читаться.
        self._principal_user_id = user_id
        self._conversation_id = page.conversation.conversation_id
        self._thread_id = page.conversation.thread_id
        self.active_conversation = page.conversation.conversation_id
        chat_drafts.restore(self, page.conversation.conversation_id)
        chat_branch.apply_page_branch(self, page)
        self.selected_agent_id = str(getattr(page.conversation, 'agent_id', '') or '')
        ratings = await chat_feedback.load_feedback(
            get_app_container(),
            user_id=user_id,
            conversation_id=page.conversation.conversation_id,
        )
        visible_messages = [item for item in page.messages if not item.is_system_origin]
        self._messages = [
            history_message_row(item, rating=str(ratings.get(item.run_id, 0))) for item in visible_messages
        ]
        await chat_background_tasks.load_background_tasks(
            self,
            container,
            user_id=user_id,
            conversation_id=page.conversation.conversation_id,
        )
        await self._hydrate_message_outcomes(
            container,
            user_id=user_id,
            conversation_id=page.conversation.conversation_id,
        )
        # Позиция истории — база для триггера «появились новые сообщения».
        self._watch_message_seq = page.messages[-1].seq if page.messages else 0
        self._notify('', 'info')
        await self._load_share_links()
        await chat_fork_groups.load_fork_groups(self, container, user_id=user_id)
        run_state = await self._read_run_state(container, user_id=user_id)
        active_run_id = run_state.active.run.run_id if run_state is not None and run_state.active is not None else ''
        step_group, receipts = await self._hydrate_last_turn(
            container,
            user_id=user_id,
            run_id=_last_completed_run_id(page.messages, active_run_id=active_run_id),
        )
        self._approval_notes = await self._load_decision_notes(container, user_id=user_id, receipts=receipts)
        # История приходит без журнала шагов: лента строится из сообщений, одной
        # восстановленной группы последнего хода и его квитанций HITL; старые
        # ходы — за «Историей».
        history_view = ChatView(
            messages=[dict(item) for item in self._messages],
            _archived_groups=[step_group] if step_group is not None else [],
            receipts=[dict(item) for item in receipts],
            decision_notes={key: dict(value) for key, value in self._approval_notes.items()},
            locale=self.locale,
        )
        # `_sync` публикует карту раньше ленты: `timeline` ссылается на
        # `activity_groups[run_id]`, поэтому тот же порядок держим и здесь.
        self._step_groups = history_view.group_headers()
        self.activity_groups = history_view.group_rows()
        self._receipts = [dict(item) for item in history_view.receipts]
        self.timeline = cast(
            'list[dict[str, str]]',
            chat_wire.normalize_timeline_citations([dict(item) for item in history_view.timeline]),
        )
        if run_state is None:
            return
        if run_state.active is None:
            # Терминальный запуск живёт только в durable-записях: без этой ветки
            # после reload экран показывал бы «готов» и терял причину исхода.
            if run_state.terminal is not None:
                self._restore_terminal(run_state.terminal)
                # Восстановленный терминал уже сверен с историей. Активный
                # запуск сюда не пишется: после его завершения watcher один раз
                # перечитает историю и восстановит исход.
                self._watch_latest = run_state.terminal.run.run_id
            # Очередь принадлежит конкретному запуску: после смены разговора
            # показываем только то, что сервер отдаёт для восстановленного run.
            await self._load_outbox(user_id)
            yield type(self).watch_conversation
            return
        snapshot = run_state.active
        cards = await self._cards_for_events(container, user_id=user_id, events=snapshot.events)
        self._apply_snapshot(snapshot, cards)
        self._watch_attached[snapshot.run.run_id] = snapshot.run.status.value
        await self._load_outbox(user_id)
        if self.status in STOP_STATUSES:
            yield type(self).watch_conversation
            return
        yield type(self).follow_run
        yield type(self).watch_conversation

    def _on_chat_route(self) -> bool:
        """Текущий маршрут — чат: `/chat` или `/chat/<id>`.

        В Reflex 0.12.1 `route_id` (и прежний `page.path`) — matched route
        pattern (`/chat/[conversation_id]`), поэтому шаблон проверяется по
        префиксу; браузерный `url.path` — резерв для фейков без `route_id`.
        """
        route = router_route_id(self.router)
        if route:
            return route == CHAT_ROUTE or route.startswith(f'{CHAT_ROUTE}/')
        path = router_path(self.router)
        if path:
            return path == CHAT_ROUTE or path.startswith(f'{CHAT_ROUTE}/')
        return bool(router_param(self.router, 'conversation_id'))

    def _on_today_route(self) -> bool:
        """Текущий маршрут — стартовый экран: `/` или `/today`.

        Селектор моделей в композере общий с чатом, поэтому каталог нужен и
        здесь: иначе чип «Параметры» открывается без вариантов выбора.
        """
        route = router_route_id(self.router)
        if route:
            return route in {ROOT_ROUTE, section_route('today')}
        return router_path(self.router) in {ROOT_ROUTE, section_route('today')}

    def _keeps_live_view(self, conversation_id: str) -> bool:
        """Разговор уже открыт, и наблюдение за его запуском не завершено.

        Пауза `awaiting_decision` и терминал — не живой поток: возврат в
        разговор после решения в `/review` обязан перечитать журнал, иначе
        квитанция и финальный ответ не восстановятся.
        """
        return (
            conversation_id == self.active_conversation
            and bool(self._run_id)
            and self.status in {RunStatus.ACCEPTED.value, RunStatus.RUNNING.value}
        )

    def _route_to_conversation(self, conversation_id: str, *, replace: bool = False) -> Any:
        """SPA-переход на адрес открытого разговора; `None` — переход не нужен.

        Адрес меняется только у подтверждённого разговора: отказ в доступе или
        пустой id оставляют текущий URL, чтобы не закреплять чужой ресурс.
        Сравнение идёт с браузерным путём: `route_id` — шаблон маршрута.
        """
        if not conversation_id or self.active_conversation != conversation_id:
            return None
        target = conversation_route(conversation_id)
        if router_path(self.router) == target:
            return None
        return rx.redirect(target, replace=replace)

    def _post_turn_redirect(self, conversation_id: str) -> Any:
        """Закрепить разговор в адресе основного чата без новой записи истории."""
        return self._route_to_conversation(conversation_id, replace=True)

    async def _set_workspace_notice(self, message: str) -> None:
        """Показать сообщение на странице, куда уводит редирект.

        Соседнее состояние доступно только внутри обработчика события; вне
        event-контекста (юнит-тесты) сообщение остаётся в `ChatState`.
        """
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста (юнит-тесты)
            return
        workspace.show_route_notice(message)

    async def _after_turn_accepted(self, container: Any, *, user_id: str) -> None:
        """Закрепить разговор и обновить список чатов после принятия хода."""
        self.active_conversation = self._conversation_id
        loaded = await self._load_conversations(container, user_id=user_id)
        if loaded is not None:
            self.conversations = loaded

    async def _refresh_history(self, container: Any, *, user_id: str) -> None:
        """Перечитать список разговоров, не пересоздавая открытую историю.

        Пока шторка истории открыта, пользователь взаимодействует со строками:
        замена списка пересоздаёт их и отрывает нажатую кнопку удаления. Запись
        идёт под блокировкой состояния: метод вызывается из фоновой задачи
        follower'а, а не из обработчика события.
        """
        async with self:
            if self.history_open:
                return
        loaded = await self._load_conversations(container, user_id=user_id)
        if loaded is None:
            return
        async with self:
            if self.history_open:
                return
            self.conversations = loaded

    async def _load_conversations(self, container: Any, *, user_id: str) -> list[dict[str, str]] | None:
        """Прочитать список чатов пользователя; `None` при сбое (панель не ломает чат)."""
        try:
            records = await container.list_conversations_query.execute(user_id=user_id, limit=HISTORY_PAGE_SIZE)
        except Exception as exc:  # noqa: BLE001 - панель истории не должна блокировать чат
            _log.warning('reflex: список чатов не прочитан', extra={'error_type': type(exc).__name__})
            return None
        return [
            {
                'conversation_id': item.conversation_id,
                'title': item.title or resolve('chat.history_untitled', self.locale),
                'updated_at': format_short_datetime(item.updated_at, self.locale) if item.updated_at else '',
                'updated_at_iso': item.updated_at.isoformat() if item.updated_at else '',
            }
            for item in records
        ]

    def _reset_after_auth(self) -> None:
        """Сбросить проекцию, историю и черновик без обращения к серверу."""
        super()._reset_after_auth()
        self.conversations = []
        self.active_conversation = ''

    def _reset_view(self) -> None:
        """Очистить проекцию основного чата вместе с панелью ссылок и шторкой."""
        super()._reset_view()
        self.share_url = ''
        self.share_notice = ''
        self.share_notice_kind = 'info'
        self.history_open = False
