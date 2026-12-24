"""Политика UI-адаптера Reflex (`SISYPHUS_REFLEX_`, дефолты класса).

Модуль описывает только поведение адаптера — частоту чтения durable-журнала и
размер истории разговоров. Поля `rx.Config` (сеть, CORS, state manager,
plugins) остаются на границе `rxconfig.py`: смешивать runtime-настройки
framework и прикладную политику в одном файле нельзя. TOML-файла нет
(`config_files = ()`): стенд переопределяет значения через env.

Reflex здесь не импортируется: значения — обычные данные.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from pydantic import Field

from src.application.events import RunStatus
from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

__all__ = [
    'MAX_IDLE_POLL_INTERVAL_SECONDS',
    'ActivitySection',
    'FollowerPolicy',
    'FollowerSection',
    'HistorySection',
    'ReflexSettings',
    'SharingSection',
    'WatcherSection',
]

#: Минимальный интервал polling: защита от busy-loop при ручном override.
MIN_POLL_INTERVAL_SECONDS = 0.05

#: Потолок backoff на пустых опросах неактивного запуска.
MAX_IDLE_POLL_INTERVAL_SECONDS = 0.8


@dataclass(slots=True)
class FollowerPolicy:
    """Параметры сопровождения запуска и правило выбора следующей паузы.

    Attributes:
        poll_interval: Базовая пауза, когда новых событий нет и запуск не `running`.
        active_poll_interval: Пауза, пока ответ пишется: поток читается чаще.
        page_size: Размер страницы журнала; полная страница означает «дочитать».
        stall_seconds: Сколько ждать первого события, прежде чем показать stall.
        timeout_seconds: Общий предел сопровождения запуска.
        max_fetch_failures: Подряд неудачных чтений до остановки цикла.
        idle_backoff_cap: Потолок роста паузы на пустых опросах.
    """

    poll_interval: float = 0.4
    active_poll_interval: float = 0.12
    page_size: int = 200
    stall_seconds: float = 60.0
    timeout_seconds: float = 1800.0
    max_fetch_failures: int = 5
    idle_backoff_cap: float = MAX_IDLE_POLL_INTERVAL_SECONDS
    _idle_polls: int = field(default=0, init=False, repr=False, compare=False)

    def next_poll_interval(self, *, status: str, has_events: bool) -> float:
        """Выбрать паузу до следующего опроса по странице журнала.

        Активный поток опрашивается чаще, чтобы дельты не собирались в пачки;
        пустые опросы неактивного запуска растягиваются до потолка, а любое
        новое событие сбрасывает backoff. Базовый интервал выше потолка не
        ускоряется backoff'ом.
        """
        if status == RunStatus.RUNNING.value:
            self._idle_polls = 0
            return self.active_poll_interval
        if has_events:
            self._idle_polls = 0
            return self.poll_interval
        self._idle_polls += 1
        backoff = self.poll_interval * 2.0 ** (self._idle_polls - 1)
        return min(backoff, max(self.poll_interval, self.idle_backoff_cap))


#: Дефолты политики сопровождения берутся из класса, чтобы сервер и UI
#: опрашивали журнал с одинаковой частотой.
_POLICY = FollowerPolicy()


class FollowerSection(ConfigSection):
    """Параметры сопровождения запуска (`RunFollower`).

    Attributes:
        poll_interval_seconds: Пауза между опросами журнала, когда новых
            событий нет и запуск не в статусе `running`.
        poll_interval_active_seconds: Пауза, пока ответ пишется: поток читается
            чаще базового, иначе дельты собираются в пачки по базовому шагу.
    """

    poll_interval_seconds: float = Field(default=_POLICY.poll_interval, gt=0)
    poll_interval_active_seconds: float = Field(default=_POLICY.active_poll_interval, gt=0)
    event_page_size: int = Field(default=_POLICY.page_size, ge=1)
    stall_seconds: float = Field(default=_POLICY.stall_seconds, gt=0)
    follow_timeout_seconds: float = Field(default=_POLICY.timeout_seconds, gt=0)
    max_fetch_failures: int = Field(default=_POLICY.max_fetch_failures, ge=1)


class WatcherSection(ConfigSection):
    """Параметры наблюдения за открытым разговором (state-endpoint).

    Attributes:
        poll_interval_seconds: Пауза между чтениями состояния разговора, пока
            follower молчит.
        reconnect_max_interval_seconds: Потолок backoff после сбоев чтения;
            ниже базового интервала он «ускорял» бы повторы вместо паузы.
    """

    poll_interval_seconds: float = Field(default=1.0, gt=0)
    reconnect_max_interval_seconds: float = Field(default=5.0, gt=0)


class HistorySection(ConfigSection):
    """Размер страницы списка разговоров."""

    page_size: int = Field(default=50, ge=1, le=500)


class ActivitySection(ConfigSection):
    """Поведение блока действий агента.

    Attributes:
        expanded_by_default: Показывать список действий раскрытым без клика.
            Влияет на первый показ и на новый ход, но не отменяет ручное
            сворачивание в текущем запуске.
    """

    expanded_by_default: bool = False


class SharingSection(ConfigSection):
    """Ссылки на read-only просмотр разговора.

    Attributes:
        enabled: Разрешить создавать и открывать ссылки. Выключение скрывает
            кнопку и закрывает уже созданные ссылки: это рубильник на случай
            утечки, а не только UI-флаг.
    """

    enabled: bool = True


class ReflexSettings(BaseAppConfig):
    """Настройки UI-адаптера, не являющиеся полями `rx.Config`."""

    model_config = BaseAppConfig.build_config(env_prefix='SISYPHUS_REFLEX_')
    config_files: ClassVar[tuple[str, ...]] = ()

    schema_version: Literal[1] = 1
    follower: FollowerSection = Field(default_factory=FollowerSection)
    watcher: WatcherSection = Field(default_factory=WatcherSection)
    history: HistorySection = Field(default_factory=HistorySection)
    activity: ActivitySection = Field(default_factory=ActivitySection)
    sharing: SharingSection = Field(default_factory=SharingSection)

    def check_invariants(self) -> None:
        """Проверить связи между порогами сопровождения.

        Raises:
            ValueError: Таймаут не больше stall (уведомление не успеет
                появиться); polling слишком частый; активный интервал медленнее
                базового (тогда адаптив не ускоряет поток, а тормозит его).
        """
        if self.follower.follow_timeout_seconds <= self.follower.stall_seconds:
            raise ValueError(
                'follower.follow_timeout_seconds должен быть больше stall_seconds: '
                f'{self.follower.follow_timeout_seconds} <= {self.follower.stall_seconds}'
            )
        if self.follower.poll_interval_seconds < MIN_POLL_INTERVAL_SECONDS:
            raise ValueError(
                f'follower.poll_interval_seconds должен быть не меньше {MIN_POLL_INTERVAL_SECONDS}, '
                f'получено {self.follower.poll_interval_seconds}'
            )
        if self.follower.poll_interval_active_seconds < MIN_POLL_INTERVAL_SECONDS:
            raise ValueError(
                'follower.poll_interval_active_seconds должен быть не меньше '
                f'{MIN_POLL_INTERVAL_SECONDS}, получено {self.follower.poll_interval_active_seconds}'
            )
        if self.follower.poll_interval_active_seconds > self.follower.poll_interval_seconds:
            raise ValueError(
                'follower.poll_interval_active_seconds не должен превышать poll_interval_seconds: '
                f'{self.follower.poll_interval_active_seconds} > {self.follower.poll_interval_seconds}'
            )
        if self.watcher.poll_interval_seconds < MIN_POLL_INTERVAL_SECONDS:
            raise ValueError(
                f'watcher.poll_interval_seconds должен быть не меньше {MIN_POLL_INTERVAL_SECONDS}, '
                f'получено {self.watcher.poll_interval_seconds}'
            )
        if self.watcher.reconnect_max_interval_seconds < self.watcher.poll_interval_seconds:
            raise ValueError(
                'watcher.reconnect_max_interval_seconds должен быть не меньше poll_interval_seconds: '
                f'{self.watcher.reconnect_max_interval_seconds} < {self.watcher.poll_interval_seconds}'
            )
