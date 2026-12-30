"""DTO истории разговоров: список чатов и их сообщения (этап S6).

История отделена от журнала запусков: `app.run_events` — транспорт доставки
(дельты, статусы, карточки), а `app.conversations`/`app.messages` — то, что
пользователь видит после перезагрузки и из чего строится список чатов.
Текст ответа живёт в истории, поэтому журнал можно чистить по retention.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from src.application.citations import citations_from_metadata
from src.application.conversations.visibility import (
    BACKGROUND_EXECUTION_CLASSES,
    CONVERSATION_KIND_CHAT,
    CONVERSATION_KIND_RESEARCH,
    CONVERSATION_KIND_SUBAGENT,
    CURATION_EXCLUDED_EXECUTION_CLASSES,
    HIDDEN_CONVERSATION_KINDS,
    SEARCH_CONVERSATION_KINDS,
    SYSTEM_ORIGIN_EXECUTION_CLASSES,
    SYSTEM_ORIGIN_METADATA_KEY,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
    TRIGGER_EXCLUDED_EXECUTION_CLASSES,
    USER_RUN_LIST_EXCLUDED_CLASSES,
    conversation_kind_for,
    is_hidden_conversation_kind,
    is_system_origin_message,
    is_system_origin_metadata,
)

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.citations import Citation
    from src.application.events import RunStatus

#: Роль автора сообщения. Другие роли в истории не хранятся.
MessageRole = Literal['user', 'assistant']

#: Максимальная длина заголовка разговора (первая строка хода).
MAX_TITLE_CHARS = 80

# Константы вида разговора реэкспортируются из visibility для существующих
# импортов `application.conversations.dto`; источник правил — один модуль.


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    """Разговор пользователя (`app.conversations`).

    Attributes:
        conversation_id: Идентификатор разговора (владелец истории).
        user_id: Владелец разговора (ACL при чтении).
        thread_id: Контекст графа LangGraph, к которому привязан разговор.
        agent_id: Последний использованный агент (`''` до первого хода).
        title: Заголовок для списка чатов (первая строка первого хода).
        conversation_kind: Вид разговора (`chat`, скрытые `research`/`subagent`).
        created_at: Время создания.
        updated_at: Время последнего сообщения (сортировка списка).
    """

    conversation_id: str
    user_id: str
    thread_id: str
    agent_id: str = ''
    title: str = ''
    conversation_kind: str = CONVERSATION_KIND_CHAT
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConversationShareRecord:
    """Ссылка на read-only просмотр разговора (`app.conversation_shares`).

    Хранится только SHA-256 токена: сам токен показывается владельцу один раз
    при создании и восстановлению из БД не подлежит.

    Attributes:
        share_id: Идентификатор ссылки (не токен).
        conversation_id: Разговор, который открывается по ссылке.
        owner_user_id: Владелец, создавший ссылку (ACL отзыва).
        snapshot_seq: Последний `seq` сообщения на момент создания ссылки;
            просмотр заморожен на этом срезе.
        created_at: Время создания ссылки.
        expires_at: Конец окна доступа; после него ссылка недействительна.
        revoked_at: Время отзыва; `None` — активна до `expires_at`.
    """

    share_id: str
    conversation_id: str
    owner_user_id: str
    snapshot_seq: int = 0
    created_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MessageFeedbackRecord:
    """Оценка ответа ассистента (`app.message_feedback`).

    Одна оценка на пару `(conversation_id, run_id)`: у запуска ровно один
    финальный ответ. `rating` — `1` (полезно) или `-1` (не полезно); снятие
    оценки удаляет строку.

    Attributes:
        conversation_id: Разговор, к которому относится ответ.
        run_id: Запуск, породивший ответ.
        user_id: Кто поставил оценку.
        rating: `1` или `-1`.
        created_at: Время первой оценки.
        updated_at: Время последнего изменения.
    """

    conversation_id: str
    run_id: str
    user_id: str
    rating: int
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SharedConversationPage:
    """Замороженный срез разговора для просмотра по ссылке.

    Намеренно не содержит `ConversationRecord`: идентификатор владельца и
    `thread_id` получателю ссылки не нужны, а лишние поля расширяли бы
    поверхность утечки.

    Attributes:
        conversation_id: Разговор, открытый по ссылке.
        title: Заголовок для шапки просмотра.
        messages: Сообщения до `snapshot_seq` включительно.
        shared_at: Время создания ссылки (для подписи «срез на …»).
    """

    conversation_id: str
    title: str
    messages: tuple[MessageRecord, ...]
    shared_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MessageRecord:
    """Сообщение разговора (`app.messages`).

    Attributes:
        conversation_id: Разговор, которому принадлежит сообщение.
        message_id: Стабильный идентификатор (дедупликация доставки).
        run_id: Запуск, породивший сообщение (одна пара user/assistant на запуск).
        role: Автор сообщения.
        content: Текст сообщения.
        caveat: Системная оговорка к ответу (`''`, если проверки выполнены).
        seq: Порядковый номер внутри разговора (выдаёт хранилище).
        created_at: Время записи.
        metadata: Машинные метаданные сообщения (`citations`, `origin`
            служебного входа); без пользовательского текста и PII.
    """

    conversation_id: str
    message_id: str
    run_id: str
    role: MessageRole
    content: str
    caveat: str = ''
    seq: int = 0
    created_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def citations(self) -> tuple[Citation, ...]:
        """Вернуть проверенные citations `metadata.citations` сообщения."""
        return citations_from_metadata(self.metadata)

    @property
    def is_system_origin(self) -> bool:
        """Служебный вход системного запуска скрыт из пользовательской ленты."""
        return is_system_origin_message(self.role, self.metadata)


@dataclass(frozen=True, slots=True)
class FinalReply:
    """Финальный ответ, который пишется в одной транзакции с terminal run.

    Attributes:
        conversation: Метаданные разговора для upsert.
        message: Сообщение ассистента с текстом ответа.
    """

    conversation: ConversationRecord
    message: MessageRecord


@dataclass(frozen=True, slots=True)
class ConversationForkView:
    """Сводка ветки разговора для UI.

    Идентификаторы исходного разговора и запуска остаются серверными: ссылка на
    источник не даёт доступа к чужому контексту.

    Attributes:
        source_title: Заголовок исходного разговора на момент ветвления.
        source_excerpt: Выдержка для карточки: финальный ответ исходного запуска
            в обычном ветвлении либо старый текст переписываемой реплики в
            режиме `rewrite_last`.
        message_count: Сколько сообщений исходного контекста перенесено в ветку:
            по финальный ответ (включительно) либо строго до переписываемой
            реплики пользователя.
        created_at: Время создания ветки.
    """

    source_title: str = ''
    source_excerpt: str = ''
    message_count: int = 0
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConversationForkRecord:
    """Запись ветки разговора (`app.conversation_forks`).

    Attributes:
        conversation_id: Новый разговор-ветка.
        source_conversation_id: Разговор-источник (только серверная сторона).
        source_run_id: Запуск источника: в обычном ветвлении — чей финальный
            ответ стал срезом; в `rewrite_last` — запуск переписываемой реплики
            пользователя.
        source_title: Заголовок источника на момент ветвления.
        source_excerpt: Первые ~280 символов выдержки с пробелами сжаты:
            финальный ответ среза либо старый текст пользователя в `rewrite_last`.
        context_messages: Нормализованный снимок `(role, content)`: по финальный
            ответ включительно либо строго до переписываемой реплики пользователя.
        idempotency_key: Ключ повтора команды ветвления либо `None`.
        run_id: Запуск, созданный для первого хода ветки, если уже записан.
        created_at: Время создания записи.
    """

    conversation_id: str
    source_conversation_id: str
    source_run_id: str
    source_title: str = ''
    source_excerpt: str = ''
    context_messages: tuple[tuple[str, str], ...] = ()
    idempotency_key: str | None = None
    run_id: str | None = None
    created_at: datetime | None = None

    @property
    def message_count(self) -> int:
        """Число сообщений перенесённого контекста."""
        return len(self.context_messages)

    def to_view(self) -> ConversationForkView:
        """Свернуть запись в безопасную для UI сводку без идентификаторов источника."""
        return ConversationForkView(
            source_title=self.source_title,
            source_excerpt=self.source_excerpt,
            message_count=self.message_count,
            created_at=self.created_at,
        )


@dataclass(frozen=True, slots=True)
class ConversationPage:
    """Страница истории разговора для UI.

    Attributes:
        conversation: Метаданные разговора.
        messages: Сообщения в порядке `seq`.
        fork: Сводка ветки, если разговор создан ветвлением.
    """

    conversation: ConversationRecord
    messages: tuple[MessageRecord, ...] = ()
    fork: ConversationForkView | None = None


@dataclass(frozen=True, slots=True)
class RunRef:
    """Минимальная ссылка на запуск для live-синхронизации.

    Watcher читает состояние раз в секунду; журнал и полный run-объект ему не
    нужны, поэтому ссылка содержит идентификатор, статус и позицию журнала.
    `last_seq` нужен дешёвому precheck view-курсора: `updated_at` запуска не
    меняется от дописывания события.
    """

    run_id: str
    status: RunStatus
    last_seq: int = -1

    def as_dict(self) -> dict[str, str | int]:
        """Вернуть JSON-совместимое представление (`status` — строкой)."""
        return {'run_id': self.run_id, 'status': self.status.value, 'last_seq': self.last_seq}


@dataclass(frozen=True, slots=True)
class ConversationState:
    """Композитное состояние разговора (контракт live-sync).

    Attributes:
        conversation_id: Разговор, к которому относится состояние.
        message_seq: Последний `seq` истории (`0`, если сообщений нет).
        updated_at: Время последней записи истории (статус run его не двигает).
        deleted: Всегда `False` в успешном ответе; tombstone даёт `not_found`.
        active_run: `accepted|running|awaiting_decision` либо `None`.
        latest_run: Последний запуск в любом статусе.
        pending_proposal_ids: `pending`-предложения активного запуска по `action_index`.
        queue_count: Сколько сообщений ждёт доставки в активном запуске.
        background_tasks_active: Сколько фоновых задач разговора ещё активно.
        background_tasks_undelivered: Сколько готовых исходов ещё не доставлено.
        background_tasks_revision: Непрозрачная ревизия набора задач для polling.
    """

    conversation_id: str
    message_seq: int
    updated_at: datetime | None
    deleted: bool = False
    active_run: RunRef | None = None
    latest_run: RunRef | None = None
    pending_proposal_ids: tuple[str, ...] = ()
    queue_count: int = 0
    background_tasks_active: int = 0
    background_tasks_undelivered: int = 0
    background_tasks_revision: str = ''


@dataclass(frozen=True, slots=True)
class ConversationSummary:
    """Строка списка разговоров с позицией истории (без N+1 в UI)."""

    conversation_id: str
    title: str = ''
    agent_id: str = ''
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_message_seq: int = 0


@dataclass(frozen=True, slots=True)
class SessionSearchHit:
    """Краткая карточка разговора, найденного по названию.

    Содержимое сообщений в результат не входит: поиск идёт только по
    заголовку, а `title` остаётся недоверенными данными для модели.

    Attributes:
        conversation_id: Найденный разговор владельца.
        title: Заголовок разговора.
        updated_at: Время последнего обновления (сортировка выдачи).
        conversation_kind: Вид разговора (`chat` или `research`; `subagent` не ищется).
    """

    conversation_id: str
    title: str
    updated_at: datetime | None = None
    conversation_kind: str = CONVERSATION_KIND_CHAT


@dataclass(frozen=True, slots=True)
class MessagePage:
    """Страница истории с курсором в прошлое.

    Attributes:
        conversation_id: Разговор страницы.
        messages: Сообщения в порядке возрастания `seq`.
        has_more: Есть ли сообщения старше отданной страницы.
        next_before_seq: Курсор следующей (более старой) страницы либо `None`.
        message_seq: Последний `seq` всего разговора.
    """

    conversation_id: str
    messages: tuple[MessageRecord, ...]
    has_more: bool
    next_before_seq: int | None
    message_seq: int


class ConversationDeleteStatus(StrEnum):
    """Итог удаления разговора на уровне хранилища.

    `deleted` и `already_deleted` различимы, потому что повторное удаление —
    законный успех, а «такого разговора нет» не должно подтверждать
    существование чужого: оба случая отвечают успехом без раскрытия.
    `active_run` возвращается как результат, а не исключение: гонку с приёмом
    хода решает адаптер внутри своей транзакции, а сценарий переводит её в
    `BusyError`.
    """

    DELETED = 'deleted'
    ALREADY_DELETED = 'already_deleted'
    ABSENT = 'absent'
    ACTIVE_RUN = 'active_run'


@dataclass(frozen=True, slots=True)
class ConversationDeletionOutcome:
    """Что сделало хранилище: статус и счётчики для журнала.

    Attributes:
        status: Итог операции.
        runs_deleted: Сколько запусков разговора удалено (вместе с журналом,
            входами, метриками, операциями и предложениями).
        graph_rows: Сколько строк состояния графа удалено по `thread_id`.
    """

    status: ConversationDeleteStatus
    runs_deleted: int = 0
    graph_rows: int = 0


@dataclass(frozen=True, slots=True)
class ConversationDeletionResult:
    """Итог сценария удаления для UI и журнала.

    `deleted` и `already_deleted` взаимоисключающие: первый означает, что
    содержимое исчезло этим вызовом, второй — что точка отзыва уже была и
    повтор ничего не изменил. Отсутствующий разговор (`absent`) — тоже успех
    без флага: подтверждать существование чужого идентификатора нельзя.

    Attributes:
        status: Итог операции в терминах хранилища.
        deleted: Содержимое удалено этим вызовом.
        already_deleted: Разговор был удалён раньше.
        runs_deleted: Сколько запусков удалено вместе с разговором.
        graph_rows: Сколько строк состояния графа удалено.
    """

    status: ConversationDeleteStatus
    deleted: bool
    already_deleted: bool
    runs_deleted: int = 0
    graph_rows: int = 0


__all__ = [
    'BACKGROUND_EXECUTION_CLASSES',
    'CONVERSATION_KIND_CHAT',
    'CONVERSATION_KIND_RESEARCH',
    'CONVERSATION_KIND_SUBAGENT',
    'CURATION_EXCLUDED_EXECUTION_CLASSES',
    'HIDDEN_CONVERSATION_KINDS',
    'MAX_TITLE_CHARS',
    'SEARCH_CONVERSATION_KINDS',
    'SYSTEM_ORIGIN_EXECUTION_CLASSES',
    'SYSTEM_ORIGIN_METADATA_KEY',
    'SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP',
    'TRIGGER_EXCLUDED_EXECUTION_CLASSES',
    'USER_RUN_LIST_EXCLUDED_CLASSES',
    'ConversationDeleteStatus',
    'ConversationDeletionOutcome',
    'ConversationDeletionResult',
    'ConversationForkRecord',
    'ConversationForkView',
    'ConversationPage',
    'ConversationRecord',
    'ConversationShareRecord',
    'ConversationState',
    'ConversationSummary',
    'FinalReply',
    'MessageFeedbackRecord',
    'MessagePage',
    'MessageRecord',
    'MessageRole',
    'RunRef',
    'SessionSearchHit',
    'SharedConversationPage',
    'conversation_kind_for',
    'is_hidden_conversation_kind',
    'is_system_origin_message',
    'is_system_origin_metadata',
]
