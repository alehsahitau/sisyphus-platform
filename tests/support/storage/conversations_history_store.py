"""In-memory реализация истории разговоров (`ConversationRepositoryPort`).

Нужна для локального режима без PostgreSQL и детерминированных тестов.
Чтение защищено ACL в сценариях; запись проверяет владельца (`upsert` с чужим
`conversation_id` → `ForbiddenError`), как и PostgreSQL-адаптер. Здесь же —
дедупликация пары `(run_id, role)`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Protocol

from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    ConversationDeleteStatus,
    ConversationDeletionOutcome,
)
from src.application.errors import AccountDeletedError, ForbiddenError, NotFoundError
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from tests.support.storage._locks import ReentrantLock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime

    from src.application.conversations.dto import ConversationRecord, MessageRecord
    from src.application.identity.ports import DeletionTombstonePort
    from src.application.runs.dto import RunRecord


class RunDeletionCollaborator(Protocol):
    """Минимум run-хранилища, нужный удалению разговора.

    Узкий протокол вместо импорта тестового run-стора: удалению нужен факт
    активного запуска и очистка запусков разговора, а не весь run-core.
    """

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть активный запуск разговора либо `None`."""
        ...

    async def delete_for_conversation(self, conversation_id: str) -> int:
        """Удалить запуски разговора и вернуть их число."""
        ...


class InMemoryConversationRepository:
    """История разговоров в памяти процесса (не переживает рестарт)."""

    def __init__(self, *, tombstones: DeletionTombstonePort | None = None) -> None:
        """Инициализировать пустое хранилище.

        Args:
            tombstones: Durable-признак удалённого аккаунта; при `None` запись
                не fencing-уётся (тесты без deletion-контура).
        """
        self._conversations: dict[str, ConversationRecord] = {}
        self._messages: dict[str, list[MessageRecord]] = {}
        self._seen: set[str] = set()
        self._assistant_runs: set[str] = set()
        self._deleted: dict[str, str] = {}
        self._tombstones = tombstones
        self._runs: RunDeletionCollaborator | None = None
        self._lock = ReentrantLock()

    def attach_runs(self, runs: RunDeletionCollaborator) -> None:
        """Подключить run-хранилище, чтобы удаление разговора снимало запуски.

        Тот же приём, что `attach_events` у run-стора: без коллаборатора unit-тест
        проверяет только историю, но тогда оркестрация очистки не проверена.
        """
        self._runs = runs

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[None, None]:
        """Откатить разговор и сообщения при исключении; сохранить при успехе."""
        async with self._lock:
            conversations_snapshot = dict(self._conversations)
            messages_snapshot = {conversation_id: list(items) for conversation_id, items in self._messages.items()}
            seen_snapshot = set(self._seen)
            assistant_runs_snapshot = set(self._assistant_runs)
            deleted_snapshot = dict(self._deleted)
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if not succeeded:
                    self._conversations.clear()
                    self._conversations.update(conversations_snapshot)
                    self._messages.clear()
                    self._messages.update(
                        {conversation_id: list(items) for conversation_id, items in messages_snapshot.items()}
                    )
                    self._seen.clear()
                    self._seen.update(seen_snapshot)
                    self._assistant_runs.clear()
                    self._assistant_runs.update(assistant_runs_snapshot)
                    self._deleted.clear()
                    self._deleted.update(deleted_snapshot)

    async def is_deleted(self, conversation_id: str) -> bool:
        """Вернуть `True`, если разговор удалён (точка отзыва в памяти)."""
        return conversation_id in self._deleted

    async def upsert(self, conversation: ConversationRecord, *, now: datetime) -> ConversationRecord:
        """Создать разговор либо обновить `updated_at`/`agent_id`/пустой заголовок."""
        async with self._lock:
            if self._tombstones is not None and await self._tombstones.is_user_deleted(user_id=conversation.user_id):
                raise AccountDeletedError('Аккаунт удалён: разговор больше не создаётся.')
            existing = self._conversations.get(conversation.conversation_id)
            if conversation.conversation_id in self._deleted:
                raise NotFoundError('Разговор удалён: новые сообщения не записываются.')
            if existing is not None and existing.user_id != conversation.user_id:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')
            if existing is not None and existing.conversation_kind != conversation.conversation_kind:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')
            if existing is None:
                stored = replace(
                    conversation,
                    created_at=conversation.created_at or now,
                    updated_at=now,
                )
                self._conversations[stored.conversation_id] = stored
                return stored
            updated = replace(
                existing,
                agent_id=conversation.agent_id or existing.agent_id,
                title=existing.title or conversation.title,
                thread_id=conversation.thread_id or existing.thread_id,
                updated_at=now,
            )
            self._conversations[updated.conversation_id] = updated
            return updated

    async def append(self, message: MessageRecord, *, now: datetime) -> MessageRecord | None:
        """Добавить сообщение; `None`, если доставка уже записана.

        Дедупликация повторяет ограничения PostgreSQL: `message_id` уникален,
        а ответ ассистента — один на запуск (частичный unique-индекс по
        `run_id`). Поэтому второй assistant с другим `message_id` не создаёт
        строку: иначе повторная финализация выглядела бы успешной.
        """
        async with self._lock:
            key = message.message_id
            if key in self._seen:
                return None
            if message.role == 'assistant' and message.run_id in self._assistant_runs:
                return None
            history = self._messages.setdefault(message.conversation_id, [])
            stored = replace(
                message,
                seq=len(history) + 1,
                created_at=message.created_at or now,
            )
            history.append(stored)
            self._seen.add(key)
            if message.role == 'assistant':
                self._assistant_runs.add(message.run_id)
            return stored

    async def get(self, conversation_id: str) -> ConversationRecord | None:
        """Вернуть обычный разговор по идентификатору; удалённый/скрытый — `None`."""
        if conversation_id in self._deleted:
            return None
        existing = self._conversations.get(conversation_id)
        if existing is None or existing.conversation_kind != CONVERSATION_KIND_CHAT:
            return None
        return existing

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ConversationRecord, ...]:
        """Вернуть обычные разговоры пользователя от новых к старым."""
        items = [
            item
            for item in self._conversations.values()
            if item.user_id == user_id
            and item.conversation_id not in self._deleted
            and item.conversation_kind == CONVERSATION_KIND_CHAT
        ]
        items.sort(key=lambda item: (item.updated_at, item.conversation_id), reverse=True)
        return tuple(items[:limit])

    async def get_message_by_run(self, run_id: str, *, role: str) -> MessageRecord | None:
        """Вернуть сообщение запуска по роли."""
        for messages in self._messages.values():
            for message in messages:
                if message.run_id == run_id and message.role == role:
                    return message
        return None

    async def list_user_messages_for_run(self, run_id: str) -> tuple[MessageRecord, ...]:
        """Вернуть пользовательские ходы запуска в порядке `created_at`, `message_id`."""
        items = [
            message
            for messages in self._messages.values()
            for message in messages
            if message.run_id == run_id and message.role == 'user'
        ]
        items.sort(key=lambda item: (item.created_at.timestamp() if item.created_at else 0.0, item.message_id))
        return tuple(items)

    async def list_messages(self, conversation_id: str, *, limit: int) -> tuple[MessageRecord, ...]:
        """Вернуть последние `limit` сообщений в порядке `seq` (пусто при `limit <= 0`)."""
        if limit <= 0:
            return ()
        history = self._messages.get(conversation_id, [])
        return tuple(history[-limit:])

    async def last_message_seq(self, conversation_id: str) -> int:
        """Вернуть последний `seq` разговора либо `0`."""
        history = self._messages.get(conversation_id, [])
        return history[-1].seq if history else 0

    async def list_messages_until(
        self,
        conversation_id: str,
        *,
        max_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние сообщения с `seq <= max_seq` в порядке `seq` (пусто при `limit <= 0`)."""
        if limit <= 0:
            return ()
        history = [message for message in self._messages.get(conversation_id, []) if message.seq <= max_seq]
        return tuple(history[-limit:])

    async def list_messages_before(
        self,
        conversation_id: str,
        *,
        before_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние сообщения с `seq < before_seq` в порядке `seq` (пусто при `limit <= 0`)."""
        if limit <= 0:
            return ()
        history = [message for message in self._messages.get(conversation_id, []) if message.seq < before_seq]
        return tuple(history[-limit:])

    async def delete(self, *, conversation_id: str, user_id: str, now: datetime) -> ConversationDeletionOutcome:
        """Удалить разговор владельца, его сообщения и запуски (in-memory паритет).

        Паритет с PostgreSQL: сначала ACL и tombstone, затем активный запуск.
        Проверка владельца раньше проверки запуска обязательна: иначе чужой
        разговор с активным запуском отвечал бы `ACTIVE_RUN` и раскрывал его
        состояние. Повторное удаление — `ALREADY_DELETED`, неизвестный
        идентификатор — `ABSENT`, активный запуск — `ACTIVE_RUN` без мутаций,
        чужой разговор — `ForbiddenError`. Удаление мягкое: сообщения и запуски
        остаются, но `get`/`list_for_user` их не показывают, а `upsert` отвергает
        запись по tombstone.
        """
        async with self._lock:
            tombstone = self._deleted.get(conversation_id)
            if tombstone is not None:
                # Чужой tombstone неотличим от чужого живого разговора.
                if tombstone != user_id:
                    raise ForbiddenError('Разговор принадлежит другому пользователю.')
                return ConversationDeletionOutcome(ConversationDeleteStatus.ALREADY_DELETED)
            existing = self._conversations.get(conversation_id)
            if existing is None or existing.conversation_kind != CONVERSATION_KIND_CHAT:
                return ConversationDeletionOutcome(ConversationDeleteStatus.ABSENT)
            if existing.user_id != user_id:
                raise ForbiddenError('Разговор принадлежит другому пользователю.')
            if self._runs is not None:
                active = await self._runs.find_active_by_conversation(conversation_id)
                if active is not None and active.status in ACTIVE_RUN_STATUSES:
                    return ConversationDeletionOutcome(ConversationDeleteStatus.ACTIVE_RUN)
            # Мягкое удаление: содержимое остаётся, чтения его уже не видят.
            self._deleted[conversation_id] = user_id
        return ConversationDeletionOutcome(ConversationDeleteStatus.DELETED)


__all__ = [
    'InMemoryConversationRepository',
    'RunDeletionCollaborator',
]
