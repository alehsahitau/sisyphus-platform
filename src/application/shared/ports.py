"""Порт исполнения пользовательского хода (`RunExecutorPort`).

Слой `application` описывает **что** должно произойти, но не **как**:
сегодня исполнение идёт в процессе UI, на этапе S3 появится durable worker
(claim/lease в Postgres). Замена исполнителя не должна затрагивать use case и UI.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from src.application.events import RuntimeEvent
    from src.application.secrets.dto import RunSecretRef
    from src.application.shared.dto import RunRequest, RuntimeStatus


@runtime_checkable
class RunExecutorPort(Protocol):
    """Порт запуска агента, отдающий нейтральные события рантайма."""

    def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Запустить исполнение и отдавать события по мере поступления.

        Обязательства реализации:
            1. `request.agent_id` уже проверен сервером (ACL выполнен выше).
            2. Сбой оформляется событием `run.terminal` со статусом `failed`; служебные
               исключения рантайма (прерывание HITL, graceful shutdown) не выходят наружу —
               они приходят статусами `awaiting_decision` / `interrupted`.
            3. Не хранит состояние UI и не знает про транспорт.
            4. Не выполняет неидемпотентных side effects до точки подтверждения.
            5. Терминальное событие приходит ровно один раз и последним.

        Args:
            request: Валидированный запрос исполнения (агент, ход, контекст).

        Yields:
            `RuntimeEvent` в порядке генерации рантаймом.
        """
        ...


@runtime_checkable
class RunSteeringPort(Protocol):
    """Опциональная способность исполнителя: влить очередь в checkpoint.

    Проверяется `isinstance` по этому протоколу, а не строковым наличием
    метода: переименование обязано менять протокол и адаптер вместе.
    """

    async def inject_messages(self, request: RunRequest, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Добавить сообщения очереди в состояние до продолжения запуска.

        Args:
            request: Параметры текущего запуска.
            messages: Пары `(message_id, text)`; id идемпотентны для `add_messages`.

        Returns:
            Сколько сообщений добавлено.
        """
        ...


__all__ = [
    'AgentRuntimeCachePort',
    'ResumeRequest',
    'RunExecutorPort',
    'RunResumerPort',
    'RunSteeringPort',
    'RuntimeStatusPort',
]


@runtime_checkable
class RuntimeStatusPort(Protocol):
    """Источник снимка рантайма для UI.

    Реализация живёт во внешнем слое: она знает фактические адаптеры и политики,
    а прикладной слой видит только `RuntimeStatus`.
    """

    def status(self) -> RuntimeStatus:
        """Вернуть согласованный снимок текущего режима и флагов."""
        ...


@runtime_checkable
class AgentRuntimeCachePort(Protocol):
    """Кэш скомпилированных графов пользователя.

    Изменение MCP-каталога или удаление аккаунта обязано сбросить граф: иначе
    следующий запуск соберётся со старым набором инструментов.
    """

    def invalidate(self, user_id: str) -> None:
        """Сбросить все графы пользователя."""
        ...


@dataclass(frozen=True, slots=True)
class ResumeRequest:
    """Параметры возобновления приостановленного запуска.

    Attributes:
        run_id: Идентификатор запуска (durable).
        agent_id: Агент, чей граф возобновляется.
        user_id: Владелец запуска.
        thread_id: Контекст исполнения графа (checkpointer).
        conversation_id: Пользовательский разговор.
        decisions: Решения HITL для `Command(resume=...)`.
        turn_prompt: Исходный текст текущего хода из `app.run_inputs` для границы
            citations на resume; пусто, если вход уже удалён (границу держит
            серверный маркер сообщения в checkpoint).
        prior_usage: Накопленный usage предыдущих сегментов (не сбрасывать бюджет).
        elapsed_before_sec: Длительность предыдущих сегментов для wall-clock бюджета.
        provider: Выбранный провайдер (из записи запуска).
        model: Выбранная модель (из записи запуска).
        reasoning: Уровень reasoning из записи запуска.
        secret_refs: Непрозрачные ссылки Secret Vault для повторного разрешения
            на resume; значения секретов не передаются.
        goal_id: Цель, в рамках которой исполняется запуск; пусто — обычный ход.
        execution_class: Класс исполнения (`interactive`/`goal`/`watch`).
        requested_model: Запрошенная пользователем модель (`'auto'` для auto/best).
        requested_reasoning: Запрошенный пользователем reasoning (`'auto'`/явный).
        gearshift_gear: Активная передача CognitiveGearshift на старте запуска.
    """

    run_id: str
    agent_id: str
    user_id: str
    thread_id: str
    conversation_id: str
    decisions: tuple[dict[str, str], ...]
    turn_prompt: str = ''
    prior_usage: Mapping[str, int | float] | None = None
    elapsed_before_sec: float = 0.0
    provider: str = ''
    model: str = ''
    reasoning: str = ''
    secret_refs: tuple[RunSecretRef, ...] = ()
    goal_id: str = ''
    execution_class: str = 'interactive'
    requested_model: str = ''
    requested_reasoning: str = ''
    gearshift_gear: str = ''


@runtime_checkable
class RunResumerPort(Protocol):
    """Порт возобновления приостановленного запуска."""

    def resume(self, request: ResumeRequest) -> AsyncIterator[RuntimeEvent]:
        """Возобновить граф и отдавать события продолжения.

        Args:
            request: Параметры возобновления.

        Yields:
            `RuntimeEvent` продолжения выполнения.
        """
        ...
