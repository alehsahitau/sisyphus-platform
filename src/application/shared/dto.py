"""Общие DTO прикладного слоя: команды, запросы и снимок рантайма.

Назначение:
    Строго типизированные входные и выходные структуры на границе между
    презентационным слоем (`src.ui_reflex`) и сценариями: команда хода
    пользователя, запрос исполнения, параметры выбора агента (`Selection`)
    и снимок фактического режима исполнения.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from src.domain.entities.models import DEFAULT_LOCALE

if TYPE_CHECKING:
    from src.application.secrets.dto import RunSecretRef
    from src.domain.value_objects import OnboardingStatus


class SelectionSource(StrEnum):
    """Источник, из которого был разрешён активный агент (`resolve_selection`).

    Порядок приоритета (от высшего к низшему):
        `COMMAND -> MODES -> SESSION -> PROFILE -> DEFAULT`.
    """

    COMMAND = 'command'
    MODES = 'modes'
    SESSION = 'session'
    PROFILE = 'profile'
    DEFAULT = 'default'


@dataclass(frozen=True, slots=True)
class SelectionRequest:
    """Входные сигналы клиентского UI для разрешения выбранного агента и режима reasoning.

    Attributes:
        command: Команда выбора агента (например, `'agent.select.assistant'`).
        modes: Словарь клиентских пикеров `message.modes` (`{'agent': ..., 'model': ..., 'reasoning': ...}`).
        session_agent_id: Текущий выбранный агент из UI-сессии.
        chat_profile: Имя активного профиля чата (если используется).
        user_role: Роль пользователя для серверной ACL-проверки.
    """

    command: str | None = None
    modes: dict[str, str] | None = None
    session_agent_id: str | None = None
    chat_profile: str | None = None
    user_role: str = 'user'


@dataclass(frozen=True, slots=True)
class SelectionResult:
    """Провалидированный на сервере выбор агента, провайдера и уровня reasoning.

    Attributes:
        agent_id: Идентификатор разрешённого `AgentSpec` в `AgentRegistry`.
        provider: Выбранный профиль провайдера (`'ollama'`, `'mistral'`, ...).
        model: Выбранная модель; пусто — модель профиля по умолчанию.
        reasoning_effort: Уровень рассуждений (`'auto'`, `'high'`, `'low'`).
        source: Источник выбора (`SelectionSource`).
        requested_model: Что запросил пользователь: `'auto'` для auto/best,
            иначе разрешённый идентификатор модели.
        requested_reasoning: Нормализованный запрос reasoning (`'auto'` или явный
            уровень); не смешивается с resolved-значением после gearshift.
    """

    agent_id: str
    provider: str = 'ollama'
    model: str = ''
    reasoning_effort: str = 'auto'
    source: SelectionSource = SelectionSource.DEFAULT
    requested_model: str = ''
    requested_reasoning: str = ''


@dataclass(frozen=True, slots=True)
class SubmitTurnCommand:
    """Команда пользовательского хода: выбор агента + запуск исполнения.

    Attributes:
        user_id: Проверенный на сервере идентификатор пользователя (не из payload).
        user_role: Роль пользователя для серверной ACL-проверки.
        conversation_id: Пользовательский разговор (`user_id`-scoped).
        thread_id: Контекст исполнения графа LangGraph (`configurable.thread_id`).
        prompt: Текст хода (набранный или подтверждённый после диктовки).
        command: Команда из `Starter`/сообщения (например, `'agent.select.<id>'`).
        modes: Клиентские пикеры (`agent`, `model`, `reasoning`) — недоверенный ввод.
        session_agent_id: Ранее выбранный агент из сессии UI (подсказка, не авторитет).
        chat_profile: Имя профиля чата, если UI его использует.
        idempotency_key: Ключ повтора команды (пустой — повтор не поддерживается).
        goal_id: Цель, в рамках которой выпускается запуск; пусто — обычный ход.
        execution_class: Класс исполнения (`interactive`/`goal`/`watch`).

    Секреты в команду не входят: серверный приём сам снимает непрозрачные
    `secret_refs` владельца из Secret Vault.
    """

    user_id: str
    user_role: str
    conversation_id: str
    thread_id: str
    prompt: str
    command: str | None = None
    modes: dict[str, str] | None = None
    session_agent_id: str | None = None
    chat_profile: str | None = None
    idempotency_key: str = ''
    goal_id: str = ''
    execution_class: str = 'interactive'


@dataclass(frozen=True, slots=True)
class StartForkedTurnCommand:
    """Команда первого хода новой ветки разговора.

    Идентификатор ветки генерируется сервером: клиент передаёт только источник
    и подсказку, а выбор агента проходит тот же серверный ACL, что и обычный ход.

    Attributes:
        user_id: Проверенный на сервере владелец (не из payload).
        user_role: Роль пользователя для серверной ACL-проверки.
        source_conversation_id: Исходный разговор-владелец.
        source_run_id: Запуск источника, чей финальный ответ задаёт срез контекста.
        prompt: Текст первого хода ветки.
        command: Команда выбора агента (например, `'agent.select.<id>'`).
        modes: Клиентские пикеры (`agent`, `model`, `reasoning`) — недоверенный ввод.
        session_agent_id: Ранее выбранный агент из сессии UI (подсказка).
        chat_profile: Имя профиля чата, если UI его использует.
        idempotency_key: Ключ повтора ветвления (пустой — повтор не поддерживается).
        execution_class: Класс исполнения (`interactive`/`goal`/`watch`).
        phrase: Сопроводительная фраза UI; входит в идентичность команды.
        rewrite_last: Переписать последнюю реплику пользователя: контекст ветки
            берётся строго до неё, а `source_run_id` указывает её запуск.

    Секреты в команду не входят: приём сам снимает `secret_refs` владельца.
    """

    user_id: str
    user_role: str
    source_conversation_id: str
    source_run_id: str
    prompt: str
    command: str | None = None
    modes: dict[str, str] | None = None
    session_agent_id: str | None = None
    chat_profile: str | None = None
    idempotency_key: str = ''
    execution_class: str = 'interactive'
    phrase: str = ''
    rewrite_last: bool = False


@dataclass(frozen=True, slots=True)
class RunRequest:
    """Запрос исполнения хода для `RunExecutorPort` (уже после ACL и валидации).

    Attributes:
        agent_id: Разрешённый сервером агент (`AgentSpec.name`).
        prompt: Текст хода.
        turn_prompt: Исходный текст текущего хода для границы citations на
            resume/steer; на новом ходе совпадает с `prompt`, после checkpoint
            без входа может быть пустым (границу держит маркер в checkpoint).
        user_id: Владелец запуска.
        conversation_id: Пользовательский разговор.
        thread_id: Контекст исполнения графа.
        run_id: Durable-идентификатор запуска (нужен инструментам и журналу операций).
        provider: Выбранный профиль провайдера; пусто — по умолчанию.
        model: Выбранная модель; пусто — модель профиля.
        reasoning: Уровень reasoning из клиентского пикера.
        goal_id: Цель, в рамках которой исполняется запуск; пусто — обычный ход.
        execution_class: Класс исполнения (`interactive`/`goal`/`watch`).
        secret_refs: Непрозрачные ссылки Secret Vault, снятые при приёме запуска;
            значения ключей сюда не входят и разрешаются на egress-границе.
        resume_from_checkpoint: Продолжить граф из последнего checkpoint без
            нового пользовательского хода; `prompt` при этом пуст.
        requested_model: Запрошенная пользователем модель (`'auto'` для auto/best).
        requested_reasoning: Запрошенный пользователем reasoning (`'auto'` или явный).
        gearshift_gear: Активная передача CognitiveGearshift на старте
            (`''` — машина передач не активна для запуска).
    """

    agent_id: str
    prompt: str
    user_id: str
    conversation_id: str
    thread_id: str
    run_id: str = ''
    turn_prompt: str = ''
    provider: str = ''
    model: str = ''
    reasoning: str = ''
    goal_id: str = ''
    execution_class: str = 'interactive'
    secret_refs: tuple[RunSecretRef, ...] = ()
    resume_from_checkpoint: bool = False
    requested_model: str = ''
    requested_reasoning: str = ''
    gearshift_gear: str = ''


@dataclass(frozen=True, slots=True)
class AuthenticatedSessionDTO:
    """Данные аутентифицированного пользователя для передачи в Presentation Layer.

    Attributes:
        user_id: Стабильный внутренний идентификатор (`User.id`).
        username: Логин пользователя.
        role: Роль доступа (`'admin'`, `'user'`).
        onboarding_status: Текущий статус онбординга (`OnboardingStatus`).
        locale: Язык интерфейса аккаунта (`'ru'`/`'en'`); аноним и старые
            конструкторы без поля получают RU.
        palette: Схема оформления профиля; `None` — схема поставки. Имя
            проверяется конфигурацией UI, а не доменом.
    """

    user_id: str
    username: str
    role: str
    onboarding_status: OnboardingStatus
    locale: str = DEFAULT_LOCALE
    palette: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeStatus:
    """Диагностический снимок рантайма, безопасный для показа пользователю.

    Attributes:
        execution_mode: Фактический режим исполнения (`inprocess`/`worker`).
        persistence_backend: Активный бэкенд LangGraph-персистентности.
        storage_backend: Активный бэкенд хранилища приложения.
        proposals_backend: Активный бэкенд предложений HITL.
        mcp_enabled: Включены ли пользовательские MCP-коннекторы.
        notifications_enabled: Включены ли уведомления в шапке.
        fallback_reason: Причина деградации исполнения; `None`, если режим поддерживаемый.
    """

    execution_mode: str
    persistence_backend: str
    storage_backend: str
    proposals_backend: str
    mcp_enabled: bool
    notifications_enabled: bool = False
    fallback_reason: str | None = None


__all__ = [
    'AuthenticatedSessionDTO',
    'RunRequest',
    'RuntimeStatus',
    'SelectionRequest',
    'SelectionResult',
    'SelectionSource',
    'StartForkedTurnCommand',
    'SubmitTurnCommand',
]
