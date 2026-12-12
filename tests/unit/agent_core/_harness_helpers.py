"""Общие helpers для тестов harness/agents."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from src.agent_core import HarnessConfig
from tests.unit.agent_core._fakes import StubToolRequest, ToolSupportingFakeModel

_ToolSupportingFakeModel = ToolSupportingFakeModel
_StubToolCallRequest = StubToolRequest


def _harness_config(**overrides: Any) -> HarnessConfig:
    """Собрать `HarnessConfig` с переопределениями поверх `config/harness.toml`."""
    return HarnessConfig(**overrides)  # недостающие секции читает toml-источник


def _reset_harness_profiles() -> None:
    """Очистить пользовательские регистрации `deepagents` и кэш отпечатков.

    Изоляция тестов использует внутренний реестр библиотеки: публичного API
    удаления профиля в `deepagents` нет. Продакшн-код трогает `_HARNESS_PROFILES`
    только для замены `excluded_tools` после merge, чтобы снятие исключения
    применялось без рестарта.
    """
    from deepagents.profiles.harness.harness_profiles import _HARNESS_PROFILES  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    from src.agent_core.harness.profiles import _BASE_PROFILES, _REGISTERED_PROFILES  # noqa: PLC0415 - внутренний снимок базы

    for key in list(_REGISTERED_PROFILES):
        _HARNESS_PROFILES.pop(key, None)
    _REGISTERED_PROFILES.clear()
    _BASE_PROFILES.clear()


class _NestedFilter(BaseModel):
    region: str = Field(default='CIS')


class _SampleQueryArgs(BaseModel):
    query: str
    filters: _NestedFilter = Field(default_factory=_NestedFilter)


__all__ = [
    '_NestedFilter',
    '_SampleQueryArgs',
    '_StubToolCallRequest',
    '_ToolSupportingFakeModel',
    '_harness_config',
    '_reset_harness_profiles',
]
