"""Политика UI-адаптера Reflex (`config/reflex.toml`, префикс `SISYPHUS_REFLEX_`).

Модуль описывает только поведение адаптера — частоту чтения durable-журнала и
размер истории разговоров. Поля `rx.Config` (сеть, CORS, state manager,
plugins) остаются на границе `rxconfig.py`: смешивать runtime-настройки
framework и прикладную политику в одном файле нельзя.

Reflex здесь не импортируется: значения — обычные данные.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

__all__ = ['ActivitySection', 'FollowerSection', 'HistorySection', 'ReflexSettings', 'SharingSection']

#: Минимальный интервал polling: защита от busy-loop при ручном override.
MIN_POLL_INTERVAL_SECONDS = 0.05


class FollowerSection(ConfigSection):
    """Параметры сопровождения запуска (`RunFollower`).

    Attributes:
        poll_interval_seconds: Пауза между опросами журнала, когда новых
            событий нет и запуск не в статусе `running`.
        poll_interval_active_seconds: Пауза, пока ответ пишется: поток читается
            чаще базового, иначе дельты собираются в пачки по базовому шагу.
    """

    poll_interval_seconds: float = Field(default=0.4, gt=0)
    poll_interval_active_seconds: float = Field(default=0.12, gt=0)
    event_page_size: int = Field(default=200, ge=1)
    stall_seconds: float = Field(default=60.0, gt=0)
    follow_timeout_seconds: float = Field(default=1800.0, gt=0)
    max_fetch_failures: int = Field(default=5, ge=1)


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
    config_files: ClassVar[tuple[str, ...]] = ('config/reflex.toml',)

    schema_version: Literal[1] = 1
    follower: FollowerSection = Field(default_factory=FollowerSection)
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
