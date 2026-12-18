"""Рантайм-политика screening-слоя: снимок конфига и kill switch.

Конфиг класса `ScreeningConfig` кэшируется на процесс и не меняется в рантайме.
Kill switch — отдельный объект контейнера: он не мутирует конфиг и после
срабатывания переводит все решения в baseline, не требуя рестарта процесса.
Снимок политики фиксируется на запуск, чтобы включение/выключение слоя не
меняло уже начатый прогон посреди работы.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from src.application.screening.contracts import ScreeningPolicy

if TYPE_CHECKING:
    from src.infrastructure.config.screening import ScreeningConfig

__all__ = ['ScreeningRuntimePolicy']


class ScreeningRuntimePolicy:
    """Текущая политика слоя и односторонний kill switch.

    Объект живёт столько же, сколько контейнер: `kill()` вызывается оператором
    процесса, а `snapshot()` отдаёт application value-object на запуск.
    """

    __slots__ = ('_kill_reason', '_lock', '_max_calls_per_run', '_policy', '_sample_rate')

    def __init__(self, config: ScreeningConfig) -> None:
        """Зафиксировать неизменяемую часть конфига и снять стартовый снимок."""
        self._policy = ScreeningPolicy(mode=config.mode, policy_version=config.policy_version)
        self._sample_rate = config.sample_rate
        self._max_calls_per_run = config.max_calls_per_run
        self._kill_reason: str | None = None
        self._lock = threading.Lock()

    @property
    def killed(self) -> bool:
        """Включён ли kill switch."""
        return self._kill_reason is not None

    @property
    def kill_reason(self) -> str | None:
        """Причина первого срабатывания kill switch либо `None`."""
        return self._kill_reason

    @property
    def sample_rate(self) -> float:
        """Доля оцениваемых вызовов из конфига запуска."""
        return self._sample_rate

    @property
    def max_calls_per_run(self) -> int:
        """Предел числа инференций screening-модели на запуск."""
        return self._max_calls_per_run

    def kill(self, reason: str) -> None:
        """Выключить слой без рестарта; повторный вызов сохраняет первую причину."""
        normalized = reason.strip() or 'unspecified'
        with self._lock:
            if self._kill_reason is None:
                self._kill_reason = normalized

    def snapshot(self) -> ScreeningPolicy:
        """Вернуть снимок политики для решения по одному запуску."""
        return self._policy
