"""Запись истории разговора: пользовательский ход и финальный ответ.

Зачем отдельный сценарий: приём хода (`AcceptTurnUseCase`) и worker
(`RunWorker`) должны писать историю одинаково. Сервис идемпотентен по
`(run_id, role)`, поэтому повторная доставка команды или повторный `_finish`
не создают дублей.

Границы:
    * текст ответа хранится только здесь, а не в `app.run_events`;
    * ошибка записи истории не должна ломать исполнение — политику «не падать»
      задаёт вызывающая сторона, сервис лишь поднимает исключение.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    MAX_TITLE_CHARS,
    ConversationRecord,
    MessageRecord,
    MessageRole,
    is_system_origin_metadata,
)
from src.application.events import RunStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.ports import ConversationRepositoryPort

__all__ = ['ConversationHistoryService', 'conversation_title']

_log = logging.getLogger(__name__)


def _normalize_message_metadata(metadata: object) -> dict[str, Any]:
    """Оставить JSON-объект метаданных сообщения; невалидное значение — пустой объект."""
    if not isinstance(metadata, Mapping):
        return {}
    return {str(key): value for key, value in metadata.items() if isinstance(key, str)}


def conversation_title(text: str) -> str:
    """Собрать заголовок разговора из первого хода (одна строка, обрезка)."""
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), '')
    return first_line[:MAX_TITLE_CHARS]


class ConversationHistoryService:
    """Идемпотентно записывать сообщения и метаданные разговора."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            conversations: Хранилище разговоров и сообщений.
            clock: Источник времени (тесты подменяют детерминированными часами).
            id_factory: Генератор идентификаторов сообщений (тесты).
        """
        self._conversations = conversations
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def record_user_message(  # noqa: PLR0913 - явные поля записи хода
        self,
        *,
        conversation_id: str,
        user_id: str,
        thread_id: str,
        agent_id: str,
        run_id: str,
        content: str,
        message_id: str | None = None,
        conversations: ConversationRepositoryPort | None = None,
        conversation_kind: str = CONVERSATION_KIND_CHAT,
        metadata: Mapping[str, Any] | None = None,
    ) -> MessageRecord | None:
        """Записать ход пользователя (заголовок разговора берётся из него).

        Args:
            conversation_id: Разговор.
            user_id: Владелец разговора.
            thread_id: Контекст графа.
            agent_id: Разрешённый сервером агент.
            run_id: Запуск, породивший сообщение.
            content: Текст хода.
            message_id: Идентификатор сообщения; для сообщений очереди он
                совпадает с `app.run_messages.message_id`, поэтому повтор
                доставки не создаёт второй ход.
            conversations: Транзакционно-связанное хранилище; подменяет
                `self._conversations`, чтобы приём писал в свою транзакцию.
            conversation_kind: Вид создаваемого разговора (`chat`/`research`/`subagent`).
            metadata: Машинные метаданные сообщения (`citations` или `origin`
                служебного входа системного запуска).

        Returns:
            Сохранённое сообщение либо `None`, если такая пара уже записана.
        """
        text = content.strip()
        if not text:
            return None
        return await self._record(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=thread_id,
            agent_id=agent_id,
            run_id=run_id,
            role='user',
            content=text,
            title='' if is_system_origin_metadata(metadata) else conversation_title(text),
            message_id=message_id,
            conversations=conversations,
            conversation_kind=conversation_kind,
            metadata=metadata,
        )

    async def message_for_run(
        self,
        run_id: str,
        *,
        role: str,
        conversations: ConversationRepositoryPort | None = None,
    ) -> MessageRecord | None:
        """Вернуть сообщение запуска без раскрытия всей истории."""
        return await (conversations or self._conversations).get_message_by_run(run_id, role=role)

    async def user_messages_for_run(self, run_id: str) -> tuple[MessageRecord, ...]:
        """Вернуть пользовательские ходы запуска без служебного входа.

        Один запуск может содержать несколько ходов из очереди, поэтому
        извлечение памяти обязано видеть их все, а не одно произвольное
        сообщение. Порядок — `created_at`, затем `message_id`; служебный вход
        системного запуска не считается словами пользователя.
        """
        return await self._conversations.list_user_messages_for_run(run_id)

    async def record_assistant_message(  # noqa: PLR0913 - явные поля записи ответа
        self,
        *,
        conversation_id: str,
        user_id: str,
        thread_id: str,
        agent_id: str,
        run_id: str,
        content: str,
        caveat: str = '',
        conversation_kind: str = CONVERSATION_KIND_CHAT,
        metadata: Mapping[str, Any] | None = None,
    ) -> MessageRecord | None:
        """Записать финальный ответ ассистента.

        Args:
            conversation_id: Разговор.
            user_id: Владелец разговора.
            thread_id: Контекст графа.
            agent_id: Агент, сформировавший ответ.
            run_id: Запуск, породивший сообщение.
            content: Текст ответа.
            caveat: Системная оговорка к ответу.
            conversation_kind: Вид разговора (`chat`/`research`/`subagent`), если он создаётся.
            metadata: Машинные метаданные сообщения (`citations`).

        Returns:
            Сохранённое сообщение либо `None`, если пара уже записана или текст пуст.
        """
        text = content.strip()
        if not text:
            return None
        return await self._record(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=thread_id,
            agent_id=agent_id,
            run_id=run_id,
            role='assistant',
            content=text,
            caveat=caveat,
            conversation_kind=conversation_kind,
            metadata=metadata,
        )

    async def record_final_reply(
        self,
        *,
        conversation_id: str,
        user_id: str,
        thread_id: str,
        agent_id: str,
        run_id: str,
        payload: Any,
        conversation_kind: str = CONVERSATION_KIND_CHAT,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        """Записать финальный ответ; `False`, если историю сохранить не удалось.

        Вызывающая сторона обязана учесть `False`: `completed` без сохранённого
        ответа нарушает контракт восстановления после reload. Ошибка не
        пробрасывается, чтобы вызывающая сторона могла выбрать честный статус,
        а не потерять уже полученный ответ.
        """
        if not isinstance(payload, Mapping):
            return True
        status = str(payload.get('status') or '')
        if status not in {RunStatus.COMPLETED.value, RunStatus.DEGRADED.value}:
            return True
        text = str(payload.get('final_text') or '').strip()
        if not text:
            return True
        try:
            await self.record_assistant_message(
                conversation_id=conversation_id,
                user_id=user_id,
                thread_id=thread_id,
                agent_id=agent_id,
                run_id=run_id,
                content=text,
                caveat=str(payload.get('answer_caveat') or ''),
                conversation_kind=conversation_kind,
                metadata=metadata,
            )
        except Exception as exc:  # noqa: BLE001 - вызывающая сторона выберет degraded
            _log.error(
                'не удалось записать ответ в историю',
                extra={'run_id': run_id, 'conversation_id': conversation_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return False
        return True

    async def _record(  # noqa: PLR0913 - явные поля вставки, без скрытых DTO
        self,
        *,
        conversation_id: str,
        user_id: str,
        thread_id: str,
        agent_id: str,
        run_id: str,
        role: MessageRole,
        content: str,
        caveat: str = '',
        title: str = '',
        message_id: str | None = None,
        conversations: ConversationRepositoryPort | None = None,
        conversation_kind: str = CONVERSATION_KIND_CHAT,
        metadata: Mapping[str, Any] | None = None,
    ) -> MessageRecord | None:
        """Создать/обновить разговор и вставить сообщение (дедуп по `run_id`+`role`)."""
        target = conversations or self._conversations
        now = self._clock()
        await target.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id=user_id,
                thread_id=thread_id,
                agent_id=agent_id,
                title=title,
                conversation_kind=conversation_kind,
                created_at=now,
                updated_at=now,
            ),
            now=now,
        )
        return await target.append(
            MessageRecord(
                conversation_id=conversation_id,
                message_id=message_id or (f'{run_id}:{role}' if run_id else self._id_factory()),
                run_id=run_id,
                role=role,
                content=content,
                caveat=caveat,
                created_at=now,
                metadata=_normalize_message_metadata(metadata),
            ),
            now=now,
        )
