"""Удаление разговора владельцем: проверки доступа и оркестрация очистки.

Сценарий отдельный, а не метод запроса, потому что у него есть политика:
кто может удалять, что делать с разговором под активным запуском и как
отличить «уже удалён» от «никогда не существовал». Сама очистка — одна
транзакция адаптера: приложение не собирает каскад из отдельных вызовов,
иначе частичное удаление оставило бы разговор без части содержимого.

Порядок решения выбран так, чтобы отказ не стоил мутации:
    * чужой разговор не подтверждаем (`NotFoundError`) и содержимое не трогаем;
    * активный запуск — `BusyError`: отмена запуска и удаление чата — разные
      решения пользователя, а HITL-карточка не должна исчезнуть молча;
    * повторное удаление и отсутствующий идентификатор — успех без раскрытия
      существования (двойной клик и повторная доставка события не ломаются).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.conversations.dto import ConversationDeleteStatus, ConversationDeletionResult
from src.application.errors import BusyError, InvalidCommandError, NotFoundError
from src.application.runs.policy import ACTIVE_RUN_STATUSES

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.ports import RunRepositoryPort

__all__ = ['DeleteConversationUseCase']

#: Текст отказа: удаление не должно выглядеть как сбой исполнения.
BUSY_CONVERSATION_DELETE_MESSAGE = 'Разговор ещё выполняется: остановите ответ или примите решение, затем удалите его.'

_log = logging.getLogger(__name__)


class DeleteConversationUseCase:
    """Удалить разговор владельца вместе с содержимым и состоянием графа."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        runs: RunRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище истории; его `delete` выполняет очистку
                содержимого и пишет tombstone в одной транзакции.
            runs: Источник активного запуска разговора для раннего отказа.
            clock: Источник времени (тесты подменяют детерминированными часами).
        """
        self._conversations = conversations
        self._runs = runs
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, conversation_id: str) -> ConversationDeletionResult:
        """Удалить разговор по запросу владельца; повтор безопасен.

        Args:
            user_id: Владелец из проверенной серверной сессии.
            conversation_id: Разговор из запроса клиента (недоверенный ввод).

        Returns:
            Итог операции: удалено сейчас, удалено раньше или не найдено.

        Raises:
            InvalidCommandError: Пустой идентификатор разговора или владельца.
            NotFoundError: Разговор существует, но принадлежит другому пользователю.
            BusyError: В разговоре есть активный запуск или HITL-решение.
        """
        owner = user_id.strip()
        target = conversation_id.strip()
        if not owner:
            raise InvalidCommandError('Не указан владелец разговора.')
        if not target:
            raise InvalidCommandError('Не указан разговор для удаления.')

        conversation = await self._conversations.get(target)
        if conversation is not None and conversation.user_id != owner:
            # Существование чужого разговора не подтверждаем и ничего не меняем.
            _log.warning(
                'удаление разговора отклонено: чужой владелец',
                extra={'user_id': owner, 'conversation_id': target},
            )
            raise NotFoundError('Разговор не найден.')

        if conversation is not None:
            await self._reject_active_run(owner=owner, conversation_id=target)
        outcome = await self._conversations.delete(conversation_id=target, user_id=owner, now=self._clock())
        if outcome.status is ConversationDeleteStatus.ACTIVE_RUN:
            # Гонка: запуск появился между проверкой и транзакцией удаления.
            # Вердикт адаптера авторитетен, второй чтения недостаточно: он может
            # увидеть уже другой статус.
            _log.warning(
                'удаление разговора отклонено: активный запуск',
                extra={'user_id': owner, 'conversation_id': target},
            )
            raise BusyError(BUSY_CONVERSATION_DELETE_MESSAGE, details={'conversation_id': target})

        deleted = outcome.status is ConversationDeleteStatus.DELETED
        already_deleted = outcome.status is ConversationDeleteStatus.ALREADY_DELETED
        if deleted or already_deleted:
            _log.info(
                'разговор удалён' if deleted else 'повторное удаление разговора',
                extra={
                    'user_id': owner,
                    'conversation_id': target,
                    'runs_deleted': outcome.runs_deleted,
                    'graph_rows': outcome.graph_rows,
                },
            )
        else:
            _log.debug(
                'разговор для удаления не найден',
                extra={'user_id': owner, 'conversation_id': target},
            )
        return ConversationDeletionResult(
            status=outcome.status,
            deleted=deleted,
            already_deleted=already_deleted,
            runs_deleted=outcome.runs_deleted,
            graph_rows=outcome.graph_rows,
        )

    async def _reject_active_run(self, *, owner: str, conversation_id: str) -> None:
        """Отказать, если разговор занят запуском, который ещё не терминален."""
        active = await self._runs.find_active_by_conversation(conversation_id)
        if active is None:
            return
        if active.status not in ACTIVE_RUN_STATUSES:
            return
        _log.warning(
            'удаление разговора отклонено: активный запуск',
            extra={'user_id': owner, 'conversation_id': conversation_id, 'run_id': active.run_id},
        )
        raise BusyError(BUSY_CONVERSATION_DELETE_MESSAGE, details={'run_id': active.run_id})
