"""Порты истории разговоров, оценок ответов и ссылок на read-only просмотр.

Реализации истории:
    * in-memory — `tests.support.storage` (только тесты);
    * PostgreSQL — `src.infrastructure.persistence.conversations.history_store_postgres`.

Чтение защищено ACL в сценариях (`queries.py`). Запись проверяет владельца на уровне
адаптера (defense-in-depth): `upsert` с чужим `conversation_id` поднимает `ForbiddenError`,
поэтому клиентский id не может «перехватить» чужой разговор. Дедупликация
сообщений — по `message_id`, а ответ ассистента дополнительно уникален на
запуск: повторная доставка хода не создаёт второе сообщение.

Оценка — сигнал предпочтений, а не часть истории: одна оценка на пару
`(conversation_id, run_id)`, снятие удаляет строку. Ссылка — capability: в БД лежит
только SHA-256 токена, активность определяется окном `expires_at` и отсутствием
`revoked_at`; отзыв не удаляет запись, чтобы сохранить историю действий.

Удаление разговора — мягкое: запись получает `deleted_at` и tombstone, поэтому
пользовательские чтения её не видят, а содержимое живёт неделю для восстановления.
Физическую очистку выполняет retention (`purge_soft_deleted_conversations`), а
tombstone остаётся точкой отзыва, чтобы запоздалая запись из устаревшей вкладки
не восстановила чат.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.conversations.dto import (
        ConversationDeletionOutcome,
        ConversationForkRecord,
        ConversationRecord,
        ConversationShareRecord,
        ConversationState,
        ConversationSummary,
        MessageFeedbackRecord,
        MessageRecord,
        SessionSearchHit,
    )
    from src.application.conversations.read_models import ConversationSnapshot


@runtime_checkable
class ConversationRepositoryPort(Protocol):
    """Хранилище разговоров и сообщений."""

    async def upsert(self, conversation: ConversationRecord, *, now: datetime) -> ConversationRecord:
        """Создать разговор либо обновить `updated_at`/`agent_id`/заголовок.

        Заголовок обновляется только если он ещё пуст, а `agent_id` — только
        непустым значением: поздние ходы не должны перетирать метаданные.
        """
        ...

    async def append(self, message: MessageRecord, *, now: datetime) -> MessageRecord | None:
        """Добавить сообщение; `None`, если доставка уже записана.

        Ответ ассистента уникален в рамках запуска (`run_id`), пользовательский
        ход — по `message_id`: очередь позволяет несколько ходов, но второй
        финальный ответ того же запуска не создаётся.
        """
        ...

    async def get(self, conversation_id: str) -> ConversationRecord | None:
        """Вернуть разговор по идентификатору либо `None`."""
        ...

    async def get_fork(self, conversation_id: str) -> ConversationForkRecord | None:
        """Вернуть запись ветки разговора либо `None`."""
        ...

    async def get_fork_by_idempotency(
        self,
        *,
        source_conversation_id: str,
        idempotency_key: str,
    ) -> ConversationForkRecord | None:
        """Найти ветку по ключу повтора в рамках исходного разговора."""
        ...

    async def lock_fork_idempotency(
        self,
        *,
        source_conversation_id: str,
        idempotency_key: str,
    ) -> None:
        """Сериализовать конкурентное ветвление с одним ключом в текущей транзакции."""
        ...

    async def create_fork(self, fork: ConversationForkRecord, *, now: datetime) -> ConversationForkRecord:
        """Записать ветку разговора и вернуть сохранённую запись.

        Raises:
            IdempotencyConflictError: Та же пара
                `(source_conversation_id, idempotency_key)` уже записана.
        """
        ...

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ConversationRecord, ...]:
        """Вернуть обычные разговоры пользователя от новых к старым.

        Скрытые `research`/`subagent` в обычный список не входят: они доступны
        только серверному сценарию задачи.
        """
        ...

    async def get_message_by_run(self, run_id: str, *, role: str) -> MessageRecord | None:
        """Вернуть сообщение запуска по роли (`user`/`assistant`), включая служебный вход."""
        ...

    async def list_user_messages_for_run(self, run_id: str) -> tuple[MessageRecord, ...]:
        """Вернуть все пользовательские ходы запуска в хронологическом порядке.

        Один запуск может получить несколько ходов из очереди, поэтому выборка
        одного сообщения была бы недетерминированной. Порядок задаётся
        `created_at`, а `message_id` — стабильный tie-breaker при одинаковых
        метках времени. Служебный вход системного запуска (`metadata.origin`)
        не считается ходом пользователя и исключается. Пустой кортеж означает,
        что ходов нет.
        """
        ...

    async def list_messages(self, conversation_id: str, *, limit: int) -> tuple[MessageRecord, ...]:
        """Вернуть последние `limit` видимых сообщений в порядке `seq`."""
        ...

    async def last_message_seq(self, conversation_id: str) -> int:
        """Вернуть последний `seq` видимой истории разговора либо `0`."""
        ...

    async def list_messages_until(
        self,
        conversation_id: str,
        *,
        max_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние видимые сообщения с `seq <= max_seq` в порядке `seq`."""
        ...

    async def list_messages_up_to(self, conversation_id: str, *, max_seq: int) -> tuple[MessageRecord, ...]:
        """Вернуть все видимые сообщения разговора с `seq <= max_seq` в порядке `seq`.

        Нужен снимку ветки: контекст обязан включать весь срез до границы, а не
        последнюю страницу размера `limit`; служебный вход системного запуска
        в контекст не попадает.
        """
        ...

    async def list_messages_before(
        self,
        conversation_id: str,
        *,
        before_seq: int,
        limit: int,
    ) -> tuple[MessageRecord, ...]:
        """Вернуть последние видимые сообщения с `seq < before_seq` в порядке `seq`.

        Курсор строгий, поэтому страницы не пересекаются: сообщение с
        `seq == before_seq` уже было отдано предыдущей страницей.
        """
        ...

    async def delete(self, *, conversation_id: str, user_id: str, now: datetime) -> ConversationDeletionOutcome:
        """Удалить разговор владельца вместе со всем содержимым.

        Одна транзакция и advisory lock по `user_id`: он сериализует удаление с
        приёмом хода, финализацией запуска и удалением аккаунта, поэтому
        запоздалая запись не пересоздаёт чат после `DELETE`.

        Удаляются сообщения, ссылки, оценки, счётчик поиска (FK-каскад от
        разговора), запуски разговора с журналом, входами, метриками,
        операциями и предложениями, а также состояние графа по `thread_id`.
        Запуски удаляются явно: FK на разговор у них нет намеренно, и без этого
        текст ответа остался бы в `app.run_events`.

        В той же транзакции пишется tombstone `app.deleted_conversations`:
        повторное удаление возвращает `ALREADY_DELETED` и ничего не меняет,
        отсутствующий разговор — `ABSENT` (оба случая не раскрывают
        существование чужого). Если в разговоре есть активный запуск, никакая
        строка не меняется и возвращается `ACTIVE_RUN`.

        Raises:
            ForbiddenError: Разговор принадлежит другому пользователю.
        """
        ...


@runtime_checkable
class ConversationReadModelPort(Protocol):
    """Read-модель разговора: один снимок и ACL внутри SQL.

    Порт не знает про HTTP и principal: владелец передаётся явно, недоступный
    разговор возвращается как `None`, чтобы граница отвечала единым отказом.
    """

    async def list_conversations(self, *, user_id: str, limit: int) -> tuple[ConversationSummary, ...]:
        """Вернуть строки списка разговоров с `last_message_seq`."""
        ...

    async def search_conversations_by_title(
        self,
        *,
        user_id: str,
        title_pattern: str,
        limit: int,
    ) -> tuple[SessionSearchHit, ...]:
        r"""Найти живые разговоры владельца по заголовку (`chat` и `research`).

        `title_pattern` — уже экранированный вызывающим LIKE-шаблон с `%`
        вокруг подстроки; SQL применяет `ILIKE ... ESCAPE '\'`. Удалённые
        разговоры, `subagent` и чужие заголовки не читаются; содержимое
        сообщений не запрашивается.
        """
        ...

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        """Вернуть композитное состояние; `None` — нет разговора, чужой или tombstone."""
        ...

    async def read_snapshot(
        self,
        *,
        conversation_id: str,
        actor_user_id: str,
        message_limit: int,
        event_limit: int,
        after_seq: int,
    ) -> ConversationSnapshot | None:
        """Собрать согласованный снимок разговора одной read-транзакцией."""
        ...


@runtime_checkable
class MessageFeedbackStorePort(Protocol):
    """Хранилище оценок ответов."""

    async def upsert(self, feedback: MessageFeedbackRecord, *, now: datetime) -> MessageFeedbackRecord:
        """Сохранить или заменить оценку запуска."""
        ...

    async def delete(self, *, conversation_id: str, run_id: str, user_id: str) -> None:
        """Снять оценку; повторное снятие безопасно."""
        ...

    async def list_for_conversation(self, *, conversation_id: str, user_id: str) -> dict[str, int]:
        """Вернуть оценки разговора как `run_id → rating`."""
        ...


@runtime_checkable
class FeedbackAnnotationPort(Protocol):
    """Внешняя аннотация оценки ответа по идентификатору трейса.

    Порт намеренно узкий: реализация не получает текст сообщения, профиль,
    email или `user_id` — только `trace_id`, `run_id` и `rating`. Сбой
    публикации остаётся best-effort и не меняет сохранённую оценку.
    """

    async def annotate(self, *, trace_id: str, run_id: str, rating: int) -> None:
        """Опубликовать оценку запуска; сбой не должен менять сценарий."""
        ...


@runtime_checkable
class RunTraceLookupPort(Protocol):
    """Узкий lookup сохранённого `trace_id` запуска для внешней аннотации."""

    async def get_trace_id(self, run_id: str) -> str | None:
        """Вернуть 32-hex trace id запуска либо `None`, если трейс не записан."""
        ...


@runtime_checkable
class ConversationShareStorePort(Protocol):
    """Хранилище ссылок на разговор."""

    async def create(self, share: ConversationShareRecord, *, token_hash: str) -> ConversationShareRecord:
        """Сохранить ссылку с хешем токена."""
        ...

    async def get_by_token_hash(self, token_hash: str) -> ConversationShareRecord | None:
        """Вернуть ссылку по хешу токена, включая истёкшие и отозванные.

        Состояние проверяет сценарий: он различает «истекла» и «отозвана»,
        а неизвестный токен не должен подтверждать существование.
        """
        ...

    async def list_for_conversation(self, conversation_id: str) -> tuple[ConversationShareRecord, ...]:
        """Вернуть неотозванные ссылки разговора от новых к старым."""
        ...

    async def extend(
        self,
        *,
        share_id: str,
        conversation_id: str,
        owner_user_id: str,
        expires_at: datetime,
    ) -> ConversationShareRecord | None:
        """Продлить неотозванную ссылку владельца; `None`, если не нашли."""
        ...

    async def revoke_active(
        self,
        *,
        conversation_id: str,
        owner_user_id: str,
        now: datetime,
    ) -> int:
        """Отозвать неотозванные и неистёкшие ссылки владельца; вернуть число отозванных.

        Истёкшая ссылка уже не даёт доступа: отзыв не меняет вид отказа и не
        попадает в счётчик.
        """
        ...

    async def revoke_active_for_user(self, *, owner_user_id: str, now: datetime) -> int:
        """Отозвать все неотозванные и неистёкшие ссылки владельца во всех разговорах.

        Срез ссылки заморожен, но текст пользовательских сообщений остаётся
        доступен по ранее выданной ссылке: массовый отзыв прекращает весь
        доступ владельца одним действием. Истёкшие ссылки не отзываются и в
        счётчик не входят.
        """
        ...


__all__ = [
    'ConversationReadModelPort',
    'ConversationRepositoryPort',
    'ConversationShareStorePort',
    'FeedbackAnnotationPort',
    'MessageFeedbackStorePort',
    'RunTraceLookupPort',
]
