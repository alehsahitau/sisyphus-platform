"""Контракт структурированного ответа скрытого куратора файловой памяти.

Схема передаётся в `create_deep_agent(response_format=...)` и валидируется
LangChain structured output до прикладной проверки путей, лимитов и секретов.
`no_changes` несовместим с непустым списком операций, а `update` без операций
отклоняется: модель не может «сообщить об изменении», ничего не изменив.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    'MAX_CURATOR_CONTENT_CHARS',
    'MAX_CURATOR_OPERATIONS',
    'MAX_CURATOR_PATH_CHARS',
    'CuratorDecision',
    'CuratorOperation',
]

#: Лимиты схемы; прикладной слой дополнительно проверяет политику памяти.
MAX_CURATOR_OPERATIONS = 50
MAX_CURATOR_PATH_CHARS = 512
MAX_CURATOR_CONTENT_CHARS = 32768


class CuratorOperation(BaseModel):
    """Одна операция записи или удаления файла памяти."""

    model_config = ConfigDict(extra='forbid')

    action: Literal['write', 'delete']
    path: str = Field(min_length=1, max_length=MAX_CURATOR_PATH_CHARS)
    content: str = Field(default='', max_length=MAX_CURATOR_CONTENT_CHARS)


class CuratorDecision(BaseModel):
    """Итог работы куратора: обновление с операциями либо честный `no_changes`."""

    model_config = ConfigDict(extra='forbid')

    action: Literal['update', 'no_changes']
    operations: list[CuratorOperation] = Field(default_factory=list, max_length=MAX_CURATOR_OPERATIONS)

    @model_validator(mode='after')
    def _validate_action_operations(self) -> CuratorDecision:
        """Не допустить противоречия между действием и списком операций."""
        if self.action == 'no_changes' and self.operations:
            raise ValueError('no_changes не допускает операций')
        if self.action == 'update' and not self.operations:
            raise ValueError('update требует хотя бы одной операции')
        return self
