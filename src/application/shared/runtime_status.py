"""Запрос диагностического снимка рантайма для UI.

Запрос не читает репозитории напрямую: источник снимка приходит портом из
composition root. Это позволяет UI показывать режим и флаги подсистем, не
получая доступа к адаптерам хранения.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.shared.dto import RuntimeStatus
    from src.application.shared.ports import RuntimeStatusPort

__all__ = ['GetRuntimeStatusQuery']


class GetRuntimeStatusQuery:
    """Вернуть снимок рантайма без раскрытия внутренних адаптеров."""

    def __init__(self, *, status: RuntimeStatusPort) -> None:
        """Собрать запрос.

        Args:
            status: Источник снимка, собранный composition root'ом.
        """
        self._status = status

    async def execute(self) -> RuntimeStatus:
        """Прочитать снимок; ошибка источника не подменяется значениями по умолчанию."""
        return self._status.status()
