"""Адаптер watcher'а к `ConversationCore`: state-endpoint и побочные эффекты.

Петля (`watcher.py`) не знает Reflex; здесь — чтение композитного state-запроса,
запись connection-статуса и применение шагов. Generation-проверки под
блокировкой состояния отсекают запоздалые результаты старого разговора.
"""

from __future__ import annotations

from typing import Any

from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import follow as chat_follow
from src.ui_reflex.chat.follow import _SessionGuardPort
from src.ui_reflex.chat.watcher import (
    DETACHED,
    ConversationWatcher,
    WatchOutcome,
    WatchSeed,
    WatchSnapshot,
    WatchStep,
    cards_key,
)
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE
from src.ui_reflex.projection.status import ConnectionStatus
from src.ui_reflex.runtime import notify_runtime

__all__ = ['_ConversationWatchPort', 'watch_conversation']

_log = get_logger(__name__)

#: Причины, при которых остановка наблюдения — норма, а не отказ.
_QUIET_REASONS = frozenset({'client_lost', 'superseded'})


class _ConversationWatchPort(_SessionGuardPort):
    """Адаптер `ConversationCore` к `ConversationWatcher`."""

    def __init__(  # noqa: PLR0913 - параметры наблюдения передаются одним явным набором
        self,
        state: Any,
        *,
        container: Any,
        conversation_id: str,
        generation: int,
        token: str,
        user_id: str,
        session_token: str,
        follower_policy: Any,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        """Сохранить state, контейнер, поколение и параметры follower'а."""
        self._state = state
        self._container = container
        self._conversation_id = conversation_id
        self._generation = generation
        self._token = token
        self._user_id = user_id
        self._session_token = session_token
        self._follower_policy = follower_policy
        self._locale = locale
        self._snapshot: WatchSnapshot | None = None

    def following_run_id(self) -> str:
        """Запуск, который уже читает follower; пока он жив, watcher молчит."""
        return str(self._state._following_run_id or '')

    async def is_current(self, conversation_id: str, generation: int) -> bool:
        """Сверить разговор и поколение под блокировкой состояния."""
        async with self._state:
            return self._is_current_locked(conversation_id, generation)

    def _is_current_locked(self, conversation_id: str, generation: int) -> bool:
        """Проверка поколения без повторного захвата блокировки."""
        return bool(
            self._state._watch_conversation_id == conversation_id and self._state._watch_generation == generation
        )

    async def state(self) -> WatchSnapshot:
        """Прочитать композитное состояние разговора и запомнить снимок тика."""
        response = await self._container.get_conversation_state_query.execute(
            conversation_id=self._conversation_id,
            actor_user_id=self._user_id,
        )
        active = response.active_run
        latest = response.latest_run
        self._snapshot = WatchSnapshot(
            conversation_id=response.conversation_id,
            deleted=bool(response.deleted),
            message_seq=int(response.message_seq),
            active_run_id=active.run_id if active is not None else '',
            active_status=active.status.value if active is not None else '',
            latest_run_id=latest.run_id if latest is not None else '',
            latest_status=latest.status.value if latest is not None else '',
            pending_ids=tuple(str(item) for item in response.pending_proposal_ids),
            queue_count=int(response.queue_count),
            background_tasks_active=int(getattr(response, 'background_tasks_active', 0) or 0),
            background_tasks_undelivered=int(getattr(response, 'background_tasks_undelivered', 0) or 0),
            background_tasks_revision=str(getattr(response, 'background_tasks_revision', '') or ''),
        )
        return self._snapshot

    async def seed(self) -> WatchSeed:
        """Прочитать память наблюдения и текущий набор карточек/очереди."""
        async with self._state:
            cards = tuple(
                str(card.get('proposal_id') or '') for card in self._state.approvals if card.get('proposal_id')
            )
            return WatchSeed(
                message_seq=int(self._state._watch_message_seq),
                latest=str(self._state._watch_latest),
                cards=cards_key(cards),
                outbox_count=len(self._state.outbox),
                attached=dict(self._state._watch_attached),
                background_tasks=str(getattr(self._state, '_background_tasks_key', '') or ''),
            )

    async def remember(self, step: WatchStep, snapshot: WatchSnapshot) -> None:
        """Зафиксировать переход только после успешного применения."""
        async with self._state:
            if not self._is_current_locked(self._conversation_id, self._generation):
                return
            if step.attach_run_id and snapshot.active_run_id:
                self._state._watch_attached[snapshot.active_run_id] = snapshot.active_status
            if step.restore_terminal:
                self._state._watch_latest = snapshot.latest_run_id
            if step.reload_history:
                self._state._watch_message_seq = snapshot.message_seq
            if step.reload_background_tasks:
                self._state._background_tasks_key = snapshot.background_tasks_key

    async def connection(self, status: str, *, reason: str = '') -> None:
        """Записать транспортное состояние (унаследовано от session-guard порта)."""
        await super().connection(status, reason=reason)

    async def notice(self, text: str, kind: str = 'info') -> None:
        """Показать сообщение; ошибка чтения помечает финал неизвестным."""
        async with self._state:
            self._state.notice = text
            self._state.notice_kind = kind
            if kind == 'error':
                self._state._detached_notice = True

    async def apply(self, step: WatchStep) -> bool:  # noqa: C901, PLR0911, PLR0912 - линейный протокол шага
        """Применить шаг; `False` — переход уже не относится к этому разговору."""
        if not await self.is_current(self._conversation_id, self._generation):
            return False
        if step.reload_history:
            if not await self._state._reload_history_messages(self._container, user_id=self._user_id):
                return False
            if not await self.is_current(self._conversation_id, self._generation):
                return False
        if step.reload_cards:
            pending_ids = self._snapshot.pending_ids if self._snapshot is not None else ()
            await self._state._sync_pending_cards(
                self._container,
                user_id=self._user_id,
                pending_ids=pending_ids,
            )
            if not await self.is_current(self._conversation_id, self._generation):
                return False
        if step.reload_outbox:
            await self._state._load_outbox(self._user_id)
            if not await self.is_current(self._conversation_id, self._generation):
                return False
        if step.reload_background_tasks:
            snapshot_key = self._snapshot.background_tasks_key if self._snapshot is not None else ''
            reloaded = await self._state._reload_background_tasks(
                self._container,
                user_id=self._user_id,
                summary_key=snapshot_key,
            )
            if not reloaded:
                return False
            if not await self.is_current(self._conversation_id, self._generation):
                return False
        if step.restore_terminal:
            # Неудачное восстановление (гонка: запуск снова активен или терминал
            # ещё не виден) не фиксируется в памяти: шаг повторится следующим тиком.
            restored = await self._state._watch_restore_terminal(self._container, user_id=self._user_id)
            if not restored:
                return False
            if not await self.is_current(self._conversation_id, self._generation):
                return False
        if step.attach_run_id:
            outcome = await self._state._watch_attach_run(
                self._container,
                user_id=self._user_id,
                run_id=step.attach_run_id,
            )
            if outcome == 'stale':
                return False
            if not await self.is_current(self._conversation_id, self._generation):
                return False
            if outcome in {'replay', 'resume'}:
                # Follower работает инлайн: пока он жив, watcher стоит и не
                # читает state-endpoint, поэтому две задачи не гонятся.
                await chat_follow.follow_run(self._state, policy=self._follower_policy)
                if not await self.is_current(self._conversation_id, self._generation):
                    return False
        return True

    async def detached(self, reason: str) -> None:
        """Отметить наблюдение остановленным, не выдумывая финал запуска."""
        del reason
        async with self._state:
            self._state.connection_status = ConnectionStatus.DETACHED.value


async def watch_conversation(state: Any, *, policy: Any, follower_policy: Any) -> None:
    """Следить за открытым разговором, пока он открыт и сессия жива.

    Повторный запуск для того же разговора игнорируется: `_watching_conversation_id`
    держит одного наблюдателя, а поколение отсекает запоздалые результаты старой
    задачи после смены разговора или маршрута.
    """
    async with state:
        conversation_id = str(state._conversation_id or '')
        user_id = str(state._principal_user_id or '')
        if not conversation_id or not user_id or state._watching_conversation_id == conversation_id:
            return
        generation = state._watch_generation
        state._watch_conversation_id = conversation_id
        state._watching_conversation_id = conversation_id
        if state.connection_status == DETACHED:
            # Новый эпизод наблюдения после detach: один повторный attach,
            # но сам detach и notice снимает только успешное подключение.
            state._watch_attached = {}
        token = state.router.session.client_token
        session_token = state._session_token()
        locale = state.locale
    container = get_app_container()
    port = _ConversationWatchPort(
        state,
        container=container,
        conversation_id=conversation_id,
        generation=generation,
        token=token,
        user_id=user_id,
        session_token=session_token,
        follower_policy=follower_policy,
        locale=locale,
    )
    notify_runtime.request_sync()
    watcher = ConversationWatcher(
        port=port,
        conversation_id=conversation_id,
        generation=generation,
        poll_interval=policy.poll_interval_seconds,
        reconnect_max_interval=policy.reconnect_max_interval_seconds,
        locale=locale,
        reconcile_interval=notify_runtime.active_reconcile_interval,
    )
    _log.debug(
        'reflex: наблюдение за разговором запущено',
        extra={'conversation_id': conversation_id, 'generation': generation},
    )
    outcome: WatchOutcome | None = None
    try:
        outcome = await watcher.run()
    except Exception as exc:  # фоновая задача не должна умирать молча
        _log.error(
            'reflex: цикл наблюдения упал',
            extra={'conversation_id': conversation_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        raise
    finally:
        async with state:
            if state._watching_conversation_id == conversation_id and state._watch_generation == generation:
                state._watching_conversation_id = ''
        if outcome is not None:
            log = _log.debug if outcome.reason in _QUIET_REASONS else _log.warning
            log(
                'reflex: наблюдение за разговором остановлено',
                extra={
                    'conversation_id': conversation_id,
                    'reason': outcome.reason,
                    'ticks': outcome.ticks,
                },
            )
