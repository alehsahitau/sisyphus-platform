"""Конфигурация фоновых задач саб-агентов (`SUBAGENT_TASKS_*`).

Флагами `enabled`/`auto_wake`/`goal_delegation_enabled` управляется rollout
durable-делегирования: выключенный мастер-флаг запрещает только новые задачи
и новые поколения, уже начатые задачи продолжают settle, доставку, отмену и
просмотр. Файла `config/subagent_tasks.toml` нет намеренно: все значения —
дефолты класса, а файл из одних дефолтов замораживает их и валит проверку
каталога конфигов; стенд переопределяет значения через окружение.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from src.application.subagent_tasks.settings import (
    DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
    DEFAULT_BACKGROUND_WORKER_SLOTS,
    DEFAULT_CHECK_CHUNK_CHARS,
    DEFAULT_CODE_WORKER_DEADLINE_SEC,
    DEFAULT_DEADLINE_SEC,
    DEFAULT_FAN_IN_MAX_WAIT_SEC,
    DEFAULT_MAX_AUTO_CONTINUATIONS,
    DEFAULT_MAX_CONVERSATION_ACTIVE_TASKS,
    DEFAULT_MAX_RUNNING_SUBAGENT_PER_USER,
    DEFAULT_MAX_USER_ACTIVE_TASKS,
    DEFAULT_MAX_WAKE_ATTEMPTS,
    DEFAULT_RESULT_MESSAGE_CHARS,
    DEFAULT_SUBAGENT_AGENTS,
    SubagentAgentPolicy,
    SubagentTaskSettings,
)
from src.infrastructure.config.app_config import BaseAppConfig

__all__ = ['SubagentTasksConfig']


class SubagentTasksConfig(BaseAppConfig):
    """Флаги, лимиты и сроки фоновых задач саб-агентов."""

    model_config = BaseAppConfig.build_config(env_prefix='SUBAGENT_TASKS_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enabled: bool = False
    auto_wake: bool = False
    goal_delegation_enabled: bool = False
    max_conversation_active_tasks: int = Field(default=DEFAULT_MAX_CONVERSATION_ACTIVE_TASKS, ge=1)
    max_user_active_tasks: int = Field(default=DEFAULT_MAX_USER_ACTIVE_TASKS, ge=1)
    max_running_subagent_per_user: int = Field(default=DEFAULT_MAX_RUNNING_SUBAGENT_PER_USER, ge=1)
    background_worker_slots: int = Field(default=DEFAULT_BACKGROUND_WORKER_SLOTS, ge=1)
    deadline_sec: int = Field(default=DEFAULT_DEADLINE_SEC, ge=1)
    code_worker_deadline_sec: int = Field(default=DEFAULT_CODE_WORKER_DEADLINE_SEC, ge=1)
    fan_in_max_wait_sec: int = Field(default=DEFAULT_FAN_IN_MAX_WAIT_SEC, ge=1)
    max_auto_continuations: int = Field(default=DEFAULT_MAX_AUTO_CONTINUATIONS, ge=0)
    max_wake_attempts: int = Field(default=DEFAULT_MAX_WAKE_ATTEMPTS, ge=0)
    result_message_chars: int = Field(default=DEFAULT_RESULT_MESSAGE_CHARS, ge=1)
    check_chunk_chars: int = Field(default=DEFAULT_CHECK_CHUNK_CHARS, ge=1)
    background_age_boost_after_sec: int = Field(default=DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC, ge=0)

    def check_invariants(self) -> None:
        """Проверить согласованность лимитов текста результата.

        Raises:
            ValueError: Фрагмент результата в сообщении больше лимита одного
                `check`, либо лимиты текста не положительны.
        """
        if self.result_message_chars < 1 or self.check_chunk_chars < 1:
            raise ValueError('лимиты текста результата должны быть положительными')
        if self.result_message_chars > self.check_chunk_chars:
            raise ValueError('result_message_chars не может превышать check_chunk_chars')

    def to_settings(self) -> SubagentTaskSettings:
        """Собрать прикладную политику жизненного цикла из окружения."""
        agents = tuple(
            SubagentAgentPolicy(
                agent_name=policy.agent_name,
                workspace_access=policy.workspace_access,
                update_strategy=policy.update_strategy,
                deadline_sec=(
                    self.code_worker_deadline_sec if policy.deadline_sec is not None else policy.deadline_sec
                ),
            )
            for policy in DEFAULT_SUBAGENT_AGENTS
        )
        return SubagentTaskSettings(
            enabled=self.enabled,
            auto_wake=self.auto_wake,
            goal_delegation_enabled=self.goal_delegation_enabled,
            max_conversation_active_tasks=self.max_conversation_active_tasks,
            max_user_active_tasks=self.max_user_active_tasks,
            max_running_subagent_per_user=self.max_running_subagent_per_user,
            background_worker_slots=self.background_worker_slots,
            background_age_boost_after_sec=self.background_age_boost_after_sec,
            deadline_sec=self.deadline_sec,
            fan_in_max_wait_sec=self.fan_in_max_wait_sec,
            max_auto_continuations=self.max_auto_continuations,
            max_wake_attempts=self.max_wake_attempts,
            result_message_chars=self.result_message_chars,
            check_chunk_chars=self.check_chunk_chars,
            agents=agents,
        )
