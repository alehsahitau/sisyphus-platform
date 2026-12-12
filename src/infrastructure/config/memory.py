"""Конфигурация памяти (`config/memory.toml`, префикс `MEMORY_`)."""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from src.application.memory.service import MemoryPolicy
from src.infrastructure.config.app_config import BaseAppConfig


class MemoryConfig(BaseAppConfig):
    """Флаги и лимиты Memory v1.

    Все флаги по умолчанию выключены: включение — явное решение на границе
    сессии, чтобы не менять набор tools и не сбрасывать prompt cache посреди
    диалога.

    `procedural_enabled` хранит пользовательские правила «как работать» и
    активирует их только после подтверждения; `llm_extractor_enabled` заменяет
    детерминированный baseline извлечения на LLM (дороже и требует
    провайдера). Лимиты `max_context_*` описывают pinned-проекцию: элементы
    отбрасываются целиком, а не обрезаются посередине.

    Поля `worker_*` задают цикл memory-worker'а (опрос, reconcile, TTL и
    размеры батчей) и читаются из env с префиксом `MEMORY_`.
    """

    model_config = BaseAppConfig.build_config(env_prefix='MEMORY_')
    config_files: ClassVar[tuple[str, ...]] = ('config/memory.toml',)

    read_enabled: bool = False
    write_enabled: bool = False
    pinned_enabled: bool = False
    episodic_enabled: bool = False
    semantic_candidates_enabled: bool = False
    procedural_enabled: bool = False
    llm_extractor_enabled: bool = False
    max_context_tokens: int = Field(default=1200, gt=0)
    max_context_chars: int = Field(default=4000, gt=0)
    max_context_items: int = Field(default=16, gt=0)
    candidate_ttl_days: int = Field(default=30, gt=0)
    episodic_ttl_days: int = Field(default=90, gt=0)
    policy_version: str = 'memory.v1'
    worker_poll_seconds: float = Field(default=2.0, gt=0)
    worker_reconcile_seconds: float = Field(default=60.0, gt=0)
    worker_expire_seconds: float = Field(default=300.0, gt=0)
    worker_process_batch: int = Field(default=10, gt=0)
    worker_reconcile_limit: int = Field(default=20, gt=0)

    def check_invariants(self) -> None:
        """Нельзя включить доставку/запись, не включив базовый контур."""
        if self.pinned_enabled and not self.read_enabled:
            raise ValueError('pinned_enabled требует read_enabled')
        if self.semantic_candidates_enabled and not self.write_enabled:
            raise ValueError('semantic_candidates_enabled требует write_enabled')
        if self.episodic_enabled and not self.write_enabled:
            raise ValueError('episodic_enabled требует write_enabled')
        if self.procedural_enabled and not self.write_enabled:
            raise ValueError('procedural_enabled требует write_enabled')
        if self.llm_extractor_enabled and not self.write_enabled:
            raise ValueError('llm_extractor_enabled требует write_enabled')

    def to_policy(self) -> MemoryPolicy:
        """Собрать application-политику из конфига."""
        return MemoryPolicy(
            read_enabled=self.read_enabled,
            write_enabled=self.write_enabled,
            pinned_enabled=self.pinned_enabled,
            episodic_enabled=self.episodic_enabled,
            semantic_candidates_enabled=self.semantic_candidates_enabled,
            procedural_enabled=self.procedural_enabled,
            llm_extractor_enabled=self.llm_extractor_enabled,
            max_context_tokens=self.max_context_tokens,
            max_context_chars=self.max_context_chars,
            max_context_items=self.max_context_items,
            candidate_ttl_days=self.candidate_ttl_days,
            episodic_ttl_days=self.episodic_ttl_days,
            policy_version=self.policy_version,
        )


__all__ = ['MemoryConfig']
