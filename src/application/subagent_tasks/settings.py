"""Политика жизненного цикла фоновых задач саб-агентов.

Настройки передаются use case'ам явно из `SubagentTasksConfig`: по умолчанию
делегирование выключено (`enabled=False`, `auto_wake=False`), а лимиты и
сроки задают серверный allowlist воркеров и квоты очереди.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from src.domain.subagent_task import SubagentWorkspaceAccess

__all__ = [
    'DEFAULT_SUBAGENT_AGENTS',
    'SubagentAgentPolicy',
    'SubagentTaskSettings',
    'title_from_instruction',
]

#: Стартовые лимиты и сроки из архитектурной спецификации.
DEFAULT_MAX_CONVERSATION_ACTIVE_TASKS = 3
DEFAULT_MAX_USER_ACTIVE_TASKS = 5
DEFAULT_MAX_RUNNING_SUBAGENT_PER_USER = 2
DEFAULT_DEADLINE_SEC = 900
DEFAULT_CODE_WORKER_DEADLINE_SEC = 1800
DEFAULT_FAN_IN_MAX_WAIT_SEC = 60
DEFAULT_MAX_AUTO_CONTINUATIONS = 3
DEFAULT_MAX_WAKE_ATTEMPTS = 2
DEFAULT_RESULT_MESSAGE_CHARS = 6000
DEFAULT_CHECK_CHUNK_CHARS = 20_000
DEFAULT_BACKGROUND_WORKER_SLOTS = 2
DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC = 120
MAX_TITLE_CHARS = 200


@dataclass(frozen=True, slots=True)
class SubagentAgentPolicy:
    """Серверное описание разрешённого воркера для приёма задачи."""

    agent_name: str
    workspace_access: SubagentWorkspaceAccess
    update_strategy: Literal['interrupt', 'enqueue'] = 'interrupt'
    deadline_sec: int | None = None


DEFAULT_SUBAGENT_AGENTS: tuple[SubagentAgentPolicy, ...] = (
    SubagentAgentPolicy(
        agent_name='code_worker',
        workspace_access=SubagentWorkspaceAccess.EXCLUSIVE,
        update_strategy='enqueue',
        deadline_sec=DEFAULT_CODE_WORKER_DEADLINE_SEC,
    ),
    SubagentAgentPolicy(
        agent_name='data_analyst',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        update_strategy='interrupt',
    ),
    SubagentAgentPolicy(
        agent_name='doc_analyst',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        update_strategy='interrupt',
    ),
    SubagentAgentPolicy(
        agent_name='integration_worker',
        workspace_access=SubagentWorkspaceAccess.EXCLUSIVE,
        update_strategy='enqueue',
        deadline_sec=DEFAULT_CODE_WORKER_DEADLINE_SEC,
    ),
)


@dataclass(frozen=True, slots=True)
class SubagentTaskSettings:
    """Флаги и лимиты жизненного цикла фоновых задач.

    Attributes:
        enabled: Запрещает новые задачи и новые поколения; начатые задачи
            продолжают settle, доставку, отмену и просмотр.
        auto_wake: Автоматические continuation-запуски; при выключенном
            значении результат приходит при следующем пользовательском ходе.
        goal_delegation_enabled: Async-делегирование из запусков класса `goal`.
        max_conversation_active_tasks: Лимит активных задач разговора.
        max_user_active_tasks: Лимит активных задач пользователя.
        max_running_subagent_per_user: Глобальный предел одновременно
            исполняемых `subagent` (проверяется в claim под общей блокировкой).
        background_worker_slots: Сколько слотов worker'а может занимать фон;
            ненулевой при любом числе слотов, при одном слоте фон идёт только
            при отсутствии интерактивной работы.
        background_age_boost_after_sec: Возраст ожидания фоновой задачи, после
            которого приоритет повышается в пределах фоновой квоты.
        deadline_sec: Срок задачи по умолчанию.
        fan_in_max_wait_sec: Сколько ждать соседние задачи одного корня.
        max_auto_continuations: Автопродолжения подряд без хода пользователя.
        max_wake_attempts: Попытки пробуждения до уведомления без запуска.
        result_message_chars: Предел результата в сообщении доставки.
        check_chunk_chars: Предел результата за один `check`.
        agents: Разрешённые сервером воркеры.
    """

    enabled: bool = False
    auto_wake: bool = False
    goal_delegation_enabled: bool = False
    max_conversation_active_tasks: int = DEFAULT_MAX_CONVERSATION_ACTIVE_TASKS
    max_user_active_tasks: int = DEFAULT_MAX_USER_ACTIVE_TASKS
    max_running_subagent_per_user: int = DEFAULT_MAX_RUNNING_SUBAGENT_PER_USER
    background_worker_slots: int = DEFAULT_BACKGROUND_WORKER_SLOTS
    background_age_boost_after_sec: int = DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC
    deadline_sec: int = DEFAULT_DEADLINE_SEC
    fan_in_max_wait_sec: int = DEFAULT_FAN_IN_MAX_WAIT_SEC
    max_auto_continuations: int = DEFAULT_MAX_AUTO_CONTINUATIONS
    max_wake_attempts: int = DEFAULT_MAX_WAKE_ATTEMPTS
    result_message_chars: int = DEFAULT_RESULT_MESSAGE_CHARS
    check_chunk_chars: int = DEFAULT_CHECK_CHUNK_CHARS
    agents: tuple[SubagentAgentPolicy, ...] = DEFAULT_SUBAGENT_AGENTS

    def agent(self, agent_name: str) -> SubagentAgentPolicy | None:
        """Вернуть серверную политику воркера либо `None` для неизвестного имени."""
        target = agent_name.strip()
        return next((item for item in self.agents if item.agent_name == target), None)

    def deadline_for(self, policy: SubagentAgentPolicy) -> int:
        """Вернуть срок задачи выбранного воркера."""
        return max(int(policy.deadline_sec or self.deadline_sec), 1)


def title_from_instruction(instruction: str) -> str:
    """Собрать короткое название задачи из первой строки инструкции."""
    normalized = ' '.join(instruction.split())
    if not normalized:
        return 'Фоновая задача'
    if len(normalized) <= MAX_TITLE_CHARS:
        return normalized
    return normalized[: MAX_TITLE_CHARS - 1].rstrip() + '…'
