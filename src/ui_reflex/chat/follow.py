"""Сопровождение запуска чата: порт `RunFollower` и фоновая петля опроса.

Event-хендлер `follow_run` живёт в `ConversationCore` и наследуется чатом и
поддержкой; здесь — побочные эффекты цикла: снимок журнала, карточки HITL,
проверка живой сессии и сброс run при прекращении наблюдения.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from src.application.events import RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.state import PrincipalState, confirm_session
from src.ui_reflex.chat.follower import FollowStep, RunFollower
from src.ui_reflex.chat.hitl import approval_ids
from src.ui_reflex.chat.watcher import DETACHED
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection import STOP_STATUSES, approval_view
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.wake_bus import get_wake_bus

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.application.runs.dto import RunEventRecord, RunSnapshot
    from src.infrastructure.config.reflex import FollowerSection

_log = get_logger(__name__)

__all__ = ['BUSY_STATUSES', 'follow_run']

#: Статусы, при которых новый ход запрещён (сервер отказывает, UI показывает подсказку).
#: Совпадает с прикладным набором активных статусов разговора.
BUSY_STATUSES: frozenset[str] = frozenset(status.value for status in ACTIVE_RUN_STATUSES)

#: Кэш экземпляра `rx.App` для guard'а по `client_token`.
_APP_INSTANCE: Any = None
#: Guard недоступен (namespace ещё не поднят); логируем один раз, чтобы опрос
#: не спамил на каждом тике. Снова взводится, когда namespace становится доступен.
_GUARD_INACTIVE_LOGGED = False


def _client_alive(token: str) -> bool:
    """Проверить, что у клиента ещё есть открытая сессия.

    `client_token` должен присутствовать в `app.event_namespace.token_to_sid`:
    иначе background-задача продолжает читать БД после закрытия вкладки. Если
    `event_namespace` ещё не создан (тесты, старт приложения) или API недоступен,
    guard не блокирует цикл, но фиксирует это отдельным предупреждением — иначе
    защита молча превращается в no-op.
    """
    global _APP_INSTANCE  # noqa: PLW0603 - процессный синглтон с reset_* для тестов
    if not token:
        return False
    try:
        if _APP_INSTANCE is None:
            from importlib import import_module  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

            from reflex.config import get_config  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

            module = import_module(get_config().module)
            _APP_INSTANCE = module.app
        namespace = _APP_INSTANCE.event_namespace
        if namespace is None:
            _note_guard_inactive('namespace_unavailable')
            return True
        _reset_guard_inactive()
        return token in namespace.token_to_sid
    except Exception as exc:  # noqa: BLE001 - guard не должен ломать сценарий
        _note_guard_inactive(type(exc).__name__)
        return True


def _note_guard_inactive(error_type: str) -> None:
    """Один раз сообщить, что guard клиента не работает и цикл сам не остановится."""
    global _GUARD_INACTIVE_LOGGED  # noqa: PLW0603 - процессный флаг дедупликации лога
    if _GUARD_INACTIVE_LOGGED:
        return
    _GUARD_INACTIVE_LOGGED = True
    _log.warning(
        'reflex: guard клиента неактивен, наблюдение само не остановится',
        extra={'error_type': error_type},
    )


def _reset_guard_inactive() -> None:
    """Снять дедупликацию лога: namespace снова доступен, следующая поломка видна."""
    global _GUARD_INACTIVE_LOGGED  # noqa: PLW0603 - процессный флаг дедупликации лога
    _GUARD_INACTIVE_LOGGED = False


class _SessionGuardPort:
    """Общие проверки живого клиента и сессии для follower'а и watcher'а."""

    _state: Any
    _container: Any
    _token: str
    _user_id: str
    _session_token: str
    _locale: str

    def client_alive(self) -> bool:
        """Проверить, что клиентский сокет ещё открыт."""
        return _client_alive(self._token)

    async def expire_session(self) -> None:
        """Сбросить principal после отзыва сессии, чтобы UI вернулся на вход."""
        try:
            principal: Any = await self._state.get_state(PrincipalState)
            async with principal:
                principal._clear()
        except Exception as exc:  # noqa: BLE001 - отображение не должно падать
            _log.warning('reflex: principal не очищен', extra={'error_type': type(exc).__name__})

    async def session_alive(self) -> bool:
        """Проверить, что серверная сессия не отозвана (кэш `SESSION_RECHECK_SECONDS`).

        Токен взят из состояния при старте polling: в background-задаче доступ к
        substate вне event-контекста недоступен, поэтому `get_state` здесь не
        используется.
        """
        try:
            confirmation = await confirm_session(self._container.auth_service, self._session_token)
        except Exception as exc:  # noqa: BLE001 - недоступная проверка останавливает polling
            _log.error(
                'reflex: сессия не проверена, наблюдение остановлено',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return False
        if confirmation.status == 'revoked':
            _log.warning('reflex: сессия отозвана', extra={'user_id': self._user_id})
            return False
        if confirmation.user_id:
            return str(confirmation.user_id) == self._user_id
        return True

    def clock(self) -> float:
        """Монотонное время (подменяется в тестах через `RunFollower`)."""
        import time  # noqa: PLC0415 - минимальный импорт на границе цикла

        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        """Подождать между опросами; при активном LISTEN/NOTIFY — до сигнала или таймаута.

        Сигнал не отменяет guard'ы: после пробуждения цикл заново проверяет
        `client_alive`/`session_alive`/`is_current`. При `disabled`/`degraded`
        или ошибке шины остаётся обычный `asyncio.sleep` (polling fallback).
        """
        if self._token and notify_runtime.is_active():
            try:
                await get_wake_bus().wait(self._token, seconds)
                return
            except Exception as exc:  # noqa: BLE001 - сбой шины не должен ломать наблюдение
                _log.warning(
                    'reflex: пробуждение недоступно, возврат к polling',
                    extra={'error_type': type(exc).__name__},
                )
        await asyncio.sleep(seconds)

    async def connection(self, status: str, *, reason: str = '') -> None:
        """Записать транспортное состояние, не снимая подтверждённый `detached`.

        `detached` — «наблюдение остановлено», а не свойство транспорта; снимает
        его только успешный attach или сброс экрана.
        """
        async with self._state:
            if self._state.connection_status == DETACHED and status != DETACHED:
                return
            if self._state.connection_status == status:
                return
            self._state.connection_status = status
        _log.debug(
            'reflex: статус соединения изменён',
            extra={'connection': status, 'reason': reason},
        )


class _ChatFollowPort(_SessionGuardPort):
    """Адаптер `ChatState` к `RunFollower` (единственное место побочных эффектов)."""

    def __init__(
        self,
        state: Any,
        *,
        container: Any,
        run_id: str,
        token: str,
        user_id: str,
        session_token: str,
        page_size: int,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        """Сохранить state, контейнер, token клиента, principal и размер страницы.

        `page_size` передаётся явно, а не читается из глобальной политики: иначе
        `RunFollower` и запрос снимка могли бы разойтись по размеру страницы.
        """
        self._state = state
        self._container = container
        self._run_id = run_id
        self._token = token
        self._user_id = user_id
        self._session_token = session_token
        self._page_size = page_size
        self._locale = locale

    async def is_current(self, run_id: str) -> bool:
        """Проверить, что пользователь не начал другой run."""
        async with self._state:
            return str(self._state._run_id) == run_id

    async def snapshot(self, after_seq: int) -> RunSnapshot:
        """Прочитать страницу журнала."""
        return cast(
            'RunSnapshot',
            await self._container.get_run_snapshot_query.execute(
                run_id=self._run_id,
                actor_user_id=self._user_id,
                after_seq=after_seq,
                limit=self._page_size,
            ),
        )

    async def cards(self, events: Sequence[RunEventRecord]) -> Mapping[str, dict[str, str]]:
        """Загрузить карточки HITL для страницы (на пустой странице — без запроса)."""
        if not events:
            empty: dict[str, dict[str, str]] = {}
            return empty
        proposals = await self._container.get_proposals_query.execute(
            proposal_ids=tuple(approval_ids(list(events))),
            actor_user_id=self._user_id,
        )
        return cast(
            'Mapping[str, dict[str, str]]',
            {proposal.proposal_id: approval_view(proposal, locale=self._locale) for proposal in proposals},
        )

    async def apply(self, snapshot: RunSnapshot, cards: Mapping[str, dict[str, str]]) -> FollowStep:
        """Применить события страницы к проекции."""
        async with self._state:
            if self._state._run_id != self._run_id:
                return FollowStep(True, self._state.status, self._state._cursor, False)
            current_status = self._state.status
            if not snapshot.events:
                # При неизменном статусе холостой тик не меняет ни ленту, ни курсор:
                # пересобирать `_view()`/`_sync()` значило бы копировать её зря.
                if current_status in STOP_STATUSES:
                    if not self._state.notice.startswith('⏳') and not getattr(self._state, 'outbox', None):
                        return FollowStep(
                            True,
                            current_status,
                            self._state._cursor,
                            current_status != RunStatus.AWAITING_DECISION.value,
                        )
                elif snapshot.run.status.value == current_status:
                    return FollowStep(False, current_status, self._state._cursor, False)
            view = self._state._view()
            for record in snapshot.events:
                view.apply(
                    seq=record.seq,
                    kind=record.kind,
                    payload=dict(record.payload),
                    proposals=cards,
                )
            if not view.is_stopped:
                # Снимок и события читаются одним запросом: статус из `app.runs`
                # знает про claim и терминал раньше, чем страница журнала.
                view.status = snapshot.run.status.value
            self._state._sync(view)
            if (snapshot.events or view.is_stopped) and self._state.notice.startswith('⏳'):
                self._state.notice = ''
            stopped = view.is_stopped
            return FollowStep(
                stopped=stopped,
                status=view.status,
                cursor=view.cursor,
                refresh_needed=stopped and view.status != RunStatus.AWAITING_DECISION.value,
            )

    async def notice(self, text: str, kind: str = 'info') -> None:
        """Показать сообщение пользователю с тоном.

        Тон пишется вместе с текстом: иначе плашка наследует заливку прошлого
        сообщения (успех/ошибку), и отказ наблюдения выглядит как подтверждение.
        """
        async with self._state:
            self._state.notice = text
            if text:
                self._state.notice_kind = kind

    async def clear_run_id(self, run_id: str, *, reason: str) -> None:
        """Отпустить run и снять блокировку ввода, если наблюдение прекращено.

        `reason` — машинный код выхода цикла (`timeout`, `fetch_failed`,
        `session_revoked`, `application_error`, `client_lost`). Серверный статус
        не подменяется: `interrupted` приходит только из `run.terminal`, а
        потеря наблюдения — отдельный connection-статус.
        """
        async with self._state:
            if self._state._run_id != run_id:
                return
            previous = self._state.status
            self._state._run_id = ''
            if reason != 'stopped' and self._state.status in BUSY_STATUSES:
                self._state.connection_status = DETACHED
                if not self._state.notice:
                    self._state.notice = resolve('chat.follow.connection_lost', self._locale)
                    self._state.notice_kind = 'error'
                    self._state._detached_notice = True
        if reason != 'stopped':
            log = _log.debug if reason == 'client_lost' else _log.warning
            log(
                'reflex: наблюдение прекращено, финал не подтверждён',
                extra={
                    'user_id': self._user_id,
                    'run_id': run_id,
                    'previous_status': previous,
                    'reason': reason,
                },
            )

    async def refresh_history(self) -> None:
        """Обновить список разговоров после финального статуса.

        Список принадлежит основному чату: у диалога поддержки хук пуст, а
        основной чат не пересоздаёт строки, пока открыта шторка истории.
        """
        await self._state._refresh_history(self._container, user_id=self._user_id)


async def follow_run(state: Any, *, policy: FollowerSection) -> None:
    """Читать журнал текущего запуска до терминального статуса или выхода.

    Повторный вызов для того же run игнорируется: `_following_run_id` держит
    одного наблюдателя, пока задача жива. Policy берётся из `ReflexSettings`
    (env `SISYPHUS_REFLEX_*` и дефолты класса) и покрыта тестами `RunFollower`.
    """
    async with state:
        run_id = state._run_id
        user_id = state._principal_user_id
        if not run_id or not user_id or state._following_run_id == run_id:
            return
        state._following_run_id = run_id
        token = state.router.session.client_token
        session_token = state._session_token()
        cursor = state._cursor
        locale = state.locale
    container = get_app_container()
    port = _ChatFollowPort(
        state,
        container=container,
        run_id=run_id,
        token=token,
        user_id=user_id,
        session_token=session_token,
        page_size=policy.event_page_size,
        locale=locale,
    )
    notify_runtime.request_sync()
    follower = RunFollower(
        port=port,
        run_id=run_id,
        cursor=cursor,
        page_size=policy.event_page_size,
        poll_interval=policy.poll_interval_seconds,
        stall_seconds=policy.stall_seconds,
        timeout_seconds=policy.follow_timeout_seconds,
        max_failures=policy.max_fetch_failures,
        locale=locale,
        active_poll_interval=policy.poll_interval_active_seconds,
        reconcile_interval=notify_runtime.active_reconcile_interval,
    )
    outcome = None
    try:
        outcome = await follower.run()
        _log.debug(
            'reflex: цикл сопровождения завершён',
            extra={
                'run_id': run_id,
                'reason': outcome.reason,
                'cursor': outcome.cursor,
                'failures': outcome.failures,
            },
        )
    except Exception as exc:  # фоновая задача не должна умирать молча
        _log.error(
            'reflex: цикл сопровождения упал',
            extra={'run_id': run_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        raise
    finally:
        async with state:
            if state._following_run_id == run_id:
                state._following_run_id = ''
        from src.ui_reflex.chat import fork_groups as chat_fork_groups  # noqa: PLC0415 - разрыв цикла branch → follow

        completed = (
            outcome is not None
            and outcome.reason == 'stopped'
            and str(getattr(state, 'status', '') or '') == RunStatus.COMPLETED.value
        )
        if completed:
            await chat_fork_groups.watch_fork_groups_after_terminal(state, container, user_id)
        else:
            await chat_fork_groups.refresh_fork_groups(state, container, user_id)
