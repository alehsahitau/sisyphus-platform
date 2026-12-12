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
from typing import Any

import reflex as rx

from src.application.errors import ApplicationError, BusyError
from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.infrastructure.config.reflex import ReflexSettings
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import feedback as chat_feedback, hitl as chat_hitl, models as chat_models
from src.ui_reflex.chat.activity_state import ActivityUiState
from src.ui_reflex.chat.conversation import BUSY_STATUSES, FOLLOW_POLICY, ConversationCore
from src.ui_reflex.i18n import format_short_datetime, resolve, translate_error
from src.ui_reflex.projection import STOP_STATUSES, ChatView, approval_view, share_link_view
from src.ui_reflex.workspace.sections.errors import execution_unavailable_notice

_log = get_logger(__name__)

__all__ = [
    'BUSY_STATUSES',
    'CHAT_ROUTE',
    'FOLLOW_POLICY',
    'ActivityUiState',
    'ChatState',
    'conversation_route',
]

#: Снимок политики UI-адаптера (`config/reflex.toml`): читается один раз, чтобы
#: все параметры одного запуска брались из одного источника.
_SETTINGS = ReflexSettings.load()

#: Размер страницы списка разговоров.
HISTORY_PAGE_SIZE = _SETTINGS.history.page_size

#: Канонический адрес списка чатов; разговор адресуется `/chat/<id>`.
CHAT_ROUTE = '/chat'


def conversation_route(conversation_id: str) -> str:
    """Адрес разговора: без id — список чатов, с id — конкретный разговор."""
    return f'{CHAT_ROUTE}/{conversation_id}' if conversation_id else CHAT_ROUTE


def _share_expiry_label(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись срока действия ссылки."""
    return format_short_datetime(value, locale) if value is not None else '—'


def _sharing_enabled() -> bool:
    """Вернуть, разрешены ли ссылки на разговор.

    Ошибка конфигурации закрывает шаринг: capability-ссылка не должна
    появиться из-за сбоя чтения настройки.
    """
    try:
        return bool(ReflexSettings.load().sharing.enabled)
    except Exception as exc:  # noqa: BLE001 - UI не должен падать из-за настройки
        _log.warning(
            'reflex: настройка шаринга не прочитана',
            extra={'error_type': type(exc).__name__},
        )
        return False


class ChatState(ConversationCore, rx.State):
    """Основной чат: проекция, история разговоров и ссылки на них."""

    conversations: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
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
    def use_starter(self, text: str) -> Any:
        """Подставить подсказку в черновик и вернуть фокус полю, не отправляя ход."""
        self.selected_agent_id = ''
        self.draft = text
        return rx.call_script("document.querySelector('[data-chat-input]')?.focus()")

    @rx.event
    def set_history_open(self, value: bool) -> None:
        """Открыть или закрыть шторку истории на узком экране."""
        self.history_open = value

    @rx.event
    def close_history(self) -> None:
        """Закрыть шторку истории после выбора разговора."""
        self.history_open = False

    @rx.event
    async def on_load(self) -> Any:  # noqa: C901 - ветки маршрута, разговора и каталога
        """Подготовить рантайм, восстановить разговор из URL и начать чтение журнала."""
        self.share_enabled = _sharing_enabled()
        user_id = await self._principal()
        if user_id is None:
            self._reset_after_auth()
            return
        self._principal_user_id = user_id
        conversation_id = str(dict(self.router.page.params or {}).get('conversation_id') or '')
        route_is_chat = self._on_chat_route()
        # Композер живёт и на стартовом экране: без каталога его селектор
        # моделей пуст, хотя это тот же компонент, что в чате.
        route_has_composer = route_is_chat or self._on_today_route()
        if route_is_chat and conversation_id and self._keeps_live_view(conversation_id):
            # SPA-переход в уже открытый разговор (редирект после хода или HITL)
            # не перечитывает ленту: follower продолжает с текущего курсора.
            # Каталог моделей — исключение: провайдера могли добавить в настройках.
            await chat_models.load_model_options(self, get_app_container(), user_id=user_id, locale=self.locale)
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
                yield rx.redirect('/history')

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
        self.share_url = f'{origin}/share/{token}'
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
        if str(self.router.page.path or '') == CHAT_ROUTE:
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
            self._notify(resolve('chat.notice.conversation_deleted', self.locale), 'success')
            yield rx.redirect(CHAT_ROUTE)
            return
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
            return
        self._reset_view()
        self.active_conversation = ''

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

    async def _open_conversation(self, conversation_id: str, *, force: bool) -> Any:  # noqa: PLR0911 - линейные отказы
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
        self.selected_agent_id = str(getattr(page.conversation, 'agent_id', '') or '')
        ratings = await chat_feedback.load_feedback(
            get_app_container(),
            user_id=user_id,
            conversation_id=page.conversation.conversation_id,
        )
        self._messages = [
            {
                'role': item.role,
                'text': item.content,
                'caveat': item.caveat,
                'run_id': item.run_id,
                'rating': str(ratings.get(item.run_id, 0)),
            }
            for item in page.messages
        ]
        # История приходит без журнала шагов: лента строится только из сообщений,
        # иначе после reload пузыри не отрисуются (timeline — источник рендера).
        history_view = ChatView()
        history_view.messages = [dict(item) for item in self._messages]
        self.timeline = [dict(item) for item in history_view.timeline]
        self._notify('', 'info')
        await self._load_share_links()
        run_state = await self._read_run_state(container, user_id=user_id)
        if run_state is None:
            return
        if run_state.active is None:
            # Терминальный запуск живёт только в durable-записях: без этой ветки
            # после reload экран показывал бы «готов» и терял причину исхода.
            if run_state.terminal is not None:
                self._restore_terminal(run_state.terminal)
            # Очередь принадлежит конкретному запуску: после смены разговора
            # показываем только то, что сервер отдаёт для восстановленного run.
            await self._load_outbox(user_id)
            return
        snapshot = run_state.active
        try:
            proposals = await container.get_proposals_query.execute(
                proposal_ids=tuple(chat_hitl.approval_ids(list(snapshot.events))),
                actor_user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - карточки не должны рвать открытие чата
            _log.error(
                'reflex: карточки HITL не загружены',
                extra={
                    'conversation_id': self._conversation_id,
                    'proposal_ids': chat_hitl.approval_ids(list(snapshot.events)),
                    'error_type': type(exc).__name__,
                },
                exc_info=True,
            )
            proposals = ()
        cards = {proposal.proposal_id: approval_view(proposal, locale=self.locale) for proposal in proposals}
        self._apply_snapshot(snapshot, cards)
        await self._load_outbox(user_id)
        if self.status in STOP_STATUSES:
            return
        yield type(self).follow_run

    def _on_chat_route(self) -> bool:
        """Текущий маршрут — чат: `/chat` или `/chat/<id>`.

        `router.page.path` — шаблон маршрута (`/chat/[conversation_id]`), поэтому
        проверяется префикс, а не конкретный URL. Без метаданных маршрута
        (юнит-фейк) признаком чата остаётся загруженный `conversation_id`.
        """
        page = getattr(self.router, 'page', None)
        path = str(getattr(page, 'path', '') or '')
        if path:
            return path == CHAT_ROUTE or path.startswith(f'{CHAT_ROUTE}/')
        params = dict(getattr(page, 'params', None) or {})
        return bool(params.get('conversation_id'))

    def _on_today_route(self) -> bool:
        """Текущий маршрут — стартовый экран: `/` или `/today`.

        Селектор моделей в композере общий с чатом, поэтому каталог нужен и
        здесь: иначе чип «Параметры» открывается без вариантов выбора.
        """
        page = getattr(self.router, 'page', None)
        path = str(getattr(page, 'path', '') or '')
        return path in {'/', '/today'}

    def _keeps_live_view(self, conversation_id: str) -> bool:
        """Разговор уже открыт, и наблюдение за его запуском не завершено."""
        return conversation_id == self.active_conversation and bool(self._run_id)

    def _route_to_conversation(self, conversation_id: str) -> Any:
        """SPA-переход на адрес открытого разговора; `None` — переход не нужен.

        Адрес меняется только у подтверждённого разговора: отказ в доступе или
        пустой id оставляют текущий URL, чтобы не закреплять чужой ресурс.
        """
        if not conversation_id or self.active_conversation != conversation_id:
            return None
        target = conversation_route(conversation_id)
        if str(self.router.page.path or '') == target:
            return None
        return rx.redirect(target)

    def _post_turn_redirect(self, conversation_id: str) -> Any:
        """Закрепить разговор в адресе основного чата."""
        return self._route_to_conversation(conversation_id)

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
        workspace.notice = message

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
