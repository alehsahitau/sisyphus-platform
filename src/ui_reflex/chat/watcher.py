"""Петля наблюдения за открытым разговором (polling state-endpoint).

Пока follower читает журнал конкретного запуска, watcher следит за разговором
целиком: новый запуск из другого клиента, рост истории, решение HITL и
терминальный исход. Политика не знает Reflex: побочные эффекты приходят через
порт, поэтому триггеры и выходы тестируются без Playwright.

Статус соединения отделён от статуса запуска: сбой чтения ставит
`reconnecting`, а подтверждённый сервером финал — единственный источник
`interrupted`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

from src.application.errors import ApplicationError
from src.application.events import is_terminal_run_status
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection.background_tasks import background_tasks_key
from src.ui_reflex.projection.status import ConnectionStatus
from src.ui_reflex.runtime import notify_runtime

__all__ = [
    'CONNECTED',
    'DETACHED',
    'RECONNECTING',
    'ConversationWatcher',
    'WatchOutcome',
    'WatchPort',
    'WatchSeed',
    'WatchSnapshot',
    'WatchStep',
    'cards_key',
]

_log = get_logger(__name__)

#: Транспортное состояние наблюдения; словарь общий с CLI (`ConnectionStatus`).
CONNECTED = ConnectionStatus.CONNECTED.value
RECONNECTING = ConnectionStatus.RECONNECTING.value
DETACHED = ConnectionStatus.DETACHED.value


@dataclass(frozen=True, slots=True)
class WatchSnapshot:
    """То, что политике нужно из композитного state-запроса."""

    conversation_id: str
    deleted: bool
    message_seq: int
    active_run_id: str
    active_status: str
    latest_run_id: str
    latest_status: str
    pending_ids: tuple[str, ...] = ()
    queue_count: int = 0
    background_tasks_active: int = 0
    background_tasks_undelivered: int = 0
    background_tasks_revision: str = ''

    @property
    def background_tasks_key(self) -> str:
        """Ключ набора фоновых задач: пустой, если задач ещё не было."""
        return background_tasks_key(
            self.background_tasks_active,
            self.background_tasks_undelivered,
            self.background_tasks_revision,
        )


@dataclass(frozen=True, slots=True)
class WatchStep:
    """Что сделать на этом тике; пустой шаг — «ничего не изменилось»."""

    attach_run_id: str = ''
    reload_history: bool = False
    reload_cards: bool = False
    restore_terminal: bool = False
    reload_outbox: bool = False
    reload_background_tasks: bool = False
    stop_reason: str = ''
    notice_key: str = ''

    @property
    def empty(self) -> bool:
        """Ничего не изменилось: следующий тик просто ждёт."""
        return not any(
            (
                self.attach_run_id,
                self.reload_history,
                self.reload_cards,
                self.restore_terminal,
                self.reload_outbox,
                self.reload_background_tasks,
                self.stop_reason,
            )
        )


@dataclass(frozen=True, slots=True)
class WatchSeed:
    """Что уже обработано этим клиентом; живёт в состоянии, не в петле.

    Карточки и очередь не дублируются в полях: их текущий набор выводится из
    состояния (`approvals`, `outbox`), поэтому неудачная загрузка карточки
    повторяется следующим тиком без отдельного счётчика.
    """

    message_seq: int
    latest: str
    cards: str
    outbox_count: int
    attached: dict[str, str] = field(default_factory=dict)
    background_tasks: str = ''


@dataclass(frozen=True, slots=True)
class WatchOutcome:
    """Почему наблюдение завершилось (для тестов и диагностики)."""

    reason: str
    ticks: int
    failures: int = 0


class WatchPort(Protocol):
    """Побочные эффекты тика; реализация — `chat/watch.py`."""

    def client_alive(self) -> bool:
        """Открыт ли клиентский сокет."""
        ...

    async def session_alive(self) -> bool:
        """Действительна ли серверная сессия пользователя."""
        ...

    async def expire_session(self) -> None:
        """Сбросить principal после отзыва сессии."""
        ...

    def following_run_id(self) -> str:
        """Запуск, который сейчас читает follower; пусто — follower молчит."""
        ...

    async def is_current(self, conversation_id: str, generation: int) -> bool:
        """Тот же ли разговор и то же ли поколение наблюдения."""
        ...

    async def seed(self) -> WatchSeed:
        """Что уже обработано этим клиентом."""
        ...

    async def remember(self, step: WatchStep, snapshot: WatchSnapshot) -> None:
        """Зафиксировать переход после успешного применения."""
        ...

    async def state(self) -> WatchSnapshot:
        """Прочитать композитное состояние разговора."""
        ...

    async def connection(self, status: str, *, reason: str = '') -> None:
        """Записать транспортное состояние наблюдения."""
        ...

    async def notice(self, text: str, kind: str = 'info') -> None:
        """Показать служебное сообщение."""
        ...

    async def apply(self, step: WatchStep) -> bool:
        """Применить шаг; `False` — переход уже не относится к разговору."""
        ...

    async def detached(self, reason: str) -> None:
        """Пометить наблюдение остановленным, не выдумывая финал запуска."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Подождать между опросами."""
        ...


class ConversationWatcher:
    """Опрашивать state-endpoint открытого разговора до остановки."""

    def __init__(
        self,
        *,
        port: WatchPort,
        conversation_id: str,
        generation: int,
        poll_interval: float,
        reconnect_max_interval: float,
        locale: str = DEFAULT_LOCALE,
        reconcile_interval: Callable[[], float | None] | None = None,
    ) -> None:
        """Петля не хранит память наблюдения: её владелец — состояние.

        `reconcile_interval` возвращает текущий reconcile-интервал активного
        LISTEN/NOTIFY-слушателя или `None` — тогда действует прежний polling.
        """
        self._port = port
        self._conversation_id = conversation_id
        self._generation = generation
        self._poll_interval = poll_interval
        self._reconnect_max_interval = reconnect_max_interval
        self._locale = locale
        self._reconcile_interval = (
            notify_runtime.active_reconcile_interval if reconcile_interval is None else reconcile_interval
        )
        self._idle_polls = 0

    async def run(self) -> WatchOutcome:  # noqa: C901, PLR0911, PLR0912, PLR0915 - линейный policy-цикл
        """Выполнять цикл до остановки; вернуть причину выхода."""
        failures = 0
        ticks = 0

        while True:
            ticks += 1
            if not self._port.client_alive():
                await self._port.sleep(1.0)
                if not self._port.client_alive():
                    _log.debug(
                        'наблюдение остановлено: клиент отключён',
                        extra={'conversation_id': self._conversation_id, 'ticks': ticks},
                    )
                    await self._port.detached('client_lost')
                    return WatchOutcome('client_lost', ticks, failures)

            if not await self._port.session_alive():
                _log.warning(
                    'наблюдение остановлено: сессия отозвана',
                    extra={'conversation_id': self._conversation_id, 'ticks': ticks},
                )
                # Та же семантика, что у follower'а: отзыв сессии обрывает сценарий.
                await self._port.notice(resolve('chat.follow.session_expired', self._locale), 'error')
                await self._port.expire_session()
                await self._port.detached('session_revoked')
                return WatchOutcome('session_revoked', ticks, failures)

            if not await self._port.is_current(self._conversation_id, self._generation):
                # Поколение сменилось: новый разговор или новая задача уже
                # владеет состоянием, запоздалый результат писать нельзя.
                _log.debug(
                    'наблюдение остановлено: поколение сменено',
                    extra={'conversation_id': self._conversation_id, 'ticks': ticks},
                )
                return WatchOutcome('superseded', ticks, failures)

            if self._port.following_run_id():
                # Пока follower жив, журнал читает он: watcher не читает state,
                # но и не просыпается каждую секунду — пауза растёт до потолка.
                self._idle_polls += 1
                await self._port.sleep(self._wait_interval(self._idle_delay()))
                continue

            try:
                snapshot = await self._port.state()
            except ApplicationError as exc:
                if exc.code == 'not_found':
                    _log.warning(
                        'разговор удалён в другом клиенте',
                        extra={'conversation_id': self._conversation_id},
                    )
                    await self._port.notice(resolve('chat.watch.conversation_deleted', self._locale))
                    await self._port.detached('conversation_deleted')
                    return WatchOutcome('conversation_deleted', ticks, failures)
                _log.error(
                    'наблюдение остановлено: состояние разговора недоступно',
                    extra={
                        'conversation_id': self._conversation_id,
                        'failures': failures,
                        'code': exc.code,
                    },
                )
                await self._port.notice(resolve('chat.follow.state_unreadable', self._locale), 'error')
                await self._port.detached('application_error')
                return WatchOutcome('application_error', ticks, failures)
            except Exception as exc:  # noqa: BLE001 - транзиентный сбой не убивает наблюдение
                failures += 1
                self._idle_polls = 0
                log = _log.warning if failures == 1 else _log.debug
                log(
                    'сбой чтения состояния разговора при наблюдении',
                    extra={
                        'conversation_id': self._conversation_id,
                        'failures': failures,
                        'error_type': type(exc).__name__,
                    },
                )
                await self._port.connection(RECONNECTING, reason=type(exc).__name__)
                await self._port.sleep(self._backoff(failures))
                continue
            failures = 0
            await self._port.connection(CONNECTED)

            step = _decide(snapshot, await self._port.seed())
            if step.stop_reason:
                if step.notice_key:
                    await self._port.notice(resolve(step.notice_key, self._locale))
                await self._port.detached(step.stop_reason)
                return WatchOutcome(step.stop_reason, ticks, failures)

            try:
                applied = await self._port.apply(step)
            except ApplicationError as exc:
                _log.error(
                    'наблюдение остановлено: изменение не применено',
                    extra={
                        'conversation_id': self._conversation_id,
                        'failures': failures,
                        'code': exc.code,
                    },
                )
                await self._port.notice(resolve('chat.follow.state_unreadable', self._locale), 'error')
                await self._port.detached('application_error')
                return WatchOutcome('application_error', ticks, failures)
            except Exception as exc:  # noqa: BLE001 - транзиентный сбой не убивает наблюдение
                failures += 1
                self._idle_polls = 0
                log = _log.warning if failures == 1 else _log.debug
                log(
                    'сбой применения состояния разговора',
                    extra={
                        'conversation_id': self._conversation_id,
                        'failures': failures,
                        'error_type': type(exc).__name__,
                    },
                )
                await self._port.connection(RECONNECTING, reason=type(exc).__name__)
                await self._port.sleep(self._backoff(failures))
                continue

            if applied:
                await self._port.remember(step, snapshot)
            if step.empty:
                self._idle_polls += 1
                await self._port.sleep(self._wait_interval(self._idle_delay()))
            else:
                self._idle_polls = 0
                await self._port.sleep(self._wait_interval(self._poll_interval))

    def _wait_interval(self, default: float) -> float:
        """Reconcile-интервал активного слушателя вместо polling-паузы."""
        if self._reconcile_interval is not None:
            reconcile = self._reconcile_interval()
            if reconcile is not None:
                return reconcile
        return default

    def _idle_delay(self) -> float:
        """Пауза на пустых тиках: удваивается от базовой и упирается в потолок."""
        delay = float(self._poll_interval) * float(2 ** (self._idle_polls - 1))
        return min(delay, max(float(self._poll_interval), float(self._reconnect_max_interval)))

    def _backoff(self, failures: int) -> float:
        """Пауза после сбоя: удваивается от базовой и упирается в потолок."""
        delay = float(self._poll_interval) * float(2 ** (failures - 1))
        return min(delay, float(self._reconnect_max_interval))


def _decide(snapshot: WatchSnapshot, seed: WatchSeed) -> WatchStep:
    """Правила перехода по снимку и уже обработанному состоянию.

    Порядок важен: удаление останавливает наблюдение до любых переходов, а
    рост истории ставится раньше attach, чтобы новый запуск читался уже с
    актуальной ленты.
    """
    if snapshot.deleted:
        return WatchStep(stop_reason='conversation_deleted', notice_key='chat.watch.conversation_deleted')

    attached_status = seed.attached.get(snapshot.active_run_id) if snapshot.active_run_id else None
    attach_run_id = ''
    restore_terminal = False
    if snapshot.active_run_id and (attached_status is None or attached_status != snapshot.active_status):
        attach_run_id = snapshot.active_run_id
    elif (
        not snapshot.active_run_id
        and is_terminal_run_status(snapshot.latest_status)
        and snapshot.latest_run_id != seed.latest
    ):
        restore_terminal = True
    return WatchStep(
        attach_run_id=attach_run_id,
        reload_history=snapshot.message_seq > seed.message_seq,
        reload_cards=cards_key(snapshot.pending_ids) != seed.cards,
        restore_terminal=restore_terminal,
        reload_outbox=snapshot.queue_count != seed.outbox_count,
        reload_background_tasks=snapshot.background_tasks_key != seed.background_tasks,
    )


def cards_key(proposal_ids: tuple[str, ...]) -> str:
    """Стабильный ключ набора карточек для сравнения с памятью состояния."""
    return ','.join(sorted(proposal_ids))
