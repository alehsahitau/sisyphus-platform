"""Цикл сопровождения запуска (polling журнала) без зависимости от Reflex.

Вынесен из `ChatState.follow_run`, чтобы выходы (клиент отключился, ошибки чтения,
stall, timeout, терминал, дочитывание финала) тестировались с подменяемыми
часами/sleep/port, а не через Playwright.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from src.application.errors import ApplicationError
from src.application.events import RunStatus
from src.infrastructure.config.reflex import MAX_IDLE_POLL_INTERVAL_SECONDS, FollowerPolicy
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat.watcher import CONNECTED, RECONNECTING
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.errors import translate_error
from src.ui_reflex.runtime import notify_runtime

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.application.runs.dto import RunEventRecord, RunSnapshot

__all__ = [
    'MAX_IDLE_POLL_INTERVAL_SECONDS',
    'FollowOutcome',
    'FollowPort',
    'FollowStep',
    'RunFollower',
]

_log = get_logger(__name__)

#: Статус, при котором показывается предупреждение «worker не приступил».
_STALL_STATUS = RunStatus.ACCEPTED.value


@dataclass(frozen=True, slots=True)
class FollowStep:
    """Результат применения одной страницы журнала к UI-проекции."""

    stopped: bool
    status: str
    cursor: int
    refresh_needed: bool


@dataclass(frozen=True, slots=True)
class FollowOutcome:
    """Почему цикл завершился (для тестов и диагностики)."""

    reason: str
    cursor: int
    failures: int = 0


class FollowPort(Protocol):
    """Побочные эффекты, которые нужны циклу сопровождения."""

    def client_alive(self) -> bool:
        """Открыт ли клиентский сокет."""
        ...

    async def session_alive(self) -> bool:
        """Действительна ли серверная сессия пользователя."""
        ...

    async def expire_session(self) -> None:
        """Сбросить principal после отзыва сессии (возврат на экран входа)."""
        ...

    def clock(self) -> float:
        """Монотонное время в секундах."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Подождать между опросами."""
        ...

    async def connection(self, status: str, *, reason: str = '') -> None:
        """Записать транспортное состояние наблюдения."""
        ...

    async def is_current(self, run_id: str) -> bool:
        """Всё ещё сопровождается ли этот run (пользователь не начал новый)."""
        ...

    async def snapshot(self, after_seq: int) -> RunSnapshot:
        """Прочитать страницу журнала после курсора."""
        ...

    async def cards(self, events: Sequence[RunEventRecord]) -> Mapping[str, dict[str, str]]:
        """Загрузить карточки HITL для событий страницы."""
        ...

    async def apply(
        self,
        snapshot: RunSnapshot,
        cards: Mapping[str, dict[str, str]],
    ) -> FollowStep:
        """Применить события к проекции и вернуть её состояние."""
        ...

    async def notice(self, text: str, kind: str = 'info') -> None:
        """Показать служебное сообщение; тон пишется вместе с текстом."""
        ...

    async def clear_run_id(self, run_id: str, *, reason: str) -> None:
        """Отпустить run в состоянии UI; `reason` — машинный код выхода."""
        ...

    async def refresh_history(self) -> None:
        """Перечитать список разговоров после финала."""
        ...


class RunFollower:
    """Опрашивать журнал запуска до терминала или одного из guard-выходов."""

    def __init__(  # noqa: PLR0913 - параметры политики передаются одним явным набором
        self,
        *,
        port: FollowPort,
        run_id: str,
        cursor: int,
        page_size: int,
        poll_interval: float,
        stall_seconds: float,
        timeout_seconds: float,
        max_failures: int,
        locale: str = DEFAULT_LOCALE,
        active_poll_interval: float | None = None,
        reconcile_interval: Callable[[], float | None] | None = None,
    ) -> None:
        """Запомнить порт и параметры сопровождения.

        `active_poll_interval` — пауза, пока ответ ещё пишется (`None` — тот же
        базовый интервал, прежнее единое поведение). Инвариант «активный не
        медленнее базового» проверяет конфигурация, а не цикл.
        `reconcile_interval` возвращает текущий reconcile-интервал активного
        LISTEN/NOTIFY-слушателя или `None` — тогда действует обычный polling.
        """
        self._port = port
        self._run_id = run_id
        self._cursor = cursor
        self._page_size = page_size
        self._policy = FollowerPolicy(
            poll_interval=poll_interval,
            active_poll_interval=poll_interval if active_poll_interval is None else active_poll_interval,
            page_size=page_size,
            stall_seconds=stall_seconds,
            timeout_seconds=timeout_seconds,
            max_fetch_failures=max_failures,
        )
        self._stall_seconds = stall_seconds
        self._timeout_seconds = timeout_seconds
        self._max_failures = max_failures
        self._locale = locale
        self._reconcile_interval = (
            notify_runtime.active_reconcile_interval if reconcile_interval is None else reconcile_interval
        )

    def next_poll_interval(self, *, status: str, has_events: bool) -> float:
        """Выбрать паузу до следующего опроса; правило — в `FollowerPolicy`."""
        return self._policy.next_poll_interval(status=status, has_events=has_events)

    def next_wait_interval(self, *, status: str, has_events: bool) -> float:
        """Пауза до следующего тика: reconcile при активном слушателе, иначе policy."""
        if self._reconcile_interval is not None:
            reconcile = self._reconcile_interval()
            if reconcile is not None:
                return reconcile
        return self.next_poll_interval(status=status, has_events=has_events)

    async def run(self) -> FollowOutcome:  # noqa: C901, PLR0911, PLR0912, PLR0915 - policy-цикл, ветки покрыты тестами
        """Выполнять цикл до завершения; вернуть причину выхода."""
        started = self._port.clock()
        last_progress = started
        stall_notified = False
        failures = 0

        while True:
            if not self._port.client_alive():
                await self._port.sleep(1.0)
                if not self._port.client_alive():
                    _log.debug('сопровождение остановлено: клиент отключён', extra={'run_id': self._run_id})
                    # Статус не должен остаться busy после переподключения вкладки.
                    await self._port.clear_run_id(self._run_id, reason='client_lost')
                    return FollowOutcome('client_lost', self._cursor, failures)

            if not await self._port.session_alive():
                # Cookie-сессия отозвана (logout в другой вкладке, disable, expiry):
                # журнал больше не читаем, отпускаем run и возвращаем экран входа.
                _log.warning(
                    'сопровождение остановлено: сессия отозвана',
                    extra={'run_id': self._run_id, 'cursor': self._cursor},
                )
                # Отозванная сессия обрывает сценарий: плашка не должна
                # выглядеть нейтральной подсказкой.
                await self._port.notice(resolve('chat.follow.session_expired', self._locale), 'error')
                await self._port.expire_session()
                await self._port.clear_run_id(self._run_id, reason='session_revoked')
                return FollowOutcome('session_revoked', self._cursor, failures)

            try:
                snapshot = await self._port.snapshot(self._cursor)
            except ApplicationError as exc:
                _log.error(
                    'сопровождение остановлено: запуск не прочитан',
                    extra={'run_id': self._run_id, 'error_type': type(exc).__name__, 'code': exc.code},
                )
                await self._port.notice(
                    resolve(
                        'chat.follow.run_unreadable',
                        self._locale,
                        message=translate_error(exc.code, self._locale, message=exc.message),
                    ),
                    'error',
                )
                await self._port.clear_run_id(self._run_id, reason='application_error')
                return FollowOutcome('application_error', self._cursor, failures)
            except Exception as exc:  # noqa: BLE001 - транзиентный сбой БД не убивает polling
                failures += 1
                log = _log.warning if failures == 1 else _log.debug
                log(
                    'сбой чтения журнала при сопровождении',
                    extra={
                        'run_id': self._run_id,
                        'failures': failures,
                        'max_failures': self._max_failures,
                        'error_type': type(exc).__name__,
                    },
                )
                if failures >= self._max_failures:
                    _log.error(
                        'сопровождение остановлено: журнал недоступен',
                        extra={'run_id': self._run_id, 'failures': failures},
                    )
                    await self._port.notice(resolve('chat.follow.state_unreadable', self._locale), 'error')
                    await self._port.clear_run_id(self._run_id, reason='fetch_failed')
                    return FollowOutcome('fetch_failed', self._cursor, failures)
                await self._port.connection(RECONNECTING, reason=type(exc).__name__)
                await self._port.sleep(1.0)
                continue
            failures = 0
            await self._port.connection(CONNECTED)

            if not await self._port.is_current(self._run_id):
                _log.debug('сопровождение остановлено: запуск сменён', extra={'run_id': self._run_id})
                return FollowOutcome('superseded', self._cursor, failures)

            try:
                cards = await self._port.cards(snapshot.events)
            except Exception as exc:  # noqa: BLE001 - карточки не должны рвать polling
                _log.error(
                    'карточки HITL не загружены, страница применена без них',
                    extra={'run_id': self._run_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                cards = {}
            try:
                step = await self._port.apply(snapshot, cards)
            except Exception as exc:  # выход цикла обязан быть виден
                # WARNING, а не ERROR: тот же сбой логирует граница `follow_run`
                # со стеком. Два ERROR на одно исключение раздували бы журнал.
                _log.warning(
                    'сопровождение остановлено: страница не применена',
                    extra={'run_id': self._run_id, 'cursor': self._cursor, 'error_type': type(exc).__name__},
                )
                raise
            self._cursor = step.cursor

            if snapshot.events:
                last_progress = self._port.clock()
                stall_notified = False
            elif (
                step.status == _STALL_STATUS
                and not stall_notified
                and self._port.clock() - last_progress >= self._stall_seconds
            ):
                _log.warning(
                    'worker не приступил к запуску',
                    extra={'run_id': self._run_id, 'waited_sec': round(self._port.clock() - last_progress, 1)},
                )
                await self._port.notice(resolve('chat.follow.stall', self._locale))
                stall_notified = True

            if self._port.clock() - started >= self._timeout_seconds:
                _log.warning(
                    'сопровождение остановлено: таймаут ожидания',
                    extra={
                        'run_id': self._run_id,
                        'timeout_sec': self._timeout_seconds,
                        'cursor': self._cursor,
                    },
                )
                # Таймаут — обрыв сценария с неизвестным исходом, а не подсказка.
                await self._port.notice(resolve('chat.follow.timeout', self._locale), 'error')
                await self._port.clear_run_id(self._run_id, reason='timeout')
                return FollowOutcome('timeout', self._cursor, failures)

            if step.refresh_needed:
                await self._port.refresh_history()

            if step.stopped and len(snapshot.events) < self._page_size:
                # Журнал дочитан: только теперь можно отпустить run_id, иначе
                # guard `is_current` оборвал бы многостраничный финал.
                if step.refresh_needed:
                    await self._port.clear_run_id(self._run_id, reason='stopped')
                _log.info(
                    'сопровождение запуска завершено',
                    extra={'run_id': self._run_id, 'status': step.status, 'cursor': self._cursor},
                )
                return FollowOutcome('stopped', self._cursor, failures)

            if step.stopped:
                continue

            await self._port.sleep(self.next_wait_interval(status=step.status, has_events=bool(snapshot.events)))
