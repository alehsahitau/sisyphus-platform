"""Вспомогательный контроль графового стрима исполнителя.

Вынесено из `executor.py`, чтобы нормализатор событий оставался в пределах
политики размера модуля. Функции не хранят состояния и не меняют контракт
исполнителя.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio

__all__ = ['fatal_pump_error']


def fatal_pump_error(pump: asyncio.Task[object]) -> BaseException | None:
    """Вернуть фатальное исключение pump-задачи, если она им завершилась.

    `end` в очередь ставится из `finally`, поэтому после него нельзя понять,
    дочитан ли граф. Обычный `Exception` доходит до цикла отдельным сигналом
    `error`; здесь важны только `BaseException` вне `Exception`
    (`SystemExit`/`KeyboardInterrupt`): остановка процесса не финализирует
    run и не превращается в сбой запуска. Штатная отмена pump'а (бюджет)
    сбоем не считается.
    """
    if not pump.done() or pump.cancelled():
        return None
    exception = pump.exception()
    if isinstance(exception, Exception):
        return None
    return exception
