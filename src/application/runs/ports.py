"""Порты durable run core: состояние запуска и журнал событий.

Реализации:
    * in-memory — `tests.support.storage` (только тесты);
    * PostgreSQL — `src.infrastructure.persistence.runs.run_store_postgres`
      (`app.runs` / `app.run_events` / `app.run_inputs`).

Протоколы намеренно узкие: координатор (`RunCoordinator`) описывает политику
(claim/lease/reconcile), а хранилище — только операции.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from src.application.conversations.dto import FinalReply
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.events import EventKind, RunStatus
    from src.application.runs.dto import (
        GearshiftRequest,
        GearshiftResolution,
        QueuedRunMessage,
        RunEventRecord,
        RunLease,
        RunMetrics,
        RunRecord,
        RunSnapshot,
    )
    from src.application.secrets.dto import RunSecretRef
    from src.application.speculative_fork.ports import ForkGroupRepositoryPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort


@dataclass(frozen=True, slots=True)
class TurnAcceptContext:
    """Порты, привязанные к одной транзакции приёма хода.

    Действительны только внутри `TurnAcceptUnitOfWorkPort.begin()`: выход из
    контекста фиксирует или откатывает транзакцию, после чего порты нельзя
    использовать повторно.
    """

    conversations: ConversationRepositoryPort
    runs: TurnAcceptRunsPort
    fork_groups: ForkGroupRepositoryPort | None = None
    subagent_tasks: SubagentTaskRepositoryPort | None = None


@runtime_checkable
class TurnAcceptRunsPort(Protocol):
    """Минимум run-хранилища, нужный транзакции приёма."""

    async def lock_conversation_for_accept(self, *, user_id: str, conversation_id: str) -> None:
        """Взять transaction-level advisory-lock приёма в порядке `user_id` → `conversation_id`.

        Тот же ключ и порядок, что у `accept_with_input`: блокировка удерживается
        до конца транзакции приёма и сериализует конкурентный ход в разговор.
        """
        ...

    async def get_run(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск, прочитанный на соединении транзакции приёма."""
        ...

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть активный запуск разговора на соединении транзакции приёма."""
        ...

    async def find_latest_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть последний запуск разговора на соединении транзакции приёма."""
        ...

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
    ) -> tuple[RunRecord, bool]:
        """Атомарно сохранить запуск и вход в транзакции контекста."""
        ...


@runtime_checkable
class TurnAcceptUnitOfWorkPort(Protocol):
    """Транзакция приёма: разговор, сообщение, запуск и вход фиксируются вместе."""

    def begin(self) -> AbstractAsyncContextManager[TurnAcceptContext]:
        """Открыть транзакцию; выход без исключения фиксирует, исключение откатывает."""
        ...


@dataclass(frozen=True, slots=True)
class RunHeartbeatStatus:
    """Результат одного heartbeat-опроса попытки запуска.

    Attributes:
        alive: Lease всё ещё принадлежит этой попытке и продлён.
        user_deleted: Tombstone удалённого аккаунта; `None` — адаптер не владеет
            источником tombstone, проверку делает вызывающий.
        cancel_requested: Durable-флаг отмены выставлен.
        steer_requested: Durable-флаг немедленной доставки очереди выставлен.
    """

    alive: bool
    user_deleted: bool | None = None
    cancel_requested: bool = False
    steer_requested: bool = False


@runtime_checkable
class RequiredCredentialsResolverPort(Protocol):
    """Серверный вывод несекретных имён ключей, нужных запуску на resume.

    Значения ключей порт не видит и не возвращает: наружу и в БД идут только
    имена (`llm:<provider>`, `mcp:<server>`).
    """

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        """Вернуть имена требуемых ключей для пользователя и выбранного провайдера."""
        ...


@runtime_checkable
class GearshiftResolverPort(Protocol):
    """Резолвер начальной передачи CognitiveGearshift на приёме хода.

    Вход содержит только пользовательский текст, baseline-выбор и запрошенные
    режимы; секреты, история и пользовательские данные не передаются. Реализация обязана вернуть
    безопасный `GearshiftResolution` (fail-open на baseline при любом сбое).
    """

    async def resolve(self, request: GearshiftRequest) -> GearshiftResolution:
        """Выполнить начальный резолв модели/effort и ступени передач."""
        ...


@runtime_checkable
class RunRepositoryPort(Protocol):
    """Хранилище состояния запусков."""

    async def create(self, run: RunRecord) -> RunRecord:
        """Вставить запись запуска без входа (служебные и тестовые пути).

        Пользовательский ход принимается через `accept_with_input`, чтобы запуск
        и его вход не расходились.
        """
        ...

    async def accept_with_input(
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
    ) -> tuple[RunRecord, bool]:
        """Атомарно сохранить запуск и его неизменяемый вход.

        Запуск и `app.run_inputs` появляются одной транзакцией: состояния
        «запуск есть, входа нет» не возникает, и worker не захватит запуск
        раньше, чем сохранён ход.

        `trace_parent` (W3C traceparent accept-спана) сохраняется из `run` при
        создании записи; повтор с тем же ключом возвращает существующую запись
        и не перезаписывает сохранённый trace-контекст.

        Повтор с тем же `(conversation_id, idempotency_key)` не создаёт второй
        запуск и не перезаписывает prompt. Ссылки Secret Vault дозаполняются,
        только пока запуск ещё `accepted` и в строке их нет. Если сохранённый
        fingerprint расходится с переданным, поднимается `IdempotencyConflictError`.

        Args:
            run: Подготовленная запись запуска (без входа).
            prompt: Текст хода; `None` — вход не сохраняется (совместимый путь дозаполнения).
            secret_refs: Непрозрачные ссылки Secret Vault (без значений); в fingerprint не входят.
            fingerprint: SHA-256 структурного содержимого команды; `None` —
                сравнение не выполняется (прямой вызов без ключа идемпотентности).

        Returns:
            Пару `(запись запуска, создан ли запуск этим вызовом)`.

        Raises:
            AccountDeletedError: Аккаунт владельца удалён (durable tombstone).
            IdempotencyConflictError: Тот же ключ связан с другой командой.
            BusyError: В разговоре уже есть активный запуск с другим ключом.
        """
        ...

    async def get(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск по идентификатору либо `None`."""
        ...

    async def get_many(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        """Вернуть запуски по набору id одним запросом; отсутствующие пропускаются."""
        ...

    async def get_run_snapshot(
        self,
        *,
        run_id: str,
        after_seq: int = -1,
        limit: int = 500,
    ) -> RunSnapshot | None:
        """Прочитать запуск и страницу журнала одним согласованным чтением.

        Нужен восстановлению проекции после reload/reconnect: два отдельных
        чтения (`get` + `list_after`) давали разрыв «статус уже финальный, а
        событие ещё нет» и стоили лишний round-trip на каждый тик polling'а.

        Реализация обязана вернуть `None` только при отсутствии запуска;
        `events` — события с `seq > after_seq` по возрастанию, не больше
        `limit`; `next_seq` — `seq` последнего отданного события либо
        `after_seq`, если событий нет. Проверка владельца остаётся у вызывающего
        кода: порт не знает про principal.
        """
        ...

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть активный запуск разговора (accepted/running/awaiting_decision)."""
        ...

    async def find_latest_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть последний запуск разговора в любом статусе.

        Нужен восстановлению экрана после reload: у терминального запуска нет
        активной записи, но его статус и причина обязаны дойти до пользователя.
        """
        ...

    async def list_for_user(self, *, user_id: str, limit: int = 50) -> tuple[RunRecord, ...]:
        """Вернуть последние запуски пользователя от новых к старым (workspace history)."""
        ...

    async def find_by_idempotency_key(self, *, conversation_id: str, idempotency_key: str) -> RunRecord | None:
        """Найти запуск по ключу идемпотентности в рамках разговора."""
        ...

    async def list_awaiting_before(self, *, cutoff: datetime, limit: int) -> tuple[RunRecord, ...]:
        """Вернуть `awaiting_decision`, не обновлявшиеся после `cutoff`."""
        ...

    async def delete_stale_inputs(self, *, cutoff: datetime, limit: int) -> int:
        """Удалить входы терминальных запусков старше `cutoff`; вернуть число."""
        ...

    async def save_input(
        self,
        *,
        run_id: str,
        prompt: str,
        now: datetime,
        secret_refs: Sequence[RunSecretRef] | None = None,
    ) -> bool:
        """Сохранить входной ход запуска и ссылки Secret Vault до claim.

        Returns:
            `True`, если вход вставлен; `False`, если он уже существует:
            повторная доставка не перезаписывает первый ход.
        """
        ...

    async def get_input(self, run_id: str) -> str | None:
        """Вернуть входной ход запуска либо `None`, если он уже удалён."""
        ...

    async def get_input_secret_refs(self, run_id: str) -> tuple[RunSecretRef, ...]:
        """Вернуть непрозрачные ссылки секретов запуска (пустой кортеж, если нет)."""
        ...

    async def delete_input(self, run_id: str) -> None:
        """Удалить входной ход (privacy: нужен только до терминального статуса)."""
        ...

    async def list_claimable(
        self,
        *,
        now: datetime,
        limit: int,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_age_boost_after_sec: float = 120.0,
        max_background_candidates: int | None = None,
        prefer_foreground: bool = False,
    ) -> list[str]:
        """Вернуть идентификаторы запусков, доступных для claim (не больше `limit`).

        Кандидаты: только `accepted` с входом или `resume_payload` (HITL или
        checkpoint-resume). `running` с истёкшим lease не отдаётся: reconcile сначала
        возвращает его в очередь или помечает `interrupted`. Список — подсказка:
        окончательное решение принимает атомарный `claim`.

        Порядок: HITL-resume → aged `subagent` (ожидание дольше
        `background_age_boost_after_sec`, в пределах фоновой квоты) →
        `interactive`/`subagent_followup` → остальные классы → `subagent`.

        `max_active_per_user` отсекает пользователей, у которых уже столько же
        `running` не-фоновых запусков: фоновые `subagent` не занимают этот лимит.
        `max_running_subagent` — глобальный предел одновременно `running`
        `subagent`; список дополнительно ограничивает фоновых кандидатов
        `max_background_candidates` (слоты конкретного worker'а).
        `prefer_foreground` исключает фон, пока есть доступный интерактивный
        кандидат (контракт worker'а с одним слотом).
        """
        ...

    async def requeue(
        self,
        *,
        run_id: str,
        decisions: Sequence[Mapping[str, str]],
        now: datetime,
    ) -> RunRecord | None:
        """Вернуть `awaiting_decision` в очередь на возобновление с решениями HITL.

        Переводит запуск в `accepted`, сохраняет `resume_payload`, сбрасывает
        `resume_count` и снимает устаревший маркер checkpoint-resume. Ссылки
        секретов остаются в `app.run_inputs` до терминала и повторно
        проверяются worker'ом. `None` — запуск не найден или уже не ждёт
        решения (идемпотентность повторного клика — на уровне use case).
        """
        ...

    async def claim(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
    ) -> RunRecord | None:
        """Захватить конкретный запуск: `accepted`/истёкший lease → `running` + lease.

        Это низкоуровневая операция над одной записью, а не выбор кандидатов:
        `running` с истёкшим lease она **разрешает** перехватить, потому что
        решение «считать ли такой запуск брошенным» принимает вызывающий код.
        Живой lease (в том числе выданный тому же `worker_id`) не перехватывается:
        проверка входит в атомарный `UPDATE`, а не в отдельное чтение перед ним.
        Политика worker'а (`list_claimable` + `reconcile_stale`) истёкший `running`
        сначала возвращает в очередь на checkpoint-resume, а после лимита попыток
        помечает `interrupted` и повторно не исполняет.

        Для не-фонового запуска `max_active_per_user` ограничивает число
        `running` запусков владельца (фоновые `subagent` не считаются). Для
        `subagent` проверяется глобальная квота `max_running_subagent`; обе
        проверки идут под общей транзакционной advisory-блокировкой, чтобы два
        worker'а не превысили квоту одновременно.

        Returns:
            Обновлённый запуск либо `None`, если он уже терминальный, удерживается
            другим worker'ом или исчерпал лимит пользователя/фоновой квоты.
        """
        ...

    async def request_cancel(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Durable-запрос отмены: выставить `cancel_requested_at` (идемпотентно).

        Отмена не терминальна сама по себе: выполняющий процесс обязан остановиться
        кооперативно и зафиксировать `cancelled`. `None` — запуск не найден/терминален.
        """
        ...

    async def is_cancel_requested(self, run_id: str) -> bool:
        """Вернуть `True`, если для запуска запрошена отмена."""
        ...

    async def request_steer(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Durable-запрос «доставить очередь сейчас»: выставить `steer_requested_at`.

        Допустим только для `running`: на паузе HITL сообщение сначала ждёт решения.
        """
        ...

    async def is_steer_requested(self, run_id: str) -> bool:
        """Вернуть `True`, если исполнитель должен прервать ход ради очереди."""
        ...

    async def clear_steer(self, *, run_id: str, now: datetime, lease: RunLease | None = None) -> None:
        """Снять флаг после того, как сообщения влиты в граф.

        С `lease` флаг снимает только владелец текущей попытки: протухший процесс
        не должен обслуживать просьбу, адресованную уже другой попытке.
        `None` оставлен служебным вызовам без lease (тесты, ручная очистка).
        """
        ...

    async def heartbeat(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> bool:
        """Продлить lease; `False`, если запуск потерян или lease уже у другого worker'а.

        Если передан `attempt`, продление разрешено только этой попытке: протухший
        процесс не должен выглядеть владельцем после перехвата.
        """
        ...

    async def heartbeat_status(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> RunHeartbeatStatus:
        """Продлить lease и одним чтением вернуть tombstone, cancel и steer.

        Ownership проверяется той же операцией, что и `heartbeat`: чужая
        попытка получает `alive=False` и флаги не читает. `user_deleted=None`
        означает отсутствие источника tombstone в адаптере (in-memory без
        подключённого порта) — тогда tombstone проверяет вызывающий код.
        """
        ...

    async def transition(  # noqa: PLR0913 - контракт перехода включает trace-корреляцию
        self,
        *,
        run_id: str,
        status: RunStatus,
        now: datetime,
        worker_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        attempt: int | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        """Сменить статус запуска (терминальный или `awaiting_decision`).

        Если передан `worker_id`, смена разрешена только владельцу lease; с
        `attempt` — только указанной попытке, иначе протухший процесс выглядел
        бы владельцем после перехвата. Терминальный переход снимает
        `steer_requested_at` так же, как `finalize`: просьбу «доставить сейчас»
        после финала обслуживать некому. `trace_id` и `trace_parent` пишутся
        через COALESCE: `None` не затирает уже сохранённые значения.

        Returns:
            Обновлённую запись, уже достигнутый статус (идемпотентный повтор)
            либо `None`, если запуск не найден или переход запрещён.
        """
        ...

    async def touch_last_seq(self, *, run_id: str, seq: int, now: datetime, lease: RunLease | None = None) -> None:
        """Зафиксировать последний сохранённый `seq` журнала.

        С `lease` обновление выполняется только владельцем текущей попытки.
        """
        ...

    async def reconcile_stale(self, *, now: datetime) -> int:
        """Вернуть просроченный `running` в очередь или прервать после лимита.

        Лимит считается по `resume_count`, а не по `attempt`: HITL-resume после
        падения получает ровно одну checkpoint-попытку. Терминальные переходы
        обязаны писать `run.terminal` и метрику в той же транзакции.

        Returns:
            Количество восстановленных запусков (requeue + interrupted).
        """
        ...


@runtime_checkable
class RunFinalizerPort(Protocol):
    """Атомарный финал запуска: событие, статус и удаление входа одной операцией."""

    async def finalize(  # noqa: PLR0913 - контракт финала собран из именованных полей
        self,
        *,
        run_id: str,
        worker_id: str | None,
        status: RunStatus,
        event: RunEventRecord,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: FinalReply | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        """Зафиксировать терминальное событие и статус, удалить вход при терминале.

        PostgreSQL-реализация применяет всё одной транзакцией; in-memory
        сериализует операции одним lock'ом. Проверка владельца lease входит в
        операцию: чужой `worker_id` не пишет событие и не меняет статус. Если
        передан `attempt`, финал разрешён только этой попытке.
        `metrics` пишутся в `app.run_metrics` в той же транзакции, если переданы.
        `resume_payload` сливается с payload паузы в той же транзакции: бюджет
        HITL не теряется между финалом и следующим сегментом.
        `final_reply` пишется в `app.conversations`/`app.messages` той же
        транзакцией: иначе `completed` мог бы пережить сбой записи истории.
        `trace_id` и `trace_parent` сохраняются через COALESCE: `None` при resume
        не затирает ранее записанные значения.

        Терминальная реализация может сама закрыть остаток очереди сообщений
        (`app.run_messages: queued → cancelled`) и объявить это признаком
        `cancels_pending_messages = True`. При `False` (или отсутствии признака)
        worker обязан вызвать `RunMessageQueuePort.cancel_pending`: иначе
        сообщение, принятое после последнего вызова модели, останется `queued`
        у завершённого запуска.

        Returns:
            Обновлённая запись либо `None`, если запуск уже завершён или lease чужой.
        """
        ...


@runtime_checkable
class RunMessageQueuePort(Protocol):
    """Очередь сообщений пользователя внутри активного запуска."""

    async def enqueue(
        self,
        message: QueuedRunMessage,
        *,
        idempotency_key: str,
        limit: int,
        fingerprint: str | None = None,
        record_history: Callable[[ConversationRepositoryPort], Awaitable[None]] | None = None,
    ) -> QueuedRunMessage:
        """Поставить сообщение в очередь атомарно с проверкой лимита, статуса и истории.

        Повтор ключа возвращает существующее сообщение даже при полной очереди и
        закрытом запуске: оно было принято, когда запуск ещё исполнялся. Тот же
        ключ с другим содержимым — `IdempotencyConflictError`. Проверка лимита,
        статуса, вставка и запись истории (`record_history` получает
        транзакционно-связанное хранилище разговоров) — одна операция, иначе две
        параллельные постановки обходили бы предел, а сбой истории оставлял бы
        сообщение в очереди без пользовательского хода.

        Raises:
            IdempotencyConflictError: Ключ уже связан с сообщением другого текста.
            InvalidCommandError: Очередь заполнена, запуск не принимает сообщения
                или повтор пришёл после обнуления текста.
        """
        ...

    async def find_by_idempotency(self, run_id: str, idempotency_key: str) -> QueuedRunMessage | None:
        """Вернуть сообщение по ключу идемпотентности запуска либо `None`.

        Нужен сценарию триажа до вызова классификатора: повтор ключа возвращает
        уже поставленное сообщение. После redaction исходный текст недоступен,
        поэтому повтор отклоняется `InvalidCommandError(message_redacted)`.
        """
        ...

    async def count_pending(self, run_id: str) -> int:
        """Сколько сообщений ещё не доставлено."""
        ...

    async def list_pending(self, run_id: str, *, limit: int = 3) -> tuple[QueuedRunMessage, ...]:
        """Вернуть очередь в порядке поступления."""
        ...

    async def mark_delivered(self, message_ids: Sequence[str], *, now: datetime) -> int:
        """Пометить доставленными; идемпотентно по `message_id`."""
        ...

    async def cancel_pending(self, run_id: str, *, now: datetime) -> int:
        """Отменить не доставленный остаток очереди завершённого запуска.

        Строка не удаляется, а переходит в `cancelled`: пользователь видит, что
        сообщение было принято, но не доставлено. Вызывается терминальной
        транзакцией финала (PostgreSQL) либо worker'ом, если финализатор этим не
        владеет.

        Returns:
            Сколько сообщений переведено из `queued` в `cancelled`.
        """
        ...


@runtime_checkable
class RunEventStorePort(Protocol):
    """Журнал application-событий запуска."""

    async def append(
        self,
        events: Sequence[RunEventRecord],
        *,
        lease: RunLease | None = None,
        now: datetime | None = None,
    ) -> int:
        """Добавить события, обновить `last_seq` запуска и вернуть последний `seq`.

        Запись идемпотентна по `event_id`. Курсор `app.runs.last_seq` обновляется
        в той же операции; при переданном `now` обновляется и `updated_at`.
        Если передан `lease`, событие принимается только от владельца текущей
        попытки; в противном случае возвращается `-1` без записи.
        """
        ...

    async def list_after(self, *, run_id: str, after_seq: int = -1, limit: int = 500) -> list[RunEventRecord]:
        """Вернуть события с `seq > after_seq` в порядке возрастания (bounded)."""
        ...

    async def events_by_kind(
        self,
        *,
        run_id: str,
        kind: EventKind,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        """Вернуть события указанного вида с `seq > after_seq` по возрастанию (bounded).

        Отбор по виду идёт в SQL через индекс `(run_id, kind, seq)`, поэтому
        чтение метаданных не сканирует весь журнал длинного запуска.
        """
        ...

    async def last_seq(self, run_id: str) -> int:
        """Вернуть максимальный сохранённый `seq` (`-1`, если событий нет).

        Источник истины для продолжения последовательности: `app.runs.last_seq`
        обновляется отдельной транзакцией и может отставать после падения процесса.
        """
        ...

    async def find_last(self, *, run_id: str, kind: EventKind) -> RunEventRecord | None:
        """Вернуть последнее событие указанного вида (`None`, если его нет).

        Смысловая причина исхода (`error`, `degraded_reason`, `answer_caveat`)
        живёт только в payload `run.terminal`, поэтому восстановление экрана
        читает именно это событие, а не страницу журнала целиком.
        """
        ...


__all__ = [
    'GearshiftResolverPort',
    'RequiredCredentialsResolverPort',
    'RunEventStorePort',
    'RunFinalizerPort',
    'RunHeartbeatStatus',
    'RunMessageQueuePort',
    'RunRepositoryPort',
    'TurnAcceptContext',
    'TurnAcceptRunsPort',
    'TurnAcceptUnitOfWorkPort',
]
